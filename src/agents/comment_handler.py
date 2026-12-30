"""
Comment Handler Agent

This module launches a CLI agent (Claude Code, Codex, or agy) to make targeted
improvements to existing research workspaces based on user comments/feedback.

Unlike the full research pipeline (resource finder + experiment runner), this mode:
- Works on existing workspaces with existing code and results
- Takes specific, actionable feedback from users
- Makes focused, targeted changes without restructuring
- Is faster (15-60 minutes vs 3-4 hours)
"""

from pathlib import Path
from typing import Optional, Dict, Any
import subprocess
import shlex
import sys
import time

# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from core.agent_runner import run_prebuilt_cli_agent
from core.agent_cli import (
    CLI_COMMANDS,
    append_prompt_block,
    build_agent_command,
    build_agent_environment,
    managed_experiment_prompt,
)


def resolve_workspace(
    idea: Dict[str, Any],
    idea_id: str,
    github_manager: Optional[Any] = None,
    workspace_dir: Optional[Path] = None
) -> Optional[Path]:
    """
    Resolve the workspace path for an idea.

    Looks up existing workspace from metadata, or clones from GitHub if not found locally.

    Args:
        idea: Full idea specification (YAML dict)
        idea_id: Idea identifier
        github_manager: GitHubManager instance (optional)
        workspace_dir: Workspace parent directory (optional, auto-detected if None)

    Returns:
        Path to workspace directory, or None if not found/resolvable
    """
    from core.autoresearch import require_no_unfinished_attempt

    idea_spec = idea.get('idea', idea)
    metadata = idea_spec.get('metadata', {})

    repo_name = metadata.get('github_repo_name')
    repo_url = metadata.get('github_repo_url')

    # Try to find existing workspace via GitHubManager
    if github_manager is not None:
        workspace_path = github_manager.get_workspace_path(idea_id, repo_name)
        if workspace_path:
            print(f"   Found existing workspace: {workspace_path}")
            require_no_unfinished_attempt(workspace_path)
            # Pull latest changes
            try:
                github_manager.pull_latest(workspace_path)
                print("   Pulled latest changes")
            except Exception as e:
                print(f"   Warning: Could not pull latest changes: {e}")
            return workspace_path

    # Try to find workspace in workspace_dir directly
    if workspace_dir is not None and repo_name:
        workspace_path = workspace_dir / repo_name
        if workspace_path.exists() and (workspace_path / ".git").exists():
            print(f"   Found existing workspace: {workspace_path}")
            return workspace_path

    # Workspace not found locally - try to clone if repo_url provided
    if repo_url and workspace_dir:
        print(f"   Workspace not found locally. Attempting to clone from: {repo_url}")

        # Determine local path
        if repo_name:
            local_path = workspace_dir / repo_name
        else:
            # Extract repo name from URL
            repo_name = repo_url.rstrip('/').split('/')[-1].replace('.git', '')
            local_path = workspace_dir / repo_name

        # GitHubManager replaces an existing clone destination.
        require_no_unfinished_attempt(local_path)
        # Clone using GitHubManager if available
        if github_manager is not None:
            try:
                clone_url = repo_url
                if not clone_url.endswith('.git'):
                    clone_url = clone_url + '.git'
                github_manager.clone_repo(clone_url, local_path)
                print(f"   Successfully cloned to: {local_path}")
                return local_path
            except Exception as e:
                print(f"   Error cloning repository: {e}")
                return None
        else:
            # Try basic git clone
            try:
                clone_url = repo_url
                if not clone_url.endswith('.git'):
                    clone_url = clone_url + '.git'

                local_path.parent.mkdir(parents=True, exist_ok=True)
                result = subprocess.run(
                    ['git', 'clone', clone_url, str(local_path)],
                    capture_output=True,
                    text=True
                )
                if result.returncode == 0:
                    print(f"   Successfully cloned to: {local_path}")
                    return local_path
                else:
                    print(f"   Error cloning: {result.stderr}")
                    return None
            except Exception as e:
                print(f"   Error cloning repository: {e}")
                return None

    print(f"   Could not resolve workspace for idea: {idea_id}")
    return None


