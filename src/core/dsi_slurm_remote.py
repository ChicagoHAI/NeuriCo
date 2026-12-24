"""Runtime lifecycle shell for dsi-cluster remote workspaces."""

from __future__ import annotations

from contextlib import contextmanager
import getpass
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import time
from typing import Any, Callable, Dict, Iterator, Optional

from core.compute_backend import get_runtime_compute_backend


REMOTE_WORKSPACE_INFO = "dsi_slurm_remote_workspace.json"
_VALID_WORKSPACE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


def is_dsi_slurm_backend(idea: Dict[str, Any]) -> bool:
    """Return True only when the runtime flag selects dsi-slurm (SSH) compute."""
    return get_runtime_compute_backend(idea) == "dsi-slurm"


def is_dsi_slurm_native_backend(idea: Dict[str, Any]) -> bool:
    """Return True when NeuriCo itself runs on the DSI cluster (no SSH/rsync)."""
    return get_runtime_compute_backend(idea) == "dsi-slurm-native"


def build_native_workspace_info(work_dir: Path) -> Dict[str, str]:
    """
    Workspace contract for dsi-slurm-native.

    The local workspace is already on the cluster's shared filesystem, so the
    "remote" root is the workspace itself. Runtime never creates or removes it.
    """
    return {
        "backend": "dsi-slurm-native",
        "ssh_host": "",
        "workspace_name": Path(work_dir).name,
        "remote_root": str(Path(work_dir).resolve()),
        "rsync_remote_root": "",
    }


def remote_workspace_info_path(work_dir: Path) -> Path:
    return Path(work_dir) / ".neurico" / REMOTE_WORKSPACE_INFO


def _remote_workspace_name(work_dir: Path) -> str:
    name = Path(work_dir).name.strip()
    if not name:
        raise ValueError("Cannot create dsi-cluster workspace for an unnamed local workspace")
    if not _VALID_WORKSPACE_NAME.fullmatch(name) or name in {".", ".."}:
        raise ValueError(
            "Invalid dsi-cluster workspace name: "
            f"{name!r}. Use only letters, numbers, '.', '_', and '-'."
        )
    return name


def build_remote_workspace_info(work_dir: Path) -> Dict[str, str]:
    """Build the provider-neutral remote workspace contract for the agent."""
    workspace_name = _remote_workspace_name(work_dir)
    remote_root = f"$HOME/neurico_workspaces/{workspace_name}"
    return {
        "backend": "dsi-slurm",
        "ssh_host": "login.ds",
        "workspace_name": workspace_name,
        "remote_root": remote_root,
        "rsync_remote_root": f"login.ds:~/neurico_workspaces/{workspace_name}/",
    }


