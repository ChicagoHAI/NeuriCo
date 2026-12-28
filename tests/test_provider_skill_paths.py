"""Check the skill paths workers receive in their rendered prompts."""

from pathlib import Path
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core import agent_runner  # noqa: E402
from templates.prompt_generator import PromptGenerator  # noqa: E402


pytestmark = pytest.mark.parametrize(
    ("provider", "skill_root"),
    [("claude", ".claude/skills"), ("codex", ".codex/skills"), ("agy", ".agents/skills")],
)


def test_paper_writer_skill_path(tmp_path, provider, skill_root):
    prompt = PromptGenerator().generate_paper_writer_prompt(tmp_path, provider=provider)
    assert f"{skill_root}/paper-writer/SKILL.md" in prompt


def test_managed_resource_finder_skill_paths(provider, skill_root):
    prompt = PromptGenerator().generate_resource_finder_prompt(
        {"idea": {"domain": "general"}},
        provider=provider,
        hitl_runtime_completion=True,
        hitl_phase="execution",
    )
    assert f"{skill_root}/paper-finder/scripts/find_papers.py" in prompt
    assert f"{skill_root}/paper-finder/scripts/pdf_chunker.py" in prompt


def test_standalone_resource_finder_uses_selected_provider(tmp_path, provider, skill_root):
    tracker = agent_runner.RunTracker(tmp_path, "test", "resource_finder")
    with patch.object(agent_runner, "_run_cli_agent", return_value={}) as launch:
        agent_runner.run_resource_finder(
            {"idea": {"domain": "general"}}, tmp_path, provider, tracker
        )
    prompt = launch.call_args.args[2]
    assert f"{skill_root}/paper-finder/scripts/find_papers.py" in prompt
