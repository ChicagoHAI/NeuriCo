"""
Hugging Face Manager - Publishes a run's own data to the Hugging Face Hub

This module manages the optional ``--hf-dataset`` publication step (and the
standalone ``src/cli/hf_upload.py`` command):
1. Resolving the target namespace (an organization or the token owner)
2. Deriving a valid dataset repository name for the run
3. Selecting the data the run produced: data files under ``results/`` and
   files in ``datasets/`` that the run created rather than downloaded
4. Writing a dataset card that credits every detected source dataset
5. Creating (or reusing) the dataset repository and uploading the files
6. Optionally adding the dataset to a Hub collection

Workspaces' ``datasets/`` directories are mostly subsets of other
organizations' public Hub datasets. Those are never re-uploaded: they are
linked from the card's "Source datasets" section instead. When it is unclear
whether a file was downloaded, it is excluded and the reason is logged.

Requires the HF_TOKEN environment variable. The token is never printed: every
message that may echo an exception is passed through ``sanitize_text``.
"""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import os
import re
import shlex
import stat
import subprocess
import zipfile
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, TextIO, Tuple
from urllib.parse import urlparse

import yaml

from core.security import (
    MAX_SCAN_BYTES,
    find_secrets,
    is_core_dump,
    sanitize_text,
    sensitive_env_values,
)

HF_ENDPOINT = "https://huggingface.co"

# Files per Hub commit. Very large commits are slow to validate and fail as a
# whole, so big uploads are published as a series of commits.
UPLOAD_BATCH_SIZE = 500

# Hub repository names: letters, digits, '-', '_' and '.', at most 96
# characters, no leading/trailing '-' or '.', and no '--' or '..'.
MAX_REPO_NAME_LENGTH = 96
FALLBACK_REPO_NAME = "neurico-dataset"

# Only data-like files are published; checkpoints, code and binaries are not.
DATA_EXTENSIONS = frozenset({
    ".json", ".jsonl", ".ndjson", ".parquet", ".csv", ".tsv", ".md", ".txt",
    ".yaml", ".yml", ".arrow", ".feather", ".npy", ".npz", ".h5", ".hdf5",
    ".xlsx",
})
_COMPRESSION_SUFFIXES = frozenset({".gz", ".bz2", ".xz", ".zst"})
_ARCHIVE_SUFFIXES = (".zip", ".tar", ".tgz", ".tar.gz", ".tar.bz2", ".tar.xz", ".7z", ".rar")

# Directory names that are caches or tool state, never research data.
_SKIPPED_DIR_NAMES = frozenset({"__pycache__", "node_modules", "wandb", "mlruns"})
# Hugging Face hub cache entries (``cache_dir=...``) are named
# ``models--org--name`` / ``datasets--org--name`` / ``spaces--org--name``.
_HUB_CACHE_DIR = re.compile(r"^(models|datasets|spaces)--")
# Third-party sample files the resource finder saves next to downloads.
_SAMPLE_NAME = re.compile(r"^(samples?|examples?)([._-].*)?$", re.IGNORECASE)
_SAMPLE_DIR_NAMES = frozenset({"sample", "samples", "examples"})
# datasets/local holds the user's staged local resources, not run output.
_LOCAL_RESOURCES_DIR = "local"

README_NAME = "README.md"
CARD_FILE_LISTING_LIMIT = 50

README_LINK_START = "<!-- neurico:hf-dataset:start -->"
README_LINK_END = "<!-- neurico:hf-dataset:end -->"

# Source dataset references in datasets/README.md and resources.md.
_REPO_ID = r"([A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*)"
_SOURCE_PATTERNS = [
    re.compile(r"huggingface:\s*" + _REPO_ID),
    re.compile(
        r"(?:hf_hub_download|snapshot_download|load_dataset)\(\s*(?:repo_id\s*=\s*)?"
        r"[\"']" + _REPO_ID + r"[\"']"
    ),
    re.compile(r"huggingface\.co/datasets/" + _REPO_ID),
]


def _make_api(token: str):
    """Build the Hub client lazily so NeuriCo imports without huggingface_hub."""
    try:
        from huggingface_hub import HfApi
    except ImportError as e:  # pragma: no cover - exercised only without the dependency
        raise ImportError(
            "huggingface_hub is required for --hf-dataset. Run `uv sync` "
            "(or pip install huggingface_hub)."
        ) from e
    return HfApi(token=token)


def _commit_operation(path_in_repo: str, content):
    from huggingface_hub import CommitOperationAdd

    return CommitOperationAdd(path_in_repo=path_in_repo, path_or_fileobj=content)


# ---------------------------------------------------------------------------
# Naming and visibility
# ---------------------------------------------------------------------------

def sanitize_dataset_repo_name(name: Optional[str]) -> str:
    """Return a valid Hub repository name derived from ``name``."""
    text = str(name or "").strip()
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", text)
    # The Hub rejects '--' and '..'; collapse any run of separators to one hyphen.
    text = re.sub(r"[-.]{2,}", "-", text)
    text = text.strip("-._")
    if len(text) > MAX_REPO_NAME_LENGTH:
        text = text[:MAX_REPO_NAME_LENGTH].rstrip("-._")
    return text or FALLBACK_REPO_NAME


