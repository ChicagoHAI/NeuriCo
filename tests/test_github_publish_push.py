"""commit_and_push must publish AutoResearch work committed outside it."""

import sys
from pathlib import Path

from git import Repo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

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


def test_paper_hidden_by_checkpoint_exclude_is_published(tmp_path):
    repo, work, remote = _workspace(tmp_path)
    (work / ".gitignore").write_text("*.aux\n")
    exclude = work / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("paper/\npaper_draft/\nscoring/eval.py\n")
    (work / "paper_draft" / "sections").mkdir(parents=True)
    (work / "paper_draft" / "main.tex").write_text("\\documentclass{article}\n")
    (work / "paper_draft" / "sections" / "intro.tex").write_text("intro\n")
    (work / "paper_draft" / "main.aux").write_text("build\n")
    (work / "paper").mkdir()
    (work / "paper" / "OUTLINE.md").write_text("outline\n")
    (work / "scoring").mkdir()
    (work / "scoring" / "eval.py").write_text("sealed\n")

    assert _manager().commit_and_push(work, "final") is True
    files = set(remote.git.ls_tree("-r", "--name-only", "main").splitlines())
    assert {"paper_draft/main.tex", "paper_draft/sections/intro.tex",
            "paper/OUTLINE.md"} <= files
    # .gitignore and other checkpoint excludes still apply.
    assert "paper_draft/main.aux" not in files
    assert "scoring/eval.py" not in files
