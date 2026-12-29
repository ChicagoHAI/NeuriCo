"""Local backups for legacy AutoResearch, outside the evaluator's workspace.

Capture ignored outputs once per baseline generation. Only publish complete snapshots.
Rollback verifies all files before replacing outputs and archives new paths
under rejected/<attempt>/files. Failures propagate to the controller so a
new attempt cannot start on an uncertain baseline.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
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
MANIFEST_VERSION = 3
CAPTURE_PREFIX = ".capture-"
RESTORE_PREFIX = ".restore-"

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
    except (ValueError, OverflowError):
        return DEFAULT_MAX_BYTES


def _rejected_keep() -> int:
    raw = os.environ.get("NEURICO_IGNORED_OUTPUT_REJECTED_KEEP")
    if not raw:
        return DEFAULT_REJECTED_KEEP
    try:
        return max(0, int(raw))
    except (ValueError, OverflowError):
        return DEFAULT_REJECTED_KEEP


def _skipped(rel: str, extra_patterns: Iterable[str], *, is_dir: bool = False) -> bool:
    parts = rel.split("/")
    if parts[0] in SKIP_TOP_LEVEL or any(part in SKIP_DIR_NAMES for part in parts):
        return True
    name = parts[-1]
    if not is_dir and any(fnmatch.fnmatch(name, pattern) for pattern in SKIP_FILE_PATTERNS):
        return True
    for pattern in extra_patterns:
        if pattern.endswith("/"):
            if rel == pattern.rstrip("/") or rel.startswith(pattern):
                return True
        elif not is_dir and fnmatch.fnmatch(rel, pattern):
            return True
    return False


class SnapshotError(RuntimeError):
    """The ignored outputs cannot be safely captured or restored."""


def public_untracked_paths(work_dir: Path) -> set[str]:
    """Paths outside the index and ignore rules, including files in new directories."""
    result = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=work_dir, check=True, capture_output=True,
    )
    if result.stderr.strip():
        raise SnapshotError(f"Cannot verify untracked paths: {os.fsdecode(result.stderr)}")
    return {os.fsdecode(entry) for entry in result.stdout.split(b"\0") if entry}


def list_ignored_outputs(work_dir: Path, extra_skip_patterns: Iterable[str] = ()) -> list[str]:
    """Enumerate fully or raise. A partial list would misclassify parent files as new."""
    extra = tuple(extra_skip_patterns)
    result = subprocess.run(
        ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"],
        cwd=work_dir, check=True, capture_output=True,
    )
    # Git may exit successfully with a warning when it cannot read a directory.
    if result.stderr.strip():
        raise SnapshotError(f"Cannot verify ignored output list: {os.fsdecode(result.stderr)}")
    files = set()

    def collect(rel: str) -> None:
        path = work_dir / rel
        mode = path.lstat().st_mode
        if _skipped(rel, extra, is_dir=stat.S_ISDIR(mode)):
            return
        if stat.S_ISDIR(mode):
            # Unlike os.walk's default, iterdir propagates directory read errors.
            for child in path.iterdir():
                collect(child.relative_to(work_dir).as_posix())
        elif stat.S_ISREG(mode) or stat.S_ISLNK(mode):
            files.add(rel)

    for entry in filter(None, result.stdout.split(b"\0")):
        collect(os.fsdecode(entry).rstrip("/"))
    return sorted(files)


def snapshot_root(work_dir: Path) -> Path:
    workspace = Path(work_dir).resolve()
    override = os.environ.get(SNAPSHOT_DIR_ENV_VAR)
    base = Path(override).expanduser() if override else workspace.parent / SNAPSHOT_BASE_DIRNAME
    identity = hashlib.sha256(os.fsencode(workspace)).hexdigest()[:16]
    root = base.resolve() / f"{workspace.name}-{identity}"
    if root.is_symlink() or root.is_relative_to(workspace) or workspace.is_relative_to(root):
        raise SnapshotError(f"Unsafe snapshot directory {root}. Check {SNAPSHOT_DIR_ENV_VAR}.")
    return root


def new_snapshot_id(sha: str) -> str:
    """An accepted result can change ignored weights without changing Git HEAD."""
    return f"{sha}.{uuid.uuid4().hex}"


def _snapshot_dir(work_dir: Path, snapshot_id: str) -> Path:
    # Bare SHAs identify snapshots from before generation IDs were introduced.
    if not re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?(\.[0-9a-f]{32})?", snapshot_id):
        raise SnapshotError(f"Invalid snapshot ID: {snapshot_id!r}")
    snap = snapshot_root(work_dir) / snapshot_id
    if snap.is_symlink():
        raise SnapshotError(f"Unexpected snapshot symlink: {snap}")
    return snap


def _output_path(root: Path, rel: str) -> Path:
    """Allow a leaf link, never write through a redirected parent directory."""
    path = Path(rel)
    if path.is_absolute() or not path.parts or ".." in path.parts or path.as_posix() != rel:
        raise SnapshotError(f"Invalid ignored output path: {rel!r}")
    parent = root
    for part in path.parts[:-1]:
        parent /= part
        if parent.is_symlink():
            raise SnapshotError(f"Unexpected symlink in output path: {parent}")
    return root / path


def _copy_file(source: Path, target: Path) -> dict:
    target.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    if source.is_symlink() or not source.is_file():
        raise SnapshotError(f"Expected a regular file: {source}")
    with source.open("rb") as src, target.open("xb") as dst:
        while chunk := src.read(1024 * 1024):
            dst.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    shutil.copystat(source, target, follow_symlinks=False)
    return {"size": size, "sha256": digest.hexdigest()}


def _read_manifest(work_dir: Path, snapshot_id: str) -> dict:
    """Check ownership, shape and stored sizes. Verify bytes during restoration."""
    snap = _snapshot_dir(work_dir, snapshot_id)
    path = snap / MANIFEST_NAME
    invalid = SnapshotError(f"Invalid or incomplete ignored-output snapshot: {snap}")
    if path.is_symlink() or (snap / FILES_DIRNAME).is_symlink():
        raise invalid
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise invalid from exc
    if not isinstance(manifest, dict):
        raise invalid
    files = manifest.get("files")
    patterns = manifest.get("skip_patterns")
    if (
        manifest.get("version") != MANIFEST_VERSION
        or manifest.get("workspace") != str(work_dir.resolve())
        or manifest.get("parent_sha") != snapshot_id.partition(".")[0]
        or manifest.get("snapshot_id", manifest.get("parent_sha")) != snapshot_id
        or manifest.get("complete") is not True
        or manifest.get("contents_saved") is not True
        or not isinstance(patterns, list)
        or not all(isinstance(pattern, str) for pattern in patterns)
        or not isinstance(files, dict)
        or manifest.get("file_count") != len(files)
    ):
        raise invalid
    total = 0
    for rel, info in files.items():
        source = _output_path(snap / FILES_DIRNAME, rel)
        if not isinstance(info, dict) or _skipped(rel, patterns):
            raise invalid
        if set(info) == {"link"}:
            if not isinstance(info["link"], str) or not info["link"] or "\0" in info["link"]:
                raise invalid
            continue
        if (
            set(info) != {"size", "sha256"}
            or type(info["size"]) is not int
            or not isinstance(info["sha256"], str)
            or not re.fullmatch("[a-f0-9]{64}", info["sha256"])
        ):
            raise invalid
        try:
            stored = source.lstat()
        except OSError as exc:
            raise invalid from exc
        if not stat.S_ISREG(stored.st_mode) or stored.st_size != info["size"]:
            raise invalid
        total += stored.st_size
    if total != manifest.get("total_bytes"):
        raise invalid
    return manifest


def _prune_snapshots(work_dir: Path, keep: set[str]) -> None:
    for child in snapshot_root(work_dir).iterdir():
        if child.name in keep:
            continue
        try:
            _read_manifest(work_dir, child.name)
        except (SnapshotError, OSError):
            continue  # Unknown, incomplete, or owned by another workspace.
        shutil.rmtree(child, ignore_errors=True)


def ensure_ignored_outputs_snapshot(
    work_dir: Path,
    snapshot_id: str,
    extra_skip_patterns: Iterable[str] = (),
    keep_ids: Iterable[Optional[str]] = (),
) -> dict:
    work_dir = Path(work_dir).resolve()
    snap = _snapshot_dir(work_dir, snapshot_id)
    extra = list(extra_skip_patterns)
    keep = {snapshot_id, *(key for key in keep_ids if key)}
    _cleanup_staging(snap.parent, CAPTURE_PREFIX, work_dir)
    if snap.exists():
        existing = _read_manifest(work_dir, snapshot_id)
        if existing["skip_patterns"] != extra:
            raise SnapshotError(f"Snapshot exclusions changed for {snap}")
        _prune_snapshots(work_dir, keep)
        return existing

    try:
        rels = list_ignored_outputs(work_dir, extra)
        entries = {rel: (work_dir / rel).lstat() for rel in rels}
        total = sum(st.st_size for st in entries.values() if stat.S_ISREG(st.st_mode))
        limit = _max_bytes()
        if total > limit:
            raise SnapshotError(
                f"Cannot start AutoResearch attempt. Ignored outputs require {total} bytes "
                f"({total / 1024**3:.2f} GiB), exceeding the {limit} byte limit. "
                f"Set NEURICO_IGNORED_OUTPUT_SNAPSHOT_MAX_GB={total // 1024**3 + 1} "
                "or higher and retry."
            )
        snap.parent.mkdir(parents=True, exist_ok=True)
        files = {}
        # Staging and final directory must be on the same filesystem.
        with tempfile.TemporaryDirectory(dir=snap.parent, prefix=CAPTURE_PREFIX) as tmp:
            staging = Path(tmp)
            (staging / ".owner").write_text(str(work_dir), encoding="utf-8")
            for rel, st in entries.items():
                source = _output_path(work_dir, rel)
                if stat.S_ISLNK(st.st_mode):
                    files[rel] = {"link": os.readlink(source)}
                else:
                    files[rel] = _copy_file(source, staging / FILES_DIRNAME / rel)
                    if files[rel]["size"] != st.st_size:
                        raise SnapshotError(f"Output changed during capture: {source}")
            manifest = {
                "version": MANIFEST_VERSION,
                "workspace": str(work_dir),
                "parent_sha": snapshot_id.partition(".")[0],
                "snapshot_id": snapshot_id,
                "complete": True,
                "contents_saved": True,
                "skip_patterns": extra,
                "total_bytes": total,
                "file_count": len(files),
                "files": files,
            }
            (staging / MANIFEST_NAME).write_text(json.dumps(manifest, indent=1), encoding="utf-8")
            staging.rename(snap)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SnapshotError(f"Could not snapshot ignored outputs before attempt: {exc}") from exc
    _prune_snapshots(work_dir, keep)
    return manifest


def _restoration_root(work_dir: Path) -> Path:
    # The configured backup volume may differ from the workspace volume.
    # Keep staging outside recursive evaluators and on the workspace filesystem.
    root = work_dir.parent / SNAPSHOT_BASE_DIRNAME / snapshot_root(work_dir).name
    if root.parent.is_symlink() or root.is_symlink() or root.is_relative_to(work_dir):
        raise SnapshotError(f"Unsafe restoration directory: {root}")
    return root


def cleanup_abandoned_staging(work_dir: Path) -> None:
    workspace = Path(work_dir).resolve()
    _cleanup_staging(snapshot_root(workspace), CAPTURE_PREFIX, workspace)
    _cleanup_staging(_restoration_root(workspace), RESTORE_PREFIX, workspace)


def _cleanup_staging(root: Path, prefix: str, workspace: Path) -> None:
    """Only remove marked temporary directories owned by this workspace."""
    for child in root.glob(prefix + "*"):
        if child.is_symlink() or not child.is_dir():
            continue
        marker = child / ".owner"
        if marker.is_symlink() or not marker.is_file():
            continue
        if marker.read_bytes() == str(workspace).encode("utf-8"):
            shutil.rmtree(child)


def _archive_paths(work_dir: Path, current: set[str], files: dict) -> list[str]:
    """Validate all conflicts before moving any files."""
    new = current.difference(files)
    for rel in files:
        target = _output_path(work_dir, rel)
        # If a file replaced a directory, it must be archived before mkdir.
        for parent in target.parents:
            if parent == work_dir:
                break
            if parent.exists() and not parent.is_dir():
                if parent.relative_to(work_dir).as_posix() not in new:
                    raise SnapshotError(f"Unrelated file blocks restoration: {parent}")
                break
        if target.is_symlink() and "link" not in files[rel]:
            raise SnapshotError(f"Cannot replace symlink blocking restoration: {target}")
        if target.is_dir() and not target.is_symlink() and any(target.iterdir()):
            raise SnapshotError(
                f"Cannot replace protected non-empty directory: {target}. "
                "Move the conflicting directory outside the research workspace and retry "
                "with --continue-recover. Files left in Git-ignored workspace paths "
                "may be removed during rollback."
            )
    return sorted(new)


def restore_ignored_outputs_snapshot(
    work_dir: Path,
    snapshot_id: str,
    rejected_label: Optional[str] = None,
    extra_skip_patterns: Iterable[str] = (),
    *,
    ignored_before_reset: Iterable[str] = (),
    protected_untracked: Iterable[str] = (),
) -> list[str]:
    """Verify everything before replacing any output. Failures leave the backup intact."""
    work_dir = Path(work_dir).resolve()
    manifest = _read_manifest(work_dir, snapshot_id)
    snap = _snapshot_dir(work_dir, snapshot_id)
    files = manifest["files"]
    patterns = [*manifest["skip_patterns"], *extra_skip_patterns]
    try:
        if any(_skipped(rel, patterns) for rel in files):
            raise SnapshotError(f"Snapshot exclusions changed for {snap}")
        current = set(list_ignored_outputs(work_dir, patterns))
        if ignored_before_reset:
            # A reverted ignore rule can expose a rejected output. Never move
            # paths now tracked by the parent or present before the attempt.
            exposed = public_untracked_paths(work_dir).intersection(ignored_before_reset)
            for rel in exposed:
                if not _skipped(rel, patterns):
                    path = _output_path(work_dir, rel)
                    if path.is_file() or path.is_symlink():
                        current.add(rel)
        current.difference_update(protected_untracked)
        new_files = _archive_paths(work_dir, current, files)
        private = _restoration_root(work_dir)
        private.mkdir(parents=True, exist_ok=True)
        if private.stat().st_dev != work_dir.stat().st_dev:
            raise SnapshotError("Restoration requires staging on the workspace filesystem.")
        _cleanup_staging(private, RESTORE_PREFIX, work_dir)
        with tempfile.TemporaryDirectory(dir=private, prefix=RESTORE_PREFIX) as tmp:
            (Path(tmp) / ".owner").write_text(str(work_dir), encoding="utf-8")
            staging = Path(tmp) / FILES_DIRNAME
            for rel, info in files.items():
                _output_path(work_dir, rel)
                target = _output_path(staging, rel)
                if "link" in info:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.symlink_to(info["link"])
                elif _copy_file(snap / FILES_DIRNAME / rel, target) != info:
                    raise SnapshotError(f"Checksum mismatch in ignored-output snapshot: {rel}")

            if new_files:
                _move_new_outputs_out(work_dir, snapshot_id, new_files, rejected_label)
            for rel in files:
                target = _output_path(work_dir, rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.is_symlink() and target.is_dir():
                    target.rmdir()  # Never recursively remove a blocking directory.
                os.replace(staging / rel, target)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SnapshotError(
            f"Rollback failed, backup preserved at {snap}. Fix the error and retry "
            f"with --continue-recover: {exc}"
        ) from exc
    return list(files)


def rejected_outputs_dir(work_dir: Path, snapshot_id: str) -> Path:
    return _snapshot_dir(work_dir, snapshot_id) / REJECTED_DIRNAME


def _move_new_outputs_out(
    work_dir: Path,
    snapshot_id: str,
    new_files: list[str],
    rejected_label: Optional[str],
) -> None:
    root = rejected_outputs_dir(work_dir, snapshot_id)
    if root.is_symlink():
        raise SnapshotError(f"Unexpected symlink: {root}")
    root.mkdir(exist_ok=True)
    label = re.sub(r"[^a-zA-Z0-9._-]", "_", rejected_label or "").strip("._") or "rollback"
    dest = root / label
    suffix = 1
    while dest.exists() or dest.is_symlink():
        suffix += 1
        dest = root / f"{label}-{suffix}"
    dest.mkdir()
    for rel in new_files:
        source = _output_path(work_dir, rel)
        target = dest / FILES_DIRNAME / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))
    # Leave empty directories alone. They may predate the attempt.
    record = {
        "parent_sha": snapshot_id.partition(".")[0],
        "snapshot_id": snapshot_id,
        "label": rejected_label,
        "moved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "files": new_files,
    }
    (dest / REJECTED_RECORD_NAME).write_text(json.dumps(record, indent=1), encoding="utf-8")
    print(f"Archived {len(new_files)} rejected outputs in {dest}")
    entries = []
    for child in root.iterdir():
        path = child / REJECTED_RECORD_NAME
        if child.is_symlink() or path.is_symlink():
            continue
        try:
            metadata = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(metadata, dict) and metadata.get("snapshot_id", metadata.get("parent_sha")) == snapshot_id:
                entries.append((path.stat().st_mtime_ns, child))
        except (OSError, ValueError):
            continue
    entries.sort()
    for _, child in entries[: max(0, len(entries) - _rejected_keep())]:
        shutil.rmtree(child, ignore_errors=True)