def github_repo_from_remote(remote_url: Optional[str]) -> Optional[Tuple[str, str]]:
    """Return ``(owner, name)`` for a GitHub remote, ignoring embedded credentials.

    Handles ``https://<token>@github.com/o/n.git``, ``git@github.com:o/n.git``
    and ``ssh://git@github.com/o/n``. The credential-bearing URL itself is
    never returned, so callers can print the result safely.
    """
    url = str(remote_url or "").strip()
    if not url:
        return None
    scp = re.match(r"^[^@/\s]+@([^:/\s]+):(.+)$", url)
    if scp and "://" not in url:
        host, path = scp.group(1), scp.group(2)
    else:
        try:
            parsed = urlparse(url)
        except ValueError:
            return None
        host, path = parsed.hostname or "", parsed.path
    if host.casefold() not in {"github.com", "www.github.com"}:
        return None
    parts = [part for part in path.strip("/").split("/") if part]
    if len(parts) != 2:
        return None
    owner, name = parts
    if name.endswith(".git"):
        name = name[:-4]
    if not owner or not name:
        return None
    return owner, name


def github_repo_for_run(
    metadata: Dict[str, Any], work_dir: Path
) -> Optional[Tuple[str, str]]:
    """Resolve the repository for naming and card links, never for visibility."""
    return github_repo_from_remote(metadata.get("github_repo_url")) or workspace_github_repo(work_dir)


def dataset_repo_name_for_run(
    idea_id: Optional[str],
    metadata: Dict[str, Any],
    work_dir: Path,
    *,
    repo_name: Optional[str] = None,
) -> str:
    """Choose the same Hub name regardless of whether GitHub publication is enabled."""
    name = (repo_name or "").strip() or str(metadata.get("github_repo_name") or "").strip()
    if not name:
        repo = github_repo_for_run(metadata, work_dir)
        name = repo[1] if repo else idea_id or work_dir.name
    return sanitize_dataset_repo_name(name)


def dataset_private_for_run(github_private: Optional[bool]) -> bool:
    """Match the GitHub repository's visibility; private when it is unknown."""
    if isinstance(github_private, bool):
        return github_private
    return True


def _git(work_dir: Path, *args: str) -> Optional[str]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(work_dir), *args],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def workspace_origin_remote(work_dir: Path) -> Optional[str]:
    """The ``origin`` URL of the workspace's *own* git repository.

    Returns None unless the workspace directory is the top level of a git
    repository: a local-only workspace nested inside another checkout (for
    example the NeuriCo repository itself) must not inherit that checkout's
    remote. The URL may embed a token: never print it.
    """
    work_dir = Path(work_dir)
    toplevel = _git(work_dir, "rev-parse", "--show-toplevel")
    if not toplevel:
        return None
    try:
        if os.path.realpath(toplevel) != os.path.realpath(work_dir):
            return None
    except OSError:
        return None
    return _git(work_dir, "remote", "get-url", "origin")


def workspace_github_repo(work_dir: Path) -> Optional[Tuple[str, str]]:
    """``(owner, name)`` of the workspace's own GitHub repository, if any."""
    return github_repo_from_remote(workspace_origin_remote(work_dir))


def github_visibility(owner: str, name: str) -> Optional[bool]:
    """Ask GitHub now whether ``owner/name`` is private; None when it cannot tell.

    Uses GITHUB_TOKEN when set (required to see private repositories), else
    an anonymous request, which only succeeds for public repositories.
    """
    try:
        from github import Auth, Github

        token = os.getenv("GITHUB_TOKEN")
        client = Github(auth=Auth.Token(token)) if token else Github()
        private = client.get_repo(f"{owner}/{name}").private
    except Exception:
        return None
    return private if isinstance(private, bool) else None


def resolve_dataset_visibility(
    work_dir: Path,
    lookup=None,
    recorded_private: Optional[bool] = None,
    *,
    recorded_url: Optional[str] = None,
    recorded_name: Optional[str] = None,
) -> Tuple[bool, str]:
    """Return ``(private, reason)`` for a run's dataset.

    Check the workspace origin against the run's recorded repository before
    asking GitHub for its current visibility. Only a confirmed public repository
    permits automatic public upload. Recorded visibility is for diagnostics only.
    """
    lookup = lookup or github_visibility
    repo = workspace_github_repo(work_dir)
    if not repo:
        return True, "the workspace has no GitHub repository of its own"
    owner, name = repo
    if recorded_url or recorded_name:
        recorded = github_repo_from_remote(recorded_url)
        if not recorded:
            return True, "could not identify the recorded GitHub repository"
        expected_owner, expected_name = recorded
        if (
            owner.casefold() != expected_owner.casefold()
            or name.casefold() != expected_name.casefold()
            or (recorded_name and name.casefold() != str(recorded_name).strip().casefold())
        ):
            return True, "workspace origin does not match the recorded GitHub repository"

    try:
        private = lookup(owner, name)
    except Exception as e:
        return True, (
            f"could not check {owner}/{name} on GitHub: "
            f"{sanitize_text(str(e).strip() or e.__class__.__name__)}"
        )
    if private is False:
        return False, f"GitHub reports {owner}/{name} is public"
    if private is True:
        reason = f"GitHub reports {owner}/{name} is private"
        if recorded_private is False:
            reason += " (it was public at submission)"
        return True, reason
    return True, f"could not confirm the visibility of {owner}/{name} on GitHub"


def record_hf_publication(metadata: Dict[str, Any], result: Dict[str, Any]) -> None:
    """Persist where the run's data was published on the Hugging Face Hub."""
    if metadata.get("hf_dataset_repo_id") != result["repo_id"]:
        metadata.pop("hf_collection_url", None)
    metadata["hf_dataset_repo_id"] = result["repo_id"]
    metadata["hf_dataset_url"] = result["url"]
    metadata["hf_dataset_private"] = bool(result["private"])
    collection = result.get("collection") or {}
    if collection.get("status") == "added":
        metadata["hf_collection_url"] = collection["url"]


