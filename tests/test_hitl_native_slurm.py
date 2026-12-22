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
from core.hitl_scoring_workspace import run_isolated_scorer
from core.hitl_stage_runtime import run_worker_with_replacements
from core.hitl_workspace_guard import HitlWorkspaceWriteGuard
from core.idea_manager import IdeaManager
from core.pipeline_orchestrator import PipelineState
from core.scorer import run_scorer
from core.scoring_seal import seal_scoring_files


@pytest.mark.parametrize("interface", ["cli", "web"])
@pytest.mark.parametrize("policy", ["auto", "full"])
@pytest.mark.parametrize("workflow", ["ordinary", "autoresearch"])
def test_managed_launch(tmp_path, monkeypatch, interface, policy, workflow):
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
        if mode == "continue":
            if workflow == "ordinary":
                PipelineState(work, workflow="ordinary").start_stage("experiment_runner")
            else:
                HitlFrontierStore(work).initialize_root(
                    node_sha="a" * 40, plan_text="baseline", objective_score={},
                    reason_for_acceptance="initial",
                )
        response = launcher.launch(dict(provider="codex", workflow=workflow, hitl_mode=policy,
                                        iterations=3, compute_backend=slurm.NATIVE))
        assert response["mode"] == mode
        request, = hitl_launch_requests_dir(tmp_path).glob("request.*.json")
        assert worker._load_request(request)["version"] == 8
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


class Scheduler:
    def __init__(self):
        self.live = {}
        self.history = {}
        self.calls = []
        self.offline = False
        self.lose_response = False
        self.score_state = "COMPLETED"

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
            output = "".join(f"{i}|{name}|{state}|{cwd}\n"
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
            if record["owner"] == "scorer":
                cwd = Path(record["cwd"])
                assert cwd != Path(record["workspace"])
                assert "eval.py" in Path(record["script"]).read_text()
                (cwd / "scoring/results.json").write_text('{"score": 0.75}')
                self.live.pop(jid)
        elif binary == "scancel":
            jid = argv[-1]
            assert "--job-name=" + self.live[jid][0] in argv
            self.live.pop(jid)
        elif binary == "sacct":
            jid = argv[argv.index("-j") + 1]
            output = f"{jid}|neurico-{self.history[jid].name}|{self.score_state}|0:0\n"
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
                runtime.finish_tool_phase({})
            accepted.assert_not_called()
            assert invoke("status", "100")["state"] == "SUSPENDED"
            assert not any(a[0] == "scancel" for a in scheduler.calls)
            scheduler.live.clear()
            assert invoke("wait", "100")["state"] == "COMPLETED"
            assert runtime.finish_tool_phase({})["final"]
            accepted.assert_called_once()
        finally:
            runtime.clear_idea_tool_context()


@pytest.mark.parametrize("mode", ["auto", "full"])
def test_provider_loss_revokes_worker_and_cancels_only_its_jobs(tmp_path, scheduler, mode):
    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE) as service:
        runtime = HitlRuntime(tmp_path, "rule_maker", manager=object(), hitl_mode=mode)
        runtime.prepare_idea_tool_context(hitl_stage="execution")
        service.submit("other", "job.sh", stage="resource_finder", key=uuid4().hex)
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


@pytest.mark.parametrize("lost", [False, True])
def test_restart_before_backend_change(tmp_path, scheduler, lost):
    old = slurm.NativeSlurm(tmp_path, "previous")
    old.connect()
    scheduler.lose_response = lost
    try:
        old.submit("worker", "job.sh", stage="experiment_runner", key=uuid4().hex)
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


def test_reused_id_never_cancelled(tmp_path, scheduler):
    old = slurm.NativeSlurm(tmp_path, "interrupted")
    old.connect()
    old.submit("worker", "job.sh", stage="experiment_runner", key=uuid4().hex)
    scheduler.live["100"] = ("unrelated", "RUNNING", str(tmp_path))
    with pytest.raises(slurm.SlurmError, match="Conflicting"):
        slurm.NativeSlurm(tmp_path, "restart").recover()
    assert not any(a[0] == "scancel" for a in scheduler.calls)


@pytest.mark.parametrize("state", ["COMPLETED", "FAILED"])
def test_real_isolated_scoring_dispatch(tmp_path, scheduler, state):
    from core.hitl_scoring_workspace import HitlScoringWorkspaceError

    scheduler.score_state = state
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
            scorer=lambda cwd: run_scorer(cwd, timeout=None, idea={}))

    with slurm.managed_compute(tmp_path, "run", slurm.NATIVE):
        if state == "COMPLETED":
            assert score()["results"] == {"score": 0.75}
        else:
            with pytest.raises(HitlScoringWorkspaceError, match="no structured results"):
                score()
            assert not (scoring / "results.json").exists()
    record = json.loads((scheduler.history["100"] / "job.json").read_text())
    assert record["state"] == state and record["done"]
    assert not Path(record["cwd"]).exists()


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("entry", [
    "hitl_research", "hitl_autoresearch", "hitl_continue_autoresearch", "hitl_construct_baseline",
])
def test_real_runner_cleans_before_recovery(tmp_path, scheduler, mode, entry, monkeypatch):
    from core.runner import ResearchRunner

    old = slurm.NativeSlurm(tmp_path, "interrupted")
    old.connect()
    old.submit("worker", "job.sh", stage="experiment_runner", key=uuid4().hex)

    runner = ResearchRunner.__new__(ResearchRunner)
    runner.use_github = False
    runner.idea_manager = Mock()
    runner.idea_manager.get_idea.return_value = {"idea": {
        "title": "Study", "metadata": {"local_workspace": str(tmp_path)},
    }}
    runner.runs_dir = tmp_path.parent
    boundary = {
        "hitl_research": "core.pipeline_orchestrator.ResearchPipelineOrchestrator.prepare_initial_resume",
        "hitl_construct_baseline": "core.hitl_autoresearch.managed_baseline_construction_eligibility",
    }.get(entry, "core.hitl_autoresearch.finalize_previous_budget_exhaustion_if_needed")

    class ReachedRecovery(Exception):
        pass

    def verify(*args, **kwargs):
        assert not scheduler.live
        assert slurm.service_for(tmp_path).interrupted == ["100"]
        raise ReachedRecovery

    check = Mock(side_effect=verify)
    monkeypatch.setattr(boundary, check)
    scheduler.offline = True
    with pytest.raises(slurm.SlurmError, match="cleanup pending"):
        runner.run_research("idea", hitl_mode=mode, **{entry: "cli"})
    check.assert_not_called()
    scheduler.offline = False
    with pytest.raises(ReachedRecovery):
        runner.run_research("idea", hitl_mode=mode, **{entry: "cli"})
    check.assert_called_once()
    assert slurm.service_for(tmp_path) is None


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
        assert scheduler.calls[-1][0] == "squeue"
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


def test_cancel_waits_for_actual_termination(tmp_path, scheduler):
    with slurm.managed_compute(tmp_path, "live", slurm.NATIVE) as service:
        job = service.submit("worker", "job.sh", stage="experiment_runner", key=uuid4().hex)
        calls = []

        def delayed(argv, **kwargs):
            result = scheduler(argv, **kwargs)
            if argv[0] == "scancel":
                scheduler.live[job["id"]] = "neurico-" + job["key"], "COMPLETING", str(tmp_path)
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