def generate_comment_prompt(
    idea: Dict[str, Any],
    work_dir: Path,
    templates_dir: Path,
    provider: str = "claude",
) -> str:
    """
    Generate the comment handler prompt by combining template with idea comments.

    Args:
        idea: Full idea specification (YAML dict)
        work_dir: Working directory (existing workspace)
        templates_dir: Path to templates directory

    Returns:
        Complete prompt string for comment handler agent
    """
    from core.research_environment import read_workspace_mode
    from templates.prompt_generator import PromptGenerator

    generator = PromptGenerator(
        templates_dir,
        workspace_mode=read_workspace_mode(work_dir),
    )
    return generator.generate_comment_prompt(idea, work_dir, provider=provider)


def run_comment_handler(
    idea: Dict[str, Any],
    work_dir: Path,
    provider: str = "claude",
    templates_dir: Optional[Path] = None,
    timeout: int = 1800,  # 30 minutes default
    full_permissions: bool = True,
    *,
    legacy_candidate: bool = False,
) -> Dict[str, Any]:
    """
    Launch comment handler agent to make targeted improvements.

    Args:
        idea: Full idea specification with comments
        work_dir: Working directory (existing workspace)
        provider: AI provider (claude, codex, agy)
        templates_dir: Path to templates directory (auto-detected if None)
        timeout: Maximum execution time in seconds (default: 30 min)
        full_permissions: Allow full permissions to CLI agents (default: True)
        legacy_candidate: Apply experiment guidance for a legacy AutoResearch iteration.

    Returns:
        Dictionary with:
        - success: Boolean indicating if task completed
        - log_file: Path to log file
        - transcript_file: Path to transcript file
        - elapsed_time: Time taken in seconds

    Raises:
        ValueError: If provider not supported or comments not found
    """
    if provider not in CLI_COMMANDS:
        raise ValueError(f"Unsupported provider: {provider}. Choose from: {list(CLI_COMMANDS.keys())}")

    # Validate that comments exist
    idea_spec = idea.get('idea', idea)
    comments = idea_spec.get('comments')
    if not comments:
        raise ValueError("No comments found in idea specification. Add 'comments:' field to the idea YAML.")

    # Auto-detect templates directory if not provided
    if templates_dir is None:
        templates_dir = Path(__file__).parent.parent.parent / "templates"

    title = idea_spec.get('title', 'Unknown')

    print(f"\n{'='*80}")
    print("COMMENT MODE - Targeted Improvements")
    print(f"{'='*80}")
    print(f"   Title: {title}")
    print(f"   Provider: {provider}")
    print(f"   Work dir: {work_dir}")
    print(f"   Timeout: {timeout}s ({timeout//60} minutes)")
    print()
    print("User Comments:")
    print("-" * 40)
    # Print first 500 chars of comments
    preview = comments[:500] + "..." if len(comments) > 500 else comments
    print(preview)
    print("-" * 40)
    print()

    from core.dsi_slurm_remote import dsi_slurm_remote_workspace

    with dsi_slurm_remote_workspace(idea, work_dir) as dsi_remote_info:
        if dsi_remote_info is not None:
            print(f"DSI remote workspace: {dsi_remote_info['remote_root']}")
        return _run_comment_handler_with_remote_workspace(
            idea=idea,
            work_dir=work_dir,
            provider=provider,
            templates_dir=templates_dir,
            timeout=timeout,
            full_permissions=full_permissions,
            dsi_remote_info=dsi_remote_info,
            legacy_candidate=legacy_candidate,
        )


