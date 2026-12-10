"""Upload a finished research workspace's own data to a Hugging Face dataset.

Publishes the same data as ``runner.py --hf-dataset`` without rerunning the
research: data files under ``results/`` plus the files in ``datasets/`` that
the run created (downloaded third-party datasets are credited in the dataset
card, not re-uploaded).

Examples:
    uv run python src/cli/hf_upload.py <idea_id> --dry-run
    uv run python src/cli/hf_upload.py workspaces/my-run --hf-org MyOrg
    ./neurico hf-upload <idea_id> --hf-collection "NeuriCo runs"
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from core.huggingface_manager import (  # noqa: E402
    HuggingFaceManager,
    dataset_private_for_run,
    dataset_repo_name_for_run,
    github_repo_from_remote,
    plan_run_upload,
    record_hf_publication,
    sanitize_dataset_repo_name,
)
from core.security import sanitize_text  # noqa: E402


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    for name in (".env.local", ".env"):
        path = PROJECT_ROOT / name
        if path.exists():
            load_dotenv(path)
            return


def _idea_manager():
    from core.idea_manager import IdeaManager, resolve_ideas_dir

    return IdeaManager(resolve_ideas_dir(PROJECT_ROOT))


def _workspace_root() -> Path:
    from core.config_loader import ConfigLoader

    return ConfigLoader().get_workspace_parent_dir()


def _read_yaml(path: Path) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def resolve_target(
    target: str, idea_manager=None, workspace_root: Optional[Path] = None
) -> Tuple[Path, Optional[str], Dict[str, Any]]:
    """Return ``(workspace, idea_id, idea)`` for a workspace path or an idea id.

    ``idea`` is the submitted idea record when one is found, else the
    workspace's own ``.neurico/idea.yaml`` copy, else ``{}``.
    """
    candidate = Path(target).expanduser()
    if candidate.is_dir():
        work_dir = candidate.resolve()
        workspace_idea = _read_yaml(work_dir / ".neurico" / "idea.yaml")
        metadata = (workspace_idea.get("idea") or {}).get("metadata") or {}
        idea_id = str(metadata.get("idea_id") or "").strip() or None
        if idea_id:
            idea_manager = idea_manager or _idea_manager()
            stored = idea_manager.get_idea(idea_id)
            if stored:
                return work_dir, idea_id, stored
        return work_dir, idea_id, workspace_idea

    idea_id = target
    idea_manager = idea_manager or _idea_manager()
    idea = idea_manager.get_idea(idea_id)
    if idea is None:
        raise ValueError(f"'{target}' is neither a workspace directory nor a known idea id")
    metadata = (idea.get("idea") or {}).get("metadata") or {}
    workspace_root = workspace_root or _workspace_root()
    candidates = []
    local_workspace = str(metadata.get("local_workspace") or "").strip()
    if local_workspace:
        candidates.append(Path(local_workspace).expanduser())
    repo_name = str(metadata.get("github_repo_name") or "").strip()
    if repo_name:
        candidates.append(workspace_root / repo_name)
    candidates.append(workspace_root / idea_id)
    for path in candidates:
        if path.is_dir():
            return path.resolve(), idea_id, idea
    raise ValueError(f"No workspace found for idea '{idea_id}'")


def origin_remote(work_dir: Path) -> Optional[str]:
    """The workspace's origin URL (may embed a token: never print it)."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(work_dir), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def github_visibility(owner: str, name: str) -> Optional[bool]:
    """Ask GitHub whether ``owner/name`` is private; None when it cannot tell."""
    try:
        from github import Auth, Github

        token = os.getenv("GITHUB_TOKEN")
        client = Github(auth=Auth.Token(token)) if token else Github()
        return bool(client.get_repo(f"{owner}/{name}").private)
    except Exception:
        return None


def resolve_github(
    metadata: Dict[str, Any], work_dir: Path, lookup=github_visibility
) -> Tuple[Optional[str], Optional[str], Optional[bool]]:
    """Return ``(clean_url, repo_name, private)`` for the run's GitHub repo."""
    recorded = github_repo_from_remote(metadata.get("github_repo_url"))
    remote = None if recorded else github_repo_from_remote(origin_remote(work_dir))
    found = recorded or remote
    if not found:
        return None, None, None
    owner, name = found
    url = f"https://github.com/{owner}/{name}"
    private = metadata.get("github_repo_private") if recorded else None
    if not isinstance(private, bool):
        private = lookup(owner, name)
    return url, name, private


