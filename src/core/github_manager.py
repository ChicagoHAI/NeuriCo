"""
GitHub Manager - Handles GitHub repository operations

This module manages:
1. Creating repositories (in an organization or personal account)
2. Cloning repositories locally
3. Committing and pushing changes
4. Creating pull requests (optional)
"""

from pathlib import Path
from typing import Optional, Dict, Any
import base64
import os
import subprocess
import shlex
import tempfile
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit

from core.agent_cli import model_slug
from core.security import (
    MAX_PUBLISH_BYTES,
    binary_files_with_secrets,
    sanitize_files,
    sanitize_logs_directory,
)

try:
    from github import Github, GithubException, Auth
    PYGITHUB_AVAILABLE = True
except ImportError:
    PYGITHUB_AVAILABLE = False
    print("Warning: PyGithub not installed. Install with: pip install PyGithub")

try:
    from git import Commit, GitCommandError, Reference, Repo
    from git.remote import PushInfo
    GITPYTHON_AVAILABLE = True
except ImportError:
    GITPYTHON_AVAILABLE = False
    print("Warning: GitPython not installed. Install with: pip install GitPython")

from .config_loader import ConfigLoader

# Only these rules in the AutoResearch checkpoint block are publication exceptions.
PUBLISH_DESPITE_CHECKPOINT_EXCLUDE = (b"paper/", b"paper_draft/")


def strip_url_credentials(url: str) -> str:
    """Return ``url`` without any ``user[:password]@`` part.

    Older NeuriCo versions cloned with ``https://<token>@github.com/...`` and
    Git stored that URL in ``.git/config``, where research agents could read
    the token. Only http(s) URLs carry credentials this way; others are
    returned unchanged.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if parts.scheme not in ("http", "https") or "@" not in parts.netloc:
        return url
    host = parts.netloc.rsplit("@", 1)[1]
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


# The only host that receives the GitHub token. NeuriCo talks to github.com
# through PyGithub's default API endpoint; GitHub Enterprise is not supported.
GITHUB_HOST = "github.com"

_REMOTE_URL_KEYS = r"^remote\..*\.(url|pushurl)$"


class RemoteCredentialScrubError(RuntimeError):
    """A workspace's Git remotes still hold credentials after cleanup."""


def _plain_git_environment() -> Dict[str, str]:
    """Environment for Git commands that must act on the given directory only."""
    environment = dict(os.environ)
    for name in list(environment):
        if name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_CONFIG",
                    "GIT_INDEX_FILE") or name.startswith("GIT_CONFIG_"):
            environment.pop(name)
    return environment


def _run_git(repo_path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo_path), *args],
        capture_output=True, text=True, check=False, env=_plain_git_environment(),
    )


def _workspace_owns_repository(repo_path: Path) -> bool:
    """Whether ``repo_path`` is the top level of its own Git repository.

    Git searches parent directories for a repository, so a run folder without
    its own ``.git`` resolves to an enclosing checkout (such as NeuriCo
    itself). That repository is not the workspace's and must not be edited.
    """
    try:
        result = _run_git(repo_path, "rev-parse", "--show-toplevel")
    except OSError:
        return False
    if result.returncode == 0:
        toplevel = result.stdout.strip()
        return bool(toplevel) and os.path.realpath(toplevel) == os.path.realpath(repo_path)
    if (Path(repo_path) / ".git").exists():
        # The workspace has a repository Git cannot open; its config may still
        # hold a token an agent could read.
        raise RemoteCredentialScrubError(
            f"Cannot inspect the Git repository in {repo_path}: "
            f"{result.stderr.strip() or 'git rev-parse failed'}"
        )
    return False


def _remote_urls_with_credentials(repo_path: Path) -> list:
    """``(key, url)`` pairs in the repo's own config whose URL holds credentials."""
    result = _run_git(repo_path, "config", "--local", "--get-regexp", _REMOTE_URL_KEYS)
    if result.returncode == 1 and not result.stdout.strip():
        return []  # no remote URLs configured
    if result.returncode != 0:
        raise RemoteCredentialScrubError(
            f"Cannot read Git remotes in {repo_path}: "
            f"{result.stderr.strip() or 'git config failed'}"
        )
    found = []
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        if strip_url_credentials(value) != value:
            found.append((key, value))
    return found


