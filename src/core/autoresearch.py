"""Ordinary AutoResearch and its shared Git, history, and scoring primitives.

The experimental manager-mediated workflow lives in :mod:`core.hitl_autoresearch`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Optional
import fnmatch
import json
import math
import re
import shutil
import tempfile
import uuid

from core.scorer import load_scoring_results
from core.scoring_seal import (
    SEALED_REQUIRED_PATHS,
    recover_sealed_evaluator,
    seal_scoring_files,
    sealed_dir_for,
    unseal_scoring_files,
    verify_sealed_scoring_manifest,
)
from core.dsi_slurm_artifacts import DSI_SLURM_ARTIFACTS_DIR, move_dsi_slurm_artifacts
from core.autoresearch_common import (
    attempt_id_for,
    clear_stale_results_json,
    ensure_results_json,
    idea_with_comments,
    invoke_proposal_generator,
    revert_whiteboard_attempt,
)
from core.hitl_util import atomic_write_bytes, atomic_write_json, utc_now
from core.hitl_paths import HITL_RELATIVE_ROOT
from core.research_environment import WORKSPACE_MODE_STATE_RELATIVE_PATH
from core.ignored_outputs import (
    cleanup_abandoned_staging,
    list_ignored_outputs,
    public_untracked_paths,
    ensure_ignored_outputs_snapshot,
    new_snapshot_id,
    restore_ignored_outputs_snapshot,
    snapshot_root,
)
from core.workspace_skills import managed_skill_paths
from core.whiteboard import (
    ATTEMPT_STATE_PATH,
    Whiteboard,
    clear_current_attempt_marker,
    current_attempt_marker_path,
    read_current_attempt_details,
    whiteboard_path,
)

try:
    from git import Repo, InvalidGitRepositoryError, NoSuchPathError
    from git.exc import GitCommandError

    GITPYTHON_AVAILABLE = True
except ImportError:
    GITPYTHON_AVAILABLE = False


AUTORESEARCH_GIT_USER_NAME = "NeuriCo AutoResearch"
AUTORESEARCH_GIT_USER_EMAIL = "noreply@neurico.dev"

HIDDEN_SCORING_PATTERNS = (
    "scoring/eval.py",
    "scoring/targets.json",
    "scoring/rule_maker_log.md",
    "data/.test/",
    ".scoring_sealed/",
)

AUTORESEARCH_LOG_PATTERNS = (
    "logs/experiment-autoresearch/",
    "logs/bootstrap_baseline/",
)
AUTORESEARCH_STATE_PATTERNS = (
    ".neurico/autoresearch_state.json",
    ATTEMPT_STATE_PATH,
    ".neurico/.autoresearch_current_attempt.json.*.tmp",
)
BOOTSTRAP_BASELINE_STATE_PATTERNS = (".neurico/bootstrap_baseline_state.json",)
# .gemini/ held the retired Gemini CLI provider's workspace files; existing
# workspaces may still have it, so it stays excluded alongside .agents/.
AGENT_LOCAL_PATTERNS = (".claude/", ".agents/", ".gemini/", ".codex/")
PRIVATE_RUNTIME_PATTERNS = (
    f"{HITL_RELATIVE_ROOT.as_posix()}/",
    ".neurico/hitl-artifacts/",
    ".neurico/runs/",
    WORKSPACE_MODE_STATE_RELATIVE_PATH.as_posix(),
    ".experiment_runner_plan_complete",
    ".experiment_runner_complete",
)
PAPER_DIRECTORIES = ("paper/", "paper_draft/")
PAPER_WRITER_INTERNALS = (
    "templates/paper_writing/",
    "logs/paper_writer_prompt.txt",
    "logs/paper_writer_*.log",
    "logs/paper_writer_*.jsonl",
)
PAPER_OUTPUT_PATTERNS = PAPER_DIRECTORIES + PAPER_WRITER_INTERNALS
# Transient dsi-slurm compute state: the remote-workspace contract file and any
# pulled-back cluster artifacts. Both are normally cleared or archived before a
# checkpoint; excluding them keeps a stale contract or transient artifacts out
# of any checkpoint even if that cleanup did not run. Harmless when the compute
# backend is not dsi-slurm (the paths simply never exist).
DSI_SLURM_TRANSIENT_PATTERNS = (
    ".neurico/dsi_slurm_remote_workspace.json",
    "dsi-slurm-artifacts/",
    # Where --continue-recover archives bundles of cancelled stale jobs.
    "logs/interrupted/",
)

CHECKPOINT_EXCLUDE_PATTERNS = (
    HIDDEN_SCORING_PATTERNS
    + AUTORESEARCH_LOG_PATTERNS
    + AUTORESEARCH_STATE_PATTERNS
    + BOOTSTRAP_BASELINE_STATE_PATTERNS
    + AGENT_LOCAL_PATTERNS
    + PRIVATE_RUNTIME_PATTERNS
    + PAPER_WRITER_INTERNALS
    + DSI_SLURM_TRANSIENT_PATTERNS
)

COMPARISON_EPS = 1e-6
MAX_INVALID_ATTEMPTS_PER_VALID_ITERATION = 3

# Allowed drop in a satisfied-property's normalized margin before the
# comparator calls it a regression. Strict COMPARISON_EPS on unsatisfied
# properties (bottlenecks) stays. See _compare_properties for use.
SATISFIED_MARGIN_REGRESSION_TOLERANCE = 0.05


def autoresearch_state_path(work_dir: Path) -> Path:
    """Return the per-workspace AutoResearch continuation state path."""
    return Path(work_dir) / ".neurico" / "autoresearch_state.json"


def bootstrap_baseline_state_path(work_dir: Path) -> Path:
    """Return the per-workspace bootstrap baseline construction state path."""
    return Path(work_dir) / ".neurico" / "bootstrap_baseline_state.json"


def read_bootstrap_baseline_state(work_dir: Path) -> Dict[str, Any]:
    """Read bootstrap baseline state, returning an empty dict when absent/invalid."""
    state_path = bootstrap_baseline_state_path(work_dir)
    if not state_path.exists():
        return {}
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return state if isinstance(state, dict) else {}


def read_autoresearch_state(work_dir: Path) -> Dict[str, Any]:
    """Read AutoResearch continuation state, returning an empty dict when absent/invalid."""
    state_path = autoresearch_state_path(work_dir)
    if not state_path.exists():
        return {}
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return state if isinstance(state, dict) else {}


def autoresearch_state_lineage_source_sha(state: Dict[str, Any]) -> Optional[str]:
    """Return the first scored node for this lineage."""
    value = state.get("lineage_source_sha")
    return value if isinstance(value, str) and value else None


def autoresearch_state_current_best_sha(state: Dict[str, Any]) -> Optional[str]:
    """Return the current best node."""
    value = state.get("current_best_sha")
    return value if isinstance(value, str) and value else None


def autoresearch_state_last_iteration(state: Dict[str, Any]) -> int:
    """Return the cumulative number of completed AutoResearch iterations."""
    value = state.get("last_iteration")
    return value if isinstance(value, int) and value >= 0 else 0


def write_bootstrap_baseline_state(
    *,
    work_dir: Path,
    history_root: Path,
    bootstrap_source_sha: str,
    autoresearch_ready_sha: Optional[str],
    last_attempt: int,
) -> None:
    """Persist bootstrap baseline construction progress without marking it current-best."""
    state_path = bootstrap_baseline_state_path(work_dir)
    state_path.parent.mkdir(parents=True, exist_ok=True)

    now = utc_now()
    state = {
        "history_root": str(Path(history_root)),
        "bootstrap_source_sha": bootstrap_source_sha,
        "autoresearch_ready_sha": autoresearch_ready_sha,
        "last_attempt": last_attempt,
        "updated_at": now,
    }
    atomic_write_json(state_path, state)


def resolve_autoresearch_history_root(
    work_dir: Path,
    explicit_history_root: Optional[Path],
) -> tuple[Path, str]:
    """Resolve the AutoResearch history root from CLI, state, or default."""
    if explicit_history_root is not None:
        return Path(explicit_history_root), "cli"

    state_path = autoresearch_state_path(work_dir)
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            saved_history_root = state.get("history_root")
            if saved_history_root:
                saved_path = Path(saved_history_root)
                if saved_path.exists():
                    return saved_path, "saved autoresearch state"
                print(
                    "   Warning: Saved AutoResearch history root does not exist; "
                    f"using default instead: {saved_path}"
                )
        except (OSError, json.JSONDecodeError):
            print(f"   Warning: Could not read AutoResearch state: {state_path}")

    return Path(work_dir) / "logs" / "experiment-autoresearch", "default"


def legacy_history_root(
    work_dir: Path, requested: Optional[Path], *, continuing: bool
) -> Path:
    """Keep legacy history outside public checkpoints and fixed for a lineage."""
    workspace = Path(work_dir).resolve()
    default = workspace / "logs" / "experiment-autoresearch"
    root = Path(requested or default).resolve()
    if continuing:
        saved = read_autoresearch_state(workspace).get("history_root")
        expected = Path(saved or default).resolve()
        if requested is not None and root != expected:
            raise ValueError(f"Cannot change AutoResearch history during continuation. Use {expected}.")
        if saved and not expected.is_dir():
            raise ValueError(f"Saved AutoResearch history directory is missing: {expected}")
        root = expected
    if root != default and root.is_relative_to(workspace):
        raise ValueError(
            f"AutoResearch history must use {default} or a directory outside the workspace."
        )
    return root


def write_autoresearch_state(
    *,
    work_dir: Path,
    history_root: Path,
    lineage_source_sha: Optional[str],
    current_best_sha: Optional[str],
    last_iteration: int,
    completed_attempt: Optional[str] = None,
) -> None:
    """Persist enough state for a later --continue-autoresearch run."""
    if last_iteration == 0:
        # Even a zero-iteration baseline must have a history directory to resume.
        Path(history_root).mkdir(parents=True, exist_ok=True)
    state_path = autoresearch_state_path(work_dir)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state = {
        "history_root": str(Path(history_root).resolve()),
        "lineage_source_sha": lineage_source_sha,
        "current_best_sha": current_best_sha,
        "last_iteration": last_iteration,
        "completed_attempt": completed_attempt,
        "updated_at": utc_now(),
    }
    if completed_attempt and re.fullmatch(r"[0-9a-f]{32}", completed_attempt):
        # Identify even a zero-byte temporary file after a hard stop.
        atomic_write_bytes(
            state_path, (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode(),
            temporary_id=uuid.UUID(completed_attempt),
        )
    else:
        atomic_write_json(state_path, state)


ProposalGeneratorHook = Callable[
    [Dict[str, Any], Path, str, Path, list[Dict[str, Any]]],
    Any,
]
CommentModeHook = Callable[[Dict[str, Any], Path], Dict[str, Any]]
ScorerHook = Callable[[Path], Dict[str, Any]]


@dataclass(frozen=True)
class Checkpoint:
    """A Git-backed AutoResearch node."""

    sha: str
    message: str

    @property
    def node_id(self) -> str:
        """Node id used in attempt history paths."""
        return self.sha


@dataclass(frozen=True)
class AutoResearchIterationResult:
    """Result for one AutoResearch candidate attempt."""

    iteration: int
    parent_sha: str
    child_sha: Optional[str]
    attempt_dir: Path
    accepted: bool
    reason: str
    proposal: str
    comment_result: Dict[str, Any]
    scorer_result: Dict[str, Any]
    parent_summary: ScoreSummary
    candidate_summary: ScoreSummary
    attempt_dir_removed: bool = False
    terminal_failure: bool = False


@dataclass(frozen=True)
class AutoResearchRunResult:
    """Summary of an AutoResearch controller run."""

    success: bool
    initial_sha: str
    current_best_sha: str
    iterations: list[AutoResearchIterationResult] = field(default_factory=list)


@dataclass(frozen=True)
class InitialAutoResearchNodeResult:
    """Summary of a phase-1 AutoResearch initial-node construction."""

    success: bool
    mode: str
    work_dir: str
    initial_sha: Optional[str] = None
    current_best_sha: Optional[str] = None
    reason: Optional[str] = None
    pipeline_result: Optional[Dict[str, Any]] = None
    attempt_dir: Optional[str] = None
    bootstrap_source_sha: Optional[str] = None
    decision_path: Optional[str] = None


class CheckpointManager:
    """
    Manages AutoResearch node checkpoints inside a workspace Git repository.

    If the workspace is not already a Git repository, this class initializes a
    local-only repository. It does not create remotes or push.
    """

    def __init__(self, work_dir: Path):
        if not GITPYTHON_AVAILABLE:
            raise ImportError("GitPython is required for AutoResearch checkpoints")

        self.work_dir = Path(work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.repo = self._open_or_init_repo()
        self._ensure_local_git_identity()
        self._ensure_checkpoint_excludes()

    def _open_or_init_repo(self) -> "Repo":
        try:
            return Repo(self.work_dir)
        except (InvalidGitRepositoryError, NoSuchPathError):
            return Repo.init(self.work_dir)

    def _ensure_local_git_identity(self) -> None:
        with self.repo.config_writer() as config:
            try:
                config.get_value("user", "name")
            except Exception:
                config.set_value("user", "name", AUTORESEARCH_GIT_USER_NAME)
            try:
                config.get_value("user", "email")
            except Exception:
                config.set_value("user", "email", AUTORESEARCH_GIT_USER_EMAIL)

    def _ensure_checkpoint_excludes(self) -> None:
        exclude_path = self.work_dir / ".git" / "info" / "exclude"
        exclude_path.parent.mkdir(parents=True, exist_ok=True)

        existing = exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
        existing_lines = {line.strip() for line in existing.splitlines()}

        additions = [
            pattern for pattern in CHECKPOINT_EXCLUDE_PATTERNS if pattern not in existing_lines
        ]
        if not additions:
            return

        with exclude_path.open("a", encoding="utf-8") as f:
            if existing and not existing.endswith("\n"):
                f.write("\n")
            if "# AutoResearch checkpoint excludes" not in existing_lines:
                f.write("\n# AutoResearch checkpoint excludes\n")
            for pattern in additions:
                f.write(f"{pattern}\n")

    @property
    def has_commits(self) -> bool:
        try:
            _ = self.repo.head.commit
            return True
        except ValueError:
            return False

    def create_checkpoint(self, message: str) -> Checkpoint:
        """
        Commit the current public experiment state and return the new node.

        Hidden scoring harness files and AutoResearch controller logs are
        excluded by .git/info/exclude for untracked files and explicitly
        removed from checkpoint commits for existing repositories.
        """
        self.repo.git.add(A=True)
        # Papers are publishable. Omit them only from the checkpoint index,
        # including files staged before the first checkpoint.
        self.repo.git.rm("-r", "--cached", "--ignore-unmatch", "--", *PAPER_DIRECTORIES)

        if self.has_commits:
            self._remove_checkpoint_excludes_from_index()

        if not self._has_staged_changes():
            if not self.has_commits:
                raise RuntimeError(
                    "Cannot create initial AutoResearch checkpoint: "
                    "workspace has no public files to commit"
                )
            head = self.repo.head.commit
            return Checkpoint(sha=head.hexsha, message=message)

        commit = self.repo.index.commit(message)
        return Checkpoint(sha=commit.hexsha, message=message)

    def restore_checkpoint(
        self,
        sha: str,
        *,
        clean_untracked_public: bool = False,
        remove_hidden_scoring: bool = False,
        preserve_paper_outputs: bool = True,
    ) -> None:
        """
        Restore tracked workspace files to a checkpoint.

        By default this avoids `git clean` so ignored datasets, venvs, and
        other local resources are preserved. Bootstrap baseline recovery may
        request removal of public untracked files and hidden scoring harness
        files so failed transforms do not contaminate the original unscored
        checkpoint.
        """
        preserved_patterns = list(AUTORESEARCH_LOG_PATTERNS)
        if preserve_paper_outputs:
            preserved_patterns.extend(PAPER_OUTPUT_PATTERNS)
        preserved_paths = self._copy_preserved_paths_to_temp(preserved_patterns)
        try:
            self.repo.git.reset("--hard", sha)
            if clean_untracked_public:
                # A stopped paper writer may have started with an existing draft.
                self.repo.git.clean("-fd", *(f"--exclude=/{path}" for path in PAPER_DIRECTORIES))
            if remove_hidden_scoring:
                self._remove_workspace_paths(HIDDEN_SCORING_PATTERNS)
        finally:
            if preserved_paths is not None:
                self._restore_preserved_paths_from_temp(preserved_paths)

    def checkpoint_exists(self, sha: str) -> bool:
        """Return whether a commit object exists in this workspace repository."""
        try:
            self.repo.git.cat_file("-e", f"{sha}^{{commit}}")
            return True
        except GitCommandError:
            return False

    def current_sha(self) -> Optional[str]:
        if not self.has_commits:
            return None
        return self.repo.head.commit.hexsha

    def _remove_checkpoint_excludes_from_index(self) -> None:
        for rel_path in self._checkpoint_excludes_present_or_tracked():
            try:
                self.repo.git.rm("--cached", "--ignore-unmatch", "--", rel_path)
            except GitCommandError:
                pass

    def _checkpoint_excludes_present_or_tracked(self) -> Iterable[str]:
        seen = set()
        for pattern in CHECKPOINT_EXCLUDE_PATTERNS:
            if pattern in AGENT_LOCAL_PATTERNS:
                continue
            if pattern.endswith("/"):
                root = self.work_dir / pattern.rstrip("/")
                if root.exists():
                    for path in root.rglob("*"):
                        if path.is_file():
                            rel = path.relative_to(self.work_dir).as_posix()
                            seen.add(rel)
                continue
            if (self.work_dir / pattern).exists():
                seen.add(pattern)

        non_agent_patterns = [
            pattern for pattern in CHECKPOINT_EXCLUDE_PATTERNS
            if pattern not in AGENT_LOCAL_PATTERNS
        ]
        if self.has_commits:
            try:
                tracked = self.repo.git.ls_files(*non_agent_patterns)
                for line in tracked.splitlines():
                    if line.strip():
                        seen.add(line.strip())
            except GitCommandError:
                pass

        seen.update(self._agent_local_paths_to_unstage())
        return sorted(seen)

    def _agent_local_paths_to_unstage(self) -> Iterable[str]:
        """Provider-local paths to keep out of the checkpoint index.

        Untracked provider-local files are already ignored through
        .git/info/exclude. Files the user committed under these directories
        (for example their own skill in .agents/skills/) stay tracked, so a
        checkpoint never records them as deleted. Only the skill copies
        NeuriCo itself installed, and anything staged that is not in HEAD,
        are removed from the index.
        """
        roots = [pattern.rstrip("/") for pattern in AGENT_LOCAL_PATTERNS]
        head_tracked: set[str] = set()
        if self.has_commits:
            # A failed lookup cannot safely be interpreted as an empty HEAD.
            listing = self.repo.git.ls_tree("-rz", "--name-only", "HEAD", "--", *roots)
            head_tracked = set(filter(None, listing.split("\0")))
        staged = set(filter(None, self.repo.git.ls_files("-z", "--", *roots).split("\0")))

        managed = managed_skill_paths(
            self.work_dir, [f"{root}/skills" for root in roots]
        )
        unstage = {path for path in staged if path not in head_tracked}
        unstage.update(path for path in head_tracked | staged if path in managed)
        return unstage

    def _has_staged_changes(self) -> bool:
        try:
            self.repo.git.diff("--cached", "--quiet")
            return False
        except GitCommandError as e:
            return e.status == 1

    def _copy_preserved_paths_to_temp(self, patterns: Iterable[str]) -> Optional[Path]:
        temp_parent: Optional[Path] = None
        for rel_path in self._matching_workspace_paths(patterns):
            source = self.work_dir / rel_path
            if not source.exists():
                continue
            if temp_parent is None:
                temp_parent = Path(tempfile.mkdtemp(prefix="neurico-autoresearch-preserve-"))
            target = temp_parent / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, target, dirs_exist_ok=True)
            elif source.is_file():
                shutil.copy2(source, target)
        return temp_parent

    def _restore_preserved_paths_from_temp(self, temp_parent: Path) -> None:
        try:
            for source in sorted(temp_parent.rglob("*")):
                if source.is_dir():
                    continue
                rel_path = source.relative_to(temp_parent)
                target = self.work_dir / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        finally:
            shutil.rmtree(temp_parent, ignore_errors=True)

    def _remove_workspace_paths(self, patterns: Iterable[str]) -> None:
        for rel_path in self._matching_workspace_paths(patterns):
            target = self.work_dir / rel_path
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink()

    def _matching_workspace_paths(self, patterns: Iterable[str]) -> list[Path]:
        matches: set[Path] = set()
        for pattern in patterns:
            if pattern.endswith("/"):
                rel_dir = Path(pattern.rstrip("/"))
                if (self.work_dir / rel_dir).exists():
                    matches.add(rel_dir)
                continue
            if "*" in pattern:
                matches.update(
                    path.relative_to(self.work_dir)
                    for path in self.work_dir.glob(pattern)
                    if path.exists()
                )
                continue
            rel_file = Path(pattern)
            if (self.work_dir / rel_file).exists():
                matches.add(rel_file)
        return sorted(matches)


class AttemptHistoryManager:
    """Stores AutoResearch attempt history under a NeuriCo logs directory."""

    def __init__(
        self,
        history_root: Path,
        idea_id: str,
        work_dir: Optional[Path] = None,
    ):
        self.history_root = Path(history_root)
        self.idea_id = idea_id
        # `work_dir` locates the live whiteboard, which always lives at
        # <work_dir>/logs/experiment-autoresearch/whiteboard.json regardless
        # of where the attempt history root is. When omitted (e.g. legacy
        # tests) whiteboard snapshotting is skipped rather than resolved
        # against `history_root`, which is not where the whiteboard writes.
        self.work_dir = Path(work_dir) if work_dir is not None else None
        self.history_root.mkdir(parents=True, exist_ok=True)

    def next_attempt_dir(self, parent_sha: str) -> Path:
        parent_dir = self.parent_dir(parent_sha)
        existing = [
            self._attempt_number(path.name)
            for path in parent_dir.glob("attempt_*")
            if path.is_dir()
        ]
        next_number = (max(existing) + 1) if existing else 1
        attempt_dir = parent_dir / f"attempt_{next_number}"
        attempt_dir.mkdir(parents=True, exist_ok=False)
        return attempt_dir

    def parent_dir(self, parent_sha: str) -> Path:
        node_dir = self.history_root / self._safe_path_component(parent_sha)
        node_dir.mkdir(parents=True, exist_ok=True)
        return node_dir

    def record_attempt(
        self,
        parent_sha: str,
        child_sha: str,
        proposal: str,
        results_path: Path,
        decision: Dict[str, Any],
    ) -> Path:
        attempt_dir = self.next_attempt_dir(parent_sha)
        self.write_proposal(attempt_dir, proposal)
        self.complete_attempt(
            attempt_dir=attempt_dir,
            parent_sha=parent_sha,
            child_sha=child_sha,
            results_path=results_path,
            decision=decision,
        )
        return attempt_dir

    def write_proposal(self, attempt_dir: Path, proposal: str) -> Path:
        """Write the proposal as the first artifact of an attempt record."""
        attempt_dir = Path(attempt_dir)
        attempt_dir.mkdir(parents=True, exist_ok=True)
        proposal_path = attempt_dir / "proposal.md"
        proposal_path.write_text(proposal, encoding="utf-8")
        return proposal_path

    def complete_attempt(
        self,
        attempt_dir: Path,
        parent_sha: str,
        child_sha: str,
        results_path: Path,
        decision: Dict[str, Any],
    ) -> Path:
        """Fill in the post-comment-mode artifacts for an existing attempt."""
        attempt_dir = Path(attempt_dir)
        attempt_dir.mkdir(parents=True, exist_ok=True)

        (attempt_dir / "child_pointer.txt").write_text(f"{child_sha}\n", encoding="utf-8")

        results_path = Path(results_path)
        if results_path.exists():
            shutil.copyfile(results_path, attempt_dir / "results.json")
        else:
            (attempt_dir / "results.json").write_text(
                json.dumps({"error": "results.json missing"}, indent=2),
                encoding="utf-8",
            )

        decision_payload = dict(decision)
        decision_payload.setdefault("parent_sha", parent_sha)
        decision_payload.setdefault("child_sha", child_sha)
        (attempt_dir / "decision.json").write_text(
            json.dumps(decision_payload, indent=2),
            encoding="utf-8",
        )

        self._snapshot_whiteboard(attempt_dir)

        return attempt_dir

    def _snapshot_whiteboard(self, attempt_dir: Path) -> None:
        """Copy the live whiteboard.json into an attempt directory for audit.

        The live whiteboard survives across rejected attempts by design, so
        the per-attempt snapshot is the only way to see what the handler
        for this specific attempt observed / left behind.
        """
        if self.work_dir is None:
            return
        try:
            live = whiteboard_path(self.work_dir)
            if live.exists():
                shutil.copyfile(live, Path(attempt_dir) / "whiteboard_snapshot.json")
        except Exception:
            # Whiteboard is best-effort; never fail an attempt over the audit copy.
            pass

    def list_attempts(self, parent_sha: str) -> list[Path]:
        parent_dir = self.parent_dir(parent_sha)
        return sorted(
            [path for path in parent_dir.glob("attempt_*") if path.is_dir()],
            key=lambda path: self._attempt_number(path.name),
        )

    def load_attempt_summaries(self, parent_sha: str) -> list[Dict[str, Any]]:
        summaries = []
        for attempt_dir in self.list_attempts(parent_sha):
            decision_path = attempt_dir / "decision.json"
            proposal_path = attempt_dir / "proposal.md"
            child_path = attempt_dir / "child_pointer.txt"

            decision: Dict[str, Any] = {}
            if decision_path.exists():
                try:
                    decision = json.loads(decision_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    decision = {"error": "invalid decision.json"}

            summaries.append(
                {
                    "attempt_dir": str(attempt_dir),
                    "proposal": (
                        proposal_path.read_text(encoding="utf-8") if proposal_path.exists() else ""
                    ),
                    "child_sha": (
                        child_path.read_text(encoding="utf-8").strip()
                        if child_path.exists()
                        else ""
                    ),
                    "decision": decision,
                }
            )
        return summaries

    @staticmethod
    def _attempt_number(name: str) -> int:
        match = re.fullmatch(r"attempt_(\d+)", name)
        return int(match.group(1)) if match else 0

    @staticmethod
    def _safe_path_component(value: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", value.strip())
        return safe or "unknown"


@dataclass(frozen=True)
class ScoreSummary:
    """Normalized view of a scoring/results.json payload."""

    valid: bool
    source: str
    properties: Optional[Dict[str, Dict[str, Any]]] = None
    error: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "valid": self.valid,
            "source": self.source,
            "properties": self.properties,
            "error": self.error,
        }


@dataclass(frozen=True)
class ComparisonDecision:
    """Deterministic accept/reject decision for a candidate scoring result."""

    accepted: bool
    reason: str
    parent_summary: ScoreSummary
    candidate_summary: ScoreSummary


class ScoringResultComparator:
    """Compares AutoResearch parent/candidate scorer outputs."""

    def compare_files(
        self,
        parent_results_path: Path,
        candidate_results_path: Path,
    ) -> ComparisonDecision:
        parent = self.load_summary(parent_results_path, source="parent")
        candidate = self.load_summary(candidate_results_path, source="candidate")
        return self.compare(parent, candidate)

    def compare(
        self,
        parent: ScoreSummary,
        candidate: ScoreSummary,
    ) -> ComparisonDecision:
        if not candidate.valid:
            return ComparisonDecision(
                accepted=False,
                reason=f"Candidate scoring result is invalid: {candidate.error}",
                parent_summary=parent,
                candidate_summary=candidate,
            )

        if candidate.properties is None:
            return ComparisonDecision(
                accepted=False,
                reason="Candidate scoring result has no comparable properties.",
                parent_summary=parent,
                candidate_summary=candidate,
            )

        if parent.properties is None:
            return ComparisonDecision(
                accepted=False,
                reason="Parent scoring result has no comparable properties.",
                parent_summary=parent,
                candidate_summary=candidate,
            )

        return self._compare_properties(parent, candidate)

    def _compare_properties(
        self,
        parent: ScoreSummary,
        candidate: ScoreSummary,
    ) -> ComparisonDecision:
        assert parent.properties is not None
        assert candidate.properties is not None

        if not candidate.properties:
            return ComparisonDecision(
                accepted=False,
                reason="Candidate scoring result has no comparable properties.",
                parent_summary=parent,
                candidate_summary=candidate,
            )

        parent_keys = set(parent.properties)
        candidate_keys = set(candidate.properties)
        if parent_keys != candidate_keys:
            return ComparisonDecision(
                accepted=False,
                reason="Parent and candidate scoring properties do not match.",
                parent_summary=parent,
                candidate_summary=candidate,
            )

        for name in sorted(candidate_keys):
            parent_prop = parent.properties[name]
            candidate_prop = candidate.properties[name]
            if parent_prop["direction"] != candidate_prop["direction"]:
                return ComparisonDecision(
                    accepted=False,
                    reason=f"Scoring property direction changed for {name}.",
                    parent_summary=parent,
                    candidate_summary=candidate,
                )
            if abs(parent_prop["target"] - candidate_prop["target"]) > COMPARISON_EPS:
                return ComparisonDecision(
                    accepted=False,
                    reason=f"Scoring property target changed for {name}.",
                    parent_summary=parent,
                    candidate_summary=candidate,
                )

        parent_satisfied = {name for name, prop in parent.properties.items() if prop["satisfied"]}
        candidate_satisfied = {
            name for name, prop in candidate.properties.items() if prop["satisfied"]
        }
        all_properties = set(parent.properties)
        lost_satisfied = sorted(parent_satisfied - candidate_satisfied)
        gained_satisfied = sorted(candidate_satisfied - parent_satisfied)

        if lost_satisfied:
            return ComparisonDecision(
                accepted=False,
                reason=(
                    "Candidate loses previously satisfied scoring properties: "
                    f"{', '.join(lost_satisfied)}."
                ),
                parent_summary=parent,
                candidate_summary=candidate,
            )

        if parent_satisfied == all_properties:
            improved_properties = []
            regressed_but_satisfied_properties = []
            for name in sorted(candidate_keys):
                parent_prop = parent.properties[name]
                candidate_prop = candidate.properties[name]
                if candidate_prop["margin"] > parent_prop["margin"] + COMPARISON_EPS:
                    improved_properties.append(name)
                elif candidate_prop["margin"] < parent_prop["margin"] - COMPARISON_EPS:
                    regressed_but_satisfied_properties.append(name)

            if improved_properties:
                reason = (
                    "Parent and candidate both satisfy all scoring properties. "
                    f"Candidate improves {', '.join(improved_properties)}."
                )
                if regressed_but_satisfied_properties:
                    reason += (
                        " Regressed-but-still-satisfied properties: "
                        f"{', '.join(regressed_but_satisfied_properties)}."
                    )
                return ComparisonDecision(
                    accepted=True,
                    reason=reason,
                    parent_summary=parent,
                    candidate_summary=candidate,
                )

            return ComparisonDecision(
                accepted=False,
                reason=(
                    "Parent and candidate both satisfy all scoring properties, "
                    "but candidate does not improve any metric."
                ),
                parent_summary=parent,
                candidate_summary=candidate,
            )

        if gained_satisfied:
            return ComparisonDecision(
                accepted=True,
                reason=(
                    "Candidate satisfies a strict superset of parent scoring "
                    f"properties: {', '.join(gained_satisfied)}."
                ),
                parent_summary=parent,
                candidate_summary=candidate,
            )

        improved_properties = []
        for name in sorted(candidate_keys):
            parent_prop = parent.properties[name]
            candidate_prop = candidate.properties[name]
            parent_margin = parent_prop["margin"]
            candidate_margin = candidate_prop["margin"]
            # Strict no-regression on the bottleneck / unsatisfied props;
            # small margin drops on already-satisfied props are tolerated.
            allowed_drop = (
                SATISFIED_MARGIN_REGRESSION_TOLERANCE
                if parent_prop["satisfied"] and candidate_prop["satisfied"]
                else COMPARISON_EPS
            )
            if candidate_margin < parent_margin - allowed_drop:
                return ComparisonDecision(
                    accepted=False,
                    reason=f"Candidate regressed normalized margin for scoring property {name}.",
                    parent_summary=parent,
                    candidate_summary=candidate,
                )
            if candidate_margin > parent_margin + COMPARISON_EPS:
                improved_properties.append(name)

        if improved_properties:
            return ComparisonDecision(
                accepted=True,
                reason=(
                    "Candidate keeps the same satisfied-property set, has no metric "
                    "normalized-margin regressions, and improves "
                    f"{', '.join(improved_properties)}."
                ),
                parent_summary=parent,
                candidate_summary=candidate,
            )

        return ComparisonDecision(
            accepted=False,
            reason=(
                "Candidate keeps the same satisfied-property set but does not improve any metric."
            ),
            parent_summary=parent,
            candidate_summary=candidate,
        )

    def load_summary(self, results_path: Path, source: str = "results") -> ScoreSummary:
        results_path = Path(results_path)
        payload = self._load_results_payload(results_path)
        if payload is not None:
            return self.summarize(payload, source=source)

        if not results_path.exists():
            return ScoreSummary(
                valid=False,
                source=source,
                error=f"results.json not found at {results_path}",
            )

        try:
            payload = json.loads(results_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            return ScoreSummary(
                valid=False,
                source=source,
                error=f"results.json is not valid JSON: {e}",
            )

        return self.summarize(payload, source=source)

    @staticmethod
    def _load_results_payload(results_path: Path) -> Optional[Dict[str, Any]]:
        if results_path.name == "results.json" and results_path.parent.name == "scoring":
            return load_scoring_results(results_path.parent.parent)
        return None

    def summarize(self, payload: Dict[str, Any], source: str = "results") -> ScoreSummary:
        if not isinstance(payload, dict):
            return ScoreSummary(
                valid=False, source=source, error="results payload is not an object"
            )

        properties = payload.get("properties")
        if isinstance(properties, dict):
            try:
                comparable_properties = {}
                for name, prop in properties.items():
                    if not isinstance(name, str):
                        raise ValueError("property name is not a string")
                    if not isinstance(prop, dict):
                        raise ValueError("property record is not an object")
                    comparable_prop = self._normalize_property(prop)
                    comparable_properties[name] = comparable_prop
                return ScoreSummary(
                    valid=True,
                    source=source,
                    properties=comparable_properties,
                )
            except (KeyError, TypeError, ValueError) as e:
                return ScoreSummary(
                    valid=False,
                    source=source,
                    error=f"invalid properties schema: {e}",
                )

        return ScoreSummary(
            valid=False,
            source=source,
            error="results payload has no properties",
        )

    @staticmethod
    def _finite_float(value: Any, field_name: str) -> float:
        if isinstance(value, bool):
            raise ValueError(f"{field_name} is not numeric")
        try:
            numeric = float(value)
        except (TypeError, ValueError) as e:
            raise ValueError(f"{field_name} is not numeric") from e
        if not math.isfinite(numeric):
            raise ValueError(f"{field_name} is not finite")
        return numeric

    @classmethod
    def _normalize_property(cls, prop: Dict[str, Any]) -> Dict[str, Any]:
        direction = prop["direction"]
        if direction not in {"max", "min"}:
            raise ValueError(f"Unknown direction: {direction}")
        value = cls._finite_float(prop["value"], "value")
        target = cls._finite_float(prop["target"], "target")
        satisfied = prop["satisfied"]
        if not isinstance(satisfied, bool):
            raise ValueError("satisfied is not boolean")
        normalized = {
            "value": value,
            "target": target,
            "direction": direction,
        }
        return {
            "value": value,
            "target": target,
            "direction": direction,
            "satisfied": satisfied,
            "margin": normalized_margin(normalized),
        }


class UnfinishedAttemptError(ValueError):
    """An existing workspace must be recovered before it can be reused."""


def require_no_unfinished_attempt(work_dir: Path) -> None:
    """Protect an interrupted experiment before another run modifies its workspace."""
    marker = current_attempt_marker_path(work_dir)
    if marker.exists() or marker.is_symlink():
        raise UnfinishedAttemptError(
            "An unfinished AutoResearch attempt exists in this workspace. "
            "Run --continue-autoresearch --continue-recover before starting another run."
        )


def construct_fresh_initial_node(
    *,
    idea: Dict[str, Any],
    work_dir: Path,
    templates_dir: Path,
    provider: str,
    pause_after_resources: bool,
    skip_resource_finder: bool,
    resource_finder_timeout: int,
    experiment_runner_timeout: int,
    full_permissions: bool,
    use_scribe: bool,
    rule_maker_timeout: int,
    scorer_timeout: int,
    manifest_trimmer_timeout: int,
    autoresearch_history_dir: Optional[Path],
    benchmark_mode: bool = False,
) -> InitialAutoResearchNodeResult:
    """Run the fresh scored pipeline and mark its output as the initial best node."""
    from core.pipeline_orchestrator import ResearchPipelineOrchestrator

    require_no_unfinished_attempt(work_dir)
    history_root = legacy_history_root(work_dir, autoresearch_history_dir, continuing=False)
    orchestrator = ResearchPipelineOrchestrator(
        work_dir=work_dir,
        templates_dir=templates_dir,
    )
    pipeline_result = orchestrator.run_pipeline(
        idea=idea,
        provider=provider,
        pause_after_resources=pause_after_resources,
        skip_resource_finder=skip_resource_finder,
        resource_finder_timeout=resource_finder_timeout,
        experiment_runner_timeout=experiment_runner_timeout,
        full_permissions=full_permissions,
        use_scribe=use_scribe,
        scoring_enabled=True,
        benchmark_mode=benchmark_mode,
        rule_maker_timeout=rule_maker_timeout,
        scorer_timeout=scorer_timeout,
        bootstrap_mode=False,
        manifest_trimmer_timeout=manifest_trimmer_timeout,
    )

    if not pipeline_result.get("success", False):
        return InitialAutoResearchNodeResult(
            success=False,
            mode="fresh_initial_node",
            work_dir=str(work_dir),
            reason="Fresh scored pipeline failed.",
            pipeline_result=pipeline_result,
        )

    checkpoints = CheckpointManager(work_dir)
    initial = checkpoints.create_checkpoint("AutoResearch initial public scored state")
    write_autoresearch_state(
        work_dir=work_dir,
        history_root=history_root,
        lineage_source_sha=initial.sha,
        current_best_sha=initial.sha,
        last_iteration=0,
    )
    return InitialAutoResearchNodeResult(
        success=True,
        mode="fresh_initial_node",
        work_dir=str(work_dir),
        initial_sha=initial.sha,
        current_best_sha=initial.sha,
        reason="Fresh scored pipeline succeeded and initial checkpoint was created.",
        pipeline_result=pipeline_result,
    )


def construct_bootstrap_initial_node(
    *,
    idea: Dict[str, Any],
    idea_id: str,
    work_dir: Path,
    templates_dir: Path,
    provider: str,
    full_permissions: bool,
    rule_maker_timeout: int,
    scorer_timeout: int,
    manifest_trimmer_timeout: int,
    autoresearch_history_dir: Optional[Path],
    prepare_workspace: Optional[Callable[[Path], None]] = None,
) -> Dict[str, Any]:
    """Create an initial scored AutoResearch node from an existing unscored workspace."""
    from core.pipeline_orchestrator import ResearchPipelineOrchestrator

    print()
    print("=" * 80)
    print("🔁 BOOTSTRAP AUTORESEARCH BASELINE")
    print("=" * 80)
    print()

    work_dir = Path(work_dir)
    checkpoints = CheckpointManager(work_dir)
    autoresearch_state = read_autoresearch_state(work_dir)
    saved_current_best_sha = autoresearch_state_current_best_sha(autoresearch_state)
    if isinstance(saved_current_best_sha, str) and checkpoints.checkpoint_exists(
        saved_current_best_sha
    ):
        print("✅ Workspace already has AutoResearch current best.")
        print(f"   Current best checkpoint: {saved_current_best_sha}")
        print("   No bootstrap baseline attempt was created.")
        return {
            "success": True,
            "mode": "bootstrap_initial_node",
            "work_dir": str(work_dir),
            "attempt_dir": None,
            "bootstrap_source_sha": None,
            "child_sha": None,
            "baseline_sha": saved_current_best_sha,
            "initial_sha": autoresearch_state_lineage_source_sha(autoresearch_state),
            "current_best_sha": saved_current_best_sha,
            "reason": "Workspace already has AutoResearch current best.",
            "decision_path": None,
        }

    history_root = legacy_history_root(work_dir, autoresearch_history_dir, continuing=False)
    bootstrap_history_root = work_dir / "logs" / "bootstrap_baseline"
    bootstrap_state = read_bootstrap_baseline_state(work_dir)
    saved_source_sha = bootstrap_state.get("bootstrap_source_sha")

    if isinstance(saved_source_sha, str) and checkpoints.checkpoint_exists(saved_source_sha):
        bootstrap_source_sha = saved_source_sha
    else:
        source = checkpoints.create_checkpoint("Bootstrap baseline original unscored workspace")
        bootstrap_source_sha = source.sha
        write_bootstrap_baseline_state(
            work_dir=work_dir,
            history_root=bootstrap_history_root,
            bootstrap_source_sha=bootstrap_source_sha,
            autoresearch_ready_sha=None,
            last_attempt=0,
        )

    bootstrap_history = AttemptHistoryManager(
        bootstrap_history_root,
        idea_id,
        work_dir=work_dir,
    )
    attempt_dir = bootstrap_history.next_attempt_dir(bootstrap_source_sha)
    attempt_number = AttemptHistoryManager._attempt_number(attempt_dir.name) or 0

    print(f"   Work dir: {work_dir}")
    print(f"   Bootstrap source checkpoint: {bootstrap_source_sha}")
    print(f"   Bootstrap attempt dir: {attempt_dir}")
    print()

    orchestrator = ResearchPipelineOrchestrator(
        work_dir=work_dir,
        templates_dir=templates_dir,
    )

    baseline_sha: Optional[str] = None
    child_sha: Optional[str] = None
    comment_result: Optional[Dict[str, Any]] = None
    scorer_result: Dict[str, Any] = {}
    reason = ""
    accepted = False

    def parent_summary() -> ScoreSummary:
        return ScoreSummary(
            valid=False,
            source="parent",
            error="Original workspace was unscored.",
        )

    def write_state(ready_sha: Optional[str]) -> None:
        write_bootstrap_baseline_state(
            work_dir=work_dir,
            history_root=bootstrap_history_root,
            bootstrap_source_sha=bootstrap_source_sha,
            autoresearch_ready_sha=ready_sha,
            last_attempt=attempt_number,
        )

    def finish_attempt(
        *,
        child_sha_value: Optional[str],
        baseline_sha_value: Optional[str],
        accepted_value: bool,
        reason_value: str,
        child_summary_value: ScoreSummary,
    ) -> Dict[str, Any]:
        return _finish_bootstrap_initial_node_attempt(
            attempt_dir=attempt_dir,
            work_dir=work_dir,
            bootstrap_source_sha=bootstrap_source_sha,
            child_sha=child_sha_value,
            baseline_sha=baseline_sha_value,
            accepted=accepted_value,
            reason=reason_value,
            parent_summary=parent_summary(),
            child_summary=child_summary_value,
            comment_result=comment_result,
            scorer_result=scorer_result,
        )

    try:
        if prepare_workspace is not None:
            prepare_workspace(work_dir)

        pipeline_result = orchestrator.run_pipeline(
            idea=idea,
            provider=provider,
            full_permissions=full_permissions,
            scoring_enabled=True,
            bootstrap_mode=True,
            manifest_trimmer_timeout=manifest_trimmer_timeout,
            rule_maker_timeout=rule_maker_timeout,
            scorer_timeout=scorer_timeout,
        )
        scorer_result = pipeline_result.get("stages", {}).get("scorer", {})
        scorer_ok = scorer_result.get("success", False)

        if scorer_ok:
            child_summary = ScoringResultComparator().load_summary(
                work_dir / "scoring" / "results.json",
                source="candidate",
            )
            baseline = checkpoints.create_checkpoint("Bootstrap baseline scored workspace")
            baseline_sha = baseline.sha
            child_sha = baseline.sha
            accepted = True
            reason = "Bootstrap baseline scorer succeeded and checkpoint was created."
            write_autoresearch_state(
                work_dir=work_dir,
                history_root=history_root,
                lineage_source_sha=baseline_sha,
                current_best_sha=baseline_sha,
                last_iteration=0,
            )
            print()
            print("✅ Bootstrap AutoResearch baseline is ready.")
            print(f"   Baseline checkpoint: {baseline_sha}")
            print("   Next step: run --continue-autoresearch")
        else:
            reason = (
                scorer_result.get("error")
                or pipeline_result.get("error")
                or "Bootstrap baseline pipeline failed."
            )
            child_summary = ScoreSummary(
                valid=False,
                source="candidate",
                error=reason,
            )
            failed_candidate = checkpoints.create_checkpoint(
                "Bootstrap baseline failed candidate workspace"
            )
            child_sha = failed_candidate.sha

        result = finish_attempt(
            child_sha_value=child_sha,
            baseline_sha_value=baseline_sha,
            accepted_value=accepted,
            reason_value=reason,
            child_summary_value=child_summary,
        )
        write_state(baseline_sha)
        return result
    except Exception as e:
        reason = str(e) or e.__class__.__name__
        child_summary = ScoreSummary(
            valid=False,
            source="candidate",
            error=reason,
        )
        try:
            failed_candidate = checkpoints.create_checkpoint(
                "Bootstrap baseline failed candidate workspace"
            )
            child_sha = failed_candidate.sha
        except Exception:
            child_sha = None
        result = finish_attempt(
            child_sha_value=child_sha,
            baseline_sha_value=None,
            accepted_value=False,
            reason_value=reason,
            child_summary_value=child_summary,
        )
        write_state(None)
        return result
    finally:
        if baseline_sha is None:
            checkpoints.restore_checkpoint(
                bootstrap_source_sha,
                clean_untracked_public=True,
                remove_hidden_scoring=True,
            )


def recover_autoresearch_workspace(
    idea: Dict[str, Any], work_dir: Path, *, acknowledge_legacy_outputs: bool = False
) -> str:
    """Stop stale writers before restoring the saved legacy checkpoint."""
    from core.dsi_slurm_remote import cancel_stale_dsi_slurm_jobs
    from core.local_resources import staged_function_mismatches

    cancel_stale_dsi_slurm_jobs(idea, work_dir)
    current_sha = validate_continue_autoresearch_workspace(
        work_dir, auto_restore=True, acknowledge_legacy_outputs=acknowledge_legacy_outputs,
    )
    # Check the accepted files before staging can add files or record new hashes.
    issues = staged_function_mismatches(work_dir, idea, repair_hint=False)
    if issues:
        raise ValueError(
            "Cannot continue with different or unverifiable evaluation functions. "
            "Restore the original functions or start a new run to change the evaluation. "
            + "; ".join(issues)
        )
    return current_sha


def continue_from_current_best(
    *,
    idea: Dict[str, Any],
    idea_id: str,
    work_dir: Path,
    templates_dir: Path,
    provider: str,
    full_permissions: bool,
    scorer_timeout: int,
    iterations: int,
    autoresearch_history_dir: Optional[Path],
    proposer_timeout: int,
    comment_timeout: int,
    continue_recover: bool = False,
    acknowledge_legacy_outputs: bool = False,
) -> Dict[str, Any]:
    """Validate the current scored node and run Phase 2 AutoResearch search."""
    print()
    print("=" * 80)
    print("🔁 CONTINUE AUTORESEARCH")
    print("=" * 80)
    print()

    history_root = legacy_history_root(work_dir, autoresearch_history_dir, continuing=True)
    if continue_recover:
        current_sha = recover_autoresearch_workspace(
            idea, work_dir, acknowledge_legacy_outputs=acknowledge_legacy_outputs,
        )
    else:
        current_sha = validate_continue_autoresearch_workspace(work_dir)
    state = read_autoresearch_state(work_dir)
    lineage_source_sha = autoresearch_state_lineage_source_sha(state) or current_sha
    previous_last_iteration = autoresearch_state_last_iteration(state)

    if iterations == 0:
        print(f"   Work dir: {work_dir}")
        print(f"   Current parent node: {current_sha}")
        print(f"   History root: {history_root}")
        print("   Iterations: 0")
        print("   No AutoResearch attempts created.")
        print()
        return {
            "success": True,
            "mode": "continue_autoresearch",
            "work_dir": str(work_dir),
            "autoresearch": {
                "success": True,
                "initial_sha": lineage_source_sha,
                "current_best_sha": current_sha,
                "iterations": [],
            },
        }

    history = AttemptHistoryManager(history_root, idea_id, work_dir=work_dir)
    existing_attempts = history.list_attempts(current_sha)

    print(f"   Work dir: {work_dir}")
    print(f"   Current parent node: {current_sha}")
    print(f"   History root: {history_root}")
    print(f"   Existing attempts for this node: {len(existing_attempts)}")
    print(f"   Next attempt: attempt_{len(existing_attempts) + 1}")
    print(f"   Iterations: {iterations}")
    print()

    autoresearch_result = run_autoresearch_loop(
        idea=idea,
        idea_id=idea_id,
        work_dir=work_dir,
        history_root=history_root,
        iterations=iterations,
        provider=provider,
        templates_dir=templates_dir,
        full_permissions=full_permissions,
        proposal_timeout=proposer_timeout,
        comment_timeout=comment_timeout,
        scorer_timeout=scorer_timeout,
        on_iteration_complete=lambda iteration, best_sha: write_autoresearch_state(
            work_dir=work_dir,
            history_root=history_root,
            lineage_source_sha=lineage_source_sha,
            current_best_sha=best_sha,
            last_iteration=previous_last_iteration + iteration,
            completed_attempt=read_current_attempt_details(work_dir)["transaction"],
        ),
    )
    payload = autoresearch_result_payload(autoresearch_result)
    payload["initial_sha"] = lineage_source_sha
    return {
        "success": payload["success"],
        "mode": "continue_autoresearch",
        "work_dir": str(work_dir),
        "autoresearch": payload,
    }


def _output_exclusions(work_dir: Path, history_root: Optional[Path]) -> tuple[str, ...]:
    """Keep in-workspace attempt history out of ignored-output generations."""
    if history_root is None:
        return CHECKPOINT_EXCLUDE_PATTERNS
    workspace = work_dir.resolve()
    history = history_root.resolve()
    if history == workspace:
        # At the workspace root only the per-checkpoint history belongs to us.
        return CHECKPOINT_EXCLUDE_PATTERNS + tuple(
            "[0-9a-f]" * length + "/attempt_[0-9]*/*" for length in (40, 64)
        )
    if history.is_relative_to(workspace):
        return (*CHECKPOINT_EXCLUDE_PATTERNS, history.relative_to(workspace).as_posix() + "/")
    return CHECKPOINT_EXCLUDE_PATTERNS


def _revert_attempt_tips(work_dir: Path, attempt_id: str) -> None:
    """Keep new tips and undo clears and prunes belonging to the rolled-back attempt."""
    wb = Whiteboard(work_dir).load()
    if revert_whiteboard_attempt(wb, attempt_id):
        wb.save()


def _cleanup_interrupted_state_write(work_dir: Path, transaction: str) -> None:
    """Only reclaim an unpublished state write for this exact attempt."""
    state = autoresearch_state_path(work_dir)
    if state.parent.is_symlink():
        raise ValueError(f"Unsafe state directory: {state.parent}")
    pattern = rf"\.{re.escape(state.name)}\.[1-9][0-9]*\.[0-9a-f]{{32}}\.tmp"
    for path in state.parent.glob(f".{state.name}.*.tmp"):
        if not re.fullmatch(pattern, path.name) or path.is_symlink() or not path.is_file():
            continue
        if path.name.endswith(f".{transaction}.tmp"):
            path.unlink()
            continue
        # Older writers used random names. Require a matching complete payload.
        try:
            payload = json.loads(path.read_bytes())
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("completed_attempt") == transaction:
            path.unlink()


def _record_ignored_before_reset(work_dir: Path, marker: dict, exclusions: tuple[str, ...]) -> None:
    """Keep the candidate's ignored paths across Git reset and interrupted retries."""
    if "protected_untracked" not in marker or "ignored_before_reset" in marker:
        return  # Older markers lack a baseline, or reset may already have run.
    marker["ignored_before_reset"] = list_ignored_outputs(work_dir, exclusions)
    atomic_write_json(current_attempt_marker_path(work_dir), marker)


