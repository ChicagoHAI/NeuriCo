"""Docker helper scripts: agy login detection and the safe agy update."""

import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
RUN_SH = REPO / "docker" / "run.sh"
UPDATE_AGY_SH = REPO / "docker" / "update-agy.sh"


def _bash(script: str, home: Path, **env) -> subprocess.CompletedProcess:
    full_env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "TMPDIR": str(home)}
    full_env.update(env)
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=full_env)


def _agy_logged_in(home: Path) -> bool:
    result = _bash(f'source "{RUN_SH}"; provider_credentials_present agy "$HOME/.gemini"', home)
    return result.returncode == 0


def test_legacy_gemini_settings_are_not_an_agy_login(tmp_path):
    (tmp_path / ".gemini").mkdir()
    (tmp_path / ".gemini" / "settings.json").write_text("{}", encoding="utf-8")
    assert not _agy_logged_in(tmp_path)

    token = tmp_path / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    token.parent.mkdir()
    token.write_text("token", encoding="utf-8")
    assert _agy_logged_in(tmp_path)


def test_other_providers_still_use_nonempty_directory(tmp_path):
    codex = tmp_path / ".codex"
    codex.mkdir()
    check = f'source "{RUN_SH}"; provider_credentials_present codex "$HOME/.codex"'
    assert _bash(check, tmp_path).returncode != 0
    (codex / "auth.json").write_text("{}", encoding="utf-8")
    assert _bash(check, tmp_path).returncode == 0


def _fake_installer(tmp_path: Path, agy_body: str) -> str:
    """Write an installer that mimics install.sh --dir and installs ``agy_body``."""
    installer = tmp_path / "install.sh"
    installer.write_text(
        "set -e\n"
        'while [ $# -gt 0 ]; do case "$1" in --dir) dir="$2"; shift;; esac; shift; done\n'
        '[ -f "$dir/agy" ] && { echo "already installed"; exit 0; }\n'
        'mkdir -p "$dir"\n'
        f"cat > \"$dir/agy\" <<'AGY'\n{agy_body}\nAGY\n"
        'chmod +x "$dir/agy"\n',
        encoding="utf-8",
    )
    return installer.as_uri()


def _run_update(tmp_path: Path, installer_url: str) -> subprocess.CompletedProcess:
    target = tmp_path / "bin"
    return _bash(
        f'source "{UPDATE_AGY_SH}"; neurico_update_agy "{target}"',
        tmp_path,
        NEURICO_AGY_INSTALLER_URL=installer_url,
    )


@pytest.fixture
def installed_agy(tmp_path):
    target = tmp_path / "bin"
    target.mkdir()
    agy = target / "agy"
    agy.write_text("#!/bin/sh\necho agy 1.0.0\n", encoding="utf-8")
    agy.chmod(0o755)
    return agy


def test_update_replaces_agy_after_new_binary_runs(tmp_path, installed_agy):
    url = _fake_installer(tmp_path, "#!/bin/sh\necho agy 2.0.0")
    result = _run_update(tmp_path, url)
    assert result.returncode == 0, result.stderr
    assert subprocess.run([str(installed_agy)], capture_output=True, text=True).stdout.strip() == "agy 2.0.0"
    assert [p.name for p in installed_agy.parent.iterdir()] == ["agy"]


@pytest.mark.parametrize(
    "installer",
    ["broken", "missing", "unreachable"],
)
def test_failed_update_keeps_working_agy(tmp_path, installed_agy, installer):
    if installer == "broken":
        url = _fake_installer(tmp_path, "#!/bin/sh\nexit 3")
    elif installer == "missing":
        empty = tmp_path / "install.sh"
        empty.write_text("exit 0\n", encoding="utf-8")
        url = empty.as_uri()
    else:
        url = (tmp_path / "does-not-exist.sh").as_uri()
    original = installed_agy.read_text(encoding="utf-8")

    result = _run_update(tmp_path, url)

    assert result.returncode != 0
    assert installed_agy.read_text(encoding="utf-8") == original
    assert [p.name for p in installed_agy.parent.iterdir()] == ["agy"]
    assert not list(tmp_path.glob("neurico-agy-update.*"))