# ---------------------------------------------------------------------------
# Source datasets and descriptions
# ---------------------------------------------------------------------------

@contextmanager
def _workspace_document(
    work_dir: Path, path: Path, *, edit: bool = False
) -> Iterator[Optional[TextIO]]:
    """Open a regular document without following links below the workspace root."""
    try:
        expected = work_dir.resolve(strict=True) / path.parent.relative_to(work_dir)
        info = path.lstat() if path.parent.resolve(strict=True) == expected else None
    except (OSError, RuntimeError, ValueError):
        info = None
    if info is None or not stat.S_ISREG(info.st_mode):
        yield None
        return

    # Verify the open file is the one we checked, and keep it open through edits.
    errors = "strict" if edit else "replace"
    with path.open("r+" if edit else "r", encoding="utf-8", errors=errors) as f:
        opened = os.fstat(f.fileno())
        if not os.path.samestat(info, opened) or (not edit and opened.st_size > MAX_SCAN_BYTES):
            yield None
            return
        yield f


def _read_text(work_dir: Path, path: Path) -> str:
    try:
        with _workspace_document(work_dir, path) as f:
            if f is not None:
                return f.read()
    except OSError:
        pass
    return ""


def find_source_datasets(*texts: str) -> List[str]:
    """Hub dataset ids referenced as sources, in first-seen order."""
    found: List[str] = []
    seen = set()
    for text in texts:
        matches = sorted(
            (match.start(), match.group(1))
            for pattern in _SOURCE_PATTERNS
            for match in pattern.finditer(text or "")
        )
        for _, repo_id in matches:
            repo_id = repo_id.rstrip(".,;:)")
            if repo_id.endswith(".git"):
                repo_id = repo_id[:-4]
            key = repo_id.casefold()
            if key not in seen:
                seen.add(key)
                found.append(repo_id)
    return found


def _strip_front_matter(text: str) -> str:
    lines = text.lstrip("﻿").splitlines()
    if lines and lines[0].strip() == "---":
        for index, line in enumerate(lines[1:], start=1):
            if line.strip() == "---":
                return "\n".join(lines[index + 1:])
    return text


def _paragraphs(text: str) -> List[str]:
    text = re.sub(
        re.escape(README_LINK_START) + r".*?" + re.escape(README_LINK_END),
        "",
        _strip_front_matter(text),
        flags=re.DOTALL,
    )
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    return [block.strip() for block in re.split(r"\n\s*\n", text) if block.strip()]


def _is_prose(block: str) -> bool:
    first = block.lstrip()
    return not (
        first.startswith(("#", "|", "-", "*", "+", ">", "!", "<", "[!", "==="))
        or re.match(r"^\d+[.)]\s", first)
    )


def summarize_markdown(text: str, limit: int = 1200) -> str:
    """First abstract/summary paragraph of a Markdown document, else first prose."""
    blocks = _paragraphs(text)
    summary = ""
    for index, block in enumerate(blocks):
        heading = block.splitlines()[0]
        if re.match(r"^#{1,6}\s*(abstract|summary|executive summary|overview|tl;?dr)\b",
                    heading, re.IGNORECASE):
            rest = "\n".join(block.splitlines()[1:]).strip()
            candidates = ([rest] if rest else []) + blocks[index + 1:]
            summary = next((c for c in candidates if _is_prose(c)), "")
            break
    if not summary:
        summary = next((block for block in blocks if _is_prose(block)), "")
    summary = " ".join(summary.split())
    if len(summary) > limit:
        summary = summary[:limit].rsplit(" ", 1)[0] + " ..."
    return summary


def workspace_description(work_dir: Path) -> str:
    """Short description from the workspace README.md, else REPORT.md."""
    work_dir = Path(work_dir)
    for name in (README_NAME, "REPORT.md"):
        summary = summarize_markdown(_read_text(work_dir, work_dir / name))
        if summary:
            return summary
    return ""


# ---------------------------------------------------------------------------
# File selection
# ---------------------------------------------------------------------------

def _is_secret_file_name(name: str) -> bool:
    lowered = name.lower()
    return lowered.startswith(".env") or lowered.endswith(".env")


def _is_data_file(name: str) -> bool:
    suffixes = [s.lower() for s in Path(name).suffixes]
    if suffixes and suffixes[-1] in _COMPRESSION_SUFFIXES:
        suffixes = suffixes[:-1]
    return bool(suffixes) and suffixes[-1] in DATA_EXTENSIONS


def _is_archive(name: str) -> bool:
    return name.lower().endswith(_ARCHIVE_SUFFIXES)


_SCAN_CHUNK_BYTES = 8 * 1024 * 1024
_SCAN_OVERLAP_BYTES = 4096

# Compressed data is decompressed for scanning, but never past this many
# bytes per file (a guard against decompression bombs). A file that exceeds
# it, or that cannot be decompressed, cannot be verified and is excluded.
MAX_DECOMPRESSED_SCAN_BYTES = 1024 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 10_000
# Compression layers unwrapped per file (e.g. a gzip member inside a zip).
_MAX_COMPRESSION_DEPTH = 2

_GZIP_MAGIC = b"\x1f\x8b"
_BZIP2_MAGIC = b"BZh"
_XZ_MAGIC = b"\xfd7zXZ\x00"
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06")
_MAGIC_PEEK_BYTES = 6

