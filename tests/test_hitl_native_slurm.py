"""Managed native execution, launch handoff and recovery with a fake scheduler."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cli import hitl_run_worker as worker
from cli.hitl_launcher import HitlRunController, workspace_for_idea
from core import native_slurm as slurm
from core.autoresearch import CheckpointManager
from core.hitl import HitlRuntime, HitlValidationError
from core.hitl_frontier import HitlFrontierStore
from core.hitl_paths import hitl_launch_requests_dir
from core.hitl_scoring_workspace import HitlScoringWorkspaceError, run_isolated_scorer
from core.hitl_stage_runtime import run_worker_with_replacements
from core.hitl_workspace_guard import HitlWorkspaceWriteGuard
from core.idea_manager import IdeaManager
from core.pipeline_orchestrator import PipelineState
from core.scorer import run_scorer
from core.scoring_seal import seal_scoring_files
from core.slurm_resources import ScorerResources


def without_observation_time(rows):
    return [{k: v for k, v in row.items() if k != "observed_at"} for row in rows]


@pytest.mark.parametrize("interface", ["cli", "web"])
@pytest.mark.parametrize("policy", ["auto", "full"])
@pytest.mark.parametrize("workflow", ["ordinary", "autoresearch"])
@pytest.mark.parametrize("focused", [False, True])
def test_managed_launch(tmp_path, monkeypatch, interface, policy, workflow, focused):
    monkeypatch.setenv("NEURICO_HITL_DOCKER_HANDOFF", "1")
    monkeypatch.setenv("NEURICO_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("NEURICO_IDEAS", str(tmp_path / "ideas"))
    idea = IdeaManager(tmp_path / "ideas").submit_idea({"idea": {
        "title": "Check handoff", "domain": "general",
        "hypothesis": "Measure the stability of medians and means across test sets.",
    }})
    work = workspace_for_idea(ROOT, idea)
    work.mkdir(exist_ok=True, parents=True)
    launcher = HitlRunController(idea_id=idea, work_dir=work, project_root=ROOT,
                                 host=object(), interface=interface)
    for mode in ("fresh", "continue"):
        options = dict(provider="codex", workflow=workflow, hitl_mode=policy, iterations=3)
        resources = ScorerResources(gpu_type="a100", gpu_count=2 if mode == "fresh" else 1)
        if workflow == "autoresearch":
            options["scorer_resources"] = resources.to_dict()
        if workflow == "autoresearch" and focused:
            options.update(proposal_mode="collaborative", participant_count=4, discussion_rounds=2,
                           planning_mode="collaborative", planning_participant_count=3,
                           planning_discussion_rounds=2)
        if mode == "fresh":
            options.update(compute_backend=slurm.NATIVE, focused_autoresearch=focused)
        else:
            slurm.NativeSlurm(work, "first")._publish()
            if workflow == "ordinary":
                state = PipelineState(work, workflow="ordinary", focused_autoresearch=focused)
                state.start_stage("experiment_runner")
            else:
                PipelineState(work, focused_autoresearch=focused)
                HitlFrontierStore(work).initialize_root(
                    node_sha="a" * 40, plan_text="baseline", objective_score={},
                    reason_for_acceptance="initial",
                )
        response = launcher.launch(options)
        assert response["mode"] == mode
        request, = hitl_launch_requests_dir(tmp_path).glob("request.*.json")
        data = worker._load_request(request)
        if workflow == "ordinary":
            assert data["version"] == 8 and "scorer_resources" not in data
        else:
            assert data["version"] == 9 and data["scorer_resources"] == resources.to_dict()
        if workflow == "autoresearch" and focused:
            assert data["planning_mode"] == data["proposal_mode"] == "collaborative"
        runner = Mock()
        runner.run_research.return_value = {"success": True}
        with (patch.object(worker, "ResearchRunner", return_value=runner),
              patch.object(sys, "argv", ["worker", "--request", str(request)]),
              patch.object(worker, "_load_project_environment", return_value=None),
              patch.object(worker.signal, "signal"), patch.dict(os.environ)):
            assert worker.main() == 0
        args = runner.run_research.call_args.kwargs
        field = "hitl_research"
        if workflow == "autoresearch":
            field = "hitl_autoresearch" if mode == "fresh" else "hitl_continue_autoresearch"
        assert args["hitl_mode"] == policy and args[field] == interface
        assert args["compute_backend"] == slurm.NATIVE
        assert args["scorer_resources"] == options.get("scorer_resources")
        assert args["focused_autoresearch"] is focused


class Scheduler:
    def __init__(self):
        self.live = {}
        self.history = {}
        self.calls = []
        self.offline = False
        self.lose_response = False
        self.reasons = {}
        self.elapsed = {}
        self.timing = {}
        self.restarts = {}
        self.cancelled = set()
        self.array_ids = {}
        self.array_results = {}
        self.score_state = "COMPLETED"
        self.score_exit = "0:0"
        self.score_output = b'{"score": 0.75}'
        self.keep_scorer = False

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        binary = argv[0]
        output = ""
        assert "NEURICO_HITL_TOKEN" not in kwargs["env"]
        if binary == "scontrol" and argv[1] == "show":
            output = "ClusterName = test\n"
        elif binary == "squeue":
            assert "--states=all" in argv
            if self.offline:
                return subprocess.CompletedProcess(argv, 1, "", "offline")
            if "--array" in argv:
                jid = next(arg.split("=")[1] for arg in argv if arg.startswith("--jobs="))
                name, state, cwd = self.live[jid]
                assert argv[-1] == "%F|%K|%j|%T|%Z"
                indices = self.array_ids.get(jid, ["N/A"])
                output = "".join(f"{jid}|{i}|{name}|{state}|{cwd}\n" for i in indices)
                return subprocess.CompletedProcess(argv, 0, output, "")
            assert "%i|%j|%T|%M|%r|%Z" in argv
            output = "".join(f"{i}|{name}|{state}|{self.elapsed.get(i, '0:00')}|"
                             f"{self.reasons.get(i, 'None')}|{cwd}\n"
                             for i, (name, state, cwd) in self.live.items())
        elif binary == "sbatch":
            assert "--hold" in argv and "--parsable" in argv
            name = next(a.split("=", 1)[1] for a in argv if a.startswith("--job-name="))
            directory = Path(next(a.split("=", 1)[1] for a in argv if a.startswith("--output="))).parent
            record = json.loads((directory / "job.json").read_text())
            assert record["state"] == "SUBMITTING"
            jid = str(100 + len(self.history))
            self.history[jid] = directory
            self.live[jid] = (name, "PENDING", str(kwargs["cwd"]))
            if self.lose_response:
                raise subprocess.TimeoutExpired(argv, 20)
            output = jid + ";test\n"
        elif binary == "scontrol":
            jid = argv[-1]
            record = json.loads((self.history[jid] / "job.json").read_text())
            assert record["id"] == jid and record["state"] == "HELD"
            if record["kind"] == "experiment":
                assert record["array"] is (jid in self.array_ids)
            if record.get("array"):
                assert record["array_task_ids"] == sorted(self.array_ids[jid])
            else:
                assert "array_task_ids" not in record
            if record["kind"] == "scorer" and not self.keep_scorer:
                cwd = Path(record["cwd"])
                assert cwd != Path(record["workspace"])
                assert "eval.py" in Path(record["script"]).read_text()
                Path(record["script"]).with_suffix(".attempt").write_text("0\n")
                if self.score_output is not None:
                    (cwd / "scoring/results.json").write_bytes(self.score_output)
                self.live.pop(jid)
        elif binary == "scancel":
            jid = argv[-1]
            targets = [task for task in self.live if task.split("_")[0] == jid]
            assert targets
            for task in targets:
                assert "--job-name=" + self.live[task][0] in argv
                self.live.pop(task)
            self.cancelled.add(jid)
        elif binary == "sacct":
            jid = argv[argv.index("-j") + 1]
            record = json.loads((self.history[jid] / "job.json").read_text())
            scorer = record.get("kind", record.get("owner")) == "scorer"
            assert argv[-1].endswith(",ElapsedRaw,End,Restarts" if scorer else ",ElapsedRaw,End")
            restart = f"|{self.restarts.get(jid, 0)}" if scorer else ""
            state = "CANCELLED" if jid in self.cancelled else self.score_state
            output = (f"{jid}|neurico-{self.history[jid].name}|{state}|{self.score_exit}"
                      f"|{self.timing.get(jid, '0|Unknown')}{restart}\n")
            if "--array" in argv:
                rows = self.array_results.get(jid, [(i, state, self.score_exit) for i in self.array_ids[jid]])
                output = "".join(
                    f"{jid}_{i}|neurico-{self.history[jid].name}|{status}|{code}|"
                    f"{self.timing.get(jid, '0|Unknown')}\n" for i, status, code in rows
                )
            else:
                assert "array_task_ids" not in record
        else:
            pytest.fail(str(argv))
        return subprocess.CompletedProcess(argv, 0, output, "")


@pytest.fixture
def scheduler(tmp_path, monkeypatch):
    fake = Scheduler()
    original = slurm.NativeSlurm.__init__

    def start(self, workspace, launch_id):
        original(self, workspace, launch_id, run=fake)

    monkeypatch.setattr(slurm.NativeSlurm, "__init__", start)
    monkeypatch.setattr(slurm, "shutil", Mock(which=lambda name: name))
    monkeypatch.setattr(slurm, "time", Mock(monotonic=slurm.time.monotonic))
    (tmp_path / "job.sh").write_text("#!/bin/bash\ntrue\n")
    return fake


@pytest.mark.parametrize("mode", ["auto", "full"])
def test_worker_commands_and_phase_gate(tmp_path, scheduler, mode, monkeypatch):
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE):
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="plan")
        try:
            command = runtime.paths.tool_bin_dir / "hitl-slurm"
            assert not command.exists()
            runtime.begin_slurm_worker("test")
            runtime.transition_worker_stage("execution")
            assert command.is_file()
            before = HitlWorkspaceWriteGuard.public_fingerprint(tmp_path)

            def invoke(*args):
                return json.loads(subprocess.check_output(
                    [str(command), *args], env=runtime.idea_tool_env(), cwd=tmp_path,
                    timeout=10, text=True,
                ))

            key = uuid4().hex
            job = invoke("submit", "job.sh", "--key", key)
            assert job == invoke("submit", "job.sh", "--key", key)
            assert len(scheduler.live) == 1
            assert HitlWorkspaceWriteGuard.public_fingerprint(tmp_path) == before
            accepted = Mock(return_value={"final": True})
            monkeypatch.setattr(runtime, "_finish_tool_phase_locked", accepted)
            name, _, cwd = scheduler.live.pop(job["id"])
            scheduler.live["100_1"] = name, "COMPLETED", cwd
            scheduler.live["100_2"] = name, "SUSPENDED", cwd
            with pytest.raises(HitlValidationError, match="100"):
                runtime.finish_tool_phase({}, invocation=runtime._slurm_owner)
            accepted.assert_not_called()
            paused = invoke("status", "100")
            assert paused["state"] == "PENDING" and paused["reason"] == "SUSPENDED"
            assert not any(a[0] == "scancel" for a in scheduler.calls)
            scheduler.live.clear()
            assert invoke("wait", "100")["state"] == "COMPLETED"
            assert runtime.finish_tool_phase({}, invocation=runtime._slurm_owner)["final"]
            accepted.assert_called_once()
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
def test_monitoring_is_independent_but_finish_requires_every_job(
    tmp_path, scheduler, monkeypatch, mode, focused,
):
    PipelineState(tmp_path, focused_autoresearch=focused)
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")
        accepted = Mock(return_value={"final": True})
        monkeypatch.setattr(runtime, "_finish_tool_phase_locked", accepted)

        def invoke(*args, error=None):
            proc = subprocess.run(["hitl-slurm", *args], env=runtime.idea_tool_env(),
                                  cwd=tmp_path, timeout=10, text=True, capture_output=True)
            if error:
                assert proc.returncode != 0 and error in proc.stdout + proc.stderr
                return
            assert proc.returncode == 0, (proc.stdout, proc.stderr)
            return json.loads(proc.stdout)

        def finish():
            return runtime.finish_tool_phase({"summary": "ready"}, invocation=runtime._slurm_owner)

        def accounting(argv, **kwargs):
            if argv[0] == "sacct" and "102" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "accounting unavailable")
            return scheduler(argv, **kwargs)

        try:
            for _ in range(5):
                runtime.slurm_command(dict(operation="submit", script="job.sh",
                                           key=uuid4().hex, owner=runtime._slurm_owner))
            runtime.end_slurm_worker()
            runtime.begin_slurm_worker("continue", replacement=True)
            original = scheduler.live["100"]
            scheduler.live["100"] = ("foreign", "RUNNING", "/elsewhere")
            scheduler.live.pop("101")
            scheduler.live.pop("102")
            scheduler.live.pop("104")
            name, _, cwd = scheduler.live["103"]
            scheduler.live["103"] = (name, "RUNNING", cwd)
            service.run = accounting
            assert invoke("status", "103")["state"] == "RUNNING"
            assert invoke("wait", "101")["state"] == "COMPLETED"
            assert [a[a.index("-j") + 1] for a in scheduler.calls if a[0] == "sacct"] == ["101"]
            invoke("status", "100", error="Conflicting")
            invoke("wait", "102", error="accounting unavailable")
            with pytest.raises(HitlValidationError, match="100") as blocked:
                finish()
            assert "102" in str(blocked.value)
            assert json.loads((scheduler.history["104"] / "job.json").read_text())["done"]
            history = invoke("list", "--all")
            active = {job["id"]: job for job in history["active"]}
            assert set(active) == {"100", "102", "103"}
            assert "Conflicting" in active["100"]["error"]
            assert "accounting unavailable" in active["102"]["error"]
            assert "error" not in active["103"] and active["103"]["state"] == "RUNNING"
            assert [job["id"] for job in history["inactive"]] == ["104", "101"]
            assert without_observation_time(invoke("list")["active"]) == without_observation_time(history["active"])
            scheduler.offline = True
            invoke("list", error="offline")
            invoke("status", "103", error="offline")
            assert invoke("wait", "101")["done"]
            with pytest.raises(HitlValidationError, match="offline"):
                finish()
            scheduler.offline = False
            scheduler.live["100"] = original
            service.run = scheduler
            assert all("error" not in j for j in invoke("list")["active"])
            scheduler.live.pop("100")
            with pytest.raises(HitlValidationError, match="103"):
                finish()
            accepted.assert_not_called()
            scheduler.live.pop("103")
            assert finish()["final"]
            accepted.assert_called_once()
            assert not any(a[0] == "scancel" for a in scheduler.calls)
        finally:
            scheduler.offline = False
            scheduler.live.clear()
            service.run = scheduler
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("problem", ["ambiguous_submission", "accounting_timeout", "record_write"])
def test_monitoring_failure_clears_on_verified_retry(tmp_path, scheduler, problem):
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        if problem == "ambiguous_submission":
            path = interrupted_intent(service)
            key = json.loads(path.read_text())["key"]
            scheduler.live["301"] = scheduler.live["302"] = (
                "neurico-" + key, "PENDING", str(tmp_path),
            )
        else:
            key = uuid4().hex
            job = service.submit("experiment", "job.sh", stage="execution", key=key)
            scheduler.live.pop(job["id"])
            if problem == "accounting_timeout":
                service.accounting_since[key] = slurm.time.monotonic() - 121

        healthy = service.submit("experiment", "job.sh", stage="execution", key=uuid4().hex)
        scheduler.live.pop(healthy["id"])
        original_save = service._save

        def save(job, **changes):
            if job["key"] == key and problem == "record_write":
                raise OSError("cannot save record")
            original_save(job, **changes)

        def accounting(argv, **kwargs):
            if problem == "accounting_timeout" and argv[0] == "sacct" and "100" in argv:
                return subprocess.CompletedProcess(argv, 0, "", "")
            return scheduler(argv, **kwargs)

        def monitor(operation, **kwargs):
            return service.worker_command("execution", dict(operation=operation, **kwargs), metadata={})

        with patch.object(service, "_save", save), patch.object(service, "run", accounting):
            history = monitor("list", all=True)
            failed, = history["active"]
            assert failed["key"] == key and failed["error"] and not failed["done"]
            assert history["inactive"] == [monitor("status", id=healthy["id"])]
            with pytest.raises(slurm.SlurmError):
                service.refresh("experiment", phase_finish=True)
            assert not service.closed and service.failure is None
            assert not any(a[0] == "scancel" for a in scheduler.calls)
        scheduler.live.clear()
        assert monitor("list") == {"active": []}
        assert all("error" not in j for j in monitor("list", all=True)["inactive"])
        assert service.refresh("experiment", phase_finish=True) == []


def test_list_all_includes_full_launch_history_only(tmp_path, scheduler):
    previous = slurm.NativeSlurm(tmp_path, "previous")
    previous.connect()
    previous.submit("experiment", "job.sh", stage="resource_finder", key=uuid4().hex)
    with slurm.managed_compute(tmp_path, "current", slurm.NATIVE) as service:
        # Recovery leaves a cancelled job in the registry from another launch.
        assert len(service.jobs) == 1 and not scheduler.live
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object())
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        try:
            runtime.begin_slurm_worker("work")

            def listing(*flags):
                return json.loads(subprocess.check_output(
                    ["hitl-slurm", "list", *flags], env=runtime.idea_tool_env(),
                    cwd=tmp_path, timeout=10, text=True,
                ))

            assert listing() == {"ok": True, "active": []}
            assert listing("--all") == {"ok": True, "active": [], "inactive": []}
            finished = []
            for stage in ("resource_finder", "rule_maker"):
                for _ in range(6):
                    job = service.submit("experiment", "job.sh", stage=stage, key=uuid4().hex)
                    finished.append(job["id"])
                    scheduler.live.pop(job["id"])
            service.refresh("experiment")
            active = service.submit("experiment", "job.sh", stage="experiment_runner", key=uuid4().hex)
            current = listing()
            assert set(current) == {"ok", "active"}
            assert [job["id"] for job in current["active"]] == [active["id"]]
            history = listing("--all")
            assert without_observation_time(history["active"]) == without_observation_time(current["active"])
            assert [job["id"] for job in history["inactive"]] == finished[::-1]
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("mode", ["auto", "full"])
def test_launch_exception_abandons_experiments_but_leaves_scorer(tmp_path, scheduler, mode):
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "rule_maker", manager=object(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        scheduler.keep_scorer = True
        service.submit("scorer", "job.sh", stage="scorer", key=uuid4().hex)
        payload = {"operation": "submit", "script": "job.sh", "key": uuid4().hex}

        def launch(prompt, prefix, **kwargs):
            assert "hitl-slurm submit" in prompt
            payload["owner"] = runtime.idea_tool_env()["NEURICO_SLURM_OWNER"]
            runtime.slurm_command(payload)
            raise RuntimeError("provider disconnected")

        try:
            with pytest.raises(RuntimeError, match="disconnected"):
                run_worker_with_replacements(runtime=runtime, launch_worker=launch,
                    prompt="restored prompt", log_prefix="repair", phase="execution",
                    worker_name="rule_maker")
            assert list(scheduler.live) == ["100"]
            with pytest.raises(HitlValidationError, match="expired"):
                runtime.slurm_command(payload)
        finally:
            runtime.clear_idea_tool_context()
    assert not scheduler.live


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("reason", ["interface", "budget_exhausted"])
def test_stop_during_replacement_cancels_inherited_job(tmp_path, scheduler, mode, reason):
    from core.hitl_run_control import (
        activate_hitl_run_stop_control, HitlRunStopControl, HitlRunStopRequested,
    )

    control = HitlRunStopControl(tmp_path, "run")
    with activate_hitl_run_stop_control(control), slurm.managed_compute(
        tmp_path, "run", slurm.NATIVE
    ) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        owners = []

        def launch(prompt, prefix, *, record_continuation):
            owner = runtime.idea_tool_env()["NEURICO_SLURM_OWNER"]
            owners.append(owner)
            if record_continuation:
                runtime.register_worker_prompt(prompt)
                runtime.slurm_command(dict(operation="submit", script="job.sh",
                                           key=uuid4().hex, owner=owner))
                return {"success": False, "background_processes_terminated": True}
            assert "100" in prompt and "100" in scheduler.live
            control.request(requested_by=reason)
            return {"success": False}

        try:
            with pytest.raises(HitlRunStopRequested):
                run_worker_with_replacements(
                    runtime=runtime, launch_worker=launch, prompt="Run the experiment",
                    log_prefix="test", phase="execution", worker_name="experiment_runner",
                )
            assert len(owners) == 2 and owners[0] != owners[1]
            assert not scheduler.live and not service.outstanding_experiments()
            assert sum(c[0] == "scancel" for c in scheduler.calls) == 1
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("lost", [False, True])
def test_restart_before_backend_change(tmp_path, scheduler, lost):
    old = slurm.NativeSlurm(tmp_path, "previous")
    old.connect()
    scheduler.lose_response = lost
    try:
        old.submit("experiment", "job.sh", stage="experiment_runner", key=uuid4().hex)
    except slurm.SlurmError:
        assert lost
    scheduler.live["789"] = ("unrelated", "RUNNING", "/another/workspace")
    assert slurm.managed_backend(tmp_path, None) == slurm.NATIVE
    scheduler.offline = True
    with pytest.raises(slurm.SlurmError, match="cleanup pending"):
        with slurm.managed_compute(tmp_path, "restart", "local"):
            pytest.fail("must not recover during a scheduler outage")
    scheduler.offline = False
    with slurm.managed_compute(tmp_path, "retry", "local"):
        assert list(scheduler.live) == ["789"]
    assert slurm.managed_backend(tmp_path, None) == "local"
    assert json.loads((scheduler.history["100"] / "job.json").read_text())["done"]
    slurm.NativeSlurm(tmp_path, "again").recover()
    assert sum(args[0] == "scancel" for args in scheduler.calls) == 1


def interrupted_intent(service, kind="experiment"):
    """Crash after the durable intent and before sbatch can receive it."""
    key = uuid4().hex
    with patch.object(service, "command", side_effect=InterruptedError("before sbatch")):
        with pytest.raises(InterruptedError, match="before sbatch"):
            service.submit(kind, "job.sh", stage=kind, key=key)
    return service._directory(service.jobs[key]) / "job.json"


@pytest.mark.parametrize("kind", ["experiment", "scorer"])
@pytest.mark.parametrize("backend", ["local", slurm.NATIVE])
def test_restart_abandons_unsubmitted_intent(tmp_path, scheduler, kind, backend):
    old = slurm.NativeSlurm(tmp_path, "previous")
    old.connect()
    path = interrupted_intent(old, kind)
    scheduler.live["789"] = ("unrelated", "RUNNING", "/other")
    with slurm.managed_compute(tmp_path, "restart", backend):
        record = json.loads(path.read_text())
        assert record["done"] and record["state"] == "ABANDONED" and not record["id"]
        assert not slurm.compute_state(tmp_path).get("jobs")
    assert slurm.time.sleep.call_count == 2
    slurm.NativeSlurm(tmp_path, "again").recover()
    assert slurm.time.sleep.call_count == 2
    assert list(scheduler.live) == ["789"]
    assert {a[0] for a in scheduler.calls} <= {"scontrol", "squeue"}
    assert not any(a[:2] == ["scontrol", "release"] for a in scheduler.calls)


@pytest.mark.parametrize("kind", ["experiment", "scorer"])
def test_held_job_appears_on_last_check(tmp_path, scheduler, kind):
    old = slurm.NativeSlurm(tmp_path, "previous")
    old.connect()
    scheduler.lose_response = True
    with pytest.raises(slurm.SlurmError, match="timed out"):
        old.submit(kind, "job.sh", stage=kind, key=uuid4().hex)
    restart = slurm.NativeSlurm(tmp_path, "restart")
    queue = restart._queue
    with patch.object(restart, "_queue", side_effect=[[], [], queue(), [], []]) as poll:
        restart.recover()
    assert poll.call_count == 5  # two misses, discovery, confirmation, workspace check
    record = json.loads((scheduler.history["100"] / "job.json").read_text())
    assert record["id"] == "100" and record["state"] == "STOPPED" and record["done"]
    assert not scheduler.live
    assert sum(a[0] == "scancel" for a in scheduler.calls) == 1
    assert not any(a[:2] == ["scontrol", "release"] for a in scheduler.calls)


@pytest.mark.parametrize("problem", ["outage", "wrong_directory", "duplicate", "wrong_user",
                                      "wrong_cluster", "invalid_state"])
def test_interrupted_intent_requires_verified_absence(tmp_path, scheduler, problem):
    old = slurm.NativeSlurm(tmp_path, "previous")
    old.connect()
    path = interrupted_intent(old)
    record = json.loads(path.read_text())
    tag = "neurico-" + record["key"]
    if problem in {"wrong_user", "wrong_cluster", "invalid_state"}:
        record[{"wrong_user": "user", "wrong_cluster": "cluster", "invalid_state": "state"}[problem]] = "other"
        path.write_text(json.dumps(record))
    elif problem == "wrong_directory":
        scheduler.live["100"] = (tag, "PENDING", "/other")
    elif problem == "duplicate":
        scheduler.live["100"] = scheduler.live["101"] = (tag, "PENDING", str(tmp_path))
    else:
        slurm.time.sleep.side_effect = lambda seconds: setattr(scheduler, "offline", True)
    with pytest.raises(slurm.SlurmError, match="cleanup pending"):
        slurm.NativeSlurm(tmp_path, "restart").recover()
    assert json.loads(path.read_text()) == record
    assert not any(a[0] == "scancel" for a in scheduler.calls)
    if problem == "outage":
        scheduler.offline = False
        slurm.time.sleep.reset_mock(side_effect=True)
        slurm.NativeSlurm(tmp_path, "retry").recover()
        assert slurm.time.sleep.call_count == 2
        assert json.loads(path.read_text())["state"] == "ABANDONED"


def test_interrupted_intent_deadline_keeps_record_pending(tmp_path, scheduler):
    service = slurm.NativeSlurm(tmp_path, "previous")
    service.connect()
    path = interrupted_intent(service)
    slurm.time.monotonic = Mock(side_effect=[0, 0, 1, slurm.CLEANUP_SECONDS])
    with pytest.raises(slurm.SlurmError, match="Timed out waiting for cancellation"):
        service.cancel()
    assert not json.loads(path.read_text())["done"]


def test_retry_interrupted_submission_requires_new_key(tmp_path, scheduler, monkeypatch, capsys):
    from core import hitl_slurm
    from core.hitl_tool_client import HitlToolClientError

    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        path = interrupted_intent(service)
        key = json.loads(path.read_text())["key"]
        with pytest.raises(slurm.SubmissionFailed) as error:
            service.submit("experiment", "job.sh", stage="experiment", key=key)
        assert error.value.job["state"] == "ABANDONED"
        monkeypatch.setattr(hitl_slurm, "post_to_runtime", Mock(side_effect=HitlToolClientError(
            "Lost response"
        )))
        assert hitl_slurm.main(["submit", "job.sh", "--key", key]) != 0
        output = capsys.readouterr()
        assert f"--key {key}" in output.err and "without --key" not in output.err
        job = service.submit("experiment", "job.sh", stage="experiment", key=uuid4().hex)
        assert job["state"] == "PENDING"
        assert sum(a[0] == "sbatch" for a in scheduler.calls) == 1


def test_live_list_reconciles_lost_sbatch_response(tmp_path, scheduler):
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        scheduler.lose_response = True
        key = uuid4().hex
        with pytest.raises(slurm.SlurmError, match="timed out"):
            service.submit("experiment", "job.sh", stage="execution", key=key)
        listing = service.worker_command("execution", {"operation": "list", "all": True}, metadata={})
        assert not listing["active"] and listing["inactive"][0]["state"] == "SUBMISSION_FAILED"
        assert not scheduler.live
        with pytest.raises(slurm.SubmissionFailed):
            service.submit("experiment", "job.sh", stage="execution", key=key)
        assert sum(a[0] == "sbatch" for a in scheduler.calls) == 1


def test_reused_id_never_cancelled(tmp_path, scheduler):
    old = slurm.NativeSlurm(tmp_path, "interrupted")
    old.connect()
    old.submit("experiment", "job.sh", stage="experiment_runner", key=uuid4().hex)
    scheduler.live["100"] = ("unrelated", "RUNNING", str(tmp_path))
    with pytest.raises(slurm.SlurmError, match="Conflicting"):
        slurm.NativeSlurm(tmp_path, "restart").recover()
    assert not any(a[0] == "scancel" for a in scheduler.calls)


@pytest.mark.parametrize("state", ["TIMEOUT", "NODE_FAIL"])
def test_scorer_without_process_exit_or_resource_metadata(state):
    launch = slurm._scorer_launch_result({
        "id": "100", "state": state, "outcomes": [("100", state, "0:0")],
    })
    assert launch == {
        "stopped": False, "timed_out": state == "TIMEOUT", "return_code": None,
        "error": f"Slurm scoring job 100 failed ({state}, exit 0:0)",
    }


@pytest.fixture
def isolated_score(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    scoring = tmp_path / "scoring"
    scoring.mkdir()
    (scoring / "eval.py").write_text("raise AssertionError('never run locally')")
    (scoring / "interface.md").write_text("interface\n")
    (scoring / "targets.json").write_text("{}")
    sealed = seal_scoring_files(tmp_path)
    sha = CheckpointManager(tmp_path).create_checkpoint("source").sha

    def score():
        return run_isolated_scorer(work_dir=tmp_path, source_sha=sha, sealed_dir=sealed,
            temporary_ref="refs/neurico/test-score",
            scorer=lambda cwd: run_scorer(cwd, timeout=None, idea={}))

    return score


def assert_no_score(workspace):
    assert not (workspace / "scoring/results.json").exists()
    assert subprocess.run(["git", "show-ref", "--verify", "--quiet", "refs/neurico/test-score"],
                          cwd=workspace).returncode == 1


@pytest.mark.parametrize(("state", "code", "expected"), [
    ("COMPLETED", "0:0", 0),
    ("FAILED", "7:0", 7),
    ("COMPLETED", "7:0", 7),
    ("OUT_OF_MEMORY", "0:9", -9),
    ("TIMEOUT", "0:15", -15),
    ("NODE_FAIL", "0:0", None),
    ("FAILED", "0:0", None),
    ("CANCELLED", "0:15", -15),
    ("FAILED", "", None),
])
@pytest.mark.parametrize("has_output", [True, False])
def test_real_isolated_scoring_dispatch(
    tmp_path, scheduler, isolated_score, state, code, expected, has_output, monkeypatch
):
    scheduler.score_state = state
    scheduler.score_exit = code
    if not has_output:
        scheduler.score_output = None
    resources = ScorerResources(partition="ai+s", gpu_type="a100", gpu_count=2,
                                account="science", time="02:00:00")
    monkeypatch.setenv("NEURICO_DSI_SCORER_ARGS", "--partition=wrong --time=10")
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE, scorer_resources=resources.to_dict()):
        if has_output:
            result = isolated_score()
            assert result["success"] is (expected == 0)
            assert result["return_code"] == expected
            assert result["stopped"] is False
            assert "failure_detail" not in result
            assert result["results"] == {"score": 0.75}
            public = tmp_path / "scoring/results.json"
            assert Path(result["results_path"]) == public
            assert json.loads(public.read_bytes()) == result["results"]
            checkpoint = subprocess.check_output(["git", "rev-parse", "refs/neurico/test-score"],
                                                 cwd=tmp_path, text=True).strip()
            assert checkpoint == result["scored_checkpoint_sha"]
            saved = subprocess.check_output(["git", "show", f"{checkpoint}:scoring/results.json"],
                                            cwd=tmp_path)
            assert json.loads(saved) == result["results"]
            error = result["error"]
            if expected == 0:
                assert error is None
        else:
            with pytest.raises(HitlScoringWorkspaceError, match="no structured results") as exc:
                isolated_score()
            error = str(exc.value)
            assert "results.json was not produced" in error
            assert_no_score(tmp_path)
        if expected != 0:
            assert "Slurm scoring job 100" in error and state in error
            assert "None" not in error
            if code:
                assert f"exit {code}" in error
            if expected and expected < 0:
                assert f"signal {-expected}" in error
            if state == "TIMEOUT":
                assert "time limit 02:00:00" in error
    record = json.loads((scheduler.history["100"] / "job.json").read_text())
    assert record["state"] == ("FAILED" if state == "COMPLETED" and expected else state)
    assert record["done"] and record["outcomes"] == [["100", state, code]]
    assert record["metadata"]["resources"] == list(resources.arguments())
    batch, = [call for call in scheduler.calls if call[0] == "sbatch"]
    assert batch[-len(resources.arguments())-1:-1] == list(resources.arguments())
    assert [arg for arg in batch if arg.startswith("--partition=")] == ["--partition=ai+s"]
    assert sum(arg.startswith("--time=") for arg in batch) == 1
    assert not Path(record["cwd"]).exists()


@pytest.mark.parametrize(("payload", "reason"), [
    (b"{", "is not valid JSON"),
    (b"[]", "must contain a JSON object"),
    (b"\xff", "is not valid UTF-8"),
    (b"{}", "could not be read"),
])
def test_invalid_score_preserves_safe_diagnostic(tmp_path, scheduler, isolated_score, monkeypatch,
                                                 payload, reason):
    scheduler.score_state = "OUT_OF_MEMORY"
    scheduler.score_exit = "0:9"
    scheduler.score_output = payload
    if payload == b"{}":
        original = Path.read_text

        def read(path, *args, **kwargs):
            if path.name == "results.json":
                raise PermissionError(f"private detail {path}")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read)
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE):
        with pytest.raises(HitlScoringWorkspaceError) as exc:
            isolated_score()
    assert str(exc.value) == (
        "Runtime scorer returned no structured results. "
        f"Slurm scoring job 100 failed (OUT_OF_MEMORY, exit 0:9, signal 9); results.json {reason}"
    )
    assert_no_score(tmp_path)


@pytest.mark.parametrize("interruption", ["stop", "unverified"])
def test_interrupted_scoring_discards_existing_output(tmp_path, scheduler, isolated_score,
                                                        interruption, monkeypatch):
    from contextlib import nullcontext

    stopped = False
    monkeypatch.setattr(slurm, "hitl_run_stop_requested", lambda: stopped)

    def interrupt(argv, **kwargs):
        nonlocal stopped
        response = scheduler(argv, **kwargs)
        if argv[0] == "sacct":
            # The evaluator wrote valid JSON before the last scheduler response.
            if interruption == "stop":
                stopped = True
            else:
                response.stdout += response.stdout.replace("COMPLETED", "FAILED")
        return response

    failure = pytest.raises(slurm.SlurmError, match="Cannot verify accounting")
    with failure if interruption == "unverified" else nullcontext():
        with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
            service.run = interrupt
            with pytest.raises(HitlScoringWorkspaceError, match="no structured results"):
                isolated_score()
    assert_no_score(tmp_path)


def direct_runner(tmp_path):
    from core.runner import ResearchRunner

    runner = ResearchRunner.__new__(ResearchRunner)
    runner.use_github = False
    runner.idea_manager = Mock()
    runner.idea_manager.get_idea.return_value = {"idea": {
        "title": "Study", "metadata": {"local_workspace": str(tmp_path)},
    }}
    runner.runs_dir = tmp_path.parent
    return runner


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("launcher", [False, True])
def test_autoresearch_evaluator_failure_still_requests_repair(
    tmp_path, scheduler, isolated_score, monkeypatch, mode, focused, launcher,
):
    from contextlib import nullcontext
    from core.hitl_run_control import HitlRunStopControl, activate_hitl_run_stop_control

    runner = direct_runner(tmp_path)
    scheduler.score_state = "FAILED"
    scheduler.score_exit = "7:0"
    scheduler.score_output = None
    manager = Mock()
    outer = HitlRunStopControl(tmp_path, "launcher") if launcher else None

    class Checked(Exception):
        pass

    def check(*args, **kwargs):
        control = slurm.active_hitl_run_stop_control()
        if launcher:
            assert control is outer
        assert control.request_id == slurm.service_for(tmp_path).launch
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=manager, hitl_mode=mode)
        runtime._run_protected_scoring_handler(
            lambda approval: isolated_score(), {}, finalize_failure=Mock(),
        )
        assert not control.requested()
        manager.resume_worker_request.assert_called_once()
        review = manager.resume_worker_request.call_args.kwargs
        assert review["manager_review_kind"] == "scoring_failure"
        assert "FAILED, exit 7:0" in review["prompt"]
        raise Checked

    monkeypatch.setattr("core.hitl_autoresearch.finalize_previous_budget_exhaustion_if_needed", check)
    with activate_hitl_run_stop_control(outer) if launcher else nullcontext():
        with pytest.raises(Checked):
            runner.run_research("idea", hitl_autoresearch="web", hitl_mode=mode,
                                compute_backend=slurm.NATIVE, focused_autoresearch=focused)
        assert slurm.active_hitl_run_stop_control() is outer
    assert_no_score(tmp_path)


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("broken", [False, True])
def test_ordinary_preserves_scorer_preferences(tmp_path, scheduler, monkeypatch, mode, focused, broken):
    from core.hitl_paths import hitl_scorer_resources_path
    from core.hitl_workspace_view import HitlWorkspaceView

    runner = direct_runner(tmp_path)
    ScorerResources(cpus=3).save(tmp_path)
    path = hitl_scorer_resources_path(tmp_path)
    if broken:
        path.write_text("broken")
    before = path.read_bytes()
    monkeypatch.setenv("NEURICO_DSI_SCORER_ARGS", "--invalid")
    options = dict(hitl_research="cli", compute_backend=slurm.NATIVE, hitl_mode=mode,
                   focused_autoresearch=focused)
    with pytest.raises(ValueError, match="Ordinary research"):
        runner.run_research("idea", scorer_resources=ScorerResources().to_dict(), **options)

    class Checked(Exception):
        pass

    def check(*args):
        service = slurm.service_for(tmp_path)
        assert service.scorer_options == ()
        assert slurm.active_hitl_run_stop_control().request_id == service.launch
        assert not HitlWorkspaceView(tmp_path).live_status()["scorer_summary"]
        service.submit("experiment", "job.sh", key=uuid4().hex, stage="experiment_runner")
        raise Checked

    monkeypatch.setattr("core.pipeline_orchestrator.ResearchPipelineOrchestrator.prepare_initial_resume", check)
    with pytest.raises(Checked):
        runner.run_research("idea", **options)
    assert path.read_bytes() == before
    assert scheduler.cancelled == {"100"} and not scheduler.live


def test_direct_local_ordinary_does_not_install_control(tmp_path, monkeypatch):
    class Checked(Exception):
        pass

    def check(*args):
        assert slurm.active_hitl_run_stop_control() is None
        raise Checked

    monkeypatch.setattr("core.pipeline_orchestrator.ResearchPipelineOrchestrator.prepare_initial_resume", check)
    with pytest.raises(Checked):
        direct_runner(tmp_path).run_research("idea", hitl_research="cli", compute_backend="local")


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize(("entry", "focused"), [
    ("hitl_research", False), ("hitl_research", True),
    ("hitl_autoresearch", False), ("hitl_autoresearch", True),
    ("hitl_continue_autoresearch", None), ("hitl_construct_baseline", None),
])
def test_real_runner_cleans_before_recovery(tmp_path, scheduler, mode, entry, focused, monkeypatch):
    old = slurm.NativeSlurm(tmp_path, "interrupted")
    old.connect()
    unsubmitted = interrupted_intent(old, "scorer")
    old.submit("experiment", "job.sh", stage="experiment_runner", key=uuid4().hex)
    scheduler.keep_scorer = True
    old.submit("scorer", "job.sh", stage="scorer", key=uuid4().hex)

    runner = direct_runner(tmp_path)
    boundary = {
        "hitl_research": "core.pipeline_orchestrator.ResearchPipelineOrchestrator.prepare_initial_resume",
        "hitl_construct_baseline": "core.hitl_autoresearch.managed_baseline_construction_eligibility",
    }.get(entry, "core.hitl_autoresearch.finalize_previous_budget_exhaustion_if_needed")

    class ReachedRecovery(Exception):
        pass

    def verify(*args, **kwargs):
        assert not scheduler.live
        assert json.loads(unsubmitted.read_text())["state"] == "ABANDONED"
        assert slurm.service_for(tmp_path).interrupted == ["100"]
        assert slurm.service_for(tmp_path).scorer_options == (resources.arguments() if resources else ())
        raise ReachedRecovery

    check = Mock(side_effect=verify)
    monkeypatch.setattr(boundary, check)
    resources = None if entry == "hitl_research" else ScorerResources(gpu_count=0, cpus=3)
    run_args = {entry: "cli"}
    if resources:
        run_args["scorer_resources"] = resources.to_dict()
    if focused is not None:
        run_args["focused_autoresearch"] = focused
    scheduler.offline = True
    with pytest.raises(slurm.SlurmError, match="cleanup pending"):
        runner.run_research("idea", hitl_mode=mode, **run_args)
    assert ScorerResources.load(tmp_path) is None
    check.assert_not_called()
    scheduler.offline = False
    original = scheduler.live["100"]
    scheduler.live["100"] = ("foreign", "RUNNING", "/another/workspace")
    with pytest.raises(slurm.SlurmError, match="Conflicting"):
        runner.run_research("idea", hitl_mode=mode, **run_args)
    check.assert_not_called()
    assert list(scheduler.live) == ["100"]
    assert json.loads(unsubmitted.read_text())["state"] == "ABANDONED"
    assert json.loads((scheduler.history["101"] / "job.json").read_text())["state"] == "STOPPED"
    scheduler.live["100"] = original
    with pytest.raises(ReachedRecovery):
        runner.run_research("idea", hitl_mode=mode, **run_args)
    assert [a[-1] for a in scheduler.calls if a[0] == "scancel"] == ["101", "100"]
    assert ScorerResources.load(tmp_path) == resources
    check.assert_called_once()
    assert slurm.service_for(tmp_path) is None


def unresolved_local_group(work_dir, pgid):
    from core import hitl_run_control as control

    with pytest.raises(control.LocalCleanupPending):
        control.record_local_cleanup_failure(work_dir, pgid, PermissionError("unconfirmed worker"))
    return slurm.hitl_run_control_dir(work_dir) / f"local-cleanup-{pgid}.json"


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("entry,boundary", [
    ("hitl_research", "core.pipeline_orchestrator.ResearchPipelineOrchestrator.prepare_initial_resume"),
    ("hitl_autoresearch", "core.hitl_autoresearch.finalize_previous_budget_exhaustion_if_needed"),
])
def test_runner_local_cleanup_blocker_still_cancels_slurm(tmp_path, scheduler, mode, focused, entry, boundary):
    from core.runner import ResearchRunner

    runner = ResearchRunner.__new__(ResearchRunner)
    runner.use_github = False
    runner.idea_manager = Mock()
    runner.idea_manager.get_idea.return_value = {"idea": {
        "title": "Study", "metadata": {"local_workspace": str(tmp_path)},
    }}
    runner.runs_dir = tmp_path.parent

    def resume():
        runner.run_research("idea", hitl_mode=mode, focused_autoresearch=focused, **{entry: "cli"})

    old = slurm.NativeSlurm(tmp_path, "previous")
    old.connect()
    scheduler.keep_scorer = True
    scheduler.array_ids["100"] = [0, 3]
    for kind in ("experiment", "scorer"):
        old.submit(kind, "job.sh", key=uuid4().hex, stage=kind)
    marker = unresolved_local_group(tmp_path, 12345)
    with (patch(boundary, side_effect=RuntimeError("reached HITL recovery")) as recovery,
          patch("core.hitl_run_control.local_group_exists", return_value=True) as exists):
        with pytest.raises(RuntimeError, match="unconfirmed worker"):
            resume()
        recovery.assert_not_called()
        assert marker.exists() and not scheduler.live
        assert scheduler.cancelled == {"100", "101"}
        assert slurm.service_for(tmp_path) is None
        for directory in scheduler.history.values():
            record = json.loads((directory / "job.json").read_text())
            assert record["done"] and record["state"] == "STOPPED"
        exists.return_value = False
        with pytest.raises(RuntimeError, match="reached HITL recovery"):
            resume()
        recovery.assert_called_once()
        assert not marker.exists()
        assert sum(c[0] == "scancel" for c in scheduler.calls) == 2


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("reason,finalizer", [
    ("user_requested", "recover_interrupted_hitl_autoresearch_attempt"),
    ("budget_exhausted", "finalize_budget_exhausted_autoresearch"),
])
def test_stop_recovery_waits_for_local_cleanup_after_slurm(
    tmp_path, scheduler, mode, focused, reason, finalizer,
):
    from core.hitl_paths import hitl_launch_status_path
    from core.hitl_run_control import HitlRunStopControl

    service = slurm.NativeSlurm(tmp_path, "previous")
    service.connect()
    service.submit("experiment", "job.sh", key=uuid4().hex, stage="execution")
    marker = unresolved_local_group(tmp_path, 12345)
    control = HitlRunStopControl(tmp_path, "run")
    control.request(requested_by=reason)
    request = dict(request_id="run", workflow="autoresearch", hitl_mode=mode,
                   focused_autoresearch=focused, compute_backend=slurm.NATIVE)

    def finalize():
        return worker._finalize_stopped_run(work_dir=tmp_path, request=request, control=control)

    with (patch("core.hitl_run_control.local_group_exists", return_value=True) as exists,
          patch("core.hitl_autoresearch." + finalizer, return_value=None) as restore):
        assert finalize() == 1
        restore.assert_not_called()
        assert scheduler.cancelled == {"100"} and marker.exists() and control.requested()
        status = json.loads(hitl_launch_status_path(tmp_path).read_text())
        assert status["recovery_required"] and "unconfirmed worker" in status["message"]
        assert status["reason"] == reason
        exists.return_value = False
        assert finalize() == 0
        restore.assert_called_once()
        assert not marker.exists() and not control.path.exists()
        assert sum(c[0] == "scancel" for c in scheduler.calls) == 1


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_workspace_cleanup_verifies_real_local_group_before_restore(tmp_path, scheduler):
    from core.hitl_artifact_snapshots import restore_hitl_checkpoint_with_artifacts

    with slurm.managed_compute(tmp_path, "live", slurm.NATIVE) as service:
        service.submit("experiment", "job.sh", key=uuid4().hex, stage="execution")
        scheduler.keep_scorer = True
        service.submit("scorer", "job.sh", key=uuid4().hex, stage="scorer")
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                              start_new_session=True) as process:
            try:
                marker = unresolved_local_group(tmp_path, process.pid)
                # Private scorer teardown must leave experiments alone.
                slurm.cleanup(tmp_path, kind="scorer")
                assert scheduler.cancelled == {"101"} and marker.exists()
                with patch("core.autoresearch.CheckpointManager") as checkpoints:
                    with pytest.raises(RuntimeError, match="unconfirmed worker"):
                        restore_hitl_checkpoint_with_artifacts(
                            tmp_path, checkpoint_sha="a" * 40, artifact_snapshot_id=None,
                        )
                    checkpoints.assert_not_called()
                assert scheduler.cancelled == {"100", "101"} and not scheduler.live
                assert process.poll() is None and marker.exists()
            finally:
                process.kill()
        slurm.cleanup(tmp_path)
        assert not marker.exists()
        assert sum(c[0] == "scancel" for c in scheduler.calls) == 2


@pytest.mark.parametrize("path", ["restart", "workspace"])
@pytest.mark.parametrize("problem", ["other_host", "permission", "malformed"])
def test_local_and_slurm_cleanup_errors_preserve_retry(tmp_path, scheduler, path, problem):
    from core import hitl_run_control as control

    old = slurm.NativeSlurm(tmp_path, "old")
    old.connect()
    for _ in range(2):
        old.submit("experiment", "job.sh", stage="execution", key=uuid4().hex)
    original = scheduler.live["100"]
    scheduler.live["100"] = ("foreign", "RUNNING", "/other")
    marker = unresolved_local_group(tmp_path, 12345)
    if problem == "other_host":
        marker.write_text(json.dumps({**json.loads(marker.read_text()), "host": "previous-node"}))
    elif problem == "malformed":
        marker.write_text("{")
    saved = marker.read_bytes()
    with (patch.object(control, "local_group_exists", side_effect=PermissionError("denied")) as exists,
          pytest.raises(slurm.SlurmError) as failure):
        if path == "restart":
            with slurm.managed_compute(tmp_path, "restart", "local"):
                pytest.fail("must not switch to local before cleanup")
        else:
            with patch.dict(slurm._SERVICES, {tmp_path.resolve(): old}):
                slurm.cleanup(tmp_path)
    if problem == "permission":
        exists.assert_called_once_with(12345)
    else:
        exists.assert_not_called()
    assert "Local cleanup blocked" in str(failure.value)
    assert "Conflicting" in str(failure.value) and "100" in str(failure.value)
    assert marker.read_bytes() == saved
    assert scheduler.cancelled == {"101"} and list(scheduler.live) == ["100"]
    assert not json.loads((scheduler.history["100"] / "job.json").read_text())["done"]
    scheduler.live["100"] = original
    unresolved_local_group(tmp_path, 12345)
    with (patch.object(control, "local_group_exists", return_value=False),
          slurm.managed_compute(tmp_path, "retry", "local")):
        assert not marker.exists() and not scheduler.live
        assert [c[-1] for c in scheduler.calls if c[0] == "scancel"] == ["101", "100"]


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
def test_registry_corruption_blocks_hitl_after_verified_cleanup(tmp_path, scheduler, mode, focused):
    from core.runner import ResearchRunner

    runner = ResearchRunner.__new__(ResearchRunner)
    runner.use_github = False
    runner.idea_manager = Mock()
    runner.idea_manager.get_idea.return_value = {"idea": {
        "title": "Study", "metadata": {"local_workspace": str(tmp_path)},
    }}
    runner.runs_dir = tmp_path.parent

    def resume():
        runner.run_research("idea", hitl_mode=mode, hitl_autoresearch="cli",
                            focused_autoresearch=focused)

    old = slurm.NativeSlurm(tmp_path, "history")
    old.connect()
    old.submit("experiment", "job.sh", stage="execution", key=uuid4().hex)
    old.cancel()
    history = scheduler.history["100"] / "job.json"
    original = history.read_bytes()
    history.write_text("{")
    scheduler.keep_scorer = True
    for kind in ("experiment", "scorer", "experiment"):
        service = slurm.NativeSlurm(tmp_path, uuid4().hex)
        service.connect()
        service.submit(kind, "job.sh", stage=kind, key=uuid4().hex)
    damaged = scheduler.history["103"] / "job.json"
    saved = damaged.read_bytes()
    damaged.write_text(json.dumps({**json.loads(saved), "kind": []}))

    boundary = "core.hitl_autoresearch.finalize_previous_budget_exhaustion_if_needed"
    with patch(boundary, side_effect=RuntimeError("reached HITL recovery")) as recovery:
        with pytest.raises(slurm.SlurmError) as error:
            resume()
        recovery.assert_not_called()
        assert str(history) in str(error.value) and str(damaged) in str(error.value)
        assert history.read_text() == "{" and json.loads(damaged.read_text())["kind"] == []
        assert list(scheduler.live) == ["103"]
        for jid in ("101", "102"):
            assert json.loads((scheduler.history[jid] / "job.json").read_text())["state"] == "STOPPED"
        assert slurm.service_for(tmp_path) is None

        damaged.write_bytes(saved)
        with pytest.raises(slurm.SlurmError, match="Unreadable Slurm record"):
            resume()
        recovery.assert_not_called()
        assert not scheduler.live
        history.write_bytes(original)
        with pytest.raises(RuntimeError, match="reached HITL recovery"):
            resume()
        recovery.assert_called_once()
        assert sorted(c[-1] for c in scheduler.calls if c[0] == "scancel") == ["100", "101", "102", "103"]


@pytest.mark.parametrize("problem", ["read", "version", "path", "duplicate", "encoding", "symlink"])
def test_registry_errors_reported_with_cancellation_conflicts(tmp_path, scheduler, problem):
    old = slurm.NativeSlurm(tmp_path, "old")
    old.connect()
    for _ in range(3):
        old.submit("experiment", "job.sh", stage="execution", key=uuid4().hex)
    path = scheduler.history["100"] / "job.json"
    record = json.loads(path.read_text())
    if problem == "read":
        path.unlink()
        path.mkdir()
    elif problem == "encoding":
        path.write_bytes(b"\xff")
    elif problem == "symlink":
        target = path.rename(path.with_suffix(".backup"))
        path.symlink_to(target)
    elif problem == "duplicate":
        other = slurm.NativeSlurm(tmp_path, "other")
        other.connect()
        other.submit("experiment", "job.sh", stage="execution", key=record["key"])
    else:
        record.update({"version": 99} if problem == "version" else {"launch": "elsewhere"})
        path.write_text(json.dumps(record))
    scheduler.live["101"] = "foreign", "RUNNING", "/other"
    with pytest.raises(slurm.SlurmError) as error:
        with slurm.managed_compute(tmp_path, "restart", "local"):
            pytest.fail("unresolved records must block switching back to local")
    assert str(path) in str(error.value) and "Conflicting" in str(error.value)
    assert scheduler.cancelled == {"102"}
    if problem == "duplicate":
        assert str(scheduler.history["103"] / "job.json") in str(error.value)


def test_pending_phase_cannot_switch_backend(tmp_path, scheduler):
    from core.hitl_runtime_state import HitlRuntimeState

    with slurm.managed_compute(tmp_path, "start", slurm.NATIVE):
        HitlRuntimeState(tmp_path).record_worker_continuation({
            "pipeline_stage": "experiment_runner", "hitl_stage": "execution",
            "actor": "experiment_runner", "provenance": {}, "prompt_block": "continue",
        })
    with pytest.raises(slurm.SlurmError, match="pending HITL"):
        with slurm.managed_compute(tmp_path, "switch", "local"):
            pytest.fail("cannot change backend during an active phase")
    assert slurm.managed_backend(tmp_path, None) == slurm.NATIVE


def test_missing_clients_and_foreign_workspace_jobs(tmp_path, scheduler, monkeypatch):
    scheduler.live["400"] = "manual", "RUNNING", str(tmp_path)
    with pytest.raises(slurm.SlurmError, match="untracked.*400"):
        with slurm.managed_compute(tmp_path, "start", slurm.NATIVE):
            pytest.fail("cannot run with an untracked writer")
    assert "400" in scheduler.live
    monkeypatch.setattr(slurm.shutil, "which", lambda name: None)
    with pytest.raises(slurm.SlurmError, match="requires sbatch"):
        with slurm.managed_compute(tmp_path, "start", slurm.NATIVE):
            pytest.fail("must not fall back to local")
    with slurm.managed_compute(tmp_path, "local", "local") as service:
        assert service is None


def test_untracked_writer_blocks_restore_and_close_without_cancellation(tmp_path, scheduler):
    with pytest.raises(slurm.SlurmError, match="untracked.*400"):
        with slurm.managed_compute(tmp_path, "run", slurm.NATIVE):
            scheduler.live["400"] = ("other-job", "RUNNING", str(tmp_path))
            with pytest.raises(slurm.SlurmError, match="untracked.*400"):
                slurm.cleanup(tmp_path)
    assert "400" in scheduler.live
    assert not any(c[0] == "scancel" for c in scheduler.calls)


@pytest.mark.parametrize("reason", ["interface", "budget_exhausted"])
def test_queued_scorer_stop(tmp_path, scheduler, reason):
    from core.hitl_run_control import HitlRunStopControl, activate_hitl_run_stop_control

    control = HitlRunStopControl(tmp_path, "request")
    with activate_hitl_run_stop_control(control), slurm.managed_compute(
        tmp_path, "request", slurm.NATIVE
    ) as service:
        def queue(argv, **kwargs):
            if argv[:2] == ["scontrol", "release"]:
                control.request(requested_by=reason)
                return subprocess.CompletedProcess(argv, 0, "", "")
            return scheduler(argv, **kwargs)

        service.run = queue
        result = service.score(tmp_path, ["python", "eval.py"], None)
        assert result["stopped"]
        assert not scheduler.live
        assert [a[0] for a in scheduler.calls[-2:]] == ["squeue", "sacct"]
        assert sum(a[0] == "scancel" for a in scheduler.calls) == 1


def test_outage_preserves_scorer_slot(tmp_path, scheduler):
    from core.hitl_scoring_workspace import (
        _isolated_scoring_parent, discard_isolated_scoring_workspace,
    )

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    slot = _isolated_scoring_parent(tmp_path) / "workspace"
    slot.mkdir(parents=True)
    with pytest.raises(slurm.SlurmError, match="cleanup pending"):
        with slurm.managed_compute(tmp_path, "request", slurm.NATIVE) as service:
            def queue(argv, **kwargs):
                if argv[:2] == ["scontrol", "release"]:
                    scheduler.offline = True
                    return subprocess.CompletedProcess(argv, 0, "", "")
                return scheduler(argv, **kwargs)

            service.run = queue
            with pytest.raises(slurm.SlurmError):
                service.score(slot, ["python", "eval.py"], None)
            with pytest.raises(slurm.SlurmError):
                discard_isolated_scoring_workspace(tmp_path)
    assert slot.is_dir() and scheduler.live
    scheduler.offline = False
    with slurm.managed_compute(tmp_path, "restart", slurm.NATIVE):
        assert not scheduler.live
        discard_isolated_scoring_workspace(tmp_path)
        assert not slot.exists()


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("reason", ["interface", "budget_exhausted"])
def test_stop_cleans_other_workers_jobs_before_reporting_conflicts(
    tmp_path, scheduler, mode, focused, reason,
):
    from core.hitl_run_control import HitlRunStopControl, activate_hitl_run_stop_control

    PipelineState(tmp_path, focused_autoresearch=focused)
    control = HitlRunStopControl(tmp_path, "run")
    with activate_hitl_run_stop_control(control), pytest.raises(slurm.SlurmError, match="Conflicting"):
        with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
            runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
            runtime.prepare_idea_tool_context(hitl_stage="execution")

            def launch(prompt, prefix, *, record_continuation):
                assert record_continuation
                runtime.register_worker_prompt(prompt)
                for _ in range(4):
                    runtime.slurm_command(dict(operation="submit", script="job.sh",
                                               key=uuid4().hex, owner=runtime._slurm_owner))
                for jid in ("100", "102"):
                    scheduler.live[jid] = ("unrelated", "RUNNING", "/elsewhere")
                control.request(requested_by=reason)
                return {"stopped": True}

            try:
                with pytest.raises(slurm.SlurmError) as failure:
                    run_worker_with_replacements(
                        runtime=runtime, launch_worker=launch, prompt="Execute", log_prefix="worker",
                        phase="execution", worker_name="runner",
                    )
                assert service.closed and service.failure is failure.value
                assert str(failure.value).count("Conflicting") == 2
                assert {j["id"] for j in service.outstanding_experiments()} == {"100", "102"}
                assert set(slurm.compute_state(tmp_path)["jobs"]) == {"100", "102"}
            finally:
                runtime.clear_idea_tool_context()
    assert set(scheduler.live) == {"100", "102"}
    assert [a[-1] for a in scheduler.calls if a[0] == "scancel"] == ["101", "103"]


@pytest.mark.parametrize("problem", ["timeout", "rejected", "write"])
def test_independent_job_errors_and_scoped_retry(tmp_path, scheduler, problem):
    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    scheduler.keep_scorer = True
    first, second, scorer = [
        service.submit(kind, "job.sh", stage=kind, key=uuid4().hex)
        for kind in ("experiment", "experiment", "scorer")
    ]
    original_save = service._save

    def save(job, **changes):
        if job is first and problem == "write" and changes.get("done"):
            raise OSError("cannot write job record")
        original_save(job, **changes)

    def cancel(argv, **kwargs):
        if argv[0] == "scancel" and argv[-1] == "100":
            if problem == "timeout":
                raise subprocess.TimeoutExpired(argv, 15)
            if problem == "rejected":
                return subprocess.CompletedProcess(argv, 1, "", "cancel refused")
        return scheduler(argv, **kwargs)

    with patch.object(service, "run", cancel), patch.object(service, "_save", save):
        with pytest.raises(slurm.SlurmError) as failure:
            service.cancel(kind="experiment")
    detail = {"timeout": "timed out", "rejected": "cancel refused", "write": "cannot write"}[problem]
    assert detail in str(failure.value) and "100" in str(failure.value)
    assert not first["done"] and second["done"] and second["state"] == "STOPPED"
    assert not scorer["done"] and "102" in scheduler.live
    service.cancel(key=first["key"])
    assert first["done"] and list(scheduler.live) == ["102"]
    service.cancel()
    assert not scheduler.live


def test_multiple_timeouts_leave_time_for_other_jobs_and_confirmation(tmp_path, scheduler):
    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    jobs = [service.submit("experiment", "job.sh", stage="execution", key=uuid4().hex)
            for _ in range(6)]
    elapsed = 0
    attempted = []

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def slow_cancel(argv, **kwargs):
        if argv[0] == "scancel":
            attempted.append(argv[-1])
            if argv[-1] != "105":
                advance(kwargs["timeout"])
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return scheduler(argv, **kwargs)

    service.run = slow_cancel
    slurm.time.monotonic = lambda: elapsed
    slurm.time.sleep.side_effect = advance
    with pytest.raises(slurm.SlurmError) as failure:
        service.cancel()
    assert attempted == [j["id"] for j in jobs]
    assert elapsed < slurm.CLEANUP_SECONDS
    assert jobs[-1]["done"] and "105: " not in str(failure.value)
    assert all(f"{j['id']}: scancel unavailable or timed out" in str(failure.value)
               for j in jobs[:-1])
    assert all(not j["done"] and j["id"] in scheduler.live for j in jobs[:-1])


def test_queue_outage_keeps_conflicts_and_unconfirmed_cancellations(tmp_path, scheduler):
    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    jobs = [service.submit("experiment", "job.sh", stage="execution", key=uuid4().hex)
            for _ in range(2)]
    scheduler.live["100"] = ("foreign", "RUNNING", "/another/workspace")

    def lose_queue(argv, **kwargs):
        result = scheduler(argv, **kwargs)
        if argv[0] == "scancel":
            scheduler.offline = True
        return result

    service.run = lose_queue
    with pytest.raises(slurm.SlurmError) as failure:
        service.cancel()
    assert "100: Conflicting" in str(failure.value)
    assert "101: squeue failed: offline" in str(failure.value)
    assert not any(job["done"] for job in jobs)
    assert list(scheduler.live) == ["100"]
    scheduler.offline = False
    service.cancel(key=jobs[1]["key"])
    assert jobs[1]["done"] and not jobs[0]["done"]
    assert [a[-1] for a in scheduler.calls if a[0] == "scancel"] == ["101"]


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("workflow", ["ordinary", None], ids=["ordinary", "autoresearch"])
@pytest.mark.parametrize("array", [False, True])
@pytest.mark.parametrize(("when", "state", "code", "reason"), [
    ("before", "COMPLETED", "0:0", None),
    ("before", "FAILED", "7:0", "Process exited with code 7"),
    ("before", "CANCELLED", "0:15", "CANCELLED"),
    ("during", "COMPLETED", "0:0", None),
    ("during", "FAILED", "0:9", "Process terminated by signal 9"),
    ("acknowledged", "COMPLETED", "0:0", None),
])
def test_late_cancel_reports_verified_outcome(
    tmp_path, scheduler, monkeypatch, mode, focused, workflow, array, when, state, code, reason,
):
    PipelineState(tmp_path, workflow=workflow, focused_autoresearch=focused)
    if array:
        scheduler.array_ids["100"] = [1, 3]
        scheduler.array_results["100"] = [(1, "COMPLETED", "0:0"), (3, state, code)]
    scheduler.score_state, scheduler.score_exit = state, code
    scheduler.timing["100"] = "42|2026-12-22T10:27:12Z"
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=Mock(), hitl_mode=mode)
        monkeypatch.setattr(runtime, "_start_idea_tool_server", lambda: None)
        monkeypatch.setattr(runtime, "_write_idea_tool_commands", lambda: None)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")

        def command(operation, **kwargs):
            return runtime.slurm_command(dict(operation=operation, owner=runtime._slurm_owner, **kwargs))

        def race(argv, **kwargs):
            if argv[0] == "scancel":
                scheduler.calls.append(argv)
                scheduler.live.clear()
                return subprocess.CompletedProcess(argv, int(when == "during"), "", "Already completed")
            return scheduler(argv, **kwargs)

        try:
            command("submit", script="job.sh", key=uuid4().hex)
            if when == "before":
                scheduler.live.clear()
            service.run = race
            result = command("cancel", id="100")
            assert result["done"] and result["state"] == state and result["reason"] == reason
            assert result["elapsed_seconds"] == 42 and result["finished_at"] == "2026-12-22T10:27:12Z"
            record = json.loads((scheduler.history["100"] / "job.json").read_text())
            assert record["state"] == state and record["reason"] == reason
            assert record["outcomes"][-1] == ["100_3" if array else "100", state, code]
            if state == "FAILED" or (array and state == "CANCELLED"):
                assert result["outcomes"] == [tuple(row) for row in record["outcomes"]]
            else:
                assert "outcomes" not in result
            assert sum(c[0] == "scancel" for c in scheduler.calls) == int(when != "before")
            calls = len(scheduler.calls)
            runtime.end_slurm_worker()
            runtime.begin_slurm_worker("replacement", replacement=True)
            assert command("status", id="100") == command("cancel", id="100") == result
            assert command("list") == {"active": []}
            assert command("list", all=True)["inactive"] == [
                {k: v for k, v in result.items() if k != "outcomes"}
            ]
            assert len(scheduler.calls) == calls
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("workflow", ["ordinary", None], ids=["ordinary", "autoresearch"])
@pytest.mark.parametrize("operation", ["status", "cancel", "restart"])
@pytest.mark.parametrize("failure", ["FAILED", "TIMEOUT", "OUT_OF_MEMORY", "PREEMPTED"])
def test_mixed_array_preserves_failure_and_cancellation(
    tmp_path, scheduler, cleanup_clock, monkeypatch, mode, focused, workflow, operation, failure,
):
    PipelineState(tmp_path, workflow=workflow, focused_autoresearch=focused)
    rows = [(0, "CANCELLED", "0:15"), (1, failure, "7:0"), (2, "COMPLETED", "0:0")]
    service = slurm.NativeSlurm(tmp_path, "initial")
    service.connect()
    for jid, order in (("100", rows), ("101", rows[::-1])):
        scheduler.array_ids[jid] = [0, 1, 2]
        scheduler.array_results[jid] = order
        service.submit("experiment", "job.sh", key=uuid4().hex, stage="experiment_runner")
    if operation == "restart":
        service = slurm.NativeSlurm(tmp_path, "restart")
        service.recover()
        assert set(service.interrupted) == {"100", "101"}
        assert not scheduler.live
    else:
        if operation == "status":
            scheduler.live.clear()
            service.refresh("experiment")
            cleanup_clock.return_value = slurm.POLL_SECONDS
        monkeypatch.setitem(slurm._SERVICES, tmp_path.resolve(), service)
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=Mock(), hitl_mode=mode)
        monkeypatch.setattr(runtime, "_start_idea_tool_server", lambda: None)
        monkeypatch.setattr(runtime, "_write_idea_tool_commands", lambda: None)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")

        def command(op, **kwargs):
            return runtime.slurm_command(dict(operation=op, owner=runtime._slurm_owner, **kwargs))

        try:
            for jid in ("100", "101"):
                assert command(operation, id=jid)["state"] == "FAILED"
            runtime.end_slurm_worker()
            runtime.begin_slurm_worker("replacement", replacement=True)
            assert command("list")["active"] == []
            for jid in ("100", "101"):
                info = command("status", id=jid)
                assert info["state"] == "FAILED" and info["done"]
                assert info["reason"] == ("Process exited with code 7" if failure == "FAILED" else failure)
                assert (jid + "_1", failure, "7:0") in info["outcomes"]
        finally:
            runtime.clear_idea_tool_context()
    for jid in ("100", "101"):
        record = json.loads((scheduler.history[jid] / "job.json").read_text())
        assert record["state"] == failure and record["done"]
        assert sorted(record["outcomes"]) == [[f"{jid}_{i}", state, code] for i, state, code in rows]
    service.close()


@pytest.mark.parametrize("lost_response", [False, True])
def test_cancel_waits_for_actual_termination(tmp_path, scheduler, lost_response):
    with slurm.managed_compute(tmp_path, "live", slurm.NATIVE) as service:
        job = service.submit("experiment", "job.sh", stage="experiment_runner", key=uuid4().hex)
        calls = []

        def delayed(argv, **kwargs):
            result = scheduler(argv, **kwargs)
            if argv[0] == "scancel":
                scheduler.live[job["id"]] = "neurico-" + job["key"], "COMPLETING", str(tmp_path)
                if lost_response:
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            elif argv[0] == "squeue":
                calls.append(result.stdout)
                if "COMPLETING" in result.stdout:
                    scheduler.live.clear()
            return result

        service.run = delayed
        service.cancel()
        service.cancel()
        assert len(calls) == 3 and "COMPLETING" in calls[1] and calls[-1] == ""
        assert job["done"] and job["state"] == "STOPPED"


def test_managed_skill_for_each_provider(tmp_path, scheduler):
    from core.agent_cli import provider_skill_root
    from core.runner import ResearchRunner

    runner = ResearchRunner.__new__(ResearchRunner)
    runner.project_root = ROOT
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE):
        runner._copy_workspace_resources(tmp_path, compute_backend=slurm.NATIVE)
        for provider in ("claude", "codex", "agy"):
            skill = tmp_path / provider_skill_root(provider) / "dsi-slurm-native" / "SKILL.md"
            assert "hitl-slurm submit" in skill.read_text()
            assert "hitl-slurm list --all" in skill.read_text()
            assert "dsi-slurm-artifacts" not in skill.read_text()
    runner._copy_workspace_resources(tmp_path, compute_backend=slurm.NATIVE)
    assert "dsi-slurm-artifacts" in skill.read_text()


@pytest.mark.parametrize("mode", ["auto", "full"])
def test_terminal_baseline_compute(tmp_path, monkeypatch, mode):
    from io import StringIO
    from core.hitl_manager_host import HitlTerminalChannel

    channel = HitlTerminalChannel(tmp_path, output=StringIO())
    launch = Mock(return_value={"mode": "continue"})
    channel.set_run_launcher(launch, lambda: {
        "can_construct_baseline": True, "compute_backend": slurm.NATIVE,
    })

    def setting(label, default, **kwargs):
        if label.startswith("Action"):
            return "construct"
        if label.startswith("Auto"):
            return "y" if mode == "auto" else "n"
        return default

    monkeypatch.setattr(channel, "_read_setting", setting)
    channel._launch_run_interactively()
    payload = launch.call_args.args[0]
    assert payload["operation"] == "construct_baseline"
    assert payload["hitl_mode"] == mode
    assert payload["compute_backend"] == slurm.NATIVE
    assert payload["scorer_resources"] == ScorerResources().to_dict()


def test_held_request_and_phase_lock_block_submission(tmp_path, scheduler, monkeypatch):
    from core.hitl import HitlActiveWorkerRequestError

    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE):
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object())
        monkeypatch.setattr(runtime, "_start_idea_tool_server", lambda: None)
        monkeypatch.setattr(runtime, "_write_idea_tool_commands", lambda: None)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("test")
        payload = {"operation": "submit", "script": "job.sh", "key": uuid4().hex,
                   "owner": runtime.idea_tool_env()["NEURICO_SLURM_OWNER"]}
        with runtime._worker_request_lock, pytest.raises(HitlActiveWorkerRequestError):
            runtime.slurm_command(payload)
        for status in ("pending", "scoring_approval_pending", "scoring"):
            monkeypatch.setattr(runtime, "_pending_worker_command", Mock(return_value={"status": status}))
            with pytest.raises(HitlValidationError, match="No active"):
                runtime.slurm_command(payload)
        assert not scheduler.history
        runtime.clear_idea_tool_context()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("prior_plan", [False, True])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("broken_pipe", [False, True])
def test_live_replacement_during_real_slurm_wait(
    tmp_path, scheduler, mode, prior_plan, focused, broken_pipe, monkeypatch,
):
    """A provider dies mid-wait. Only the local helper should be killed."""
    from core.agent_runner import run_prebuilt_cli_agent

    PipelineState(tmp_path, focused_autoresearch=focused)
    manager = Mock()
    manager.review_phase_finish.side_effect = lambda **kw: kw["on_finalize"](
        {"status": "approved", "context": "Reviewed."}
    )
    with slurm.managed_compute(tmp_path, "launch", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=manager, hitl_mode=mode)
        provenance = {"parent_node_id": "a" * 40, "attempt_id": "attempt_001", "proposal_idea_id": "I1"}
        runtime.prepare_idea_tool_context(
            hitl_stage="plan" if prior_plan else "execution", actor="comment_handler",
            provenance=provenance, requires_human_approval=prior_plan and mode == "full",
        )
        monkeypatch.setattr(runtime, "_latest_worker_plan_idea_id", lambda: "I1")
        monkeypatch.setattr(runtime, "_finish_review_record", lambda **kw: {"idea_id": "I1"})
        monkeypatch.setattr(runtime, "_finish_human_plan_admission_from_review",
                            lambda review: {"record": {"idea_id": "I1"}})
        monkeypatch.setattr(runtime.log, "append", lambda record, **kw: record)
        launches = []
        private = tmp_path / ".neurico"

        def observe_wait(argv, **kwargs):
            response = scheduler(argv, **kwargs)
            if argv[0] == "squeue" and "--array" not in argv and scheduler.live:
                (private / "wait-observed").touch()
            return response

        service.run = observe_wait

        def cli(env, *args, ok=True):
            command = subprocess.run(args, env=env, cwd=tmp_path, text=True,
                                     capture_output=True, timeout=10)
            assert (command.returncode == 0) == ok, (command.stdout, command.stderr)
            return command.stdout + command.stderr

        def launch(prompt, prefix, *, record_continuation):
            env = runtime.idea_tool_env()
            launches.append(env)
            if record_continuation:
                runtime.register_worker_prompt(prompt)
                if prior_plan:
                    runtime.paths.plan_path.parent.mkdir(exist_ok=True, parents=True)
                    runtime.paths.plan_path.write_text("Plan")
                    cli(env, "hitl-finish-phase", "--summary", "Ready to execute")
                job = json.loads(cli(env, "hitl-slurm", "submit", "job.sh"))
                assert job["id"] == "100"
                assert job["metadata"]["attempt_id"] == "attempt_001"
                assert env["NEURICO_SLURM_OWNER"] not in (scheduler.history["100"] / "job.json").read_text()
                result = run_prebuilt_cli_agent(
                    command_argv=[sys.executable, "-c", """
