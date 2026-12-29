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
    assert controller.history.list_attempts(parent) == []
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
    (work / "scoring/eval.py").write_text("# eval")
    (work / "scoring/targets.json").write_text("{}")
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
    ensure_ignored_outputs_snapshot(work, "c" * 40, keep_ids=["a" * 40])
    (work / "results" / "ckpt" / "agent_s0.pt").write_text("interrupted attempt")
    restore_ignored_outputs_snapshot(work, "a" * 40)
    assert (work / "results" / "ckpt" / "agent_s0.pt").read_text() == "parent weights"
    # Once "a" is no longer the saved best, its snapshot is pruned.
    ensure_ignored_outputs_snapshot(work, "c" * 40, keep_ids=["c" * 40])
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
    (work / "scoring/eval.py").write_text("# eval")
    (work / "scoring/targets.json").write_text("{}")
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
    (work / "scoring/eval.py").write_text("# eval")
    (work / "scoring/targets.json").write_text("{}")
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
    generation, = snapshot_root(work).glob(f"{parent}.*")
    moved = generation / "rejected" / first.attempt_dir.name / "files"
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
    generation, = snapshot_root(work).glob(f"{baseline}.*")
    assert (generation / "rejected" / "interrupted" / "files" / "results" / "ckpt"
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


def _scored_workspace(tmp_path, monkeypatch, *, ignore_score=False):
    from core.autoresearch import CheckpointManager, write_autoresearch_state

    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    work = _workspace(tmp_path / "ws")
    if ignore_score:
        with (work / ".gitignore").open("a") as stream:
            stream.write("scoring/results.json\n")
    (work / WEIGHTS).write_text("0.8")
    _write_results(work, 0.8)
    (work / "scoring/interface.md").write_text("interface")
    (work / "scoring/eval.py").write_text("# eval")
    (work / "scoring/targets.json").write_text("{}")
    checkpoints = CheckpointManager(work)
    parent = checkpoints.create_checkpoint("baseline").sha
    write_autoresearch_state(
        work_dir=work, history_root=work / "logs/experiment-autoresearch",
        lineage_source_sha=parent, current_best_sha=parent, last_iteration=0,
    )
    return work, checkpoints, parent


def _scores_controller(work, checkpoints, scores):
    values = iter(scores)

    def candidate(idea, workspace):
        (workspace / WEIGHTS).write_text(str(next(values)))
        return {"success": True}

    def scorer(workspace):
        _write_results(workspace, float((workspace / WEIGHTS).read_text()))
        return {"success": True}

    return _controller(work, candidate, scorer, checkpoints)


def test_same_sha_acceptance_refreshes_rollback_baseline(tmp_path, monkeypatch):
    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch, ignore_score=True)
    result = _scores_controller(work, checkpoints, [0.9, 0.7, 0.6]).run(3)
    assert [r.accepted for r in result.iterations] == [True, False, False]
    assert all(r.child_sha == parent for r in result.iterations)
    assert (work / WEIGHTS).read_text() == "0.9"
    assert json.loads((work / "scoring/results.json").read_text())["properties"]["acc"]["value"] == 0.9
    # The two generations correspond to the initial and accepted baselines.
    copies = list(snapshot_root(work).glob(f"{parent}.*/files/{WEIGHTS}"))
    assert sorted(path.read_text() for path in copies) == ["0.8", "0.9"]


def test_new_session_captures_manual_changes(tmp_path, monkeypatch):
    from core.autoresearch import validate_continue_autoresearch_workspace

    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch)
    controller = _scores_controller(work, checkpoints, [0.7, 0.6])
    controller.run(1)
    (work / WEIGHTS).write_text("0.95")
    (work / "manual.pt").write_text("manual")
    assert validate_continue_autoresearch_workspace(work) == parent
    controller.run(1)
    assert (work / WEIGHTS).read_text() == "0.95"
    assert (work / "manual.pt").read_text() == "manual"


@pytest.mark.parametrize("after_save", [False, True])
@pytest.mark.parametrize("same_sha", [False, True])
def test_recovery_at_state_commit_boundary(tmp_path, monkeypatch, after_save, same_sha):
    from core import autoresearch as ar
    from core.whiteboard import read_current_attempt_marker

    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch, ignore_score=same_sha)

    board = ar.Whiteboard(work).load()
    cleared = board.add_tip("try a new optimizer", "design")
    pruned = board.add_tip("check the schedule", "insight")
    board.save()

    def run_loop(**kwargs):
        controller = _scores_controller(work, checkpoints, [0.9])
        controller.on_iteration_complete = kwargs["on_iteration_complete"]
        return controller.run(1)

    persist = ar.write_autoresearch_state

    def interrupted_save(**kwargs):
        attempt = read_current_attempt_marker(work)
        assert attempt.endswith("attempt_1")
        board.clear_tip(cleared.id, attempt=attempt)
        board.prune_tip(pruned.id, attempt=attempt, reason="obsolete")
        board.add_tip("new lesson", "insight")
        board.save()
        if after_save:
            persist(**kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(ar, "run_autoresearch_loop", run_loop)
    monkeypatch.setattr(ar, "write_autoresearch_state", interrupted_save)
    with pytest.raises(KeyboardInterrupt):
        ar.continue_from_current_best(
            idea={}, idea_id="demo", work_dir=work, templates_dir=tmp_path,
            provider="claude", full_permissions=False, scorer_timeout=60,
            iterations=1, autoresearch_history_dir=None, proposer_timeout=60, comment_timeout=60,
        )
    assert read_current_attempt_marker(work)
    assert (checkpoints.current_sha() == parent) == same_sha
    expected = "0.9" if after_save else "0.8"
    ar.validate_continue_autoresearch_workspace(work, auto_restore=True)
    assert (work / WEIGHTS).read_text() == expected
    assert not read_current_attempt_marker(work)
    recovered = ar.Whiteboard(work).load()
    assert recovered.find(cleared.id).status == ("cleared" if after_save else "active")
    assert recovered.find(pruned.id).status == ("pruned" if after_save else "active")
    assert recovered.tips[-1].content == "new lesson"
    history = work / "logs/experiment-autoresearch" / parent / "attempt_1"
    decision = json.loads((history / "decision.json").read_text())
    assert decision["accepted"] is after_save
    assert "pending_acceptance" not in decision
    assert str(json.loads((work / "scoring/results.json").read_text())["properties"]["acc"]["value"]) == expected


def test_text_marker_requires_explicit_legacy_confirmation(tmp_path, monkeypatch):
    from core.autoresearch import validate_continue_autoresearch_workspace as resume
    from core.whiteboard import read_current_attempt_marker, write_current_attempt_marker

    work, _, parent = _scored_workspace(tmp_path, monkeypatch)
    write_current_attempt_marker(work, f"{parent}/attempt_1")
    (work / "src/train.py").write_text("unfinished")
    with pytest.raises(ValueError, match="--acknowledge-legacy-outputs"):
        resume(work, auto_restore=True)
    assert read_current_attempt_marker(work)
    assert (work / "src/train.py").read_text() == "v = 1\n"
    assert resume(work, auto_restore=True, acknowledge_legacy_outputs=True) == parent
    assert not read_current_attempt_marker(work)


def test_acknowledgment_cannot_override_missing_modern_backup(tmp_path, monkeypatch):
    from core.autoresearch import validate_continue_autoresearch_workspace as resume
    from core.whiteboard import read_current_attempt_marker

    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch)
    controller = _scores_controller(work, checkpoints, [0.5])

    def interrupt(*_):
        raise KeyboardInterrupt

    controller.comment_mode = interrupt
    with pytest.raises(KeyboardInterrupt):
        controller.run(1)
    generation, = snapshot_root(work).glob(f"{parent}.*")
    generation.rename(tmp_path / "missing")
    with pytest.raises(SnapshotError):
        resume(work, auto_restore=True, acknowledge_legacy_outputs=True)
    assert read_current_attempt_marker(work)