def scrub_remote_credentials(repo_path: Path) -> list:
    """Remove credentials embedded in any remote URL of the repo at ``repo_path``.

    Returns the names of the remotes that were rewritten. Only a repository
    rooted at ``repo_path`` is edited; a directory without its own repository
    is left alone. Raises :class:`RemoteCredentialScrubError` when Git cannot
    rewrite the config (for example because it is locked) or a credential is
    still stored afterwards, so callers never launch an agent next to it.
    """
    repo_path = Path(repo_path)
    if not _workspace_owns_repository(repo_path):
        return []
    cleaned = []
    for key, value in _remote_urls_with_credentials(repo_path):
        # --fixed-value with the exact old value keeps multi-URL remotes intact.
        result = _run_git(
            repo_path, "config", "--local", "--fixed-value", "--replace-all",
            key, strip_url_credentials(value), value,
        )
        name = key.split(".", 1)[1].rsplit(".", 1)[0]
        if result.returncode != 0:
            raise RemoteCredentialScrubError(
                f"Cannot remove stored credentials from Git remote '{name}' in "
                f"{repo_path}: {result.stderr.strip() or 'git config failed'}"
            )
        if name not in cleaned:
            cleaned.append(name)
    remaining = _remote_urls_with_credentials(repo_path)
    if remaining:
        names = sorted({key.split(".", 1)[1].rsplit(".", 1)[0] for key, _ in remaining})
        raise RemoteCredentialScrubError(
            f"Git remote(s) in {repo_path} still store credentials: {', '.join(names)}"
        )
    return cleaned


# Largest file pushed to GitHub; the same boundary bounds the secret scanners.
MAX_FILE_SIZE = MAX_PUBLISH_BYTES


