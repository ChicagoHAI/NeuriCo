"""Tracked Slurm batch jobs for managed runs on a shared filesystem.

The workspace lease serializes launches. The lock below also serializes local
HTTP worker requests, background scoring and cleanup within one launch.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import threading
import time
from uuid import uuid4

from core.compute_backend import normalize_compute_backend
from core.hitl_paths import hitl_run_control_dir
from core.hitl_run_control import (
    HitlRunStopRequested,
    active_hitl_run_stop_control,
    hitl_run_stop_requested,
    raise_if_hitl_run_stop_requested,
    require_local_cleanup,
)
from core.hitl_util import atomic_write_json, utc_now
from core.security import sanitize_text
from core.slurm_resources import ScorerResources

logger = logging.getLogger(__name__)

NATIVE = "dsi-slurm-native"
WORKER_INSTRUCTIONS = """Managed native Slurm (shared filesystem)
Keep the controller lightweight. Only during authorized execution or revision,
check hitl-slurm list for active experiments. Use hitl-slurm list --all
to see all experiments in this run, including jobs finished during handoff.
Use hitl-slurm submit SCRIPT followed by hitl-slurm wait JOB_ID for preprocessing,
smoke tests, training and preflight. Use hitl-slurm status JOB_ID or hitl-slurm cancel JOB_ID
as needed. After SUBMISSION_FAILED, check outputs and submit normally without --key
if still needed. For an uncertain response retry only with the printed --key.
Check reason and elapsed_seconds in status. Inspect stdout and stderr at the
returned paths or array patterns. After replacement, resume pending requests
first, then check list --all when authorized before submitting more work.
Use #SBATCH directives, not deprecated #SLURM. Omit --wait and -W, including combined flags.
Use hitl-slurm wait JOB_ID instead. Use explicit shared paths
for the research environment. Keep scientific results in the requested paths.
Do not submit directly with sbatch or srun, use SSH, run heavy work locally,
or invoke the sealed scorer. Wait for every job before hitl-finish-phase.
If the helper is unavailable this phase does not permit batch jobs."""
# PREEMPTED in the queue can still transition to a requeue. Only accounting
# can confirm it, after repeated observations with no matching allocation.
TERMINAL = {"BOOT_FAIL", "CANCELLED", "COMPLETED", "DEADLINE", "FAILED",
            "NODE_FAIL", "OUT_OF_MEMORY", "REVOKED", "TIMEOUT"}
POLL_SECONDS = 15
CLEANUP_SECONDS = 60
SUBMISSION_ABSENCE_CHECKS = 3
INTERRUPTED_REASON = "Submission was interrupted and cleanup was confirmed"
_SERVICES: dict[Path, NativeSlurm] = {}
# Scope pending warnings to the workspace lease without enabling native compute.
_LOCAL_NOTICES: dict[Path, NativeSlurm] = {}


@dataclass(frozen=True)
class QueueRow:
    jid: str
    name: str
    state: str
    cwd: str
    reason: str | None
    elapsed: int | None
    task: str


@dataclass(frozen=True)
class PreemptionCheck:
    signature: tuple
    first: float
    terminal_tasks: frozenset[tuple[str, str]]

    def blocks(self, row: QueueRow) -> bool:
        # --states=all can retain finished siblings after a task disappears.
        return (row.task, row.state) not in self.terminal_tasks


def _elapsed(value):
    # squeue uses [days-][hours:]minutes:seconds.
    match = re.fullmatch(r"(?:(?:(\d{1,8})-)?(\d{1,2}):)?([0-5]?\d):([0-5]\d)", value)
    if match:
        days, hours, minutes, seconds = map(int, match.groups("0"))
        return ((days * 24 + hours) * 60 + minutes) * 60 + seconds
    return None


def _finished_at(value):
    # sacct's default End is local time on the controller.
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError, OSError):
        return None


def _diagnostic(text):
    return " ".join(sanitize_text(text).split())[:500]


class SlurmError(RuntimeError):
    """A scheduler operation failed or could not be verified."""


@contextmanager
def _workspace_cleanup(work_dir):
    """Defer a local verification error until independent Slurm cleanup finishes."""
    local_error = None
    try:
        require_local_cleanup(work_dir)
    except Exception as exc:
        local_error = exc
    try:
        yield
    except (SlurmError, OSError) as exc:
        if local_error is not None:
            raise SlurmError(f"Local cleanup blocked: {local_error}\nSlurm cleanup blocked: {exc}") from exc
        raise
    if local_error is not None:
        raise local_error


class SubmissionFailed(SlurmError):
    """Submission failed and no allocation remains outstanding."""

    def __init__(self, job, message):
        super().__init__(message)
        self.job = job


def worker_state(job):
    """Translate a registry snapshot without changing recovery or accounting."""
    state = job["state"]
    if job["done"]:
        if job.get("interrupted_submission") or state in {"REJECTED", "ABANDONED"}:
            return "SUBMISSION_FAILED"
        if state in {"STOPPED", "CANCELLED"}:
            return "CANCELLED"
        return "COMPLETED" if state == "COMPLETED" else "FAILED"
    # Slurm itself can report STOPPED for a still-live job.
    if job.get("interrupted_submission") or state in {"SUBMITTING", "HELD"}:
        return "SUBMITTING"
    if set(state.split(",")) & {"RUNNING", "COMPLETING", "STAGE_OUT"}:
        return "RUNNING"
    return "PENDING"


def _scorer_launch_result(job):
    """Translate the single scorer allocation's verified sacct row to a launch result."""
    outcomes = job.get("outcomes", [])
    if len(outcomes) != 1 or outcomes[0][0] != job["id"]:
        raise SlurmError(f"Cannot verify accounting for scorer job {job['id']}")
    _, state, code = outcomes[0]
    if job["state"] == state == "COMPLETED" and code == "0:0":
        return {"return_code": 0, "timed_out": False, "stopped": False}

    # Slurm reports status:signal. A failed allocation can report 0:0
    # even when the evaluator never ran.
    return_code = None
    details = [state]
    if re.fullmatch(r"[0-9]{1,3}:[0-9]{1,3}", code):
        status, signal = map(int, code.split(":"))
        details.append(f"exit {code}")
        if signal:
            return_code = -signal
            details.append(f"signal {signal}")
        elif status:
            return_code = status
    if state == "TIMEOUT":
        for option in job.get("metadata", {}).get("resources", ()):
            if re.fullmatch(r"--time=[0-9:-]{1,32}", option):
                details.append(f"time limit {option.removeprefix('--time=')}")
                break
    return {
        "return_code": return_code,
        "timed_out": state == "TIMEOUT",
        "stopped": False,
        "error": f"Slurm scoring job {job['id']} failed ({', '.join(details)})",
    }


