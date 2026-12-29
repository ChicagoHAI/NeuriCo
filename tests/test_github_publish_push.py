"""commit_and_push must publish AutoResearch work committed outside it."""

import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from git import Repo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.autoresearch import CheckpointManager, validate_continue_autoresearch_workspace  # noqa: E402
from core.github_manager import GitHubManager  # noqa: E402


def _manager():
    manager = GitHubManager.__new__(GitHubManager)
    manager.token = "unused"
    return manager


def _workspace(tmp_path):
    remote = tmp_path / "remote.git"
    Repo.init(remote, bare=True)
    work = tmp_path / "work"
    repo = Repo.init(work)
    with repo.config_writer() as config:
        config.set_value("user", "name", "t")
        config.set_value("user", "email", "t@example.com")
    repo.create_remote("origin", str(remote))
    (work / "README.md").write_text("init\n")
    assert _manager().commit_and_push(work, "init") is True
    return repo, work, Repo(remote)


def test_clean_tree_with_unpushed_checkpoints_is_pushed(tmp_path):
    repo, work, remote = _workspace(tmp_path)
    for i in range(3):
        (work / f"iter{i}.txt").write_text(f"{i}\n")
        repo.git.add(A=True)
        repo.index.commit(f"AutoResearch candidate iteration {i}")

    assert _manager().commit_and_push(work, "final") is True
    assert remote.git.rev_parse("main") == repo.head.commit.hexsha


def test_clean_tree_already_pushed_is_unchanged(tmp_path):
    repo, work, remote = _workspace(tmp_path)
    assert _manager().commit_and_push(work, "final") is False
    assert remote.git.rev_parse("main") == repo.head.commit.hexsha


def test_checkpoint_omits_papers_but_publication_includes_them(tmp_path):
    repo, work, remote = _workspace(tmp_path)
    (work / ".gitignore").write_text("*.aux\n")
    exclude = work / ".git" / "info" / "exclude"
    checkpoints = CheckpointManager(work)
    original = exclude.read_bytes()
    assert not {b"paper/", b"paper_draft/"}.intersection(original.splitlines())
    (work / "paper_draft" / "sections").mkdir(parents=True)
    (work / "paper_draft" / "main.tex").write_text("\\documentclass{article}\n")
    (work / "paper_draft" / "sections" / "intro.tex").write_text("intro\n")
    (work / "paper_draft" / "main.aux").write_text("build\n")
    (work / "paper").mkdir()
    (work / "paper" / "OUTLINE.md").write_text("outline\n")
    (work / "scoring").mkdir()
    (work / "scoring" / "eval.py").write_text("sealed\n")

    best = checkpoints.create_checkpoint("experiment").sha
    assert not repo.git.ls_tree("-r", "--name-only", best, "paper", "paper_draft")
    assert _manager().commit_and_push(work, "final", preserve_checkpoint=True)
    assert repo.head.commit.hexsha == best
    assert exclude.read_bytes() == original
    files = set(remote.git.ls_tree("-r", "--name-only", "main").splitlines())
    assert {"paper_draft/main.tex", "paper_draft/sections/intro.tex",
            "paper/OUTLINE.md"} <= files
    # .gitignore and other checkpoint excludes still apply.
    assert "paper_draft/main.aux" not in files
    assert "scoring/eval.py" not in files


