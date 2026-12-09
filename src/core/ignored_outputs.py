"""
Snapshot and restore git-ignored experiment outputs around AutoResearch attempts.

AutoResearch rolls a rejected attempt back with `git reset --hard`, which only
restores tracked files. Experiment outputs that the workspace .gitignore
excludes (model checkpoints such as ``*.pt`` / ``*.safetensors``, saved
predictions, ...) are left exactly as the rejected attempt wrote them. When the
sealed scorer reads those files, the next attempt can be scored on the rejected
attempt's outputs instead of the current best's.

Before each attempt we copy the current best's ignored outputs into a
per-checkpoint snapshot (keyed by the parent checkpoint SHA, so repeated
attempts from the same parent reuse one snapshot). After a rejected or
interrupted attempt, every snapshotted file that was modified or deleted is
copied back, and ignored outputs the attempt newly created (e.g. an
``epoch-2.pt`` next to the parent's ``epoch-1.pt``) are moved out of the
workspace into ``<sha>/rejected/<attempt>/files/``. Otherwise an evaluator that
picks the latest or best checkpoint by name would keep scoring the rejected
attempt's file. The most recent rejected attempts per checkpoint are kept
(``NEURICO_IGNORED_OUTPUT_REJECTED_KEEP``, default 3) and are pruned together
with their checkpoint's snapshot.

Snapshots live outside the workspace, in a hidden sibling directory
(``<parent>/.neurico_ignored_outputs/<workspace name>/<sha>/``), so evaluators
that search the workspace for checkpoints cannot find and score the backup.
``NEURICO_IGNORED_OUTPUT_SNAPSHOT_DIR`` overrides the base directory.

A snapshot is only pruned once it is neither the current parent nor a
checkpoint the caller asks to keep (the saved best recorded for recovery), so
an interrupted run can always restore the outputs of the commit it recovers to.

Large shared resources (virtualenvs, base models, datasets, caches) and
AutoResearch's own private paths are never snapshotted, and the total snapshot
size is capped (``NEURICO_IGNORED_OUTPUT_SNAPSHOT_MAX_GB``, default 20 GB).
Over the cap the file contents are not copied (a warning is printed), but the
file list is still recorded, so newly created outputs can still be moved out on
rollback; modified files are then left as the attempt wrote them. When no
manifest exists (an I/O error, or a snapshot written by an older version that
did not record its skip patterns), nothing is moved: without a trustworthy list
of the parent's files we cannot tell which files are new.
"""

from __future__ import annotations

import fnmatch
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Iterable, Optional

SNAPSHOT_BASE_DIRNAME = ".neurico_ignored_outputs"
SNAPSHOT_DIR_ENV_VAR = "NEURICO_IGNORED_OUTPUT_SNAPSHOT_DIR"
MANIFEST_NAME = "manifest.json"
FILES_DIRNAME = "files"
REJECTED_DIRNAME = "rejected"
REJECTED_RECORD_NAME = "rejected.json"
DEFAULT_MAX_BYTES = 20 * 1024**3
DEFAULT_REJECTED_KEEP = 3
MANIFEST_VERSION = 2

# Ignored directories that hold tool state at any depth.
SKIP_DIR_NAMES = frozenset({
    ".git", ".venv", "venv", "env", "ENV", "node_modules", "__pycache__",
    ".cache", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".ipynb_checkpoints",
    "wandb", "mlruns", "lightning_logs", "hf_cache", ".hf_cache", "huggingface",
    ".huggingface", "torch_cache", ".torch", ".triton", ".nv",
})
# Top-level workspace directories that hold shared resources or NeuriCo state,
# not attempt outputs (base models, datasets, agent/tool state, logs, papers).
SKIP_TOP_LEVEL = frozenset({
    "models", "datasets", "data", ".claude", ".agents", ".gemini", ".codex",
    ".neurico", ".scoring_sealed", "logs", "paper", "paper_draft", "paper_examples",
    "dsi-slurm-artifacts",
})
SKIP_FILE_PATTERNS = ("*.pyc", "*.pyo", "*.log", "*.swp", "*.swo", "*~", ".DS_Store")