def _restore_attempt_outputs(
    work_dir: Path, snapshot: str, label: str, marker: dict, exclusions: tuple[str, ...]
) -> None:
    restore_ignored_outputs_snapshot(
        work_dir, snapshot, rejected_label=label,
        extra_skip_patterns=exclusions,
        ignored_before_reset=marker.get("ignored_before_reset", ()),
        protected_untracked=marker.get("protected_untracked", ()),
    )


def _finish_acceptance(attempt_dir: Path, transaction: str, committed: bool) -> None:
    """Reconcile pending history with the durable state before removing the marker."""
    path = attempt_dir / "decision.json"
    if not path.is_file():
        return
    try:
        decision = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        if committed:
            raise
        return  # Interrupted while writing the initial, uncommitted decision.
    if not isinstance(decision, dict) or decision.get("pending_acceptance") != transaction:
        return
    del decision["pending_acceptance"]
    decision["accepted"] = committed
    if not committed:
        decision["reason"] = "Interrupted before acceptance was saved"
    atomic_write_json(path, decision)


def validate_continue_autoresearch_workspace(
    work_dir: Path, auto_restore: bool = False, *, acknowledge_legacy_outputs: bool = False
) -> str:
    """Validate the workspace is positioned at its saved AutoResearch current best.

    With auto_restore, a workspace left dirty or ahead of current_best_sha by an
    interrupted attempt (for example a job killed at the Slurm wall clock) is
    restored to current_best_sha and treated as if that attempt were rejected,
    instead of refusing to continue.
    """
    work_dir = Path(work_dir)
    if not work_dir.exists():
        raise ValueError(f"Workspace does not exist: {work_dir}")

    checkpoints = CheckpointManager(work_dir)
    if not checkpoints.has_commits:
        raise ValueError(
            "Cannot continue AutoResearch because the workspace has no Git checkpoint."
        )

    state = read_autoresearch_state(work_dir)
    current_best_sha = autoresearch_state_current_best_sha(state)
    if current_best_sha is None:
        raise ValueError(
            "Cannot continue AutoResearch because .neurico/autoresearch_state.json "
            "does not define current_best_sha."
        )
    if not checkpoints.checkpoint_exists(current_best_sha):
        raise ValueError(
            "Cannot continue AutoResearch because current_best_sha does not exist "
            f"in this workspace Git repository: {current_best_sha}"
        )

    required_paths = [
        work_dir / "scoring" / "results.json",
        work_dir / "scoring" / "interface.md",
        *(work_dir / name for name in SEALED_REQUIRED_PATHS),
    ]

    def _missing_required():
        return [str(path.relative_to(work_dir)) for path in required_paths if not path.is_file()]

    def _disallowed_dirty():
        return [
            line
            for line in checkpoints.repo.git.status("--porcelain").splitlines()
            if line.strip() and not _is_allowed_continue_dirty_status(line)
        ]

    interrupted = read_current_attempt_details(work_dir)
    if auto_restore:
        cleanup_abandoned_staging(work_dir)
        if interrupted:
            recover_sealed_evaluator(work_dir)
            if interrupted.get("transaction"):
                _cleanup_interrupted_state_write(work_dir, interrupted["transaction"])
    if interrupted and not auto_restore:
        raise ValueError(
            f"AutoResearch attempt {interrupted['attempt_id']} was interrupted. "
            "Use --continue-recover before starting another attempt."
        )

    transaction = interrupted.get("transaction")
    history_root = Path(state["history_root"]) if state.get("history_root") else None
    # The user can override the saved history location for this run. Until
    # the first state commit only the attempt knows its actual directory.
    if interrupted.get("workspace_history"):
        history_root = (work_dir / interrupted["workspace_history"]).resolve()
        if not history_root.is_relative_to(work_dir.resolve()):
            raise ValueError("Invalid workspace history directory in the attempt marker.")
    rollback = None
    if transaction and transaction != state.get("completed_attempt"):
        rollback = interrupted["rollback_snapshot"]
        if rollback.partition(".")[0] != current_best_sha:
            raise ValueError("Recovery snapshot does not match the saved best checkpoint.")
        exclusions = _output_exclusions(work_dir, history_root)
        _record_ignored_before_reset(work_dir, interrupted, exclusions)

    status_lines = _disallowed_dirty()
    if auto_restore and (
        status_lines
        or checkpoints.current_sha() != current_best_sha
        or _missing_required()
    ):
        # An interrupted attempt can leave the working tree dirty or HEAD ahead
        # of the saved current best. Restore to current_best_sha and treat the
        # interrupted attempt as rejected. restore_checkpoint resets only tracked
        # files and preserves ignored datasets and logs.
        print(
            "⚠️  Interrupted-attempt workspace detected; restoring to the "
            f"current best checkpoint {current_best_sha[:12]} before continuing."
        )
        checkpoints.restore_checkpoint(current_best_sha)
    if rollback:
        # Reset can turn ignored candidate outputs into ordinary untracked
        # files. Archive those before checking for unrelated dirty paths.
        _restore_attempt_outputs(work_dir, rollback, "interrupted", interrupted, exclusions)
    if auto_restore:
        status_lines = _disallowed_dirty()

    if status_lines:
        raise ValueError(
            "Cannot continue AutoResearch with a dirty workspace. "
            "Commit, stash, or remove pending changes first"
            + (" (--continue-recover left untracked changes it will not delete)"
               if auto_restore else "")
            + ". Status:\n"
            + "\n".join(status_lines[:20])
        )

    current_sha = checkpoints.current_sha()
    if current_sha is None:
        raise ValueError("Cannot continue AutoResearch because Git HEAD is unavailable.")
    if current_sha != current_best_sha:
        raise ValueError(
            "Cannot continue AutoResearch because workspace HEAD does not match "
            "current_best_sha. "
            f"HEAD={current_sha}; current_best_sha={current_best_sha}"
        )
    # The state write is the commit point. An already committed attempt can
    # leave a marker behind if the process stopped just before unlinking it.
    if transaction:
        attempt_id = interrupted["attempt_id"]
        if history_root and re.fullmatch(r"[0-9a-f]{40,64}/attempt_[0-9]+", attempt_id):
            _finish_acceptance(history_root / attempt_id, transaction, rollback is None)
    elif interrupted:
        # Earlier PR builds saved a SHA-only snapshot with a text marker.
        if (snapshot_root(work_dir) / current_best_sha).exists():
            restore_ignored_outputs_snapshot(
                work_dir, current_best_sha, rejected_label="interrupted",
                extra_skip_patterns=_output_exclusions(work_dir, history_root),
            )
        else:
            warning = (
                "This legacy attempt has no recorded backup. Git was restored, but "
                "ignored outputs could not be verified. Verify or regenerate the weights "
                "before continuing."
            )
            if not acknowledge_legacy_outputs:
                raise ValueError(warning + " Then retry with --continue-recover "
                                 "--acknowledge-legacy-outputs.")
            print(f"Warning: {warning}")

    missing = _missing_required()
    if missing:
        raise ValueError(
            "Cannot continue AutoResearch because required scoring files are missing: "
            + ", ".join(missing)
        )

    baseline = ScoringResultComparator().load_summary(
        work_dir / "scoring" / "results.json", source="parent"
    )
    if not baseline.valid:
        raise ValueError(f"Invalid AutoResearch baseline: {baseline.error}")

    if interrupted:
        if not transaction or rollback:
            _revert_attempt_tips(work_dir, interrupted["attempt_id"])
        clear_current_attempt_marker(work_dir)
    return current_best_sha