SECRET_REASON = "contains a credential"


class _Unverifiable(Exception):
    """A file whose content could not be fully inspected for credentials."""


def _compression_kind(head: bytes) -> Optional[str]:
    """Container format from a file's leading bytes (extensions can lie)."""
    if head.startswith(_GZIP_MAGIC):
        return "gzip"
    if head.startswith(_BZIP2_MAGIC):
        return "bzip2"
    if head.startswith(_XZ_MAGIC):
        return "xz"
    if head.startswith(_ZSTD_MAGIC):
        return "zstd"
    if head.startswith(_ZIP_MAGICS):
        return "zip"
    return None


class _PrefixedReader(io.RawIOBase):
    """Re-attach bytes already read (the magic peek) to a non-seekable stream."""

    def __init__(self, prefix: bytes, stream):
        self._prefix = prefix
        self._stream = stream

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        if self._prefix:
            n = min(len(buffer), len(self._prefix))
            buffer[:n] = self._prefix[:n]
            self._prefix = self._prefix[n:]
            return n
        data = self._stream.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)


class _Budget:
    """Decompressed bytes still allowed for one file."""

    def __init__(self, limit: int):
        self.remaining = limit

    def spend(self, size: int) -> None:
        self.remaining -= size
        if self.remaining < 0:
            raise _Unverifiable(
                "compressed; decompresses to more than "
                f"{_format_bytes(MAX_DECOMPRESSED_SCAN_BYTES)}, too large to scan"
            )


def _stream_contains_secret(read, budget: Optional[_Budget] = None) -> bool:
    """Scan a byte stream in overlapping chunks with the shared pattern set.

    Uses ``find_secrets`` (the same credential patterns and environment
    values as GitHub publication and log sanitizing) on each window, plus a
    raw-bytes check for configured credential values.
    """
    values = [value.encode("utf-8") for value in sensitive_env_values()]
    tail = b""
    while True:
        chunk = read(_SCAN_CHUNK_BYTES)
        if not chunk:
            return False
        if budget is not None:
            budget.spend(len(chunk))
        window = tail + chunk
        if find_secrets(window.decode("utf-8", errors="ignore")):
            return True
        if any(value in window for value in values):
            return True
        tail = window[-_SCAN_OVERLAP_BYTES:]


def _zip_contains_secret(source, budget: _Budget) -> bool:
    with zipfile.ZipFile(source) as archive:
        members = archive.infolist()
        if len(members) > MAX_ARCHIVE_MEMBERS:
            raise _Unverifiable(f"zip archive with more than {MAX_ARCHIVE_MEMBERS} members")
        for info in members:
            if info.is_dir():
                continue
            if info.flag_bits & 0x1:
                raise _Unverifiable("zip archive with an encrypted member")
            with archive.open(info) as member:
                if _fileobj_contains_secret(member, budget, depth=1, seekable=False):
                    return True
    return False


def _fileobj_contains_secret(
    handle, budget: _Budget, *, depth: int, seekable: bool, path: Optional[Path] = None
) -> bool:
    """Scan one stream, decompressing gzip/bzip2/xz/zip content first.

    ``depth`` counts compression layers already unwrapped.
    """
    head = handle.read(_MAGIC_PEEK_BYTES)
    kind = _compression_kind(head)
    if seekable:
        handle.seek(0)
        stream = handle
    else:
        stream = io.BufferedReader(_PrefixedReader(head, handle))
    if kind is None:
        # Plain content: already on disk (or inside a budgeted decompressor).
        return _stream_contains_secret(stream.read, budget if depth else None)
    if depth >= _MAX_COMPRESSION_DEPTH:
        raise _Unverifiable("nested compressed content")
    if kind == "zip":
        if path is None:
            raise _Unverifiable("zip archive nested inside compressed content")
        return _zip_contains_secret(path, budget)
    if kind == "gzip":
        decompressed = gzip.GzipFile(fileobj=stream, mode="rb")
    elif kind == "bzip2":
        decompressed = bz2.BZ2File(stream, mode="rb")
    elif kind == "xz":
        decompressed = lzma.LZMAFile(stream, mode="rb")
    else:
        raise _Unverifiable("zstd-compressed; no decompressor available to scan it")
    with decompressed:
        return _fileobj_contains_secret(decompressed, budget, depth=depth + 1, seekable=False)


def _large_file_contains_secret(path: Path) -> bool:
    """Scan a file above MAX_SCAN_BYTES in overlapping chunks.

    Published datasets are often larger than the GitHub publish limit, so they
    are scanned piecewise instead of being let through unscanned.
    """
    with path.open("rb") as handle:
        return _stream_contains_secret(handle.read)


def _contains_secret(path: Path) -> Optional[str]:
    """Credential check for one candidate file.

    Returns None when the file is clean, else the reason to exclude it.
    Compressed files (gzip, bzip2, xz and zip containers such as ``.npz`` and
    ``.xlsx``) are decompressed, within ``MAX_DECOMPRESSED_SCAN_BYTES``, and
    their content scanned. Fails closed: unreadable files, and compressed
    files that cannot be fully decompressed, are excluded.
    """
    try:
        if is_core_dump(path):
            return "core dump"
        with path.open("rb") as handle:
            found = _fileobj_contains_secret(
                handle,
                _Budget(MAX_DECOMPRESSED_SCAN_BYTES),
                depth=0,
                seekable=True,
                path=path,
            )
    except _Unverifiable as e:
        return f"{e}; could not verify it is free of credentials"
    except (OSError, EOFError, ValueError, RuntimeError, NotImplementedError,
            zipfile.BadZipFile, lzma.LZMAError, zlib.error) as e:
        return (
            f"could not be read in full to scan for credentials ({e.__class__.__name__})"
        )
    return SECRET_REASON if found else None