def _max_bytes() -> int:
    raw = os.environ.get("NEURICO_IGNORED_OUTPUT_SNAPSHOT_MAX_GB")
    if not raw:
        return DEFAULT_MAX_BYTES
    try:
        return int(float(raw) * 1024**3)
    except ValueError:
        return DEFAULT_MAX_BYTES


def _rejected_keep() -> int:
    raw = os.environ.get("NEURICO_IGNORED_OUTPUT_REJECTED_KEEP")
    if not raw:
        return DEFAULT_REJECTED_KEEP
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_REJECTED_KEEP


def _skipped(rel: str, extra_patterns: Iterable[str]) -> bool:
    parts = rel.rstrip("/").split("/")
    if parts[0] in SKIP_TOP_LEVEL and (len(parts) > 1 or rel.endswith("/")):
        return True
    dir_parts = parts if rel.endswith("/") else parts[:-1]
    if any(part in SKIP_DIR_NAMES for part in dir_parts):
        return True
    name = parts[-1]
    if any(fnmatch.fnmatch(name, pattern) for pattern in SKIP_FILE_PATTERNS):
        return True
    for pattern in extra_patterns:
        if pattern.endswith("/"):
            if rel == pattern or rel.startswith(pattern):
                return True
        elif fnmatch.fnmatch(rel, pattern):
            return True
    return False


