"""
Research Agent Session Instructions Generator

This module generates the session instructions for the AI research agent.
The actual template is stored in templates/agents/session_instructions.txt.

This file provides backward-compatible wrapper functions that use PromptGenerator internally.

TEMPLATE LOCATION: templates/agents/session_instructions.txt
To customize the experiment runner workflow (phases 1-6), edit that template file.
"""

from pathlib import Path
import sys

# Add parent src directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))


def extract_user_instructions(prompt: str) -> str:
    """
    Extract user-provided instructions from the prompt.

    This is a convenience wrapper that uses PromptGenerator internally.

    Args:
        prompt: The research task prompt

    Returns:
        Extracted user instructions, or empty string if none found
    """
    from templates.prompt_generator import PromptGenerator
    generator = PromptGenerator()
    return generator._extract_user_instructions(prompt)


def generate_instructions(prompt: str, work_dir: str, use_scribe: bool = False,
                          domain: str = 'general', idea_spec=None,
                          provider: str = "claude",
                          scoring_enabled: bool = False,
                          phase_name: str = "experiment_runner",
                          focused_autoresearch: bool = False,
                          focused_managed_ordinary: bool = False,
                          benchmark_mode: bool = False,
                          full_permissions: bool = True) -> str:
    """
    Generate comprehensive session instructions for the research agent.

    This is a convenience wrapper that uses PromptGenerator internally.
    The actual template is stored in templates/agents/session_instructions.txt.

    Args:
        prompt: The research task prompt (from prompt_generator)
        work_dir: Working directory path for the research
        use_scribe: If True, include notebook instructions; if False, use Python scripts
        domain: Research domain for template override lookup

    Returns:
        Complete session instructions string
    """
    from core.research_environment import read_workspace_mode
    from templates.prompt_generator import PromptGenerator

    generator = PromptGenerator(workspace_mode=read_workspace_mode(Path(work_dir)))
    generator_kwargs = {
        "domain": domain,
        "idea_spec": idea_spec,
        "provider": provider,
        "scoring_enabled": scoring_enabled,
        "phase_name": phase_name,
    }
    if focused_autoresearch:
        generator_kwargs["focused_autoresearch"] = True
    if focused_managed_ordinary:
        generator_kwargs["focused_managed_ordinary"] = True
    if benchmark_mode:
        generator_kwargs["benchmark_mode"] = True
    if not full_permissions:
        generator_kwargs["full_permissions"] = False
    try:
        return generator.generate_session_instructions(
            prompt,
            work_dir,
            use_scribe,
            **generator_kwargs,
        )
    except TypeError:
        # Backwards compatibility: old Docker images don't support 'domain' parameter
        if focused_autoresearch or focused_managed_ordinary or benchmark_mode:
            raise RuntimeError(
                "Focused or benchmark research requires the current NeuriCo prompt generator."
            )
        print(
            "WARNING: Docker image is outdated and does not support domain-specific "
            "templates. Run './neurico build' or pull the latest image to update.",
            file=sys.stderr
        )
        if scoring_enabled:
            print(
                "WARNING: scoring is enabled but this fallback drops the "
                "scoring-only obligations (binding evaluation mandates will be "
                "missing from session instructions). Update the image before "
                "running scored ideas.",
                file=sys.stderr
            )
        return generator.generate_session_instructions(prompt, work_dir, use_scribe)