@pytest.mark.parametrize("recover", [False, True])
def test_publish_continue_republish(tmp_path, recover):
    repo, work, remote = _workspace(tmp_path)
    from core.runner import ResearchRunner

    runner = ResearchRunner.__new__(ResearchRunner)
    runner.idea_manager = Mock()
    runner.use_github = True
    runner.github_manager = _manager()
    checkpoints = CheckpointManager(work)
    (work / "scoring").mkdir()
    for name in ("targets.json", "interface.md", "eval.py"):
        (work / "scoring" / name).write_text("{}")
    (work / "scoring/results.json").write_text(
        '{"properties":{"acc":{"direction":"max","target":1,"value":0.8,"satisfied":false}}}'
    )
    state = work / ".neurico" / "autoresearch_state.json"
    state.parent.mkdir()
    paper = work / "paper" / "main.tex"
    paper.parent.mkdir()
    previous = remote.commit("main")
    for iteration in range(2):
        (work / "result").write_text(str(iteration))
        best = checkpoints.create_checkpoint("best").sha
        state.write_text(json.dumps({"current_best_sha": best}))
        paper.write_text(f"draft {iteration}")
        publication = runner._finalize_research(
            "study", work, None, "Study", "test", True, publish_hf=False, autoresearch=True
        )
        published = remote.commit("main")
        assert publication["status"] == "succeeded"
        assert publication["commit_sha"] == published.hexsha
        assert remote.is_ancestor(previous, published)
        assert remote.is_ancestor(remote.commit(best), published)
        assert remote.git.show("main:paper/main.tex") == paper.read_text()
        assert repo.git.status("--porcelain") == "?? paper/"
        assert validate_continue_autoresearch_workspace(work, auto_restore=recover) == best
        assert not _manager().commit_and_push(work, "unchanged", preserve_checkpoint=True)
        previous = published


@pytest.mark.parametrize("configured", [False, True])
def test_paper_publication_respects_global_ignores(tmp_path, monkeypatch, configured):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    repo, work, remote = _workspace(tmp_path)
    ignores = tmp_path / "config/git/ignore"
    if configured:
        ignores = tmp_path / "custom ignores"
        repo.git.config("--global", "core.excludesFile", str(ignores))
    ignores.parent.mkdir(parents=True, exist_ok=True)
    ignores.write_text("*.private\n")
    with (work / ".git/info/exclude").open("a") as f:
        f.write("paper/notes.md\npaper_draft/notes.md\nother.md\n")
    (work / "other.md").write_text("local")
    for name in ("paper", "paper_draft"):
        folder = work / name
        folder.mkdir()
        (folder / "main.tex").write_text("draft")
        (folder / "notes.md").write_text("local")
        (folder / "notes.private").write_text("private")
        (folder / ".gitignore").write_text("*.aux\n")
        (folder / "main.aux").write_text("build")
    assert _manager().commit_and_push(work, "publish", preserve_checkpoint=True)
    files = set(remote.git.ls_tree("-r", "--name-only", "main").splitlines())
    assert files == {
        "README.md", "paper/main.tex", "paper_draft/main.tex",
        "paper/.gitignore", "paper_draft/.gitignore",
    }


def test_failed_paper_push_can_retry_and_remove_paper(tmp_path):
    repo, work, remote = _workspace(tmp_path)
    CheckpointManager(work)
    best = repo.head.commit
    paper = work / "paper" / "main.tex"
    paper.parent.mkdir()
    paper.write_text("draft")
    repo.remote().set_url(str(tmp_path / "missing.git"))
    with pytest.raises(RuntimeError):
        _manager().commit_and_push(work, "publish", preserve_checkpoint=True)
    assert repo.head.commit == best
    assert repo.git.status("--porcelain") == "?? paper/"

    repo.remote().set_url(remote.git_dir)
    assert _manager().commit_and_push(work, "retry", preserve_checkpoint=True)
    published = remote.commit("main")
    assert remote.git.show("main:paper/main.tex") == "draft"
    paper.unlink()
    assert _manager().commit_and_push(work, "remove", preserve_checkpoint=True)
    assert remote.is_ancestor(published, remote.commit("main"))
    assert remote.commit("main").tree == best.tree
    assert not _manager().commit_and_push(work, "unchanged", preserve_checkpoint=True)


def test_existing_paper_exclusions_are_respected(tmp_path):
    repo, work, remote = _workspace(tmp_path)
    exclude = work / ".git/info/exclude"
    with exclude.open("a") as f:
        f.write("# AutoResearch checkpoint excludes\npaper/\npaper_draft/\n")
    checkpoints = CheckpointManager(work)
    for name in ("paper", "paper_draft"):
        (work / name).mkdir()
        (work / name / "main.tex").write_text("excluded")
    (work / "result").write_text("public")
    checkpoints.create_checkpoint("experiment")
    assert _manager().commit_and_push(work, "publish", preserve_checkpoint=True)
    assert not remote.git.ls_tree("-r", "--name-only", "main", "paper", "paper_draft")
    assert {"paper/", "paper_draft/"} <= set(exclude.read_text().splitlines())


