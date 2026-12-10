"""Ownership tracking for the bundled skills NeuriCo copies into a workspace.

Workspace preparation copies ``templates/skills/<name>/`` into each provider's
skill directory (``.claude/skills``, ``.codex/skills``, ``.agents/skills``).
Those directories may already hold skills the user wrote, so NeuriCo has to
tell its own copies apart from theirs:

* Every skill folder NeuriCo creates gets a marker file
  (:data:`MANAGED_SKILL_MARKER`) listing the files NeuriCo wrote into it.
* A destination folder that exists without the marker belongs to the user and
  is never modified or deleted; workspace setup skips it and reports it.
* A folder with the marker is NeuriCo's own copy and is refreshed on reruns.
  Only the files named in the marker are overwritten or removed, so a file the
  user added inside NeuriCo's copy is left alone.

AutoResearch checkpoints use the same marker to keep NeuriCo's copies out of
commits while leaving the user's own git-tracked skills in place.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Callable, Iterable, Optional, Set

MANAGED_SKILL_MARKER = ".neurico-managed-skill.json"
_MARKER_OWNER = "neurico"


def managed_skill_files(skill_dir: Path) -> Optional[Set[str]]:
    """Return the files NeuriCo wrote into ``skill_dir``, or None if not NeuriCo's.

    Paths are POSIX-style and relative to ``skill_dir``. A missing, unreadable,
    or foreign marker means the folder is treated as the user's.
    """
    marker = Path(skill_dir) / MANAGED_SKILL_MARKER
    if not marker.is_file():
        return None
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("managed_by") != _MARKER_OWNER:
        return None
    files = payload.get("files")
    if not isinstance(files, list):
        return None
    return {entry for entry in files if isinstance(entry, str) and _is_safe_relative(entry)}


def install_managed_skill(
    source_dir: Path,
    destination_dir: Path,
    render: Callable[[str], str],
) -> bool:
    """Copy a bundled skill into ``destination_dir`` unless the user owns it.

    Returns False (and touches nothing) when ``destination_dir`` exists and is
    not a NeuriCo-managed copy. Text files are passed through ``render``.
    """
    source_dir = Path(source_dir)
    destination_dir = Path(destination_dir)
    previous_files: Set[str] = set()
    if destination_dir.exists() or destination_dir.is_symlink():
        managed = (
            managed_skill_files(destination_dir)
            if destination_dir.is_dir() and not destination_dir.is_symlink()
            else None
        )
        if managed is None:
            if not _matches_rendered_source(source_dir, destination_dir, render):
                return False
            # An unmarked copy identical to what NeuriCo would write is a copy
            # made before markers existed; adopt it so reruns keep refreshing it.
            managed = set(_source_files(source_dir))
        previous_files = managed

    source_files = _source_files(source_dir)
    _remove_files(destination_dir, previous_files - set(source_files))

    destination_dir.mkdir(parents=True, exist_ok=True)
    for relative in source_files:
        source = source_dir / relative
        target = destination_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or target.is_dir():
            # Never follow or replace something unexpected at a managed path.
            continue
        shutil.copy2(source, target)
        try:
            text = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rendered = render(text)
        if rendered != text:
            target.write_text(rendered, encoding="utf-8")

    (destination_dir / MANAGED_SKILL_MARKER).write_text(
        json.dumps({"managed_by": _MARKER_OWNER, "files": source_files}, indent=2) + "\n",
        encoding="utf-8",
    )
    return True


def remove_managed_skill(
    skill_dir: Path,
    source_dir: Optional[Path] = None,
    render: Optional[Callable[[str], str]] = None,
) -> bool:
    """Remove NeuriCo's files from ``skill_dir``; never touch a user's folder.

    Returns True when the folder was NeuriCo's. Files the user added inside a
    managed folder are kept (and so is the folder, if anything remains). With
    ``source_dir`` and ``render``, an unmarked folder identical to the rendered
    bundled skill (a copy made before markers existed) is also removed.
    """
    skill_dir = Path(skill_dir)
    if skill_dir.is_symlink() or not skill_dir.is_dir():
        return False
    managed = managed_skill_files(skill_dir)
    if managed is None:
        if source_dir is None or render is None:
            return False
        if not _matches_rendered_source(Path(source_dir), skill_dir, render):
            return False
        managed = set(_source_files(Path(source_dir)))
    _remove_files(skill_dir, managed | {MANAGED_SKILL_MARKER})
    try:
        skill_dir.rmdir()
    except OSError:
        pass
    return True


def managed_skill_paths(work_dir: Path, skill_roots: Iterable[str]) -> Set[str]:
    """Workspace-relative paths of files NeuriCo copied into ``skill_roots``.

    Includes each managed folder's marker. Used to keep NeuriCo's skill copies
    out of AutoResearch checkpoints without touching the user's own skills.
    """
    work_dir = Path(work_dir)
    paths: Set[str] = set()
    for root in skill_roots:
        skills_dir = work_dir / root
        if skills_dir.is_symlink() or not skills_dir.is_dir():
            continue
        for skill_dir in skills_dir.iterdir():
            if skill_dir.is_symlink() or not skill_dir.is_dir():
                continue
            managed = managed_skill_files(skill_dir)
            if managed is None:
                continue
            for relative in managed | {MANAGED_SKILL_MARKER}:
                paths.add((skill_dir / relative).relative_to(work_dir).as_posix())
    return paths


def _source_files(source_dir: Path) -> list[str]:
    return sorted(
        path.relative_to(source_dir).as_posix()
        for path in source_dir.rglob("*")
        if path.is_file() and path.name != MANAGED_SKILL_MARKER
    )


def _matches_rendered_source(
    source_dir: Path, destination_dir: Path, render: Callable[[str], str]
) -> bool:
    """Whether ``destination_dir`` holds exactly what NeuriCo would copy there."""
    if destination_dir.is_symlink() or not destination_dir.is_dir():
        return False
    destination_entries = list(destination_dir.rglob("*"))
    if any(path.is_symlink() for path in destination_entries):
        return False
    destination_files = sorted(
        path.relative_to(destination_dir).as_posix()
        for path in destination_entries
        if path.is_file()
    )
    if destination_files != _source_files(source_dir):
        return False
    for relative in destination_files:
        source_bytes = (source_dir / relative).read_bytes()
        try:
            expected = render(source_bytes.decode("utf-8")).encode("utf-8")
        except UnicodeDecodeError:
            expected = source_bytes
        if (destination_dir / relative).read_bytes() != expected:
            return False
    return True


def _remove_files(base: Path, relatives: Iterable[str]) -> None:
    for relative in sorted(relatives):
        if not _is_safe_relative(relative):
            continue
        target = base / relative
        if target.is_symlink() or target.is_file():
            target.unlink()
        # Prune directories left empty by the removal, up to (not including) base.
        parent = target.parent
        while parent != base and base in parent.parents:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent


def _is_safe_relative(relative: str) -> bool:
    path = Path(relative)
    return bool(relative) and not path.is_absolute() and ".." not in path.parts
