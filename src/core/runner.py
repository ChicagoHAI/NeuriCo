"""
Research Runner - Executes research ideas using AI agents

This module orchestrates the execution of research by:
1. Loading idea specifications
2. Creating GitHub repository (optional)
3. Generating prompts
4. Launching agents (raw CLI by default, scribe optional for notebooks)
5. Committing and pushing results to GitHub
"""

from pathlib import Path
from typing import Optional, Dict, Any
from functools import wraps
from contextlib import ExitStack
from uuid import uuid4
import inspect
import logging
import subprocess
import shlex
import sys
import os
import yaml
from urllib.parse import urlparse

# Force UTF-8 stdout/stderr on Windows where the default is cp1252.
# Claude CLI output contains Unicode characters that cp1252 cannot represent,
# causing a UnicodeEncodeError when print() tries to write them to the terminal.
if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr.encoding and sys.stderr.encoding.lower() != "utf-8":
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Add src/ and project root to path for direct script execution.
_SRC_ROOT = Path(__file__).parent.parent
_PROJECT_ROOT = _SRC_ROOT.parent
sys.path.insert(0, str(_SRC_ROOT))
sys.path.insert(0, str(_PROJECT_ROOT))

from core.idea_manager import IdeaManager, resolve_ideas_dir
from core.config_loader import ConfigLoader
from core.local_resources import stage_local_resources, staged_immutable_resource_roots
from core.agent_cli import (
    MODEL_ENV_VAR,
    build_agent_command,
    build_agent_environment,
    check_scribe_provider,
    encode_agent_prompt,
    provider_skill_root,
)
from core.security import sanitize_text
from core.compute_backend import (
    attach_runtime_compute_backend,
    normalize_compute_backend,
    without_runtime_compute_backend,
)
from core.hitl_lock import HITL_MANAGER_PROVIDERS
from core.hitl_mode import HitlMode, normalize_hitl_mode
from core.hitl_planning_mode import (
    PlanningModeConfig,
    normalize_planning_mode_config,
    require_managed_autoresearch_planning_mode,
)
from core.hitl_proposal_round import (
    ProposalModeConfig,
    normalize_proposal_mode_config,
    require_managed_autoresearch_proposal_mode,
)
from core.hitl_run_control import HitlRunStopRequested, raise_if_hitl_run_stop_requested
from core.research_environment import (
    configure_workspace_mode,
    read_workspace_mode,
    reject_ambiguous_root_venv,
)
from core.workspace_skills import install_managed_skill, remove_managed_skill, skill_renderer
from templates.prompt_generator import PromptGenerator
from templates.research_agent_instructions import generate_instructions


LOGGER = logging.getLogger(__name__)

try:
    from core.github_manager import GitHubManager
    from github.GithubException import UnknownObjectException

    GITHUB_AVAILABLE = True
except ImportError:
    GITHUB_AVAILABLE = False

from core.huggingface_manager import (
    HuggingFaceManager,
    PartialUploadError,
    add_dataset_link_to_readme,
    dataset_repo_name_for_run,
    record_hf_publication,
    resolve_dataset_visibility,
)


def _recorded_github_repository(metadata: Dict[str, Any]) -> Optional[tuple[str, str]]:
    """Return the exact owner/name encoded by a recorded GitHub URL."""
    repo_url = str(metadata.get("github_repo_url", "")).strip()
    if not repo_url:
        return None
    parsed = urlparse(repo_url)
    if parsed.scheme != "https" or parsed.netloc.casefold() not in {
        "github.com",
        "www.github.com",
    }:
        raise RuntimeError("The recorded GitHub repository URL is invalid.")
    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) != 2:
        raise RuntimeError("The recorded GitHub repository URL is invalid.")
    owner, url_name = parts
    if url_name.endswith(".git"):
        url_name = url_name[:-4]
    recorded_name = str(metadata.get("github_repo_name", "")).strip()
    if recorded_name and recorded_name.casefold() != url_name.casefold():
        raise RuntimeError(
            "The recorded GitHub repository name does not match its URL."
        )
    return owner, url_name


def _github_repository_private(repo_info: Dict[str, Any]) -> bool:
    """Return GitHub's actual visibility from one resolved repository."""
    private = repo_info.get("private")
    if not isinstance(private, bool):
        repo = repo_info.get("repo_object")
        private = getattr(repo, "private", None)
    if not isinstance(private, bool):
        raise RuntimeError("GitHub did not report the repository visibility.")
    return private


def _record_github_repository(
    metadata: Dict[str, Any], repo_info: Dict[str, Any]
) -> None:
    """Persist the complete publication destination returned by GitHub."""
    metadata["github_repo_name"] = repo_info["repo_name"]
    metadata["github_repo_url"] = repo_info["repo_url"]
    metadata["github_repo_private"] = _github_repository_private(repo_info)


def _legacy_attempt_blocks_publication(work_dir: Path) -> bool:
    from core.autoresearch import UnfinishedAttemptError, require_no_unfinished_attempt

    try:
        require_no_unfinished_attempt(work_dir)
    except UnfinishedAttemptError as exc:
        print(f"Skipping publication. {exc}")
        return True
    return False


def _enter_workspace_run_context(stack, work_dir, *, owner, install_control=True):
    """Keep the existing lease and stop control alive through runner cleanup."""
    from core.hitl_lock import hitl_workspace_run_lease
    from core.hitl_run_control import (
        HitlRunStopControl, active_hitl_run_stop_control, activate_hitl_run_stop_control,
    )

    workspace = Path(work_dir).resolve()
    control = active_hitl_run_stop_control()
    if control is not None and control.work_dir != workspace:
        raise RuntimeError("This process already controls a different workspace run.")
    if control is None and not install_control:
        stack.enter_context(hitl_workspace_run_lease(workspace, owner=owner))
        return None
    owns_control = control is None
    if owns_control:
        control = HitlRunStopControl(workspace, uuid4().hex)
    stack.enter_context(hitl_workspace_run_lease(
        workspace, owner={**owner, "request_id": control.request_id}, reuse=True,
    ))
    if owns_control:
        stack.enter_context(activate_hitl_run_stop_control(control))
    raise_if_hitl_run_stop_requested()
    return control


def _with_hitl_workspace_run_ownership(method):
    """Hold the workspace lease around every HITL entry into the shared runner."""
    method_signature = inspect.signature(method)

    @wraps(method)
    def owned_run(self, *args, **kwargs):
        arguments = method_signature.bind(self, *args, **kwargs)
        arguments.apply_defaults()
        resources = arguments.arguments["scorer_resources"]
        hitl_interface = (
            arguments.arguments["hitl_research"]
            or arguments.arguments["hitl_autoresearch"]
            or arguments.arguments["hitl_continue_autoresearch"]
            or arguments.arguments["hitl_construct_baseline"]
        )
        if not hitl_interface:
            if resources is not None:
                raise ValueError("Scoring resources require managed HITL with native Slurm.")
            return method(self, *args, **kwargs)
        if resources is not None:
            if arguments.arguments["hitl_research"]:
                raise ValueError("Ordinary research does not use scoring resources.")
            from core.slurm_resources import ScorerResources

            resources = ScorerResources.parse(resources).to_dict()

        idea_id = str(arguments.arguments["idea_id"])
        expected_work_dir = self._hitl_workspace_for_run_ownership(
            idea_id,
            force_fresh=bool(arguments.arguments["force_fresh"]),
        )
        requested_work_dir = arguments.arguments.get("hitl_work_dir")
        if requested_work_dir is not None:
            requested_work_dir = Path(requested_work_dir).expanduser().resolve()
            if requested_work_dir != expected_work_dir:
                raise ValueError(
                    "HITL workspace does not match the workspace registered for "
                    f"idea {idea_id}."
                )
        work_dir = expected_work_dir
        arguments.arguments["hitl_work_dir"] = work_dir
        mode = (
            "continue"
            if arguments.arguments["hitl_continue_autoresearch"]
            or arguments.arguments["hitl_construct_baseline"]
            or (
                arguments.arguments["hitl_research"]
                and (work_dir / ".neurico" / "pipeline_state.json").is_file()
            )
            else "fresh"
        )
        hitl_mode = normalize_hitl_mode(arguments.arguments["hitl_mode"])
        baseline_construction = bool(arguments.arguments["hitl_construct_baseline"])
        operation = "construct_baseline" if baseline_construction else "research"
        workflow = (
            "ordinary"
            if arguments.arguments["hitl_research"] or baseline_construction
            else "autoresearch"
        )
        from core.hitl_run_control import (
            HitlRunStopControl,
            LocalCleanupPending,
            activate_hitl_run_stop_control,
            active_hitl_run_stop_control,
            require_local_cleanup,
        )

        owns_control = active_hitl_run_stop_control() is None
        with ExitStack() as stack:
            control = _enter_workspace_run_context(
                stack,
                work_dir,
                owner={
                    "idea_id": idea_id,
                    "interface": str(hitl_interface),
                    "mode": mode,
                    "operation": operation,
                    "workflow": workflow,
                    "hitl_mode": hitl_mode.value,
                    "provider": str(arguments.arguments["provider"]),
                    "compute_backend": arguments.arguments["compute_backend"],
                    "scorer_resources": resources,
                },
                install_control=not bool(arguments.arguments["hitl_research"]),
            )
            from core.native_slurm import NATIVE, managed_backend, managed_compute
            from core.pipeline_orchestrator import PipelineState
            from core.slurm_resources import uses_runtime_scorer

            PipelineState.require_compatible_workflow(work_dir, workflow)
            backend = managed_backend(work_dir, arguments.arguments["compute_backend"])
            arguments.arguments["compute_backend"] = backend
            launch_id = control.request_id if control else uuid4().hex
            # Direct Ordinary runs may inherit native Slurm from the workspace.
            # A scheduler failure must be able to wake a blocked worker.
            if backend == NATIVE and control is None:
                control = HitlRunStopControl(work_dir, launch_id)
                stack.enter_context(activate_hitl_run_stop_control(control))
            service = stack.enter_context(managed_compute(
                work_dir, launch_id, backend,
                scorer_resources=resources,
                scoring_enabled=uses_runtime_scorer(workflow, operation),
            ))
            if baseline_construction:
                from core.hitl_autoresearch import (
                    managed_baseline_construction_eligibility,
                )

                eligibility = managed_baseline_construction_eligibility(work_dir)
                if not eligibility.get("available"):
                    raise RuntimeError(str(eligibility.get("reason", "")).strip())
            # A renderer can request stop while the detached worker is still
            # waiting to acquire this lease. Honor that request before the
            # runner mutates any research state.
            raise_if_hitl_run_stop_requested()
            host_scope = ExitStack()
            arguments.arguments["_hitl_host_scope"] = host_scope
            stopped = False
            caught_stop = None
            try:
                result = method(*arguments.args, **arguments.kwargs)
            except LocalCleanupPending as error:
                # The detached launcher treats a cooperative stop as safe for
                # rollback. Never signal that if verification or recording failed.
                caught_stop = error
                raise RuntimeError(str(error)) from error
            except HitlRunStopRequested as stop:
                caught_stop = stop
            finally:
                # Stop owned manager writers before recovery and lease release,
                # even when startup or final status publication raises.
                host_scope.close()
                if service:
                    service.close()
                require_local_cleanup(work_dir)
                stopped = (
                    owns_control
                    and not isinstance(caught_stop, LocalCleanupPending)
                    and control is not None
                    and control.requested()
                    and workflow == "autoresearch"
                )
                if stopped:
                    if control.stop_reason() == "budget_exhausted":
                        from core.hitl_autoresearch import finalize_budget_exhausted_autoresearch

                        finalize_budget_exhausted_autoresearch(
                            work_dir,
                            request_id=control.request_id,
                        )
                    else:
                        from core.hitl_autoresearch import recover_interrupted_hitl_autoresearch_attempt

                        recover_interrupted_hitl_autoresearch_attempt(work_dir)
            if stopped:
                raise HitlRunStopRequested(f"HITL run stopped: {control.stop_reason()}.")
            if caught_stop is not None:
                raise caught_stop
            return result

    return owned_run