def _has_hf_download_cache(directory: Path) -> bool:
    """True when a directory holds a Hub download cache at any depth."""
    for _, dirnames, _ in os.walk(directory, followlinks=False):
        if ".cache" in dirnames or any(_HUB_CACHE_DIR.match(name) for name in dirnames):
            return True
    return False


def _normalized(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.casefold())


def _matches_source(name: str, sources: Iterable[str]) -> Optional[str]:
    target = _normalized(name)
    if not target:
        return None
    for source in sources:
        owner, _, dataset = source.partition("/")
        candidates = {_normalized(dataset), _normalized(owner + dataset)}
        if target in candidates:
            return source
        short = _normalized(dataset)
        if len(short) >= 4 and (short in target or (len(target) >= 4 and target in short)):
            return source
    return None


def _mentioned_in(name: str, text: str) -> bool:
    """True when documentation refers to ``name`` as a datasets/ path."""
    if not text:
        return False
    escaped = re.escape(name)
    patterns = (
        rf"datasets/{escaped}(?![A-Za-z0-9_.-])",
        rf"`{escaped}/?`",
        rf"(?<![A-Za-z0-9_.-]){escaped}/",
    )
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


@dataclass
class UploadPlan:
    """What a publication would upload, computed without touching the Hub."""

    files: List[Tuple[str, Path]] = field(default_factory=list)
    skipped: List[Tuple[str, str]] = field(default_factory=list)
    sources: List[str] = field(default_factory=list)
    total_bytes: int = 0
    card: str = ""
    card_redacted: bool = False

    @property
    def repo_paths(self) -> List[str]:
        return [path for path, _ in self.files]


def _add_file(plan: UploadPlan, repo_path: str, path: Path, sizes: Dict[str, int]) -> None:
    plan.files.append((repo_path, path))
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    sizes[repo_path] = size
    plan.total_bytes += size


def _walk_data_files(
    root: Path,
    prefix: str,
    plan: UploadPlan,
    sizes: Dict[str, int],
    *,
    skip_samples: bool,
) -> None:
    """Add publishable data files under ``root``, recording every skip."""
    root = Path(root)
    root_resolved = root.resolve()
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        kept_dirs = []
        for name in sorted(dirnames):
            path = current_path / name
            repo_path = f"{prefix}/{path.relative_to(root).as_posix()}/"
            if name.startswith(".") or name in _SKIPPED_DIR_NAMES:
                plan.skipped.append((repo_path, "hidden or cache directory"))
            elif _HUB_CACHE_DIR.match(name):
                plan.skipped.append((repo_path, "Hugging Face cache directory"))
            elif skip_samples and name.casefold() in _SAMPLE_DIR_NAMES:
                plan.skipped.append((repo_path, "third-party samples"))
            elif path.is_symlink():
                plan.skipped.append((repo_path, "symlinked directory"))
            else:
                kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            path = current_path / name
            repo_path = f"{prefix}/{path.relative_to(root).as_posix()}"
            if _is_secret_file_name(name):
                plan.skipped.append((repo_path, "environment/secrets file"))
                continue
            if name.startswith("."):
                plan.skipped.append((repo_path, "hidden file"))
                continue
            if skip_samples and _SAMPLE_NAME.match(name):
                plan.skipped.append((repo_path, "third-party samples"))
                continue
            if not _is_data_file(name):
                plan.skipped.append((repo_path, "not a data file"))
                continue
            if path.is_symlink():
                if name.casefold() in {"readme.md", "report.md", "resources.md"}:
                    plan.skipped.append((repo_path, "symlinked documentation"))
                    continue
                try:
                    path.resolve(strict=True).relative_to(root_resolved)
                except (OSError, ValueError):
                    plan.skipped.append((repo_path, "symlink outside the directory"))
                    continue
            if not path.is_file():
                continue
            reason = _contains_secret(path)
            if reason:
                plan.skipped.append((repo_path, reason))
                continue
            _add_file(plan, repo_path, path, sizes)