@pytest.mark.parametrize("preserve", [True, False])
def test_first_checkpoint_and_cleanup_leave_draft_alone(tmp_path, preserve):
    checkpoints = CheckpointManager(tmp_path)
    (tmp_path / "result").write_text("public")
    draft = tmp_path / "paper_draft/main.tex"
    draft.parent.mkdir()
    draft.write_text("existing draft")
    checkpoints.repo.git.add("paper_draft/main.tex")
    best = checkpoints.create_checkpoint("initial").sha
    assert checkpoints.repo.git.ls_tree("-r", "--name-only", best) == "result"
    assert checkpoints.create_checkpoint("unchanged").sha == best
    scratch = tmp_path / "scratch"
    scratch.write_text("temporary")
    checkpoints.restore_checkpoint(
        best, clean_untracked_public=True, preserve_paper_outputs=preserve
    )
    assert draft.read_text() == "existing draft"
    assert not scratch.exists()


def test_ordinary_paper_uses_normal_commit(tmp_path):
    repo, work, remote = _workspace(tmp_path)
    (work / "paper").mkdir()
    (work / "paper/main.tex").write_text("draft")
    assert _manager().commit_and_push(work, "publish")
    assert repo.head.commit.hexsha == remote.commit("main").hexsha
    assert not repo.is_dirty(untracked_files=True)


@pytest.mark.parametrize("clean_logs", [False, True])
@pytest.mark.parametrize("autoresearch", [False, True])
def test_legacy_pending_attempt_blocks_publication_until_recovery(
    tmp_path, capsys, clean_logs, autoresearch
):
    import shutil
    from core.whiteboard import ATTEMPT_STATE_PATH
    from core.runner import ResearchRunner
    from core.whiteboard import clear_current_attempt_marker, write_current_attempt_marker

    repo, work, remote = _workspace(tmp_path)
    runner = ResearchRunner.__new__(ResearchRunner)
    runner.idea_manager = Mock()
    runner.use_github = True
    runner.github_manager = _manager()
    runner._publish_hf_dataset = Mock(return_value=None)
    checkpoints = CheckpointManager(work)
    parent = remote.commit("main").hexsha
    if clean_logs:
        marker = work / ATTEMPT_STATE_PATH
        marker.parent.mkdir(exist_ok=True)
        marker.write_text(json.dumps({
            "attempt_id": f"{parent}/attempt_1", "transaction": "a" * 32,
            "rollback_snapshot": parent,
        }))
        (work / "logs").mkdir(exist_ok=True)
        shutil.rmtree(work / "logs")
    else:
        write_current_attempt_marker(work, "attempt_1")
    (work / "train.py").write_text("candidate")
    checkpoints.create_checkpoint("unfinished candidate")
    (work / "rejected.weights").write_text("untracked after reset")
    runner._finalize_research("study", work, None, "Study", "test", False, autoresearch=autoresearch)
    assert "--continue-recover" in capsys.readouterr().out
    runner._publish_hf_dataset.assert_not_called()
    assert remote.commit("main").hexsha == parent

    checkpoints.restore_checkpoint(parent)
    (work / "rejected.weights").unlink()
    clear_current_attempt_marker(work)
    (work / "train.py").write_text("accepted")
    best = checkpoints.create_checkpoint("accepted").sha
    runner._finalize_research("study", work, None, "Study", "test", True, autoresearch=autoresearch)
    runner._publish_hf_dataset.assert_called_once()
    assert remote.commit("main").hexsha == best