def test_hard_stop_leaves_no_visible_restore_artifacts(tmp_path, monkeypatch):
    from core.autoresearch import validate_continue_autoresearch_workspace as resume

    work, _, parent = _scored_workspace(tmp_path, monkeypatch)
    monkeypatch.setenv("NEURICO_IGNORED_OUTPUT_SNAPSHOT_DIR", str(tmp_path / "backups"))
    ensure_ignored_outputs_snapshot(work, parent)
    before = sorted(work.rglob("*.pt"))
    script = """
import os, sys
from pathlib import Path
from core import ignored_outputs as io
def stop(*args):
    os._exit(71)
io.os.replace = stop
io.restore_ignored_outputs_snapshot(Path(sys.argv[1]), sys.argv[2])
"""
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    assert subprocess.run([sys.executable, "-c", script, str(work), parent], env=env).returncode == 71
    assert sorted(work.rglob("*.pt")) == before
    stage, = tmp_path.glob(".neurico_ignored_outputs/*/.restore-*")
    unrelated = stage.parent / ".restore-unrelated"
    unrelated.mkdir()
    resume(work, auto_restore=True)
    assert unrelated.is_dir() and not stage.exists()


def test_rollback_requires_manual_resolution_of_sharded_directory(tmp_path):
    work = _workspace(tmp_path / "ws")
    ensure_ignored_outputs_snapshot(work, SHA)
    model = work / WEIGHTS
    model.unlink()
    model.mkdir()
    (model / "shard.pt").write_text("shard")
    with pytest.raises(SnapshotError, match="non-empty directory") as error:
        restore_ignored_outputs_snapshot(work, SHA, "attempt")
    assert "outside the research workspace" in str(error.value)
    assert "Git-ignored" in str(error.value)
    saved = tmp_path / "backup.pt"
    model.rename(saved)
    restore_ignored_outputs_snapshot(work, SHA, "attempt")
    assert model.read_text() == "parent weights"
    ensure_ignored_outputs_snapshot(work, "b" * 40)
    assert (saved / "shard.pt").read_text() == "shard"


def test_rollback_replaces_empty_directory(tmp_path):
    work = _workspace(tmp_path)
    ensure_ignored_outputs_snapshot(work, SHA)
    model = work / WEIGHTS
    model.unlink()
    model.mkdir()
    restore_ignored_outputs_snapshot(work, SHA)
    assert model.read_text() == "parent weights"


def test_rollback_restores_directory_replaced_by_file(tmp_path):
    work = _workspace(tmp_path)
    model = work / "model.pt"
    model.mkdir()
    (model / "shard.pt").write_text("parent shard")
    ensure_ignored_outputs_snapshot(work, SHA)
    (model / "shard.pt").unlink()
    model.rmdir()
    model.write_text("single file")
    restore_ignored_outputs_snapshot(work, SHA, "attempt")
    assert (model / "shard.pt").read_text() == "parent shard"
    assert (rejected_outputs_dir(work, SHA) / "attempt/files/model.pt").read_text() == "single file"


@pytest.mark.parametrize("entry", ["keep.log", "manual.txt", ".venv"])
def test_rollback_refuses_to_archive_conflicting_protected_directory(tmp_path, entry):
    work = _workspace(tmp_path)
    with (work / ".gitignore").open("a") as stream:
        stream.write("results/\n")
    ensure_ignored_outputs_snapshot(work, SHA)
    model = work / WEIGHTS
    model.unlink()
    model.mkdir()
    (model / entry).write_text("keep")
    (model / "part.pt").write_text("candidate")
    with pytest.raises(SnapshotError, match="protected"):
        restore_ignored_outputs_snapshot(work, SHA)
    assert (model / entry).read_text() == "keep"
    assert (model / "part.pt").read_text() == "candidate"


def test_invalid_continuation_preserves_existing_snapshot(tmp_path, monkeypatch):
    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch, ignore_score=True)
    ensure_ignored_outputs_snapshot(work, parent)
    (work / "scoring/results.json").write_text("{}")
    with pytest.raises(ValueError, match="Invalid AutoResearch baseline"):
        _scores_controller(work, checkpoints, [0.5]).run(1)
    assert (snapshot_root(work) / parent / "files" / WEIGHTS).read_text() == "0.8"


def test_symlink_blocking_regular_file_is_preserved(tmp_path):
    work = _workspace(tmp_path / "ws")
    ensure_ignored_outputs_snapshot(work, SHA)
    target = work / WEIGHTS
    target.unlink()
    target.symlink_to(tmp_path / "other")
    with pytest.raises(SnapshotError, match="symlink"):
        restore_ignored_outputs_snapshot(work, SHA)
    assert target.is_symlink()


def test_snapshot_failure_does_not_publish_acceptance(tmp_path, monkeypatch):
    from core.autoresearch import validate_continue_autoresearch_workspace as resume

    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch)
    controller = _scores_controller(work, checkpoints, [0.9])

    def grow(_, workspace):
        (workspace / WEIGHTS).write_text("0.9")
        (workspace / "large.pt").write_bytes(b"x" * 100)
        return {"success": True}

    controller.comment_mode = grow
    monkeypatch.setenv("NEURICO_IGNORED_OUTPUT_SNAPSHOT_MAX_GB", "0.00000005")
    with pytest.raises(SnapshotError, match="exceeding"):
        controller.run(1)
    assert not controller.history.load_attempt_summaries(parent)[0]["decision"]["accepted"]
    assert resume(work, True) == parent
    decision = controller.history.load_attempt_summaries(parent)[0]["decision"]
    assert not decision["accepted"] and "Interrupted" in decision["reason"]
    assert (work / WEIGHTS).read_text() == "0.8"