class GitHubManager:
    """
    Manages GitHub operations for research projects.

    Requires GITHUB_TOKEN environment variable to be set.
    """

    def __init__(self,
                 org_name: Optional[str] = None,
                 token: Optional[str] = None,
                 workspace_dir: Optional[Path] = None,
                 require_org: bool = False):
        """
        Initialize GitHub manager.

        Args:
            org_name: GitHub organization name. If None/empty, uses personal account.
            token: GitHub personal access token. If None, reads from GITHUB_TOKEN env var.
            workspace_dir: Directory for cloning repos (default: project_root/workspace)
            require_org: Fail instead of falling back to the personal account
                when an explicitly configured organization is inaccessible.
        """
        self.org_name = org_name or None  # Normalize empty string to None
        self.require_org = require_org

        # Get token from parameter or environment
        self.token = token or os.getenv('GITHUB_TOKEN')
        if not self.token:
            raise ValueError(
                "GitHub token not provided. Either pass token parameter or set GITHUB_TOKEN environment variable."
            )

        # Set workspace directory
        if workspace_dir is None:
            config_loader = ConfigLoader()
            workspace_dir = config_loader.get_workspace_parent_dir()

        self.workspace_dir = Path(workspace_dir)

        # Auto-create if configured
        config_loader = ConfigLoader()
        if config_loader.should_auto_create_workspace():
            self.workspace_dir.mkdir(parents=True, exist_ok=True)

        # Initialize PyGithub
        if not PYGITHUB_AVAILABLE:
            raise ImportError("PyGithub is required. Install with: pip install PyGithub")

        # Use new Auth API (fixes deprecation warning and potential issues)
        auth = Auth.Token(self.token)
        self.github = Github(auth=auth)

        # Resolve owner: organization or personal account
        # Both AuthenticatedUser and Organization support create_repo() and get_repo()
        self.use_personal_account = False
        self.owner = None
        self.owner_name = None

        if self.org_name:
            # User specified an organization — try to access it
            try:
                self.owner = self.github.get_organization(self.org_name)
                self.owner_name = self.org_name
                print(f"✓ Connected to GitHub organization: {self.org_name}")
            except GithubException as e:
                if self.require_org:
                    raise ValueError(
                        f"Failed to access configured GitHub organization "
                        f"'{self.org_name}': {e}"
                    ) from e
                print(f"⚠️  Cannot access organization '{self.org_name}': {e}")
                print(f"   Falling back to your personal GitHub account...")
                self._setup_personal_account()
        else:
            # No organization specified — use personal account
            self._setup_personal_account()

    def _setup_personal_account(self):
        """Configure GitHub manager to use the authenticated user's personal account."""
        try:
            self.owner = self.github.get_user()
            self.owner_name = self.owner.login
            self.use_personal_account = True
            print(f"✓ Using personal GitHub account: {self.owner_name}")
        except GithubException as e:
            raise ValueError(f"Failed to access personal GitHub account: {e}")

    def create_research_repo(self,
                           idea_id: str,
                           title: str,
                           description: Optional[str] = None,
                           private: bool = False,
                           domain: Optional[str] = None,
                           provider: Optional[str] = None,
                           no_hash: bool = False,
                           hypothesis: Optional[str] = None,
                           auto_init: bool = True,
                           exact_repo_name: Optional[str] = None,
                           model: Optional[str] = None) -> Dict[str, Any]:
        """
        Create a new repository in the organization for research.

        Args:
            idea_id: Unique idea identifier
            title: Research title
            description: Repository description
            private: Whether to make repo private (default: False/public)
            domain: Research domain (optional, helps with naming)
            provider: AI provider (claude, codex, agy)
            no_hash: If True, skip random hash in repo name (use when only one person runs the idea)
            hypothesis: Research hypothesis (fallback for naming when the title is unusable)
            auto_init: Whether GitHub should create an initial commit. Disable when
                attaching an existing local workspace to the new repository.
            exact_repo_name: Reuse this exact name instead of generating one. Used
                only when restoring a previously recorded publication destination.
            model: Model the provider runs (optional, appended to the repo name)

        Returns:
            Dictionary with repo information:
            - repo_name: Name of created repository
            - repo_url: HTTPS URL for the repository
            - clone_url: URL for cloning
            - local_path: Local path where repo will be cloned
        """
        # First-time repositories receive the established generated name. A
        # deleted publication destination must instead be reconstructed with
        # its exact recorded name.
        repo_name = exact_repo_name or self._generate_repo_name(
            title,
            domain,
            idea_id,
            provider=provider,
            no_hash=no_hash,
            hypothesis=hypothesis,
            model=model,
        )

        # Create description (must be single line, no newlines allowed by GitHub)
        if description is None:
            description = title

        description += f" | Generated by NeuriCo on {datetime.now().strftime('%Y-%m-%d')}"

        # Ensure no control characters (replace newlines/tabs with spaces)
        description = description.replace('\n', ' ').replace('\r', ' ').replace('\t', ' ')
        # Collapse multiple spaces
        description = ' '.join(description.split())

        account_label = f"Personal account ({self.owner_name})" if self.use_personal_account else f"Organization: {self.owner_name}"
        print(f"\n📦 Creating GitHub repository...")
        print(f"   {account_label}")
        print(f"   Name: {repo_name}")
        print(f"   Visibility: {'Private' if private else 'Public'}")

        try:
            create_options = dict(
                name=repo_name,
                description=description,
                private=private,
                auto_init=auto_init,
            )
            # A gitignore template requires GitHub to create an initial commit.
            # Existing HITL workspaces instead attach to an empty remote so their
            # established history remains authoritative.
            if auto_init:
                create_options["gitignore_template"] = "Python"
            repo = self.owner.create_repo(**create_options)

            print(f"✅ Repository created: {repo.html_url}")

            # Wait a moment for repo to be fully initialized
            import time
            time.sleep(2)

            return {
                'repo_name': repo_name,
                'repo_url': repo.html_url,
                'clone_url': repo.clone_url,
                'ssh_url': repo.ssh_url,
                'local_path': self.workspace_dir / repo_name,
                'repo_object': repo,
                'private': bool(repo.private),
            }

        except GithubException as e:
            if e.status == 422 and 'already exists' in str(e):
                # Repository already exists
                print(f"ℹ️  Repository {repo_name} already exists, using existing repo")
                repo = self.owner.get_repo(repo_name)
                return {
                    'repo_name': repo_name,
                    'repo_url': repo.html_url,
                    'clone_url': repo.clone_url,
                    'ssh_url': repo.ssh_url,
                    'local_path': self.workspace_dir / repo_name,
                    'repo_object': repo,
                    'private': bool(repo.private),
                }
            else:
                # Provide detailed error information
                error_msg = f"Failed to create repository: {e}\n"
                error_msg += f"  Status: {e.status}\n"
                error_msg += f"  Message: {e.data if hasattr(e, 'data') else 'N/A'}"
                raise RuntimeError(error_msg)

    def _git_auth_environment(self, url: str) -> Dict[str, str]:
        """Environment that authenticates one Git process to GitHub over HTTPS.

        The token travels in an ``http.<url>.extraHeader`` set through
        ``GIT_CONFIG_*`` variables, so it is never written to ``.git/config``
        or to the remote URL, where a later research agent could read it.
        The header is scoped to ``https://github.com/``: a remote that fetches
        from GitHub but pushes elsewhere never receives the token.
        """
        environment = {"GIT_TERMINAL_PROMPT": "0"}
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
        except ValueError:
            return environment
        if parts.scheme == "https" and host == GITHUB_HOST and self.token:
            basic_auth = base64.b64encode(
                f"x-access-token:{self.token}".encode("utf-8")
            ).decode("ascii")
            environment.update(
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0=f"http.https://{GITHUB_HOST}/.extraHeader",
                GIT_CONFIG_VALUE_0=f"Authorization: Basic {basic_auth}",
            )
        return environment

    def _redact_token(self, text: str) -> str:
        """Hide this manager's token in text that may be printed or raised."""
        if self.token:
            text = text.replace(self.token, "***")
        return text

    def attach_remote(self, repo_path: Path, clone_url: str) -> None:
        """Attach a GitHub remote to an existing repository without fetching it."""
        if not GITPYTHON_AVAILABLE:
            raise ImportError("GitPython is required. Install with: pip install GitPython")

        repo = Repo(repo_path)
        clone_url = strip_url_credentials(clone_url)
        try:
            origin = repo.remote("origin")
        except ValueError:
            repo.create_remote("origin", clone_url)
        else:
            origin.set_url(clone_url)

    def get_research_repo(self, repo_name: str) -> Dict[str, Any]:
        """Return repository metadata without cloning or fetching its contents."""
        repo = self.owner.get_repo(repo_name)
        return {
            "repo_name": repo_name,
            "repo_url": repo.html_url,
            "clone_url": repo.clone_url,
            "ssh_url": repo.ssh_url,
            "local_path": self.workspace_dir / repo_name,
            "repo_object": repo,
            "private": bool(repo.private),
        }

    def clone_repo(self, clone_url: str, local_path: Path) -> 'Repo':
        """
        Clone repository to local path.

        Args:
            clone_url: HTTPS clone URL
            local_path: Where to clone the repository

        Returns:
            GitPython Repo object
        """
        if not GITPYTHON_AVAILABLE:
            raise ImportError("GitPython is required. Install with: pip install GitPython")

        clone_url = strip_url_credentials(clone_url)

        print(f"\n📥 Cloning repository...")
        print(f"   Destination: {local_path}")

        try:
            # Remove if exists
            if local_path.exists():
                import shutil
                shutil.rmtree(local_path)

            # Clone with a per-process auth header so the stored origin URL
            # stays credential-free.
            repo = Repo.clone_from(
                clone_url, local_path, env=self._git_auth_environment(clone_url)
            )
            print(f"✅ Repository cloned successfully")

            return repo

        except GitCommandError as e:
            raise RuntimeError(
                f"Failed to clone repository: {self._redact_token(str(e))}"
            )

    def commit_and_push(self,
                       repo_path: Path,
                       commit_message: str,
                       branch: str = "main",
                       push_if_clean: bool = False) -> bool:
        """
        Commit all changes and push to GitHub.

        Args:
            repo_path: Path to local repository
            commit_message: Commit message
            branch: Branch name (default: main)
            push_if_clean: Push even when the selected commit is already
                present in the remote-tracking branch.

        AutoResearch paper snapshots use a separate ref so publishing leaves
        the local experiment at its scored checkpoint.

        Returns:
            True if successful
        """
        if not GITPYTHON_AVAILABLE:
            raise ImportError("GitPython is required. Install with: pip install GitPython")

        print(f"\n📝 Committing and pushing changes...")

        try:
            repo = Repo(repo_path)

            # Configure git user (if not set)
            try:
                repo.config_reader().get_value("user", "name")
            except:
                # Set default user
                with repo.config_writer() as git_config:
                    git_config.set_value("user", "name", "NeuriCo")
                    git_config.set_value("user", "email", "noreply@neurico.dev")

            # Sanitize log files before adding (remove any leaked API keys)
            logs_dir = Path(repo_path) / "logs"
            if logs_dir.exists():
                sanitized_count = sanitize_logs_directory(logs_dir)
                if sanitized_count > 0:
                    print(f"   ✓ Sanitized {sanitized_count} log file(s)")

            paper_files = self._checkpoint_paper_files(repo)
            publication_ref = Reference(repo, f"refs/neurico/publications/{branch}")
            previous = publication_ref.commit if publication_ref.is_valid() else None
            source = "HEAD"
            if repo.head.is_valid() and (paper_files or previous):
                # A paper is a publication artifact, not a scored experiment.
                # Keep both HEAD and the real index at the continuation checkpoint.
                with tempfile.TemporaryDirectory() as tmp, repo.git.custom_environment(
                    GIT_INDEX_FILE=str(Path(tmp) / "index"), GIT_LITERAL_PATHSPECS="1"
                ):
                    repo.git.read_tree("HEAD")
                    self._stage_publication(repo, repo_path, paper_files)
                    tree = repo.git.write_tree()
                snapshot = self._publication_commit(repo, tree, previous, commit_message)
                if snapshot is not None:
                    repo.git.update_ref(publication_ref.path, snapshot.hexsha)
                    source = publication_ref.path
                has_changes = False
            else:
                self._stage_publication(repo, repo_path, paper_files)
                has_changes = repo.is_dirty(untracked_files=True)
                if has_changes:
                    repo.index.commit(commit_message)
                    print(f"   ✓ Committed: {commit_message}")

            unpushed = not has_changes and self._has_unpushed_commits(repo, branch, source)
            if has_changes or push_if_clean or unpushed:
                # Authenticate only the Git process. Never persist a token in
                # the workspace's remote URL where a later agent could read it,
                # and remove one left there by older NeuriCo versions.
                scrub_remote_credentials(Path(repo_path))
                origin = repo.remote('origin')
                origin_url = list(repo.remote('origin').urls)[0]
                git_environment = self._git_auth_environment(origin_url)

                # Push with an explicit destination so it works even if
                # the local branch name differs (e.g., "master" vs "main" on older git)
                with repo.git.custom_environment(**git_environment):
                    push_results = origin.push(f"{source}:refs/heads/{branch}")
                if not push_results:
                    raise RuntimeError("GitHub push returned no status.")

                failure_flags = (
                    PushInfo.ERROR
                    | PushInfo.REJECTED
                    | PushInfo.REMOTE_REJECTED
                    | PushInfo.REMOTE_FAILURE
                    | PushInfo.NO_MATCH
                )
                failures = [
                    result for result in push_results if result.flags & failure_flags
                ]
                if failures:
                    details = "; ".join(
                        str(result.summary).strip() or "GitHub rejected the push."
                        for result in failures
                    )
                    raise RuntimeError(f"GitHub push failed: {details}")
                print(f"   ✓ Pushed to {branch}")

                return True
            else:
                print("   ℹ️  No changes to commit")
                return False

        except GitCommandError as e:
            raise RuntimeError(f"Failed to commit and push: {e}")

    def _stage_publication(self, repo: 'Repo', repo_path: Path, paper_files: list) -> None:
        # Add all files
        repo.git.add(A=True)
        if paper_files:
            repo.git.add("--force", "--", *paper_files)

        # Redact API key values in every staged text file, not only logs:
        # agents can write a key into code, notes or result files.
        staged = [f for f in repo.git.diff("--cached", "--name-only", "--diff-filter=AM", "-z").split("\0") if f]
        redacted = sanitize_files(Path(repo_path), staged)
        if redacted:
            repo.git.add("--", *redacted)
            print(f"   ✓ Redacted API keys in {len(redacted)} file(s): {', '.join(redacted[:10])}")
        # Binary files that hold a key (core dumps carry the whole process
        # environment) cannot be redacted; keep them out of the commit.
        leaking = binary_files_with_secrets(Path(repo_path), staged)
        if leaking:
            repo.git.reset("--", *leaking)
            print(f"   ⚠️  Excluded {len(leaking)} binary file(s) containing API keys or core dumps: "
                  f"{', '.join(leaking[:10])}")

        # Unstage files over the publish size limit
        large_files = self._unstage_large_files(repo, repo_path)
        if large_files:
            for lf_path, lf_size in large_files:
                size_mb = lf_size / (1024 * 1024)
                print(f"   ⚠️  Skipped large file ({size_mb:.1f}MB > {MAX_FILE_SIZE // (1024 * 1024)}MB limit): {lf_path}")
            print(f"   ⚠️  {len(large_files)} file(s) excluded from commit due to the {MAX_FILE_SIZE // (1024 * 1024)}MB file size limit.")
            print(f"      These files remain in your local workspace but are not pushed to GitHub.")

    @staticmethod
    def _publication_commit(repo: 'Repo', tree: str, previous, message: str) -> Optional['Commit']:
        """Link successive snapshots without merging remote edits into the experiment."""
        head = repo.head.commit
        parents = [head]
        if previous is not None:
            if repo.is_ancestor(head, previous):
                if previous.tree.hexsha == tree:
                    return previous
                parents = [previous]
            elif not repo.is_ancestor(previous, head):
                parents.append(previous)
        if parents == [head] and tree == head.tree.hexsha:
            return None
        return Commit.create_from_tree(
            repo, repo.tree(tree), message, parent_commits=parents, head=False
        )

    @staticmethod
    def _checkpoint_paper_files(repo: 'Repo') -> list:
        """Skip only paper rules inserted by CheckpointManager, keeping other ignores."""
        root = Path(repo.working_tree_dir)
        exclude = Path(repo.git_dir) / "info" / "exclude"
        if not exclude.is_file():
            return []
        lines = exclude.read_bytes().splitlines(keepends=True)
        marker = b"# AutoResearch checkpoint excludes"
        if not any(line.rstrip(b"\r\n") == marker for line in lines):
            return []

        from .autoresearch import CHECKPOINT_EXCLUDE_PATTERNS

        checkpoint_rules = {pattern.encode() for pattern in CHECKPOINT_EXCLUDE_PATTERNS}
        managed = False
        paths = []
        retained = []
        for line in lines:
            rule = line.rstrip(b"\r\n")
            if rule == marker:
                managed = True
            elif rule not in checkpoint_rules:
                managed = False
            elif managed and rule in PUBLISH_DESPITE_CHECKPOINT_EXCLUDE:
                name = rule[:-1].decode()
                if name not in paths and (root / name).is_dir():
                    paths.append(name)
                    continue
            retained.append(line)
        if not paths:
            return []

        # Supply the same ignore sources as --exclude-standard with a filtered
        # copy of info/exclude. Never edit live rules while a checkpoint may run.
        global_file = repo.git.config(
            "--path", "--get", "core.excludesFile", with_exceptions=False
        )
        config_home = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
        global_path = Path(global_file) if global_file else Path(config_home) / "git/ignore"
        if not global_path.is_absolute():
            global_path = root / global_path
        flags = [f"--exclude-from={global_path}"] if global_path.is_file() else []
        with tempfile.NamedTemporaryFile() as filtered:
            filtered.writelines(retained)
            filtered.flush()
            files = repo.git.ls_files(
                "--others", *flags, f"--exclude-from={filtered.name}",
                "--exclude-per-directory=.gitignore", "-z", "--", *paths
            )
        return [name for name in files.split("\0") if name]

    @staticmethod
    def _has_unpushed_commits(repo: 'Repo', branch: str, source: str = 'HEAD') -> bool:
        """Whether the publication source has commits that origin's ``branch`` does not.

        Uses the remote-tracking ref, which a successful push updates. A
        missing ref (nothing pushed yet, or no origin) counts as unpushed
        when there is any commit and an origin to push to.
        """
        try:
            repo.head.commit
            repo.remote("origin")
        except (ValueError, IndexError):
            return False
        tracking = f"refs/remotes/origin/{branch}"
        try:
            repo.git.rev_parse("--verify", "--quiet", tracking)
        except GitCommandError:
            return True
        return int(repo.git.rev_list("--count", f"{tracking}..{source}")) > 0

    def _unstage_large_files(self, repo: 'Repo', repo_path: Path) -> list:
        """
        Check staged files and unstage any exceeding MAX_FILE_SIZE (50 MiB).

        Args:
            repo: GitPython Repo object
            repo_path: Path to local repository

        Returns:
            List of (relative_path, size_bytes) tuples for unstaged files
        """
        large_files = []

        try:
            # Get list of all staged files (relative paths)
            staged_output = repo.git.diff('--cached', '--name-only')
            if not staged_output.strip():
                return large_files

            staged_files = staged_output.strip().split('\n')

            for filepath in staged_files:
                filepath = filepath.strip()
                if not filepath:
                    continue

                full_path = Path(repo_path) / filepath

                # Skip deleted files (they appear in diff but don't exist on disk)
                if not full_path.exists():
                    continue

                file_size = full_path.stat().st_size
                if file_size > MAX_FILE_SIZE:
                    # Unstage this file (does not delete it from working directory)
                    repo.git.reset('--', filepath)
                    large_files.append((filepath, file_size))

        except Exception as e:
            print(f"   ⚠️  Error checking staged file sizes: {e}")

        return large_files

    def create_summary_pr(self,
                         repo_name: str,
                         title: str,
                         body: str,
                         head_branch: str = "research-results",
                         base_branch: str = "main") -> Optional[str]:
        """
        Create a pull request summarizing research results.

        Args:
            repo_name: Repository name
            title: PR title
            body: PR description
            head_branch: Source branch
            base_branch: Target branch

        Returns:
            PR URL if successful, None otherwise
        """
        try:
            repo = self.owner.get_repo(repo_name)

            # Create PR
            pr = repo.create_pull(
                title=title,
                body=body,
                head=head_branch,
                base=base_branch
            )

            print(f"✅ Pull request created: {pr.html_url}")
            return pr.html_url

        except GithubException as e:
            print(f"⚠️  Failed to create pull request: {e}")
            return None

    def get_workspace_path(self, idea_id: str, repo_name: Optional[str] = None) -> Optional[Path]:
        """
        Get workspace path for an idea if it exists.

        Args:
            idea_id: Idea identifier
            repo_name: Repository name (if known from metadata)

        Returns:
            Path to workspace if it exists, None otherwise
        """
        # Try with provided repo_name first (new method)
        if repo_name:
            workspace_path = self.workspace_dir / repo_name
            if workspace_path.exists() and (workspace_path / ".git").exists():
                return workspace_path

        # Fall back to old sanitized idea_id method (backward compatibility)
        repo_name_fallback = self._sanitize_repo_name(idea_id)
        workspace_path_fallback = self.workspace_dir / repo_name_fallback

        if workspace_path_fallback.exists() and (workspace_path_fallback / ".git").exists():
            return workspace_path_fallback

        return None

    def pull_latest(self, repo_path: Path, branch: str = "main") -> bool:
        """
        Pull latest changes from remote repository.

        Args:
            repo_path: Path to local repository
            branch: Branch name (default: main)

        Returns:
            True if successful
        """
        if not GITPYTHON_AVAILABLE:
            raise ImportError("GitPython is required. Install with: pip install GitPython")

        print(f"\n📥 Pulling latest changes from GitHub...")

        try:
            repo = Repo(repo_path)

            # Remove a token an older NeuriCo version stored in the remote URL,
            # then authenticate only this Git process.
            scrub_remote_credentials(Path(repo_path))
            origin = repo.remote('origin')
            origin_url = list(origin.urls)[0]

            with repo.git.custom_environment(**self._git_auth_environment(origin_url)):
                origin.pull(branch)
            print(f"   ✓ Pulled latest changes from {branch}")

            return True

        except GitCommandError as e:
            print(f"   ⚠️  Warning: Failed to pull changes: {self._redact_token(str(e))}")
            print(f"   Continuing with local version...")
            return False

    def _generate_repo_name(self, title: str, domain: Optional[str], idea_id: str,
                            provider: Optional[str] = None,
                            no_hash: bool = False,
                            hypothesis: Optional[str] = None,
                            model: Optional[str] = None) -> str:
        """
        Generate a concise repository name mechanically from the idea content.

        The slug is derived deterministically from the idea.yaml content, tried in
        order title -> hypothesis -> domain, so naming never depends on an external
        LLM or an OpenAI-compatible API key. This avoids the silent degradation to
        the raw idea id that happened when no OPENROUTER_KEY/OPENAI_API_KEY was set
        or the naming call failed.

        Args:
            title: Research title (from idea.yaml; the primary source)
            domain: Research domain (fallback if title yields no slug)
            idea_id: Last-resort identifier when no field is usable
            provider: AI provider (claude, codex, agy)
            no_hash: If True, skip the random hash suffix (single-runner ideas)
            hypothesis: Research hypothesis (fallback between title and domain)
            model: Model the provider runs; appended after the provider when given

        Returns:
            Repository name:
            - Default: {slug}-{random}-{provider} (e.g., "llm-theory-of-mind-a3f2-claude")
            - With model: {slug}-{random}-{provider}-{model}
              (e.g., "llm-theory-of-mind-a3f2-claude-opus-5-5")
            - With no_hash: {slug}-{provider} (e.g., "llm-theory-of-mind-claude")
            - Without provider: {slug}-{random} (e.g., "llm-theory-of-mind-a3f2")
        """
        import secrets

        slug = self._mechanical_slug(title, hypothesis, domain)
        if not slug:
            # No field yielded anything usable; keep the sanitized idea id as the
            # last resort.
            return self._sanitize_repo_name(idea_id)

        random_suffix = secrets.token_hex(2)  # 4 hex chars for run uniqueness
        if provider and model:
            # The last provider word decides whose prefix the model label drops,
            # so "zeroshot-claude" + "claude-opus-5-5" -> "zeroshot-claude-opus-5-5".
            label = model_slug(provider.rsplit("-", 1)[-1], model)
            if label:
                provider = f"{provider}-{label}"
        if provider:
            repo_name = f"{slug}-{provider}" if no_hash else f"{slug}-{random_suffix}-{provider}"
        else:
            repo_name = f"{slug}-{random_suffix}"
        print(f"   ✨ Generated repo name: {repo_name}")
        return repo_name

    # Leading articles are dropped; trailing occurrences of these are trimmed
    # after truncation so a name never ends on a dangling filler word.
    _NAME_STOPWORDS = frozenset({
        "a", "an", "the", "for", "of", "on", "in", "to", "with", "and", "or",
        "using", "via", "based", "toward", "towards",
    })

    def _mechanical_slug(self, *candidates: Optional[str], max_len: int = 40) -> str:
        """Deterministic kebab-case slug from the first usable candidate.

        Candidates are tried in order (title, then hypothesis, then domain), so
        naming never depends on an external LLM or API key. For each: lowercases,
        converts runs of non-alphanumerics to single hyphens, drops a leading
        article, truncates at a word boundary, and trims trailing filler words.
        Returns the first non-empty slug, or "" if none of the candidates yield
        any alphanumeric content.
        """
        import re

        for raw in candidates:
            text = (raw or "").strip()
            if not text:
                continue
            # Drop apostrophes so possessives/contractions stay one word
            # ("solver's" -> "solvers", not "solver-s").
            text = text.replace("'", "").replace("’", "")
            slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")

            parts = [p for p in slug.split("-") if p]
            if parts and parts[0] in {"a", "an", "the"}:
                parts = parts[1:]
            slug = "-".join(parts)

            if len(slug) > max_len:
                cut = slug.rfind("-", 0, max_len)
                slug = slug[:cut] if cut > max_len // 2 else slug[:max_len]

            parts = [p for p in slug.split("-") if p]
            while len(parts) > 1 and parts[-1] in self._NAME_STOPWORDS:
                parts.pop()
            result = "-".join(parts)
            if result:
                return result
        return ""

    def _sanitize_repo_name(self, idea_id: str) -> str:
        """
        Sanitize idea ID to valid GitHub repository name (fallback method).

        Rules:
        - Only alphanumeric, hyphens, and underscores
        - Cannot start/end with hyphen
        - Max 100 characters

        Args:
            idea_id: Idea identifier

        Returns:
            Valid repository name
        """
        # Replace spaces and invalid chars with hyphens
        name = idea_id.lower()
        name = ''.join(c if c.isalnum() or c in ['-', '_'] else '-' for c in name)

        # Remove leading/trailing hyphens
        name = name.strip('-')

        # Limit length
        name = name[:100]

        return name

    def add_research_metadata(self,
                            repo_path: Path,
                            idea_spec: Dict[str, Any]) -> None:
        """
        Add idea metadata to repository.

        Creates:
        - .neurico/idea.yaml with full idea spec

        Note: README.md should be created by the agent after research is complete,
        not before research starts.

        Args:
            repo_path: Path to local repository
            idea_spec: Idea specification dictionary
        """
        import yaml
        from core.local_resources import workspace_contract_copy

        # Create metadata directory
        metadata_dir = repo_path / ".neurico"
        metadata_dir.mkdir(exist_ok=True)

        # Save full idea spec, with host-machine paths redacted: this file
        # lives in the (possibly GitHub-backed) research repo
        with open(metadata_dir / "idea.yaml", 'w', encoding='utf-8') as f:
            yaml.dump(workspace_contract_copy(idea_spec), f,
                      default_flow_style=False, sort_keys=False)

        print("✓ Added idea metadata to .neurico/idea.yaml")


def main():
    """Test GitHub manager."""
    # This requires GITHUB_TOKEN to be set
    # Uses personal account by default (no org_name)
    manager = GitHubManager()

    # Test repo creation
    repo_info = manager.create_research_repo(
        idea_id="test_experiment_001",
        title="Test Experiment",
        description="This is a test",
        private=False
    )

    print(f"\nCreated repo: {repo_info['repo_url']}")
    print(f"Clone URL: {repo_info['clone_url']}")
    print(f"Local path: {repo_info['local_path']}")

    # Test cloning
    repo = manager.clone_repo(
        repo_info['clone_url'],
        repo_info['local_path']
    )

    print(f"\nCloned to: {repo.working_dir}")

    # Add test file
    test_file = Path(repo.working_dir) / "test.txt"
    test_file.write_text("Hello from NeuriCo!", encoding='utf-8')

    # Test commit and push
    manager.commit_and_push(
        Path(repo.working_dir),
        "Add test file"
    )

    print("\n✅ GitHub integration test complete!")


if __name__ == "__main__":
    main()