def _run_comment_handler_with_remote_workspace(
    idea: Dict[str, Any],
    work_dir: Path,
    provider: str,
    templates_dir: Path,
    timeout: int,
    full_permissions: bool,
    dsi_remote_info: Optional[Dict[str, str]],
    legacy_candidate: bool = False,
) -> Dict[str, Any]:
    launch = build_comment_handler_launch(
        idea=idea,
        work_dir=work_dir,
        provider=provider,
        templates_dir=templates_dir,
        full_permissions=full_permissions,
        dsi_remote_info=dsi_remote_info,
        legacy_candidate=legacy_candidate,
    )

    print(f"   Prompt saved to: {launch['prompt_file']}")
    print(f"   Prompt length: {len(launch['prompt'])} characters")
    print()

    print(f"Launching {provider} CLI agent...")
    print(f"   Command: {launch['cmd']}")
    print(f"   Log file: {launch['log_file']}")
    print()
    print("=" * 80)
    print("COMMENT HANDLER OUTPUT (streaming)")
    print("=" * 80)
    print()

    # Execute agent
    success = False
    start_time = time.time()

    try:
        result = run_prebuilt_cli_agent(
            command_argv=launch["command_argv"],
            prompt=launch["prompt"],
            work_dir=launch["work_dir"],
            log_file=launch["log_file"],
            transcript_file=launch["transcript_file"],
            env=launch["env"],
            timeout=timeout,
            provider=provider,
        )

        print()
        print("=" * 80)

        elapsed = time.time() - start_time
        print(f"Comment handler completed in {elapsed:.1f}s ({elapsed/60:.1f} minutes)")

        if result["timed_out"]:
            print(f"\nComment handler timed out after {timeout} seconds")
            success = False
        elif provider == "agy":
            success = bool(result["success"])
        elif result["return_code"] == 0:
            print("Agent execution completed successfully!")
            success = True
        else:
            print(f"Agent execution finished with return code: {result['return_code']}")
            # Still consider it a success if it completed (might have warnings)
            success = True

    except Exception as e:
        print(f"\nError during comment handling: {e}")
        success = False
        raise

    elapsed = time.time() - start_time

    return {
        'success': success,
        'log_file': str(launch["log_file"]),
        'transcript_file': str(launch["transcript_file"]),
        'elapsed_time': elapsed
    }


def build_comment_handler_launch(
    *,
    idea: Dict[str, Any],
    work_dir: Path,
    provider: str,
    templates_dir: Path,
    full_permissions: bool,
    dsi_remote_info: Optional[Dict[str, str]],
    prompt_override: str = "",
    prompt_override_only: bool = False,
    legacy_candidate: bool = False,
    logs_dir: Optional[Path] = None,
    log_prefix: str = "comment_handler",
    env_extra: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Construct the current comment-handler prompt, command, env, and paths."""
    print("Generating comment handler prompt...")
    if prompt_override_only:
        if not prompt_override.strip():
            raise ValueError("prompt_override_only requires a non-empty prompt_override")
        prompt = f"{prompt_override.strip()}\n"
    else:
        prompt = generate_comment_prompt(idea, work_dir, templates_dir, provider=provider)
        if legacy_candidate:
            prompt = managed_experiment_prompt(
                prompt, provider=provider, full_permissions=full_permissions
            )
    if prompt_override.strip() and not prompt_override_only:
        prompt = append_prompt_block(prompt, prompt_override)

    logs_dir = logs_dir or (work_dir / "logs")
    logs_dir.mkdir(parents=True, exist_ok=True)

    prompt_file = logs_dir / f"{log_prefix}_prompt.txt"
    with open(prompt_file, "w", encoding="utf-8") as f:
        f.write(prompt)

    cmd = build_agent_command(provider, full_permissions=full_permissions)

    env = build_agent_environment(provider, env_extra)
    if dsi_remote_info is not None:
        env["NEURICO_DSI_REMOTE_ROOT"] = dsi_remote_info["remote_root"]
        env["NEURICO_DSI_RSYNC_REMOTE_ROOT"] = dsi_remote_info["rsync_remote_root"]
    return {
        "prompt": prompt,
        "prompt_file": prompt_file,
        "cmd": cmd,
        "command_argv": shlex.split(cmd),
        "env": env,
        "work_dir": Path(work_dir),
        "log_file": logs_dir / f"{log_prefix}_{provider}.log",
        "transcript_file": logs_dir / f"{log_prefix}_{provider}_transcript.jsonl",
    }