@pytest.mark.parametrize("interrupt", [False, True])
def test_reset_remembers_new_ignore_rule_and_preserves_user_files(tmp_path, monkeypatch, interrupt):
    from core.autoresearch import validate_continue_autoresearch_workspace as resume

    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch)
    user = work / "existing.weights"
    output = work / "model.weights"
    seen = []

    def candidate(_, workspace):
        with (workspace / ".gitignore").open("a") as stream:
            stream.write("*.weights\n")
        output.write_text("0.55")
        return {"success": True}

    def score(workspace):
        seen.append(float((output if output.exists() else workspace / WEIGHTS).read_text()))
        _write_results(workspace, seen[-1])
        return {"success": True}

    controller = _controller(work, candidate, score, checkpoints)
    if interrupt:
        reset = checkpoints.restore_checkpoint

        def crash_after_reset(*args, **kwargs):
            reset(*args, **kwargs)
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(checkpoints, "restore_checkpoint", crash_after_reset)
            with pytest.raises(KeyboardInterrupt):
                controller.run_iteration(1, parent)
        assert output.exists()
        assert resume(work, True) == parent
    else:
        user.write_text("keep")
        assert not controller.run_iteration(1, parent).accepted
        assert user.read_text() == "keep"
    assert not output.exists()
    controller.comment_mode = lambda *_: {"success": True}
    controller.run_iteration(2, parent)
    assert seen == [0.55, 0.8]