def service_for(work_dir: Path) -> NativeSlurm | None:
    return _SERVICES.get(Path(work_dir).resolve())


def recovery_notices_for(work_dir: Path) -> NativeSlurm | None:
    return service_for(work_dir) or _LOCAL_NOTICES.get(Path(work_dir).resolve())


_SCORER = ContextVar("native_slurm_scorer", default=None)


@contextmanager
def scoring_scope(public_workspace):
    token = _SCORER.set(service_for(public_workspace))
    try:
        yield
    finally:
        _SCORER.reset(token)


def scoring_service():
    return _SCORER.get()


def compute_state(work_dir):
    path = hitl_run_control_dir(work_dir) / "compute.json"
    if not path.exists():
        return {}
    state = json.loads(path.read_text())
    if not isinstance(state, dict) or not state.get("backend"):
        raise SlurmError("Invalid managed compute state")
    normalize_compute_backend(state["backend"])
    return state


def managed_backend(work_dir, requested):
    saved = compute_state(work_dir).get("backend")
    return normalize_compute_backend(saved if requested is None else requested)


def _batch_env():
    # Do not forward manager credentials, worker tool tokens or ambient
    # SBATCH_* overrides into a batch job.
    names = {"HOME", "USER", "LOGNAME", "PATH", "LANG", "LC_ALL", "LD_LIBRARY_PATH",
             "MODULEPATH", "LOADEDMODULES", "SLURM_CONF", "SLURM_CONF_SERVER",
             "HF_HOME", "XDG_CACHE_HOME", "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR"}
    return {k: v for k, v in os.environ.items() if k in names}