import os, subprocess, sys, time
from pathlib import Path
Path('.neurico/worker-pgid').write_text(str(os.getpgrp()))
waiter = subprocess.Popen(['hitl-slurm', 'wait', '100'], stdin=subprocess.DEVNULL)
for _ in range(100):
    if Path('.neurico/wait-observed').exists() and waiter.poll() is None:
        if sys.argv[1] == "broken":
            os.close(0)
            time.sleep(10)
            Path('.neurico/late-write').touch()
        sys.exit(11)
    time.sleep(.05)
waiter.terminate()
sys.exit(20)
""", "broken" if broken_pipe else "exit"],
                    work_dir=tmp_path, prompt=prompt + ("x" * 2_000_000 if broken_pipe else ""),
                    env=env, provider="codex",
                    defer_provider_failure_to_runtime=True, timeout=10,
                    log_file=private / "worker.log", transcript_file=private / "transcript.log",
                )
                if broken_pipe:
                    assert result["provider_process_failed"] and not result["success"]
                    assert "full worker prompt" in result["error"]
                    assert not (private / "late-write").exists()
                return result

            assert len(launches) == 2
            assert (private / "wait-observed").exists()
            with pytest.raises(ProcessLookupError):
                os.killpg(int((private / "worker-pgid").read_text()), 0)
            if not broken_pipe:
                assert "local processes have stopped" in prompt
            assert "hitl-slurm list --all" in prompt and "100" in prompt
            assert "expired" in cli(launches[0], "hitl-slurm", "list", "--all", ok=False)
            assert env["NEURICO_SLURM_OWNER"] != launches[0]["NEURICO_SLURM_OWNER"]
            assert "expired" in cli(launches[0], "hitl-slurm", "cancel", "100", ok=False)
            assert "expired" in cli(launches[0], "hitl-finish-phase", "--summary", "Late", ok=False)
            assert "still pending" in cli(env, "hitl-finish-phase", "--summary", "Early", ok=False)
            assert manager.review_phase_finish.call_count == int(prior_plan)
            active, = json.loads(cli(env, "hitl-slurm", "list"))["active"]
            assert active["id"] == "100"
            scheduler.live.clear()
            finished = json.loads(cli(env, "hitl-slurm", "wait", "100"))
            assert finished["state"] == "COMPLETED"
            assert json.loads(cli(env, "hitl-slurm", "list")) == {"ok": True, "active": []}
            history = json.loads(cli(env, "hitl-slurm", "list", "--all"))
            assert history["active"] == []
            assert [(j["id"], j["state"]) for j in history["inactive"]] == [("100", "COMPLETED")]
            cli(env, "hitl-finish-phase", "--summary", "Experiment completed")
            return {"success": True}

        try:
            _, finish = run_worker_with_replacements(
                runtime=runtime, launch_worker=launch, prompt="Continue the candidate",
                log_prefix="candidate", phase="stage", worker_name="candidate worker",
            )
            assert finish["approved"] and len(launches) == 2
            assert manager.review_phase_finish.call_count == 1 + int(prior_plan)
            assert PipelineState.read_focused_autoresearch(tmp_path) is focused
            assert sum(c[0] == "sbatch" for c in scheduler.calls) == 1
            assert not any(c[0] == "scancel" for c in scheduler.calls)
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("stage", ["resource_finder", "rule_maker", "experiment_runner"])
def test_registry_across_workers_and_revisions(tmp_path, scheduler, monkeypatch, stage, mode):
    from core.hitl_runtime_state import HitlRuntimeState

    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        scheduler.keep_scorer = True
        service.submit("scorer", "job.sh", stage="scorer", key=uuid4().hex)
        runtime = HitlRuntime(tmp_path, stage, manager=object(), hitl_mode=mode)
        monkeypatch.setattr(runtime, "_start_idea_tool_server", lambda: None)
        monkeypatch.setattr(runtime, "_write_idea_tool_commands", lambda: None)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")
        original = runtime._slurm_owner

        def command(op, **kwargs):
            return runtime.slurm_command({"operation": op, "owner": runtime._slurm_owner, **kwargs})

        submission = {"script": "job.sh", "key": uuid4().hex}
        first = command("submit", **submission)
        second = command("submit", script="job.sh", key=uuid4().hex)
        assert first["id"] == "101" and second["id"] == "102"
        runtime.end_slurm_worker()
        accepted = Mock(return_value={"final": True})
        monkeypatch.setattr(runtime, "_finish_tool_phase_locked", accepted)
        for token in (None, original):
            with pytest.raises(HitlValidationError, match="expired"):
                runtime.finish_tool_phase({}, invocation=token)

        # One job ends in the gap. Its failure remains visible but is not a live writer.
        scheduler.live.pop("101")
        scheduler.score_state = "FAILED"
        runtime.begin_slurm_worker("again", replacement=True)
        current = runtime._slurm_owner
        with pytest.raises(HitlValidationError, match="expired"):
            runtime.resume_pending_worker_command(invocation=original)
        with pytest.raises(HitlValidationError, match="expired"):
            runtime.slurm_command({"operation": "submit", "owner": original, **submission})
        assert command("submit", **submission)["id"] == first["id"]
        history = command("list", all=True)
        active_only = command("list")
        assert set(active_only) == {"active"}
        assert without_observation_time(active_only["active"]) == without_observation_time(history["active"])
        assert [job["id"] for job in history["active"]] == ["102"]
        assert [(job["id"], job["state"]) for job in history["inactive"]] == [("101", "FAILED")]
        for op in ("status", "cancel"):
            with pytest.raises(HitlValidationError, match="Unknown job"):
                command(op, id="100")
        scheduler.offline = True
        with pytest.raises(HitlValidationError, match="offline"):
            runtime.finish_tool_phase({}, invocation=current)
        scheduler.offline = False
        with pytest.raises(HitlValidationError, match="102"):
            runtime.finish_tool_phase({}, invocation=current)
        accepted.assert_not_called()
        assert command("cancel", id="102")["state"] == "CANCELLED"
        assert list(scheduler.live) == ["100"]
        runtime.transition_worker_stage("review")
        assert command("list") == {"active": []}
        assert [j["state"] for j in command("list", all=True)["inactive"]] == ["CANCELLED", "FAILED"]
        assert runtime.finish_tool_phase({}, invocation=current)["final"]
        accepted.assert_called_once()
        assert len(scheduler.history) == 3
        assert HitlRuntimeState(tmp_path).pending_worker_command() is None
        runtime.clear_idea_tool_context()
        assert list(scheduler.live) == ["100"]
    assert not scheduler.live


@pytest.mark.parametrize("mode", ["auto", "full"])
def test_finish_racing_worker_revocation(tmp_path, scheduler, mode, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    with slurm.managed_compute(tmp_path, "race", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
        monkeypatch.setattr(runtime, "_start_idea_tool_server", lambda: None)
        monkeypatch.setattr(runtime, "_write_idea_tool_commands", lambda: None)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")
        token = runtime._slurm_owner
        runtime.slurm_command(dict(operation="submit", owner=token, key=uuid4().hex, script="job.sh"))
        reached, release = Event(), Event()

        def blocked_queue(argv, **kwargs):
            if argv[0] == "squeue":
                reached.set()
                assert release.wait(5)
            return scheduler(argv, **kwargs)

        service.run = blocked_queue
        with patch.object(HitlWorkspaceWriteGuard, "public_fingerprint") as fingerprint:
            with ThreadPoolExecutor(max_workers=2) as pool:
                finish = pool.submit(runtime.finish_tool_phase, {"summary": "ready"}, invocation=token)
                assert reached.wait(5)
                revoke = pool.submit(runtime.end_slurm_worker)
                release.set()
                with pytest.raises(HitlValidationError, match="100"):
                    finish.result(timeout=5)
                revoke.result(timeout=5)
            with pytest.raises(HitlValidationError, match="expired"):
                runtime.finish_tool_phase({}, invocation=token)
            runtime.begin_slurm_worker("again", replacement=True)
            with pytest.raises(HitlValidationError, match="expired"):
                runtime.finish_tool_phase({}, invocation=token)
            with pytest.raises(HitlValidationError, match="100"):
                runtime.finish_tool_phase({}, invocation=runtime._slurm_owner)
            fingerprint.assert_not_called()
        runtime.clear_idea_tool_context()
        assert "100" in scheduler.live
    assert not scheduler.live


@pytest.mark.parametrize("old_owner", ["scorer", "previous-worker-id"])
def test_old_records_cancelled_before_switch_to_local(tmp_path, scheduler, old_owner):
    service = slurm.NativeSlurm(tmp_path, "old")
    service.connect()
    service.submit("experiment", "job.sh", stage="experiment_runner", key=uuid4().hex)
    path = scheduler.history["100"] / "job.json"
    record = json.loads(path.read_text())
    record.pop("kind")
    record.pop("metadata")
    record.update(version=1, owner=old_owner)
    path.write_text(json.dumps(record))
    with slurm.managed_compute(tmp_path, "new", "local"):
        assert not scheduler.live
        recovered = json.loads(path.read_text())
        assert recovered["done"]
        assert recovered["kind"] == ("scorer" if old_owner == "scorer" else "experiment")
        assert "owner" not in recovered


def test_saved_resources_and_job_isolation(tmp_path, scheduler, monkeypatch):
    from core.hitl_workspace_view import HitlWorkspaceView

    view = HitlWorkspaceView(tmp_path)
    assert view.interface_projection()["live"]["scorer_resources"] == ScorerResources().to_dict()
    cpu = ScorerResources(gpu_count=0, partition="cpu", cpus=16, time="03:00:00")
    gpu = ScorerResources(gpu_count=2, gpu_type="h100")
    private = tmp_path.parent / (tmp_path.name + "-private")
    (private / "scoring").mkdir(parents=True)
    monkeypatch.setenv("NEURICO_DSI_SCORER_ARGS", "--bad-option=wrong")
    with slurm.managed_compute(tmp_path, "one", slurm.NATIVE, scorer_resources=cpu.to_dict()) as service:
        job = service.submit("experiment", "job.sh", stage="experiment_runner", key=uuid4().hex)
        service.cancel(key=job["key"])
        assert ScorerResources.load(tmp_path) == cpu
        assert view.interface_projection()["live"]["scorer_resources"] == cpu.to_dict()
        for _ in range(2):
            assert service.score(private, ["python", "eval.py"], 60)["return_code"] == 0
    with slurm.managed_compute(tmp_path, "two", "local"):
        assert ScorerResources.load(tmp_path) == cpu
    with slurm.managed_compute(tmp_path, "three", slurm.NATIVE) as service:
        assert service.scorer_options == cpu.arguments()
        assert service.score(private, ["python", "eval.py"], None)["return_code"] == 0
    scheduler.offline = True
    with pytest.raises(slurm.SlurmError):
        with slurm.managed_compute(tmp_path, "bad", slurm.NATIVE, scorer_resources=gpu.to_dict()):
            pytest.fail("preflight must fail")
    scheduler.offline = False
    assert ScorerResources.load(tmp_path) == cpu
    with slurm.managed_compute(tmp_path, "four", slurm.NATIVE, scorer_resources=gpu.to_dict()) as service:
        assert service.score(private, ["python", "eval.py"], None)["return_code"] == 0
    assert view.interface_projection()["live"]["scorer_resources"] == gpu.to_dict()
    experiment, *scorers = [argv for argv in scheduler.calls if argv[0] == "sbatch"]
    assert not set(cpu.arguments()).intersection(experiment)
    assert len(scorers) == 4
    for argv in scorers[:3]:
        assert not any(a.startswith("--gres=") for a in argv)
        assert argv[-5:-1] == list(cpu.arguments())
    assert "--gres=gpu:h100:2" in scorers[3]


def test_legacy_resource_environment_is_frozen_at_launch(tmp_path, scheduler, monkeypatch):
    monkeypatch.setenv("NEURICO_DSI_SCORER_ARGS", "--partition=legacy --cpus-per-task=5")
    with slurm.managed_compute(tmp_path, "launch", slurm.NATIVE) as service:
        monkeypatch.setenv("NEURICO_DSI_SCORER_ARGS", "--partition=changed")
        assert service.scorer_options == ("--partition=legacy", "--cpus-per-task=5")
    assert ScorerResources.load(tmp_path) is None


def test_corrupt_preferences_can_be_replaced(tmp_path, scheduler):
    from core.hitl_paths import hitl_scorer_resources_path
    from core.hitl_workspace_view import HitlWorkspaceView

    path = hitl_scorer_resources_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("{")
    view = HitlWorkspaceView(tmp_path)
    with slurm.managed_compute(tmp_path, "local", "local"):
        assert view.live_status()["scorer_resources_error"]
    with pytest.raises(ValueError, match="saved scoring resources"):
        with slurm.managed_compute(tmp_path, "native", slurm.NATIVE):
            pytest.fail("must not silently substitute defaults")
    with slurm.managed_compute(tmp_path, "retry", slurm.NATIVE,
                               scorer_resources=ScorerResources().to_dict()):
        assert not view.live_status()["scorer_resources_error"]


def _experiment_callback(tmp_path, mode, backend, monkeypatch):
    from core import hitl_autoresearch as research
    from core.compute_backend import attach_runtime_compute_backend

    idea = attach_runtime_compute_backend({"idea": {}}, backend)
    logs = tmp_path / ".neurico" / "attempt"
    logs.mkdir(parents=True)
    monkeypatch.delenv("NEURICO_DSI_REMOTE_ROOT", raising=False)
    monkeypatch.delenv("NEURICO_DSI_RSYNC_REMOTE_ROOT", raising=False)
    agent = Mock(return_value={"success": True})
    monkeypatch.setattr("core.agent_runner.run_prebuilt_cli_agent", agent)
    with patch.object(research.HitlAutoResearchController, "run", autospec=True) as run:
        research.run_hitl_autoresearch_loop(
            idea, "test", tmp_path, logs, 1, hitl_manager=Mock(), hitl_mode=mode,
        )
    callback = run.call_args.args[0].hitl_comment_mode

    def invoke(name):
        return callback(idea, tmp_path, "prompt", name, logs_dir=logs)

    return invoke, agent, logs


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
def test_managed_artifacts_survive_worker_handoff(tmp_path, scheduler, monkeypatch, mode, focused):
    PipelineState(tmp_path, focused_autoresearch=focused)
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        invoke, agent, logs = _experiment_callback(tmp_path, mode, slurm.NATIVE, monkeypatch)
        job = service.submit("experiment", "job.sh", stage="execution", key=uuid4().hex)
        private = tmp_path / ".neurico" / "runs" / "run" / "slurm" / job["key"]
        record = (private / "job.json").read_bytes()
        output = private / f"slurm_{job['id']}_0.out"
        output.write_text("running")
        public = tmp_path / "dsi-slurm-artifacts" / job["id"] / "result"
        archived = logs / "dsi-slurm-artifacts" / job["id"] / "previous"
        for path in (public, archived):
            path.parent.mkdir(parents=True)
            path.write_text(path.name)
        before = HitlWorkspaceWriteGuard.public_fingerprint(tmp_path)
        agent.side_effect = [{"success": False}, {"success": True}]
        for name, success in (("initial", False), ("replacement", True)):
            assert invoke(name)["success"] is success
            assert public.read_text() == "result"
            assert archived.read_text() == "previous"
            assert HitlWorkspaceWriteGuard.public_fingerprint(tmp_path) == before
            assert (private / "job.json").read_bytes() == record
            assert output.read_text() == "running"
            env = agent.call_args.kwargs["env"]
            assert "NEURICO_DSI_REMOTE_ROOT" not in env
            assert "NEURICO_DSI_RSYNC_REMOTE_ROOT" not in env


@pytest.mark.parametrize("backend", ["dsi-slurm", slurm.NATIVE, "local"])
def test_artifacts_without_managed_native_service(tmp_path, monkeypatch, backend):
    invoke, agent, logs = _experiment_callback(tmp_path, "full", backend, monkeypatch)
    relative = Path("dsi-slurm-artifacts/123/output")
    (tmp_path / relative).parent.mkdir(parents=True)
    (tmp_path / relative).write_text("legacy")
    remote = {"remote_root": "/remote", "rsync_remote_root": "host:/remote"}
    with (
        patch("core.dsi_slurm_remote.create_remote_workspace", return_value=remote) as create,
        patch("core.dsi_slurm_remote.remove_remote_workspace") as remove,
    ):
        assert invoke("worker")["success"]
    assert create.called == remove.called == (backend == "dsi-slurm")
    env = agent.call_args.kwargs["env"]
    assert ("NEURICO_DSI_REMOTE_ROOT" in env) == (backend != "local")
    if backend == "local":
        assert (tmp_path / relative).read_text() == "legacy"
        assert not (logs / relative).exists()
    else:
        assert (logs / relative).read_text() == "legacy"
        assert not (tmp_path / relative).exists()


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("workflow", ["ordinary", None], ids=["ordinary", "autoresearch"])
@pytest.mark.parametrize("status", [200, 503])
def test_truncated_submission_reply_retries_same_job(
    tmp_path, scheduler, monkeypatch, capsys, mode, focused, workflow, status,
):
    from http.client import HTTPResponse
    from io import BytesIO
    from urllib.error import HTTPError
    from core import hitl_slurm

    PipelineState(tmp_path, workflow=workflow, focused_autoresearch=focused)
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=Mock(), hitl_mode=mode)
        monkeypatch.setattr(runtime, "_start_idea_tool_server", lambda: None)
        monkeypatch.setattr(runtime, "_write_idea_tool_commands", lambda: None)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("first")
        monkeypatch.setenv("NEURICO_HITL_URL", "http://127.0.0.1")
        monkeypatch.setenv("NEURICO_HITL_TOKEN", "test")
        monkeypatch.setenv("NEURICO_SLURM_OWNER", runtime._slurm_owner)
        requests = []

        def reply(request, timeout):
            payload = json.loads(request.data)
            requests.append(payload)
            result = runtime.slurm_command(payload)
            code = status if len(requests) == 1 else 200
            body = json.dumps({"ok": True, **result} if code == 200 else {"error": "lost"}).encode()
            headers = f"HTTP/1.1 {code} Reply\r\nContent-Length: {len(body)}\r\n\r\n".encode()
            stream = BytesIO(headers + (body[:6] if len(requests) == 1 else body))
            response = HTTPResponse(Mock(makefile=Mock(return_value=stream)))
            response.begin()
            if code != 200:
                raise HTTPError(request.full_url, code, "lost", response.headers, response)
            return response

        monkeypatch.setattr("urllib.request.urlopen", reply)
        try:
            capsys.readouterr()
            assert hitl_slurm.main(["submit", "job.sh"]) == 2
            key, = service.jobs
            assert f"--key {key}" in capsys.readouterr().err
            runtime.end_slurm_worker()
            runtime.begin_slurm_worker("replacement", replacement=True)
            monkeypatch.setenv("NEURICO_SLURM_OWNER", runtime._slurm_owner)
            assert hitl_slurm.main(["submit", "job.sh", "--key", key]) == 0
            assert json.loads(capsys.readouterr().out)["id"] == "100"
            assert [request["key"] for request in requests] == [key, key]
            assert sum(argv[0] == "sbatch" for argv in scheduler.calls) == 1
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
def test_worker_submission_outcomes(tmp_path, scheduler, monkeypatch, capsys, mode, focused):
    from core import hitl_slurm
    from core.hitl_tool_client import HitlToolClientError

    PipelineState(tmp_path, focused_autoresearch=focused)
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
        monkeypatch.setattr(runtime, "_start_idea_tool_server", lambda: None)
        monkeypatch.setattr(runtime, "_write_idea_tool_commands", lambda: None)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")
        accepted = Mock(return_value={"final": True})
        monkeypatch.setattr(runtime, "_finish_tool_phase_locked", accepted)

        def post(endpoint, payload):
            assert endpoint == "/slurm"
            try:
                return {"ok": True, **runtime.slurm_command(payload)}
            except HitlValidationError as exc:
                raise HitlToolClientError(str(exc)) from exc

        monkeypatch.setattr(hitl_slurm, "post_to_runtime", post)

        def invoke(*args, code=0):
            monkeypatch.setenv("NEURICO_SLURM_OWNER", runtime._slurm_owner)
            capsys.readouterr()
            status = hitl_slurm.main(list(args))
            out, err = capsys.readouterr()
            assert status == code, (args, out, err)
            if code == 2:
                assert f"--key {args[-1]}" in err and "without --key" not in err
                return
            result = json.loads(out)
            if code == 1 and args[0] == "submit":
                assert result["state"] == "SUBMISSION_FAILED" and result["done"] and not result["ok"]
                assert "without --key" in err and "release" not in out
            return result

        def fail(argv, **kwargs):
            if argv[0] == "sbatch" and reject:
                return subprocess.CompletedProcess(argv, 1, "", "invalid partition")
            if argv[:2] == ["scontrol", "release"]:
                return subprocess.CompletedProcess(argv, 1, "", "release refused")
            return scheduler(argv, **kwargs)

        try:
            # Reject blocking directives before registering or calling sbatch.
            for flag in ("--wait", "-W", "-QW", "-WQ", "-vQW", "-WJStudy", "--time=1 --wait # wait here", '"-W"'):
                (tmp_path / "job.sh").write_text(f"#!/bin/bash\n#SBATCH {flag}\ntrue\n")
                monkeypatch.setenv("NEURICO_SLURM_OWNER", runtime._slurm_owner)
                capsys.readouterr()
                assert hitl_slurm.main(["submit", "job.sh"]) == 2
                assert "hitl-slurm wait JOB_ID" in capsys.readouterr().err
                assert not service.jobs and not any(c[0] == "sbatch" for c in scheduler.calls)
            (tmp_path / "job.sh").write_text(
                '#!/bin/bash\n# --wait\n#SBATCH --wait-all-nodes=1 # -W\n'
                '#SBATCH -JWorldModel -QJWorldModel -AWest -pWest -oWork.out\n'
                '#SBATCH --comment="example -QW"\n#SBATCH --comment "--wait"\nwait\n#SBATCH -W\n#SLURM -W\n'
            )
            service.run = fail
            reject = True
            rejected = invoke("submit", "job.sh", code=1)
            assert "invalid partition" in rejected["reason"] and "error" not in rejected
            assert service.jobs[rejected["key"]]["state"] == "REJECTED"
            reject = False
            invoke("submit", "job.sh", "--key", rejected["key"], code=1)
            failed = invoke("submit", "job.sh", code=1)
            assert failed["id"] == "100" and not scheduler.live
            record = json.loads((scheduler.history["100"] / "job.json").read_text())
            assert record["interrupted_submission"] and record["state"] == "STOPPED"
            runtime.end_slurm_worker()
            runtime.begin_slurm_worker("again", replacement=True)
            service.run = scheduler
            script = tmp_path / "job.sh"
            script.unlink()
            assert invoke("submit", "job.sh", "--key", rejected["key"], code=1) == rejected
            assert invoke("submit", "job.sh", "--key", failed["key"], code=1) == failed
            script.write_text("#!/bin/bash\ntrue\n")
            assert invoke("wait", "100", code=1)["state"] == "SUBMISSION_FAILED"
            assert invoke("status", "100")["state"] == "SUBMISSION_FAILED"
            assert not invoke("list")["active"]
            assert [j["state"] for j in invoke("list", "--all")["inactive"]] == [
                "SUBMISSION_FAILED", "SUBMISSION_FAILED",
            ]
            scheduler.lose_response = True
            key = uuid4().hex
            invoke("submit", "job.sh", "--key", key, code=2)
            scheduler.lose_response = False
            script.write_text("#!/bin/bash\n#SBATCH --wait\ntrue\n")
            assert invoke("submit", "job.sh", "--key", key, code=1)["id"] == "101"
            assert not scheduler.live
            script.write_text("#!/bin/bash\ntrue\n")
            job = invoke("submit", "job.sh")
            assert job["id"] == "102" and job["state"] == "PENDING"
            assert invoke("submit", "job.sh", "--key", job["key"]) == job
            assert len(scheduler.history) == 3
            name, _, cwd = scheduler.live["102"]
            scheduler.live["102"] = name, "RUNNING", cwd
            assert invoke("status", "102")["state"] == "RUNNING"
            scheduler.live.clear()
            scheduler.score_state = "UNKNOWN"
            with pytest.raises(HitlValidationError, match="102 .*PENDING"):
                runtime.finish_tool_phase({}, invocation=runtime._slurm_owner)
            assert service.jobs[job["key"]]["state"] == "ACCOUNTING"
            accepted.assert_not_called()
            scheduler.score_state = "OUT_OF_MEMORY"
            scheduler.score_exit = "0:9"
            result = invoke("wait", "102", code=1)
            assert result["state"] == "FAILED" and result["reason"] == "OUT_OF_MEMORY"
            assert result["outcomes"] == [["102", "OUT_OF_MEMORY", "0:9"]]
            assert invoke("submit", "job.sh", "--key", job["key"]) == result

            def interrupted(argv, **kwargs):
                reply = scheduler(argv, **kwargs)
                if argv[0] == "sbatch" and len(scheduler.history) == 4:
                    return subprocess.CompletedProcess(argv, -15, "", "")
                if argv[:2] == ["scontrol", "release"]:
                    scheduler.live.clear()
                    raise subprocess.TimeoutExpired(argv, 20)
                return reply

            service.run = interrupted
            key = uuid4().hex
            invoke("submit", "job.sh", "--key", key, code=2)
            failed = invoke("submit", "job.sh", "--key", key, code=1)
            assert failed["id"] == "103" and "signal 15" in failed["reason"]
            scheduler.score_state = "COMPLETED"
            scheduler.score_exit = "0:0"
            completed = invoke("submit", "job.sh")
            assert completed["state"] == "COMPLETED" and completed["id"] == "104"
            assert invoke("submit", "job.sh", "--key", completed["key"]) == completed
            assert invoke("wait", "104") == completed
            assert len(scheduler.history) == 5
            assert runtime.finish_tool_phase({}, invocation=runtime._slurm_owner)["final"]
            accepted.assert_called_once()
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("state,done,expected", [
    ("HELD", False, "SUBMITTING"), ("SUBMITTING", False, "SUBMITTING"),
    ("ACCOUNTING", False, "PENDING"), ("STOPPED", False, "PENDING"),
    ("STOPPED", True, "CANCELLED"), ("CANCELLED", True, "CANCELLED"),
    ("RUNNING,PENDING", False, "RUNNING"), ("COMPLETING", False, "RUNNING"),
    ("ABANDONED", True, "SUBMISSION_FAILED"), ("REJECTED", True, "SUBMISSION_FAILED"),
    ("INACTIVE", True, "FAILED"), ("COMPLETED", True, "COMPLETED"),
    ("TIMEOUT", True, "FAILED"), ("NODE_FAIL", True, "FAILED"),
])
def test_worker_state(state, done, expected):
    assert slurm.worker_state(dict(state=state, done=done)) == expected


@pytest.mark.parametrize("kind", ["experiment", "scorer"])
@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("recovery", ["close", "restart"])
def test_signalled_sbatch_reconciliation(tmp_path, scheduler, cleanup_clock, kind, accepted, recovery):
    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    key = uuid4().hex
    cwd = tmp_path if kind == "experiment" else tmp_path.parent / "private-scorer"

    def killed(argv, **kwargs):
        if argv[0] != "sbatch":
            return scheduler(argv, **kwargs)
        if accepted:
            scheduler(argv, **kwargs)
        return subprocess.CompletedProcess(argv, -9, "", "")

    service.run = killed
    with pytest.raises(slurm.SlurmError, match="signal 9"):
        service.submit(kind, "job.sh", key=key, stage=kind, cwd=cwd)
    record = service._directory(service.jobs[key]) / "job.json"
    intent = json.loads(record.read_text())
    assert not intent["done"] and not intent["id"] and intent["state"] == "SUBMITTING"
    if recovery == "restart":
        scheduler.offline = True
        with pytest.raises(slurm.SlurmError, match="cleanup pending"):
            slurm.NativeSlurm(tmp_path, "offline").recover()
        assert not json.loads(record.read_text())["done"]
        scheduler.offline = False
        slurm.NativeSlurm(tmp_path, "restart").recover()
    else:
        service.close()
    final = json.loads(record.read_text())
    assert final["done"] and final["state"] == ("STOPPED" if accepted else "ABANDONED")
    assert "signal 9" in final["reason"]
    assert not scheduler.live and scheduler.cancelled == ({"100"} if accepted else set())
    assert not any(cmd[:2] == ["scontrol", "release"] for cmd in scheduler.calls)


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("workflow", ["ordinary", None], ids=["ordinary", "autoresearch"])
@pytest.mark.parametrize("outcome", [
    "SIGNAL", "COMPLETED", "FAILED", "TIMEOUT", "OUT_OF_MEMORY", "PREEMPTED",
    "CANCELLED", "mixed", "partial_success", "all_cancelled",
])
def test_uncertain_submission_worker_handoff(
    tmp_path, scheduler, cleanup_clock, monkeypatch, mode, focused, workflow, outcome,
):
    PipelineState(tmp_path, workflow=workflow, focused_autoresearch=focused)
    if outcome in {"mixed", "partial_success", "all_cancelled"}:
        scheduler.array_ids["100"] = [2, 7]
        sibling = {"mixed": "FAILED", "partial_success": "COMPLETED",
                   "all_cancelled": "CANCELLED"}[outcome]
        scheduler.array_results["100"] = [(2, "CANCELLED", "0:15"),
                                           (7, sibling, "1:0" if sibling == "FAILED" else "0:0")]
    else:
        scheduler.score_state = outcome
        scheduler.score_exit = "7:0" if outcome == "FAILED" else "0:0"

    def uncertain(argv, **kwargs):
        result = scheduler(argv, **kwargs)
        if outcome == "SIGNAL" and argv[0] == "sbatch":
            return subprocess.CompletedProcess(argv, -15, "", "")
        if argv[:2] == ["scontrol", "release"]:
            scheduler.live.clear()
            raise subprocess.TimeoutExpired(argv, 20)
        return result

    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        service.run = uncertain
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=Mock(), hitl_mode=mode)
        monkeypatch.setattr(runtime, "_start_idea_tool_server", lambda: None)
        monkeypatch.setattr(runtime, "_write_idea_tool_commands", lambda: None)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")
        key = uuid4().hex

        def command(operation, **kwargs):
            return runtime.slurm_command(dict(operation=operation, owner=runtime._slurm_owner, **kwargs))

        try:
            if outcome == "SIGNAL":
                with pytest.raises(HitlValidationError, match="signal 15"):
                    command("submit", key=key, script="job.sh")
                assert scheduler.live and not service.jobs[key]["done"]
            else:
                original = command("submit", key=key, script="job.sh")
            runtime.end_slurm_worker()
            runtime.begin_slurm_worker("replacement", replacement=True)
            retry = command("submit", key=key, script="job.sh")
            expected = {"SIGNAL": "SUBMISSION_FAILED", "CANCELLED": "SUBMISSION_FAILED",
                        "all_cancelled": "SUBMISSION_FAILED", "partial_success": "CANCELLED",
                        "COMPLETED": "COMPLETED"}.get(outcome, "FAILED")
            assert retry["state"] == expected and retry["done"]
            assert retry == command("status", id="100")
            if outcome == "SIGNAL":
                assert "signal 15" in retry["reason"] and scheduler.cancelled == {"100"}
            else:
                assert original == retry
            assert command("list", all=True)["inactive"][0]["state"] == expected
            assert not service.refresh("experiment", phase_finish=True)
            assert sum(cmd[0] == "sbatch" for cmd in scheduler.calls) == 1
            record = json.loads((scheduler.history["100"] / "job.json").read_text())
            assert record["interrupted_submission"] == (expected == "SUBMISSION_FAILED")
            if expected != "SUBMISSION_FAILED":
                assert len(record["outcomes"]) == (2 if scheduler.array_ids else 1)
                assert record["state"] == {"mixed": "FAILED", "partial_success": "CANCELLED"}.get(
                    outcome, outcome)
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("failure", [False, True])
def test_lost_release_requires_full_array_accounting_on_restart(
    tmp_path, scheduler, cleanup_clock, failure,
):
    scheduler.array_ids["100"] = [0, 1]
    scheduler.array_results["100"] = [(0, "COMPLETED", "0:0")]
    service = slurm.NativeSlurm(tmp_path, "first")
    service.connect()
    key = uuid4().hex

    def interrupted(argv, **kwargs):
        result = scheduler(argv, **kwargs)
        if argv[:2] == ["scontrol", "release"]:
            scheduler.live.clear()
            raise subprocess.TimeoutExpired(argv, 20)
        return result

    service.run = interrupted
    with pytest.raises(slurm.SlurmError, match="cleanup pending"):
        service.submit("experiment", "job.sh", key=key, stage="experiment_runner")
    record = scheduler.history["100"] / "job.json"
    pending = json.loads(record.read_text())
    assert pending["interrupted_submission"] and not pending["done"]
    scheduler.array_results["100"].append((1, "FAILED", "2:0") if failure else (1, "COMPLETED", "0:0"))
    slurm.NativeSlurm(tmp_path, "restart").recover()
    final = json.loads(record.read_text())
    assert final["done"] and not final["interrupted_submission"] and len(final["outcomes"]) == 2
    assert final["state"] == ("FAILED" if failure else "COMPLETED")
    assert not scheduler.cancelled and len(scheduler.history) == 1


@pytest.mark.parametrize("cleanup", ["offline", "already_inactive", "lost_cancel_response"])
def test_release_timeout_requires_verified_cleanup(tmp_path, scheduler, cleanup):
    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    key = uuid4().hex
    payload = dict(operation="submit", script="job.sh", key=key)

    def uncertain(argv, **kwargs):
        if argv[:2] == ["scontrol", "release"]:
            if cleanup == "already_inactive":
                scheduler.live.clear()
            scheduler.offline = cleanup == "offline"
            raise subprocess.TimeoutExpired(argv, 20)
        result = scheduler(argv, **kwargs)
        if argv[0] == "scancel" and cleanup == "lost_cancel_response":
            raise subprocess.TimeoutExpired(argv, 20)
        return result

    service.run = uncertain
    if cleanup == "offline":
        with pytest.raises(slurm.SlurmError, match="cleanup pending"):
            with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
                service.run = uncertain
                with pytest.raises(slurm.SlurmError, match="cleanup pending"):
                    service.worker_command("execution", payload, metadata={})
                assert service.closed and scheduler.live
                with pytest.raises(slurm.SlurmError, match="closed"):
                    service.worker_command("execution", payload, metadata={})
        record = json.loads((scheduler.history["100"] / "job.json").read_text())
        assert record["interrupted_submission"] and not record["done"]
        assert slurm.worker_state(record) == "SUBMITTING"
        scheduler.offline = False
        service = slurm.NativeSlurm(tmp_path, "restart")
        service.recover()
        assert slurm.worker_state(service.jobs[key]) == "SUBMISSION_FAILED"
    else:
        for _ in range(2):
            result = service.worker_command("execution", payload, metadata={})
            expected = "COMPLETED" if cleanup == "already_inactive" else "SUBMISSION_FAILED"
            assert result["state"] == expected and result["done"]
        assert service.jobs[key]["state"] == (
            "COMPLETED" if cleanup == "already_inactive" else "STOPPED"
        )
        assert not service.refresh("experiment", phase_finish=True)
    assert not scheduler.live and len(scheduler.history) == 1


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("failure", ["HELD", "PENDING", "STOPPED"])
def test_compute_summary_failure_during_worker_job(tmp_path, scheduler, caplog, mode, focused, failure):
    PipelineState(tmp_path, focused_autoresearch=focused)
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")
        key = uuid4().hex
        publish = service._publish

        def fail_summary():
            if service.jobs[key]["state"] == failure:
                raise OSError("summary unavailable")
            publish()

        def command(operation, **kwargs):
            return runtime.slurm_command(dict(operation=operation, owner=runtime._slurm_owner, **kwargs))

        try:
            with patch.object(service, "_publish", fail_summary):
                job = command("submit", script="job.sh", key=key)
                assert job["id"] == "100" and job["state"] == "PENDING"
                assert command("submit", script="job.sh", key=key)["id"] == "100"
                assert len(scheduler.history) == 1
                assert sum(c[:2] == ["scontrol", "release"] for c in scheduler.calls) == 1
                name, _, cwd = scheduler.live["100"]
                scheduler.live["100"] = name, "RUNNING", cwd
                assert command("status", id="100")["state"] == "RUNNING"
                assert slurm.compute_state(tmp_path)["jobs"] == {"100": "RUNNING"}
                assert command("cancel", id="100")["state"] == "CANCELLED"
            assert "Failed to update compute summary" in caplog.text
            record = json.loads((scheduler.history["100"] / "job.json").read_text())
            assert record["done"] and record["state"] == "STOPPED"
            assert not scheduler.live and not service.refresh("experiment", phase_finish=True)
        finally:
            runtime.clear_idea_tool_context()
    with slurm.managed_compute(tmp_path, "next", slurm.NATIVE):
        assert slurm.compute_state(tmp_path)["jobs"] == {}


def test_compute_summary_failure_during_scoring(tmp_path, scheduler, isolated_score, caplog):
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        with patch.object(service, "_publish", side_effect=OSError("summary unavailable")):
            result = isolated_score()
        assert result["success"] and result["results"] == {"score": 0.75}
        assert "Failed to update compute summary" in caplog.text
        assert json.loads((scheduler.history["100"] / "job.json").read_text())["done"]
        assert not scheduler.live and service.failure is None


def test_compute_summary_required_at_startup(tmp_path, scheduler):
    with patch.object(slurm.NativeSlurm, "_publish", side_effect=OSError("backend unavailable")):
        with pytest.raises(OSError, match="backend unavailable"):
            with slurm.managed_compute(tmp_path, "run", slurm.NATIVE):
                pytest.fail("backend selection must be persisted before launch")
    assert not scheduler.history and slurm.service_for(tmp_path) is None


def test_job_record_required_before_release(tmp_path, scheduler):
    write = slurm.atomic_write_json

    def fail_held(path, record):
        if path.name == "job.json" and record["state"] == "HELD":
            raise OSError("job record unavailable")
        write(path, record)

    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        with patch.object(slurm, "atomic_write_json", fail_held):
            with pytest.raises(OSError, match="job record unavailable"):
                service.submit("experiment", "job.sh", key=uuid4().hex, stage="execution")
        assert not any(c[:2] == ["scontrol", "release"] for c in scheduler.calls)
    assert scheduler.cancelled == {"100"} and not scheduler.live


def test_failed_release_still_cancels_on_record_error(tmp_path, scheduler, monkeypatch):
    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    key = uuid4().hex
    write = slurm.atomic_write_json

    def fail_once(path, record):
        if record.get("interrupted_submission"):
            monkeypatch.setattr(slurm, "atomic_write_json", write)
            raise OSError("write failed")
        write(path, record)

    def fail_release(argv, **kwargs):
        if argv[:2] == ["scontrol", "release"]:
            return subprocess.CompletedProcess(argv, 1, "", "failed")
        return scheduler(argv, **kwargs)

    service.run = fail_release
    monkeypatch.setattr(slurm, "atomic_write_json", fail_once)
    with pytest.raises(OSError, match="write failed"):
        service.submit("experiment", "job.sh", key=key, stage="execution")
    assert not scheduler.live
    with pytest.raises(slurm.SubmissionFailed):
        service.submit("experiment", "job.sh", key=key, stage="execution")
    assert len(scheduler.history) == 1


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
def test_replacement_reconstructs_experiments(tmp_path, scheduler, mode, focused, monkeypatch):
    PipelineState(tmp_path, focused_autoresearch=focused)
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")
        owner = runtime._slurm_owner
        accepted = Mock(return_value={"final": True})
        monkeypatch.setattr(runtime, "_finish_tool_phase_locked", accepted)

        def command(*args, ok=True):
            proc = subprocess.run(["hitl-slurm", *args], env=runtime.idea_tool_env(),
                                  cwd=tmp_path, timeout=10, text=True, capture_output=True)
            assert proc.returncode == (0 if ok else 1), (proc.stdout, proc.stderr)
            return json.loads(proc.stdout)

        try:
            for directive in ("#SLURM --wait", "#SLURM -p dev", "#SBATCH -QW", "#SBATCH -WQ"):
                (tmp_path / "bad.sh").write_text(f"#!/bin/bash\n{directive}\ntrue\n")
                proc = subprocess.run(["hitl-slurm", "submit", "bad.sh"], env=runtime.idea_tool_env(),
                                      cwd=tmp_path, timeout=10, text=True, capture_output=True)
                assert proc.returncode == 2
                if directive.startswith("#SLURM"):
                    assert "deprecated #SLURM" in proc.stderr and "#SBATCH" in proc.stderr
                else:
                    assert "hitl-slurm wait JOB_ID" in proc.stderr
                assert not service.jobs and not any(c[0] == "sbatch" for c in scheduler.calls)
            scheduler.reasons["100"] = "Resources"
            scheduler.timing["101"] = "732|2026-12-22T10:27:12+00:00"
            scheduler.timing["102"] = "42|2026-12-22T10:15:00+00:00"
            first = command("submit", "job.sh")
            assert first["submitted_at"] and first["reason"] is None
            assert (tmp_path / first["stdout"]) == scheduler.history["100"] / "slurm_100_4294967294.out"
            assert (tmp_path / first["stderr"]) == scheduler.history["100"] / "slurm_100_4294967294.err"
            for _ in range(2):
                command("submit", "job.sh")
            assert sum(c[0] == "squeue" and "--array" not in c for c in scheduler.calls) == 1
            assert sum(c[0] == "squeue" and "--array" in c for c in scheduler.calls) == 3
            secret = "test-credential-123456789"
            monkeypatch.setenv("OPENAI_API_KEY", secret)

            def reject(argv, **kwargs):
                if argv[0] == "sbatch":
                    return subprocess.CompletedProcess(argv, 1, "", "Invalid partition\n" + secret + "X" * 600)
                return scheduler(argv, **kwargs)

            with patch.object(service, "run", reject):
                rejected = command("submit", "job.sh", ok=False)
            assert "Invalid partition" in rejected["reason"] and len(rejected["reason"]) <= 500
            assert secret not in (tmp_path / rejected["logs"] / "job.json").read_text()
            active = command("list")["active"]
            assert active[0]["reason"] == "Resources" and active[0]["observed_at"]
            runtime.end_slurm_worker()
            scheduler.live.pop("101")
            scheduler.live.pop("102")
            scheduler.offline = True
            calls = len(scheduler.calls)
            prompt = runtime.begin_slurm_worker("replacement", replacement=True)
            assert len(scheduler.calls) == calls and runtime._slurm_owner != owner
            assert "100 (PENDING) job.sh Resources" in prompt and "list --all" in prompt
            assert "Invalid partition" not in prompt
            with pytest.raises(HitlValidationError, match="expired"):
                runtime.slurm_command({"operation": "list", "owner": owner})
            scheduler.offline = False
            name, _, cwd = scheduler.live["100"]
            scheduler.live["100"] = name, "RUNNING", cwd
            scheduler.elapsed["100"] = "2-03:04:05"

            def mixed(argv, **kwargs):
                if argv[0] == "sacct":
                    scheduler.score_state = "FAILED" if "101" in argv else "COMPLETED"
                    scheduler.score_exit = "1:0" if "101" in argv else "0:0"
                return scheduler(argv, **kwargs)

            service.run = mixed
            history = command("list", "--all")
            assert [c[0] for c in scheduler.calls[calls:]] == ["squeue", "sacct", "sacct"]
            running, = history["active"]
            assert running["state"] == "RUNNING" and running["reason"] is None
            assert running["elapsed_seconds"] == 183845 and running["stdout"] == first["stdout"]
            failure, completed, rejected_again = reversed(history["inactive"])
            assert rejected_again["reason"] == rejected["reason"]
            assert failure["reason"] == "Process exited with code 1" and "outcomes" not in failure
            assert completed["state"] == "COMPLETED" and completed["reason"] is None
            assert completed["elapsed_seconds"] == 42
            calls = len(scheduler.calls)
            detail = command("status", "101")
            assert len(scheduler.calls) == calls
            assert detail["outcomes"] == [["101", "FAILED", "1:0"]]
            assert detail["elapsed_seconds"] == 732 and detail["finished_at"] == "2026-12-22T10:27:12Z"
            record = json.loads((scheduler.history["101"] / "job.json").read_text())
            assert record["reason"] == detail["reason"] and record["finished_at"] == detail["finished_at"]
            with pytest.raises(HitlValidationError, match="100 .*job.sh elapsed 183845s"):
                runtime.finish_tool_phase({}, invocation=runtime._slurm_owner)
            accepted.assert_not_called()
            assert command("cancel", "100")["reason"] == "Cancelled by runtime"
            late = command("submit", "job.sh")
            scheduler.live.pop(late["id"])
            assert command("cancel", late["id"])["state"] == "COMPLETED"
            assert command("wait", late["id"])["state"] == "COMPLETED"
            scheduler.array_ids["104"] = [0, 1]
            scheduler.array_results["104"] = [(0, "CANCELLED", "0:15"), (1, "FAILED", "7:0")]
            assert command("submit", "job.sh")["id"] == "104"
            assert command("cancel", "104")["state"] == "FAILED"
            mixed_result = command("wait", "104", ok=False)
            assert mixed_result["reason"] == "Process exited with code 7"
            assert mixed_result["outcomes"] == command("status", "104")["outcomes"]

            scheduler.array_ids["105"] = [1, 3, 9]
            scheduler.array_results["105"] = [
                (9, "CANCELLED", "0:15"), (1, "COMPLETED", "0:0"), (3, "COMPLETED", "0:0"),
            ]
            assert command("submit", "job.sh")["id"] == "105"
            cancelled = command("cancel", "105")
            assert cancelled["state"] == "CANCELLED" and cancelled["done"]
            assert cancelled["reason"] == "Cancelled by runtime"
            assert cancelled["outcomes"] == [
                ["105_9", "CANCELLED", "0:15"], ["105_1", "COMPLETED", "0:0"],
                ["105_3", "COMPLETED", "0:0"],
            ]
            calls = len(scheduler.calls)
            runtime.end_slurm_worker()
            runtime.begin_slurm_worker("next replacement", replacement=True)
            assert not command("list")["active"]
            latest = command("list", "--all")["inactive"][0]
            assert latest["id"] == "105" and "outcomes" not in latest
            assert command("status", "105") == cancelled
            assert command("wait", "105", ok=False) == cancelled
            assert command("cancel", "105") == cancelled
            assert len(scheduler.calls) == calls
            assert runtime.finish_tool_phase({}, invocation=runtime._slurm_owner)["final"]
            assert len(scheduler.history) == 6
        finally:
            scheduler.offline = False
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("directive", ["--array=0-10", "-a1,3", "-a 1-4"])
def test_feedback_array_logs_and_transient_updates(tmp_path, scheduler, directive):
    scheduler.array_ids["100"] = {"--array=0-10": list(range(11)), "-a1,3": [1, 3],
                                  "-a 1-4": [1, 2, 3, 4]}[directive]
    (tmp_path / "array.sh").write_text(f"#!/bin/bash\n#SBATCH {directive}\ntrue\n")
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        def command(operation, **kwargs):
            return service.worker_command("execution", dict(operation=operation, **kwargs), metadata={})

        job = command("submit", script="array.sh", key=uuid4().hex)
        assert job["stdout_pattern"].endswith("slurm_100_*.out")
        assert job["stderr_pattern"].endswith("slurm_100_*.err")
        assert "stdout" not in job and "stderr" not in job
        scheduler.reasons["100"] = "Priority"
        scheduler.elapsed["100"] = "0:32"
        with patch.object(slurm, "atomic_write_json", side_effect=AssertionError("unexpected write")):
            before = command("status", id="100")
            assert before["reason"] == "Priority" and before["elapsed_seconds"] == 32
            scheduler.reasons["100"] = "Resources"
            scheduler.elapsed["100"] = "unknown"
            after = command("status", id="100")
            assert after["reason"] == "Resources" and after["elapsed_seconds"] is None
        original = scheduler.live["100"]
        scheduler.live["100"] = ("wrong", "PENDING", "/elsewhere")
        stale, = command("list")["active"]
        assert stale["error"] and stale["observed_at"] == after["observed_at"]
        scheduler.live["100"] = original
        assert "error" not in command("list")["active"][0]
        scheduler.live.clear()
        scheduler.timing["100"] = "invalid|not-a-date"
        result = command("status", id="100")
        assert result["state"] == "COMPLETED" and result["reason"] is None
        assert result["elapsed_seconds"] is None and result["finished_at"] is None
        assert job["key"] not in service.observations


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("directive", ["--array=1,4,9%2", "--arr=1,4,9", "-va1,4,9"])
@pytest.mark.parametrize("final", ["success", "failure", "cancel", "requeue"])
def test_managed_array_handoff_and_finish(
    tmp_path, scheduler, cleanup_clock, monkeypatch, mode, focused, final, directive,
):
    PipelineState(tmp_path, focused_autoresearch=focused)
    (tmp_path / "array.sh").write_text(f"#!/bin/bash\n#SBATCH {directive}\ntrue\n")
    scheduler.array_ids["100"] = [9, 1, 4]
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")
        accepted = Mock(return_value={"final": True})
        monkeypatch.setattr(runtime, "_finish_tool_phase_locked", accepted)

        def command(operation, **kwargs):
            return runtime.slurm_command(dict(operation=operation, owner=runtime._slurm_owner, **kwargs))

        def finish():
            return runtime.finish_tool_phase({}, invocation=runtime._slurm_owner)

        try:
            key = uuid4().hex
            for _ in range(2):
                assert command("submit", script="array.sh", key=key)["id"] == "100"
            assert len(service.jobs) == len(scheduler.history) == 1
            assert sum(c[0] == "squeue" and "--array" in c for c in scheduler.calls) == 1
            record = scheduler.history["100"] / "job.json"
            assert json.loads(record.read_text())["array_task_ids"] == [1, 4, 9]
            name, _, cwd = scheduler.live.pop("100")
            scheduler.live["100_9"] = name, "RUNNING", cwd
            assert command("status", id="100")["state"] == "RUNNING"
            assert not any(c[0] == "sacct" for c in scheduler.calls)
            scheduler.live.clear()
            rows = [(1, "COMPLETED", "0:0"), (4, "COMPLETED", "0:0")]
            scheduler.array_results["100"] = rows + rows[:1]
            pending = command("status", id="100")
            assert pending["state"] == "PENDING" and "2/3" in pending["reason"]
            runtime.end_slurm_worker()
            prompt = runtime.begin_slurm_worker("replacement", replacement=True)
            assert "2/3" in prompt
            with pytest.raises(HitlValidationError, match="100"):
                finish()
            accepted.assert_not_called()
            assert not json.loads(record.read_text())["done"]
            if final == "cancel":
                scheduler.live["100"] = name, "REQUEUED", cwd
                advance = slurm.time.sleep.side_effect

                def delayed(seconds):
                    advance(seconds)
                    if cleanup_clock() >= 6:
                        assert not service.jobs[key]["done"]
                        scheduler.array_results["100"] = rows + [(9, "CANCELLED", "0:15")]

                slurm.time.sleep.side_effect = delayed
                assert command("cancel", id="100")["state"] == "CANCELLED"
                assert [c[-1] for c in scheduler.calls if c[0] == "scancel"] == ["100"]
                assert cleanup_clock() >= 6
            else:
                if final == "requeue":
                    scheduler.array_results["100"] = rows + [(9, "PREEMPTED", "0:15")]
                    assert "requeued" in command("status", id="100")["reason"]
                    scheduler.live["100_9"] = name, "REQUEUED", cwd
                    assert not command("status", id="100")["done"]
                    assert not service.preemption_checks
                    scheduler.live.clear()
                last = (9, "FAILED", "7:0") if final == "failure" else (9, "COMPLETED", "0:0")
                scheduler.array_results["100"] = [last] + rows
                result = command("status", id="100")
                assert result["state"] == last[1] and result["done"]
                assert len(json.loads(record.read_text())["outcomes"]) == 3
            assert finish()["final"]
            accepted.assert_called_once()
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("indices", [None, [0]])
@pytest.mark.parametrize("problem", ["empty", "duplicate", "wrong_id", "foreign", "bad_index",
                                    "mixed", "wrong_cwd", "running", "timeout", "transient", "write"])
def test_held_job_verification_before_release(tmp_path, scheduler, problem, indices):
    if indices is not None:
        scheduler.array_ids["100"] = indices
    attempts = 0
    write = slurm.atomic_write_json

    def fail_write(path, record):
        if problem == "write" and record.get("array") is not None:
            raise OSError("layout write failed")
        write(path, record)

    def probe(argv, **kwargs):
        nonlocal attempts
        result = scheduler(argv, **kwargs)
        if argv[0] == "squeue" and "--array" in argv:
            attempts += 1
            index = "|0|" if indices else "|N/A|"
            if problem == "timeout":
                raise subprocess.TimeoutExpired(argv, 5)
            if problem == "empty" or (problem == "transient" and attempts == 1):
                result.stdout = ""
            elif problem == "duplicate":
                result.stdout *= 2
            elif problem == "wrong_id":
                result.stdout = result.stdout.replace("100|", "101|")
            elif problem == "foreign":
                result.stdout = result.stdout.replace("neurico-", "other-")
            elif problem == "bad_index":
                result.stdout = result.stdout.replace(index, "|[3-7]|")
            elif problem == "mixed":
                result.stdout += result.stdout.replace(index, "|N/A|" if indices else "|0|")
            elif problem == "wrong_cwd":
                result.stdout = result.stdout.replace(str(tmp_path), "/different")
            elif problem == "running":
                result.stdout = result.stdout.replace("|PENDING|", "|RUNNING|")
        return result

    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        service.run = probe
        payload = dict(operation="submit", script="job.sh", key=uuid4().hex)
        with patch.object(slurm, "atomic_write_json", fail_write):
            result = service.worker_command("execution", payload, metadata={})
        releases = [c for c in scheduler.calls if c[:2] == ["scontrol", "release"]]
        if problem == "transient":
            assert attempts == 2 and len(releases) == 1 and not result["done"]
            assert service.jobs[result["key"]].get("array_task_ids") == indices
        else:
            assert attempts == (1 if problem == "write" else 3)
            assert not releases and scheduler.cancelled == {"100"}
            assert result["state"] == "SUBMISSION_FAILED" and "held Slurm job layout" in result["reason"]
            retry = service.worker_command("execution", payload, metadata={})
            assert retry["state"] == "SUBMISSION_FAILED" and len(scheduler.history) == 1


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("interruption", ["stop", "crash"])
def test_held_job_interruption(tmp_path, scheduler, mode, focused, interruption):
    from core.hitl_run_control import HitlRunStopControl, HitlRunStopRequested, activate_hitl_run_stop_control

    PipelineState(tmp_path, focused_autoresearch=focused)
    scheduler.array_ids["100"] = [0, 2, 4, 6]
    (tmp_path / "job.sh").write_text("#!/bin/bash\n#SBATCH --array=0-6:2%2\ntrue\n")
    control = HitlRunStopControl(tmp_path, "run")

    def interrupt(argv, **kwargs):
        response = scheduler(argv, **kwargs)
        if argv[0] == "squeue" and "--array" in argv:
            if interruption == "crash":
                raise SystemExit
            control.request(requested_by="test")
        return response

    # Simulate controller loss without running the normal service teardown.
    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    service.run = interrupt
    key = uuid4().hex
    with activate_hitl_run_stop_control(control), patch.dict(slurm._SERVICES, {tmp_path.resolve(): service}):
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")
        try:
            with pytest.raises(SystemExit if interruption == "crash" else HitlRunStopRequested):
                runtime.slurm_command(dict(operation="submit", owner=runtime._slurm_owner,
                                           key=key, script="job.sh"))
        finally:
            runtime.clear_idea_tool_context()
        path = scheduler.history["100"] / "job.json"
        held = json.loads(path.read_text())
        assert held["state"] == "HELD" and not held["done"]
        if interruption == "stop":
            assert held["array_task_ids"] == [0, 2, 4, 6]
            service.close()
        else:
            assert held["array"] is None and "array_task_ids" not in held
    with slurm.managed_compute(tmp_path, "restart", slurm.NATIVE):
        assert json.loads(path.read_text())["done"] and not scheduler.live
        assert scheduler.cancelled == {"100"}
        assert not any(c[:2] == ["scontrol", "release"] for c in scheduler.calls)


@pytest.mark.parametrize("problem", ["missing", "duplicate", "conflict", "unexpected", "active"])
def test_array_partial_accounting_blocks_restart(tmp_path, scheduler, cleanup_clock, problem):
    old = slurm.NativeSlurm(tmp_path, "old")
    old.connect()
    scheduler.array_ids["100"] = list(range(0, 20, 2))
    job = old.submit("experiment", "job.sh", stage="execution", key=uuid4().hex)
    scheduler.live.clear()
    rows = [(i, "COMPLETED", "0:0") for i in scheduler.array_ids["100"]]
    scheduler.array_results["100"] = rows[:-1] + {
        "missing": [], "duplicate": rows[:1], "conflict": [(0, "FAILED", "1:0")],
        "unexpected": [(19, "COMPLETED", "0:0")], "active": [(18, "RUNNING", "0:0")],
    }[problem]
    if problem in {"missing", "duplicate", "active"}:
        assert old.refresh("experiment", phase_finish=True) == [job]
        cleanup_clock.return_value = 121
    with pytest.raises(slurm.SlurmError, match="100"):
        old.refresh("experiment", phase_finish=True)
    assert not job["done"]
    with pytest.raises(slurm.SlurmError, match="100"):
        with slurm.managed_compute(tmp_path, "restart", "local"):
            pytest.fail("incomplete array accounting must block recovery")
    path = scheduler.history["100"] / "job.json"
    assert not json.loads(path.read_text())["done"]
    scheduler.array_results["100"] = rows
    with slurm.managed_compute(tmp_path, "retry", "local"):
        assert json.loads(path.read_text())["done"]


def test_ordinary_job_ignores_array_examples(tmp_path, scheduler):
    (tmp_path / "job.sh").write_text(
        '#!/bin/bash\n#SBATCH --comment="sample -a 1" # --array=1,2\ntrue\n#SBATCH -a 2\n'
    )
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        result = service.worker_command("execution", dict(operation="submit", script="job.sh",
                                                        key=uuid4().hex), metadata={})
        assert "array_task_ids" not in service.jobs[result["key"]]
    assert [c[0] for c in scheduler.calls if "--array" in c] == ["squeue"]


def test_large_array_does_not_combine_incomplete_snapshots(tmp_path, scheduler):
    scheduler.array_ids["100"] = list(range(1000))
    (tmp_path / "job.sh").write_text("#!/bin/bash\n#SBATCH --array=0-999%20\ntrue\n")
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        result = service.worker_command("execution", dict(operation="submit", script="job.sh",
                                                        key=uuid4().hex), metadata={})
        job = service.jobs[result["key"]]
        scheduler.live.clear()
        rows = [(i, "COMPLETED", "0:0") for i in range(1000)]
        for subset in [rows[1:], rows[:-1]]:
            scheduler.array_results["100"] = subset
            assert service.refresh("experiment") == [job]
            assert "999/1000" in service.observations[job["key"]]["reason"]
        scheduler.array_results["100"] = rows + rows[:1]
        assert not service.refresh("experiment")
        assert len(job["outcomes"]) == 1000 and job["state"] == "COMPLETED"


@pytest.mark.parametrize("invalid", [[], [1, 1], [0, -1], [False], "1,2", [None]])
def test_invalid_array_membership_does_not_block_other_cleanup(tmp_path, scheduler, invalid):
    old = slurm.NativeSlurm(tmp_path, "old")
    old.connect()
    scheduler.array_ids["100"] = [1, 2]
    old.submit("experiment", "job.sh", stage="execution", key=uuid4().hex)
    old.submit("experiment", "job.sh", stage="execution", key=uuid4().hex)
    path = scheduler.history["100"] / "job.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "array_task_ids": invalid}))
    with pytest.raises(slurm.SlurmError, match="Invalid Slurm array membership"):
        slurm.NativeSlurm(tmp_path, "restart").recover()
    assert scheduler.cancelled == {"101"} and list(scheduler.live) == ["100"]


def test_wait_progress_only_on_changes_and_heartbeat(monkeypatch, capsys):
    from core import hitl_slurm

    def snapshot(state, reason=None, elapsed=0):
        return dict(id="100", state=state, reason=reason, elapsed_seconds=elapsed, done=state == "COMPLETED")

    responses = [snapshot("PENDING", "Resources")] * 21 + [
        snapshot("PENDING", "Priority"), snapshot("RUNNING", elapsed=15),
        snapshot("RUNNING", elapsed=30), snapshot("COMPLETED", elapsed=45),
    ]
    clock = Mock()
    clock.monotonic.side_effect = range(0, 1000, 15)
    monkeypatch.setattr(hitl_slurm, "time", clock)
    monkeypatch.setattr(hitl_slurm, "post_to_runtime", Mock(side_effect=responses))
    assert hitl_slurm.main(["wait", "100"]) == 0
    stdout, stderr = capsys.readouterr()
    assert json.loads(stdout) == responses[-1]
    lines = stderr.splitlines()
    assert len(lines) == 4
    assert "Resources" in lines[0] and "Resources" in lines[1]
    assert "Priority" in lines[2] and "RUNNING" in lines[3] and "elapsed 15s" in lines[3]
    assert clock.sleep.call_count == 24 and all(c.args == (15,) for c in clock.sleep.call_args_list)


def test_feedback_array_accounting_and_old_record(tmp_path, scheduler):
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        job = service.submit("experiment", "job.sh", key=uuid4().hex, stage="execution")
        # An older record has no layout hint. Never infer one by rereading
        # the script, which may have changed between worker invocations.
        job.pop("array")
        scheduler.live.clear()
        tag = "neurico-" + job["key"]
        rows = (f"100_1|{tag}|COMPLETED|0:0|800|2026-12-22T10:00:00+00:00\n"
                f"100_2|{tag}|FAILED|0:9|20|2026-12-22T11:00:00+00:00\n")

        def account(argv, **kwargs):
            if argv[0] == "sacct":
                return subprocess.CompletedProcess(argv, 0, rows, "")
            return scheduler(argv, **kwargs)

        service.run = account
        result = service.worker_command("execution", dict(operation="status", id="100"), metadata={})
        assert result["state"] == "FAILED" and result["reason"] == "Process terminated by signal 9"
        assert result["elapsed_seconds"] == 800 and result["finished_at"] == "2026-12-22T11:00:00Z"
        assert result["stdout_pattern"].endswith("slurm_100_*.out")
        assert len(result["outcomes"]) == 2
        assert "outcomes" not in service.worker_command(
            "execution", dict(operation="list", all=True), metadata={}
        )["inactive"][0]


def test_feedback_snapshot_bound_and_verification_priority(tmp_path, scheduler):
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        jobs = [service.submit("experiment", "job.sh", key=uuid4().hex, stage="execution")
                for _ in range(21)]
        count = len(scheduler.calls)
        snapshot = service.describe_jobs(jobs)
        assert "100 (PENDING)" in snapshot and "120 (PENDING)" not in snapshot
        assert "1 more" in snapshot and len(scheduler.calls) == count
        scheduler.live["120"] = ("foreign", "RUNNING", "/elsewhere")
        try:
            with pytest.raises(slurm.SlurmError, match="120 .*verification failed"):
                service.refresh("experiment", phase_finish=True)
        finally:
            scheduler.live.clear()


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("requeued", [False, True])
def test_preemption_across_worker_replacement(tmp_path, scheduler, monkeypatch, mode, focused, requeued):
    PipelineState(tmp_path, focused_autoresearch=focused)
    clock = Mock(return_value=0)
    slurm.time.monotonic = clock
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")
        accepted = Mock(return_value={"final": True})
        monkeypatch.setattr(runtime, "_finish_tool_phase_locked", accepted)

        def cli(*args, code=0):
            proc = subprocess.run(["hitl-slurm", *args], env=runtime.idea_tool_env(), cwd=tmp_path,
                                  timeout=10, text=True, capture_output=True)
            assert proc.returncode == code, (proc.stdout, proc.stderr)
            return json.loads(proc.stdout)

        def finish():
            return runtime.finish_tool_phase({}, invocation=runtime._slurm_owner)

        try:
            job = cli("submit", "job.sh")
            name, _, cwd = scheduler.live["100"]
            scheduler.live["100"] = name, "PREEMPTED", cwd
            scheduler.score_state = "PREEMPTED"
            scheduler.score_exit = "0:15"
            assert cli("status", "100")["reason"] == "PREEMPTED"
            with pytest.raises(HitlValidationError, match="100"):
                finish()
            assert not any(c[0] == "sacct" for c in scheduler.calls)
            scheduler.live.clear()
            pending = cli("status", "100")
            assert pending["state"] == "PENDING" and not pending["done"]
            assert "requeued" in pending["reason"]
            runtime.end_slurm_worker()
            prompt = runtime.begin_slurm_worker("replacement", replacement=True)
            assert "100 (PENDING)" in prompt and "requeued" in prompt
            clock.return_value = slurm.POLL_SECONDS - 1
            assert cli("list", "--all")["inactive"] == []
            with pytest.raises(HitlValidationError, match="requeued"):
                finish()
            accepted.assert_not_called()
            clock.return_value = slurm.POLL_SECONDS
            if requeued:
                for state in ("REQUEUED", "REQUEUE_HOLD", "PENDING", "RUNNING", "SUSPENDED", "RUNNING"):
                    scheduler.live["100"] = name, state, cwd
                    current = cli("status", "100")
                    assert not current["done"] and current["key"] == job["key"]
                    assert current["state"] == ("RUNNING" if state == "RUNNING" else "PENDING")
                    with pytest.raises(HitlValidationError, match="100"):
                        finish()
                assert not service.preemption_checks
                scheduler.live.clear()
                scheduler.score_state, scheduler.score_exit = "COMPLETED", "0:0"
                final = cli("wait", "100")
                assert final["state"] == "COMPLETED" and final["reason"] is None
            else:
                final = cli("wait", "100", code=1)
                assert final["state"] == "FAILED" and final["reason"] == "PREEMPTED"
                assert final["outcomes"] == [["100", "PREEMPTED", "0:15"]]
            assert final["done"] and not service.preemption_checks
            assert cli("list")["active"] == []
            history, = cli("list", "--all")["inactive"]
            assert history["state"] == final["state"] and history["reason"] == final["reason"]
            saved = json.loads((scheduler.history["100"] / "job.json").read_text())
            assert saved["done"] and saved["state"] == scheduler.score_state
            assert finish()["final"]
            accepted.assert_called_once()
            assert len(scheduler.history) == 1
            assert not any(c[0] == "scancel" for c in scheduler.calls)
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("action", ["finish", "cancel"])
@pytest.mark.parametrize("requeue", [False, True])
def test_array_preemption_with_retained_sibling(
    tmp_path, scheduler, cleanup_clock, monkeypatch, mode, focused, action, requeue,
):
    PipelineState(tmp_path, focused_autoresearch=focused)
    (tmp_path / "array.sh").write_text("#!/bin/bash\n#SBATCH --array=1,9\ntrue\n")
    scheduler.array_ids["100"] = [1, 9]
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")
        accepted = Mock(return_value={"final": True})
        monkeypatch.setattr(runtime, "_finish_tool_phase_locked", accepted)

        def command(operation, **kwargs):
            return runtime.slurm_command(dict(operation=operation, owner=runtime._slurm_owner, **kwargs))

        def finish():
            return runtime.finish_tool_phase({}, invocation=runtime._slurm_owner)

        try:
            key = uuid4().hex
            command("submit", script="array.sh", key=key)
            name, _, cwd = scheduler.live.pop("100")
            scheduler.live["100_1"] = name, "COMPLETED", cwd
            scheduler.array_results["100"] = [(1, "COMPLETED", "0:0"), (9, "PREEMPTED", "0:15")]
            assert "requeued" in command("status", id="100")["reason"]
            runtime.end_slurm_worker()
            runtime.begin_slurm_worker("replacement", replacement=True)
            cleanup_clock.return_value = slurm.POLL_SECONDS - 1
            service.check_workspace()
            with pytest.raises(HitlValidationError, match="100"):
                finish()
            accepted.assert_not_called()
            assert key in service.preemption_checks
            cleanup_clock.return_value = slurm.POLL_SECONDS

            def dispatch(argv, **kwargs):
                response = scheduler(argv, **kwargs)
                if argv[0] == "sacct" and requeue and scheduler.array_results["100"][1][1] == "PREEMPTED":
                    # The preempted task returns between sacct and the final squeue.
                    scheduler.live["100_9"] = name, "REQUEUED", cwd
                if argv[0] == "scancel":
                    scheduler.array_results["100"][1] = (9, "CANCELLED", "0:15")
                return response

            service.run = dispatch
            if action == "cancel":
                result = command("cancel", id="100")
                assert result["state"] == ("CANCELLED" if requeue else "FAILED")
                assert scheduler.cancelled == ({"100"} if requeue else set())
            elif requeue:
                with pytest.raises(HitlValidationError, match="100"):
                    finish()
                accepted.assert_not_called()
                assert not service.preemption_checks
                scheduler.live.pop("100_9")
                scheduler.array_results["100"][1] = (9, "COMPLETED", "0:0")
                assert command("status", id="100")["state"] == "COMPLETED"
            else:
                result = command("status", id="100")
                assert result["state"] == "FAILED" and result["reason"] == "PREEMPTED"
            assert finish()["final"]
            accepted.assert_called_once()
            assert not service.preemption_checks and not service.outstanding_experiments()
            assert len(service.jobs) == 1 and cleanup_clock() < slurm.CLEANUP_SECONDS
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("state,code", [("COMPLETED", "0:0"), ("FAILED", "2:0"), ("CANCELLED", "0:15")])
def test_restart_array_preemption(tmp_path, scheduler, cleanup_clock, state, code):
    scheduler.array_ids["100"] = [1, 9]
    old = slurm.NativeSlurm(tmp_path, "previous")
    old.connect()
    job = old.submit("experiment", "job.sh", stage="execution", key=uuid4().hex)
    name, _, cwd = scheduler.live.pop("100")
    scheduler.live["100_1"] = name, state, cwd
    scheduler.array_results["100"] = [(1, state, code), (9, "PREEMPTED", "0:15")]
    restart = slurm.NativeSlurm(tmp_path, "new")
    restart.recover()
    saved = restart.jobs[job["key"]]
    assert saved["done"] and saved["outcomes"] == [("100_1", state, code), ("100_9", "PREEMPTED", "0:15")]
    assert cleanup_clock() == slurm.POLL_SECONDS
    assert not scheduler.cancelled and not restart.preemption_checks


@pytest.mark.parametrize("task,state", [
    ("100_1", "FAILED"), ("100_9", "COMPLETED"), ("100", "COMPLETED"),
    ("100_9", "PREEMPTED"), ("100_9", "REQUEUE_HOLD"), ("100_9", "PENDING"),
    ("100_9", "RUNNING"), ("100_9", "SUSPENDED"), ("100_9", "UNKNOWN"),
])
def test_array_preemption_evidence_resets(tmp_path, scheduler, cleanup_clock, task, state):
    scheduler.array_ids["100"] = [1, 9]
    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    job = service.submit("experiment", "job.sh", stage="execution", key=uuid4().hex)
    name, _, cwd = scheduler.live.pop("100")
    scheduler.live["100_1"] = name, "COMPLETED", cwd
    scheduler.array_results["100"] = [(1, "COMPLETED", "0:0"), (9, "PREEMPTED", "0:15")]
    assert service.refresh("experiment") == [job] and service.preemption_checks
    cleanup_clock.return_value = slurm.POLL_SECONDS - 1
    scheduler.live[task] = name, state, cwd
    service.check_workspace()
    assert not service.preemption_checks
    scheduler.live.pop(task)
    scheduler.live["100_1"] = name, "COMPLETED", cwd
    cleanup_clock.return_value = slurm.POLL_SECONDS
    assert service.refresh("experiment") == [job]
    cleanup_clock.return_value = 2 * slurm.POLL_SECONDS
    assert service.refresh("experiment") == [] and job["state"] == "PREEMPTED"


@pytest.mark.parametrize("event", ["requeue", "queue_error", "account_error", "missing", "changed",
                                   "account_requeued", "other_poll", "identity"])
def test_preemption_confirmation_resets(tmp_path, scheduler, event):
    clock = Mock(return_value=0)
    slurm.time.monotonic = clock
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        job = service.submit("experiment", "job.sh", key=uuid4().hex, stage="execution")
        name, _, cwd = scheduler.live.pop("100")
        scheduler.score_state = "PREEMPTED"
        assert service.refresh("experiment") == [job]
        clock.return_value = 30

        def interrupt(argv, **kwargs):
            if argv[0] == "sacct":
                if event == "missing":
                    return subprocess.CompletedProcess(argv, 0, "", "")
                if event == "account_error":
                    return subprocess.CompletedProcess(argv, 1, "", "offline")
                if event == "changed":
                    scheduler.timing["100"] = "15|2026-12-22T10:27:00+00:00"
                if event == "account_requeued":
                    scheduler.score_state = "REQUEUED"
                if event == "requeue":
                    scheduler.live["100"] = name, "PENDING", cwd
                if event == "identity":
                    scheduler.live["100"] = "unrelated", "RUNNING", "/other"
                if event == "queue_error":
                    scheduler.offline = True
            return scheduler(argv, **kwargs)

        if event == "other_poll":
            scheduler.live["100"] = name, "RUNNING", cwd
            service.check_workspace()
            scheduler.live.clear()
        try:
            with patch.object(service, "run", interrupt):
                if event in {"queue_error", "account_error", "identity"}:
                    with pytest.raises(slurm.SlurmError):
                        service.refresh("experiment")
                else:
                    assert service.refresh("experiment") == [job]
            assert not job["done"]
            if event == "requeue":
                assert job["state"] == "PENDING"
        finally:
            scheduler.offline = False
            scheduler.live.clear()
        scheduler.score_state = "PREEMPTED"
        assert service.refresh("experiment") == [job]
        clock.return_value += slurm.POLL_SECONDS
        assert not service.refresh("experiment")
        assert job["done"] and job["reason"] == "PREEMPTED"


@pytest.mark.parametrize("requeued", [False, True])
def test_preempted_private_scorer(tmp_path, scheduler, isolated_score, requeued):
    now = 0
    scheduler.score_state = "PREEMPTED"
    scheduler.score_exit = "0:15"

    def tick(seconds):
        nonlocal now
        now += seconds
        assert now < 60
        if requeued and now == 15:
            record = json.loads((scheduler.history["100"] / "job.json").read_text())
            scheduler.live["100"] = "neurico-" + record["key"], "REQUEUED", record["cwd"]
        if requeued and now == 30:
            record = json.loads((scheduler.history["100"] / "job.json").read_text())
            scheduler.restarts["100"] = 1
            Path(record["script"]).with_suffix(".attempt").write_text("1\n")
            (Path(record["cwd"]) / "scoring/results.json").write_bytes(b'{"score": 0.85}')
            scheduler.live.clear()
            scheduler.score_state, scheduler.score_exit = "COMPLETED", "0:0"

    slurm.time.monotonic = lambda: now
    slurm.time.sleep.side_effect = tick
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        result = isolated_score()
        assert result["success"] is requeued
        assert result["results"] == {"score": 0.85 if requeued else 0.75}
        if not requeued:
            assert "PREEMPTED" in result["error"] and result["return_code"] == -15
        assert service.failure is None and not service.preemption_checks
        assert len(scheduler.history) == 1 and not service.outstanding_experiments()
        assert now == (30 if requeued else 15)


def test_preemption_after_delayed_accounting_and_queue_outage(tmp_path, scheduler):
    clock = Mock(return_value=0)
    slurm.time.monotonic = clock
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        job = service.submit("experiment", "job.sh", key=uuid4().hex, stage="execution")
        scheduler.live.clear()
        scheduler.score_state = "UNKNOWN"
        assert service.refresh("experiment") == [job]
        clock.return_value = 121
        with pytest.raises(slurm.SlurmError, match="No terminal accounting"):
            service.refresh("experiment")
        scheduler.score_state = "PREEMPTED"
        assert service.refresh("experiment") == [job]
        scheduler.offline = True
        try:
            with pytest.raises(slurm.SlurmError, match="offline"):
                service.refresh("experiment")
        finally:
            scheduler.offline = False
        clock.return_value += slurm.POLL_SECONDS
        assert service.refresh("experiment") == [job]
        clock.return_value += slurm.POLL_SECONDS
        assert service.refresh("experiment") == []
        assert job["reason"] == "PREEMPTED" and job["done"]


@pytest.mark.parametrize("kind", ["experiment", "scorer"])
def test_restart_cancels_requeue_during_preemption_check(tmp_path, scheduler, kind):
    old = slurm.NativeSlurm(tmp_path, "previous")
    old.connect()
    scheduler.keep_scorer = True
    job = old.submit(kind, "job.sh", key=uuid4().hex, stage=kind)
    name, _, cwd = scheduler.live.pop("100")
    scheduler.score_state = "PREEMPTED"
    assert old.refresh(kind) == [job]
    assert job["state"] == "ACCOUNTING" and not job["done"]
    scheduler.live["100"] = name, "REQUEUED", cwd
    with slurm.managed_compute(tmp_path, "restart", slurm.NATIVE) as service:
        assert not scheduler.live and not service.preemption_checks
        record = json.loads((scheduler.history["100"] / "job.json").read_text())
        assert record["done"] and record["state"] == "STOPPED"
        assert sum(c[0] == "scancel" for c in scheduler.calls) == 1


def test_preemption_does_not_block_other_job_results(tmp_path, scheduler):
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        for _ in range(2):
            service.submit("experiment", "job.sh", key=uuid4().hex, stage="execution")
        scheduler.live.clear()

        def account(argv, **kwargs):
            if argv[0] == "sacct":
                scheduler.score_state = "PREEMPTED" if "100" in argv else "COMPLETED"
            return scheduler(argv, **kwargs)

        service.run = account
        history = service.worker_command("execution", {"operation": "list", "all": True}, metadata={})
        assert [j["id"] for j in history["active"]] == ["100"]
        assert [(j["id"], j["state"]) for j in history["inactive"]] == [("101", "COMPLETED")]
        slurm.time.sleep.assert_not_called()
        scheduler.live["100"] = "neurico-" + scheduler.history["100"].name, "REQUEUED", str(tmp_path)


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("last", [
    "missing", "invalid", "fresh", "nonzero", "cleanup_failed", "never_started", "unknown_restart",
    "nonzero_unknown_restart",
])
def test_requeued_scorer_only_accepts_final_execution(tmp_path, scheduler, mode, focused, last):
    """Actually restart the generated batch script with the same job ID and worktree."""
    from contextlib import nullcontext

    from core import hitl_autoresearch as research
    from core.compute_backend import attach_runtime_compute_backend

    root = tmp_path / "research workspace"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    PipelineState(root, focused_autoresearch=focused)
    scoring = root / "scoring"
    scoring.mkdir()
    (scoring / "interface.md").write_text("interface\n")
    (scoring / "targets.json").write_text("{}")
    (scoring / "eval.py").write_text("""
