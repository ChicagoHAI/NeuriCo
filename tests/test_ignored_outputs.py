"""Rejected AutoResearch attempts must not leave git-ignored outputs behind.

Regression test for: checkpoints such as results/ckpt/*.pt are git-ignored, so
`git reset --hard` to the parent kept the rejected attempt's weights on disk
and the next attempt was scored on them.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.ignored_outputs import (  # noqa: E402
    SnapshotError,
    ensure_ignored_outputs_snapshot,
    list_ignored_outputs,
    rejected_outputs_dir,
    restore_ignored_outputs_snapshot,
    snapshot_root,
)

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _git(work_dir, *args):
    subprocess.run(["git", *args], cwd=work_dir, check=True, capture_output=True,
                   env={**os.environ, **GIT_ENV})


def _workspace(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / ".gitignore").write_text("*.pt\n.venv/\nmodels/\n*.log\n.hf_cache/\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "train.py").write_text("v = 1\n")
    (tmp_path / "results" / "ckpt").mkdir(parents=True)
    (tmp_path / "results" / "ckpt" / "agent_s0.pt").write_text("parent weights")
    (tmp_path / "results" / "nested" / "models").mkdir(parents=True)
    (tmp_path / "results" / "nested" / "models" / "m.pt").write_text("nested output")
    (tmp_path / ".venv" / "lib").mkdir(parents=True)
    (tmp_path / ".venv" / "lib" / "big.pt").write_text("venv")
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "base.pt").write_text("base model")
    (tmp_path / "run.log").write_text("log")
    (tmp_path / ".hf_cache" / "hub").mkdir(parents=True)
    (tmp_path / ".hf_cache" / "hub" / "w.safetensors").write_text("cache")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "init")
    return tmp_path


def test_lists_only_attempt_outputs(tmp_path):
    work = _workspace(tmp_path)
    assert list_ignored_outputs(work) == [
        "results/ckpt/agent_s0.pt",
        "results/nested/models/m.pt",
    ]


def test_restore_reverts_modified_and_deleted_outputs_moves_new_files_out(tmp_path):
    work = _workspace(tmp_path)
    manifest = ensure_ignored_outputs_snapshot(work, "a" * 40)
    assert set(manifest["files"]) == {"results/ckpt/agent_s0.pt", "results/nested/models/m.pt"}

    (work / "results" / "ckpt" / "agent_s0.pt").write_text("rejected attempt weights")
    (work / "results" / "nested" / "models" / "m.pt").unlink()
    (work / "results" / "ckpt" / "new.pt").write_text("new file")
    (work / "results" / "run2" / "deep").mkdir(parents=True)
    (work / "results" / "run2" / "deep" / "w.pt").write_text("new run")
    # New files in skipped locations (shared resources, caches) stay put.
    (work / "models" / "downloaded.pt").write_text("new base model")
    (work / ".venv" / "lib" / "new.pt").write_text("venv")
    (work / ".hf_cache" / "hub" / "new.safetensors").write_text("cache")
    (work / ".agents").mkdir()
    (work / ".agents" / "state.pt").write_text("agent state")
    (work / "private").mkdir()
    (work / "private" / "x.pt").write_text("excluded by caller pattern")

    restored = restore_ignored_outputs_snapshot(
        work, "a" * 40, rejected_label="attempt_1", extra_skip_patterns=["private/"]
    )
    assert sorted(restored) == ["results/ckpt/agent_s0.pt", "results/nested/models/m.pt"]
    assert (work / "results" / "ckpt" / "agent_s0.pt").read_text() == "parent weights"
    assert (work / "results" / "nested" / "models" / "m.pt").read_text() == "nested output"
    # Files the attempt created are moved out of the workspace, not deleted.
    assert not (work / "results" / "ckpt" / "new.pt").exists()
    assert list((work / "results/run2/deep").iterdir()) == []
    moved = rejected_outputs_dir(work, "a" * 40) / "attempt_1"
    assert work.resolve() not in moved.resolve().parents
    assert (moved / "files" / "results" / "ckpt" / "new.pt").read_text() == "new file"
    assert (moved / "files" / "results" / "run2" / "deep" / "w.pt").read_text() == "new run"
    record = json.loads((moved / "rejected.json").read_text())
    assert sorted(record["files"]) == ["results/ckpt/new.pt", "results/run2/deep/w.pt"]
    for kept in ["models/downloaded.pt", ".venv/lib/new.pt", ".hf_cache/hub/new.safetensors",
                 ".agents/state.pt", "private/x.pt"]:
        assert (work / kept).is_file(), kept
    # Untouched resources are never copied.
    files = snapshot_root(work) / ("a" * 40) / "files"
    assert not (files / ".venv").exists()
    assert not (files / "models").exists()


def test_restore_ignores_snapshot_of_other_parent(tmp_path):
    work = _workspace(tmp_path)
    ensure_ignored_outputs_snapshot(work, "a" * 40)
    (work / "results" / "ckpt" / "agent_s0.pt").write_text("changed")
    with pytest.raises(SnapshotError):
        restore_ignored_outputs_snapshot(work, "b" * 40)
    assert (work / "results" / "ckpt" / "agent_s0.pt").read_text() == "changed"


def test_snapshot_reused_for_same_parent_and_replaced_for_new_parent(tmp_path):
    work = _workspace(tmp_path)
    ensure_ignored_outputs_snapshot(work, "a" * 40)
    (work / "results" / "ckpt" / "agent_s0.pt").write_text("accepted child weights")
    # Same parent: keep the original snapshot (attempt outputs must not leak in).
    ensure_ignored_outputs_snapshot(work, "a" * 40)
    restore_ignored_outputs_snapshot(work, "a" * 40)
    assert (work / "results" / "ckpt" / "agent_s0.pt").read_text() == "parent weights"
    # New parent (an accepted child): snapshot is rebuilt from the new state.
    (work / "results" / "ckpt" / "agent_s0.pt").write_text("accepted child weights")
    ensure_ignored_outputs_snapshot(work, "c" * 40)
    (work / "results" / "ckpt" / "agent_s0.pt").write_text("later rejected")
    restore_ignored_outputs_snapshot(work, "c" * 40)
    assert (work / "results" / "ckpt" / "agent_s0.pt").read_text() == "accepted child weights"


def test_size_limit_stops_before_agent_and_allows_retry(tmp_path, monkeypatch):
    from core.autoresearch import CheckpointManager
    from core.whiteboard import read_current_attempt_marker

    work = _workspace(tmp_path)
    _write_results(work, 0.8)
    checkpoints = CheckpointManager(work)
    parent = checkpoints.create_checkpoint("parent").sha
    calls = []
    controller = _controller(work, lambda *_: calls.append("agent"), None, checkpoints)
    monkeypatch.setenv("NEURICO_IGNORED_OUTPUT_SNAPSHOT_MAX_GB", "0.000000001")
    with pytest.raises(SnapshotError, match="NEURICO_IGNORED_OUTPUT_SNAPSHOT_MAX_GB"):
        controller.run_iteration(1, parent)
    assert not calls and not read_current_attempt_marker(work)
    assert not (snapshot_root(work) / parent).exists()
    monkeypatch.setenv("NEURICO_IGNORED_OUTPUT_SNAPSHOT_MAX_GB", "1")
    assert ensure_ignored_outputs_snapshot(work, parent)["contents_saved"]


def test_no_new_files_moved_without_a_trusted_manifest(tmp_path, monkeypatch):
    work = _workspace(tmp_path)
    # No snapshot at all (e.g. it failed with an I/O error): cannot tell what is new.
    (work / "results" / "ckpt" / "new.pt").write_text("new file")
    with pytest.raises(SnapshotError):
        restore_ignored_outputs_snapshot(work, "a" * 40)
    assert (work / "results" / "ckpt" / "new.pt").is_file()
    # A manifest from before skip patterns were recorded is not trusted for moves.
    manifest = ensure_ignored_outputs_snapshot(work, "b" * 40)
    (work / "results" / "ckpt" / "newer.pt").write_text("newer")
    manifest.pop("version")
    manifest.pop("skip_patterns")
    (snapshot_root(work) / ("b" * 40) / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError):
        restore_ignored_outputs_snapshot(work, "b" * 40)
    assert (work / "results" / "ckpt" / "newer.pt").is_file()


def test_parent_without_ignored_outputs_still_moves_new_files(tmp_path):
    work = _workspace(tmp_path)
    for rel in ["results/ckpt/agent_s0.pt", "results/nested/models/m.pt"]:
        (work / rel).unlink()
    manifest = ensure_ignored_outputs_snapshot(work, "a" * 40)
    assert manifest["files"] == {}
    (work / "results" / "ckpt" / "epoch-1.pt").write_text("new")
    restore_ignored_outputs_snapshot(work, "a" * 40, rejected_label="attempt_1")
    assert not (work / "results" / "ckpt" / "epoch-1.pt").exists()
    assert (rejected_outputs_dir(work, "a" * 40) / "attempt_1" / "files" / "results" / "ckpt"
            / "epoch-1.pt").read_text() == "new"


def test_rejected_outputs_retention(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURICO_IGNORED_OUTPUT_REJECTED_KEEP", "2")
    work = _workspace(tmp_path / "ws")
    ensure_ignored_outputs_snapshot(work, "a" * 40)
    for n in range(1, 4):
        (work / "results" / "ckpt" / f"epoch-{n}.pt").write_text(str(n))
        restore_ignored_outputs_snapshot(work, "a" * 40, rejected_label=f"attempt_{n}")
    rejected = rejected_outputs_dir(work, "a" * 40)
    assert sorted(p.name for p in rejected.iterdir()) == ["attempt_2", "attempt_3"]
    # Reusing the same parent keeps the moved outputs.
    ensure_ignored_outputs_snapshot(work, "a" * 40)
    assert (rejected / "attempt_3" / "files" / "results" / "ckpt" / "epoch-3.pt").is_file()
    # They are pruned together with their checkpoint's snapshot.
    ensure_ignored_outputs_snapshot(work, "c" * 40)
    assert not rejected.exists()


def _write_results(work, value):
    path = work / "scoring" / "results.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "overall_satisfied": False,
        "properties": {
            "acc": {"value": value, "target": 0.9, "direction": "max",
                    "satisfied": value >= 0.9, "gap": value - 0.9},
        },
    }))


def test_rejected_attempt_does_not_leave_ignored_checkpoints_for_next_attempt(tmp_path, monkeypatch):
    from core.autoresearch import AutoResearchController, CheckpointManager

    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    work = _workspace(tmp_path)
    _write_results(work, 0.8)
    checkpoints = CheckpointManager(work)
    parent = checkpoints.create_checkpoint("parent").sha

    scored_weights = []

    def scorer(work_dir):
        scored_weights.append((work_dir / "results" / "ckpt" / "agent_s0.pt").read_text())
        _write_results(work_dir, 0.7)  # always worse than the parent -> rejected
        return {"success": True, "return_code": 0}

    plans = iter([
        lambda: (work / "results" / "ckpt" / "agent_s0.pt").write_text("rejected v5 weights"),
        lambda: None,  # second attempt does not retrain the scored checkpoint
    ])

    def comment_mode(idea, work_dir):
        (work_dir / "src" / "train.py").write_text("v = 2\n")
        next(plans)()
        return {"success": True}

    controller = AutoResearchController(
        idea={"idea": {"title": "t", "domain": "d", "comments": ""}},
        idea_id="demo",
        work_dir=work,
        history_root=work / "logs" / "experiment-autoresearch",
        proposal_generator=lambda *_a, **_k: "proposal",
        comment_mode=comment_mode,
        scorer=scorer,
        checkpoint_manager=checkpoints,
    )
    first = controller.run_iteration(1, parent)
    assert not first.accepted, first.reason
    assert first.candidate_summary.valid, first.reason
    assert (work / "results" / "ckpt" / "agent_s0.pt").read_text() == "parent weights"

    second = controller.run_iteration(2, parent)
    assert not second.accepted
    # Before the fix the second attempt was scored on "rejected v5 weights".
    assert scored_weights == ["rejected v5 weights", "parent weights"]


def test_snapshot_is_kept_outside_the_workspace(tmp_path):
    work = _workspace(tmp_path / "ws")
    before = sorted(str(p.relative_to(work)) for p in work.rglob("*.pt"))
    ensure_ignored_outputs_snapshot(work, "a" * 40)
    # Evaluators that search the workspace for checkpoints must not see the backup.
    assert sorted(str(p.relative_to(work)) for p in work.rglob("*.pt")) == before
    root = snapshot_root(work)
    assert work.resolve() not in root.resolve().parents
    assert (root / ("a" * 40) / "files" / "results" / "ckpt" / "agent_s0.pt").is_file()


def test_snapshot_dir_override(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURICO_IGNORED_OUTPUT_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    work = _workspace(tmp_path / "ws")
    ensure_ignored_outputs_snapshot(work, "a" * 40)
    assert snapshot_root(work).parent == (tmp_path / "snaps").resolve()
    assert (snapshot_root(work) / ("a" * 40) / "manifest.json").is_file()


def test_kept_snapshot_survives_snapshot_of_new_parent(tmp_path):
    work = _workspace(tmp_path / "ws")
    ensure_ignored_outputs_snapshot(work, "a" * 40)
    (work / "results" / "ckpt" / "agent_s0.pt").write_text("accepted child weights")
    ensure_ignored_outputs_snapshot(work, "c" * 40, keep_shas=["a" * 40])
    (work / "results" / "ckpt" / "agent_s0.pt").write_text("interrupted attempt")
    restore_ignored_outputs_snapshot(work, "a" * 40)
    assert (work / "results" / "ckpt" / "agent_s0.pt").read_text() == "parent weights"
    # Once "a" is no longer the saved best, its snapshot is pruned.
    ensure_ignored_outputs_snapshot(work, "c" * 40, keep_shas=["c" * 40])
    assert not (snapshot_root(work) / ("a" * 40)).exists()
    assert (snapshot_root(work) / ("c" * 40)).exists()


def _write_ckpt_score(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"score": value}))


def _worst_checkpoint_scorer(work_dir):
    """Evaluator that recursively finds checkpoints and scores the worst one."""
    scores = [json.loads(p.read_text())["score"] for p in work_dir.rglob("*.pt")
              if ".venv" not in p.parts and "models" not in p.parts]
    _write_results(work_dir, min(scores))
    return {"success": True, "return_code": 0}


def _controller(work, comment_mode, scorer, checkpoints):
    from core.autoresearch import AutoResearchController

    return AutoResearchController(
        idea={"idea": {"title": "t", "domain": "d", "comments": ""}},
        idea_id="demo",
        work_dir=work,
        history_root=work / "logs" / "experiment-autoresearch",
        proposal_generator=lambda *_a, **_k: "proposal",
        comment_mode=comment_mode,
        scorer=scorer,
        checkpoint_manager=checkpoints,
    )


def test_recursive_checkpoint_evaluator_does_not_score_the_backup(tmp_path, monkeypatch):
    from core.autoresearch import CheckpointManager

    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    work = _workspace(tmp_path / "ws")
    _write_ckpt_score(work / "results" / "ckpt" / "agent_s0.pt", 0.8)
    (work / "results" / "nested" / "models" / "m.pt").unlink()
    _write_results(work, 0.8)
    checkpoints = CheckpointManager(work)
    parent = checkpoints.create_checkpoint("parent").sha

    def comment_mode(idea, work_dir):
        (work_dir / "src" / "train.py").write_text("v = 2\n")
        _write_ckpt_score(work_dir / "results" / "ckpt" / "agent_s0.pt", 0.9)
        return {"success": True}

    result = _controller(work, comment_mode, _worst_checkpoint_scorer, checkpoints).run_iteration(1, parent)
    # With the backup inside the workspace this scored 0.8 (the parent's copy) and was rejected.
    assert result.accepted, result.reason


def test_continue_recover_restores_saved_best_outputs_after_later_accept(tmp_path, monkeypatch):
    """Accepted iteration 1, interrupted iteration 2, saved best still the baseline."""
    from core.autoresearch import (
        CheckpointManager,
        validate_continue_autoresearch_workspace,
        write_autoresearch_state,
    )

    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    work = _workspace(tmp_path / "ws")
    ckpt = work / "results" / "ckpt" / "agent_s0.pt"
    _write_ckpt_score(ckpt, 0.8)
    (work / "results" / "nested" / "models" / "m.pt").unlink()
    _write_results(work, 0.8)
    (work / "scoring" / "interface.md").write_text("interface\n")
    (work / "scoring" / "eval.py").write_text("# eval\n")
    (work / "scoring" / "targets.json").write_text(json.dumps({"acc": {"target": 0.9, "direction": "max"}}))
    checkpoints = CheckpointManager(work)
    baseline = checkpoints.create_checkpoint("baseline").sha
    history_root = work / "logs" / "experiment-autoresearch"
    write_autoresearch_state(
        work_dir=work, history_root=history_root, lineage_source_sha=baseline,
        current_best_sha=baseline, last_iteration=0,
    )

    plans = iter([0.9, 0.2])

    def comment_mode(idea, work_dir):
        value = next(plans)
        (work_dir / "src" / "train.py").write_text(f"v = {value}\n")
        _write_ckpt_score(ckpt, value)
        if value == 0.2:
            raise KeyboardInterrupt  # controller killed mid-attempt
        return {"success": True}

    controller = _controller(work, comment_mode, _worst_checkpoint_scorer, checkpoints)
    first = controller.run_iteration(1, baseline)
    assert first.accepted, first.reason
    with pytest.raises(KeyboardInterrupt):
        controller.run_iteration(2, first.child_sha)

    recovered = validate_continue_autoresearch_workspace(work, auto_restore=True)
    assert recovered == baseline
    # The weights on disk must match the recovered commit's recorded score (0.8).
    assert json.loads(ckpt.read_text())["score"] == 0.8


def _latest_epoch_scorer(scored):
    """Evaluator that scores the latest epoch checkpoint (highest epoch number)."""
    def scorer(work_dir):
        ckpts = sorted((work_dir / "results" / "ckpt").glob("epoch-*.pt"),
                       key=lambda p: int(p.stem.split("-")[1]))
        latest = ckpts[-1]
        value = json.loads(latest.read_text())["score"]
        scored.append((latest.name, value))
        _write_results(work_dir, value)
        return {"success": True, "return_code": 0}
    return scorer


def test_new_checkpoint_from_rejected_attempt_is_not_scored_next_time(tmp_path, monkeypatch):
    """epoch-1.pt scores 0.8; a rejected attempt adds epoch-2.pt (0.6).

    Before the fix epoch-2.pt stayed in the workspace, so the next attempt,
    which changed nothing, was scored on it (0.6) instead of the best (0.8).
    """
    from core.autoresearch import CheckpointManager

    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    work = _workspace(tmp_path / "ws")
    for rel in ["results/ckpt/agent_s0.pt", "results/nested/models/m.pt"]:
        (work / rel).unlink()
    _write_ckpt_score(work / "results" / "ckpt" / "epoch-1.pt", 0.8)
    _write_results(work, 0.8)
    checkpoints = CheckpointManager(work)
    parent = checkpoints.create_checkpoint("parent").sha

    plans = iter([
        lambda w: _write_ckpt_score(w / "results" / "ckpt" / "epoch-2.pt", 0.6),
        lambda w: None,  # the next attempt makes no changes
    ])

    def comment_mode(idea, work_dir):
        next(plans)(work_dir)
        return {"success": True}

    scored = []
    controller = _controller(work, comment_mode, _latest_epoch_scorer(scored), checkpoints)
    first = controller.run_iteration(1, parent)
    assert not first.accepted, first.reason
    assert not (work / "results" / "ckpt" / "epoch-2.pt").exists()
    moved = rejected_outputs_dir(work, parent) / first.attempt_dir.name / "files"
    assert json.loads((moved / "results" / "ckpt" / "epoch-2.pt").read_text())["score"] == 0.6

    controller.run_iteration(2, parent)
    assert scored == [("epoch-2.pt", 0.6), ("epoch-1.pt", 0.8)]


def test_continue_recover_moves_out_checkpoints_created_after_saved_best(tmp_path, monkeypatch):
    from core.autoresearch import (
        CheckpointManager,
        validate_continue_autoresearch_workspace,
        write_autoresearch_state,
    )

    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    work = _workspace(tmp_path / "ws")
    for rel in ["results/ckpt/agent_s0.pt", "results/nested/models/m.pt"]:
        (work / rel).unlink()
    _write_ckpt_score(work / "results" / "ckpt" / "epoch-1.pt", 0.8)
    _write_results(work, 0.8)
    (work / "scoring" / "interface.md").write_text("interface\n")
    (work / "scoring" / "eval.py").write_text("# eval\n")
    (work / "scoring" / "targets.json").write_text(json.dumps({"acc": {"target": 0.9, "direction": "max"}}))
    checkpoints = CheckpointManager(work)
    baseline = checkpoints.create_checkpoint("baseline").sha
    write_autoresearch_state(
        work_dir=work, history_root=work / "logs" / "experiment-autoresearch",
        lineage_source_sha=baseline, current_best_sha=baseline, last_iteration=0,
    )

    def comment_mode(idea, work_dir):
        _write_ckpt_score(work_dir / "results" / "ckpt" / "epoch-2.pt", 0.6)
        raise KeyboardInterrupt  # killed mid-attempt

    scored = []
    controller = _controller(work, comment_mode, _latest_epoch_scorer(scored), checkpoints)
    with pytest.raises(KeyboardInterrupt):
        controller.run_iteration(1, baseline)
    assert (work / "results" / "ckpt" / "epoch-2.pt").exists()

    from core.whiteboard import read_current_attempt_marker

    with pytest.raises(ValueError, match="--continue-recover"):
        validate_continue_autoresearch_workspace(work)
    assert read_current_attempt_marker(work)
    assert validate_continue_autoresearch_workspace(work, auto_restore=True) == baseline
    assert not read_current_attempt_marker(work)
    assert sorted(p.name for p in (work / "results" / "ckpt").iterdir()) == ["epoch-1.pt"]
    assert (rejected_outputs_dir(work, baseline) / "interrupted" / "files" / "results" / "ckpt"
            / "epoch-2.pt").is_file()

    # Recovery without an outstanding attempt leaves manual changes alone.
    _write_ckpt_score(work / "results/ckpt/epoch-1.pt", 0.95)
    _write_ckpt_score(work / "results/ckpt/epoch-3.pt", 0.99)
    validate_continue_autoresearch_workspace(work, auto_restore=True)
    assert json.loads((work / "results/ckpt/epoch-1.pt").read_text())["score"] == 0.95
    assert (work / "results/ckpt/epoch-3.pt").exists()


SHA = "a" * 40
WEIGHTS = "results/ckpt/agent_s0.pt"


def test_snapshot_root_must_be_separate_and_prune_only_owned_snapshots(tmp_path, monkeypatch):
    work = _workspace(tmp_path / "ws")
    monkeypatch.setenv("NEURICO_IGNORED_OUTPUT_SNAPSHOT_DIR", str(work / "backups"))
    with pytest.raises(SnapshotError, match="Unsafe snapshot"):
        ensure_ignored_outputs_snapshot(work, SHA)
    monkeypatch.setenv("NEURICO_IGNORED_OUTPUT_SNAPSHOT_DIR", str(tmp_path))
    root = snapshot_root(work)
    assert root != work.resolve()
    root.symlink_to(work, target_is_directory=True)
    with pytest.raises(SnapshotError):
        ensure_ignored_outputs_snapshot(work, SHA)
    root.unlink()
    ensure_ignored_outputs_snapshot(work, SHA)
    for name in ["unrelated", "b" * 40]:
        (root / name).mkdir()
        (root / name / "manifest.json").write_text("{}")
    ensure_ignored_outputs_snapshot(work, "c" * 40)
    assert (root / "unrelated").exists() and (root / ("b" * 40)).exists()
    assert not (root / SHA).exists()
    assert (work / ".git").is_dir() and (work / WEIGHTS).is_file()


def test_shared_storage_isolates_same_named_workspaces(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURICO_IGNORED_OUTPUT_SNAPSHOT_DIR", str(tmp_path / "shared"))
    a, b = (_workspace(tmp_path / name / "workspace") for name in ("A", "B"))
    (b / WEIGHTS).write_text("second model")
    for work in (a, b):
        ensure_ignored_outputs_snapshot(work, SHA)
        (work / WEIGHTS).write_text("candidate")
    assert snapshot_root(a) != snapshot_root(b)
    for work in (a, b):
        restore_ignored_outputs_snapshot(work, SHA)
    assert (a / WEIGHTS).read_text() == "parent weights"
    assert (b / WEIGHTS).read_text() == "second model"


@pytest.mark.parametrize("failure", ["git", "partial", "directory", "copy"])
def test_failed_capture_never_publishes_partial_snapshot(tmp_path, monkeypatch, failure):
    work = _workspace(tmp_path)
    (work / ".gitignore").write_text("*.pt\nresults/\nmodels/\n.venv/\n")

    def fail(*args, **kwargs):
        if failure == "partial":
            return subprocess.CompletedProcess([], 0, b"", b"warning: cannot read directory")
        if failure == "git":
            raise subprocess.CalledProcessError(1, ["git", "ls-files"])
        raise OSError("I/O failure")

    with monkeypatch.context() as patch:
        if failure in {"git", "partial"}:
            patch.setattr(subprocess, "run", fail)
        elif failure == "directory":
            patch.setattr(Path, "iterdir", fail)
        else:
            patch.setattr("core.ignored_outputs._copy_file", fail)
        with pytest.raises(SnapshotError):
            ensure_ignored_outputs_snapshot(work, SHA)
    assert not (snapshot_root(work) / SHA).exists()
    assert (work / WEIGHTS).read_text() == "parent weights"
    assert WEIGHTS in ensure_ignored_outputs_snapshot(work, SHA)["files"]


def test_links_are_preserved_without_following_destinations(tmp_path):
    work = _workspace(tmp_path / "ws")
    external = tmp_path / "shared"
    external.mkdir()
    (external / "model.pt").write_text("external")
    latest = work / "latest.pt"
    latest.symlink_to(WEIGHTS)
    (work / "missing.pt").symlink_to("missing")
    (work / "directory.pt").symlink_to(external, target_is_directory=True)
    empty = work / "empty"
    empty.mkdir()
    manifest = ensure_ignored_outputs_snapshot(work, SHA)
    assert "directory.pt/model.pt" not in manifest["files"]
    latest.unlink()
    latest.symlink_to(external / "model.pt")
    (work / "missing.pt").unlink()
    (empty / "added.pt").symlink_to(external / "model.pt")
    restore_ignored_outputs_snapshot(work, SHA, "attempt")
    assert os.readlink(latest) == WEIGHTS
    assert os.readlink(work / "missing.pt") == "missing"
    assert list(empty.iterdir()) == []
    assert (rejected_outputs_dir(work, SHA) / "attempt/files/empty/added.pt").is_symlink()
    assert (external / "model.pt").read_text() == "external"


def test_matching_size_and_mtime_do_not_mask_modified_weights(tmp_path):
    work = _workspace(tmp_path)
    target = work / WEIGHTS
    stamp = target.stat().st_mtime_ns
    ensure_ignored_outputs_snapshot(work, SHA)
    target.write_bytes(b"x" * target.stat().st_size)
    os.utime(target, ns=(stamp, stamp))
    restore_ignored_outputs_snapshot(work, SHA)
    assert target.read_text() == "parent weights"


@pytest.mark.parametrize("damage", ["missing", "truncated", "metadata", "old", "incomplete"])
def test_reuse_checks_snapshot_before_running(tmp_path, damage):
    work = _workspace(tmp_path)
    manifest = ensure_ignored_outputs_snapshot(work, SHA)
    snap = snapshot_root(work) / SHA
    if damage == "missing":
        (snap / "files" / WEIGHTS).unlink()
    elif damage == "truncated":
        (snap / "files" / WEIGHTS).write_bytes(b"")
    elif damage == "metadata":
        del manifest["files"][WEIGHTS]["sha256"]
    elif damage == "old":
        manifest["version"] = 2
    else:
        manifest["contents_saved"] = False
    (snap / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(SnapshotError):
        ensure_ignored_outputs_snapshot(work, SHA)


def test_corrupt_later_backup_leaves_all_live_outputs_untouched(tmp_path):
    work = _workspace(tmp_path)
    ensure_ignored_outputs_snapshot(work, SHA)
    backup = snapshot_root(work) / SHA / "files/results/nested/models/m.pt"
    backup.write_bytes(b"x" * backup.stat().st_size)
    (work / WEIGHTS).write_text("live model")
    (work / "new.pt").write_text("new")
    with pytest.raises(SnapshotError, match="Checksum"):
        restore_ignored_outputs_snapshot(work, SHA)
    assert (work / WEIGHTS).read_text() == "live model"
    assert (work / "new.pt").exists()


def test_failed_rollback_stops_loop_and_can_be_retried(tmp_path, monkeypatch):
    from core.autoresearch import (
        CheckpointManager,
        validate_continue_autoresearch_workspace,
        write_autoresearch_state,
    )
    from core.whiteboard import read_current_attempt_marker

    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    work = _workspace(tmp_path / "ws")
    _write_results(work, 0.8)
    (work / "scoring/interface.md").write_text("interface")
    (work / "scoring/eval.py").write_text("# eval")
    (work / "scoring/targets.json").write_text("{}")
    checkpoints = CheckpointManager(work)
    parent = checkpoints.create_checkpoint("parent").sha
    write_autoresearch_state(
        work_dir=work, history_root=work / "logs/experiment-autoresearch",
        lineage_source_sha=parent, current_best_sha=parent, last_iteration=0,
    )
    attempts = []

    def candidate(idea, work_dir):
        attempts.append(1)
        (work_dir / WEIGHTS).write_text("candidate")
        return {"success": True}

    def score(work_dir):
        _write_results(work_dir, 0.4)
        return {"success": True}

    replace = os.replace

    def unavailable(src, dst, **kwargs):
        if Path(dst) == work.resolve() / WEIGHTS:
            raise OSError("volume unavailable")
        return replace(src, dst, **kwargs)

    controller = _controller(work, candidate, score, checkpoints)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", unavailable)
        with pytest.raises(SnapshotError, match="volume unavailable"):
            controller.run(2)
        assert len(attempts) == 1
        assert (work / WEIGHTS).read_text() == "candidate"
        with pytest.raises(SnapshotError, match="volume unavailable"):
            validate_continue_autoresearch_workspace(work, auto_restore=True)
        assert read_current_attempt_marker(work)
    assert validate_continue_autoresearch_workspace(work, auto_restore=True) == parent
    assert (work / WEIGHTS).read_text() == "parent weights"
    assert not read_current_attempt_marker(work)


def test_redirected_parent_directory_stops_restore(tmp_path):
    work = _workspace(tmp_path / "ws")
    ensure_ignored_outputs_snapshot(work, SHA)
    directory = work / "results/ckpt"
    external = tmp_path / "shared"
    directory.rename(external)
    (external / "agent_s0.pt").write_text("shared data")
    directory.symlink_to(external, target_is_directory=True)
    with pytest.raises(SnapshotError, match="symlink"):
        restore_ignored_outputs_snapshot(work, SHA)
    assert (external / "agent_s0.pt").read_text() == "shared data"