def list_ignored_outputs(work_dir: Path, extra_skip_patterns: Iterable[str] = ()) -> list[str]:
    """Return workspace-relative paths of git-ignored output files worth snapshotting."""
    work_dir = Path(work_dir)
    extra = tuple(extra_skip_patterns)
    try:
        out = subprocess.run(
            ["git", "ls-files", "--others", "--ignored", "--exclude-standard",
             "--directory", "-z"],
            cwd=work_dir, check=True, capture_output=True, text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return []

    files: set[str] = set()
    for entry in filter(None, out.split("\0")):
        if _skipped(entry, extra):
            continue
        path = work_dir / entry
        if entry.endswith("/") or path.is_dir():
            for root, dirs, names in os.walk(path):
                dirs[:] = [d for d in dirs if d not in SKIP_DIR_NAMES]
                for name in names:
                    rel = (Path(root) / name).relative_to(work_dir).as_posix()
                    if not _skipped(rel, extra) and (Path(root) / name).is_file():
                        files.add(rel)
        elif path.is_file() and not path.is_symlink():
            files.add(entry)
    return sorted(files)


def _signature(path: Path) -> list[int]:
    st = path.stat()
    return [st.st_size, st.st_mtime_ns]


def snapshot_root(work_dir: Path) -> Path:
    """Directory holding this workspace's per-checkpoint snapshots (outside the workspace)."""
    work_dir = Path(work_dir).resolve()
    override = os.environ.get(SNAPSHOT_DIR_ENV_VAR)
    base = Path(override).expanduser() if override else work_dir.parent / SNAPSHOT_BASE_DIRNAME
    return base / work_dir.name


def _snapshot_dir(work_dir: Path, sha: str) -> Path:
    return snapshot_root(work_dir) / sha


def _read_manifest(work_dir: Path, sha: str) -> Optional[dict]:
    manifest_path = _snapshot_dir(work_dir, sha) / MANIFEST_NAME
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(manifest, dict) or manifest.get("parent_sha") != sha:
        return None
    return manifest if manifest.get("complete") else None


def _prune_snapshots(work_dir: Path, keep: set[str]) -> None:
    root = snapshot_root(work_dir)
    try:
        children = list(root.iterdir())
    except OSError:
        return
    for child in children:
        if child.name not in keep:
            shutil.rmtree(child, ignore_errors=True)


def ensure_ignored_outputs_snapshot(
    work_dir: Path,
    parent_sha: str,
    extra_skip_patterns: Iterable[str] = (),
    keep_shas: Iterable[Optional[str]] = (),
) -> Optional[dict]:
    """Snapshot the parent checkpoint's ignored outputs unless already snapshotted.

    Snapshots of other checkpoints are deleted, except those in ``keep_shas``
    (e.g. the saved best that recovery would restore to). Returns the manifest
    (also when the parent has no ignored outputs, or only the file list was
    recorded because the outputs exceed the size cap), or None on an I/O error.
    Never raises.
    """
    work_dir = Path(work_dir)
    keep = {parent_sha, *(sha for sha in keep_shas if sha)}
    existing = _read_manifest(work_dir, parent_sha)
    if existing:
        _prune_snapshots(work_dir, keep)
        return existing

    snap = _snapshot_dir(work_dir, parent_sha)
    _clear_snapshot_contents(snap)
    extra = list(extra_skip_patterns)
    try:
        rels = list_ignored_outputs(work_dir, extra)
        signatures = {rel: _signature(work_dir / rel) for rel in rels}
        total = sum(sig[0] for sig in signatures.values())
        limit = _max_bytes()
        contents_saved = total <= limit
        if not contents_saved:
            print(
                f"⚠️  Not snapshotting {len(rels)} git-ignored output files "
                f"({total / 1024**3:.1f} GB > {limit / 1024**3:.1f} GB cap). A rejected "
                "attempt may leave its modified ignored outputs (e.g. checkpoints) on "
                "disk; only files it newly creates will be moved out on rollback. "
                "Raise NEURICO_IGNORED_OUTPUT_SNAPSHOT_MAX_GB to enable restoring them."
            )
        else:
            files_root = snap / FILES_DIRNAME
            for rel in rels:
                target = files_root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(work_dir / rel, target)
        manifest = {
            "version": MANIFEST_VERSION,
            "parent_sha": parent_sha,
            "complete": True,
            "contents_saved": contents_saved,
            "skip_patterns": extra,
            "total_bytes": total,
            "files": signatures,
        }
        # The manifest is written last, so a partial snapshot is never trusted.
        snap.mkdir(parents=True, exist_ok=True)
        (snap / MANIFEST_NAME).write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        _prune_snapshots(work_dir, keep)
        if rels and contents_saved:
            print(
                f"📦 Snapshotted {len(rels)} git-ignored output files "
                f"({total / 1024**2:.0f} MB) for checkpoint {parent_sha[:12]}"
            )
        return manifest
    except OSError as exc:
        _clear_snapshot_contents(snap)
        print(f"⚠️  Could not snapshot git-ignored outputs: {exc}")
        return None


def _clear_snapshot_contents(snap: Path) -> None:
    """Drop a snapshot's manifest and copied files, keeping moved-out rejected outputs."""
    try:
        (snap / MANIFEST_NAME).unlink()
    except OSError:
        pass
    shutil.rmtree(snap / FILES_DIRNAME, ignore_errors=True)


def restore_ignored_outputs_snapshot(
    work_dir: Path,
    parent_sha: str,
    rejected_label: Optional[str] = None,
    extra_skip_patterns: Iterable[str] = (),
) -> list[str]:
    """Roll the workspace's git-ignored outputs back to the `parent_sha` snapshot.

    Snapshotted files that were modified or deleted are copied back (when the
    snapshot saved their contents), and ignored outputs that are not in the
    snapshot are moved out of the workspace into
    ``<snapshot>/rejected/<rejected_label>/files/``. Only acts when a complete
    snapshot of `parent_sha` exists. Returns the restored paths. Never raises.
    """
    work_dir = Path(work_dir)
    manifest = _read_manifest(work_dir, parent_sha)
    if not manifest:
        return []
    snap = _snapshot_dir(work_dir, parent_sha)
    files_root = snap / FILES_DIRNAME
    snapshotted = manifest.get("files", {})
    restored = []
    if manifest.get("contents_saved", True):
        for rel, signature in snapshotted.items():
            target = work_dir / rel
            try:
                if target.is_file() and _signature(target) == list(signature):
                    continue
                source = files_root / rel
                if not source.is_file():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_symlink() or target.exists():
                    target.unlink()
                shutil.copy2(source, target)
                restored.append(rel)
            except OSError as exc:
                print(f"⚠️  Could not restore git-ignored output {rel}: {exc}")
    if restored:
        print(
            f"♻️  Restored {len(restored)} git-ignored output files to checkpoint "
            f"{parent_sha[:12]} (e.g. {restored[0]})"
        )
    _move_new_outputs_out(work_dir, parent_sha, manifest, rejected_label, extra_skip_patterns)
    return restored


def rejected_outputs_dir(work_dir: Path, parent_sha: str) -> Path:
    """Where outputs created by rejected attempts from `parent_sha` are moved."""
    return _snapshot_dir(work_dir, parent_sha) / REJECTED_DIRNAME


def _move_new_outputs_out(
    work_dir: Path,
    parent_sha: str,
    manifest: dict,
    rejected_label: Optional[str],
    extra_skip_patterns: Iterable[str],
) -> list[str]:
    # Manifests from before version 2 did not record the skip patterns they
    # were built with, so files they excluded would look new. Leave them alone.
    if manifest.get("version", 1) < MANIFEST_VERSION:
        return []
    snapshotted = set(manifest.get("files", {}))
    patterns = [*manifest.get("skip_patterns", []), *extra_skip_patterns]
    new_files = [rel for rel in list_ignored_outputs(work_dir, patterns) if rel not in snapshotted]
    if not new_files:
        return []

    rejected_root = rejected_outputs_dir(work_dir, parent_sha)
    label = _safe_label(rejected_label or time.strftime("rollback-%Y%m%dT%H%M%S"))
    dest = rejected_root / label
    suffix = 1
    while dest.exists():
        suffix += 1
        dest = rejected_root / f"{label}-{suffix}"

    # Directories that held the parent's outputs must stay, even if emptied.
    parent_dirs = {parent.as_posix() for rel in snapshotted for parent in Path(rel).parents}
    moved = []
    for rel in new_files:
        source = work_dir / rel
        target = dest / FILES_DIRNAME / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
            moved.append(rel)
        except OSError as exc:
            print(f"⚠️  Could not move new git-ignored output {rel} out of the workspace: {exc}")
            continue
        for parent in Path(rel).parents:
            if parent.as_posix() in parent_dirs or parent == Path("."):
                break
            try:
                (work_dir / parent).rmdir()
            except OSError:
                break
    if not moved:
        return []
    try:
        (dest / REJECTED_RECORD_NAME).write_text(
            json.dumps({
                "parent_sha": parent_sha,
                "label": rejected_label,
                "moved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "files": moved,
            }, indent=1),
            encoding="utf-8",
        )
    except OSError:
        pass
    print(
        f"🗃️  Moved {len(moved)} git-ignored output files created by the rolled-back "
        f"attempt out of the workspace to {dest} (e.g. {moved[0]})"
    )
    _prune_rejected(rejected_root)
    return moved


def _safe_label(label: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in label).strip("._")
    return cleaned or "rollback"


def _prune_rejected(rejected_root: Path) -> None:
    """Keep only the most recently moved rejected attempts' outputs."""
    try:
        entries = [child for child in rejected_root.iterdir() if child.is_dir()]
        entries.sort(key=lambda child: child.stat().st_mtime_ns)
    except OSError:
        return
    keep = _rejected_keep()
    for child in entries[: max(0, len(entries) - keep)]:
        shutil.rmtree(child, ignore_errors=True)