@pytest.mark.parametrize("phase", ["capture", "worker", "state", "partial_state"])
def test_recover_after_process_exit(tmp_path, monkeypatch, phase):
    from core.autoresearch import validate_continue_autoresearch_workspace as resume

    work, _, parent = _scored_workspace(tmp_path, monkeypatch)
    project = Path(__file__).resolve().parents[1]
    script = """
import os, runpy, sys
from pathlib import Path
from core import autoresearch as ar, ignored_outputs as io
from core.whiteboard import read_current_attempt_details
helpers = runpy.run_path("tests/test_ignored_outputs.py")
work, parent, phase = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
controller = helpers["_scores_controller"](work, ar.CheckpointManager(work), [0.9])
if phase == "capture":
    copy = io._copy_file
    def stop(src, dst):
        copy(src, dst)
        os._exit(71)
    io._copy_file = stop
elif phase == "worker":
    def stop(_, workspace):
        (workspace / helpers["WEIGHTS"]).write_text("0.55")
        os._exit(72)
    controller.comment_mode = stop
else:
    controller.on_iteration_complete = lambda n, best: ar.write_autoresearch_state(
        work_dir=work, history_root=controller.history.history_root,
        current_best_sha=best, last_iteration=n, lineage_source_sha=parent,
        completed_attempt=read_current_attempt_details(work)["transaction"],
    )
    replace = os.replace
    def stop(src, dst, *args, **kwargs):
        if Path(dst) == ar.autoresearch_state_path(work):
            if phase == "partial_state":
                Path(src).write_bytes(b"{")
            os._exit(73)
        return replace(src, dst, *args, **kwargs)
    os.replace = stop
controller.run(1)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, work, parent, phase], cwd=project,
        env=dict(os.environ, PYTHONPATH=str(project / "src")),
    )
    assert result.returncode == {"capture": 71, "worker": 72, "state": 73, "partial_state": 73}[phase]
    if phase == "capture":
        stage, = snapshot_root(work).glob(".capture-*")
        unrelated = stage.parent / ".capture-unrelated"
        unrelated.mkdir()
        foreign = stage.parent / ".capture-foreign"
        foreign.mkdir()
        (foreign / ".owner").write_text(str(tmp_path))
        (stage.parent / ".capture-link").symlink_to(foreign)
    assert resume(work, True) == parent
    assert (work / WEIGHTS).read_text() == "0.8"
    assert (work / "scoring/eval.py").read_text() == "# eval"
    if phase == "capture":
        assert not stage.exists()
        assert unrelated.is_dir() and foreign.is_dir()
        assert (stage.parent / ".capture-link").is_symlink()


@pytest.mark.parametrize("damage", ["conflict", "tamper"])
def test_recovery_preserves_conflicting_or_invalid_evaluator(tmp_path, monkeypatch, damage):
    from core.autoresearch import validate_continue_autoresearch_workspace as resume
    from core.scoring_seal import seal_scoring_files
    from core.whiteboard import write_current_attempt_marker

    work, _, _ = _scored_workspace(tmp_path, monkeypatch)
    write_current_attempt_marker(work, "attempt_1")
    sealed = seal_scoring_files(work)
    changed = (work if damage == "conflict" else sealed) / "scoring/targets.json"
    changed.write_text("changed")
    with pytest.raises((ValueError, RuntimeError), match="Conflicting|payload changed"):
        resume(work, True)
    assert changed.read_text() == "changed"
    assert (sealed / "scoring/eval.py").read_text() == "# eval"
    assert not (work / "scoring/eval.py").exists()


def test_recovery_leaves_unrelated_state_temps(tmp_path, monkeypatch):
    from core.autoresearch import validate_continue_autoresearch_workspace as resume
    from core.whiteboard import read_current_attempt_details

    work, checkpoints, _ = _scored_workspace(tmp_path, monkeypatch)
    controller = _scores_controller(work, checkpoints, [0.9])

    def interrupt(*args):
        raise KeyboardInterrupt

    controller.on_iteration_complete = interrupt
    with pytest.raises(KeyboardInterrupt):
        controller.run(1)
    transaction = read_current_attempt_details(work)["transaction"]
    prefix = ".autoresearch_state.json.123."
    foreign = work / ".neurico" / (prefix + "a" * 32 + ".tmp")
    foreign.write_text(json.dumps({"completed_attempt": "another"}))
    unrelated = foreign.with_name(prefix + "manual.tmp")
    unrelated.write_text(json.dumps({"completed_attempt": transaction}))
    link = foreign.with_name(prefix + "b" * 32 + ".tmp")
    link.symlink_to(unrelated)
    with pytest.raises(ValueError, match="dirty workspace"):
        resume(work, True)
    assert foreign.is_file() and unrelated.is_file() and link.is_symlink()


def test_ignored_directory_matching_log_pattern_keeps_checkpoint(tmp_path):
    work = _workspace(tmp_path)
    folder = work / "results/train.log"
    folder.mkdir()
    model = folder / "best.pt"
    model.write_text("accepted")
    (folder / "metrics.log").write_text("log")
    manifest = ensure_ignored_outputs_snapshot(work, SHA)
    assert "results/train.log/best.pt" in manifest["files"]
    assert "results/train.log/metrics.log" not in manifest["files"]
    model.write_text("rejected")
    (folder / "new.pt").touch()
    restore_ignored_outputs_snapshot(work, SHA)
    assert model.read_text() == "accepted"
    assert not (folder / "new.pt").exists()


@pytest.mark.parametrize("stop_at", [1, 3])
def test_ignored_custom_history_survives_accept_reject_and_recovery(tmp_path, monkeypatch, stop_at):
    from core import autoresearch as ar
    from core.whiteboard import read_current_attempt_details

    work, checkpoints, _ = _scored_workspace(tmp_path, monkeypatch)
    with (work / ".git/info/exclude").open("a") as stream:
        stream.write("history/\n")
    parent = checkpoints.current_sha()
    history = work / "history"
    controller = _scores_controller(work, checkpoints, [0.9, 0.5, 0.95])
    controller.history = ar.AttemptHistoryManager(history, "demo", work_dir=work)

    def persist(n, best):
        if n == stop_at:
            raise KeyboardInterrupt
        ar.write_autoresearch_state(
            work_dir=work, history_root=history, current_best_sha=best,
            lineage_source_sha=parent, last_iteration=n,
            completed_attempt=read_current_attempt_details(work)["transaction"],
        )

    controller.on_iteration_complete = persist
    with pytest.raises(KeyboardInterrupt):
        controller.run(3)
    best = ar.validate_continue_autoresearch_workspace(work, auto_restore=True)
    if stop_at == 1:
        assert best == parent
        interrupted, = controller.history.load_attempt_summaries(parent)
        assert "Interrupted" in interrupted["decision"]["reason"]
        return
    assert (work / WEIGHTS).read_text() == "0.9"
    accepted, = controller.history.load_attempt_summaries(parent)
    rejected, interrupted = controller.history.load_attempt_summaries(best)
    assert accepted["decision"]["accepted"] is True
    assert rejected["decision"]["accepted"] is False
    assert "Interrupted" in interrupted["decision"]["reason"]
    assert all(item["proposal"] == "proposal" for item in [accepted, rejected, interrupted])


@pytest.mark.parametrize("damage", [None, "changed", "missing"])
def test_recovery_retries_partial_unseal(tmp_path, monkeypatch, damage):
    import shutil
    from core.autoresearch import validate_continue_autoresearch_workspace as resume
    from core.scoring_seal import SEALED_MANIFEST_NAME, seal_scoring_files
    from core.whiteboard import write_current_attempt_marker

    work, _, parent = _scored_workspace(tmp_path, monkeypatch)
    write_current_attempt_marker(work, "attempt_1")
    sealed = seal_scoring_files(work)
    move = shutil.move

    def fail_second_move(src, dst, *args, **kwargs):
        if Path(dst).name == "targets.json":
            raise OSError("temporary failure")
        return move(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "move", fail_second_move)
        with pytest.raises(ValueError, match="targets.json"):
            resume(work, True, acknowledge_legacy_outputs=True)
    evaluator = work / "scoring/eval.py"
    assert evaluator.read_text() == "# eval"
    assert (sealed / SEALED_MANIFEST_NAME).exists()
    if damage:
        if damage == "changed":
            evaluator.write_text("different")
        else:
            evaluator.unlink()
        with pytest.raises(ValueError, match="payload changed|Missing evaluator"):
            resume(work, True, acknowledge_legacy_outputs=True)
        assert (sealed / "scoring/targets.json").exists()
        evaluator.write_text("# eval")
    assert resume(work, True, acknowledge_legacy_outputs=True) == parent
    assert (work / "scoring/targets.json").read_text() == "{}"
    assert not sealed.exists()


@pytest.mark.parametrize("github", [False, True])
@pytest.mark.parametrize("autoresearch", [False, True])
def test_fresh_run_refuses_unfinished_workspace_before_setup(tmp_path, github, autoresearch):
    from unittest.mock import Mock, patch
    from core.runner import ResearchRunner
    from core.whiteboard import write_current_attempt_marker

    write_current_attempt_marker(tmp_path, "attempt_1")
    runner = ResearchRunner.__new__(ResearchRunner)
    runner.idea_manager = Mock()
    runner.idea_manager.get_idea.return_value = {
        "idea": {"metadata": {"local_workspace": str(tmp_path)}}
    }
    runner.use_github = github
    runner.github_manager = Mock()
    runner.github_manager.get_workspace_path.return_value = tmp_path
    with patch("core.runner.configure_workspace_mode") as setup:
        with pytest.raises(ValueError, match="--continue-autoresearch --continue-recover"):
            runner.run_research("demo", autoresearch=autoresearch, paper_style="test")
    runner.github_manager.pull_latest.assert_not_called()
    setup.assert_not_called()


def test_fresh_initialization_preserves_pending_rollback(tmp_path, monkeypatch):
    from unittest.mock import patch
    from core import autoresearch as ar

    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch)
    controller = _scores_controller(work, checkpoints, [0.9])

    def interrupt(*args):
        raise KeyboardInterrupt

    controller.on_iteration_complete = interrupt
    with pytest.raises(KeyboardInterrupt):
        controller.run(1)
    state = ar.autoresearch_state_path(work).read_bytes()
    with patch("core.pipeline_orchestrator.ResearchPipelineOrchestrator") as pipeline:
        with pytest.raises(ValueError, match="--continue-autoresearch --continue-recover"):
            ar.construct_fresh_initial_node(
                idea={}, work_dir=work, templates_dir=tmp_path, provider="claude",
                pause_after_resources=False, skip_resource_finder=True,
                resource_finder_timeout=60, experiment_runner_timeout=60,
                full_permissions=False, use_scribe=False, rule_maker_timeout=60,
                scorer_timeout=60, manifest_trimmer_timeout=60, autoresearch_history_dir=None,
            )
        pipeline.assert_not_called()
    assert ar.autoresearch_state_path(work).read_bytes() == state
    assert ar.validate_continue_autoresearch_workspace(work, auto_restore=True) == parent
    assert (work / WEIGHTS).read_text() == "0.8"


@pytest.mark.parametrize("failure", ["rename", "delete"])
def test_evaluator_cleanup_is_retryable(tmp_path, monkeypatch, failure):
    import shutil
    from core import scoring_seal as seal
    from core.autoresearch import validate_continue_autoresearch_workspace as resume
    from core.whiteboard import write_current_attempt_marker

    work, _, parent = _scored_workspace(tmp_path, monkeypatch)
    write_current_attempt_marker(work, "attempt_1")
    sealed = seal.seal_scoring_files(work)
    manifest = sealed / seal.SEALED_MANIFEST_NAME
    original = manifest.read_bytes()
    rename = Path.rename
    remove = shutil.rmtree
    retired = []

    def fail_rename(path, target):
        if path == sealed:
            raise OSError("temporary rename error")
        return rename(path, target)

    def fail_delete(path, *args, **kwargs):
        if Path(path).parent == sealed.parent:
            assert not sealed.exists()
            assert (Path(path) / seal.SEALED_MANIFEST_NAME).read_bytes() == original
            retired.append(Path(path))
            raise OSError("temporary removal error")
        return remove(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if failure == "rename":
            patch.setattr(Path, "rename", fail_rename)
            with pytest.raises(ValueError, match="Could not fully restore"):
                resume(work, True, acknowledge_legacy_outputs=True)
            assert manifest.read_bytes() == original
        else:
            patch.setattr(shutil, "rmtree", fail_delete)
            assert resume(work, True, acknowledge_legacy_outputs=True) == parent
            assert len(retired) == 1 and retired[0].exists()

    if failure == "rename":
        assert resume(work, True, acknowledge_legacy_outputs=True) == parent
    else:
        unrelated = sealed.parent / f".{sealed.name}.staging-other"
        unrelated.mkdir()
        seal.recover_sealed_evaluator(work)
        assert unrelated.exists() and not retired[0].exists()
    assert not sealed.exists()
    assert (work / "scoring/eval.py").read_text() == "# eval"
    assert (work / "scoring/targets.json").read_text() == "{}"


@pytest.mark.parametrize("interrupt", [False, True])
def test_worker_cleaning_logs_preserves_attempt_transaction(tmp_path, monkeypatch, interrupt):
    import shutil
    from core import autoresearch as ar
    from core.whiteboard import ATTEMPT_STATE_PATH, read_current_attempt_details

    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch)
    controller = _scores_controller(work, checkpoints, [0.9])
    candidate = controller.comment_mode

    def clean_logs(idea, workspace):
        shutil.rmtree(workspace / "logs")
        assert (workspace / ATTEMPT_STATE_PATH).is_file()
        assert read_current_attempt_details(workspace)["rollback_snapshot"].startswith(parent)
        result = candidate(idea, workspace)
        if interrupt:
            raise KeyboardInterrupt
        return result

    def loop(**kwargs):
        controller.on_iteration_complete = kwargs["on_iteration_complete"]
        return controller.run(kwargs["iterations"])

    controller.comment_mode = clean_logs
    monkeypatch.setattr(ar, "run_autoresearch_loop", loop)

    def run():
        return ar.continue_from_current_best(
            idea=controller.idea, idea_id="demo", work_dir=work, templates_dir=tmp_path,
            provider="test", full_permissions=False, scorer_timeout=5, iterations=1,
            autoresearch_history_dir=None, proposer_timeout=5, comment_timeout=5,
        )

    if interrupt:
        with pytest.raises(KeyboardInterrupt):
            run()
        with pytest.raises(ValueError, match="--continue-recover"):
            controller.run(1)
        assert ar.validate_continue_autoresearch_workspace(work, True) == parent
        assert (work / WEIGHTS).read_text() == "0.8"
    else:
        assert run()["success"]
        best = ar.validate_continue_autoresearch_workspace(work)
        assert best != parent
        assert (work / WEIGHTS).read_text() == "0.9"
        assert ATTEMPT_STATE_PATH not in checkpoints.repo.git.ls_files().splitlines()
    assert not read_current_attempt_details(work)


def test_pre_upgrade_json_marker_recovers_from_logs(tmp_path, monkeypatch):
    from core import autoresearch as ar
    from core.whiteboard import ATTEMPT_STATE_PATH, LEGACY_ATTEMPT_PATH

    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch)
    controller = _scores_controller(work, checkpoints, [0.4])

    def stop(workspace):
        raise KeyboardInterrupt

    controller.scorer = stop
    with pytest.raises(KeyboardInterrupt):
        controller.run(1)
    (work / ATTEMPT_STATE_PATH).rename(work / LEGACY_ATTEMPT_PATH)
    with pytest.raises(ValueError, match="--continue-recover"):
        ar.require_no_unfinished_attempt(work)
    assert ar.validate_continue_autoresearch_workspace(work, True) == parent
    assert (work / WEIGHTS).read_text() == "0.8"
    assert not (work / LEGACY_ATTEMPT_PATH).exists()


@pytest.mark.parametrize(
    "filename,interrupt", [("eval.py", False), ("targets.json", False), ("targets.json", True)]
)
def test_failed_worker_unseal_stops_before_scoring_and_recovers(
    tmp_path, monkeypatch, filename, interrupt
):
    import shutil
    from unittest.mock import Mock
    from core import autoresearch as ar
    from core.scoring_seal import sealed_dir_for
    from core.whiteboard import read_current_attempt_details

    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch)
    controller = _scores_controller(work, checkpoints, [0.4])
    controller.scorer = Mock()
    controller.on_iteration_complete = Mock()
    move = shutil.move
    target = work / "scoring" / filename
    if interrupt:
        def stop(idea, workspace):
            (workspace / WEIGHTS).write_text("0.4")
            raise KeyboardInterrupt

        controller.comment_mode = stop

    def unavailable(src, dst, *args, **kwargs):
        if Path(dst) == target:
            raise PermissionError("temporary storage failure")
        return move(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "move", unavailable)
        expected = pytest.raises(KeyboardInterrupt) if interrupt else pytest.raises(
            RuntimeError, match="--continue-recover"
        )
        with expected:
            controller.run(1)
    controller.scorer.assert_not_called()
    controller.on_iteration_complete.assert_not_called()
    assert read_current_attempt_details(work)["transaction"]
    assert (sealed_dir_for(work) / "scoring" / filename).is_file()
    assert ar.validate_continue_autoresearch_workspace(work, True) == parent
    assert (work / "scoring/eval.py").read_text() == "# eval"
    assert (work / "scoring/targets.json").read_text() == "{}"
    assert (work / WEIGHTS).read_text() == "0.8"
    assert not read_current_attempt_details(work)
    assert not sealed_dir_for(work).exists()


def test_backup_retry_starts_with_first_proposal_and_empty_history(tmp_path, monkeypatch):
    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch)
    controller = _scores_controller(work, checkpoints, [0.4])
    seen = []

    def proposal(idea, workspace, sha, attempt, history):
        seen.append((attempt.name, history))
        return "first proposal"

    controller.proposal_generator = proposal
    with monkeypatch.context() as patch:
        patch.setenv("NEURICO_IGNORED_OUTPUT_SNAPSHOT_MAX_GB", "0.000000001")
        with pytest.raises(SnapshotError, match="exceeding"):
            controller.run(1)
    assert not seen
    assert controller.history.list_attempts(parent) == []
    assert controller.run(1).success
    assert seen == [("attempt_1", [])]


@pytest.mark.parametrize("github", [False, True])
@pytest.mark.parametrize("mode", ["recover", "refuse", "cancel_failed", "changed_function"])
def test_legacy_runner_checks_attempt_before_workspace_setup(tmp_path, monkeypatch, github, mode):
    from unittest.mock import Mock
    from core import autoresearch as ar
    from core.runner import ResearchRunner
    from core.whiteboard import read_current_attempt_details

    work, checkpoints, _ = _scored_workspace(tmp_path, monkeypatch)
    staged = work / "code/local/metric.py"
    staged.parent.mkdir(parents=True)
    staged.write_text("accepted")
    source = tmp_path / "metric.py"
    source.write_text("accepted")
    parent = checkpoints.create_checkpoint("scored function").sha
    controller = _scores_controller(work, checkpoints, [])
    ar.write_autoresearch_state(
        work_dir=work, history_root=controller.history.history_root,
        current_best_sha=parent, lineage_source_sha=parent, last_iteration=0,
    )

    def interrupt(_, workspace):
        (workspace / WEIGHTS).write_text("candidate")
        if mode == "refuse":
            source.write_text("host update")
        else:
            staged.unlink()
            (workspace / "artifacts").write_text("candidate file")
            checkpoints.create_checkpoint("interrupted candidate")
        raise KeyboardInterrupt

    controller.comment_mode = interrupt
    with pytest.raises(KeyboardInterrupt):
        controller.run(1)

    if mode == "changed_function":
        source.write_text("host update")
        loop = Mock()
        monkeypatch.setattr(ar, "run_autoresearch_loop", loop)
    events = []

    def cancel(idea, workspace):
        events.append(("cancel", (workspace / WEIGHTS).read_text()))
        if mode == "cancel_failed":
            raise RuntimeError("job still active")

    monkeypatch.setattr("core.dsi_slurm_remote.cancel_stale_dsi_slurm_jobs", cancel)
    runner = ResearchRunner.__new__(ResearchRunner)
    runner.idea_manager = Mock()
    runner.idea_manager.get_idea.return_value = {"idea": {
        "metadata": {"local_workspace": str(work)},
        "local_resources": {"functions": [{"path": str(source)}]},
    }}
    runner.project_root = Path(__file__).resolve().parents[1]
    runner.runs_dir = tmp_path
    runner.use_github = github
    runner.github_manager = Mock()
    runner.github_manager.get_workspace_path.return_value = work
    runner._publish_hf_dataset = Mock(return_value=None)
    result = runner.run_research(
        "demo", continue_autoresearch=True, continue_recover=mode != "refuse",
        autoresearch_iterations=2 if mode == "changed_function" else 0,
        paper_style="test", write_paper=False,
    )
    if mode == "changed_function":
        assert not result["success"]
        assert "start a new run" in result["error"]
        assert "code/local/metric.py" in result["error"]
        assert staged.read_text() == "accepted"
        assert source.read_text() == "host update"
        assert (work / WEIGHTS).read_text() == "0.8"
        assert not read_current_attempt_details(work)
        assert ar.validate_continue_autoresearch_workspace(work) == parent
        loop.assert_not_called()
        runner.github_manager.commit_and_push.assert_not_called()
        runner._publish_hf_dataset.assert_not_called()
    elif mode == "recover":
        assert result["success"]
        assert events == [("cancel", "candidate")]
        runner.github_manager.pull_latest.assert_not_called()
        assert (work / "artifacts").is_dir()
        assert staged.read_text() == "accepted"
        assert (work / WEIGHTS).read_text() == "0.8"
        assert not read_current_attempt_details(work)
        assert ar.validate_continue_autoresearch_workspace(work) == parent
    else:
        assert not result["success"]
        if mode == "refuse":
            assert "--continue-recover" in result["error"]
            assert staged.read_text() == "accepted"
            assert events == []
        else:
            assert "job still active" in result["error"]
            assert events == [("cancel", "candidate")]
        assert read_current_attempt_details(work)
        assert (work / WEIGHTS).read_text() == "candidate"
        runner.github_manager.pull_latest.assert_not_called()
        runner.github_manager.commit_and_push.assert_not_called()
        runner._publish_hf_dataset.assert_not_called()


@pytest.mark.parametrize("damage", ["", "attempt_1", "null", "[]", "{", "{}", "invalid_id"])
def test_modern_marker_corruption_never_uses_legacy_recovery(tmp_path, monkeypatch, damage):
    from core.autoresearch import validate_continue_autoresearch_workspace as resume
    from core.whiteboard import ATTEMPT_STATE_PATH

    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch)
    controller = _scores_controller(work, checkpoints, [0.4])

    def interrupt(_):
        raise KeyboardInterrupt

    controller.scorer = interrupt
    with pytest.raises(KeyboardInterrupt):
        controller.run(1)
    marker = work / ATTEMPT_STATE_PATH
    original = marker.read_text()
    backup = snapshot_root(work) / json.loads(original)["rollback_snapshot"] / "files" / WEIGHTS
    if damage == "invalid_id":
        damage = json.dumps({**json.loads(original), "transaction": "invalid"})
    marker.write_text(damage)
    for acknowledge in (False, True):
        with pytest.raises(ValueError, match="Invalid AutoResearch attempt marker"):
            resume(work, True, acknowledge_legacy_outputs=acknowledge)
        assert marker.read_text() == damage
        assert backup.read_text() == "0.8"
        assert (work / WEIGHTS).read_text() == "0.4"
    marker.write_text(original)
    assert resume(work, True) == parent
    assert (work / WEIGHTS).read_text() == "0.8"


@pytest.mark.parametrize("change", ["README.md", WEIGHTS, "new_function", "push", "rejected"])
def test_recovery_preserves_checkpoint_and_reports_publication(tmp_path, monkeypatch, change):
    from unittest.mock import Mock
    from git import Repo
    from core import autoresearch as ar
    from core.github_manager import GitHubManager
    from core.runner import ResearchRunner
    from core.whiteboard import read_current_attempt_details

    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch)
    remote = Repo.init(tmp_path / "origin.git", bare=True)
    repo = checkpoints.repo
    repo.create_remote("origin", str(remote.git_dir))
    repo.git.push("origin", "HEAD:main")

    def interrupt(_, workspace):
        (workspace / WEIGHTS).write_text("candidate")
        raise KeyboardInterrupt

    controller = _controller(work, interrupt, None, checkpoints)
    with pytest.raises(KeyboardInterrupt):
        controller.run(1)

    idea = {"idea": {"metadata": {"github_repo_name": work.name}}}
    if change == "new_function":
        source = tmp_path / "new_metric.py"
        source.write_text("new local function")
        idea["idea"]["local_resources"] = {"functions": [{"path": str(source)}]}
    elif change != "push":
        other = Repo.clone_from(str(remote.git_dir), tmp_path / "other", branch="main")
        path = Path(other.working_tree_dir) / change
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("remote update")
        other.git.add("-f", change)
        other.index.commit("remote update")
        other.git.push("origin", "main")
    remote_sha = remote.commit("main").hexsha

    runner = ResearchRunner.__new__(ResearchRunner)
    runner.idea_manager = Mock()
    runner.idea_manager.get_idea.return_value = idea
    runner.project_root = Path(__file__).resolve().parents[1]
    runner.runs_dir = tmp_path
    runner.use_github = True
    runner.github_manager = GitHubManager.__new__(GitHubManager)
    runner.github_manager.workspace_dir = tmp_path
    runner.github_manager.token = "unused"
    runner._publish_hf_dataset = Mock(return_value=None)

    run_iteration = change in {"push", "rejected"}
    if run_iteration:
        def loop(**kwargs):
            controller = _scores_controller(work, checkpoints, [0.9])
            controller.on_iteration_complete = kwargs["on_iteration_complete"]
            return controller.run(kwargs["iterations"])

        monkeypatch.setattr(ar, "run_autoresearch_loop", loop)

    result = runner.run_research(
        "demo", continue_autoresearch=True, continue_recover=True,
        autoresearch_iterations=int(run_iteration), paper_style="test", write_paper=False,
    )
    assert not read_current_attempt_details(work)
    if run_iteration:
        best = ar.validate_continue_autoresearch_workspace(work)
        assert best != parent
        assert (work / WEIGHTS).read_text() == "0.9"
        assert result["success"]
        runner.idea_manager.update_status.assert_called_with("demo", "completed")
        publication = result["github_publication"]
        if change == "rejected":
            assert publication["status"] == "failed"
            assert publication["message"]
            assert remote.commit("main").hexsha == remote_sha
        else:
            assert publication["status"] == "succeeded"
            assert publication["commit_sha"] == remote.commit("main").hexsha
            assert repo.is_ancestor(repo.commit(best), remote.commit("main"))
        return
    assert repo.head.commit.hexsha == parent
    assert (work / WEIGHTS).read_text() == "0.8"
    assert remote.commit("main").hexsha == remote_sha
    if change == "new_function":
        assert not (work / "code/local/new_metric.py").exists()
        assert "staged function missing" in result["error"]
        assert not result["success"]
        runner._publish_hf_dataset.assert_not_called()
    else:
        assert result["success"]
        runner._publish_hf_dataset.assert_called_once()


def _legacy_runner(work):
    from unittest.mock import Mock
    from core.runner import ResearchRunner

    runner = ResearchRunner.__new__(ResearchRunner)
    runner.idea_manager = Mock()
    runner.idea_manager.get_idea.return_value = {"idea": {"metadata": {
        "local_workspace": str(work), "github_repo_name": "original",
    }}}
    runner.project_root = Path(__file__).resolve().parents[1]
    runner.runs_dir = work.parent
    runner.use_github = True
    runner.github_manager = Mock()
    runner.github_manager.get_workspace_path.return_value = work
    runner._publish_hf_dataset = Mock(return_value=None)
    return runner


def _continue(runner, *, iterations=0, recover=True, history=None):
    return runner.run_research(
        "demo", continue_autoresearch=True, continue_recover=recover,
        autoresearch_iterations=iterations, autoresearch_history_dir=history,
        paper_style="test", write_paper=False,
    )


@pytest.mark.parametrize("github", [True, False])
@pytest.mark.parametrize("recover", [True, False])
def test_missing_workspace_never_initializes_a_project(tmp_path, github, recover):
    missing = tmp_path / "missing"
    runner = _legacy_runner(missing)
    runner.use_github = github
    runner.github_manager.get_workspace_path.return_value = None
    result = _continue(runner, recover=recover)
    assert not result["success"] and "existing workspace" in result["error"]
    assert not missing.exists() and not (tmp_path / "demo").exists()
    runner.idea_manager.get_idea_path.assert_not_called()
    runner.github_manager.create_research_repo.assert_not_called()
    runner.github_manager.clone_repo.assert_not_called()
    runner.github_manager.commit_and_push.assert_not_called()
    runner._publish_hf_dataset.assert_not_called()


def test_empty_workspace_does_not_create_git_repository(tmp_path):
    runner = _legacy_runner(tmp_path)
    runner.use_github = False
    assert not _continue(runner)["success"]
    assert not (tmp_path / ".git").exists()


def test_legacy_history_locations(tmp_path):
    from core.autoresearch import legacy_history_root

    work = tmp_path / "ws"
    work.mkdir()
    external = tmp_path / "history"
    default = work / "logs/experiment-autoresearch"
    assert legacy_history_root(work, None, continuing=False) == default
    assert legacy_history_root(work, default, continuing=False) == default
    assert legacy_history_root(work, external, continuing=False) == external
    alias = tmp_path / "link"
    alias.symlink_to(work, target_is_directory=True)
    for invalid in (work, work / "history", alias / "history"):
        with pytest.raises(ValueError, match="outside the workspace"):
            legacy_history_root(work, invalid, continuing=False)


@pytest.mark.parametrize("recover", [True, False])
def test_continuation_keeps_saved_external_history(tmp_path, monkeypatch, recover):
    from core import autoresearch as ar

    work, _, parent = _scored_workspace(tmp_path, monkeypatch)
    history = tmp_path / "external"
    monkeypatch.chdir(tmp_path)
    ar.write_autoresearch_state(
        work_dir=work, history_root=Path("external"), lineage_source_sha=parent,
        current_best_sha=parent, last_iteration=0,
    )
    assert ar.read_autoresearch_state(work)["history_root"] == str(history)
    runner = _legacy_runner(work)
    result = _continue(runner, recover=recover, history=tmp_path / "other")
    assert not result["success"] and "Cannot change" in result["error"]
    runner.github_manager.pull_latest.assert_not_called()
    runner.github_manager.commit_and_push.assert_not_called()
    runner._publish_hf_dataset.assert_not_called()
    assert not (tmp_path / "other").exists()
    runner.use_github = False
    assert _continue(runner, history=Path("external"))["success"]
    assert _continue(runner)["success"]
    history.rename(tmp_path / "moved")
    result = _continue(runner, recover=recover)
    assert not result["success"] and "missing" in result["error"]
    assert not history.exists()


@pytest.mark.parametrize("iterations", [0, 2])
@pytest.mark.parametrize("damage", ["targets", "malformed", "invalid"])
def test_continuation_requires_complete_scoring_baseline(tmp_path, monkeypatch, damage, iterations):
    from unittest.mock import Mock

    work, _, _ = _scored_workspace(tmp_path, monkeypatch, ignore_score=True)
    if damage == "targets":
        (work / "scoring/targets.json").unlink()
    else:
        (work / "scoring/results.json").write_text("{" if damage == "malformed" else "{}")
    runner = _legacy_runner(work)
    loop = Mock()
    monkeypatch.setattr("core.autoresearch.run_autoresearch_loop", loop)
    result = _continue(runner, iterations=iterations)
    assert not result["success"]
    assert ("targets.json" if damage == "targets" else "Invalid AutoResearch baseline") in result["error"]
    loop.assert_not_called()
    runner.github_manager.commit_and_push.assert_not_called()
    runner._publish_hf_dataset.assert_not_called()
    runner.idea_manager.update_status.assert_called_with("demo", "in_progress")


def test_legacy_seal_failure_is_terminal_and_recoverable(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from core import autoresearch as ar
    from core.whiteboard import read_current_attempt_details

    work, _, parent = _scored_workspace(tmp_path, monkeypatch)
    runner = _legacy_runner(work)
    failure = Mock(side_effect=OSError("no space"))
    proposer = Mock()
    with monkeypatch.context() as patch:
        patch.setattr("core.scoring_seal._write_manifest", failure)
        patch.setattr("agents.autoresearch_proposer.run_autoresearch_proposer", proposer)
        result = _continue(runner, iterations=2)
    assert not result["success"]
    failure.assert_called_once()
    proposer.assert_not_called()
    runner.github_manager.commit_and_push.assert_not_called()
    runner._publish_hf_dataset.assert_not_called()
    runner.idea_manager.update_status.assert_called_with("demo", "in_progress")
    marker = read_current_attempt_details(work)
    assert (snapshot_root(work) / marker["rollback_snapshot"]).is_dir()
    assert ar.read_autoresearch_state(work)["last_iteration"] == 0
    assert ar.validate_continue_autoresearch_workspace(work, auto_restore=True) == parent
    assert not read_current_attempt_details(work)
    assert (work / WEIGHTS).read_text() == "0.8"


@pytest.mark.parametrize("recover", [False, True])
def test_recorded_repository_prevents_legacy_workspace_fallback(tmp_path, monkeypatch, recover):
    from unittest.mock import Mock
    from core.github_manager import GitHubManager

    # The old idea-ID folder is a valid scored workspace with unsaved edits.
    work, _, parent = _scored_workspace(tmp_path, monkeypatch)
    edited = work / "src/train.py"
    edited.write_text("local edits")
    runner = _legacy_runner(work)
    manager = runner.github_manager = GitHubManager.__new__(GitHubManager)
    manager.workspace_dir = tmp_path
    manager.pull_latest = Mock()
    manager.commit_and_push = Mock(return_value=False)
    metadata = runner.idea_manager.get_idea.return_value["idea"]["metadata"]
    metadata.pop("local_workspace")
    assert manager.get_workspace_path(work.name, metadata["github_repo_name"]) == work

    def resume():
        return runner.run_research(
            work.name, continue_autoresearch=True, continue_recover=recover,
            autoresearch_iterations=0, paper_style="test", write_paper=False,
        )

    result = resume()
    assert not result["success"] and result["work_dir"] is None
    assert edited.read_text() == "local edits"
    manager.pull_latest.assert_not_called()
    manager.commit_and_push.assert_not_called()
    runner._publish_hf_dataset.assert_not_called()

    # Older ideas without a recorded repository name still resolve by idea ID.
    metadata.pop("github_repo_name")
    edited.write_text("v = 1\n")
    runner._copy_workspace_resources = Mock()
    result = resume()
    assert result["success"] and result["autoresearch"]["current_best_sha"] == parent


@pytest.mark.parametrize("failure", ["nonzero", "exception", "missing_status"])
def test_failed_scorer_cannot_promote_partial_results(tmp_path, monkeypatch, failure):
    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch)
    controller = _scores_controller(work, checkpoints, [0.95, 0.9])
    candidate = controller.comment_mode
    seen = []

    def worker(idea, workspace):
        seen.append((workspace / WEIGHTS).read_text())
        return candidate(idea, workspace)

    def scorer(workspace):
        _write_results(workspace, float((workspace / WEIGHTS).read_text()))
        if len(seen) == 2:
            return {"success": True}
        if failure == "exception":
            raise RuntimeError("evaluation interrupted")
        if failure == "missing_status":
            return {}
        return {"success": False, "return_code": 1, "error": "evaluation failed"}

    controller.comment_mode = worker
    controller.scorer = scorer
    first, second = controller.run(2).iterations
    assert not first.accepted
    assert not first.candidate_summary.valid
    assert seen == ["0.8", "0.8"]
    assert second.parent_sha == parent and second.accepted
    assert (work / WEIGHTS).read_text() == "0.9"
    decision = json.loads((first.attempt_dir / "decision.json").read_text())
    assert not decision["accepted"]
    assert decision["reason"] == first.candidate_summary.error


def test_ordinary_continuation_preserves_ignored_weights_before_recovery(tmp_path, monkeypatch):
    from git import Repo
    from core.github_manager import GitHubManager

    work, checkpoints, parent = _scored_workspace(tmp_path, monkeypatch)
    remote = Repo.init(tmp_path / "origin.git", bare=True)
    checkpoints.repo.create_remote("origin", str(remote.git_dir))
    checkpoints.repo.git.push("origin", "HEAD:main")
    other = Repo.clone_from(str(remote.git_dir), tmp_path / "other", branch="main")
    model = tmp_path / "other" / WEIGHTS
    model.parent.mkdir(parents=True, exist_ok=True)
    model.write_text("remote model")
    other.git.add("-f", WEIGHTS)
    other.index.commit("Publish a model at the local checkpoint path")
    other.git.push("origin", "main")

    runner = _legacy_runner(work)
    runner.idea_manager.get_idea.return_value["idea"]["metadata"]["github_repo_name"] = work.name
    runner.github_manager = GitHubManager.__new__(GitHubManager)
    runner.github_manager.workspace_dir = tmp_path
    runner.github_manager.token = "unused"
    # Keep the fixture's minimal .gitignore unchanged during workspace setup.
    runner._copy_workspace_resources = lambda *args, **kwargs: None
    for recover in (False, True):
        result = _continue(runner, recover=recover)
        assert (work / WEIGHTS).read_text() == "0.8"
        assert result["success"]
        assert checkpoints.current_sha() == parent
        assert remote.commit("main").hexsha == other.head.commit.hexsha