def _select_created_dataset_files(
    datasets_dir: Path,
    plan: UploadPlan,
    sizes: Dict[str, int],
    documentation: str,
) -> None:
    """Add files in datasets/ that the run created rather than downloaded."""
    if (datasets_dir / ".cache").exists():
        plan.skipped.append((
            "datasets/",
            "holds a Hugging Face download cache at its root; cannot tell "
            "downloads from run output",
        ))
        return
    for entry in sorted(datasets_dir.iterdir(), key=lambda p: p.name):
        name = entry.name
        repo_path = f"datasets/{name}" + ("/" if entry.is_dir() else "")
        if name.startswith(".") or _is_secret_file_name(name):
            plan.skipped.append((repo_path, "hidden file or directory"))
            continue
        if entry.is_symlink():
            plan.skipped.append((repo_path, "symlink"))
            continue
        if entry.is_dir():
            if name == _LOCAL_RESOURCES_DIR:
                reason = "user-provided local resources"
            elif _HUB_CACHE_DIR.match(name) or name in _SKIPPED_DIR_NAMES:
                reason = "Hugging Face or tool cache directory"
            elif _has_hf_download_cache(entry):
                reason = "downloaded (contains a Hugging Face download cache)"
            elif find_source_datasets(
                *(
                    _read_text(datasets_dir.parent, path)
                    for path in entry.glob("**/README.md")
                )
            ):
                reason = "downloaded (its README names a Hugging Face source)"
            elif _matches_source(name, plan.sources):
                reason = f"downloaded (matches source {_matches_source(name, plan.sources)})"
            elif _mentioned_in(name, documentation):
                reason = "documented as a download in datasets/README.md or resources.md"
            elif name.casefold() in _SAMPLE_DIR_NAMES:
                reason = "third-party samples"
            else:
                _walk_data_files(entry, f"datasets/{name}", plan, sizes, skip_samples=True)
                continue
            plan.skipped.append((repo_path, reason))
            continue
        if name == README_NAME:
            plan.skipped.append((repo_path, "download notes (sources go in the card)"))
        elif _is_archive(name):
            plan.skipped.append((repo_path, "archive, likely a download"))
        elif _SAMPLE_NAME.match(name):
            plan.skipped.append((repo_path, "third-party samples"))
        elif _matches_source(Path(name).stem, plan.sources) or _mentioned_in(name, documentation):
            plan.skipped.append((repo_path, "documented as a download"))
        elif not _is_data_file(name):
            plan.skipped.append((repo_path, "not a data file"))
        else:
            reason = _contains_secret(entry)
            if reason:
                plan.skipped.append((repo_path, reason))
            else:
                _add_file(plan, f"datasets/{name}", entry, sizes)


def _format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"  # pragma: no cover


def build_dataset_card(
    *,
    title: Optional[str],
    hypothesis: Optional[str] = None,
    description: Optional[str] = None,
    github_url: Optional[str] = None,
    sources: Iterable[str] = (),
    files: Iterable[Tuple[str, int]] = (),
) -> str:
    """Dataset card (README.md) for the root of the Hub repository."""
    sources = list(sources)
    files = list(files)
    metadata: Dict[str, Any] = {"license": "other"}
    if title:
        metadata["pretty_name"] = " ".join(str(title).split())[:200]
    metadata["tags"] = ["neurico", "research", "ai-generated-research"]
    if sources:
        metadata["source_datasets"] = sources
    front = yaml.safe_dump(metadata, sort_keys=False, allow_unicode=True)

    heading = " ".join(str(title or "").split()) or "NeuriCo research data"
    lines = [f"---\n{front}---", "", f"# {heading}", ""]
    lines.append(
        "Data produced by an automated [NeuriCo](https://github.com/ChicagoHAI/NeuriCo) "
        "research run: result files and datasets the run created. Datasets the run "
        "downloaded are not re-uploaded; see **Source datasets** below."
    )
    lines.append("")
    if description:
        lines.extend([description, ""])
    if hypothesis:
        lines.extend([f"**Hypothesis:** {' '.join(str(hypothesis).split())}", ""])

    lines.extend(["## Research repository", ""])
    lines.append(github_url if github_url else "This run was not published to GitHub.")
    lines.append("")

    lines.extend(["## Source datasets", ""])
    if sources:
        for source in sources:
            lines.append(f"- [{source}]({HF_ENDPOINT}/datasets/{source})")
    else:
        lines.append("No Hugging Face source datasets were detected.")
    lines.append("")

    lines.extend(["## Files", ""])
    for repo_path, size in files[:CARD_FILE_LISTING_LIMIT]:
        lines.append(f"- `{repo_path}` ({_format_bytes(size)})")
    if len(files) > CARD_FILE_LISTING_LIMIT:
        lines.append(f"- ... and {len(files) - CARD_FILE_LISTING_LIMIT} more files")
    lines.extend(["", "Generated by NeuriCo.", ""])
    return "\n".join(lines)


def plan_run_upload(
    work_dir: Path,
    *,
    title: Optional[str] = None,
    hypothesis: Optional[str] = None,
    github_url: Optional[str] = None,
) -> UploadPlan:
    """Select the run's own data under ``work_dir`` and build its card."""
    work_dir = Path(work_dir)
    plan = UploadPlan()
    sizes: Dict[str, int] = {}
    datasets_dir = work_dir / "datasets"
    documentation = "\n".join(
        _read_text(work_dir, path)
        for path in (datasets_dir / README_NAME, work_dir / "resources.md")
    )
    plan.sources = find_source_datasets(documentation)

    results_dir = work_dir / "results"
    if results_dir.is_dir() and not results_dir.is_symlink():
        _walk_data_files(results_dir, "results", plan, sizes, skip_samples=False)
    if datasets_dir.is_dir() and not datasets_dir.is_symlink():
        _select_created_dataset_files(datasets_dir, plan, sizes, documentation)

    plan.card, plan.card_redacted = redact_card(build_dataset_card(
        title=title,
        hypothesis=hypothesis,
        description=workspace_description(work_dir),
        github_url=github_url,
        sources=plan.sources,
        files=[(path, sizes.get(path, 0)) for path in plan.repo_paths],
    ))
    return plan


def redact_card(card: str) -> Tuple[str, bool]:
    """Redact credentials from generated card text; returns ``(card, changed)``.

    The card quotes the run's title, hypothesis and README summary, which may
    echo a credential. Those are replaced with a ``[REDACTED_...]``
    placeholder (``sanitize_text``: the same patterns and configured values
    that ``find_secrets`` and the file scan use) rather than aborting, because
    the card is NeuriCo's own prose and the data files are scanned separately.
    Raises if anything ``find_secrets`` detects survives redaction.
    """
    redacted = sanitize_text(card)
    if find_secrets(redacted):
        raise RuntimeError(
            "The generated dataset card still contains a credential after "
            "redaction; refusing to upload it."
        )
    return redacted, redacted != card