import os, signal
from pathlib import Path
out = Path("scoring/results.json")
assert not out.exists(), "stale result visible to evaluator"
if "SLURM_RESTART_COUNT" not in os.environ:
    out.write_text('{"attempt": 1}')
    os.kill(os.getpid(), signal.SIGTERM)
case = os.environ["FINAL_CASE"]
if case == "invalid":
    out.write_text("{")
elif case != "missing":
    out.write_text('{"attempt": 2}')
if case in {"nonzero", "nonzero_unknown_restart"}:
    raise SystemExit(7)
""")
    sealed = seal_scoring_files(root)
    source = CheckpointManager(root).create_checkpoint("source").sha
    scheduler.keep_scorer = True
    executions = []

    def dispatch(argv, **kwargs):
        response = scheduler(argv, **kwargs)
        if argv[:2] != ["scontrol", "release"]:
            return response
        jid = argv[-1]
        record = json.loads((scheduler.history[jid] / "job.json").read_text())
        cwd = Path(record["cwd"])
        script = record["script"]
        env = dict(kwargs["env"], FINAL_CASE=last)
        first = subprocess.run(["/bin/bash", script], cwd=cwd, env=env, timeout=10)
        executions.append(first.returncode)
        assert first.returncode == -15
        assert json.loads((cwd / "scoring/results.json").read_text()) == {"attempt": 1}
        scheduler.restarts[jid] = "Unknown" if last.endswith("unknown_restart") else 1
        if last == "never_started":
            scheduler.score_state = "NODE_FAIL"
        else:
            env["SLURM_RESTART_COUNT"] = "1"
            if last == "cleanup_failed":
                env["PATH"] = str(tmp_path / "unavailable")
            second = subprocess.run(["/bin/bash", script], cwd=cwd, env=env, timeout=10)
            executions.append(second.returncode)
            if second.returncode:
                scheduler.score_state = "FAILED"
                scheduler.score_exit = f"{second.returncode}:0"
        scheduler.live.pop(jid)
        return response

    idea = attach_runtime_compute_backend({"idea": {}}, slurm.NATIVE)
    unverified = last == "unknown_restart"
    expected = "Cannot verify the final execution of Slurm scoring job 100"
    shutdown = pytest.raises(slurm.SlurmError, match=expected) if unverified else nullcontext()
    with shutdown, slurm.managed_compute(root, "run", slurm.NATIVE) as service:
        service.run = dispatch
        with patch.object(research.HitlAutoResearchController, "run", autospec=True) as run:
            research.run_hitl_autoresearch_loop(
                idea, "test", root, root / ".neurico/history", 1, hitl_manager=Mock(), hitl_mode=mode,
            )
        controller = run.call_args.args[0]

        def score():
            return controller._score_candidate_in_private_workspace(
                source_sha=source, sealed_scoring={"path": sealed},
                temporary_ref="refs/neurico/test-score",
            )

        if last in {"fresh", "nonzero"}:
            result = score()
            assert result["success"] is (last == "fresh")
            assert result["results"] == {"attempt": 2}
            assert json.loads((scoring / "results.json").read_text()) == result["results"]
            saved = subprocess.check_output(
                ["git", "show", "refs/neurico/test-score:scoring/results.json"], cwd=root,
            )
            assert json.loads(saved) == result["results"]
        else:
            reason = {
                "missing": "was not produced",
                "invalid": "not valid JSON",
                "unknown_restart": "no structured results",
                "nonzero_unknown_restart": "exit 7:0.*Could not verify results.json",
            }.get(last, "Could not verify results.json")
            with pytest.raises(HitlScoringWorkspaceError, match=reason) as failure:
                score()
    # Closing a failed service re-raises its error. Check evidence after shutdown.
    if last not in {"fresh", "nonzero"}:
        assert failure.type is HitlScoringWorkspaceError
        assert_no_score(root)
    assert (service.failure is not None) == unverified
    assert executions == ([-15] if last == "never_started" else [
        -15, {"nonzero": 7, "nonzero_unknown_restart": 7, "cleanup_failed": 127}.get(last, 0),
    ])
    assert len(scheduler.history) == 1


@pytest.fixture
def cleanup_clock(scheduler):
    clock = Mock(return_value=0)
    slurm.time.monotonic = clock

    def advance(seconds):
        clock.return_value += seconds

    slurm.time.sleep.side_effect = advance
    return clock


@pytest.fixture(params=["user_requested", "budget_exhausted"])
def monitoring_stop(tmp_path, cleanup_clock, request, monkeypatch):
    from core import hitl_run_control as control
    from core.hitl_lock import hitl_workspace_run_lease

    run = control.HitlRunStopControl(tmp_path, "run")
    clock = Mock(time=lambda: 1_800_000_000 + cleanup_clock(), monotonic=cleanup_clock)
    monkeypatch.setattr(control, "time", clock)
    with hitl_workspace_run_lease(tmp_path, owner={"request_id": "run"}), control.activate_hitl_run_stop_control(run):
        run.configure_budget(60 if request.param == "budget_exhausted" else None)

        def stop():
            assert not run.requested()
            if request.param == "budget_exhausted":
                cleanup_clock.return_value = 60
            else:
                # A different process writes the Stop request on behalf of the UI.
                control.HitlRunStopControl(tmp_path, "run").request(requested_by="interface")

        yield stop
        assert run.requested() and run.stop_reason() == request.param


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("operation", ["list", "finish"])
def test_stop_during_accounting_releases_lock_for_cleanup(
    tmp_path, scheduler, cleanup_clock, monitoring_stop, monkeypatch, mode, focused, operation,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from core.hitl_run_control import HitlRunStopRequested

    PipelineState(tmp_path, focused_autoresearch=focused)
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")
        accepted = Mock()
        monkeypatch.setattr(runtime, "_finish_tool_phase_locked", accepted)
        owner = runtime._slurm_owner
        try:
            for _ in range(7):
                runtime.slurm_command(dict(operation="submit", script="job.sh", key=uuid4().hex, owner=owner))
            # Six jobs awaiting accounting and one still using compute.
            scheduler.live = {"106": scheduler.live["106"]}
            entered, stopping = Event(), Event()
            queries, cancellations = [], []

            def dispatch(argv, **kwargs):
                if argv[0] == "sacct" and not cancellations:
                    queries.append(argv[argv.index("-j") + 1])
                    entered.set()
                    assert stopping.wait(5)
                    slurm.time.sleep(kwargs["timeout"])
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
                if argv[0] == "scancel":
                    cancellations.append((argv[-1], cleanup_clock()))
                return scheduler(argv, **kwargs)

            def cleanup():
                assert entered.wait(5)
                monitoring_stop()
                start = cleanup_clock()
                stopping.set()
                service.cancel()
                return start

            service.run = dispatch
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(cleanup)
                with pytest.raises(HitlRunStopRequested):
                    if operation == "list":
                        runtime.slurm_command(dict(operation="list", owner=owner))
                    else:
                        runtime.finish_tool_phase({}, invocation=owner)
                start = future.result(timeout=5)
            assert queries == ["100"]
            assert cancellations == [("106", start + 20)]
            assert not scheduler.live and not service.outstanding_experiments()
            assert not service.failure
            accepted.assert_not_called()
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("boundary", ["empty", "last", "preemption"])
def test_stop_at_last_phase_poll(
    tmp_path, scheduler, cleanup_clock, monitoring_stop, monkeypatch, mode, focused, boundary,
):
    PipelineState(tmp_path, focused_autoresearch=focused)
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        runtime.begin_slurm_worker("initial")
        accepted = Mock(return_value={"final": True})
        monkeypatch.setattr(runtime, "_finish_tool_phase_locked", accepted)
        try:
            if boundary != "empty":
                service.submit("experiment", "job.sh", key=uuid4().hex, stage="execution")
                scheduler.live.clear()
            if boundary == "preemption":
                scheduler.score_state = "PREEMPTED"
                assert service.refresh("experiment")
                cleanup_clock.return_value = slurm.POLL_SECONDS
            calls = []

            def dispatch(argv, **kwargs):
                response = scheduler(argv, **kwargs)
                calls.append(argv[0])
                if argv[0] == ("squeue" if boundary == "empty" else "sacct"):
                    monitoring_stop()
                return response

            service.run = dispatch
            proc = subprocess.run(["hitl-finish-phase", "--summary", "ready"],
                                  env=runtime.idea_tool_env(), cwd=tmp_path,
                                  text=True, capture_output=True, timeout=10)
            service.run = scheduler
            assert proc.returncode == 2 and "HITL_RUN_STOPPED" in proc.stdout, proc
            assert "retry" not in proc.stdout.lower()
            assert calls == (["squeue"] if boundary == "empty" else ["squeue", "sacct"])
            accepted.assert_not_called()
            service.cancel()
            assert not service.outstanding_experiments()
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("outage", [False, True])
def test_stop_during_status_then_cleanup_retry(tmp_path, scheduler, monitoring_stop, outage):
    from core.hitl_run_control import HitlRunStopRequested

    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    job = service.submit("experiment", "job.sh", key=uuid4().hex, stage="execution")
    scheduler.live.clear()

    def stop_during_queue(argv, **kwargs):
        assert argv[0] == "squeue"
        monitoring_stop()
        scheduler.offline = outage
        return scheduler(argv, **kwargs)

    service.run = stop_during_queue
    with pytest.raises(HitlRunStopRequested):
        service.worker_command("execution", dict(operation="status", id="100"), metadata={})
    assert not job["done"] and not any(c[0] == "sacct" for c in scheduler.calls)
    service.run = scheduler
    if outage:
        with pytest.raises(slurm.SlurmError, match="cleanup pending"):
            service.close()
        assert not json.loads((scheduler.history["100"] / "job.json").read_text())["done"]
        scheduler.offline = False
    scheduler.live["100"] = "neurico-" + job["key"], "REQUEUED", str(tmp_path)
    service.close()
    assert scheduler.cancelled == {"100"} and job["done"]


def test_stop_between_interrupted_submissions(tmp_path, scheduler, monitoring_stop):
    from core.hitl_run_control import HitlRunStopRequested

    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    first, second = interrupted_intent(service), interrupted_intent(service)
    cancel = service.cancel

    def resolve_one(**kwargs):
        monitoring_stop()
        cancel(**kwargs)

    with patch.object(service, "cancel", side_effect=resolve_one), pytest.raises(HitlRunStopRequested):
        service.refresh("experiment")
    assert json.loads(first.read_text())["done"]
    assert not json.loads(second.read_text())["done"]
    service.close()
    assert json.loads(second.read_text())["done"]


def test_stop_during_scorer_queue_check(tmp_path, scheduler, monitoring_stop):
    scheduler.keep_scorer = True
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        calls = []

        def dispatch(argv, **kwargs):
            response = scheduler(argv, **kwargs)
            calls.append(argv[0])
            if argv[0] == "squeue" and calls.count("squeue") == 1:
                monitoring_stop()
            return response

        service.run = dispatch
        assert service.score(tmp_path, ["python", "eval.py"], None) == {"stopped": True, "return_code": None}
        assert calls[-4:] == ["squeue", "scancel", "squeue", "sacct"]
        assert not scheduler.live and not service.failure


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("action", ["stop", "abandon", "cancel"])
@pytest.mark.parametrize("requeue", [False, True])
def test_worker_cleanup_during_preemption(tmp_path, scheduler, cleanup_clock, mode, focused, action, requeue):
    from core.hitl_run_control import (
        activate_hitl_run_stop_control, HitlRunStopControl, HitlRunStopRequested,
    )

    PipelineState(tmp_path, focused_autoresearch=focused)
    control = HitlRunStopControl(tmp_path, "run")
    scheduler.score_state = "PREEMPTED"
    with activate_hitl_run_stop_control(control), slurm.managed_compute(
        tmp_path, "run", slurm.NATIVE
    ) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=object(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        key = uuid4().hex

        def launch(prompt, prefix, **kwargs):
            runtime.register_worker_prompt(prompt)
            owner = runtime._slurm_owner
            runtime.slurm_command(dict(operation="submit", script="job.sh", key=key, owner=owner))
            name, _, cwd = scheduler.live.pop("100")

            def dispatch(argv, **kwargs):
                result = scheduler(argv, **kwargs)
                if argv[0] == "sacct" and "100" not in scheduler.cancelled:
                    assert not service.jobs[key]["done"]
                    if requeue and cleanup_clock() >= slurm.POLL_SECONDS:
                        # Reappear between the final accounting read and queue check.
                        scheduler.live["100"] = name, "REQUEUED", cwd
                return result

            service.run = dispatch
            if action == "stop":
                control.request(requested_by="interface")
                return {"stopped": True}
            if action == "cancel":
                runtime.slurm_command(dict(operation="cancel", id="100", owner=owner))
                assert service.jobs[key]["done"]
            raise RuntimeError("provider disconnected")

        try:
            with pytest.raises(HitlRunStopRequested if action == "stop" else RuntimeError) as failure:
                run_worker_with_replacements(runtime=runtime, launch_worker=launch, prompt="Execute",
                    log_prefix="worker", phase="execution", worker_name="experiment_runner")
            if action != "stop":
                assert "provider disconnected" in str(failure.value)
            assert slurm.POLL_SECONDS <= cleanup_clock() < slurm.CLEANUP_SECONDS
            record = json.loads((scheduler.history["100"] / "job.json").read_text())
            assert record["done"] and record["state"] == ("STOPPED" if requeue else "PREEMPTED")
            assert not service.preemption_checks and not service.outstanding_experiments()
            assert not scheduler.live
            assert sum(c[0] == "scancel" for c in scheduler.calls) == int(requeue)
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("kind", ["experiment", "scorer"])
@pytest.mark.parametrize("event", ["missing", "active", "outage", "identity", "changed"])
def test_unverified_cleanup_blocks_recovery_but_cleans_peers(
    tmp_path, scheduler, cleanup_clock, kind, event,
):
    old = slurm.NativeSlurm(tmp_path, "old")
    old.connect()
    scheduler.keep_scorer = True
    scheduler.score_state = "PREEMPTED"
    for _ in range(2):
        old.submit(kind, "job.sh", key=uuid4().hex, stage=kind)
    name, _, cwd = scheduler.live.pop("100")
    restart = slurm.NativeSlurm(tmp_path, "restart")

    def dispatch(argv, **kwargs):
        response = scheduler(argv, **kwargs)
        if argv[0] == "sacct" and "100" in argv and cleanup_clock() >= slurm.POLL_SECONDS:
            if event == "missing":
                response.stdout = ""
            elif event == "active":
                response.stdout = response.stdout.replace("PREEMPTED", "REQUEUED")
            elif event == "outage":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            elif event == "identity":
                scheduler.live["100"] = "foreign", "RUNNING", "/other"
            else:
                response.stdout = response.stdout.replace("|0|Unknown", f"|{cleanup_clock()}|Unknown")
        return response

    restart.run = dispatch
    with pytest.raises(slurm.SlurmError, match="cleanup pending for 100"):
        restart.recover()
    assert not restart.preemption_checks
    assert cleanup_clock() <= slurm.CLEANUP_SECONDS
    path = scheduler.history["100"] / "job.json"
    assert not json.loads(path.read_text())["done"]
    assert list(slurm.compute_state(tmp_path)["jobs"]) == ["100"]
    assert scheduler.cancelled == {"101"}
    scheduler.live["100"] = name, "PENDING", cwd
    with slurm.managed_compute(tmp_path, "retry", slurm.NATIVE):
        assert not scheduler.live
        assert json.loads(path.read_text())["state"] == "STOPPED"
        assert [c[-1] for c in scheduler.calls if c[0] == "scancel"] == ["101", "100"]


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("workflow", ["ordinary", None], ids=["ordinary", "autoresearch"])
@pytest.mark.parametrize("action", ["status", "cancel", "restart"])
@pytest.mark.parametrize(("sibling", "evidence"), [
    (None, "requeued"), ("FAILED", "requeued"), ("COMPLETED", "requeued"),
    ("FAILED", "missing"), ("COMPLETED", "missing"), ("CANCELLED", "missing"),
    ("COMPLETED", "both"),
])
def test_cancelled_during_requeue(
    tmp_path, scheduler, cleanup_clock, monkeypatch, mode, focused, workflow, action, sibling, evidence,
):
    PipelineState(tmp_path, workflow=workflow, focused_autoresearch=focused)
    if sibling:
        scheduler.array_ids["100"] = [2, 8] if evidence == "requeued" else [2, 8, 10, 11]
        scheduler.array_results["100"] = [(2, sibling, "7:0" if sibling == "FAILED" else "0:0")]
        if evidence != "missing":
            scheduler.array_results["100"].append((8, "REQUEUED", "9:0"))
    scheduler.score_state, scheduler.score_exit = "REQUEUED", "9:0"
    scheduler.timing["100"] = "31|2026-12-24T07:06:17Z"
    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    monkeypatch.setitem(slurm._SERVICES, tmp_path.resolve(), service)
    runtime = HitlRuntime(tmp_path, "experiment_runner", manager=Mock(), hitl_mode=mode)
    monkeypatch.setattr(runtime, "_start_idea_tool_server", lambda: None)
    monkeypatch.setattr(runtime, "_write_idea_tool_commands", lambda: None)
    runtime.prepare_idea_tool_context(hitl_stage="execution")
    runtime.begin_slurm_worker("initial")

    def command(operation, **kwargs):
        return runtime.slurm_command(dict(operation=operation, owner=runtime._slurm_owner, **kwargs))

    try:
        command("submit", script="job.sh", key=uuid4().hex)
        name, _, cwd = scheduler.live["100"]
        task = "100_8" if sibling else "100"

        def cancelled():
            scheduler.live.clear()
            scheduler.live[task] = name, "CANCELLED", cwd
            if sibling:
                scheduler.live["100_2"] = name, sibling, cwd
                for i in scheduler.array_ids["100"][2:]:
                    scheduler.live[f"100_{i}"] = name, "CANCELLED", cwd

        def dispatch(argv, **kwargs):
            result = scheduler(argv, **kwargs)
            if argv[0] == "scancel":
                scheduler.cancelled.clear()  # sacct still describes the earlier execution
                cancelled()
            return result

        if action == "status":
            cancelled()
        else:
            scheduler.live["100"] = name, "COMPLETING", cwd
        service.run = dispatch
        expected = "FAILED" if sibling == "FAILED" else "CANCELLED"
        if action == "restart":
            restart = slurm.NativeSlurm(tmp_path, "restart")
            restart.run = dispatch
            restart.recover()
            assert restart.interrupted == ["100"]
        else:
            result = command(action, id="100")
            assert result["done"] and result["state"] == expected
            runtime.end_slurm_worker()
            runtime.begin_slurm_worker("replacement", replacement=True)
            assert command("status", id="100") == result
            assert not service.refresh("experiment", phase_finish=True)
        record = json.loads((scheduler.history["100"] / "job.json").read_text())
        assert record["done"] and slurm.worker_state(record) == expected
        assert [task, "CANCELLED", ""] in record["outcomes"]
        if sibling:
            assert record["outcomes"][0][1] == sibling
            assert sorted(record["outcomes"][1:]) == sorted(
                [f"100_{i}", "CANCELLED", ""] for i in scheduler.array_ids["100"][1:])
        else:
            assert record["elapsed_seconds"] is None and record["finished_at"] is None
        assert sum(c[0] == "scancel" for c in scheduler.calls) == int(action != "status")
    finally:
        runtime.clear_idea_tool_context()


@pytest.mark.parametrize("kind", ["experiment", "scorer"])
@pytest.mark.parametrize("change", [
    "expired", "disappeared", "active", "identity", "outage", "conflicting", "not_cancelled",
])
def test_stale_requeue_needs_two_matching_cancellations(tmp_path, scheduler, cleanup_clock, kind, change):
    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    scheduler.keep_scorer = True
    job = service.submit(kind, "job.sh", key=uuid4().hex, stage=kind)
    name, _, cwd = scheduler.live["100"]
    scheduler.score_state = "REQUEUED"
    scheduler.live["100"] = name, "CANCELLED", cwd
    if change == "expired":
        scheduler.live.clear()
    if change == "not_cancelled":
        scheduler.live["100"] = name, "COMPLETED", cwd

    def dispatch(argv, **kwargs):
        response = scheduler(argv, **kwargs)
        if argv[0] == "sacct":
            if change == "disappeared":
                scheduler.live.clear()
            elif change == "active":
                scheduler.live["100"] = name, "RUNNING", cwd
            elif change == "identity":
                scheduler.live["100"] = "foreign", "CANCELLED", cwd
            elif change == "outage":
                scheduler.offline = True
            elif change == "conflicting":
                response.stdout += response.stdout.replace("REQUEUED", "FAILED")
        return response

    service.run = dispatch
    if change in {"identity", "outage"}:
        with pytest.raises(slurm.SlurmError):
            service.refresh(kind)
    else:
        assert service.refresh(kind) == [job]
    assert not job["done"] and "outcomes" not in job
    if change == "active":
        assert job["state"] == "RUNNING"
    if change == "expired":
        with pytest.raises(slurm.SlurmError, match="cleanup pending"):
            service.cancel()
        assert not job["done"]
    scheduler.offline = False
    service.run = scheduler
    scheduler.live.clear()
    scheduler.score_state = "COMPLETED"
    assert not service.refresh(kind) and job["state"] == "COMPLETED"


@pytest.mark.parametrize("change", [
    "active", "absent", "disappeared", "wrong_name", "wrong_cwd", "parent",
    "compressed", "completed", "foreign_accounting", "outage", "all_cancelled",
])
def test_missing_task_requires_explicit_cancellation(tmp_path, scheduler, cleanup_clock, change):
    scheduler.array_ids["100"] = [0, 1]
    scheduler.array_results["100"] = []
    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    job = service.submit("experiment", "job.sh", key=uuid4().hex, stage="execution")
    name, _, cwd = scheduler.live.pop("100")
    scheduler.live["100_0"] = scheduler.live["100_1"] = name, "CANCELLED", cwd
    if change == "absent":
        scheduler.live.pop("100_1")
    if change in {"parent", "compressed"}:
        scheduler.live["100" if change == "parent" else "100_[1]"] = scheduler.live.pop("100_1")

    def dispatch(argv, **kwargs):
        result = scheduler(argv, **kwargs)
        if argv[0] == "sacct":
            if change == "disappeared":
                scheduler.live.pop("100_1")
            elif change == "active":
                scheduler.live["100_1"] = name, "RUNNING", cwd
            elif change == "completed":
                scheduler.live["100_1"] = name, "COMPLETED", cwd
            elif change == "wrong_name":
                scheduler.live["100_1"] = "other", "CANCELLED", cwd
            elif change == "wrong_cwd":
                scheduler.live["100_1"] = name, "CANCELLED", "/other"
            elif change == "foreign_accounting":
                result.stdout = "100_1|other|COMPLETED|0:0\n"
            elif change == "outage":
                scheduler.offline = True
        return result

    service.run = dispatch
    if change in {"wrong_name", "wrong_cwd", "foreign_accounting", "outage"}:
        with pytest.raises(slurm.SlurmError):
            service.refresh("experiment", phase_finish=True)
    elif change == "all_cancelled":
        assert not service.refresh("experiment", phase_finish=True)
        assert job["state"] == "CANCELLED" and len(job["outcomes"]) == 2
        return
    else:
        assert service.refresh("experiment", phase_finish=True) == [job]
    assert not job["done"] and "outcomes" not in job


@pytest.mark.parametrize("missing", ["accounting", "queue", "parent", "conflict"])
def test_stale_array_requeue_requires_task_evidence(tmp_path, scheduler, missing):
    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    scheduler.array_ids["100"] = [1, 3]
    job = service.submit("experiment", "job.sh", key=uuid4().hex, stage="experiment_runner")
    name, _, cwd = scheduler.live.pop("100")
    scheduler.live["100_1"] = name, "COMPLETED", cwd
    scheduler.live["100_3"] = name, "CANCELLED", cwd
    scheduler.array_results["100"] = [(1, "COMPLETED", "0:0"), (3, "REQUEUED", "0:0")]
    if missing == "accounting":
        scheduler.array_results["100"].pop(0)
    elif missing == "queue":
        scheduler.live.pop("100_3")
    elif missing == "parent":
        scheduler.live["100"] = scheduler.live.pop("100_3")
    else:
        scheduler.live["100_1"] = name, "FAILED", cwd
    assert service.refresh("experiment", phase_finish=True) == [job]
    assert not job["done"]


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
def test_stale_requeue_scorer(tmp_path, scheduler, mode, focused):
    PipelineState(tmp_path, focused_autoresearch=focused)
    private = tmp_path / "private"
    (private / "scoring").mkdir(parents=True)
    scheduler.keep_scorer = True
    scheduler.score_state = "REQUEUED"

    def dispatch(argv, **kwargs):
        result = scheduler(argv, **kwargs)
        if argv[:2] == ["scontrol", "release"]:
            name, _, cwd = scheduler.live["100"]
            scheduler.live["100"] = name, "CANCELLED", cwd
            # A prior execution left both a marker and a result matching stale sacct.
            record = json.loads((scheduler.history["100"] / "job.json").read_text())
            Path(record["script"]).with_suffix(".attempt").write_text("0")
            (private / "scoring/results.json").write_text('{"score": 1}')
        return result

    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=Mock(), hitl_mode=mode)
        service.run = dispatch
        result = runtime._slurm.score(private, ["python", "eval.py"], 60)
        assert result["results_unverified"] and result["return_code"] is None
        assert "CANCELLED" in result["error"]
        record = json.loads((scheduler.history["100"] / "job.json").read_text())
        assert record["done"] and record["state"] == "CANCELLED" and record["restarts"] is None
        assert not any(cmd[0] == "scancel" for cmd in scheduler.calls)


@pytest.mark.parametrize("kind", ["experiment", "scorer"])
@pytest.mark.parametrize("restart", [False, True])
def test_stale_requeue_after_stop(tmp_path, scheduler, monitoring_stop, kind, restart):
    scheduler.keep_scorer = True
    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    job = service.submit(kind, "job.sh", key=uuid4().hex, stage=kind)
    name, _, cwd = scheduler.live["100"]
    scheduler.live["100"] = name, "CANCELLED", cwd
    scheduler.score_state = "REQUEUED"

    def dispatch(argv, **kwargs):
        result = scheduler(argv, **kwargs)
        if argv[0] == "sacct":
            monitoring_stop()
        return result

    service.run = dispatch
    with pytest.raises(slurm.HitlRunStopRequested):
        service.refresh(kind)
    assert not job["done"] and scheduler.calls[-1][0] == "sacct"
    service.run = scheduler
    if restart:
        slurm.NativeSlurm(tmp_path, "restart").recover()
    else:
        service.close()
    record = json.loads((scheduler.history["100"] / "job.json").read_text())
    assert record["done"] and record["state"] in {"CANCELLED", "INACTIVE"}
    assert not any(cmd[0] == "scancel" for cmd in scheduler.calls)


@pytest.mark.parametrize("kind", ["experiment", "scorer"])
@pytest.mark.parametrize("transition", ["gap", "PREEMPTED", "RUNNING"])
def test_requeue_after_cancel_request(tmp_path, scheduler, cleanup_clock, kind, transition):
    service = slurm.NativeSlurm(tmp_path, "run")
    service.connect()
    scheduler.keep_scorer = True
    job = service.submit(kind, "job.sh", key=uuid4().hex, stage=kind)
    name, _, cwd = scheduler.live["100"]
    scheduler.live["100"] = name, "RUNNING" if transition == "gap" else transition, cwd
    scheduler.score_state = "PREEMPTED"

    def dispatch(argv, **kwargs):
        response = scheduler(argv, **kwargs)
        if argv[0] == "scancel" and cleanup_clock() == 0:
            scheduler.cancelled.clear()
            if transition != "gap":
                scheduler.live["100"] = name, "REQUEUED", cwd
        if argv[0] == "sacct" and not scheduler.cancelled:
            scheduler.live["100"] = name, "RUNNING", cwd
        return response

    service.run = dispatch
    service.cancel()
    assert job["done"] and job["state"] == "STOPPED"
    assert not scheduler.live and not service.preemption_checks
    assert sum(c[0] == "scancel" for c in scheduler.calls) == 2


@pytest.mark.parametrize("reason", ["interface", "budget_exhausted"])
def test_scorer_stop_in_preemption_gap(tmp_path, scheduler, cleanup_clock, reason):
    from core.hitl_run_control import HitlRunStopControl, activate_hitl_run_stop_control

    control = HitlRunStopControl(tmp_path, "run")
    scheduler.keep_scorer = True
    scheduler.score_state = "PREEMPTED"
    with activate_hitl_run_stop_control(control), slurm.managed_compute(
        tmp_path, "run", slurm.NATIVE
    ) as service:
        def dispatch(argv, **kwargs):
            response = scheduler(argv, **kwargs)
            if argv[:2] == ["scontrol", "release"]:
                scheduler.live.clear()
                control.request(requested_by=reason)
            if argv[0] == "sacct" and not scheduler.cancelled:
                scheduler.live["100"] = "neurico-" + scheduler.history["100"].name, "REQUEUED", str(tmp_path)
            return response

        service.run = dispatch
        assert service.score(tmp_path, ["python", "eval.py"], None)["stopped"]
        assert not scheduler.live and scheduler.cancelled == {"100"}
        assert json.loads((scheduler.history["100"] / "job.json").read_text())["state"] == "STOPPED"


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("outcome", ["cancelled", "mixed", "completed"])
def test_recovery_notice_survives_repeated_restarts(
    tmp_path, scheduler, cleanup_clock, monkeypatch, mode, focused, outcome,
):
    PipelineState(tmp_path, focused_autoresearch=focused)
    old = slurm.NativeSlurm(tmp_path, "old")
    old.connect()
    if outcome == "mixed":
        scheduler.array_ids["100"] = [1, 2]
        scheduler.array_results["100"] = [(1, "FAILED", "5:0"), (2, "CANCELLED", "0:15")]
    old.submit("experiment", "job.sh", key=uuid4().hex, stage="experiment_runner")
    record = scheduler.history["100"] / "job.json"

    def lose_poll(argv, **kwargs):
        if argv[0] == "scancel":
            assert json.loads(record.read_text())["recovery_notice_pending"]
        result = scheduler(argv, **kwargs)
        if argv[0] == "scancel":
            if outcome == "completed":
                scheduler.cancelled.clear()  # Finished before cancellation took effect.
            scheduler.offline = True
        return result

    first = slurm.NativeSlurm(tmp_path, "first")
    first.run = lose_poll
    with pytest.raises(slurm.SlurmError, match="offline"):
        first.recover()
    assert not scheduler.live
    scheduler.offline = False
    expected = [] if outcome == "completed" else ["100"]
    second = slurm.NativeSlurm(tmp_path, "second")
    second.recover()
    assert second.interrupted == expected
    assert json.loads(record.read_text())["done"]
    # Another interruption after verification but before worker launch.
    for attempt in ("exception", "failed", "success", "later"):
        with slurm.managed_compute(tmp_path, attempt, slurm.NATIVE) as service:
            runtime = HitlRuntime(tmp_path, "experiment_runner", manager=Mock(), hitl_mode=mode)
            monkeypatch.setattr(runtime, "_start_idea_tool_server", lambda: None)
            monkeypatch.setattr(runtime, "_write_idea_tool_commands", lambda: None)
            runtime.prepare_idea_tool_context(hitl_stage="execution")
            monkeypatch.setattr(runtime, "handle_worker_exit_after_finish",
                                lambda *a, **kw: {"approved": attempt == "success"})

            def launch(prompt, prefix, **kwargs):
                assert ("Cancelled on restart: 100" in prompt) == bool(expected)
                assert service.interrupted == expected
                assert runtime.slurm_command(dict(operation="list", all=True, owner=runtime._slurm_owner)) == {
                    "active": [], "inactive": [],
                }
                if attempt == "exception":
                    raise RuntimeError("failed launch")
                return {"success": attempt == "success"}

            try:
                args = dict(runtime=runtime, launch_worker=launch, prompt="resume", log_prefix="run",
                            phase="execution", worker_name="experiment_runner")
                if attempt == "exception":
                    with pytest.raises(RuntimeError, match="failed launch"):
                        run_worker_with_replacements(**args)
                else:
                    run_worker_with_replacements(**args)
                if attempt == "success":
                    expected = []
                assert json.loads(record.read_text())["recovery_notice_pending"] == bool(expected)
            finally:
                runtime.clear_idea_tool_context()
    assert sum(a[0] == "scancel" for a in scheduler.calls) == 1


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("change", ["deleted", "invalid"])
def test_replacement_replays_registered_script_without_rereading(
    tmp_path, scheduler, mode, focused, change,
):
    PipelineState(tmp_path, focused_autoresearch=focused)
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE):
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=Mock(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        key = uuid4().hex

        def submit(script, token):
            return subprocess.run(["hitl-slurm", "submit", script, "--key", token],
                                  env=runtime.idea_tool_env(), cwd=tmp_path, timeout=10,
                                  text=True, capture_output=True)

        try:
            runtime.begin_slurm_worker("first")
            first = submit("job.sh", key)
            assert first.returncode == 0 and json.loads(first.stdout)["id"] == "100"
            runtime.end_slurm_worker()
            runtime.begin_slurm_worker("second", replacement=True)
            script = tmp_path / "job.sh"
            if change == "deleted":
                script.unlink()
            else:
                script.write_text("#!/bin/bash\n#SBATCH --wait\ntrue\n")
            replay = submit("job.sh", key)
            assert replay.returncode == 0 and json.loads(replay.stdout) == json.loads(first.stdout)
            mismatch = submit("other.sh", key)
            assert mismatch.returncode and "already in use" in mismatch.stderr
            fresh = submit("job.sh", uuid4().hex)
            assert fresh.returncode and ("workspace" if change == "deleted" else "--wait") in fresh.stderr
            assert list(scheduler.live) == ["100"]
            assert sum(a[0] == "sbatch" for a in scheduler.calls) == 1
        finally:
            runtime.clear_idea_tool_context()


def test_recovery_notice_keeps_verified_jobs_when_one_cleanup_fails(tmp_path, scheduler, cleanup_clock):
    old = slurm.NativeSlurm(tmp_path, "old")
    old.connect()
    for _ in range(3):
        old.submit("experiment", "job.sh", key=uuid4().hex, stage="execution")
    scheduler.keep_scorer = True
    old.submit("scorer", "job.sh", key=uuid4().hex, stage="scorer")
    old.cancel(key=scheduler.history["102"].name)  # An ordinary worker cancellation.
    original = scheduler.live["100"]
    scheduler.live["100"] = ("foreign", "RUNNING", "/other")
    with pytest.raises(slurm.SlurmError, match="Conflicting"):
        slurm.NativeSlurm(tmp_path, "first").recover()
    assert scheduler.cancelled == {"101", "102", "103"}
    scheduler.live["100"] = original
    retry = slurm.NativeSlurm(tmp_path, "retry")
    retry.recover()
    assert sorted(retry.interrupted) == ["100", "101"]
    assert not scheduler.live
    assert len([args for args in scheduler.calls if args[0] == "scancel"]) == 4
    retry.acknowledge_recovery_notices()
    for directory in scheduler.history.values():
        assert not json.loads((directory / "job.json").read_text()).get("recovery_notice_pending")


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("error", [PermissionError, slurm.SlurmError])
def test_notice_write_failure_preserves_worker_replacement(
    tmp_path, scheduler, cleanup_clock, monkeypatch, caplog, mode, focused, error,
):
    PipelineState(tmp_path, focused_autoresearch=focused)
    old = slurm.NativeSlurm(tmp_path, "old")
    old.connect()
    for _ in range(2):
        old.submit("experiment", "job.sh", key=uuid4().hex, stage="experiment_runner")

    with slurm.managed_compute(tmp_path, "current", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "experiment_runner", manager=Mock(), hitl_mode=mode)
        monkeypatch.setattr(runtime, "_start_idea_tool_server", lambda: None)
        monkeypatch.setattr(runtime, "_write_idea_tool_commands", lambda: None)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        write = service._write_record

        def fail_one_notice(job, **changes):
            if job["id"] == "100" and changes.get("recovery_notice_pending") is False:
                raise error("historical record unavailable")
            write(job, **changes)

        monkeypatch.setattr(service, "_write_record", fail_one_notice)
        owners = []

        def launch(prompt, prefix, **kwargs):
            owners.append(runtime._slurm_owner)
            if len(owners) == 1:
                assert "Cancelled on restart" in prompt
                runtime.register_worker_prompt(prompt)
                job = runtime.slurm_command(dict(operation="submit", script="job.sh",
                                                  key=uuid4().hex, owner=owners[0]))
                assert job["id"] == "102"
                # Clean provider exit before phase completion requires a replacement.
                return {"success": True, "return_code": 0}
            assert len(owners) == 2 and owners[0] != owners[1]
            assert service.interrupted == ["100"]
            assert list(scheduler.live) == ["102"]
            with pytest.raises(HitlValidationError, match="expired"):
                runtime.slurm_command(dict(operation="list", owner=owners[0]))
            scheduler.live.clear()
            status = runtime.slurm_command(dict(operation="status", id="102", owner=owners[1]))
            assert status["state"] == "COMPLETED"
            runtime._phase_finish_result = {"status": "approved", "final": True}
            return {"success": True, "return_code": 0}

        try:
            _, finish = run_worker_with_replacements(
                runtime=runtime, launch_worker=launch, prompt="resume", log_prefix="run",
                phase="execution", worker_name="experiment_runner",
            )
            assert finish["approved"] and len(owners) == 2
            assert scheduler.cancelled == {"100", "101"}
            assert "historical record unavailable" in caplog.text
        finally:
            runtime.clear_idea_tool_context()
    with slurm.managed_compute(tmp_path, "retry", slurm.NATIVE) as retry:
        assert retry.interrupted == ["100"]
        retry.acknowledge_recovery_notices()
        assert not retry.interrupted


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("workflow", ["ordinary", None], ids=["ordinary", "autoresearch"])
def test_local_worker_receives_recovery_notice_without_slurm_access(
    tmp_path, scheduler, cleanup_clock, monkeypatch, mode, focused, workflow,
):
    PipelineState(tmp_path, workflow=workflow, focused_autoresearch=focused)
    old = slurm.NativeSlurm(tmp_path, "old")
    old.connect()
    old.submit("experiment", "job.sh", key=uuid4().hex, stage="experiment_runner")
    for attempt in ("failed", "success", "later"):
        with slurm.managed_compute(tmp_path, attempt, "local") as service:
            assert service is None and slurm.service_for(tmp_path) is None
            assert slurm.managed_backend(tmp_path, None) == "local"
            runtime = HitlRuntime(tmp_path, "experiment_runner", manager=Mock(), hitl_mode=mode)
            monkeypatch.setattr(runtime, "_start_idea_tool_server", lambda: None)
            monkeypatch.setattr(runtime, "_write_idea_tool_commands", lambda: None)
            runtime.prepare_idea_tool_context(hitl_stage="execution")
            before = len(scheduler.calls)

            def launch(prompt, prefix, **kwargs):
                assert ("Cancelled on restart: 100" in prompt) == (attempt != "later")
                assert "hitl-slurm" not in prompt
                assert "hitl-slurm" not in runtime._tool_context["allowed_worker_commands"]
                assert not runtime._slurm_owner and runtime._slurm is None
                with slurm.scoring_scope(tmp_path):
                    assert slurm.scoring_service() is None
                if attempt == "failed":
                    raise RuntimeError("provider unavailable")
                runtime._phase_finish_result = {"status": "approved", "final": True}
                return {"success": True}

            try:
                args = dict(runtime=runtime, launch_worker=launch, prompt="resume", log_prefix="run",
                            phase="execution", worker_name="experiment_runner")
                if attempt == "failed":
                    with pytest.raises(RuntimeError, match="provider unavailable"):
                        run_worker_with_replacements(**args)
                else:
                    assert run_worker_with_replacements(**args)[1]["approved"]
                assert len(scheduler.calls) == before
            finally:
                runtime.clear_idea_tool_context()
        assert slurm.recovery_notices_for(tmp_path) is None
    with slurm.managed_compute(tmp_path, "future", slurm.NATIVE) as service:
        assert not service.interrupted
    assert sum(a[0] == "scancel" for a in scheduler.calls) == 1