class ResearchRunner:
    """
    Runs research experiments using AI agents.
    Supports optional GitHub integration for automatic repo creation and pushing.
    """

    def __init__(
        self,
        project_root: Optional[Path] = None,
        use_github: bool = True,
        github_org: str = "",
        github_required: bool = False,
        hf_dataset: bool = False,
        hf_org: str = "",
        hf_collection: str = "",
    ):
        """
        Initialize research runner.

        Args:
            project_root: Root directory of project.
                         Defaults to parent of src/
            use_github: Whether to create GitHub repos for experiments (default: True)
            github_org: GitHub organization name (empty string = personal account)
            github_required: Fail instead of falling back when requested GitHub
                storage is unavailable. Used by detached HITL launches.
            hf_dataset: Upload selected files from results/ and datasets/
                to Hugging Face after the run (opt-in, non-fatal).
            hf_org: Hugging Face organization (empty string = token owner).
            hf_collection: Title of a Hugging Face collection in the target
                namespace to add the dataset to (empty string = none).
        """
        if github_required and not use_github:
            raise ValueError("github_required requires use_github=True.")
        if project_root is None:
            project_root = Path(__file__).parent.parent.parent

        self.project_root = Path(project_root)

        # Use workspace directory from config (config/workspace.yaml)
        config_loader = ConfigLoader()
        self.runs_dir = config_loader.get_workspace_parent_dir()
        if config_loader.should_auto_create_workspace():
            self.runs_dir.mkdir(parents=True, exist_ok=True)

        self.idea_manager = IdeaManager(resolve_ideas_dir(self.project_root))
        self.prompt_generator = PromptGenerator(self.project_root / "templates")

        # GitHub integration
        self.use_github = use_github
        self.github_required = github_required
        self.github_manager = None

        if use_github:
            if not GITHUB_AVAILABLE:
                if github_required:
                    raise RuntimeError("GitHub storage is unavailable: dependencies are missing.")
                print("⚠️  GitHub integration disabled: GitHubManager not available")
                print("   Install dependencies: pip install PyGithub GitPython")
                self.use_github = False
            elif not os.getenv("GITHUB_TOKEN"):
                if github_required:
                    raise RuntimeError("GitHub storage is unavailable: GITHUB_TOKEN is not set.")
                print("⚠️  GitHub integration disabled: GITHUB_TOKEN not set")
                print("   Set GITHUB_TOKEN environment variable or create .env file")
                self.use_github = False
            else:
                try:
                    self.github_manager = GitHubManager(
                        org_name=github_org or None,
                        require_org=github_required,
                    )
                    account_label = self.github_manager.owner_name
                    if self.github_manager.use_personal_account:
                        print(f"✅ GitHub integration enabled (personal account: {account_label})")
                    else:
                        print(f"✅ GitHub integration enabled (org: {account_label})")
                except Exception as e:
                    if github_required:
                        raise RuntimeError(
                            f"GitHub storage initialization failed: {e}"
                        ) from e
                    print(f"⚠️  GitHub integration failed: {e}")
                    self.use_github = False

        # Hugging Face dataset publication (opt-in)
        self.hf_dataset = hf_dataset
        self.hf_collection = (hf_collection or "").strip()
        self.hf_manager = None
        if hf_dataset:
            if not os.getenv("HF_TOKEN"):
                print("⚠️  Hugging Face dataset upload disabled: HF_TOKEN not set")
                print("   Set HF_TOKEN in .env (./neurico config) to enable --hf-dataset")
                self.hf_dataset = False
            else:
                try:
                    self.hf_manager = HuggingFaceManager(org_name=hf_org or None)
                    if self.hf_manager.use_personal_account:
                        print(
                            "✅ Hugging Face dataset upload enabled "
                            f"(personal namespace: {self.hf_manager.namespace})"
                        )
                    else:
                        print(
                            "✅ Hugging Face dataset upload enabled "
                            f"(org: {self.hf_manager.namespace})"
                        )
                except Exception as e:
                    print(
                        "⚠️  Hugging Face dataset upload disabled: "
                        f"{sanitize_text(str(e))}"
                    )
                    self.hf_dataset = False

    def _hitl_workspace_for_run_ownership(self, idea_id: str, *, force_fresh: bool) -> Path:
        idea = self.idea_manager.get_idea(idea_id)
        if idea is None:
            raise ValueError(f"Idea not found: {idea_id}")
        metadata = dict(idea.get("idea", {}).get("metadata", {}) or {})
        local_workspace = str(metadata.get("local_workspace", "")).strip()
        if not force_fresh and local_workspace:
            candidate = Path(local_workspace).expanduser()
            if candidate.exists():
                return candidate.resolve()
        return (self.runs_dir / idea_id).resolve()

    @_with_hitl_workspace_run_ownership
    def run_research(
        self,
        idea_id: str,
        provider: str = "claude",
        timeout: int = 3600,
        full_permissions: bool = True,
        multi_agent: bool = True,
        pause_after_resources: bool = False,
        skip_resource_finder: bool = False,
        resource_finder_timeout: int = 2700,
        use_scribe: bool = False,
        write_paper: bool = True,
        paper_style: str = None,
        paper_timeout: int = 3600,
        no_hash: bool = False,
        private: bool = False,
        force_fresh: bool = False,
        scoring_enabled: bool = False,
        benchmark_mode: bool = False,
        rule_maker_timeout: int = 1800,
        scorer_timeout: int = 600,
        bootstrap_mode: bool = False,
        manifest_trimmer_timeout: int = 300,
        autoresearch: bool = False,
        autoresearch_iterations: int = 1,
        autoresearch_history_dir: Optional[Path] = None,
        continue_autoresearch: bool = False,
        continue_recover: bool = False,
        bootstrap_autoresearch_baseline: bool = False,
        hitl_bootstrap_autoresearch_baseline: bool = False,
        proposer_timeout: int = 900,
        compute_backend: Optional[str] = None,
        hitl_research: Optional[str] = None,
        hitl_autoresearch: Optional[str] = None,
        hitl_continue_autoresearch: Optional[str] = None,
        hitl_construct_baseline: Optional[str] = None,
        hitl_manager_port: int = 7890,
        hitl_manager_no_browser: bool = False,
        hitl_host: Optional[Any] = None,
        hitl_mode: str = "full",
        focused_autoresearch: Optional[bool] = None,
        hitl_work_dir: Optional[Path] = None,
        proposal_mode_config: Optional[ProposalModeConfig] = None,
        planning_mode_config: Optional[PlanningModeConfig] = None,
        time_limit_seconds: Optional[int] = None,
        workspace_mode: Optional[str] = None,
        _hitl_host_scope: Optional[ExitStack] = None,
        scorer_resources: Optional[Dict[str, Any]] = None,
        acknowledge_legacy_outputs: bool = False,
    ) -> Dict[str, Any]:
        """
        Execute research for a given idea.

        If GitHub integration is enabled, creates a GitHub repository,
        clones it, runs research there, and pushes results.

        Args:
            idea_id: Unique identifier of the idea
            provider: AI provider (claude, codex, agy)
            timeout: Maximum execution time in seconds (for experiment runner)
            full_permissions: Allow full permissions to CLI agents (default: False)
            multi_agent: Use multi-agent pipeline (default: True)
            pause_after_resources: Pause for human review after resource finding (default: False)
            skip_resource_finder: Skip resource finder stage (default: False)
            resource_finder_timeout: Timeout for resource finder in seconds (default: 45 min)
            use_scribe: Use scribe for notebook integration (default: False, raw CLI)
            write_paper: Generate paper draft after experiments (default: False)
            benchmark_mode: Treat the supplied workspace artifact and scorer as
                the completion contract instead of requiring REPORT.md.
            paper_style: Paper template style (neurips, icml, acl, ams). None = auto-detect from domain
            paper_timeout: Timeout for paper writing in seconds
            force_fresh: Ignore existing local workspace and start a new run from scratch
            hitl_research: Human interface for a manager-driven ordinary research
                run: ``web`` or ``cli``.
            hitl_autoresearch: Human interface for fresh HITL AutoResearch:
                ``web`` or ``cli``.
            hitl_continue_autoresearch: Human interface for continuing an
                existing HITL AutoResearch workspace: ``web`` or ``cli``.
            hitl_construct_baseline: Human interface for constructing a managed
                AutoResearch baseline from completed Ordinary research.
            hitl_work_dir: Authoritative workspace selected by the HITL launcher.
                Internal to managed execution; GitHub publication cannot replace it.
            proposal_mode_config: Normalized proposal-generation policy for managed
                HITL AutoResearch. Internal to managed execution.
            planning_mode_config: Normalized planning policy for managed HITL
                AutoResearch. Internal to managed execution.
            workspace_mode: Optional dependency-layout selection. ``native`` keeps
                the historical root project; ``embedded`` isolates NeuriCo-owned
                dependencies from an externally owned workspace root.

        Returns:
            Dictionary with:
            - work_dir: Path where research was conducted
            - github_url: GitHub repo URL (if GitHub enabled)
            - success: Boolean indicating if execution succeeded
            - hf_dataset: Upload outcome when Hugging Face publication was attempted

        Raises:
            ValueError: If idea not found or invalid
        """
        check_scribe_provider(provider, use_scribe)
        print(f"🚀 Starting research: {idea_id}")
        print(f"   Provider: {provider}")
        print(f"   GitHub: {'Enabled' if self.use_github else 'Disabled'}")
        compute_backend = normalize_compute_backend(compute_backend)
        print(f"   Compute backend: {compute_backend}")
        hitl_modes = {
            "--hitl-research": hitl_research,
            "--hitl-autoresearch": hitl_autoresearch,
            "--hitl-continue-autoresearch": hitl_continue_autoresearch,
            "managed baseline construction": hitl_construct_baseline,
        }
        invalid_hitl_modes = [
            name for name, mode in hitl_modes.items() if mode not in {None, "web", "cli"}
        ]
        if invalid_hitl_modes:
            raise ValueError("HITL mode must be 'web' or 'cli'.")
        selected_hitl_modes = [name for name, mode in hitl_modes.items() if mode]
        if len(selected_hitl_modes) > 1:
            raise ValueError("Choose one HITL entry mode: " + ", ".join(selected_hitl_modes))
        if focused_autoresearch is not None and type(focused_autoresearch) is not bool:
            raise TypeError("focused_autoresearch must be a Boolean when supplied.")
        if focused_autoresearch is not None and not (
            hitl_research or hitl_autoresearch or hitl_continue_autoresearch
        ):
            raise ValueError(
                "Focused mode is valid only for managed Ordinary research or HITL AutoResearch."
            )
        hitl = (
            hitl_research
            or hitl_autoresearch
            or hitl_continue_autoresearch
            or hitl_construct_baseline
        )
        selected_proposal_mode = require_managed_autoresearch_proposal_mode(
            normalize_proposal_mode_config(proposal_mode_config),
            managed_autoresearch=bool(
                hitl_autoresearch or hitl_continue_autoresearch
            ),
        )
        selected_planning_mode = require_managed_autoresearch_planning_mode(
            normalize_planning_mode_config(planning_mode_config),
            managed_autoresearch=bool(
                hitl_autoresearch or hitl_continue_autoresearch
            ),
        )
        if hitl_work_dir is not None and not hitl:
            raise ValueError("hitl_work_dir is valid only with a managed research entry mode.")
        selected_hitl_mode = normalize_hitl_mode(hitl_mode)
        if selected_hitl_mode is HitlMode.AUTO and not hitl:
            raise ValueError("--auto is valid only with a managed research entry mode.")
        if selected_hitl_mode is HitlMode.AUTO and pause_after_resources:
            raise ValueError(
                "--pause-after-resources is not supported in Auto HITL because it is a "
                "direct human checkpoint."
            )
        if hitl_research and pause_after_resources:
            raise ValueError(
                "--pause-after-resources is not supported in managed ordinary research; "
                "use the manager review instead."
            )
        if hitl and provider not in HITL_MANAGER_PROVIDERS:
            raise ValueError(
                "Managed research requires Claude, Codex or Antigravity so its workers and "
                "manager use the same backend."
            )
        if hitl_research:
            incompatible = [
                name
                for name, enabled in (
                    ("--enable-scoring", scoring_enabled),
                    ("--bootstrap-rule-maker", bootstrap_mode),
                    ("--autoresearch", autoresearch),
                    ("--continue-autoresearch", continue_autoresearch),
                    ("--bootstrap-autoresearch-baseline", bootstrap_autoresearch_baseline),
                    (
                        "--hitl-bootstrap-autoresearch-baseline",
                        hitl_bootstrap_autoresearch_baseline,
                    ),
                )
                if enabled
            ]
            if incompatible:
                raise ValueError(
                    "--hitl-research selects ordinary research and cannot be combined with "
                    + ", ".join(incompatible)
                + "."
            )
        if hitl_construct_baseline:
            incompatible = [
                name
                for name, enabled in (
                    ("--pause-after-resources", pause_after_resources),
                    ("--enable-scoring", scoring_enabled),
                    ("--bootstrap-rule-maker", bootstrap_mode),
                    ("--autoresearch", autoresearch),
                    ("--continue-autoresearch", continue_autoresearch),
                    ("--bootstrap-autoresearch-baseline", bootstrap_autoresearch_baseline),
                    (
                        "--hitl-bootstrap-autoresearch-baseline",
                        hitl_bootstrap_autoresearch_baseline,
                    ),
                )
                if enabled
            ]
            if incompatible:
                raise ValueError(
                    "Managed baseline construction cannot be combined with "
                    + ", ".join(incompatible)
                    + "."
                )
        if hitl and not multi_agent:
            raise ValueError("Managed research requires the multi-agent pipeline.")
        if acknowledge_legacy_outputs and not continue_recover:
            raise ValueError("--acknowledge-legacy-outputs requires --continue-recover.")
        if continue_recover and not continue_autoresearch:
            raise ValueError(
                "--continue-recover only applies with --continue-autoresearch."
            )
        if hitl_autoresearch:
            if autoresearch or continue_autoresearch:
                raise ValueError(
                    "--hitl-autoresearch already selects fresh AutoResearch; do not add "
                    "--autoresearch or --continue-autoresearch."
                )
            autoresearch = True
        if hitl_continue_autoresearch:
            if autoresearch or continue_autoresearch:
                raise ValueError(
                    "--hitl-continue-autoresearch already selects continuation; do not add "
                    "--autoresearch or --continue-autoresearch."
                )
            continue_autoresearch = True
        if hitl:
            print(f"   HITL: enabled ({hitl})")
            print(f"   HITL mode: {selected_hitl_mode.value}")
        autoresearch_modes = [
            name
            for name, enabled in (
                ("--autoresearch", autoresearch),
                ("--continue-autoresearch", continue_autoresearch),
                ("--bootstrap-autoresearch-baseline", bootstrap_autoresearch_baseline),
                ("--hitl-bootstrap-autoresearch-baseline", hitl_bootstrap_autoresearch_baseline),
                ("managed baseline construction", bool(hitl_construct_baseline)),
            )
            if enabled
        ]
        if len(autoresearch_modes) > 1:
            raise ValueError(
                "Choose at most one AutoResearch entry mode: " + ", ".join(autoresearch_modes)
            )
        if autoresearch and not scoring_enabled:
            print("   AutoResearch requires scoring; enabling scoring mode.")
            scoring_enabled = True
        if continue_autoresearch:
            print("   Continue AutoResearch: enabled")
        if bootstrap_autoresearch_baseline:
            print("   Bootstrap AutoResearch baseline: enabled")
        print("=" * 80)

        if time_limit_seconds is not None and not (hitl and not hitl_research):
            raise ValueError("A run time limit is supported only for managed AutoResearch.")

        # Load idea
        idea = self.idea_manager.get_idea(idea_id)
        if idea is None:
            raise ValueError(f"Idea not found: {idea_id}")
        attach_runtime_compute_backend(idea, compute_backend)

        idea_spec = idea.get("idea", {})
        title = idea_spec.get("title", "Untitled Research")

        # Resolve paper style: explicit user choice > domain config default
        # (get_domain_paper_style falls back to config's default_paper_style)
        if paper_style is None:
            domain = idea_spec.get("domain", "general")
            paper_style = ConfigLoader().get_domain_paper_style(domain)

        if hitl and not hitl_research:
            if type(autoresearch_iterations) is not int or autoresearch_iterations < 0:
                raise ValueError("AutoResearch iterations must be a non-negative integer.")
            from core.hitl_run_control import active_hitl_run_stop_control

            control = active_hitl_run_stop_control()
            if control is None:
                raise RuntimeError("Managed AutoResearch requires active run control.")
            if not Path(hitl_work_dir).is_dir():
                raise ValueError(f"HITL workspace does not exist: {hitl_work_dir}")
            constraints = idea_spec.get("constraints", {})
            if not isinstance(constraints, dict):
                raise ValueError("Idea constraints must be an object.")
            from core.hitl_autoresearch import finalize_previous_budget_exhaustion_if_needed

            finalize_previous_budget_exhaustion_if_needed(
                Path(hitl_work_dir),
                current_request_id=control.request_id,
            )
            control.configure_budget(time_limit_seconds)
            raise_if_hitl_run_stop_requested()

        # Update status
        self.idea_manager.update_status(idea_id, "in_progress")

        def check_workspace_before_setup(workspace: Optional[Path]) -> Optional[Dict[str, Any]]:
            """Resolve legacy interruptions before a pull or any workspace writes."""
            if hitl:
                return None
            from core.autoresearch import (
                legacy_history_root, recover_autoresearch_workspace, require_no_unfinished_attempt,
            )

            if not continue_autoresearch:
                if workspace is not None:
                    require_no_unfinished_attempt(workspace)
                return None
            try:
                if workspace is None or not (workspace / ".git").exists():
                    raise ValueError(
                        "AutoResearch continuation requires an existing workspace with Git history. "
                        "Restore the original workspace before retrying."
                    )
                legacy_history_root(workspace, autoresearch_history_dir, continuing=True)
                if continue_recover:
                    recover_autoresearch_workspace(
                        idea, workspace, acknowledge_legacy_outputs=acknowledge_legacy_outputs,
                    )
                else:
                    require_no_unfinished_attempt(workspace)
            except Exception as exc:
                # No setup, agent, or publication should run on a failed recovery.
                print(f"\n❌ Continue AutoResearch error: {exc}")
                return {
                    "success": False, "work_dir": workspace, "github_url": None,
                    "autoresearch": None, "error": str(exc),
                }
            return None

        # Setup working directory. HITL launchers select the authoritative local
        # workspace before the run; GitHub is only an optional publication target.
        github_url = None
        github_repo = None

        if hitl_work_dir is not None:
            work_dir = Path(hitl_work_dir).resolve()
            if not work_dir.exists() or not work_dir.is_dir():
                raise ValueError(f"HITL workspace does not exist: {work_dir}")
            is_resuming = (work_dir / ".neurico" / "pipeline_state.json").exists()
            print(f"\n✅ Using authoritative HITL workspace: {work_dir}\n")

            if self.use_github and self.github_manager:
                try:
                    metadata = idea_spec.setdefault("metadata", {})
                    repo_name = str(metadata.get("github_repo_name", "")).strip()
                    repo_info = None
                    recorded_repo = _recorded_github_repository(metadata)
                    if recorded_repo is not None:
                        recorded_owner, repo_name = recorded_repo
                        configured_owner = str(self.github_manager.owner_name or "").strip()
                        if configured_owner.casefold() != recorded_owner.casefold():
                            raise RuntimeError(
                                "The recorded GitHub repository belongs to "
                                f"'{recorded_owner}', but NeuriCo is configured for "
                                f"'{configured_owner or '<unknown>'}'."
                            )
                        try:
                            repo_info = self.github_manager.get_research_repo(repo_name)
                        except UnknownObjectException as e:
                            if e.status != 404:
                                raise
                            recorded_private = metadata.get("github_repo_private")
                            if not isinstance(recorded_private, bool):
                                raise RuntimeError(
                                    "The recorded GitHub repository is unavailable and "
                                    "its previous visibility was not recorded."
                                ) from e
                            repo_info = self.github_manager.create_research_repo(
                                idea_id=idea_id,
                                title=title,
                                description=idea_spec.get("hypothesis", ""),
                                private=recorded_private,
                                domain=idea_spec.get("domain", "research"),
                                provider=provider,
                                no_hash=no_hash,
                                hypothesis=idea_spec.get("hypothesis", ""),
                                auto_init=False,
                                exact_repo_name=repo_name,
                            )
                    elif repo_name:
                        try:
                            repo_info = self.github_manager.get_research_repo(repo_name)
                        except UnknownObjectException as e:
                            if e.status != 404:
                                raise
                            raise RuntimeError(
                                "The recorded GitHub repository is unavailable and "
                                "has no canonical repository URL."
                            ) from e
                    if repo_info is None:
                        repo_info = self.github_manager.create_research_repo(
                            idea_id=idea_id,
                            title=title,
                            description=idea_spec.get("hypothesis", ""),
                            private=private,
                            domain=idea_spec.get("domain", "research"),
                            provider=provider,
                            no_hash=no_hash,
                            hypothesis=idea_spec.get("hypothesis", ""),
                            auto_init=False,
                        )
                    github_url = repo_info["repo_url"]
                    _record_github_repository(metadata, repo_info)
                    idea_path = self.idea_manager.get_idea_path(idea_id)
                    with open(idea_path, "w", encoding="utf-8") as f:
                        yaml.dump(
                            without_runtime_compute_backend(idea),
                            f,
                            default_flow_style=False,
                            sort_keys=False,
                        )
                    from core.autoresearch import CheckpointManager

                    CheckpointManager(work_dir)
                    self.github_manager.attach_remote(work_dir, repo_info["clone_url"])
                    print("✅ GitHub storage attached to the HITL workspace")
                    print(f"   URL: {github_url}\n")
                except Exception as e:
                    if self.github_required:
                        raise RuntimeError(f"GitHub storage setup failed: {e}") from e
                    print(f"\n⚠️  GitHub storage setup failed: {e}")
                    print("   Continuing in the authoritative HITL workspace\n")
                    self.use_github = False

        elif self.use_github and self.github_manager:
            # Check if workspace already exists from submission
            # Try to get repo_name from metadata (new method with short names)
            repo_name = idea_spec.get("metadata", {}).get("github_repo_name")
            # Recovery can reset tracked files. A recorded repository name must
            # never redirect continuation to an older idea-ID workspace.
            existing_workspace = self.github_manager.get_workspace_path(
                idea_id, repo_name, allow_idea_id_fallback=not continue_autoresearch,
            )

            failure = check_workspace_before_setup(existing_workspace)
            if failure is not None:
                return failure

            if existing_workspace:
                print(f"\n✅ Using existing workspace from submission")
                print(f"   Local: {existing_workspace}")

                # A pull can overwrite ignored weights before continuation backs them up.
                if not continue_autoresearch:
                    try:
                        self.github_manager.pull_latest(existing_workspace)
                    except Exception as e:
                        print(f"   ⚠️  Could not pull latest changes: {e}")
                        print(f"   Continuing with local version...")

                work_dir = existing_workspace
                is_resuming = (work_dir / ".neurico" / "pipeline_state.json").exists()

                # Get GitHub URL from remote
                try:
                    from git import Repo as GitRepo

                    repo = GitRepo(existing_workspace)
                    from core.github_manager import strip_url_credentials

                    github_url = strip_url_credentials(
                        list(repo.remote("origin").urls)[0]
                    ).replace(".git", "")
                    print(f"   URL: {github_url}\n")
                except Exception as e:
                    print(f"   ⚠️  Could not get GitHub URL: {e}\n")

            else:
                # Create new GitHub repository (backward compatibility)
                print(f"\n⚠️  No existing workspace found. Creating new GitHub repository...")
                print(f"   (Tip: Use submit.py to create workspace before running)\n")

                from core.autoresearch import UnfinishedAttemptError, require_no_unfinished_attempt

                try:
                    domain = idea_spec.get("domain", "research")
                    repo_info = self.github_manager.create_research_repo(
                        idea_id=idea_id,
                        title=title,
                        description=idea_spec.get("hypothesis", ""),
                        private=private,
                        domain=domain,
                        provider=provider,
                        no_hash=no_hash,
                        hypothesis=idea_spec.get("hypothesis", ""),
                        model=os.environ.get(MODEL_ENV_VAR),
                    )

                    github_url = repo_info["repo_url"]
                    github_repo = repo_info["repo_object"]
                    # Cloning replaces any existing destination.
                    require_no_unfinished_attempt(repo_info["local_path"])

                    # Store repo_name in idea metadata
                    idea["idea"]["metadata"] = idea["idea"].get("metadata", {})
                    _record_github_repository(idea["idea"]["metadata"], repo_info)

                    # Save updated metadata
                    idea_path = self.idea_manager.get_idea_path(idea_id)
                    with open(idea_path, "w", encoding="utf-8") as f:
                        yaml.dump(
                            without_runtime_compute_backend(idea),
                            f,
                            default_flow_style=False,
                            sort_keys=False,
                        )

                    # Clone repository
                    repo = self.github_manager.clone_repo(
                        repo_info["clone_url"], repo_info["local_path"]
                    )

                    # Add research metadata
                    self.github_manager.add_research_metadata(
                        repo_info["local_path"],
                        without_runtime_compute_backend(idea),
                    )

                    # Commit metadata
                    self.github_manager.commit_and_push(
                        repo_info["local_path"], "Initialize research project with metadata"
                    )

                    work_dir = repo_info["local_path"]
                    is_resuming = False
                    print(f"\n✅ Working in GitHub repository")
                    print(f"   URL: {github_url}")
                    print(f"   Local: {work_dir}\n")

                except UnfinishedAttemptError:
                    raise
                except Exception as e:
                    print(f"\n⚠️  GitHub setup failed: {e}")
                    print("   Falling back to local execution\n")
                    self.use_github = False
                    # Fall through to local setup below

        if hitl_work_dir is None and not self.use_github:
            existing_workspace = idea.get("idea", {}).get("metadata", {}).get("local_workspace")

            reuse_workspace = bool(existing_workspace) and (
                continue_autoresearch or (not force_fresh and Path(existing_workspace).exists())
            )
            work_dir = Path(existing_workspace) if reuse_workspace else self.runs_dir / idea_id
            failure = check_workspace_before_setup(work_dir)
            if failure is not None:
                return failure

            if reuse_workspace:
                is_resuming = (work_dir / ".neurico" / "pipeline_state.json").exists()
                print(f"\n✅ Using existing workspace: {work_dir}\n")
            else:
                work_dir.mkdir(parents=True, exist_ok=True)
                is_resuming = False

                # Persist workspace path in idea metadata for future runs
                idea.setdefault("idea", {}).setdefault("metadata", {})["local_workspace"] = str(
                    work_dir
                )
                idea_path = self.idea_manager.get_idea_path(idea_id)
                with open(idea_path, "w", encoding="utf-8") as f:
                    yaml.dump(
                        without_runtime_compute_backend(idea),
                        f,
                        default_flow_style=False,
                        sort_keys=False,
                    )

                print(f"📁 Working directory: {work_dir}\n")

        if not hitl and (autoresearch or bootstrap_autoresearch_baseline):
            from core.autoresearch import legacy_history_root

            legacy_history_root(work_dir, autoresearch_history_dir, continuing=False)

        active_workspace_mode = configure_workspace_mode(work_dir, workspace_mode)
        print(f"   Workspace mode: {active_workspace_mode.value}")

        if (
            (continue_autoresearch and autoresearch_iterations != 0)
            or bootstrap_mode
            or bootstrap_autoresearch_baseline
            or hitl_bootstrap_autoresearch_baseline
            or bool(hitl_construct_baseline)
        ):
            reject_ambiguous_root_venv(work_dir)

        if hitl and not hitl_research:
            # Metadata above is persisted from the original idea. Downstream
            # workers receive research constraints without YAML run policy.
            from copy import deepcopy

            idea = deepcopy(idea)
            idea_spec = idea.get("idea", {})
            constraints = idea_spec.get("constraints", {})
            constraints.pop("time_limit", None)
            constraints.pop("time", None)

        preserve_initial_inputs = False
        if hitl_research:
            from core.pipeline_orchestrator import ResearchPipelineOrchestrator

            preserve_initial_inputs = ResearchPipelineOrchestrator(
                work_dir=work_dir,
                managed_initial_run=True,
                hitl_mode=selected_hitl_mode,
                focused_autoresearch=focused_autoresearch,
            ).prepare_initial_resume()
        elif hitl and (autoresearch or continue_autoresearch):
            from core.hitl_autoresearch import (
                initial_publication_requires_resume,
                prepare_initial_hitl_resume,
            )

            # Finish an interrupted initial publication even for direct callers
            # that selected continue because the root already exists.
            if initial_publication_requires_resume(work_dir):
                continue_autoresearch = False
                autoresearch = True
            if autoresearch:
                preserve_initial_inputs = prepare_initial_hitl_resume(
                    work_dir,
                    focused_autoresearch=focused_autoresearch,
                )

        recovered_hitl_attempt = None
        if hitl and continue_autoresearch:
            # Recovery can restore the private HITL manager database. Do it before
            # the host starts accepting conversation messages against that state.
            from core.hitl_autoresearch import recover_interrupted_hitl_autoresearch_attempt

            recovered_hitl_attempt = recover_interrupted_hitl_autoresearch_attempt(work_dir)

        if recovered_hitl_attempt is not None and recovered_hitl_attempt.recovery_classification in {
            "pending_worker_request",
            "frontier_decision_transition",
            "proposal_preparation_transition",
        }:
            preserve_initial_inputs = True

        # The workspace is now final and any interrupted attempt is recovered.
        # Remove stored Git credentials before any agent can start, whether or
        # not workspace setup below runs (a preserved resume skips it).
        self._remove_workspace_remote_credentials(work_dir)

        if not hitl_construct_baseline:
            # Runtime-private logs remain available during recovery. Public
            # workspace scaffolding must not change a reviewed boundary.
            (work_dir / "logs").mkdir(parents=True, exist_ok=True)

            # Initialize public scaffolding and copy workspace resources only
            # when runtime does not own an exact reviewed boundary.
            if not preserve_initial_inputs:
                (work_dir / "results").mkdir(parents=True, exist_ok=True)
                (work_dir / "artifacts").mkdir(parents=True, exist_ok=True)
                # Only create notebooks/ when using scribe
                if use_scribe:
                    (work_dir / "notebooks").mkdir(parents=True, exist_ok=True)
                self._copy_workspace_resources(
                    work_dir, compute_backend=compute_backend, update_gitignore=not continue_recover,
                )

            # Stage user-declared local resources (datasets, functions) into the
            # workspace and rewrite their paths workspace-relative, so no agent
            # ever depends on host paths. Hard error if a declared path is gone.
            if preserve_initial_inputs:
                # Reconnect the saved contract without refreshing reviewed files
                # from host-side sources. Integrity checks still use the submitted idea.
                from core.local_resources import staged_function_mismatches

                issues = staged_function_mismatches(work_dir, idea)
                if issues:
                    raise RuntimeError(
                        "Cannot resume reviewed initial inputs: " + "; ".join(issues)
                    )
                stage_local_resources(
                    work_dir,
                    idea,
                    preserve_existing=True,
                    write_workspace_contract=not (hitl and not hitl_research),
                )
            elif continue_recover:
                # Use the recovered inputs without changing the scored checkpoint.
                stage_local_resources(
                    work_dir, idea, write_workspace_contract=False, recovered_checkpoint=True,
                )
            else:
                # Keep post-run publication metadata out of the scored idea.yaml
                # when re-staging local resources for a published checkpoint.
                published_dataset = (idea_spec.get("metadata") or {}).get("hf_dataset_url")
                stage_local_resources(
                    work_dir,
                    idea,
                    write_workspace_contract=not (continue_autoresearch and published_dataset),
                )

        if hitl:
            from core.hitl_lock import select_hitl_manager_provider
            from core.hitl_manager_inbox import HitlManagerInbox
            from core.hitl_runtime_state import HitlRuntimeState

            # Recovery may restore an older runtime.json. Record the selected
            # run backend after recovery and before the manager starts.
            select_hitl_manager_provider(work_dir, provider)
            runtime_state = HitlRuntimeState(work_dir)
            runtime_state.bind_task_context(idea, prepare_run=not preserve_initial_inputs)
            guard_scope = runtime_state.workspace_guard_scope()
            runtime_state.set_workspace_guard_scope(
                runtime_private_roots=guard_scope["runtime_private_roots"],
                immutable_resource_roots=sorted(
                    set(guard_scope["immutable_resource_roots"])
                    | set(staged_immutable_resource_roots(idea))
                ),
            )
            adoption = runtime_state.adopt_hitl_mode(selected_hitl_mode.value)
            stale_reply_key = str(
                adoption.get("discard_resolution_reply_for", "")
            ).strip()
            if stale_reply_key:
                HitlManagerInbox(work_dir).discard_resolution_reply(stale_reply_key)
            if hitl_host is None:
                from core.hitl_manager_host import HitlManagerHost
                from interactive.manager import load_config as load_manager_config

                hitl_host = HitlManagerHost(
                    work_dir=work_dir,
                    config=load_manager_config(),
                    interface="headless",
                    project_root=self.project_root,
                    title=title,
                )
                # Managed entry always supplies its cleanup scope. Register
                # immediately after successful startup, before provider setup.
                assert _hitl_host_scope is not None
                hitl_host.start()
                _hitl_host_scope.callback(hitl_host.stop)
            set_manager_provider = getattr(hitl_host.manager, "set_provider", None)
            if not callable(set_manager_provider):
                raise RuntimeError("The HITL host cannot select a manager backend.")
            set_manager_provider(provider)

        if hitl_construct_baseline:
            success = False
            baseline_result: Dict[str, Any] = {}
            hitl_stop_requested = False
            github_publication: Optional[Dict[str, Any]] = None
            try:
                from core.hitl_autoresearch import construct_managed_baseline

                node_result = construct_managed_baseline(
                    idea=idea,
                    idea_id=idea_id,
                    work_dir=work_dir,
                    templates_dir=self.project_root / "templates",
                    provider=provider,
                    full_permissions=full_permissions,
                    rule_maker_timeout=None,
                    scorer_timeout=None,
                    manifest_trimmer_timeout=manifest_trimmer_timeout,
                    autoresearch_history_dir=autoresearch_history_dir,
                    hitl_mode=selected_hitl_mode,
                    prepare_workspace=lambda baseline_work_dir: self._copy_workspace_resources(
                        baseline_work_dir,
                        compute_backend=compute_backend,
                    ),
                    manager=hitl_host.manager,
                    channel=hitl_host.channel,
                    manager_config=hitl_host.manager.config,
                )
                baseline_result = {
                    "success": node_result.success,
                    "mode": node_result.mode,
                    "current_best_sha": node_result.current_best_sha,
                    "reason": node_result.reason,
                }
                success = node_result.success
            except HitlRunStopRequested:
                hitl_stop_requested = True
                raise
            except Exception as e:
                print(f"\n❌ Managed baseline construction error: {e}")
                success = False
            finally:
                github_publication = self._finalize_research(
                    idea_id,
                    work_dir,
                    github_url,
                    title,
                    provider,
                    success,
                    push_existing=hitl_work_dir is not None,
                    autoresearch=True,
                    publish_github=not hitl_stop_requested,
                )

            result = self._research_result(work_dir, github_url, success)
            result["construct_baseline"] = baseline_result
            result["github_publication"] = github_publication
            return result

        if continue_autoresearch:
            success = False
            hitl_stop_requested = False
            pipeline_result: Dict[str, Any] = {}
            github_publication: Optional[Dict[str, Any]] = None
            try:
                if hitl:
                    from core.hitl_autoresearch import continue_hitl_autoresearch

                    pipeline_result = continue_hitl_autoresearch(
                        idea=idea,
                        idea_id=idea_id,
                        work_dir=work_dir,
                        templates_dir=self.project_root / "templates",
                        provider=provider,
                        full_permissions=full_permissions,
                        scorer_timeout=None,
                        iterations=autoresearch_iterations,
                        autoresearch_history_dir=autoresearch_history_dir,
                        proposer_timeout=None,
                        comment_timeout=None,
                        manager=hitl_host.manager,
                        channel=hitl_host.channel,
                        manager_config=hitl_host.manager.config,
                        recovered_attempt=recovered_hitl_attempt,
                        hitl_mode=selected_hitl_mode,
                        proposal_mode_config=selected_proposal_mode,
                        planning_mode_config=selected_planning_mode,
                    )
                else:
                    from core.autoresearch import continue_from_current_best

                    pipeline_result = continue_from_current_best(
                        idea=idea,
                        idea_id=idea_id,
                        work_dir=work_dir,
                        templates_dir=self.project_root / "templates",
                        provider=provider,
                        full_permissions=full_permissions,
                        scorer_timeout=scorer_timeout,
                        iterations=autoresearch_iterations,
                        autoresearch_history_dir=autoresearch_history_dir,
                        proposer_timeout=proposer_timeout,
                        comment_timeout=timeout,
                    )
                success = pipeline_result.get("success", False)

                if write_paper and success:
                    self._run_paper_writer_stage(
                        idea=idea,
                        work_dir=work_dir,
                        provider=provider,
                        paper_style=paper_style,
                        paper_timeout=None if hitl else paper_timeout,
                        full_permissions=full_permissions,
                        hitl_enabled=bool(hitl),
                    )
            except HitlRunStopRequested:
                hitl_stop_requested = True
                raise
            except Exception as e:
                print(f"\n❌ Continue AutoResearch error: {e}")
                success = False
            finally:
                # Legacy validation can fail after recovery cleared the attempt marker.
                github_publication = self._finalize_research(
                    idea_id,
                    work_dir,
                    github_url,
                    title,
                    provider,
                    success,
                    push_existing=hitl_work_dir is not None,
                    autoresearch=True,
                    publish_github=not hitl_stop_requested and (bool(hitl) or success),
                )

            result = self._research_result(work_dir, github_url, success)
            result["autoresearch"] = pipeline_result.get("autoresearch")
            result["github_publication"] = github_publication
            return result

        if bootstrap_autoresearch_baseline or hitl_bootstrap_autoresearch_baseline:
            success = False
            baseline_result: Dict[str, Any] = {}
            github_publication: Optional[Dict[str, Any]] = None
            try:
                bootstrap_args = dict(
                    idea=idea,
                    idea_id=idea_id,
                    work_dir=work_dir,
                    templates_dir=self.project_root / "templates",
                    provider=provider,
                    full_permissions=full_permissions,
                    rule_maker_timeout=rule_maker_timeout,
                    scorer_timeout=scorer_timeout,
                    manifest_trimmer_timeout=manifest_trimmer_timeout,
                    autoresearch_history_dir=autoresearch_history_dir,
                    prepare_workspace=lambda bootstrap_work_dir: self._copy_workspace_resources(
                        bootstrap_work_dir,
                        compute_backend=compute_backend,
                    ),
                )
                if hitl_bootstrap_autoresearch_baseline:
                    # Seed a manager-driven AutoResearch frontier root; continue
                    # it later with the HITL web/CLI interfaces or
                    # --hitl-continue-autoresearch under the selected mode.
                    from core.hitl_autoresearch import construct_bootstrap_hitl_baseline

                    node_result = construct_bootstrap_hitl_baseline(**bootstrap_args)
                    baseline_result = {
                        "success": node_result.success,
                        "mode": node_result.mode,
                        "current_best_sha": node_result.current_best_sha,
                        "reason": node_result.reason,
                    }
                else:
                    from core.autoresearch import construct_bootstrap_initial_node

                    baseline_result = construct_bootstrap_initial_node(**bootstrap_args)
                success = baseline_result.get("success", False)
            except Exception as e:
                print(f"\n❌ Bootstrap AutoResearch baseline error: {e}")
                success = False
            finally:
                github_publication = self._finalize_research(
                    idea_id,
                    work_dir,
                    github_url,
                    title,
                    provider,
                    success,
                    push_existing=hitl_work_dir is not None,
                    autoresearch=True,
                )

            result = self._research_result(work_dir, github_url, success)
            result["bootstrap_autoresearch_baseline"] = baseline_result
            if hitl or github_publication is not None:
                result["github_publication"] = github_publication
            return result

        # Choose execution mode: multi-agent pipeline or legacy monolithic
        if multi_agent:
            print()
            if bootstrap_mode:
                print("🔀 Using MULTI-AGENT pipeline (BOOTSTRAP MODE)")
                print("   Stage B1: Workspace Manifest (mechanical scan + trimmer agent)")
                print("   Stage B2: Bootstrap Rule Maker (writes scoring/ artifact protocol)")
                print("   Stage B3: Scorer (executes scoring/eval.py)")
            elif scoring_enabled:
                print("🔀 Using MULTI-AGENT pipeline (SCORING MODE)")
                print("   Stage 1: Resource Finder (literature review, datasets, code)")
                print("   Stage 2: Rule Maker (writes scoring/ artifact protocol)")
                print("   Stage 3: Experiment Runner (with sealed scoring/ inputs)")
                print("   Stage 4: Scorer (executes scoring/eval.py)")
                if autoresearch:
                    print(
                        f"   AutoResearch: {autoresearch_iterations} iteration(s) after initial scorer"
                    )
            else:
                print("🔀 Using MULTI-AGENT pipeline")
                print("   Stage 1: Resource Finder (literature review, datasets, code)")
                print("   Stage 2: Experiment Runner (implementation, experiments, analysis)")
            print()

            # Use pipeline orchestrator
            from core.pipeline_orchestrator import ResearchPipelineOrchestrator

            orchestrator = ResearchPipelineOrchestrator(
                work_dir=work_dir,
                templates_dir=self.project_root / "templates",
                hitl_manager=hitl_host.manager if hitl_host else None,
                hitl_channel=hitl_host.channel if hitl_host else None,
                hitl_manager_config=hitl_host.manager.config if hitl_host else None,
                managed_initial_run=bool(hitl_research),
                hitl_mode=selected_hitl_mode,
                focused_autoresearch=(
                    focused_autoresearch if hitl_research else None
                ),
            )
            success = False
            hitl_stop_requested = False
            github_publication: Optional[Dict[str, Any]] = None
            pipeline_result = {}

            # If resuming into an existing workspace, check which stages already completed
            # and skip them — read pipeline_state.json directly rather than relying on
            # resume_pipeline() which is not wired up for production use.
            if is_resuming and not skip_resource_finder:
                state_file = work_dir / ".neurico" / "pipeline_state.json"
                try:
                    import json as _json

                    with open(state_file, "r", encoding="utf-8") as _f:
                        _state = _json.load(_f)
                    rf_stage = _state.get("stages", {}).get("resource_finder", {})
                    if rf_stage.get("status") == "completed" and rf_stage.get("success"):
                        print("⏭️  Resource finder already completed — skipping.")
                        skip_resource_finder = True
                except Exception:
                    pass  # Unreadable state file — run all stages normally

            try:
                if autoresearch:
                    if hitl:
                        from core.hitl_autoresearch import (
                            continue_hitl_autoresearch,
                            run_fresh_hitl_autoresearch_initial_node,
                        )
                    else:
                        from core.autoresearch import (
                            construct_fresh_initial_node,
                            continue_from_current_best,
                        )

                    print()
                    print("=" * 80)
                    print("🔁 STAGE: AutoResearch Initial Node")
                    print("=" * 80)
                    print()

                    initial_args = {
                        "idea": idea,
                        "work_dir": work_dir,
                        "templates_dir": self.project_root / "templates",
                        "provider": provider,
                        "pause_after_resources": pause_after_resources,
                        "skip_resource_finder": skip_resource_finder,
                        "resource_finder_timeout": None if hitl else resource_finder_timeout,
                        "experiment_runner_timeout": None if hitl else timeout,
                        "full_permissions": full_permissions,
                        "use_scribe": use_scribe,
                        "rule_maker_timeout": None if hitl else rule_maker_timeout,
                        "scorer_timeout": None if hitl else scorer_timeout,
                        "manifest_trimmer_timeout": manifest_trimmer_timeout,
                        "autoresearch_history_dir": autoresearch_history_dir,
                    }
                    if hitl:
                        initial_result = run_fresh_hitl_autoresearch_initial_node(
                            **initial_args,
                            manager=hitl_host.manager,
                            channel=hitl_host.channel,
                            manager_config=hitl_host.manager.config,
                            hitl_mode=selected_hitl_mode,
                            planning_mode_config=selected_planning_mode,
                            focused_autoresearch=focused_autoresearch,
                        )
                    else:
                        initial_args["benchmark_mode"] = benchmark_mode
                        initial_result = construct_fresh_initial_node(**initial_args)
                    pipeline_result = initial_result.pipeline_result or {
                        "success": initial_result.success,
                    }
                    pipeline_result["autoresearch_initial_node"] = {
                        "success": initial_result.success,
                        "mode": initial_result.mode,
                        "initial_sha": initial_result.initial_sha,
                        "current_best_sha": initial_result.current_best_sha,
                        "reason": initial_result.reason,
                    }
                    success = initial_result.success

                    if success:
                        continuation_args = {
                            "idea": idea,
                            "idea_id": idea_id,
                            "work_dir": work_dir,
                            "templates_dir": self.project_root / "templates",
                            "provider": provider,
                            "full_permissions": full_permissions,
                            "scorer_timeout": None if hitl else scorer_timeout,
                            "iterations": autoresearch_iterations,
                            "autoresearch_history_dir": autoresearch_history_dir,
                            "proposer_timeout": None if hitl else proposer_timeout,
                            "comment_timeout": None if hitl else timeout,
                        }
                        if hitl:
                            autoresearch_result = continue_hitl_autoresearch(
                                **continuation_args,
                                manager=hitl_host.manager,
                                channel=hitl_host.channel,
                                manager_config=hitl_host.manager.config,
                                hitl_mode=selected_hitl_mode,
                                proposal_mode_config=selected_proposal_mode,
                                planning_mode_config=selected_planning_mode,
                            )
                        else:
                            autoresearch_result = continue_from_current_best(**continuation_args)
                        pipeline_result["autoresearch"] = autoresearch_result.get("autoresearch")
                        success = autoresearch_result.get("success", False)
                else:
                    pipeline_result = orchestrator.run_pipeline(
                        idea=idea,
                        provider=provider,
                        pause_after_resources=pause_after_resources,
                        skip_resource_finder=skip_resource_finder,
                        resource_finder_timeout=None if hitl else resource_finder_timeout,
                        experiment_runner_timeout=None if hitl else timeout,
                        full_permissions=full_permissions,
                        use_scribe=use_scribe,
                        scoring_enabled=scoring_enabled,
                        benchmark_mode=benchmark_mode,
                        rule_maker_timeout=None if hitl else rule_maker_timeout,
                        scorer_timeout=None if hitl else scorer_timeout,
                        bootstrap_mode=bootstrap_mode,
                        manifest_trimmer_timeout=manifest_trimmer_timeout,
                        hitl_enabled=bool(hitl),
                    )

                    success = pipeline_result.get("success", False)

                # Paper writing stage (optional)
                if write_paper and success:
                    self._run_paper_writer_stage(
                        idea=idea,
                        work_dir=work_dir,
                        provider=provider,
                        paper_style=paper_style,
                        paper_timeout=None if hitl else paper_timeout,
                        full_permissions=full_permissions,
                        hitl_enabled=bool(hitl),
                    )

            except HitlRunStopRequested:
                hitl_stop_requested = True
                raise
            except Exception as e:
                print(f"\n❌ Pipeline error: {e}")
                success = False
                # Don't raise - let finally block handle cleanup
            finally:
                # A declined or interrupted resource review must not publish data.
                review = pipeline_result.get("stages", {}).get("human_review", {})
                github_publication = self._finalize_research(
                    idea_id,
                    work_dir,
                    github_url,
                    title,
                    provider,
                    success,
                    push_existing=hitl_work_dir is not None,
                    autoresearch=autoresearch,
                    check_legacy_attempt=not hitl or autoresearch,
                    publish_github=not hitl_stop_requested,
                    publish_hf=not pause_after_resources or review.get("approved") is True,
                )

            # Return result info
            result = self._research_result(work_dir, github_url, success)
            result["pipeline_result"] = pipeline_result
            if hitl or (autoresearch and github_publication is not None):
                result["github_publication"] = github_publication
            if "autoresearch_initial_node" in pipeline_result:
                result["autoresearch_initial_node"] = pipeline_result["autoresearch_initial_node"]
            if "autoresearch" in pipeline_result:
                result["autoresearch"] = pipeline_result["autoresearch"]
            return result

        # LEGACY MONOLITHIC MODE BELOW
        print()
        print("⚠️  Using LEGACY monolithic agent mode")
        print("   (Single agent handles all phases including literature review)")
        print()

        # Generate prompt
        print("📝 Generating research prompt...")
        prompt_generator = PromptGenerator(
            self.project_root / "templates",
            workspace_mode=read_workspace_mode(work_dir),
        )
        prompt = prompt_generator.generate_research_prompt(
            idea, root_dir=work_dir, scoring_enabled=scoring_enabled)

        # Save prompt for reference
        prompt_file = work_dir / "logs" / "research_prompt.txt"
        with open(prompt_file, "w", encoding="utf-8") as f:
            f.write(prompt)

        print(f"   Prompt saved to: {prompt_file}")
        print(f"   Prompt length: {len(prompt)} characters")
        print()

        # Prepare session instructions using the new template
        domain = idea.get("idea", {}).get("domain", "general")
        session_instructions = generate_instructions(
            prompt=prompt,
            work_dir=str(work_dir),
            use_scribe=use_scribe,
            domain=domain,
            idea_spec=idea.get("idea", {}),
            provider=provider,
            scoring_enabled=scoring_enabled,
            full_permissions=full_permissions,
        )

        # Save session instructions
        session_file = work_dir / "logs" / "session_instructions.txt"
        with open(session_file, "w", encoding="utf-8") as f:
            f.write(session_instructions)

        mode_str = "scribe (notebooks)" if use_scribe else "raw CLI"
        print(f"▶️  Executing research in {mode_str} mode...")
        print(f"   Using provider: {provider}")
        print(f"   Timeout: {timeout} seconds")
        print()

        # Execute agent
        success = False
        try:
            # Set environment variables
            env = build_agent_environment(provider)
            if use_scribe:
                env["SCRIBE_RUN_DIR"] = str(work_dir)

            # Prepare command
            log_file = work_dir / "logs" / f"execution_{provider}.log"

            cmd = build_agent_command(
                provider,
                full_permissions=full_permissions,
                use_scribe=use_scribe,
            )

            print(f"   Command: {cmd}")
            print(f"   Log file: {log_file}")
            print()
            print("=" * 80)
            print("AGENT OUTPUT (streaming)")
            print("=" * 80)
            print()

            if provider == "agy":
                from core.agent_runner import run_prebuilt_cli_agent

                launch = run_prebuilt_cli_agent(
                    command_argv=shlex.split(cmd), prompt=session_instructions,
                    work_dir=work_dir, log_file=log_file, provider=provider,
                    transcript_file=log_file.with_suffix(".jsonl"), env=env, timeout=timeout,
                )
                return_code = launch["return_code"]
            else:
                with open(log_file, "w", encoding="utf-8") as log_f:
                    # Start process in workspace directory
                    process = subprocess.Popen(
                        shlex.split(cmd),
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        env=env,
                        text=True,
                        encoding="utf-8",
                        bufsize=1,
                        cwd=str(work_dir),
                    )

                    # Send session instructions
                    process.stdin.write(encode_agent_prompt(provider, session_instructions))
                    process.stdin.close()

                    # Stream output (sanitized for security)
                    for line in iter(process.stdout.readline, ""):
                        if line:
                            sanitized_line = sanitize_text(line)
                            print(sanitized_line, end="")
                            log_f.write(sanitized_line)

                    # Wait for completion
                    return_code = process.wait(timeout=timeout)

            print()
            print("=" * 80)

            if return_code == 0 and (provider != "agy" or launch["success"]):
                print("✅ Research execution completed successfully!")
                success = True
            else:
                if provider == "agy" and launch.get("error"):
                    print(f"⚠️  Research execution failed: {launch['error']}")
                else:
                    print(f"⚠️  Research execution finished with return code: {return_code}")
                success = False

        except subprocess.TimeoutExpired:
            print(f"\n⏱️  Execution timed out after {timeout} seconds")
            process.kill()
            success = False

        except Exception as e:
            print(f"\n❌ Error during execution: {e}")
            success = False
            raise

        finally:
            publish = not _legacy_attempt_blocks_publication(work_dir)
            if publish:
                self._publish_hf_dataset(idea_id, work_dir, github_url, title)

            # Commit and push to GitHub if enabled
            if publish and self.use_github and self.github_manager:
                try:
                    print()
                    print("📤 Pushing results to GitHub...")

                    # Generate commit message
                    status_emoji = "✅" if success else "⚠️"
                    commit_msg = f"""{status_emoji} Research execution completed

Research: {title}
Provider: {provider}
Status: {"Success" if success else "Completed with issues"}

Generated by NeuriCo
https://github.com/ChicagoHAI/neurico
"""

                    # Commit and push
                    self.github_manager.commit_and_push(work_dir, commit_msg)

                    print(f"\n🎉 Results published to GitHub!")
                    print(f"   {github_url}")

                except Exception as e:
                    print(f"\n⚠️  Failed to push to GitHub: {e}")
                    print("   Results are available locally")

            # Update idea status. Leave unsuccessful/interrupted runs in progress
            # so they can be inspected and resumed instead of falsely archived.
            self.idea_manager.update_status(idea_id, "completed" if success else "in_progress")

            print()
            if success:
                print("✅ Research completed!")
            else:
                print("⚠️  Research did not complete successfully.")
            print(f"   Location: {work_dir}")
            if github_url:
                print(f"   GitHub: {github_url}")

        return self._research_result(work_dir, github_url, success)

    def _research_result(
        self, work_dir: Path, github_url: Optional[str], success: bool
    ) -> Dict[str, Any]:
        """Return the fields shared by all research modes after publication."""
        result = {"work_dir": work_dir, "github_url": github_url, "success": success}
        upload = getattr(self, "hf_dataset_upload", None)
        if upload is not None:
            result["hf_dataset"] = upload
        return result

    def run_comment_mode(
        self,
        idea_id: str,
        provider: str = "claude",
        timeout: int = 1800,
        full_permissions: bool = True,
        compute_backend: str = "local",
        workspace_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Run comment mode: make targeted improvements based on user comments.

        This is a lightweight mode for making specific changes to existing workspaces
        based on user feedback, rather than running the full exploration pipeline.

        Args:
            idea_id: ID of the idea with comments
            provider: AI provider (claude, codex, agy)
            timeout: Maximum execution time in seconds (default: 30 min)
            full_permissions: Allow full permissions to CLI agents
            workspace_mode: Optional dependency-layout selection for a workspace
                that has not recorded one yet. Existing workspaces retain their
                recorded mode.

        Returns:
            Dictionary with work_dir, github_url, and success status
        """
        from agents.comment_handler import run_comment_handler, resolve_workspace
        from core.autoresearch import require_no_unfinished_attempt

        print()
        print("=" * 80)
        print("COMMENT MODE - Targeted Improvements")
        print("=" * 80)
        print()

        # Load idea
        print(f"Loading idea: {idea_id}")
        idea = self.idea_manager.get_idea(idea_id)

        if not idea:
            raise ValueError(f"Idea not found: {idea_id}")
        compute_backend = normalize_compute_backend(compute_backend)
        attach_runtime_compute_backend(idea, compute_backend)

        idea_spec = idea.get("idea", idea)
        title = idea_spec.get("title", idea_id)

        # Validate that comments exist
        comments = idea_spec.get("comments")
        if not comments:
            raise ValueError(
                f"No comments found in idea '{idea_id}'. "
                "Add a 'comments:' field to the idea YAML file with your feedback/tasks."
            )

        print(f"   Title: {title}")
        print(f"   Compute backend: {compute_backend}")
        print()

        # Resolve workspace
        print("Resolving workspace...")
        work_dir = resolve_workspace(
            idea=idea,
            idea_id=idea_id,
            github_manager=self.github_manager if self.use_github else None,
            workspace_dir=self.runs_dir,
        )

        if not work_dir:
            raise ValueError(
                f"Could not resolve workspace for idea '{idea_id}'. "
                "Ensure the idea has 'metadata.github_repo_name' or 'metadata.github_repo_url' set, "
                "and the workspace exists or can be cloned."
            )

        require_no_unfinished_attempt(work_dir)
        active_workspace_mode = configure_workspace_mode(work_dir, workspace_mode)
        print(f"   Work dir: {work_dir}")
        print(f"   Workspace mode: {active_workspace_mode.value}")
        print()
        self._remove_workspace_remote_credentials(work_dir)
        self._copy_workspace_resources(work_dir, compute_backend=compute_backend)
        stage_local_resources(work_dir, idea)

        # Get GitHub URL if available
        github_url = None
        if self.use_github and (work_dir / ".git").exists():
            try:
                from git import Repo as GitRepo

                repo = GitRepo(work_dir)
                github_url = list(repo.remote("origin").urls)[0].replace(".git", "")
                if "https://" in github_url and "@" in github_url:
                    github_url = github_url.split("@")[1]
                    github_url = f"https://{github_url}"
            except Exception:
                pass

        # Run comment handler
        result = run_comment_handler(
            idea=idea,
            work_dir=work_dir,
            provider=provider,
            templates_dir=self.project_root / "templates",
            timeout=timeout,
            full_permissions=full_permissions,
        )

        # Commit changes to GitHub if enabled
        if (
            self.use_github and self.github_manager and result["success"]
            and not _legacy_attempt_blocks_publication(work_dir)
        ):
            try:
                print()
                print("Pushing changes to GitHub...")

                commit_msg = f"""Comment mode: targeted improvements

Research: {title}
Provider: {provider}

Changes made based on user comments/feedback.

Generated by NeuriCo (comment mode)
https://github.com/ChicagoHAI/neurico
"""
                self.github_manager.commit_and_push(work_dir, commit_msg)
                print(f"Changes published to GitHub!")
                if github_url:
                    print(f"   {github_url}")

            except Exception as e:
                print(f"Warning: Failed to push to GitHub: {e}")
                print("   Changes are available locally")

        return {"work_dir": work_dir, "github_url": github_url, "success": result["success"]}

    def _run_paper_writer_stage(
        self,
        idea: Dict[str, Any],
        work_dir: Path,
        provider: str,
        paper_style: Optional[str],
        paper_timeout: Optional[int],
        full_permissions: bool,
        hitl_enabled: bool = False,
    ) -> Dict[str, Any]:
        print()
        print("=" * 80)
        print("📝 STAGE: Paper Writing")
        print("=" * 80)
        print()

        if hitl_enabled:
            from core.hitl_runtime_state import HitlRuntimeState

            try:
                HitlRuntimeState(work_dir).record_interface_phase(
                    stage="paper_writer",
                    phase="drafting",
                    activity="working",
                )
            except Exception:
                LOGGER.warning(
                    "Unable to record the paper-writing interface phase.",
                    exc_info=True,
                )

        from agents.paper_writer import run_paper_writer

        paper_checkpoint_sha = ""
        if hitl_enabled:
            from core.autoresearch import CheckpointManager

            paper_checkpoint_sha = CheckpointManager(work_dir).create_checkpoint(
                "Before HITL paper writing"
            ).sha

        domain = idea.get("idea", {}).get("domain", "general")
        paper_result = run_paper_writer(
            work_dir=work_dir,
            provider=provider,
            style=paper_style,
            timeout=paper_timeout,
            full_permissions=full_permissions,
            domain=domain,
        )

        if hitl_enabled and paper_result.get("stopped"):
            from core.autoresearch import CheckpointManager
            from core.hitl_run_control import HitlRunStopRequested

            CheckpointManager(work_dir).restore_checkpoint(
                paper_checkpoint_sha,
                clean_untracked_public=True,
                preserve_paper_outputs=False,
            )
            raise HitlRunStopRequested("HITL paper writing stopped by the user.")

        if paper_result.get("success"):
            print(f"\n✅ Paper generated: {paper_result['draft_dir']}/main.tex")
        else:
            print(f"\n⚠️  Paper generation failed (research still succeeded)")
        return paper_result

    @staticmethod
    def _remove_workspace_remote_credentials(work_dir: Path) -> None:
        """Remove credentials stored in the workspace's Git remotes, or stop.

        Agents run in the workspace and can read .git/config. Older NeuriCo
        versions stored the GitHub token in the origin URL. Raises when the
        cleanup cannot be confirmed, so no agent starts next to a token.
        """
        from core.github_manager import RemoteCredentialScrubError, scrub_remote_credentials

        try:
            scrubbed = scrub_remote_credentials(work_dir)
        except RemoteCredentialScrubError as error:
            raise RuntimeError(
                f"Refusing to start agents: {error}. Remove the credentials from "
                "the workspace's Git remote URLs (git remote set-url) and retry."
            ) from error
        if scrubbed:
            print(f"   Removed stored credentials from Git remote(s): {', '.join(scrubbed)}")

    def _copy_workspace_resources(
        self, work_dir: Path, compute_backend: str = "local", *, update_gitignore: bool = True
    ):
        """
        Copy helper scripts and resources to workspace.

        Bundled skills are copied into each provider's skills directory. A
        destination skill folder that NeuriCo did not create is left untouched
        and reported as skipped (see core.workspace_skills).

        Args:
            work_dir: Working directory for research
        """
        skills_src = self.project_root / "templates" / "skills"
        compute_skill_names = {"modal-training", "modal-vllm", "dsi-slurm", "dsi-slurm-native"}
        backend_skill_names = {
            "local": set(),
            "modal": {"modal-training", "modal-vllm"},
            "dsi-slurm": {"dsi-slurm"},
            "dsi-slurm-native": {"dsi-slurm-native"},
        }
        selected_compute_skills = backend_skill_names[compute_backend]
        workspace_mode = read_workspace_mode(work_dir)

        if skills_src.exists():
            for provider in ("claude", "codex", "agy"):
                skill_root = provider_skill_root(provider)
                render = skill_renderer(workspace_mode, skill_root)
                skills_dst = work_dir / skill_root
                if skills_dst.parent.is_symlink() or skills_dst.is_symlink():
                    print(f"   Skipped linked skills directory: {skills_dst}")
                    continue
                skills_dst.mkdir(parents=True, exist_ok=True)
                copied = 0
                skipped = []
                for skill_dir in sorted(skills_src.iterdir()):
                    if not skill_dir.is_dir():
                        continue
                    dst_skill_dir = skills_dst / skill_dir.name
                    is_compute_skill = skill_dir.name in compute_skill_names
                    if is_compute_skill and skill_dir.name not in selected_compute_skills:
                        # Only a copy NeuriCo made is removed; a user's
                        # same-named skill stays untouched.
                        remove_managed_skill(dst_skill_dir)
                        continue

                    if skill_dir.name == "dsi-slurm-native":
                        from core.native_slurm import service_for

                        if service_for(work_dir):
                            skill_dir = skills_src.parent / "hitl" / "dsi-slurm-native"
                    if install_managed_skill(skill_dir, dst_skill_dir, render):
                        copied += 1
                    else:
                        skipped.append(skill_dir.name)
                print(f"   Copied {copied} skills to {skill_root}/")
                if skipped:
                    print(
                        f"   Skipped {len(skipped)} existing skill folder(s) in "
                        f"{skill_root}/ not created by NeuriCo: "
                        f"{', '.join(skipped)}"
                    )

        # Add/merge .gitignore for research workspace
        if update_gitignore:
            self._setup_workspace_gitignore(work_dir)

    def _setup_workspace_gitignore(self, work_dir: Path):
        """
        Copy .gitignore template to workspace, merging with existing .gitignore.

        GitHub's Python template .gitignore is created at repo init. We append
        research-specific patterns (LaTeX, model weights, paper_examples, etc.)
        while avoiding duplicate entries.

        Args:
            work_dir: Working directory (research repository root)
        """
        template_gitignore = self.project_root / "templates" / ".gitignore"
        workspace_gitignore = work_dir / ".gitignore"

        if not template_gitignore.exists():
            print("   Warning: templates/.gitignore not found, skipping")
            return

        template_content = template_gitignore.read_text(encoding="utf-8")

        if workspace_gitignore.exists():
            # Merge: append only patterns not already present. Skip the append
            # entirely if every non-comment/non-blank pattern in the template
            # is already covered, so the merge is idempotent across relaunches
            # (previous behaviour appended the template's section headers on
            # every run, leaving the tree dirty for --continue-autoresearch).
            existing_content = workspace_gitignore.read_text(encoding="utf-8")
            existing_lines = set(
                line.strip()
                for line in existing_content.splitlines()
                if line.strip() and not line.strip().startswith("#")
            )

            template_data_lines = [
                line.strip()
                for line in template_content.splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
            missing = [l for l in template_data_lines if l not in existing_lines]
            if not missing:
                print(
                    f"   Research .gitignore patterns already present, skipping merge"
                )
            else:
                new_lines = []
                for line in template_content.splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#"):
                        # Carry comments / blanks alongside new data lines only.
                        new_lines.append(line)
                    elif stripped not in existing_lines:
                        new_lines.append(line)

                merged_content = (
                    existing_content.rstrip("\n") + "\n\n" + "\n".join(new_lines) + "\n"
                )
                workspace_gitignore.write_text(merged_content, encoding="utf-8")
                print(
                    f"   Merged {len(missing)} new research .gitignore pattern(s) "
                    f"into workspace"
                )
        else:
            # No existing .gitignore (e.g. local-only mode), copy template directly
            import shutil

            shutil.copy2(template_gitignore, workspace_gitignore)
            print(f"   Copied .gitignore template to workspace")

    def _finalize_research(
        self,
        idea_id: str,
        work_dir: Path,
        github_url: Optional[str],
        title: str,
        provider: str,
        success: bool,
        push_existing: bool = False,
        publish_github: bool = True,
        *,
        publish_hf: bool = True,
        autoresearch: bool = False,
        check_legacy_attempt: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Finalize research execution: commit to GitHub and update status.

        Args:
            idea_id: Idea identifier
            work_dir: Working directory
            github_url: GitHub URL (if applicable)
            title: Research title
            provider: AI provider used
            success: Whether research succeeded
            push_existing: Push an already committed checkpoint even when
                finalization has no new working-tree changes.
            publish_github: Whether this finalization may publish the workspace.
                Disabled while a HITL stop is awaiting rollback.
            publish_hf: Skip the dataset upload when a required review lacks approval.
            check_legacy_attempt: Keep managed ordinary research on its own recovery path.
            autoresearch: Preserve the scored checkpoint during publication
                and keep dataset links out of the workspace README.
        """
        from core.native_slurm import cleanup

        cleanup(work_dir)
        publication: Optional[Dict[str, Any]] = None

        if publish_github and check_legacy_attempt and _legacy_attempt_blocks_publication(work_dir):
            publish_github = False

        # Ordinary runs include the dataset link in their final GitHub commit.
        self.hf_dataset_upload = None
        if publish_github and publish_hf:
            upload = self._publish_hf_dataset(
                idea_id, work_dir, github_url, title, update_readme=not autoresearch
            )
            if autoresearch and upload and upload.get("status") == "uploaded":
                # AutoResearch already committed the scored workspace.
                push_existing = True

        # Commit and push to GitHub if enabled
        if publish_github and self.use_github and self.github_manager:
            publication = {"requested": True, "status": "pending"}
            try:
                print()
                print("📤 Pushing results to GitHub...")

                # Generate commit message
                status_emoji = "✅" if success else "⚠️"
                commit_msg = f"""{status_emoji} Research execution completed

Research: {title}
Provider: {provider}
Status: {"Success" if success else "Completed with issues"}

Generated by NeuriCo
https://github.com/ChicagoHAI/neurico
"""

                # Commit and push
                pushed = self.github_manager.commit_and_push(
                    work_dir,
                    commit_msg,
                    push_if_clean=push_existing,
                    preserve_checkpoint=autoresearch,
                )

                if not pushed:
                    if getattr(self, "github_required", False):
                        raise RuntimeError("GitHub publication did not push a checkpoint.")
                    publication["status"] = "unchanged"
                else:
                    from git import RemoteReference, Repo as GitRepo

                    # Paper snapshots leave the scored checkpoint at HEAD.
                    repo = GitRepo(work_dir)
                    remote = RemoteReference(repo, "refs/remotes/origin/main")
                    published = remote.commit if remote.is_valid() else repo.head.commit
                    publication.update(status="succeeded", commit_sha=published.hexsha)

                    print(f"\n🎉 Results published to GitHub!")
                    if github_url:
                        print(f"   {github_url}")

            except Exception as e:
                message = sanitize_text(str(e).strip() or e.__class__.__name__)
                publication.update(status="failed", message=message)
                print(f"\n⚠️  Failed to push to GitHub: {message}")
                print("   Results are available locally")

        # Update idea status
        self.idea_manager.update_status(idea_id, "completed" if success else "in_progress")

        print()
        if success:
            print("✅ Research completed!")
        else:
            print("⚠️  Research did not complete successfully.")
        print(f"   Location: {work_dir}")
        if github_url:
            print(f"   GitHub: {github_url}")
        upload = getattr(self, "hf_dataset_upload", None)
        if upload and upload.get("status") == "uploaded":
            print(f"   Hugging Face dataset: {upload['url']}")

        return publication

    def _github_lookup_for_hf(self):
        """GitHub visibility lookup through the run's authenticated client.

        None (the default lookup, using GITHUB_TOKEN) when the run has no client.
        """
        manager = getattr(self, "github_manager", None)
        client = getattr(manager, "github", None)
        if client is None:
            return None

        def lookup(owner: str, name: str) -> Optional[bool]:
            private = getattr(client.get_repo(f"{owner}/{name}"), "private", None)
            return private if isinstance(private, bool) else None

        return lookup

    def _publish_hf_dataset(
        self,
        idea_id: str,
        work_dir: Path,
        github_url: Optional[str],
        title: str,
        *,
        update_readme: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Upload selected workspace data to the Hugging Face Hub when --hf-dataset is set.

        Never raises: a failed upload is reported and the run continues.
        Records the dataset in the idea metadata and optionally links it
        from the workspace README.md when publishing to GitHub.
        """
        self.hf_dataset_upload = None
        manager = getattr(self, "hf_manager", None)
        if not (getattr(self, "hf_dataset", False) and manager):
            return None

        print()
        print("🤗 Uploading run data to Hugging Face...")
        try:
            idea = self.idea_manager.get_idea(idea_id) or {}
            idea_spec = idea.get("idea", {}) if isinstance(idea, dict) else {}
            metadata = dict(idea_spec.get("metadata") or {})
            repo_name = dataset_repo_name_for_run(idea_id, metadata, Path(work_dir))
            if self.use_github:
                recorded = metadata.get("github_repo_private")
                private, reason = resolve_dataset_visibility(
                    Path(work_dir),
                    lookup=self._github_lookup_for_hf(),
                    recorded_private=recorded if isinstance(recorded, bool) else None,
                    recorded_url=metadata.get("github_repo_url"),
                    recorded_name=metadata.get("github_repo_name"),
                )
            else:
                private, reason = True, "GitHub integration is disabled"
            print(f"   Dataset visibility: {'Private' if private else 'Public'} ({reason})")
            upload = manager.publish_run(
                Path(work_dir),
                repo_name=repo_name,
                private=private,
                title=title,
                hypothesis=idea_spec.get("hypothesis"),
                github_url=github_url,
                collection=getattr(self, "hf_collection", "") or None,
            )
        except PartialUploadError as e:
            print(f"\n⚠️  Failed to upload data to Hugging Face: {e.reason}")
            print(f"   {e.summary()}")
            print("   The research run is unaffected.")
            retry = e.retry_command(idea_id, org_name=manager.org_name, collection=self.hf_collection)
            print(f"   Retry: {retry}")
            self.hf_dataset_upload = e.as_result()
            return self.hf_dataset_upload
        except Exception as e:
            message = sanitize_text(str(e).strip() or e.__class__.__name__)
            print(f"\n⚠️  Failed to upload data to Hugging Face: {message}")
            print("   The research run is unaffected; no data files were uploaded")
            self.hf_dataset_upload = {"status": "failed", "message": message}
            return self.hf_dataset_upload

        self.hf_dataset_upload = upload
        if upload.get("status") != "uploaded":
            print(f"   Skipped: {upload.get('reason', 'nothing to upload')}")
            return upload

        print("\n🎉 Run data published to Hugging Face!")
        print(f"   {upload['url']}")
        try:
            idea_path = self.idea_manager.get_idea_path(idea_id)
            with open(idea_path, "r", encoding="utf-8") as f:
                stored = yaml.safe_load(f) or {}
            stored.setdefault("idea", {})
            stored["idea"].setdefault("metadata", {})
            record_hf_publication(stored["idea"]["metadata"], upload)
            with open(idea_path, "w", encoding="utf-8") as f:
                yaml.dump(
                    without_runtime_compute_backend(stored),
                    f,
                    default_flow_style=False,
                    sort_keys=False,
                )
        except Exception as e:
            print(
                "   ⚠️  Could not record the dataset in the idea metadata: "
                f"{sanitize_text(str(e))}"
            )
        if update_readme and github_url and self.use_github and self.github_manager:
            try:
                if add_dataset_link_to_readme(Path(work_dir), upload["repo_id"], upload["url"]):
                    print("   Linked the dataset from README.md")
            except Exception as e:
                print(f"   ⚠️  Could not link the dataset from README.md: {e}")
        return upload


def main():
    """CLI entry point for runner."""
    import argparse

    # Load environment variables from .env.local or .env
    try:
        from dotenv import load_dotenv

        project_root = Path(__file__).parent.parent.parent
        env_local = project_root / ".env.local"
        env_file = project_root / ".env"

        if env_local.exists():
            load_dotenv(env_local)
            print("✓ Loaded environment from .env.local")
        elif env_file.exists():
            load_dotenv(env_file)
            print("✓ Loaded environment from .env")
    except ImportError:
        # python-dotenv not installed, that's okay
        pass

    parser = argparse.ArgumentParser(
        description="Run research experiments with AI agents (with GitHub integration)"
    )
    parser.add_argument("idea_id", help="ID of the idea to run")
    parser.add_argument(
        "--provider",
        default="claude",
        choices=["claude", "codex", "agy"],
        help="AI provider to use (default: claude)",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Model for the provider CLI (e.g. claude-opus-5-5, gpt-5.6-sol). "
        "Applies to every agent stage; default: the provider CLI's own default.",
    )
    parser.add_argument(
        "--scorer-resources", type=Path, metavar="FILE",
        help="JSON resource settings for managed native Slurm AutoResearch scoring jobs",
    )
    parser.add_argument(
        "--compute-backend",
        default=None,
        choices=["local", "dsi-slurm", "dsi-slurm-native", "modal"],
        help="Compute backend for experiment/comment execution (default: local)",
    )
    parser.add_argument(
        "--no-hash",
        action="store_true",
        help="Skip random hash in repo name if creating a new repo (use {slug}-{provider} instead of {slug}-{hash}-{provider})",
    )
    parser.add_argument(
        "--timeout", type=int, default=3600, help="Timeout in seconds (default: 3600; 0 = no limit)"
    )
    parser.add_argument(
        "--no-github", action="store_true", help="Disable GitHub integration for this run"
    )
    parser.add_argument(
        "--github-org",
        default=os.getenv("GITHUB_ORG", ""),
        help="GitHub organization name (default: from GITHUB_ORG env var, or personal account if not set)",
    )
    parser.add_argument(
        "--private", action="store_true", help="Create private GitHub repository (default: public)"
    )
    parser.add_argument(
        "--hf-dataset",
        action="store_true",
        help="Upload selected files from results/ and datasets/ to Hugging Face after the run. "
        "The filter can miss downloads in datasets/. Requires HF_TOKEN. "
        "Uploads are private unless GitHub integration is enabled and the repo is public.",
    )
    parser.add_argument(
        "--hf-org",
        default=os.getenv("HF_ORG", ""),
        help="Hugging Face organization for --hf-dataset (default: from HF_ORG env var, "
        "or the token owner's namespace if not set)",
    )
    parser.add_argument(
        "--hf-collection",
        default=os.getenv("HF_COLLECTION", ""),
        help="With --hf-dataset: add the dataset to this Hugging Face collection (by title) "
        "in the target namespace, creating it if missing (default: HF_COLLECTION env var)",
    )
    parser.add_argument(
        "--full-permissions",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Allow full permissions to CLI agents (codex: --yolo, claude/agy: --dangerously-skip-permissions) (default: True, use --no-full-permissions to disable)",
    )
    parser.add_argument(
        "--legacy-mode",
        action="store_true",
        help="Use legacy monolithic agent (single agent for all phases including literature review)",
    )
    parser.add_argument(
        "--pause-after-resources",
        action="store_true",
        help="Pause for human review after resource finding stage (only with multi-agent mode)",
    )
    parser.add_argument(
        "--skip-resource-finder",
        action="store_true",
        help="Skip resource finding stage (assumes resources already gathered)",
    )
    parser.add_argument(
        "--resource-finder-timeout",
        type=int,
        default=2700,
        help="Timeout for resource finder in seconds (default: 2700 = 45 min; 0 = no limit)",
    )
    parser.add_argument(
        "--use-scribe",
        action="store_true",
        help="Use scribe for Jupyter notebook integration (default: raw CLI without notebooks)",
    )
    parser.add_argument(
        "--write-paper",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Generate paper draft after experiments complete (default: True, use --no-write-paper to disable)",
    )
    parser.add_argument(
        "--paper-style",
        default=None,
        choices=["neurips", "icml", "acl", "ams"],
        help="Paper style template (default: auto-detect from domain, or neurips)",
    )
    parser.add_argument(
        "--paper-timeout",
        type=int,
        default=3600,
        help="Timeout for paper writing in seconds (default: 3600 = 60 min; 0 = no limit)",
    )
    parser.add_argument(
        "--force-fresh",
        action="store_true",
        help="Ignore existing local workspace and start a new run from scratch",
    )
    parser.add_argument(
        "--workspace-mode",
        choices=["native", "embedded"],
        default=None,
        help="Dependency layout for a new workspace: native keeps the root project; "
        "embedded uses neurico-research-env/ for externally owned workspaces. "
        "Existing workspaces retain their recorded mode.",
    )
    parser.add_argument(
        "--comment-mode",
        action="store_true",
        help="Run in comment mode: make targeted improvements based on comments in the idea file",
    )
    parser.add_argument(
        "--enable-scoring",
        action="store_true",
        help="Run in scoring mode: insert rule_maker stage before the runner, "
        "seal scoring/ inputs from the runner, and run scorer after. "
        "Requires rule_maker agent + scoring/eval.py protocol.",
    )
    parser.add_argument(
        "--rule-maker-timeout",
        type=int,
        default=1800,
        help="Timeout for rule_maker stage in seconds (default: 1800 = 30 min, scoring mode only)",
    )
    parser.add_argument(
        "--scorer-timeout",
        type=int,
        default=600,
        help="Timeout for scorer stage in seconds (default: 600 = 10 min, scoring mode only)",
    )
    parser.add_argument(
        "--time-limit-seconds",
        type=int,
        default=None,
        help="Optional total seconds for this managed AutoResearch Start (default: no limit).",
    )
    parser.add_argument(
        "--autoresearch",
        action="store_true",
        help="Run AutoResearch after the initial scored experiment and before paper writing",
    )
    parser.add_argument(
        "--continue-autoresearch",
        action="store_true",
        help="Continue AutoResearch from the existing scored workspace and skip upstream pipeline stages",
    )
    parser.add_argument(
        "--continue-recover",
        action="store_true",
        help="With --continue-autoresearch: if the workspace is dirty from an interrupted "
             "attempt (e.g. a job killed at the Slurm wall clock), restore it to the current "
             "best checkpoint and continue, instead of refusing.",
    )
    parser.add_argument(
        "--acknowledge-legacy-outputs",
        action="store_true",
        help="With --continue-recover, confirm you verified or regenerated the ignored "
             "outputs of an interrupted legacy attempt that predates backups.",
    )
    parser.add_argument(
        "--autoresearch-iterations",
        type=int,
        default=1,
        help="Number of AutoResearch iterations to run (default: 1)",
    )
    parser.add_argument(
        "--autoresearch-history-dir",
        type=Path,
        default=None,
        help="Directory for AutoResearch attempt history "
        "(default: logs/experiment-autoresearch inside the research workspace)",
    )
    parser.add_argument(
        "--bootstrap-rule-maker",
        action="store_true",
        help="Bootstrap mode: design a scoring protocol for an existing workspace whose "
        "experiment_runner has already produced its outputs. Skips resource_finder, "
        "forward rule_maker, and experiment_runner stages. Inserts the workspace_manifest "
        "two-pass curation (mechanical + trimmer agent) and the bootstrap rule_maker, "
        "then runs the scorer.",
    )
    parser.add_argument(
        "--bootstrap-autoresearch-baseline",
        action="store_true",
        help="Convert an existing unscored workspace into a scored AutoResearch "
        "baseline checkpoint. Reuses the bootstrap rule_maker pipeline to "
        "create the scoring protocol, runs the scorer, checkpoints the "
        "scored baseline, and writes AutoResearch continuation state. "
        "Does not run AutoResearch iterations.",
    )
    parser.add_argument(
        "--hitl-bootstrap-autoresearch-baseline",
        action="store_true",
        help="Like --bootstrap-autoresearch-baseline, but publishes the scored "
        "baseline as the manager-driven AutoResearch frontier root instead of "
        "the flat continuation state. Continue it with the HITL web/CLI "
        "interfaces or --hitl-continue-autoresearch (Auto or Full mode). "
        "Does not run AutoResearch iterations.",
    )
    parser.add_argument(
        "--proposer-timeout",
        type=int,
        default=900,
        help="Timeout for proposal generation stages in seconds " "(default: 900 = 15 min)",
    )
    parser.add_argument(
        "--manifest-trimmer-timeout",
        type=int,
        default=300,
        help="Timeout for each manifest_trimmer agent call in seconds (default: 300 = 5 min, "
        "bootstrap mode only)",
    )
    parser.add_argument(
        "--hitl-research",
        choices=["web", "cli"],
        default=None,
        help="Run ordinary research through the HITL manager and audit workflow.",
    )
    parser.add_argument(
        "--hitl-autoresearch",
        choices=["web", "cli"],
        help="Run fresh AutoResearch through the HITL frontier, manager, and audit workflow.",
    )
    parser.add_argument(
        "--hitl-continue-autoresearch",
        choices=["web", "cli"],
        help="Continue an existing HITL AutoResearch workspace from its selected frontier node.",
    )
    parser.add_argument(
        "--focused-autoresearch",
        action="store_true",
        help=(
            "Concentrate managed Ordinary research on the best final solution, or "
            "investigate one selected direction in fresh HITL AutoResearch."
        ),
    )
    parser.add_argument(
        "--auto",
        action="store_true",
        help="Use manager-resolved Auto HITL for the selected HITL AutoResearch run.",
    )
    parser.add_argument(
        "--hitl-manager-port",
        type=int,
        default=7890,
        help="Local browser port for HITL web mode (default: 7890).",
    )
    parser.add_argument(
        "--hitl-manager-no-browser",
        action="store_true",
        help="Start HITL web mode without opening the browser automatically.",
    )

    args = parser.parse_args()
    try:
        check_scribe_provider(args.provider, args.use_scribe)
    except ValueError as exc:
        parser.error(str(exc))
    autoresearch_modes = [
        name
        for name, enabled in (
            ("--autoresearch", args.autoresearch),
            ("--continue-autoresearch", args.continue_autoresearch),
            ("--hitl-autoresearch", bool(args.hitl_autoresearch)),
            ("--hitl-continue-autoresearch", bool(args.hitl_continue_autoresearch)),
            ("--bootstrap-autoresearch-baseline", args.bootstrap_autoresearch_baseline),
            ("--hitl-bootstrap-autoresearch-baseline", args.hitl_bootstrap_autoresearch_baseline),
        )
        if enabled
    ]
    if len(autoresearch_modes) > 1:
        parser.error("Choose at most one AutoResearch entry mode: " + ", ".join(autoresearch_modes))
    scorer_resources = None
    if args.scorer_resources is not None:
        import json
        from core.slurm_resources import ScorerResources

        if (args.comment_mode or args.compute_backend not in (None, "dsi-slurm-native")
                or args.hitl_research or not (args.hitl_autoresearch or args.hitl_continue_autoresearch)):
            parser.error("--scorer-resources requires managed AutoResearch with native Slurm.")
        try:
            data = json.loads(args.scorer_resources.read_text(encoding="utf-8"))
            scorer_resources = ScorerResources.parse(data).to_dict()
        except (ValueError, OSError) as exc:
            parser.error(f"Invalid --scorer-resources file: {exc}")
    if args.focused_autoresearch and not (
        args.hitl_research or args.hitl_autoresearch
    ):
        parser.error(
            "--focused-autoresearch requires --hitl-research or --hitl-autoresearch."
        )
    # A timeout of 0 disables that stage's wall-clock limit.
    for name in ("timeout", "resource_finder_timeout", "paper_timeout"):
        if getattr(args, name) is not None and getattr(args, name) <= 0:
            setattr(args, name, None)
    if args.model:
        # Every stage builds its provider command from this run-wide override.
        os.environ[MODEL_ENV_VAR] = args.model
        print(f"   Model: {args.model}")
    runner = ResearchRunner(
        use_github=not args.no_github,
        github_org=args.github_org,
        hf_dataset=args.hf_dataset,
        hf_org=args.hf_org,
        hf_collection=args.hf_collection,
    )

    # Handle comment mode separately
    if args.comment_mode:
        try:
            result = runner.run_comment_mode(
                idea_id=args.idea_id,
                provider=args.provider,
                timeout=args.timeout,
                full_permissions=args.full_permissions,
                compute_backend=args.compute_backend,
                workspace_mode=args.workspace_mode,
            )

            print()
            print("=" * 80)
            print("SUCCESS! Comment mode completed.")
            print(f"Location: {result['work_dir']}")
            if result.get("github_url"):
                print(f"GitHub: {result['github_url']}")
            print("=" * 80)
            return

        except Exception as e:
            print(f"\n Error: {e}", file=sys.stderr)
            sys.exit(1)

    # --bootstrap-rule-maker implies --enable-scoring (the bootstrap path always
    # ends with the scorer stage), and skips the resource_finder stage since the
    # workspace was already produced by an earlier session.
    scoring_enabled = args.enable_scoring or args.bootstrap_rule_maker
    skip_resource_finder = args.skip_resource_finder or args.bootstrap_rule_maker

    try:
        result = runner.run_research(
            idea_id=args.idea_id,
            provider=args.provider,
            timeout=args.timeout,
            full_permissions=args.full_permissions,
            multi_agent=not args.legacy_mode,
            pause_after_resources=args.pause_after_resources,
            skip_resource_finder=skip_resource_finder,
            resource_finder_timeout=args.resource_finder_timeout,
            use_scribe=args.use_scribe,
            write_paper=args.write_paper,
            paper_style=args.paper_style,
            paper_timeout=args.paper_timeout,
            no_hash=args.no_hash,
            private=args.private,
            force_fresh=args.force_fresh,
            scoring_enabled=scoring_enabled,
            rule_maker_timeout=args.rule_maker_timeout,
            scorer_timeout=args.scorer_timeout,
            bootstrap_mode=args.bootstrap_rule_maker,
            manifest_trimmer_timeout=args.manifest_trimmer_timeout,
            autoresearch=args.autoresearch,
            autoresearch_iterations=args.autoresearch_iterations,
            time_limit_seconds=args.time_limit_seconds,
            autoresearch_history_dir=args.autoresearch_history_dir,
            continue_autoresearch=args.continue_autoresearch,
            continue_recover=args.continue_recover,
            acknowledge_legacy_outputs=args.acknowledge_legacy_outputs,
            bootstrap_autoresearch_baseline=args.bootstrap_autoresearch_baseline,
            hitl_bootstrap_autoresearch_baseline=args.hitl_bootstrap_autoresearch_baseline,
            proposer_timeout=args.proposer_timeout,
            compute_backend=args.compute_backend,
            scorer_resources=scorer_resources,
            hitl_research=args.hitl_research,
            hitl_autoresearch=args.hitl_autoresearch,
            hitl_continue_autoresearch=args.hitl_continue_autoresearch,
            hitl_manager_port=args.hitl_manager_port,
            hitl_manager_no_browser=args.hitl_manager_no_browser,
            hitl_mode="auto" if args.auto else "full",
            focused_autoresearch=True if args.focused_autoresearch else None,
            workspace_mode=args.workspace_mode,
        )

        print()
        print("=" * 80)
        if result.get("success"):
            print("SUCCESS! Research execution completed.")
        else:
            print("Research execution did not complete successfully.")
        if result.get("work_dir") is not None:
            print(f"Location: {result['work_dir']}")
        if result.get("github_url"):
            print(f"GitHub: {result['github_url']}")
        hf_upload = result.get("hf_dataset") or {}
        if hf_upload.get("status") == "uploaded":
            print(f"Hugging Face dataset: {hf_upload['url']}")
            collection = hf_upload.get("collection") or {}
            if collection.get("status") == "added":
                print(f"Hugging Face collection: {collection['url']}")
        elif hf_upload.get("url"):
            print(
                f"Hugging Face dataset (incomplete): {hf_upload['url']} "
                f"({hf_upload.get('uploaded_files', 0)} of {hf_upload.get('files', 0)} "
                "files uploaded)"
            )
        print("=" * 80)
        if args.continue_autoresearch and not result.get("success"):
            sys.exit(1)

    except HitlRunStopRequested as stop:
        print(f"\nResearch stopped: {stop}")
        return
    except Exception as e:
        print(f"\n❌ Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