def write_remote_workspace_info(work_dir: Path, info: Dict[str, str]) -> Path:
    path = remote_workspace_info_path(work_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    return path


def clear_remote_workspace_info(work_dir: Path) -> None:
    remote_workspace_info_path(work_dir).unlink(missing_ok=True)


def create_remote_workspace(
    work_dir: Path,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> Dict[str, str]:
    """
    Create the dsi-cluster remote workspace and record its location locally.

    Each dsi-slurm stage starts from a fresh runtime-owned remote root. If a
    previous stage left the deterministic root behind, remove it first and
    verify that it is gone before creating the new empty workspace.
    """
    info = build_remote_workspace_info(work_dir)
    quoted_name = shlex.quote(info["workspace_name"])
    command = (
        "set -euo pipefail; "
        'base="$HOME/neurico_workspaces"; '
        'mkdir -p "$base"; '
        f'root="$base"/{quoted_name}; '
        'rm -rf -- "$root"; '
        'if [ -e "$root" ]; then '
        'echo "Failed to remove stale dsi-cluster remote workspace before create: $root" >&2; '
        'find "$root" -maxdepth 3 -print >&2 || true; '
        "exit 18; "
        "fi; "
        'mkdir -p "$root"'
    )
    run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", info["ssh_host"], command],
        check=True,
        text=True,
        capture_output=True,
    )
    write_remote_workspace_info(work_dir, info)
    return info


def remove_remote_workspace(
    work_dir: Path,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> Optional[Dict[str, str]]:
    """Remove the recorded dsi-cluster remote workspace, then clear the record."""
    path = remote_workspace_info_path(work_dir)
    if not path.exists():
        return None

    info = json.loads(path.read_text(encoding="utf-8"))
    quoted_name = shlex.quote(info["workspace_name"])
    command = (
        "set -euo pipefail; "
        'base="$HOME/neurico_workspaces"; '
        f'root="$base"/{quoted_name}; '
        'rm -rf -- "$root"; '
        'if [ -e "$root" ]; then '
        'echo "Failed to remove dsi-cluster remote workspace after stage: $root" >&2; '
        'find "$root" -maxdepth 3 -print >&2 || true; '
        "exit 18; "
        "fi"
    )
    run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", info["ssh_host"], command],
        check=True,
        text=True,
        capture_output=True,
    )
    clear_remote_workspace_info(work_dir)
    return info


@contextmanager
def dsi_slurm_remote_workspace(
    idea: Dict[str, Any],
    work_dir: Path,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> Iterator[Optional[Dict[str, str]]]:
    """
    Runtime lifecycle shell for dsi-slurm stages.

    No-op unless --compute-backend is dsi-slurm or dsi-slurm-native. The native
    backend yields the workspace itself and never creates or removes anything.
    """
    if is_dsi_slurm_native_backend(idea):
        yield build_native_workspace_info(work_dir)
        return

    if not is_dsi_slurm_backend(idea):
        yield None
        return

    info = create_remote_workspace(work_dir, run=run)
    try:
        yield info
    finally:
        try:
            remove_remote_workspace(work_dir, run=run)
        except Exception as exc:
            print(f"Warning: failed to remove dsi-cluster remote workspace: {exc}")


def _job_ids_from_artifacts(work_dir: Path) -> list:
    root = Path(work_dir) / "dsi-slurm-artifacts"
    if not root.is_dir():
        return []
    return sorted(
        child.name for child in root.iterdir()
        if child.is_dir() and re.fullmatch(r"[0-9]+", child.name)
    )


class StaleSlurmJobsError(RuntimeError):
    """Stale Slurm jobs from an interrupted attempt could not be confirmed stopped."""

    def __init__(self, job_ids: list, detail: str):
        self.job_ids = list(job_ids)
        super().__init__(
            "Could not confirm that Slurm job(s) from the interrupted attempt have "
            f"stopped: {', '.join(self.job_ids)} ({detail}). Their bundles are kept in "
            "dsi-slurm-artifacts/ so --continue-recover can retry. Check with "
            f"`squeue --states=all --jobs={','.join(self.job_ids)}`, cancel them with "
            f"`scancel {' '.join(self.job_ids)}` if needed, then rerun --continue-recover."
        )


def _slurm_argv(idea: Dict[str, Any], argv: list) -> list:
    """Run a Slurm command locally (native) or on login.ds over SSH (dsi-slurm)."""
    if is_dsi_slurm_backend(idea):
        return [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20",
            "login.ds", " ".join(shlex.quote(part) for part in argv),
        ]
    return list(argv)


# Job states after which a job can no longer run or write (see squeue(1),
# JOB STATE CODES). Anything else, including SUSPENDED, STOPPED, requeue-held
# states and states this list does not know, counts as still active.
_SLURM_TERMINAL_STATES = frozenset({
    "BOOT_FAIL", "CANCELLED", "COMPLETED", "DEADLINE", "FAILED",
    "NODE_FAIL", "OUT_OF_MEMORY", "PREEMPTED", "REVOKED", "TIMEOUT",
})


def _queued_job_ids(
    idea: Dict[str, Any],
    run: Callable[..., subprocess.CompletedProcess],
) -> Optional[set]:
    """Return the base IDs of this user's jobs squeue still reports as active, or None on failure.

    squeue -j errors on job IDs Slurm has already purged, so list the user's
    jobs instead and match base IDs (array tasks print as ``<id>_<task>``).
    Plain squeue only shows pending, running and completing jobs, hiding
    suspended, stopped and requeue-held ones that may still run, so ask for
    every state and treat only terminal states as gone.
    """
    if is_dsi_slurm_backend(idea):
        argv = [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20",
            "login.ds", 'squeue -h -u "$USER" --states=all -o "%i %T"',
        ]
    else:
        argv = ["squeue", "-h", "-u", getpass.getuser(), "--states=all", "-o", "%i %T"]
    try:
        result = run(argv, check=False, text=True, capture_output=True)
    except Exception:
        return None
    if getattr(result, "returncode", 1) != 0:
        return None
    active = set()
    for line in (getattr(result, "stdout", "") or "").splitlines():
        fields = line.split()
        if not fields:
            continue
        state = fields[1].upper() if len(fields) > 1 else ""
        if state not in _SLURM_TERMINAL_STATES:
            active.add(fields[0].split("_", 1)[0])
    return active


def cancel_stale_dsi_slurm_jobs(
    idea: Dict[str, Any],
    work_dir: Path,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sleep: Callable[[float], None] = time.sleep,
    confirm_timeout: float = 60.0,
    poll_interval: float = 3.0,
) -> list:
    """
    Cancel Slurm jobs left behind by an interrupted attempt.

    Jobs are discovered from the workspace's un-archived
    ``dsi-slurm-artifacts/<JOB_ID>/`` bundles. After scancel, squeue must
    confirm each job is gone (absent or in a terminal state) before its
    bundle is moved into
    ``logs/interrupted/`` (so it neither blocks --continue-recover nor leaks
    into the next attempt). A bundle whose job cannot be confirmed stopped
    (scancel or squeue failed, or the job is still queued, running,
    suspended or otherwise not finished) stays in place and
    StaleSlurmJobsError is raised, so recovery never starts a new attempt
    while an old job may still write into the workspace, and a later
    recovery can retry. Returns the job IDs confirmed stopped.
    """
    from core.dsi_slurm_artifacts import DSI_SLURM_ARTIFACTS_DIR, move_dsi_slurm_artifacts

    if not (is_dsi_slurm_backend(idea) or is_dsi_slurm_native_backend(idea)):
        return []
    work_dir = Path(work_dir)
    archive = work_dir / "logs" / "interrupted" / DSI_SLURM_ARTIFACTS_DIR
    job_ids = _job_ids_from_artifacts(work_dir)
    if not job_ids:
        try:
            move_dsi_slurm_artifacts(work_dir, archive)
        except Exception as exc:
            print(f"Warning: failed to archive stale dsi-slurm-artifacts: {exc}")
        return []

    scancel_error = ""
    try:
        result = run(_slurm_argv(idea, ["scancel", *job_ids]), check=False, text=True, capture_output=True)
        if getattr(result, "returncode", 1) != 0:
            # scancel also fails for jobs that already finished; squeue decides.
            scancel_error = (getattr(result, "stderr", "") or "").strip() or (
                f"scancel exited {result.returncode}"
            )
    except Exception as exc:
        scancel_error = str(exc)

    deadline = time.monotonic() + confirm_timeout
    remaining: Optional[set] = None
    while True:
        queued = _queued_job_ids(idea, run)
        remaining = None if queued is None else {job for job in job_ids if job in queued}
        if remaining == set() or time.monotonic() >= deadline:
            break
        sleep(poll_interval)

    stopped = [] if remaining is None else [job for job in job_ids if job not in remaining]
    try:
        if len(stopped) == len(job_ids):
            move_dsi_slurm_artifacts(work_dir, archive)
        else:
            for job in stopped:
                target = archive / job
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.rmtree(target, ignore_errors=True)
                shutil.move(str(work_dir / DSI_SLURM_ARTIFACTS_DIR / job), str(target))
    except Exception as exc:
        print(f"Warning: failed to archive stale dsi-slurm-artifacts: {exc}")

    if stopped:
        print(f"⚠️  Cancelled stale Slurm job(s) from interrupted attempt: {', '.join(stopped)}")
    unconfirmed = [job for job in job_ids if job not in stopped]
    if unconfirmed:
        if remaining is None:
            detail = "squeue failed"
        else:
            detail = f"still active in squeue after {confirm_timeout:g}s"
        if scancel_error:
            detail += f"; scancel: {scancel_error}"
        raise StaleSlurmJobsError(unconfirmed, detail)
    return stopped