def add_dataset_link_to_readme(work_dir: Path, repo_id: str, url: str) -> bool:
    """Add (or refresh) a link to the Hub dataset in the workspace README.md.

    Only an existing README.md is edited: the research agents write it, and
    creating a placeholder here would pre-empt theirs. Returns True when the
    file changed.
    """
    work_dir = Path(work_dir)
    block = (
        f"{README_LINK_START}\n"
        "## Data on Hugging Face\n\n"
        "Data produced by this research is published on Hugging Face: "
        f"[{repo_id}]({url})\n"
        f"{README_LINK_END}"
    )
    pattern = re.compile(
        re.escape(README_LINK_START) + r".*?" + re.escape(README_LINK_END), re.DOTALL
    )
    with _workspace_document(work_dir, work_dir / README_NAME, edit=True) as readme:
        if readme is None:
            return False
        text = readme.read()
        if pattern.search(text):
            updated = pattern.sub(lambda _: block, text, count=1)
        else:
            updated = text.rstrip("\n") + "\n\n" + block + "\n"
        if updated == text:
            return False
        readme.seek(0)
        readme.write(updated)
        readme.truncate()
        return True


# ---------------------------------------------------------------------------
# Hub client
# ---------------------------------------------------------------------------

class PartialUploadError(RuntimeError):
    """A commit failed after the dataset repository was created.

    Earlier batches may already be on the Hub, so the dataset can be
    incomplete. ``uploaded`` counts data files in batches the Hub confirmed.
    """

    def __init__(
        self, message: str, *, repo_id: str, url: str, private: bool,
        uploaded: int, total: int,
    ):
        super().__init__(message)
        self.reason = message
        self.repo_id = repo_id
        self.url = url
        self.private = private
        self.uploaded = uploaded
        self.total = total

    def summary(self) -> str:
        """Where the partial data is: URL, confirmed files and visibility."""
        visibility = "private" if self.private else "public"
        return (
            f"The {visibility} dataset {self.url} may be incomplete: "
            f"{self.uploaded} of {self.total} files confirmed uploaded."
        )

    def retry_command(
        self, target: str, *, org_name: Optional[str], collection: Optional[str]
    ) -> str:
        """Pin the failed destination without granting permission to publish publicly."""
        _, name = self.repo_id.split("/", 1)
        args = ["./neurico", "hf-upload", target, "--repo-name", name]
        # Override HF_ORG even for a personal upload, in case the default changed.
        args.append(f"--hf-org={org_name or ''}")
        if collection:
            args.append(f"--hf-collection={collection}")
        if self.private:
            args.append("--private")
        return shlex.join(args)

    def as_result(self) -> Dict[str, Any]:
        return {
            "status": "partial" if self.uploaded else "failed",
            "message": self.reason,
            "repo_id": self.repo_id,
            "url": self.url,
            "private": self.private,
            "uploaded_files": self.uploaded,
            "files": self.total,
        }