class NativeSlurm:
    def __init__(self, workspace, launch_id, *, run=None):
        self.root = Path(workspace).resolve()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", launch_id):
            raise SlurmError("Invalid Slurm launch ID")
        self.launch = launch_id
        self.run = run or subprocess.run
        # Use the actual uid accepted by squeue, independent of shell overrides.
        self.user = str(os.getuid()) if hasattr(os, "getuid") else ""
        self.failure = None
        self._recovery_notices = []
        self.lock = threading.RLock()
        self.closed = False
        self.jobs = {}
        self.cluster = ""
        self.accounting_since = {}
        self.preemption_checks = {}
        self.observations = {}
        self.scorer_options: tuple[str, ...] = ()

    def abort(self, error):
        """Wake blocked workers without turning a scheduler outage into a score."""
        self.failure = error
        self.closed = True
        control = active_hitl_run_stop_control()
        if control and control.work_dir == self.root:
            control.request(requested_by="slurm_failure")

    def close(self):
        with self.lock:
            if not self.closed or any(not job["done"] for job in self.jobs.values()):
                self.closed = True
                self.cancel()
                if not self.failure:
                    self.check_workspace()
            if self.failure:
                raise self.failure

    def command(self, *args, cwd=None, timeout=20, check=True):
        try:
            result = self.run(list(args), cwd=cwd or self.root, env=_batch_env(),
                              text=True, capture_output=True, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SlurmError(f"{args[0]} unavailable or timed out: {exc}") from exc
        if check and result.returncode:
            raise SlurmError(f"{args[0]} failed: {result.stderr.strip()[:500]}")
        return result

    def connect(self):
        config = self.command("scontrol", "show", "config").stdout
        match = re.search(r"(?m)^\s*ClusterName\s*=\s*(\S+)", config)
        if not match:
            raise SlurmError("Cannot determine the local Slurm cluster")
        self.cluster = match[1]

    def _directory(self, job):
        return self.root / ".neurico" / "runs" / job["launch"] / "slurm" / job["key"]

    def _write_record(self, job, **changes):
        record = {**job, **changes, "updated_at": utc_now()}
        directory = self._directory(record)
        if directory.resolve() != directory:
            raise SlurmError("Unexpected symlink in Slurm record path")
        atomic_write_json(directory / "job.json", record)
        job.update(record)

    def _save(self, job, **changes):
        self._write_record(job, **changes)
        self.jobs[job["key"]] = job
        if job["done"]:
            self.observations.pop(job["key"], None)
            self.preemption_checks.pop(job["key"], None)
        # The job record is durable. A stale summary must not prevent release or cleanup.
        try:
            self._publish()
        except OSError:
            logger.warning("Failed to update compute summary", exc_info=True)

    def _publish(self):
        live = {j["id"] or j["key"]: j["state"] for j in self.jobs.values() if not j["done"]}
        atomic_write_json(hitl_run_control_dir(self.root) / "compute.json",
                          {"backend": NATIVE, "jobs": live})

    @property
    def interrupted(self) -> list[str]:
        return [job["id"] for job in self._recovery_notices]

    def acknowledge_recovery_notices(self):
        # Historical notices must not add old jobs to the current launch.
        with self.lock:
            pending = []
            for job in self._recovery_notices:
                try:
                    self._write_record(job, recovery_notice_pending=False)
                except (OSError, SlurmError) as exc:
                    # Leave the warning pending. Failure to dismiss a historical
                    # warning must never abandon the current worker's experiments.
                    pending.append(job)
                    logger.warning("Could not acknowledge Slurm recovery notice for job %s: %s",
                                   job["id"], exc)
            self._recovery_notices = pending

    def recover(self):
        """Run under the workspace lease, before any HITL restore or retry."""
        with _workspace_cleanup(self.root):
            self._recover_slurm()

    def _recover_slurm(self):
        runs = self.root / ".neurico" / "runs"
        if not runs.exists():
            return
        errors = []
        outstanding = {}
        self._recovery_notices.clear()
        for path in runs.glob("*/slurm/*/job.json"):
            try:
                if path.is_symlink() or path.resolve() != path:
                    errors.append(f"Invalid Slurm record {path}")
                    continue
                job = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError, RecursionError) as exc:
                errors.append(f"Unreadable Slurm record {path}: {exc}")
                continue
            if isinstance(job, dict) and job.get("version") == 1 and isinstance(job.get("owner"), str):
                # v1 used a worker invocation ID for every non-scorer job.
                job["kind"] = "scorer" if job.pop("owner") == "scorer" else "experiment"
                job["version"] = 2
            fields = ("key", "id", "launch", "user", "workspace", "cluster", "cwd", "state")
            if (not isinstance(job, dict) or job.get("version") != 2
                    or job.get("kind") not in ("experiment", "scorer")
                    or not all(isinstance(job.get(k), str) for k in fields)
                    or type(job.get("recovery_notice_pending", False)) is not bool
                    or type(job.get("done")) is not bool or self._directory(job) != path.parent
                    or not re.fullmatch("[a-f0-9]{32}", job["key"])):
                errors.append(f"Invalid Slurm record {path}")
                continue
            if not job["done"]:
                if "array_task_ids" in job:
                    ids = job["array_task_ids"]
                    if (not isinstance(ids, list) or not ids
                            or any(type(i) is not int or not 0 <= i < 0xfffffffe for i in ids)
                            or len(set(ids)) != len(ids)):
                        errors.append(f"Invalid Slurm array membership {path}")
                        continue
                outstanding.setdefault(job["key"], []).append(job)
            elif (job["kind"] == "experiment" and job.get("recovery_notice_pending") is True
                  and job["workspace"] == str(self.root) and re.fullmatch("[0-9]+", job["id"])):
                self._recovery_notices.append(job)

        # Never let scan order decide which of two conflicting records owns a job.
        for key, records in outstanding.items():
            if len(records) > 1:
                paths = [str(self._directory(job) / "job.json") for job in records]
                errors.append("Duplicate active Slurm records: " + ", ".join(paths))
                continue
            self.jobs[key] = records[0]
        if self.jobs:
            try:
                self.connect()
                self.cancel(recovery=True)
                self._recovery_notices.extend(
                    job for job in self.jobs.values()
                    if job["kind"] == "experiment" and job.get("recovery_notice_pending")
                )
            except (SlurmError, OSError) as exc:
                errors.append(str(exc))
        if errors:
            raise SlurmError("Slurm recovery blocked: " + "; ".join(errors))
        if self.jobs or compute_state(self.root).get("backend") == NATIVE:
            self.check_workspace()

    def _queue(self, timeout=20):
        result = self.command("squeue", "--local", "-h", "-u", self.user,
                              "--states=all", "-o", "%i|%j|%T|%M|%r|%Z", timeout=timeout)
        rows = []
        for line in result.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("|", 5)
            if len(parts) != 6 or not parts[0].split("_")[0].split("+")[0].isdigit():
                raise SlurmError("Unexpected squeue output, cannot verify job ownership")
            task, name, state, elapsed, reason, directory = parts
            reason = None if reason in {"", "None", "N/A", "(null)"} else reason
            rows.append(QueueRow(task.split("_")[0].split("+")[0], name, state, directory,
                                 reason, _elapsed(elapsed), task))
        # Even a poll for a different job can observe a requeue in the gap.
        if self.preemption_checks:
            for row in rows:
                key = row.name.removeprefix("neurico-")
                check = self.preemption_checks.get(key)
                if check and (check.blocks(row) or row.cwd != self.jobs[key]["cwd"]):
                    self.preemption_checks.pop(key, None)
        return rows

    def check_workspace(self):
        """Report untracked writers, never cancel them by directory alone."""
        with self.lock:
            rows = self._queue()
            known = {("neurico-" + j["key"], j["cwd"]) for j in self.jobs.values()
                     if not j["done"]}
            unknown = [r.jid for r in rows
                       if r.state not in TERMINAL and (r.name, r.cwd) not in known
                       and (r.cwd == str(self.root) or r.cwd.startswith(str(self.root) + "/"))]
            if unknown:
                raise SlurmError("Review untracked Slurm jobs in this workspace before proceeding: "
                                 + ", ".join(sorted(set(unknown))))
            return rows

    def _inspect(self, job, rows) -> bool | None:
        """Return activity, or None for a missing, never-released submission."""
        if (job["cluster"], job["user"], job["workspace"]) != (self.cluster, self.user, str(self.root)):
            raise SlurmError(f"Wrong workspace, cluster or user for job {job['id']}")
        tag = "neurico-" + job["key"]
        matches = [r for r in rows if r.name == tag and r.cwd == job["cwd"]]
        jid = job["id"]
        if not jid:
            if job["state"] != "SUBMITTING" or any(
                r.name == tag and r.cwd != job["cwd"] for r in rows
            ):
                raise SlurmError(f"Conflicting scheduler identity for {tag}. Check the job manually.")
            ids = {r.jid for r in matches}
            if not ids:
                return None
            if len(ids) != 1:
                raise SlurmError(f"Cannot resolve interrupted submission {tag}. Check Slurm accounting.")
            jid = ids.pop()
        if not re.fullmatch("[0-9]+", jid) or any(
            (r.name != tag or r.cwd != job["cwd"]) for r in rows if r.jid == jid
        ) or any(r.jid != jid for r in matches):
            raise SlurmError(f"Conflicting scheduler identity for {tag} ({jid}). Check the job manually.")
        if not job["id"]:
            self._save(job, id=jid, interrupted_submission=True)
        active = {r.state for r in matches} - TERMINAL
        if active:
            state = ",".join(sorted(active))
            if state != job["state"]:
                self._save(job, state=state)
            reasons = sorted({r.reason for r in matches if r.state == "PENDING" and r.reason})
            self.observations[job["key"]] = dict(
                observed_at=utc_now(),
                reason=_diagnostic(", ".join(reasons)) if reasons else None,
                elapsed_seconds=max((r.elapsed for r in matches
                                     if r.state in active and r.elapsed is not None), default=None),
            )
            return True
        return False

    def _held_job_tasks(self, job) -> list[int] | None:
        """Return Slurm's task indices, or None only for a verified ordinary job."""
        for attempt in range(3):
            raise_if_hitl_run_stop_requested()
            try:
                result = self.command(
                    "squeue", "--local", "--array", "--jobs=" + job["id"], "-h",
                    "-u", self.user, "--states=all", "-o", "%F|%K|%j|%T|%Z", timeout=5,
                )
                ids = set()
                rows = result.stdout.splitlines()
                for line in rows:
                    fields = line.split("|", 4)
                    if (len(fields) != 5 or fields[0] != job["id"]
                            or fields[2:] != ["neurico-" + job["key"], "PENDING", job["cwd"]]):
                        raise SlurmError("Invalid held job identity or state")
                    if len(rows) == 1 and fields[1] == "N/A":
                        return None
                    if (not re.fullmatch(r"[0-9]{1,10}", fields[1])
                            or int(fields[1]) >= 0xfffffffe
                            or int(fields[1]) in ids):
                        raise SlurmError("Invalid held array task")
                    ids.add(int(fields[1]))
                if ids:
                    return sorted(ids)
                raise SlurmError("No held job found")
            except (SlurmError, UnicodeError) as exc:
                if attempt == 2:
                    raise SlurmError("Could not verify held Slurm job layout") from exc
                time.sleep(1)

    def _read_accounting(self, job, rows, *, deadline=None, slots=1):
        """Return terminal evidence, a waiting reason, or (None, None) if live again."""
        timeout = 20 if deadline is None else self._cleanup_timeout(deadline, slots)
        ids = job.get("array_task_ids")
        expected = {f"{job['id']}_{i}" for i in ids} if ids else None
        seen = {}
        columns = "JobID,JobName%64,State,ExitCode,ElapsedRaw,End"
        if job["kind"] == "scorer":
            columns += ",Restarts"
        expand = ("--array",) if expected else ()
        result = self.command("sacct", *expand, "-X", "-n", "-P", "-j", job["id"],
                              "-o", columns, timeout=timeout)
        outcomes = []
        verify_cancelled = set()
        durations, ends = [], []
        restarts = None
        for line in result.stdout.splitlines():
            fields = line.split("|")
            if len(fields) < 4 or fields[1] != "neurico-" + job["key"]:
                if expected and fields[0] in expected:
                    raise SlurmError(f"Cannot verify accounting for array task {fields[0]}")
                continue
            task, _, raw, code = fields[:4]
            if task.split("_")[0] != job["id"]:
                continue
            if expected:
                if task not in expected:
                    raise SlurmError(f"Unexpected array task in accounting for {job['id']}")
                if task in seen:
                    if seen[task] != fields:
                        raise SlurmError(f"Conflicting accounting for array task {task}")
                    continue
                seen[task] = fields
            state = raw.split()[0] if raw.strip() else ""
            if state == "REQUEUED":
                # sacct can retain the previous execution after a cancellation
                # during requeue. Never reuse its exit code, times or restart count.
                verify_cancelled.add(task)
                outcomes.append((task, "CANCELLED", ""))
                continue
            if state not in TERMINAL and state != "PREEMPTED":
                return None, "Waiting for final results"
            outcomes.append((task, state, code))
            if len(fields) > 4 and re.fullmatch(r"[0-9]{1,12}", fields[4]):
                durations.append(int(fields[4]))
            if len(fields) > 5 and (end := _finished_at(fields[5])):
                ends.append(end)
            if len(fields) > 6 and re.fullmatch(r"[0-9]{1,10}", fields[6]):
                restarts = int(fields[6])
        waiting = "Waiting for final results"
        if expected and seen.keys() != expected:
            # DSI can omit pending tasks from array accounting on cancellation.
            # Only the two exact controller observations below can fill these gaps.
            waiting = f"Waiting for Slurm accounting ({len(seen)}/{len(expected)} tasks reported)"
            missing = expected - seen.keys()
            verify_cancelled.update(missing)
            outcomes.extend((task, "CANCELLED", "") for task in sorted(missing))
        if verify_cancelled:
            if not expected and (job.get("array") or len(outcomes) != 1 or verify_cancelled != {job["id"]}):
                return None, waiting
            states = {task: state for task, state, _ in outcomes}

            def confirmed(snapshot):
                # _inspect verifies identity and excludes live allocations.
                # Require exact task IDs, never a parent or compressed array row.
                matching = [r for r in snapshot if r.jid == job["id"]]
                return (verify_cancelled.issubset(r.task for r in matching)
                        and all(states.get(r.task) == r.state for r in matching))

            if not confirmed(rows):
                return None, waiting
            if deadline is None:
                raise_if_hitl_run_stop_requested()
            latest = self._queue(timeout=20 if deadline is None else self._cleanup_timeout(deadline, slots))
            if self._inspect(job, latest):
                return None, None
            if not confirmed(latest):
                return None, waiting
        if outcomes:
            return (outcomes, max(durations, default=None), max(ends, default=None), restarts), None
        return None, "Waiting for final results"

    def _save_accounting(self, job, outcomes, elapsed, finished, restarts, *, cancel_requested=False):
        state, reason = "COMPLETED", None
        # A cancelled sibling must not hide a failure. Break ties by task ID
        # without changing the original accounting evidence.
        problem = min(
            (row for row in outcomes if row[1] != "COMPLETED" or row[2] != "0:0"),
            key=lambda row: (row[1] == "CANCELLED", row[0]),
            default=None,
        )
        if problem:
            _, raw, code = problem
            state = "FAILED" if raw == "COMPLETED" else raw
            reason = state
            if state == "FAILED" and re.fullmatch(r"\d+:\d+", code):
                status, signal = code.split(":")
                if signal != "0":
                    reason = f"Process terminated by signal {signal}"
                elif status != "0":
                    reason = f"Process exited with code {status}"
        if cancel_requested and state == "CANCELLED":
            # Keep the restart notice for verified runtime cancellations.
            state, reason = "STOPPED", "Cancelled by runtime"
        extra = {}
        if job.get("recovery_notice_pending"):
            # A late scancel may have lost the race to normal completion.
            extra["recovery_notice_pending"] = any(raw == "CANCELLED" for _, raw, _ in outcomes)
        if job["kind"] == "scorer":
            extra["restarts"] = restarts
        elif job.get("interrupted_submission") and job.get("array") is not None:
            # A verified execution resolves a lost release reply, including
            # when preemption required a second accounting observation.
            extra["interrupted_submission"] = False
        self._save(job, done=True, state=state, reason=reason, outcomes=outcomes,
                   elapsed_seconds=elapsed, finished_at=finished, **extra)

    def _reconcile_preemption(self, job, rows, accounting, previous, *, deadline=None):
        """Return True if we verified either a live job or a final outcome."""
        # sacct may still show the previous attempt during a requeue. Require
        # matching polls separated by real time, without sleeping under lock.
        outcomes, elapsed, finished, restarts = accounting
        signature = (sorted(outcomes), elapsed, finished, restarts)
        now = time.monotonic()
        check = previous
        if check is None or check.signature != signature:
            siblings = frozenset((task, state) for task, state, _ in outcomes
                                 if state in TERMINAL and re.fullmatch(r"[0-9]+_[0-9]+", task))
            check = PreemptionCheck(signature, now, siblings)
        if any(row.jid == job["id"] and check.blocks(row) for row in rows):
            return False
        if now - check.first < POLL_SECONDS:
            self.preemption_checks[job["key"]] = check
            return False
        # A requeue could land between squeue and sacct.
        latest = self._queue(timeout=20 if deadline is None else self._cleanup_timeout(deadline))
        if self._inspect(job, latest):
            return True
        if any(row.jid == job["id"] and check.blocks(row) for row in latest):
            return False
        self._save_accounting(job, *accounting)
        return True

    def _refresh_job(self, job, rows):
        key = job["key"]
        # Discard evidence on a failed, missing or contradictory observation.
        previous = self.preemption_checks.pop(key, None)
        if self._inspect(job, rows):
            self.accounting_since.pop(key, None)
            return
        accounting, reason = self._read_accounting(job, rows)
        if accounting is None and reason is None:
            self.accounting_since.pop(key, None)
            return
        if accounting:
            if not any(state == "PREEMPTED" for _, state, _ in accounting[0]):
                self._save_accounting(job, *accounting)
                self.accounting_since.pop(key, None)
                return
            # Reconciliation can issue another queue query. Cleanup must still
            # be able to use the same helper after Stop.
            raise_if_hitl_run_stop_requested()
            if self._reconcile_preemption(job, rows, accounting, previous):
                self.accounting_since.pop(key, None)
                return
            reason = "Checking whether Slurm requeued the preempted job"
        start = self.accounting_since.setdefault(key, time.monotonic())
        if key not in self.preemption_checks and time.monotonic() - start > 120:
            raise SlurmError(f"No terminal accounting for {job['id']}. Check sacct before retrying.")
        if job["state"] != "ACCOUNTING":
            self._save(job, state="ACCOUNTING")
        self.observations[key] = dict(observed_at=utc_now(), reason=reason)

    def _refresh_jobs(self, jobs, *, phase_finish=False):
        """Under the service lock, return per-job errors for this observation only."""
        errors = {}
        pending = []
        for job in jobs:
            if job["done"]:
                continue
            if job["id"] and not job.get("interrupted_submission"):
                pending.append(job)
                continue
            # Lost sbatch responses leave held allocations. A failed lookup
            # blocks finish, but must not shut down monitoring of other jobs.
            raise_if_hitl_run_stop_requested()
            try:
                self.cancel(kind=job["kind"], key=job["key"], abort_on_failure=False)
            except SlurmError as exc:
                errors[job["key"]] = str(exc)

        if pending or phase_finish:
            # A shared queue failure invalidates the whole observation.
            raise_if_hitl_run_stop_requested()
            try:
                rows = self.check_workspace() if phase_finish else self._queue()
            except (SlurmError, OSError):
                self.preemption_checks.clear()
                raise_if_hitl_run_stop_requested()
                raise
            for job in pending:
                # On Stop, unwind the lock before starting another job's poll.
                raise_if_hitl_run_stop_requested()
                try:
                    self._refresh_job(job, rows)
                except (SlurmError, OSError) as exc:
                    errors[job["key"]] = str(exc) or type(exc).__name__
        # Stop can also arrive during the last poll, including an empty queue
        # check at phase finish. Never return a partial or stopped observation.
        raise_if_hitl_run_stop_requested()
        return errors

    def refresh(self, kind, *, phase_finish=False):
        with self.lock:
            jobs = [j for j in self.jobs.values() if j["kind"] == kind and not j["done"]]
            errors = self._refresh_jobs(jobs, phase_finish=phase_finish)
            if errors:
                if phase_finish:
                    raise SlurmError("Cannot verify all experiments. " + self.describe_jobs(
                        [j for j in jobs if not j["done"]], errors
                    ) + ". Retry monitoring before finishing.")
                raise SlurmError("; ".join(
                    f"{j['id'] or j['key']}: {errors[j['key']]}" for j in jobs if j["key"] in errors
                ))
            return [j for j in jobs if not j["done"]]

    @staticmethod
    def _cleanup_timeout(deadline, slots=1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SlurmError("Timed out waiting for cancellation")
        return min(20, remaining / slots)

    def _confirm_inactive(self, job, rows, sent, deadline, slots):
        """An absent allocation may be between executions of the same job."""
        token = job["key"]
        previous = self.preemption_checks.pop(token, None)
        accounting, _ = self._read_accounting(job, rows, deadline=deadline, slots=slots)
        if not accounting:
            return False
        if any(state == "PREEMPTED" for _, state, _ in accounting[0]):
            self._reconcile_preemption(job, rows, accounting, previous, deadline=deadline)
            # A successful reconciliation can also mean the job is live again.
            return job["done"]
        # A release may have succeeded despite a lost reply. Only a verified
        # layout and evidence beyond cancellation establish an execution.
        if job["kind"] == "experiment" and (
            not job.get("interrupted_submission")
            or (job.get("array") is not None
                and any(state != "CANCELLED" for _, state, _ in accounting[0]))
        ):
            # Even a successful scancel can race normal completion.
            self._save_accounting(job, *accounting, cancel_requested=token in sent)
            return True
        reason = "Cancelled by runtime" if token in sent else "Final outcome unavailable"
        if job.get("interrupted_submission"):
            reason = job.get("reason") or INTERRUPTED_REASON
        extra = {}
        if job.get("recovery_notice_pending"):
            extra["recovery_notice_pending"] = any(raw == "CANCELLED" for _, raw, _ in accounting[0])
        self._save(job, done=True, state="STOPPED" if token in sent else "INACTIVE",
                   reason=reason, **extra)
        return True

    def cancel(self, *, kind=None, key=None, abort_on_failure=True, recovery=False) -> None:
        """Cancel matching allocations and verify termination before returning."""
        with self.lock:
            jobs = [j for j in self.jobs.values() if not j["done"]
                    and (kind is None or j["kind"] == kind)
                    and (key is None or j["key"] == key)]
            if not jobs:
                return
            deadline = time.monotonic() + CLEANUP_SECONDS
            # One request per visible execution, including ambiguous replies.
            sent: dict[str, str | None] = {}
            absent = set()
            failures = []
            checks = 0
            while jobs:
                # A failed queue query invalidates the snapshot for every job.
                try:
                    rows = self._queue(timeout=self._cleanup_timeout(deadline))
                except (SlurmError, OSError) as exc:
                    for job in jobs:
                        self.preemption_checks.pop(job["key"], None)
                        reason = sent.get(job["key"])
                        detail = f"{reason}; {exc}" if reason else str(exc)
                        failures.append(f"{job['id'] or job['key']}: {detail}")
                    break

                checks += 1
                pending = []
                inactive = []
                for index, job in enumerate(jobs):
                    token = job["key"]
                    try:
                        previous = set(job["state"].split(","))
                        active = self._inspect(job, rows)
                        if active is None:
                            # Each remaining intent was absent in every snapshot.
                            # Release requires a durable ID.
                            if checks >= SUBMISSION_ABSENCE_CHECKS:
                                self._save(job, done=True, state="ABANDONED",
                                           reason=job.get("reason") or INTERRUPTED_REASON)
                            else:
                                pending.append(job)
                            continue
                        if not active:
                            absent.add(token)
                            inactive.append(job)
                            continue
                        # A request for the old execution may have raced a requeue,
                        # even when squeue never showed a gap between executions.
                        current = set(job["state"].split(","))
                        requeued = ("REQUEUED" in current - previous
                                    or "PREEMPTED" in previous - current)
                        if (token in absent or requeued) and job["state"] != "COMPLETING":
                            absent.discard(token)
                            sent.pop(token, None)
                        if sent.get(token) and job["state"] != "COMPLETING":
                            failures.append(f"{job['id']}: {sent[token]}")
                            continue
                        if token not in sent:
                            if recovery and job["kind"] == "experiment" and not job.get("recovery_notice_pending"):
                                # Persist before scancel, even if its reply or the next poll is lost.
                                self._save(job, recovery_notice_pending=True)
                            # Reserve time for later requests and a confirmation poll.
                            timeout = min(15, self._cleanup_timeout(deadline, len(jobs) - index + 1))
                            try:
                                self.command("scancel", "--job-name=neurico-" + token,
                                             job["id"], timeout=timeout)
                            except SlurmError as exc:
                                # A job can finish while scancel is in flight.
                                # Confirm on a fresh snapshot before reporting it.
                                sent[token] = str(exc)
                            else:
                                sent[token] = None
                        pending.append(job)
                    except (SlurmError, OSError) as exc:
                        # Leave this record unresolved for retry. Other verified
                        # jobs still need cancellation and termination checks.
                        self.preemption_checks.pop(token, None)
                        failures.append(f"{job['id'] or token}: {exc}")
                # Send all live cancellations before waiting for accounting.
                for index, job in enumerate(inactive):
                    try:
                        if not self._confirm_inactive(job, rows, sent, deadline, len(inactive) - index + 1):
                            pending.append(job)
                    except (SlurmError, OSError) as exc:
                        failures.append(f"{job['id']}: {exc}")
                jobs = pending
                if jobs:
                    time.sleep(min(3, max(0, deadline - time.monotonic())))

            if failures:
                detail = "; ".join(failures)
                error = SlurmError(f"Slurm cleanup pending for {detail}. Check the queue and retry.")
                if abort_on_failure and service_for(self.root) is self:
                    self.abort(error)
                raise error

    def submit(self, kind, script, *, key, stage, cwd=None, resources=(), metadata=None):
        with self.lock:
            raise_if_hitl_run_stop_requested()
            if self.closed or kind not in ("experiment", "scorer") or not re.fullmatch("[a-f0-9]{32}", key):
                raise SlurmError("Submission closed or invalid submission ID")
            if key in self.jobs:
                job = self.jobs[key]
                if (job["kind"] != kind or job["launch"] != self.launch
                        or job["script"] != str(script)):
                    raise SlurmError("Submission key is already in use")
                if not job["id"] or job.get("interrupted_submission"):
                    # Reconcile a lost reply or failed submission before
                    # allowing the worker to start a new attempt.
                    self.cancel(kind=kind, key=key)
                    if not job["id"] or job.get("interrupted_submission"):
                        raise SubmissionFailed(job, "This submission did not succeed.")
                return job
            cwd = Path(cwd or self.root).resolve()
            job = dict(version=2, launch=self.launch, workspace=str(self.root), cwd=str(cwd),
                       kind=kind, stage=stage, metadata=metadata or {}, user=self.user, cluster=self.cluster,
                       script=str(script), key=key, id="", state="SUBMITTING", done=False,
                       submitted_at=utc_now(), array=None)
            self._save(job)
            directory = self._directory(job)
            result = self.command(
                "sbatch", "--hold", "--parsable", "--job-name=neurico-" + key,
                f"--chdir={cwd}", f"--output={directory}/slurm_%A_%a.out",
                f"--error={directory}/slurm_%A_%a.err", *resources, str(script),
                cwd=cwd, check=False,
            )
            if result.returncode < 0:
                # Slurm may have accepted the held job before the client died.
                # Keep the intent live for the same reconciliation as a timeout.
                reason = f"sbatch terminated by signal {-result.returncode}"
                self._save(job, reason=reason)
                raise SlurmError(f"{reason}. Submission outcome unknown.")
            if result.returncode:
                reason = _diagnostic(result.stderr) or "Scheduler rejected the job"
                self._save(job, state="REJECTED", done=True, reason=reason)
                raise SubmissionFailed(job, reason)
            jid, _, cluster = result.stdout.strip().partition(";")
            if not jid.isdigit() or (cluster and cluster != self.cluster):
                raise SlurmError("Cannot verify sbatch response for neurico-" + key)
            self._save(job, id=jid, state="HELD")
            raise_if_hitl_run_stop_requested()
            try:
                if kind == "experiment":
                    tasks = self._held_job_tasks(job)
                    if tasks is None:
                        self._save(job, array=False)
                    else:
                        self._save(job, array=True, array_task_ids=tasks)
                    raise_if_hitl_run_stop_requested()
                self.command("scontrol", "release", jid)
            except (SlurmError, OSError) as exc:
                if kind == "scorer":
                    self.cancel(kind=kind, key=key)
                    raise
                # Preserve the failed attempt even if cancellation updates HELD
                # to a queue state or cleanup must continue on the next launch.
                job["interrupted_submission"] = True
                job["reason"] = ("Could not verify or save held Slurm job layout"
                                 if job["array"] is None
                                 else "Submission could not be completed")
                try:
                    self._save(job)
                finally:
                    self.cancel(kind=kind, key=key)
                if not job.get("interrupted_submission"):
                    return job
                raise SubmissionFailed(job, "Experiment submission failed.") from exc
            self._save(job, state="PENDING")
            return job

    def _experiment_jobs(self):
        return [job for job in self.jobs.values()
                if job["kind"] == "experiment" and job["launch"] == self.launch]

    def outstanding_experiments(self):
        """Snapshot for the handoff prompt. Only refresh can authorize a finish."""
        with self.lock:
            return [j for j in self._experiment_jobs() if not j["done"]]

    def describe_jobs(self, jobs, errors=None):
        """Compact last-known feedback. Never contact Slurm during a handoff."""
        lines = []
        if errors:
            jobs = sorted(jobs, key=lambda job: job["key"] not in errors)
        for job in jobs[:20]:
            info = self._summary(job, compact=True)
            label = f"{job['id'] or job['key']} ({info['state']})"
            details = [label, _diagnostic(Path(job.get("script", "")).name)[:80]]
            error = (errors or {}).get(job["key"])
            if error:
                details.append("verification failed: " + _diagnostic(error))
            elif info.get("reason"):
                details.append(info["reason"][:100])
            if info.get("elapsed_seconds") is not None:
                details.append(f"elapsed {info['elapsed_seconds']}s")
            lines.append(" ".join(details))
        if len(jobs) > 20:
            lines.append(f"{len(jobs) - 20} more (see hitl-slurm list)")
        return ", ".join(lines)

    def _summary(self, job, error=None, *, compact=False):
        fields = ("id", "key", "done", "script", "stage", "metadata")
        summary = {k: job[k] for k in fields}
        summary["state"] = worker_state(job)
        state = job["state"]
        summary["submitted_at"] = job.get("submitted_at")
        summary["reason"] = None
        if job["done"]:
            summary.update(reason=job.get("reason"), elapsed_seconds=job.get("elapsed_seconds"),
                           finished_at=job.get("finished_at"))
        else:
            summary.update(self.observations.get(job["key"], {}))
        if summary["state"] == "FAILED":
            summary["reason"] = summary["reason"] or (
                "Final outcome unavailable" if state == "INACTIVE" else state)
        elif state == "ACCOUNTING":
            summary["reason"] = summary["reason"] or "Waiting for final results"
        elif summary["state"] in {"PENDING", "RUNNING"} and state != summary["state"]:
            summary["reason"] = summary["reason"] or state
        if not compact and job.get("outcomes") and (
            summary["state"] == "FAILED" or (summary["state"] == "CANCELLED" and job.get("array"))
        ):
            summary["outcomes"] = job["outcomes"]
        summary["logs"] = str(self._directory(job).relative_to(self.root))
        if job["id"]:
            # Slurm expands %a to NO_VAL outside arrays. Unknown layouts
            # (including older submissions) get a pattern rather than a guess.
            ordinary = job.get("array") is False
            index = "4294967294" if ordinary else "*"
            prefix = f"{summary['logs']}/slurm_{job['id']}_{index}"
            summary["stdout" if ordinary else "stdout_pattern"] = prefix + ".out"
            summary["stderr" if ordinary else "stderr_pattern"] = prefix + ".err"
        if error:
            summary["error"] = error
        return summary

    def _validate_experiment_script(self, script: Path):
        if not script.is_relative_to(self.root) or not script.is_file():
            raise SlurmError("Expected a batch script in this workspace")
        for line in script.read_text().splitlines():
            # Slurm stops reading directives at the first executable line.
            line = line.lstrip()
            if line and not line.startswith("#"):
                break
            if line.startswith("#SLURM"):
                raise SlurmError("Replace deprecated #SLURM directives with #SBATCH before submission.")
            if not line.startswith("#SBATCH"):
                continue
            args = shlex.split(line[len("#SBATCH"):], comments=True)
            # Only no-argument short flags can precede W. In -JWorld, W is data.
            if any((arg == "--wait" or re.match(r"^-[HkOQsv]*W", arg))
                   and (i == 0 or args[i - 1] != "--comment")
                   for i, arg in enumerate(args)):
                raise SlurmError("Remove #SBATCH --wait or -W and use hitl-slurm wait JOB_ID after submission.")
            if re.search(r"\s(?:--clusters?\b|-M|hetjob\b)", line):
                raise SlurmError("Managed jobs must target one local Slurm cluster.")

    def worker_command(self, stage, payload, *, metadata):
        """Called under the service lock after validating the live invocation."""
        operation = payload.get("operation")
        if operation == "list":
            jobs = self._experiment_jobs()
            errors = self._refresh_jobs(jobs)
            result = {"active": [
                self._summary(j, errors.get(j["key"]), compact=True) for j in jobs if not j["done"]
            ]}
            if payload.get("all") is True:
                result["inactive"] = [
                    self._summary(j, compact=True) for j in reversed(jobs) if j["done"]
                ]
            return result
        if operation == "submit":
            script = (self.root / payload["script"]).resolve()
            # An existing key identifies an immutable submission. submit() checks
            # its launch, kind and resolved path and reconciles uncertain replies.
            if payload["key"] not in self.jobs:
                self._validate_experiment_script(script)
            try:
                job = self.submit("experiment", script, key=payload["key"], stage=stage,
                                  metadata=metadata)
            except SubmissionFailed as exc:
                return self._summary(exc.job)
        else:
            job = next((j for j in reversed(self._experiment_jobs())
                        if j["id"] and j["id"] == payload.get("id")), None)
            if not job:
                raise SlurmError("Unknown job for this worker")
            if operation == "cancel":
                self.cancel(kind="experiment", key=job["key"])
            elif operation == "status":
                errors = self._refresh_jobs([job])
                if errors:
                    raise SlurmError(errors[job["key"]])
            else:
                raise SlurmError("Unsupported Slurm operation")
        return self._summary(job)

    def score(self, cwd, cmd, timeout):
        try:
            return self._score(cwd, cmd, timeout)
        except (SlurmError, OSError, ValueError) as exc:
            error = SlurmError(f"Native Slurm scorer unavailable: {exc}")
            self.abort(error)
            raise error from exc

    def _score(self, cwd, cmd, timeout):
        key = uuid4().hex
        script = self.root / ".neurico" / "runs" / self.launch / "scorer" / (key + ".sh")
        if script.resolve() != script:
            raise SlurmError("Unexpected symlink in Slurm scorer path")
        script.parent.mkdir(parents=True, exist_ok=True)
        # Slurm reruns this script in the same worktree after a requeue.
        # Record the execution only after stale output has been removed.
        marker = script.with_suffix(".attempt")
        script.write_text(
            "#!/bin/bash\nset -e\n"
            f"cd -- {shlex.quote(str(cwd))}\n"
            "rm -f -- scoring/results.json\n"
            f'printf "%s\\n" "${{SLURM_RESTART_COUNT:-0}}" > {shlex.quote(str(marker))}\n'
            f"exec {shlex.join(cmd)}\n"
        )
        options = self.scorer_options
        if not any(opt.startswith("--time=") for opt in options):
            options += (f"--time={max(1, ((timeout or 600) + 59) // 60)}",)
        try:
            job = self.submit("scorer", script, key=key, stage="scorer", cwd=cwd,
                              resources=options, metadata={"resources": list(options)})
            while not job["done"]:
                if hitl_run_stop_requested():
                    return {"stopped": True, "return_code": None}
                try:
                    self.refresh("scorer")
                except HitlRunStopRequested:
                    return {"stopped": True, "return_code": None}
                if not job["done"]:
                    for _ in range(POLL_SECONDS * 4):
                        if hitl_run_stop_requested():
                            break
                        time.sleep(0.25)
            if hitl_run_stop_requested():
                return {"stopped": True, "return_code": None}
            result = _scorer_launch_result(job)
            # A requeued allocation may fail before the script even starts.
            # Nonzero exits can still supply valid JSON, so exit status alone
            # cannot establish which execution produced the file.
            try:
                started = marker.read_text(encoding="ascii").strip()
            except (OSError, UnicodeError):
                started = None
            if job.get("restarts") is None or started != str(job["restarts"]):
                if result["return_code"] == 0:
                    raise SlurmError(
                        f"Cannot verify the final execution of Slurm scoring job {job['id']}"
                    )
                result["results_unverified"] = True
            return result
        finally:
            self.cancel(kind="scorer", key=key)


def cleanup(work_dir, *, kind=None):
    with _workspace_cleanup(work_dir) if kind is None else nullcontext():
        service = service_for(work_dir)
        if service:
            service.cancel(kind=kind)
            if service.failure:
                raise service.failure
            if kind is None:
                service.check_workspace()


def check_scoring_interruption(work_dir):
    """Leave the existing prepared scoring handoff intact for recovery."""
    service = service_for(work_dir)
    if service:
        if service.failure:
            raise service.failure
        raise_if_hitl_run_stop_requested()


def _legacy_scorer_options() -> tuple[str, ...]:
    """Compatibility for launches without a structured or saved selection."""
    options = shlex.split(os.environ.get("NEURICO_DSI_SCORER_ARGS",
                          "--partition=general --gres=gpu:1 --cpus-per-task=8 --mem=32G"))
    if any(not re.fullmatch(r"--(partition|gres|cpus-per-task|mem|account|qos|constraint|time|exclude)=\S+", opt)
           for opt in options):
        raise SlurmError("Invalid NEURICO_DSI_SCORER_ARGS. Use --resource=value options.")
    return tuple(options)


@contextmanager
def managed_compute(work_dir, launch_id, backend, *, scorer_resources=None, scoring_enabled=True):
    """Keep ownership through all worker and scoring threads under the run lease."""
    root = Path(work_dir).resolve()
    service = NativeSlurm(root, launch_id)
    service.recover()
    previous = compute_state(root).get("backend", "local")
    if previous != backend and NATIVE in (previous, backend):
        from core.hitl_runtime_state import HitlRuntimeState, worker_command_requires_resume

        state = HitlRuntimeState(root)
        if (state.worker_continuation() or worker_command_requires_resume(state.pending_worker_command())
                or state.stage_planning_discussion_attachment()):
            raise SlurmError("Finish the pending HITL work with its original compute backend first.")
    if backend != NATIVE:
        if scorer_resources is not None:
            raise ValueError("Scoring resources require native Slurm.")
        if previous == NATIVE:
            atomic_write_json(hitl_run_control_dir(root) / "compute.json", {"backend": backend})
        if service.interrupted:
            _LOCAL_NOTICES[root] = service
        try:
            yield None
        finally:
            _LOCAL_NOTICES.pop(root, None)
        return
    if scoring_enabled:
        selection = (ScorerResources.parse(scorer_resources) if scorer_resources is not None
                     else ScorerResources.load(root))
        service.scorer_options = selection.arguments() if selection else _legacy_scorer_options()
    elif scorer_resources is not None:
        raise ValueError("Ordinary research does not use scoring resources.")
    for binary in ("sbatch", "scontrol", "squeue", "scancel", "sacct"):
        if not shutil.which(binary):
            raise SlurmError(f"Native Slurm requires {binary} on the controller host")
    if not service.cluster:
        service.connect()
    # Check controller access before launching a provider or modifying research files.
    service.check_workspace()
    service._publish()
    if scorer_resources is not None:
        selection.save(root)
    _SERVICES[root] = service
    try:
        yield service
    finally:
        try:
            service.close()
        finally:
            _SERVICES.pop(root, None)
