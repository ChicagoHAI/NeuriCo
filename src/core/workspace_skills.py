"""Copy NeuriCo's bundled skills into a research workspace."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Iterable

from core.agent_cli import provider_skill_root
from core.research_environment import (
    WorkspaceMode,
    read_workspace_mode,
    render_research_environment_placeholders,
)

SKILLS_SOURCE_DIR = Path(__file__).resolve().parents[2] / "templates" / "skills"


def copy_skill(
    skill_src: Path, work_dir: Path, provider: str, workspace_mode: WorkspaceMode | str | None
) -> None:
    """Install a bundled skill with workspace and provider paths rendered."""
    skill_root = provider_skill_root(provider)
    skill_dst = work_dir / skill_root / skill_src.name
    if skill_dst.exists():
        shutil.rmtree(skill_dst)
    shutil.copytree(skill_src, skill_dst)
    for copied_path in skill_dst.rglob("*"):
        if not copied_path.is_file():
            continue
        try:
            source_text = copied_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rendered_text = render_research_environment_placeholders(source_text, workspace_mode)
        rendered_text = rendered_text.replace("{{ skill_root }}", skill_root)
        if rendered_text != source_text:
            copied_path.write_text(rendered_text, encoding="utf-8")


def ensure_workspace_skills(
    work_dir: Path,
    provider: str,
    skill_names: Iterable[str],
    skills_src: Path = SKILLS_SOURCE_DIR,
) -> list[str]:
    """Copy each named skill into the provider's skills dir if it is missing.

    Existing skill folders are left alone, since a workspace may hold a copy the
    user edited. Returns the names of the skills that were copied.
    """
    work_dir = Path(work_dir)
    skills_dst = work_dir / provider_skill_root(provider)
    workspace_mode = None
    copied = []
    for name in skill_names:
        src = skills_src / name
        dst = skills_dst / name
        if not src.is_dir() or dst.exists():
            continue
        if workspace_mode is None:
            workspace_mode = read_workspace_mode(work_dir)
        skills_dst.mkdir(parents=True, exist_ok=True)
        copy_skill(src, work_dir, provider, workspace_mode)
        copied.append(name)
    return copied