class HuggingFaceManager:
    """
    Manages Hugging Face Hub dataset publication for research runs.

    Requires HF_TOKEN environment variable to be set.
    """

    def __init__(
        self,
        org_name: Optional[str] = None,
        token: Optional[str] = None,
        api: Any = None,
    ):
        """
        Initialize Hugging Face manager.

        Args:
            org_name: Hub organization. If None/empty, uses the token owner's
                personal namespace.
            token: Hub access token. If None, reads from HF_TOKEN env var.
            api: Prebuilt ``HfApi``-compatible client (tests inject a fake).
        """
        self.org_name = (org_name or "").strip() or None
        token = token or os.getenv("HF_TOKEN")
        if not token:
            raise ValueError(
                "Hugging Face token not provided. Set the HF_TOKEN environment variable."
            )
        self.api = api if api is not None else _make_api(token)

        try:
            identity = self.api.whoami()
        except Exception as e:
            raise ValueError(
                f"Failed to authenticate with Hugging Face: {sanitize_text(str(e))}"
            ) from e
        self.user_name = str(identity.get("name") or "").strip()
        if not self.user_name:
            raise ValueError("Hugging Face did not report the token owner's name.")
        orgs = {
            str(org.get("name") or "").casefold()
            for org in identity.get("orgs") or []
            if isinstance(org, dict)
        }

        self.use_personal_account = True
        self.namespace = self.user_name
        if self.org_name:
            if self.org_name.casefold() in orgs:
                self.namespace = self.org_name
                self.use_personal_account = False
                print(f"✓ Connected to Hugging Face organization: {self.org_name}")
            else:
                # An explicitly requested organization must not silently turn
                # into a personal upload under a different owner.
                raise ValueError(
                    f"Hugging Face token owner '{self.user_name}' is not a member of "
                    f"organization '{self.org_name}'. Use a token with access to that "
                    "organization, or leave HF_ORG/--hf-org empty to upload to your "
                    "personal namespace."
                )
        if self.use_personal_account:
            print(f"✓ Using personal Hugging Face namespace: {self.user_name}")

    def repo_id_for(self, repo_name: str) -> str:
        return f"{self.namespace}/{sanitize_dataset_repo_name(repo_name)}"

    def publish_run(
        self,
        work_dir: Path,
        repo_name: str,
        private: bool,
        *,
        title: Optional[str] = None,
        hypothesis: Optional[str] = None,
        github_url: Optional[str] = None,
        collection: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Publish the run's own data as a Hub dataset repository.

        Returns a dictionary with ``status`` (``uploaded`` or ``skipped``) and,
        for uploads, ``repo_id``, ``url``, ``private``, ``files`` and
        ``collection``. Raises on dataset upload failures; callers decide
        whether a failure is fatal. Collection failures never raise.
        """
        plan = plan_run_upload(
            work_dir, title=title, hypothesis=hypothesis, github_url=github_url
        )
        for repo_path, reason in plan.skipped:
            print(f"   Skipping {repo_path} ({reason})")
        if plan.card_redacted:
            print("   ⚠️  Redacted a credential from the dataset card (README.md)")
        if not plan.files:
            return {
                "status": "skipped",
                "reason": "no publishable data in results/ or run-created datasets/",
            }

        result = self.upload_plan(plan, repo_name, private)
        if collection:
            result["collection"] = self.add_to_collection(
                result["repo_id"], collection, result["private"]
            )
        return result

    def upload_plan(self, plan: UploadPlan, repo_name: str, private: bool) -> Dict[str, Any]:
        repo_id = self.repo_id_for(repo_name)
        print(f"   Repository: {repo_id} (dataset)")
        print(f"   Visibility: {'Private' if private else 'Public'}")
        print(f"   Files: {len(plan.files)} ({_format_bytes(plan.total_bytes)})")
        if plan.sources:
            print(f"   Source datasets credited: {', '.join(plan.sources)}")

        repo_url = self.api.create_repo(
            repo_id=repo_id,
            repo_type="dataset",
            private=private,
            exist_ok=True,
        )
        actual_private = self._verify_visibility(repo_id, private)
        url = (
            str(repo_url)
            if repo_url and str(repo_url).startswith("http")
            else f"{HF_ENDPOINT}/datasets/{repo_id}"
        )

        # Checked again here: the card is the one file not scanned from disk.
        card, _ = redact_card(plan.card)
        batches = [
            plan.files[i:i + UPLOAD_BATCH_SIZE]
            for i in range(0, len(plan.files), UPLOAD_BATCH_SIZE)
        ]
        total = len(batches)
        uploaded = 0
        for index, batch in enumerate(batches, start=1):
            operations = [
                _commit_operation(repo_path, str(path)) for repo_path, path in batch
            ]
            if index == total:
                operations.append(_commit_operation(README_NAME, card.encode("utf-8")))
            message = "Upload data from NeuriCo research run"
            if total > 1:
                message += f" (part {index}/{total})"
            try:
                self.api.create_commit(
                    repo_id=repo_id,
                    repo_type="dataset",
                    operations=operations,
                    commit_message=message,
                )
            except Exception as e:
                raise PartialUploadError(
                    sanitize_text(str(e).strip() or e.__class__.__name__),
                    repo_id=repo_id,
                    url=url,
                    private=actual_private,
                    uploaded=uploaded,
                    total=len(plan.files),
                ) from e
            uploaded += len(batch)

        return {
            "status": "uploaded",
            "repo_id": repo_id,
            "url": url,
            "private": actual_private,
            "files": len(plan.files),
            "bytes": plan.total_bytes,
            "sources": list(plan.sources),
        }

    def add_to_collection(self, repo_id: str, title: str, private: bool) -> Dict[str, Any]:
        """Add the dataset to the namespace's collection titled ``title``.

        The collection is created (with the dataset's visibility) when the
        namespace has none with that title. Never raises.
        """
        title = str(title).strip()
        try:
            found = None
            for candidate in self.api.list_collections(owner=self.namespace, limit=100):
                if str(getattr(candidate, "title", "")).strip().casefold() == title.casefold():
                    found = candidate
                    break
            if found is None:
                found = self.api.create_collection(
                    title=title,
                    namespace=self.namespace,
                    private=private,
                    exists_ok=True,
                )
                print(f"   Created Hugging Face collection: {title}")
            slug = found.slug
            self.api.add_collection_item(
                slug, item_id=repo_id, item_type="dataset", exists_ok=True
            )
        except Exception as e:
            message = sanitize_text(str(e).strip() or e.__class__.__name__)
            print(f"   ⚠️  Could not add the dataset to collection '{title}': {message}")
            return {"status": "failed", "title": title, "message": message}
        url = f"{HF_ENDPOINT}/collections/{slug}"
        print(f"   Added to collection: {url}")
        return {"status": "added", "title": title, "slug": slug, "url": url}

    def _verify_visibility(self, repo_id: str, private: bool) -> bool:
        """Confirm the repository's visibility before data is written to it.

        ``create_repo(exist_ok=True)`` leaves an existing repository untouched,
        so a run that should be private must not write into a public one.
        """
        try:
            info = self.api.repo_info(repo_id, repo_type="dataset")
            actual = getattr(info, "private", None)
        except Exception as e:
            if private:
                raise RuntimeError(
                    "Could not confirm that the Hugging Face dataset repository is "
                    f"private: {sanitize_text(str(e))}"
                ) from e
            return private
        if not isinstance(actual, bool):
            if private:
                raise RuntimeError(
                    "Hugging Face did not report the dataset repository's visibility."
                )
            return private
        if private and not actual:
            raise RuntimeError(
                f"The existing Hugging Face dataset {repo_id} is public, but this run "
                "requires a private dataset; refusing to upload. Make the dataset "
                "private on the Hub or remove it, then rerun."
            )
        if actual and not private:
            print(
                f"   ⚠️  Existing dataset {repo_id} is private; leaving it private "
                "(change visibility on the Hub to publish it)"
            )
        return actual