def _record(idea_manager, idea_id: Optional[str], result: Dict[str, Any]) -> None:
    if not idea_id:
        return
    try:
        idea_path = idea_manager.get_idea_path(idea_id)
    except FileNotFoundError:
        print("   (No submitted idea file found; publication not recorded in metadata)")
        return
    stored = _read_yaml(idea_path)
    stored.setdefault("idea", {}).setdefault("metadata", {})
    record_hf_publication(stored["idea"]["metadata"], result)
    with open(idea_path, "w", encoding="utf-8") as f:
        yaml.dump(stored, f, default_flow_style=False, sort_keys=False)
    print(f"   Recorded in {idea_path}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Upload a finished workspace's own data to a Hugging Face dataset."
    )
    parser.add_argument("target", help="Idea id or path to a research workspace")
    parser.add_argument(
        "--hf-org",
        default=os.getenv("HF_ORG", ""),
        help="Hugging Face organization (default: HF_ORG env var, else the token owner)",
    )
    parser.add_argument(
        "--hf-collection",
        default=os.getenv("HF_COLLECTION", ""),
        help="Add the dataset to this collection title, creating it if missing "
        "(default: HF_COLLECTION env var)",
    )
    parser.add_argument(
        "--repo-name",
        default=None,
        help="Dataset repository name (default: the GitHub repo name, else the idea id)",
    )
    visibility = parser.add_mutually_exclusive_group()
    visibility.add_argument(
        "--private", dest="private", action="store_const", const=True, default=None,
        help="Force a private dataset",
    )
    visibility.add_argument(
        "--public", dest="private", action="store_const", const=False,
        help="Force a public dataset",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be uploaded and the dataset card; contact no Hub API",
    )
    return parser


def main(argv=None, *, api=None, idea_manager=None, github_lookup=github_visibility) -> int:
    _load_env()
    args = build_parser().parse_args(argv)

    try:
        idea_manager = idea_manager or _idea_manager()
        work_dir, idea_id, idea = resolve_target(args.target, idea_manager)
    except Exception as e:
        print(f"❌ {sanitize_text(str(e))}", file=sys.stderr)
        return 1

    idea_spec = idea.get("idea") or {}
    metadata = idea_spec.get("metadata") or {}
    github_url, github_name, github_private = resolve_github(
        metadata, work_dir, lookup=github_lookup
    )
    repo_name = (
        sanitize_dataset_repo_name(args.repo_name)
        if args.repo_name
        else dataset_repo_name_for_run(idea_id or work_dir.name, github_repo_name=github_name)
    )
    private = (
        args.private if args.private is not None else dataset_private_for_run(github_private)
    )
    title = idea_spec.get("title")
    hypothesis = idea_spec.get("hypothesis")

    print(f"🤗 Workspace: {work_dir}")
    if github_url:
        print(f"   GitHub: {github_url}")
    reason = "explicit flag" if args.private is not None else (
        "matches GitHub repository" if isinstance(github_private, bool)
        else "GitHub visibility unknown"
    )
    print(f"   Visibility: {'Private' if private else 'Public'} ({reason})")

    if args.dry_run:
        plan = plan_run_upload(
            work_dir, title=title, hypothesis=hypothesis, github_url=github_url
        )
        namespace = args.hf_org or "<token owner>"
        print(f"   Repository: {namespace}/{repo_name} (dataset)")
        if args.hf_collection:
            print(f"   Collection: {args.hf_collection}")
        print(f"\nWould upload {len(plan.files)} file(s):")
        for repo_path, _ in plan.files:
            print(f"   + {repo_path}")
        print(f"\nWould skip {len(plan.skipped)} path(s):")
        for repo_path, why in plan.skipped:
            print(f"   - {repo_path} ({why})")
        print("\nDataset card (README.md):\n")
        print(plan.card)
        return 0

    if not os.getenv("HF_TOKEN"):
        print("❌ HF_TOKEN is not set. Add it to .env (./neurico config).", file=sys.stderr)
        return 1
    try:
        manager = HuggingFaceManager(org_name=args.hf_org or None, api=api)
        result = manager.publish_run(
            work_dir,
            repo_name=repo_name,
            private=private,
            title=title,
            hypothesis=hypothesis,
            github_url=github_url,
            collection=args.hf_collection or None,
        )
    except Exception as e:
        message = sanitize_text(str(e).strip() or e.__class__.__name__)
        print(f"❌ Upload failed: {message}", file=sys.stderr)
        return 1

    if result.get("status") != "uploaded":
        print(f"Nothing uploaded: {result.get('reason')}")
        return 0
    print(f"\n🎉 Published: {result['url']}")
    collection = result.get("collection") or {}
    if collection.get("status") == "added":
        print(f"   Collection: {collection['url']}")
    try:
        _record(idea_manager, idea_id, result)
    except Exception as e:
        print(f"   ⚠️  Could not record the upload in idea metadata: {sanitize_text(str(e))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
