"""AutoResearch checkpoints keep provider-local directories out of git."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.autoresearch import AGENT_LOCAL_PATTERNS, CheckpointManager  # noqa: E402


def test_agent_local_patterns_cover_agy_and_legacy_gemini():
    assert ".agents/" in AGENT_LOCAL_PATTERNS
    assert ".gemini/" in AGENT_LOCAL_PATTERNS


@pytest.mark.parametrize("private_file", [".gemini/settings.json", ".agents/skills/x/SKILL.md"])
def test_first_checkpoint_does_not_commit_provider_local_files(tmp_path, private_file):
    (tmp_path / "main.py").write_text("print('hi')\n", encoding="utf-8")
    private = tmp_path / private_file
    private.parent.mkdir(parents=True)
    private.write_text("{}\n", encoding="utf-8")

    manager = CheckpointManager(tmp_path)
    manager.create_checkpoint("first")

    tracked = manager.repo.git.ls_files().splitlines()
    assert "main.py" in tracked
    assert private_file not in tracked
    assert private.exists()
