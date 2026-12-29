"""Tests for the dsi-slurm-native compute backend (NeuriCo running on-cluster)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.compute_backend import attach_runtime_compute_backend  # noqa: E402
import pytest  # noqa: E402

from core.dsi_slurm_remote import (  # noqa: E402
    StaleSlurmJobsError,
    cancel_stale_dsi_slurm_jobs,
    dsi_slurm_remote_workspace,
    remote_workspace_info_path,
)
from templates.prompt_generator import PromptGenerator  # noqa: E402


def _idea(backend):
    return attach_runtime_compute_backend({"idea": {"title": "t"}}, backend)


class _Recorder:
    """Stand-in for subprocess.run.

    squeue_jobs maps this user's job IDs to their Slurm state (None: squeue
    fails). Like real squeue, the default output only lists pending, running
    and completing jobs; ``--states=all`` lists every state, and ``%T`` adds
    the state column.
    """

    DEFAULT_STATES = {"PENDING", "RUNNING", "COMPLETING"}

    def __init__(self, *, scancel_rc=0, squeue_jobs=None, squeue_fails=False):
        self.calls = []
        self.scancel_rc = scancel_rc
        self.squeue_jobs = None if squeue_fails else dict(squeue_jobs or {})

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        command = " ".join(argv)

        class _Done:
            returncode = 0
            stdout = ""
            stderr = ""

        done = _Done()
        if "scancel" in command:
            done.returncode = self.scancel_rc
            done.stderr = "scancel: error: Kill job error" if self.scancel_rc else ""
        elif "squeue" in command:
            if self.squeue_jobs is None:
                done.returncode = 1
                done.stderr = "squeue: error: Unable to contact slurm controller"
            else:
                all_states = "--states=all" in command
                lines = []
                for job, state in self.squeue_jobs.items():
                    if all_states or state in self.DEFAULT_STATES:
                        lines.append(f"{job} {state}" if "%T" in command else job)
                done.stdout = "".join(line + "\n" for line in lines)
        return done


def _bundles(tmp_path, *jobs):
    for job in jobs:
        (tmp_path / "dsi-slurm-artifacts" / job).mkdir(parents=True)
        (tmp_path / "dsi-slurm-artifacts" / job / "slurm.out").write_text("log")


def _cancel(tmp_path, run, backend="dsi-slurm-native"):
    return cancel_stale_dsi_slurm_jobs(
        _idea(backend), tmp_path, run=run, sleep=lambda _s: None, confirm_timeout=0
    )


def test_native_workspace_is_the_local_workspace_and_never_touched(tmp_path):
    (tmp_path / "keep.txt").write_text("x")
    run = _Recorder()
    with dsi_slurm_remote_workspace(_idea("dsi-slurm-native"), tmp_path, run=run) as info:
        assert info["backend"] == "dsi-slurm-native"
        assert info["remote_root"] == str(tmp_path.resolve())
        assert info["rsync_remote_root"] == ""
    assert run.calls == []  # no ssh / rm -rf
    assert (tmp_path / "keep.txt").exists()
    assert not remote_workspace_info_path(tmp_path).exists()


def test_local_backend_still_yields_none(tmp_path):
    run = _Recorder()
    with dsi_slurm_remote_workspace(_idea("local"), tmp_path, run=run) as info:
        assert info is None
    assert run.calls == []


def test_cancel_stale_jobs_native_uses_local_scancel_and_archives(tmp_path):
    _bundles(tmp_path, "123", "456")
    run = _Recorder(squeue_jobs={"999": "RUNNING"})  # an unrelated job is still queued
    cancelled = _cancel(tmp_path, run)
    assert cancelled == ["123", "456"]
    assert run.calls[0] == ["scancel", "123", "456"]
    assert run.calls[1][0] == "squeue"
    assert not (tmp_path / "dsi-slurm-artifacts").exists()
    archived = tmp_path / "logs" / "interrupted" / "dsi-slurm-artifacts" / "123" / "slurm.out"
    assert archived.read_text() == "log"


def test_cancel_stale_jobs_remote_goes_through_login_ds(tmp_path):
    (tmp_path / "dsi-slurm-artifacts" / "789").mkdir(parents=True)
    (tmp_path / "dsi-slurm-artifacts" / "789" / "job.json").write_text("{}")
    run = _Recorder()
    _cancel(tmp_path, run, backend="dsi-slurm")
    assert run.calls[0][:5] == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20"]
    assert run.calls[0][5] == "login.ds"
    assert run.calls[0][6] == "scancel 789"
    assert run.calls[1][5:] == ["login.ds", 'squeue -h -u "$USER" --states=all -o "%i %T"']


def test_cancel_stale_jobs_keeps_bundle_when_job_still_queued(tmp_path):
    _bundles(tmp_path, "123", "456")
    run = _Recorder(scancel_rc=1, squeue_jobs={"456": "PENDING", "456_3": "RUNNING"})
    with pytest.raises(StaleSlurmJobsError) as excinfo:
        _cancel(tmp_path, run)
    assert excinfo.value.job_ids == ["456"]
    # 123 is confirmed gone and archived; 456's bundle stays so recovery can retry.
    assert (tmp_path / "logs" / "interrupted" / "dsi-slurm-artifacts" / "123" / "slurm.out").exists()
    assert (tmp_path / "dsi-slurm-artifacts" / "456" / "slurm.out").exists()
    assert not (tmp_path / "dsi-slurm-artifacts" / "123").exists()

    # A later recovery retries the same job ID and archives it once it is gone.
    retry = _Recorder()
    assert _cancel(tmp_path, retry) == ["456"]
    assert retry.calls[0] == ["scancel", "456"]
    assert not (tmp_path / "dsi-slurm-artifacts").exists()


def test_cancel_stale_jobs_keeps_bundles_when_squeue_fails(tmp_path):
    _bundles(tmp_path, "123")
    with pytest.raises(StaleSlurmJobsError, match="squeue failed"):
        _cancel(tmp_path, _Recorder(scancel_rc=1, squeue_fails=True))
    assert (tmp_path / "dsi-slurm-artifacts" / "123" / "slurm.out").exists()
    assert not (tmp_path / "logs" / "interrupted").exists()


def test_cancel_stale_jobs_archives_when_scancel_fails_but_job_is_gone(tmp_path):
    # scancel errors on jobs that already finished; squeue is what decides.
    _bundles(tmp_path, "123")
    assert _cancel(tmp_path, _Recorder(scancel_rc=1)) == ["123"]
    assert not (tmp_path / "dsi-slurm-artifacts").exists()


def test_cancel_stale_jobs_waits_for_jobs_to_leave_the_queue(tmp_path):
    _bundles(tmp_path, "123")
    outputs = iter([{"123": "RUNNING"}, {"123": "COMPLETING"}, {"123": "CANCELLED"}])
    run = _Recorder()
    original = run.__call__

    def staged(argv, **kwargs):
        if argv[0] == "squeue":
            run.squeue_jobs = next(outputs)
        return original(argv, **kwargs)

    sleeps = []
    assert cancel_stale_dsi_slurm_jobs(
        _idea("dsi-slurm-native"), tmp_path, run=staged, sleep=sleeps.append,
        confirm_timeout=60, poll_interval=3,
    ) == ["123"]
    assert sleeps == [3, 3]


def test_cancel_stale_jobs_native_lists_every_state_locally(tmp_path):
    _bundles(tmp_path, "123")
    run = _Recorder()
    _cancel(tmp_path, run)
    assert run.calls[1][0] == "squeue"
    assert "--states=all" in run.calls[1]
    assert run.calls[1][-2:] == ["-o", "%i %T"]


def _fake_clock(monkeypatch):
    """Make the confirm deadline advance only when cancel_stale_dsi_slurm_jobs sleeps."""
    import core.dsi_slurm_remote as dsi_slurm_remote

    now = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(dsi_slurm_remote.time, "monotonic", lambda: now[0])
    return sleep, sleeps


@pytest.mark.parametrize("backend", ["dsi-slurm-native", "dsi-slurm"])
@pytest.mark.parametrize("state", ["SUSPENDED", "STOPPED", "REQUEUE_HOLD", "SPECIAL_EXIT"])
def test_cancel_stale_jobs_waits_for_job_hidden_from_default_squeue(
    tmp_path, monkeypatch, backend, state
):
    """A suspended job is missing from plain squeue output but could still resume."""
    _bundles(tmp_path, "123")
    run = _Recorder(scancel_rc=1, squeue_jobs={"123": state})
    sleep, sleeps = _fake_clock(monkeypatch)

    with pytest.raises(StaleSlurmJobsError, match="still active in squeue") as excinfo:
        cancel_stale_dsi_slurm_jobs(
            _idea(backend), tmp_path, run=run, sleep=sleep,
            confirm_timeout=60, poll_interval=3,
        )

    assert excinfo.value.job_ids == ["123"]
    assert sleeps == [3] * 20  # polled for the full minute before giving up
    assert (tmp_path / "dsi-slurm-artifacts" / "123" / "slurm.out").read_text() == "log"
    assert not (tmp_path / "logs" / "interrupted").exists()


@pytest.mark.parametrize("backend", ["dsi-slurm-native", "dsi-slurm"])
def test_cancel_stale_jobs_treats_terminal_states_as_gone(tmp_path, backend):
    _bundles(tmp_path, "123", "456", "789")
    run = _Recorder(
        squeue_jobs={"123": "CANCELLED", "456_1": "COMPLETED", "456_2": "TIMEOUT", "789": "FAILED"}
    )
    assert _cancel(tmp_path, run, backend=backend) == ["123", "456", "789"]
    assert not (tmp_path / "dsi-slurm-artifacts").exists()


def test_cancel_stale_jobs_keeps_array_while_any_task_is_suspended(tmp_path):
    _bundles(tmp_path, "456")
    run = _Recorder(squeue_jobs={"456_1": "COMPLETED", "456_2": "SUSPENDED"})
    with pytest.raises(StaleSlurmJobsError) as excinfo:
        _cancel(tmp_path, run)
    assert excinfo.value.job_ids == ["456"]
    assert (tmp_path / "dsi-slurm-artifacts" / "456").exists()


@pytest.mark.parametrize("backend", ["dsi-slurm-native", "dsi-slurm"])
def test_continue_recover_stops_before_next_attempt_while_job_is_suspended(
    tmp_path, monkeypatch, backend
):
    import functools

    import core.autoresearch as autoresearch
    import core.dsi_slurm_remote as dsi_slurm_remote

    _bundles(tmp_path, "123")
    run = _Recorder(scancel_rc=1, squeue_jobs={"123": "SUSPENDED"})
    sleep, sleeps = _fake_clock(monkeypatch)
    monkeypatch.setattr(
        dsi_slurm_remote, "cancel_stale_dsi_slurm_jobs",
        functools.partial(dsi_slurm_remote.cancel_stale_dsi_slurm_jobs, run=run, sleep=sleep),
    )

    def next_attempt(*_args, **_kwargs):
        raise AssertionError("recovery must not continue while the old job may resume")

    monkeypatch.setattr(autoresearch, "validate_continue_autoresearch_workspace", next_attempt)

    with pytest.raises(StaleSlurmJobsError) as excinfo:
        autoresearch.continue_from_current_best(
            idea=_idea(backend), idea_id="i", work_dir=tmp_path, templates_dir=tmp_path,
            provider="claude", full_permissions=False, scorer_timeout=1, iterations=1,
            autoresearch_history_dir=None, proposer_timeout=1, comment_timeout=1,
            continue_recover=True,
        )
    assert excinfo.value.job_ids == ["123"]
    assert sleeps and sum(sleeps) >= 60
    assert (tmp_path / "dsi-slurm-artifacts" / "123").exists()

    # Once the job is really gone, a later --continue-recover archives the same ID.
    run.squeue_jobs = {"123": "CANCELLED"}
    assert dsi_slurm_remote.cancel_stale_dsi_slurm_jobs(_idea(backend), tmp_path) == ["123"]
    assert not (tmp_path / "dsi-slurm-artifacts").exists()


def test_cancel_stale_jobs_noop_for_local(tmp_path):
    (tmp_path / "dsi-slurm-artifacts" / "1").mkdir(parents=True)
    run = _Recorder()
    assert cancel_stale_dsi_slurm_jobs(_idea("local"), tmp_path, run=run) == []
    assert run.calls == []
    assert (tmp_path / "dsi-slurm-artifacts" / "1").exists()


def test_prompt_section_for_native_backend():
    templates_dir = Path(__file__).resolve().parents[1] / "templates"
    gen = PromptGenerator(templates_dir)
    section = gen._generate_compute_backend_section(
        _idea("dsi-slurm-native")["idea"], mode="experiment"
    )
    assert "COMPUTE BACKEND: dsi-slurm-native" in section
    assert "dsi-slurm-native/SKILL.md" in section
    assert "no rsync" in section


def test_native_skill_template_exists():
    skill = (
        Path(__file__).resolve().parents[1]
        / "templates" / "skills" / "dsi-slurm-native" / "SKILL.md"
    )
    text = skill.read_text()
    assert "name: dsi-slurm-native" in text
    assert "compute-backend" in text


def test_paper_writer_transcript_does_not_block_continue():
    from core.autoresearch import _is_allowed_continue_dirty_status

    assert _is_allowed_continue_dirty_status("?? logs/paper_writer_claude_transcript.jsonl")
    assert _is_allowed_continue_dirty_status("?? logs/paper_writer_claude.log")
    assert _is_allowed_continue_dirty_status("?? logs/interrupted/")
    assert not _is_allowed_continue_dirty_status("?? src/new_file.py")


def test_controller_persists_progress_after_each_iteration(tmp_path):
    from types import SimpleNamespace

    from core.autoresearch import AutoResearchController

    seen = []
    checkpoints = SimpleNamespace(create_checkpoint=lambda msg: SimpleNamespace(sha="root"))
    controller = AutoResearchController(
        idea={}, idea_id="x", work_dir=tmp_path, history_root=tmp_path,
        proposal_generator=None, comment_mode=None, scorer=None,
        checkpoint_manager=checkpoints, history_manager=object(),
        on_iteration_complete=lambda i, sha: seen.append((i, sha)),
    )
    controller._ensure_results_json = lambda *_: None
    outcomes = iter([("c1", True), ("c2", False), ("c3", True)])

    def fake_iteration(iteration, parent):
        child, accepted = next(outcomes)
        return SimpleNamespace(accepted=accepted, child_sha=child)

    controller.run_iteration = fake_iteration
    controller.run(iterations=3)
    assert seen == [(1, "c1"), (2, "c1"), (3, "c3")]


def _scorer_argv(tmp_path, monkeypatch, backend, timeout=600):
    import core.agent_runner as agent_runner
    from core.scorer import run_scorer

    (tmp_path / "scoring").mkdir()
    (tmp_path / "scoring" / "eval.py").write_text("print('hi')\n")
    seen = {}

    def fake_launch(*, command_argv, timeout, work_dir, **_kwargs):
        seen["argv"], seen["timeout"] = command_argv, timeout
        (work_dir / "scoring" / "results.json").write_text("{}")
        return {"return_code": 0}

    monkeypatch.setattr(agent_runner, "run_prebuilt_cli_agent", fake_launch)
    monkeypatch.delenv("NEURICO_DSI_SCORER_SRUN_ARGS", raising=False)
    monkeypatch.delenv("NEURICO_DSI_SCORER_QUEUE_WAIT", raising=False)
    result = run_scorer(tmp_path, timeout=timeout, python_executable="py", idea=_idea(backend))
    assert result["success"], result
    return seen


def test_native_scorer_runs_eval_inside_slurm(tmp_path, monkeypatch):
    seen = _scorer_argv(tmp_path, monkeypatch, "dsi-slurm-native", timeout=600)
    argv = seen["argv"]
    assert argv[0] == "srun"
    assert f"--chdir={tmp_path.resolve()}" in argv
    assert "--time=12" in argv and "--gres=gpu:1" in argv
    assert argv[-2:] == ["py", str(tmp_path / "scoring" / "eval.py")]
    assert seen["timeout"] == 600 + 7200  # queue wait allowance on top of eval time


def test_local_scorer_is_unchanged(tmp_path, monkeypatch):
    seen = _scorer_argv(tmp_path, monkeypatch, "local", timeout=600)
    assert seen["argv"] == ["py", str(tmp_path / "scoring" / "eval.py")]
    assert seen["timeout"] == 600


def _git_workspace(tmp_path, monkeypatch):
    import subprocess

    from core.autoresearch import CheckpointManager, write_autoresearch_state

    for key, value in {
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    }.items():
        monkeypatch.setenv(key, value)
    scoring = tmp_path / "scoring"
    scoring.mkdir()
    (scoring / "targets.json").write_text("{}")
    (scoring / "results.json").write_text(
        '{"properties":{"acc":{"direction":"max","target":1,"value":0.8,"satisfied":false}}}'
    )
    (scoring / "interface.md").write_text("interface\n")
    (scoring / "eval.py").write_text("# eval\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    best = CheckpointManager(tmp_path).create_checkpoint("best").sha
    write_autoresearch_state(
        work_dir=tmp_path, history_root=tmp_path / "logs" / "experiment-autoresearch",
        lineage_source_sha=best, current_best_sha=best, last_iteration=1,
    )
    return best


def test_continue_recover_restores_scoring_files_before_checking_them(tmp_path, monkeypatch):
    """Controller interrupted while the scorer waited for srun (stale results.json cleared)."""
    from core.autoresearch import validate_continue_autoresearch_workspace

    best = _git_workspace(tmp_path, monkeypatch)
    (tmp_path / "scoring" / "results.json").unlink()

    assert validate_continue_autoresearch_workspace(tmp_path, auto_restore=True) == best
    assert (tmp_path / "scoring/results.json").read_text() == (
        '{"properties":{"acc":{"direction":"max","target":1,"value":0.8,"satisfied":false}}}'
    )


def test_continue_without_recover_still_reports_missing_scoring_files(tmp_path, monkeypatch):
    from core.autoresearch import validate_continue_autoresearch_workspace

    _git_workspace(tmp_path, monkeypatch)
    (tmp_path / "scoring" / "results.json").unlink()
    with pytest.raises(ValueError, match="scoring/results.json"):
        validate_continue_autoresearch_workspace(tmp_path, auto_restore=False)


@pytest.mark.parametrize("backend", ["dsi-slurm-native", "local"])
def test_stage_without_ssh_workspace_never_removes_leftover_ssh_workspace(tmp_path, monkeypatch, backend):
    import core.dsi_slurm_remote as dsi_slurm_remote
    import templates.prompt_generator as prompt_generator
    from core.dsi_slurm_remote import build_remote_workspace_info, write_remote_workspace_info
    from core.pipeline_orchestrator import ResearchPipelineOrchestrator

    work = tmp_path / "ws"
    work.mkdir()
    # Leftover record from an earlier dsi-slurm (SSH) run in this workspace.
    write_remote_workspace_info(work, build_remote_workspace_info(work))
    removed = []
    monkeypatch.setattr(dsi_slurm_remote, "remove_remote_workspace", lambda *a, **k: removed.append(a))

    class _StopAfterSetup:
        def __init__(self, *_a, **_k):
            raise RuntimeError("stop after workspace setup")

    monkeypatch.setattr(prompt_generator, "PromptGenerator", _StopAfterSetup)
    orchestrator = ResearchPipelineOrchestrator.__new__(ResearchPipelineOrchestrator)
    orchestrator.work_dir = work
    orchestrator.templates_dir = tmp_path
    orchestrator.workspace_mode = None
    with pytest.raises(RuntimeError, match="stop after workspace setup"):
        orchestrator._run_experiment_runner(
            _idea(backend), "claude", timeout=1, full_permissions=False,
            track_pipeline_state=False,
        )
    assert removed == []
    assert remote_workspace_info_path(work).exists()


def test_ssh_stage_still_removes_the_workspace_it_created(tmp_path, monkeypatch):
    import core.dsi_slurm_remote as dsi_slurm_remote
    import templates.prompt_generator as prompt_generator
    from core.pipeline_orchestrator import ResearchPipelineOrchestrator

    work = tmp_path / "ws"
    work.mkdir()
    removed = []
    monkeypatch.setattr(
        dsi_slurm_remote, "create_remote_workspace",
        lambda w: {"remote_root": "$HOME/neurico_workspaces/ws", "rsync_remote_root": "x"},
    )
    monkeypatch.setattr(dsi_slurm_remote, "remove_remote_workspace", lambda *a, **k: removed.append(a))

    class _StopAfterSetup:
        def __init__(self, *_a, **_k):
            raise RuntimeError("stop after workspace setup")

    monkeypatch.setattr(prompt_generator, "PromptGenerator", _StopAfterSetup)
    orchestrator = ResearchPipelineOrchestrator.__new__(ResearchPipelineOrchestrator)
    orchestrator.work_dir = work
    orchestrator.templates_dir = tmp_path
    orchestrator.workspace_mode = None
    with pytest.raises(RuntimeError):
        orchestrator._run_experiment_runner(
            _idea("dsi-slurm"), "claude", timeout=1, full_permissions=False,
            track_pipeline_state=False,
        )
    assert removed == [(work,)]