def autoresearch_result_payload(autoresearch_result: AutoResearchRunResult) -> Dict[str, Any]:
    """Convert an AutoResearchRunResult into the public runner payload shape."""
    return {
        "success": autoresearch_result.success,
        "initial_sha": autoresearch_result.initial_sha,
        "current_best_sha": autoresearch_result.current_best_sha,
        "iterations": [
            {
                "iteration": item.iteration,
                "parent_sha": item.parent_sha,
                "child_sha": item.child_sha,
                "accepted": item.accepted,
                "reason": item.reason,
                "attempt_dir": str(item.attempt_dir),
                "attempt_dir_removed": item.attempt_dir_removed,
            }
            for item in autoresearch_result.iterations
        ],
    }


def _finish_bootstrap_initial_node_attempt(
    *,
    attempt_dir: Path,
    work_dir: Path,
    bootstrap_source_sha: str,
    child_sha: Optional[str],
    baseline_sha: Optional[str],
    accepted: bool,
    reason: str,
    parent_summary: ScoreSummary,
    child_summary: ScoreSummary,
    comment_result: Optional[Dict[str, Any]],
    scorer_result: Dict[str, Any],
) -> Dict[str, Any]:
    attempt_dir = Path(attempt_dir)
    results_path_value = scorer_result.get("results_path") if scorer_result else None
    results_path = Path(results_path_value) if results_path_value else None
    if results_path is not None and results_path.exists():
        shutil.copyfile(results_path, attempt_dir / "results.json")
    else:
        (attempt_dir / "results.json").write_text(
            json.dumps({"error": "results.json missing"}, indent=2),
            encoding="utf-8",
        )

    child_pointer = child_sha or baseline_sha
    (attempt_dir / "child_pointer.txt").write_text(
        f"{child_pointer}\n" if child_pointer else "",
        encoding="utf-8",
    )

    decision = {
        "parent_node_id": bootstrap_source_sha,
        "parent_sha": bootstrap_source_sha,
        "child_node_id": child_pointer,
        "child_sha": child_pointer,
        "baseline_sha": baseline_sha,
        "accepted": accepted,
        "reason": reason,
        "parent_score_summary": parent_summary.as_dict(),
        "child_score_summary": child_summary.as_dict(),
        "comment_result": comment_result,
        "scorer_result": scorer_result,
    }
    (attempt_dir / "decision.json").write_text(
        json.dumps(decision, indent=2),
        encoding="utf-8",
    )
    return {
        "success": accepted,
        "mode": "bootstrap_initial_node",
        "work_dir": str(work_dir),
        "attempt_dir": str(attempt_dir),
        "bootstrap_source_sha": bootstrap_source_sha,
        "child_sha": child_pointer,
        "baseline_sha": baseline_sha,
        "initial_sha": baseline_sha,
        "current_best_sha": baseline_sha,
        "reason": reason,
        "decision_path": str(attempt_dir / "decision.json"),
    }