@pytest.mark.parametrize("github", [False, True])
def test_comment_mode_refuses_unfinished_workspace_before_pull_or_setup(tmp_path, monkeypatch, github):
    from core.runner import ResearchRunner
    from core.whiteboard import ATTEMPT_STATE_PATH

    _, work, remote = _workspace(tmp_path)
    parent = remote.commit("main").hexsha
    checkpoints = CheckpointManager(work)
    (work / "train.py").write_text("candidate")
    checkpoints.create_checkpoint("pending acceptance")
    marker = work / ATTEMPT_STATE_PATH
    marker.parent.mkdir(exist_ok=True)
    marker.write_text(json.dumps({
        "attempt_id": f"{parent}/attempt_1", "transaction": "a" * 32,
        "rollback_snapshot": parent,
    }))
    runner = ResearchRunner.__new__(ResearchRunner)
    runner.idea_manager = Mock()
    runner.idea_manager.get_idea.return_value = {
        "idea": {"metadata": {"github_repo_name": work.name}, "comments": "Edit README"}
    }
    runner.runs_dir = tmp_path
    runner.project_root = tmp_path
    runner.use_github = github
    runner.github_manager = _manager()
    runner.github_manager.workspace_dir = tmp_path
    runner.github_manager.pull_latest = Mock()
    setup = Mock()
    handler = Mock(return_value={"success": True})
    monkeypatch.setattr("core.runner.configure_workspace_mode", setup)
    monkeypatch.setattr("agents.comment_handler.run_comment_handler", handler)
    with pytest.raises(ValueError, match="--continue-autoresearch --continue-recover"):
        runner.run_comment_mode("study")
    runner.github_manager.pull_latest.assert_not_called()
    setup.assert_not_called()
    handler.assert_not_called()
    assert remote.commit("main").hexsha == parent
    assert marker.is_file()


@pytest.mark.parametrize("comment", [False, True])
def test_unfinished_workspace_cannot_be_replaced_by_clone(tmp_path, comment):
    from core.runner import ResearchRunner
    from core.whiteboard import write_current_attempt_marker

    work = tmp_path / "study"
    write_current_attempt_marker(work, "attempt_1")
    url = "https://github.com/example/study"
    runner = ResearchRunner.__new__(ResearchRunner)
    runner.idea_manager = Mock()
    runner.idea_manager.get_idea.return_value = {
        "idea": {"metadata": {"github_repo_url": url}, "comments": "Edit README"}
    }
    runner.runs_dir = tmp_path
    runner.use_github = True
    runner.github_manager = Mock()
    runner.github_manager.get_workspace_path.return_value = None
    runner.github_manager.create_research_repo.return_value = {
        "repo_url": url, "repo_object": Mock(), "local_path": work,
    }
    with pytest.raises(ValueError, match="--continue-autoresearch --continue-recover"):
        if comment:
            runner.run_comment_mode("study")
        else:
            runner.run_research("study", paper_style="test")
    runner.github_manager.clone_repo.assert_not_called()
    runner.github_manager.commit_and_push.assert_not_called()


@pytest.mark.parametrize("success,pending", [(False, False), (True, True), (True, False)])
def test_legacy_continuation_publication_requires_success_and_no_marker(
    tmp_path, monkeypatch, success, pending
):
    from core.runner import ResearchRunner
    from core.whiteboard import write_current_attempt_marker

    runner = ResearchRunner.__new__(ResearchRunner)
    runner.idea_manager = Mock()
    runner.idea_manager.get_idea.return_value = {"idea": {"metadata": {}}}
    runner.use_github = True
    runner.github_manager = Mock()
    Repo.init(tmp_path)
    runner.github_manager.get_workspace_path.return_value = tmp_path
    runner.github_manager.commit_and_push.return_value = False
    runner._copy_workspace_resources = Mock()
    runner._publish_hf_dataset = Mock(return_value=None)
    runner.project_root = tmp_path

    def continuation(**kwargs):
        if pending:
            write_current_attempt_marker(tmp_path, "attempt_1")
        return {"success": success}

    monkeypatch.setattr("core.autoresearch.continue_from_current_best", continuation)
    runner.run_research("study", continue_autoresearch=True, paper_style="test", write_paper=False)
    runner.github_manager.pull_latest.assert_called_once_with(tmp_path)
    if success and not pending:
        runner.github_manager.commit_and_push.assert_called_once()
        runner._publish_hf_dataset.assert_called_once()
    else:
        runner.github_manager.commit_and_push.assert_not_called()
        runner._publish_hf_dataset.assert_not_called()
