"""GitHub tokens never end up in a workspace's Git remote URLs.

Research agents run inside the workspace and can read .git/config, so the
token must only reach Git through a per-process header.
"""

import base64
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

git = pytest.importorskip("git")

from core.github_manager import (  # noqa: E402
    GitHubManager,
    scrub_remote_credentials,
    strip_url_credentials,
)

TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def _manager() -> GitHubManager:
    manager = GitHubManager.__new__(GitHubManager)
    manager.token = TOKEN
    return manager


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _init_repo(path: Path, origin: str) -> Path:
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "remote", "add", "origin", origin)
    return path


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"https://{TOKEN}@github.com/Org/repo.git", "https://github.com/Org/repo.git"),
        (f"https://x-access-token:{TOKEN}@github.com/Org/repo.git", "https://github.com/Org/repo.git"),
        (f"https://oauth2:{TOKEN}@github.com/Org/repo", "https://github.com/Org/repo"),
        ("https://github.com/Org/repo.git", "https://github.com/Org/repo.git"),
        ("git@github.com:Org/repo.git", "git@github.com:Org/repo.git"),
        ("/srv/git/repo.git", "/srv/git/repo.git"),
    ],
)
def test_strip_url_credentials(url, expected):
    assert strip_url_credentials(url) == expected


def test_scrub_rewrites_token_urls_and_keeps_clean_remotes(tmp_path):
    repo = _init_repo(tmp_path / "ws", f"https://{TOKEN}@github.com/Org/repo.git")
    _git(repo, "remote", "add", "mirror", "https://github.com/Org/mirror.git")
    _git(repo, "config", "remote.origin.pushurl", f"https://x:{TOKEN}@github.com/Org/push.git")

    assert scrub_remote_credentials(repo) == ["origin"]

    assert _git(repo, "remote", "get-url", "origin") == "https://github.com/Org/repo.git"
    assert _git(repo, "config", "remote.origin.pushurl") == "https://github.com/Org/push.git"
    assert _git(repo, "remote", "get-url", "mirror") == "https://github.com/Org/mirror.git"
    assert TOKEN not in (repo / ".git" / "config").read_text()
    assert scrub_remote_credentials(repo) == []


def test_scrub_ignores_directories_that_are_not_repositories(tmp_path):
    assert scrub_remote_credentials(tmp_path) == []


def test_clone_keeps_token_out_of_the_stored_remote(tmp_path, monkeypatch):
    calls = {}

    def fake_clone_from(url, to_path, env=None, **kwargs):
        calls["url"], calls["env"] = url, env
        return _init_repo(Path(to_path), url)

    monkeypatch.setattr(git.Repo, "clone_from", staticmethod(fake_clone_from))
    local = tmp_path / "ws"
    _manager().clone_repo("https://github.com/Org/repo.git", local)

    assert calls["url"] == "https://github.com/Org/repo.git"
    header = calls["env"]["GIT_CONFIG_VALUE_0"]
    assert calls["env"]["GIT_CONFIG_KEY_0"] == "http.extraHeader"
    assert base64.b64decode(header.split()[-1]).decode() == f"x-access-token:{TOKEN}"
    assert TOKEN not in (local / ".git" / "config").read_text()


def test_clone_strips_credentials_passed_in_the_url(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        git.Repo,
        "clone_from",
        staticmethod(lambda url, to_path, env=None, **kw: seen.append(url) or _init_repo(Path(to_path), url)),
    )
    _manager().clone_repo(f"https://{TOKEN}@github.com/Org/repo.git", tmp_path / "ws")
    assert seen == ["https://github.com/Org/repo.git"]


def test_clone_error_does_not_reveal_token(tmp_path, monkeypatch):
    def failing_clone(url, to_path, env=None, **kwargs):
        raise git.GitCommandError(["git", "clone", f"https://{TOKEN}@github.com/x"], 128)

    monkeypatch.setattr(git.Repo, "clone_from", staticmethod(failing_clone))
    with pytest.raises(RuntimeError) as excinfo:
        _manager().clone_repo("https://github.com/Org/repo.git", tmp_path / "ws")
    assert TOKEN not in str(excinfo.value)


def test_pull_removes_stored_token_and_authenticates_per_process(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path / "ws", f"https://{TOKEN}@github.com/Org/repo.git")
    seen = {}

    def fake_pull(self, *args, **kwargs):
        seen["url"] = list(self.urls)[0]
        seen["header_key"] = self.repo.git._environment.get("GIT_CONFIG_KEY_0")

    monkeypatch.setattr(git.Remote, "pull", fake_pull)
    assert _manager().pull_latest(repo) is True

    assert seen == {"url": "https://github.com/Org/repo.git", "header_key": "http.extraHeader"}
    assert TOKEN not in (repo / ".git" / "config").read_text()


def test_attach_remote_never_stores_credentials(tmp_path):
    repo = tmp_path / "ws"
    repo.mkdir()
    _git(repo, "init", "-q")
    _manager().attach_remote(repo, f"https://{TOKEN}@github.com/Org/repo.git")
    assert _git(repo, "remote", "get-url", "origin") == "https://github.com/Org/repo.git"


def test_workspace_setup_scrubs_remote_before_agents_run(tmp_path):
    from core.runner import ResearchRunner

    repo = _init_repo(tmp_path / "ws", f"https://{TOKEN}@github.com/Org/repo.git")
    runner = ResearchRunner.__new__(ResearchRunner)
    runner.project_root = tmp_path / "no-project"  # no templates: only the scrub runs
    runner._setup_workspace_gitignore = lambda _work_dir: None
    runner._copy_workspace_resources(repo)

    assert TOKEN not in (repo / ".git" / "config").read_text()