def _is_allowed_continue_dirty_status(status_line: str) -> bool:
    """Allow paper-writer outputs and transient compute state during continuation."""
    rel_path = _status_line_path(status_line)
    if rel_path is None:
        return False

    for pattern in PAPER_OUTPUT_PATTERNS + DSI_SLURM_TRANSIENT_PATTERNS:
        if pattern.endswith("/") and rel_path.startswith(pattern):
            return True
        if fnmatch.fnmatch(rel_path, pattern):
            return True
    return False


def _status_line_path(status_line: str) -> Optional[str]:
    if len(status_line) < 4:
        return None
    path = status_line[3:].strip()
    if " -> " in path:
        path = path.split(" -> ", 1)[1]
    if path.startswith('"') and path.endswith('"'):
        path = path[1:-1]
    return path or None


class AutoResearchController:
    """Run ordinary AutoResearch proposal, execution, scoring, and comparison."""

    def __init__(
        self,
        idea: Dict[str, Any],
        idea_id: str,
        work_dir: Path,
        history_root: Path,
        proposal_generator: ProposalGeneratorHook,
        comment_mode: CommentModeHook,
        scorer: ScorerHook,
        checkpoint_manager: Optional[CheckpointManager] = None,
        history_manager: Optional[AttemptHistoryManager] = None,
        comparator: Optional[ScoringResultComparator] = None,
        on_iteration_complete: Optional[Callable[[int, str], None]] = None,
    ):
        self.on_iteration_complete = on_iteration_complete
        self._parent_snapshot: Optional[str] = None
        self._saved_snapshot: Optional[str] = None
        self.idea = idea
        self.idea_id = idea_id
        self.work_dir = Path(work_dir)
        self.checkpoints = checkpoint_manager or CheckpointManager(self.work_dir)
        self.history = history_manager or AttemptHistoryManager(
            history_root, idea_id, work_dir=self.work_dir
        )
        self.comparator = comparator or ScoringResultComparator()
        self.proposal_generator = proposal_generator
        self.comment_mode = comment_mode
        self.scorer = scorer

    def run(self, iterations: int) -> AutoResearchRunResult:
        """Execute ordinary AutoResearch from the current scored workspace state."""
        if iterations < 0:
            raise ValueError("iterations must be non-negative")
        require_no_unfinished_attempt(self.work_dir)
        # A new session may have different ignored weights at the same Git SHA.
        self._parent_snapshot = self._saved_snapshot = None
        self._ensure_results_json("initial")
        initial = self.checkpoints.create_checkpoint("AutoResearch initial public scored state")
        current_best_sha = initial.sha
        results: list[AutoResearchIterationResult] = []
        for iteration in range(1, iterations + 1):
            result = self.run_iteration(iteration, current_best_sha)
            results.append(result)
            if result.accepted and result.child_sha:
                current_best_sha = result.child_sha
            if self.on_iteration_complete is not None:
                # Persist progress after every iteration so a later crash
                # (e.g. a quota error or Slurm wall clock) cannot make
                # --continue-recover roll back to a pre-accept checkpoint.
                self.on_iteration_complete(iteration, current_best_sha)
                marker = read_current_attempt_details(self.work_dir)
                if result.accepted and marker.get("transaction"):
                    _finish_acceptance(result.attempt_dir, marker["transaction"], True)
                self._saved_snapshot = self._parent_snapshot
                clear_current_attempt_marker(self.work_dir)
        return AutoResearchRunResult(
            success=True,
            initial_sha=initial.sha,
            current_best_sha=current_best_sha,
            iterations=results,
        )

    def run_iteration(
        self,
        iteration: int,
        parent_sha: str,
    ) -> AutoResearchIterationResult:
        """Run one ordinary proposal, experiment, scorer, and comparison attempt."""
        parent_summary = self.comparator.load_summary(
            self.work_dir / "scoring" / "results.json", source="parent"
        )
        require_no_unfinished_attempt(self.work_dir)
        if not parent_summary.valid:
            raise ValueError(f"Invalid AutoResearch baseline: {parent_summary.error}")
        exclusions = _output_exclusions(self.work_dir, self.history.history_root)
        attempt_history = self.history.load_attempt_summaries(parent_sha)
        # Only consecutive attempts from this same baseline may share a backup.
        if not self._parent_snapshot or self._parent_snapshot.partition(".")[0] != parent_sha:
            self._parent_snapshot = new_snapshot_id(parent_sha)
        parent_snapshot = self._parent_snapshot
        if not self._saved_snapshot:
            self._saved_snapshot = parent_snapshot
        ensure_ignored_outputs_snapshot(
            self.work_dir, parent_snapshot, exclusions,
            keep_ids=(self._saved_snapshot,),
        )
        # Failed backup preparation must not appear in the next proposal's history.
        protected_untracked = sorted(public_untracked_paths(self.work_dir))
        attempt_dir = self.history.next_attempt_dir(parent_sha)
        attempt_marker = self._attempt_id(attempt_dir)
        self._ensure_whiteboard_before(attempt_dir)
        marker = {
            "attempt_id": attempt_marker,
            "transaction": uuid.uuid4().hex,
            "rollback_snapshot": self._saved_snapshot,
            "protected_untracked": protected_untracked,
        }
        history = self.history.history_root.resolve()
        workspace = self.work_dir.resolve()
        if history.is_relative_to(workspace):
            marker["workspace_history"] = history.relative_to(workspace).as_posix()
        atomic_write_json(self.work_dir / ATTEMPT_STATE_PATH, marker)

        def restore_parent() -> None:
            _record_ignored_before_reset(self.work_dir, marker, exclusions)
            self.checkpoints.restore_checkpoint(parent_sha)
            _restore_attempt_outputs(
                self.work_dir, parent_snapshot, attempt_dir.name, marker, exclusions
            )
            self._revert_whiteboard_for(attempt_marker)

        proposal = ""
        comment_result: Dict[str, Any] = {}
        pre_scoring_error: Optional[str] = None
        # A failed seal is an infrastructure error. Leave the marker and backup
        # intact for recovery, even if no active sealed directory was published.
        try:
            sealed_dir = seal_scoring_files(self.work_dir)
        except Exception as exc:
            raise RuntimeError(
                f"AutoResearch scoring seal failed: {exc}. Fix it and retry with --continue-recover."
            ) from exc
        if sealed_dir is None:
            raise RuntimeError("No evaluator to seal. Restore it and retry with --continue-recover.")

        unseal_error: Optional[Exception] = None
        try:
            proposal_result = self._call_proposal_generator(
                parent_sha=parent_sha,
                attempt_dir=attempt_dir,
                attempt_history=attempt_history,
            )
            proposal = self._resolve_proposal_text(attempt_dir, proposal_result)
            self.history.write_proposal(attempt_dir, proposal)
            comment_result = self.comment_mode(self._idea_with_comments(proposal), self.work_dir)
        except Exception as exc:
            pre_scoring_error = f"AutoResearch proposal/comment stage failed: {exc}"
            comment_result = {
                "success": False,
                "error": pre_scoring_error,
            }
        finally:
            # Shared unsealing is best-effort. Legacy scoring must wait until
            # the active evaluator has been restored and retired completely.
            try:
                verify_sealed_scoring_manifest(sealed_dir)
                unseal_scoring_files(self.work_dir, sealed_dir)
            except (OSError, RuntimeError) as exc:
                unseal_error = exc

        # Check after finally so a worker interrupt still propagates.
        active = sealed_dir_for(self.work_dir)
        if unseal_error or active.exists():
            detail = f": {unseal_error}" if unseal_error else ""
            raise RuntimeError(
                f"Evaluator restoration incomplete at {active}{detail}. "
                "Fix the problem and retry with --continue-recover."
            ) from unseal_error

        if pre_scoring_error is not None:
            self._move_dsi_slurm_artifacts_to_attempt(attempt_dir)
            candidate_summary = ScoreSummary(
                valid=False,
                source="candidate",
                error=pre_scoring_error,
            )
            self._clear_stale_results_json()
            results_path = self.work_dir / "scoring" / "results.json"
            results_path.parent.mkdir(parents=True, exist_ok=True)
            results_path.write_text(
                json.dumps(
                    {
                        "overall_satisfied": False,
                        "error": candidate_summary.error,
                        "generated_by": "autoresearch",
                        "created_at": utc_now(),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            child_sha: Optional[str] = None
            checkpoint_error: Optional[str] = None
            try:
                child_sha = self.checkpoints.create_checkpoint(
                    f"AutoResearch failed candidate iteration {iteration}"
                ).sha
            except Exception as exc:
                checkpoint_error = str(exc)
            reason = candidate_summary.error or "AutoResearch pre-scoring stage failed."
            if checkpoint_error:
                reason = f"Candidate could not be checkpointed: {checkpoint_error}"
            decision = {
                "parent_node_id": parent_sha,
                "parent_sha": parent_sha,
                "child_node_id": child_sha,
                "child_sha": child_sha,
                "accepted": False,
                "reason": reason,
                "parent_score_summary": parent_summary.as_dict(),
                "child_score_summary": candidate_summary.as_dict(),
                "comment_result": comment_result,
                "scorer_result": {},
            }
            if child_sha:
                self.history.complete_attempt(
                    attempt_dir=attempt_dir,
                    parent_sha=parent_sha,
                    child_sha=child_sha,
                    results_path=results_path,
                    decision=decision,
                )
            else:
                self._record_failed_before_checkpoint(
                    attempt_dir=attempt_dir,
                    parent_sha=parent_sha,
                    results_path=results_path,
                    decision=decision,
                )
            restore_parent()
            if self.on_iteration_complete is None:
                clear_current_attempt_marker(self.work_dir)
            return AutoResearchIterationResult(
                iteration=iteration,
                parent_sha=parent_sha,
                child_sha=child_sha,
                attempt_dir=attempt_dir,
                accepted=False,
                reason=reason,
                proposal=proposal,
                comment_result=comment_result,
                scorer_result={},
                parent_summary=parent_summary,
                candidate_summary=candidate_summary,
            )

        self._clear_stale_results_json()
        try:
            scorer_result = self.scorer(self.work_dir)
        except Exception as exc:
            scorer_result = {
                "success": False,
                "error": f"AutoResearch scorer raised an exception: {exc}",
            }
        results_path = self._ensure_results_json("candidate", scorer_result)
        self._move_dsi_slurm_artifacts_to_attempt(attempt_dir)
        child_sha: Optional[str] = None
        checkpoint_error: Optional[str] = None
        try:
            child_sha = self.checkpoints.create_checkpoint(
                f"AutoResearch candidate iteration {iteration}"
            ).sha
        except Exception as exc:
            checkpoint_error = str(exc)
        # An evaluator can write plausible results before failing its final checks.
        if scorer_result.get("success", False):
            candidate_summary = self.comparator.load_summary(results_path, source="candidate")
            comparison = self.comparator.compare(parent_summary, candidate_summary)
            accepted = comparison.accepted and child_sha is not None
            reason = comparison.reason
        else:
            accepted = False
            reason = scorer_result.get("error") or "Candidate scorer did not report success"
            candidate_summary = ScoreSummary(valid=False, source="candidate", error=reason)
        if checkpoint_error:
            accepted = False
            reason = f"Candidate could not be checkpointed: {checkpoint_error}"
        decision = {
            "parent_node_id": parent_sha,
            "parent_sha": parent_sha,
            "child_node_id": child_sha,
            "child_sha": child_sha,
            "accepted": False,
            "reason": reason,
            "parent_score_summary": parent_summary.as_dict(),
            "child_score_summary": candidate_summary.as_dict(),
            "comment_result": comment_result,
            "scorer_result": scorer_result,
        }
        if accepted:
            decision["pending_acceptance"] = marker["transaction"]
        if child_sha:
            self.history.complete_attempt(
                attempt_dir=attempt_dir,
                parent_sha=parent_sha,
                child_sha=child_sha,
                results_path=results_path,
                decision=decision,
            )
        else:
            self._record_failed_before_checkpoint(
                attempt_dir=attempt_dir,
                parent_sha=parent_sha,
                results_path=results_path,
                decision=decision,
            )
        if not accepted:
            restore_parent()
        else:
            # Publish the accepted generation before committing the decision.
            # Until then recovery still owns the previously saved baseline.
            assert child_sha is not None
            accepted_snapshot = new_snapshot_id(child_sha)
            ensure_ignored_outputs_snapshot(
                self.work_dir, accepted_snapshot, exclusions,
                keep_ids=(self._saved_snapshot, parent_snapshot),
            )
            self._parent_snapshot = accepted_snapshot
            if self.on_iteration_complete is None:
                _finish_acceptance(attempt_dir, marker["transaction"], True)
        if self.on_iteration_complete is None:
            clear_current_attempt_marker(self.work_dir)
        return AutoResearchIterationResult(
            iteration=iteration,
            parent_sha=parent_sha,
            child_sha=child_sha,
            attempt_dir=attempt_dir,
            accepted=accepted,
            reason=reason,
            proposal=proposal,
            comment_result=comment_result,
            scorer_result=scorer_result,
            parent_summary=parent_summary,
            candidate_summary=candidate_summary,
        )

    def _call_proposal_generator(
        self,
        *,
        parent_sha: str,
        attempt_dir: Path,
        attempt_history: list[Dict[str, Any]],
    ) -> Any:
        return invoke_proposal_generator(
            self.proposal_generator,
            idea=self.idea,
            work_dir=self.work_dir,
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
            attempt_history=attempt_history,
        )

    def _ensure_whiteboard_before(self, attempt_dir: Path) -> None:
        live = whiteboard_path(self.work_dir)
        if not live.exists():
            Whiteboard(self.work_dir).load().save()
        before = Path(attempt_dir) / "whiteboard_before.json"
        before.parent.mkdir(parents=True, exist_ok=True)
        if not before.exists():
            shutil.copyfile(live, before)

    def _restore_whiteboard_before(self, attempt_dir: Path) -> None:
        before = Path(attempt_dir) / "whiteboard_before.json"
        if not before.exists():
            raise RuntimeError(f"Missing AutoResearch whiteboard_before.json: {before}")
        live = whiteboard_path(self.work_dir)
        live.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(before, live)

    def _ensure_results_json(
        self,
        stage: str,
        scorer_result: Optional[Dict[str, Any]] = None,
    ) -> Path:
        """
        Ensure a public scoring/results.json exists for node traceability.

        If the scorer fails before producing results.json, write a small public
        failure payload so the candidate state can still be checkpointed.
        """
        return ensure_results_json(
            self.work_dir,
            stage,
            scorer_result,
            created_at=utc_now(),
        )

    @staticmethod
    def _resolve_proposal_text(attempt_dir: Path, proposal_result: Any) -> str:
        proposal_path = Path(attempt_dir) / "proposal.md"
        if isinstance(proposal_result, str):
            return proposal_result
        if isinstance(proposal_result, dict):
            if isinstance(proposal_result.get("proposal"), str):
                return proposal_result["proposal"]
            path_value = proposal_result.get("proposal_path")
            if path_value and Path(path_value).exists():
                return Path(path_value).read_text(encoding="utf-8")
        if proposal_path.exists():
            return proposal_path.read_text(encoding="utf-8")
        raise RuntimeError("Proposal generator did not return or write proposal.md")

    def _idea_with_comments(self, proposal: str) -> Dict[str, Any]:
        return idea_with_comments(self.idea, proposal)

    def _clear_stale_results_json(self) -> None:
        clear_stale_results_json(self.work_dir)

    def _attempt_id(self, attempt_dir: Path) -> str:
        """Stable id for the attempt used to attribute whiteboard mutations.

        Format matches the on-disk layout: <safe_parent_sha>/<attempt_N>.
        Recorded on tips by clear_tip / prune_tip so a rejection can be
        rolled back with `revert_attempt`.
        """
        return attempt_id_for(self.history.history_root, attempt_dir)

    def _revert_whiteboard_for(self, attempt_id: str) -> None:
        """Undo any clear/prune the comment_handler or proposer made this attempt.

        The rejected code change is being rolled back by `restore_checkpoint`,
        so tips the handler claimed as incorporated no longer are, and tips
        the proposer pruned as wrong were pruned based on a plan that will
        not survive. Adds are left alone: their content is the learning we
        want to keep across rejection.
        """
        if not attempt_id:
            return
        try:
            _revert_attempt_tips(self.work_dir, attempt_id)
        except Exception:
            # Whiteboard is best-effort; never fail an iteration over it.
            pass

    def _move_dsi_slurm_artifacts_to_attempt(self, attempt_dir: Path) -> None:
        move_dsi_slurm_artifacts(
            self.work_dir,
            Path(attempt_dir) / DSI_SLURM_ARTIFACTS_DIR,
        )

    def _record_failed_before_checkpoint(
        self,
        attempt_dir: Path,
        parent_sha: str,
        results_path: Path,
        decision: Dict[str, Any],
        failure_results: Optional[Dict[str, Any]] = None,
    ) -> None:
        attempt_dir = Path(attempt_dir)
        (attempt_dir / "child_pointer.txt").write_text("", encoding="utf-8")
        results_path = Path(results_path)
        if failure_results is not None:
            (attempt_dir / "results.json").write_text(
                json.dumps(failure_results, indent=2),
                encoding="utf-8",
            )
        elif results_path.exists():
            shutil.copyfile(results_path, attempt_dir / "results.json")
        else:
            (attempt_dir / "results.json").write_text(
                json.dumps({"error": "results.json missing"}, indent=2),
                encoding="utf-8",
            )
        decision_payload = dict(decision)
        decision_payload.setdefault("parent_sha", parent_sha)
        decision_payload.setdefault("child_sha", None)
        (attempt_dir / "decision.json").write_text(
            json.dumps(decision_payload, indent=2),
            encoding="utf-8",
        )

        self.history._snapshot_whiteboard(attempt_dir)


def run_autoresearch_loop(
    idea: Dict[str, Any],
    idea_id: str,
    work_dir: Path,
    history_root: Path,
    iterations: int,
    provider: str = "claude",
    templates_dir: Optional[Path] = None,
    full_permissions: bool = True,
    proposal_timeout: int = 900,
    comment_timeout: int = 1800,
    scorer_timeout: int = 600,
    on_iteration_complete: Optional[Callable[[int, str], None]] = None,
) -> AutoResearchRunResult:
    """Run ordinary AutoResearch with NeuriCo's proposer, worker, and scorer."""
    from agents.autoresearch_proposer import run_autoresearch_proposer
    from agents.comment_handler import run_comment_handler
    from core.scorer import run_scorer

    work_dir = Path(work_dir)
    if templates_dir is None:
        templates_dir = Path(__file__).parent.parent.parent / "templates"

    def proposal_generator(
        idea_payload: Dict[str, Any],
        proposal_work_dir: Path,
        parent_sha: str,
        attempt_dir: Path,
        attempt_history: list[Dict[str, Any]],
    ) -> Dict[str, Any]:
        return run_autoresearch_proposer(
            idea=idea_payload,
            work_dir=proposal_work_dir,
            parent_sha=parent_sha,
            attempt_dir=attempt_dir,
            provider=provider,
            templates_dir=templates_dir,
            timeout=proposal_timeout,
            full_permissions=full_permissions,
            attempt_history=attempt_history,
        )

    def comment_mode(comment_idea: Dict[str, Any], comment_work_dir: Path) -> Dict[str, Any]:
        return run_comment_handler(
            idea=comment_idea,
            work_dir=comment_work_dir,
            provider=provider,
            templates_dir=templates_dir,
            timeout=comment_timeout,
            full_permissions=full_permissions,
            legacy_candidate=True,
        )

    def scorer(score_work_dir: Path) -> Dict[str, Any]:
        return run_scorer(
            work_dir=score_work_dir,
            timeout=scorer_timeout,
            idea=idea,
        )

    controller = AutoResearchController(
        idea=idea,
        idea_id=idea_id,
        work_dir=work_dir,
        history_root=history_root,
        proposal_generator=proposal_generator,
        comment_mode=comment_mode,
        scorer=scorer,
        on_iteration_complete=on_iteration_complete,
    )
    return controller.run(iterations=iterations)


def normalized_margin(prop: Dict[str, Any]) -> float:
    """
    Relative target margin for one scorer property.

    For max properties the margin is (value - target) / max(abs(target), 1).
    For min properties the margin is (target - value) / max(abs(target), 1).
    Higher margin is better.
    """
    value = ScoringResultComparator._finite_float(prop["value"], "value")
    target = ScoringResultComparator._finite_float(prop["target"], "target")
    direction = prop["direction"]
    denom = max(abs(target), 1.0)
    if direction == "max":
        return (value - target) / denom
    if direction == "min":
        return (target - value) / denom
    raise ValueError(f"Unknown direction: {direction}")
