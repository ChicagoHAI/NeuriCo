#!/bin/bash
# =============================================================================
# NeuriCo Docker Runner
# Handles GPU passthrough and credential mounting for containerized execution
# =============================================================================

set -e

# Get script and project directories
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
IMAGE_NAME="chicagohai/neurico:latest"
REGISTRY_IMAGE="ghcr.io/chicagohai/neurico:latest"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
MAGENTA='\033[0;35m'
BOLD='\033[1m'
DIM='\033[2m'
NC='\033[0m'

# macOS BSD sed requires an explicit empty-string backup argument for in-place editing.
# GNU sed on Linux does not. This wrapper handles both.
sed_inplace() {
    if [[ "$(uname)" == "Darwin" ]]; then
        sed -i '' "$@"
    else
        sed -i "$@"
    fi
}

# agy (Antigravity CLI) writes its OAuth login to this file under ~/.gemini.
# ~/.gemini can also hold settings from the retired Gemini CLI, so a nonempty
# directory is not an agy login. On macOS agy may keep the login in Keychain
# instead, which containers cannot read; signing in inside the container
# (./neurico login agy) writes this file.
AGY_TOKEN_FILE="$HOME/.gemini/antigravity-cli/antigravity-oauth-token"

agy_credentials_present() {
    [ -s "$AGY_TOKEN_FILE" ]
}

# Usage: provider_credentials_present <cli_command> <host_credential_dir>
provider_credentials_present() {
    case "$1" in
        agy) agy_credentials_present ;;
        *) [ -d "$2" ] && [ -n "$(ls -A "$2" 2>/dev/null)" ] ;;
    esac
}

# Get the content digest of a remote registry image.
# docker manifest inspect returns JSON whose *inner* "digest" fields are
# per-platform or per-layer digests — NOT the digest of the manifest list
# itself, which is what docker stores in RepoDigests after a pull.
# We use `docker buildx imagetools inspect` which correctly reports the
# manifest-list (or single-manifest) content digest.
get_remote_digest() {
    local image="$1"
    # Method 1: docker buildx imagetools inspect (reliable, available in modern Docker)
    local digest
    digest=$(docker buildx imagetools inspect "$image" 2>/dev/null | awk '/^Digest:/{print $2; exit}')
    if [ -n "$digest" ]; then
        echo "$digest"
        return
    fi
    # Fallback: return empty (caller treats as "could not check registry")
    echo ""
}

# -----------------------------------------------------------------------------
# ASCII Art Banner
# -----------------------------------------------------------------------------
show_banner() {
    echo -e "${BLUE}${BOLD}"
    echo '  _   _                 _  ____       '
    echo ' | \ | | ___ _   _ _ __(_)/ ___|___   '
    echo ' |  \| |/ _ \ | | |  __| | |   / _ \  '
    echo ' | |\  |  __/ |_| | |  | | |__| (_) | '
    echo ' |_| \_|\___|\__,_|_|  |_|\____\___/  '
    echo -e "${NC}"
    local version=""
    if [ -f "$PROJECT_ROOT/config/VERSION" ]; then
        version=$(cat "$PROJECT_ROOT/config/VERSION" | tr -d '[:space:]')
    fi
    echo -e "  ${DIM}Autonomous Research Framework${NC}  ${CYAN}v${version:-unknown}${NC}  ${DIM}github.com/ChicagoHAI/neurico${NC}"
    echo ""
}

# -----------------------------------------------------------------------------
# Status dashboard
# -----------------------------------------------------------------------------
show_status() {
    echo -e "  ${BOLD}Status:${NC}"

    # Docker
    if command -v docker &> /dev/null; then
        echo -e "    Docker .............. ${GREEN}[OK]${NC}"
    else
        echo -e "    Docker .............. ${RED}[MISSING]${NC} install docker first"
    fi

    # Docker image (with registry update check)
    if docker image inspect "$IMAGE_NAME" &> /dev/null; then
        local local_digest=$(docker inspect --format='{{index .RepoDigests 0}}' "$IMAGE_NAME" 2>/dev/null | sed 's/.*@//')
        local remote_digest=$(get_remote_digest "$REGISTRY_IMAGE")
        if [ -n "$local_digest" ] && [ -n "$remote_digest" ] && [ "$local_digest" != "$remote_digest" ]; then
            echo -e "    Docker image ........ ${YELLOW}[UPDATE AVAILABLE]${NC} run: ${BOLD}./neurico update${NC}"
        elif [ -n "$local_digest" ] && [ -n "$remote_digest" ]; then
            echo -e "    Docker image ........ ${GREEN}[OK]${NC} up to date"
        else
            echo -e "    Docker image ........ ${GREEN}[OK]${NC} $IMAGE_NAME (could not check registry)"
        fi
    else
        echo -e "    Docker image ........ ${YELLOW}[MISSING]${NC} run: ./neurico setup"
    fi

    # GPU
    if docker info 2>/dev/null | grep -qi nvidia; then
        echo -e "    GPU ................. ${GREEN}[OK]${NC} nvidia-container-toolkit"
    else
        echo -e "    GPU ................. ${YELLOW}[WARN]${NC} nvidia-container-toolkit not found"
    fi

    # .env
    if [ -f "$PROJECT_ROOT/.env" ]; then
        echo -e "    .env ................ ${GREEN}[OK]${NC} configured"
    else
        echo -e "    .env ................ ${YELLOW}[MISSING]${NC} run: ./neurico setup"
    fi

    # Claude credentials
    # On macOS, credentials live in the Keychain — always check there.
    # On Linux, check ~/.claude/.credentials.json directly.
    local _claude_ok=false
    if [[ "$(uname)" == "Darwin" ]]; then
        if security find-generic-password -s "Claude Code-credentials" -w &>/dev/null; then
            _claude_ok=true
        fi
    elif [ -s "$HOME/.claude/.credentials.json" ]; then
        _claude_ok=true
    fi
    if [ "$_claude_ok" = true ]; then
        echo -e "    Claude credentials .. ${GREEN}[OK]${NC}"
    else
        echo -e "    Claude credentials .. ${DIM}[--]${NC} not configured — run: ./neurico login"
    fi

    # Codex credentials
    if [ -d "$HOME/.codex" ] && [ "$(ls -A "$HOME/.codex" 2>/dev/null)" ]; then
        echo -e "    Codex credentials ... ${GREEN}[OK]${NC} ~/.codex found"
    elif [ -d "$HOME/.codex" ]; then
        echo -e "    Codex credentials ... ${YELLOW}[EMPTY]${NC} ~/.codex exists but empty"
    fi

    # Antigravity CLI (agy) credentials
    if agy_credentials_present; then
        echo -e "    agy credentials ..... ${GREEN}[OK]${NC} ~/.gemini/antigravity-cli found"
    elif [[ "$(uname)" == "Darwin" ]] && command -v agy >/dev/null 2>&1; then
        echo -e "    agy credentials ..... ${DIM}[--]${NC} no container login (macOS agy uses Keychain) — run: ./neurico login agy"
    elif [ -d "$HOME/.gemini" ]; then
        echo -e "    agy credentials ..... ${YELLOW}[EMPTY]${NC} ~/.gemini exists but agy is not logged in — run: ./neurico login agy"
    fi

    # Modal credentials (only relevant when modal-training / modal-vllm skills
    # are used; if absent the skills' doctor will surface the right fix).
    if [ -s "$HOME/.modal.toml" ]; then
        echo -e "    Modal credentials ... ${GREEN}[OK]${NC} ~/.modal.toml found"
    else
        echo -e "    Modal credentials ... ${DIM}[--]${NC} not configured — run on host: modal token new"
    fi

    echo ""
}

# -----------------------------------------------------------------------------
# Check Docker is available
# -----------------------------------------------------------------------------
check_docker() {
    if ! command -v docker &> /dev/null; then
        echo -e "${RED}Error: Docker not found${NC}"
        echo "Please install Docker to use neurico containers."
        exit 1
    fi
}

# -----------------------------------------------------------------------------
# Get user ID flags to match host user (fixes permission issues with mounted volumes)
# -----------------------------------------------------------------------------
get_user_flags() {
    echo ""
}

# -----------------------------------------------------------------------------
# Get TTY flag (only allocate pseudo-terminal when one is available)
# This allows neurico to be invoked as a subprocess without failing
# -----------------------------------------------------------------------------
get_tty_flag() {
    if [ -t 0 ]; then
        echo "-it"
    else
        echo "-i"
    fi
}

# -----------------------------------------------------------------------------
# Get GPU flags (auto-detects availability)
# -----------------------------------------------------------------------------
get_gpu_flags() {
    if docker info 2>/dev/null | grep -qi nvidia; then
        # NEURICO_GPUS pins the container to specific host GPUs (e.g. "0" or
        # "0,2") so concurrent runs do not compete for the same device.
        if [ -n "${NEURICO_GPUS:-}" ]; then
            echo "--gpus '\"device=${NEURICO_GPUS}\"'"
        else
            echo "--gpus all"
        fi
    else
        echo -e "${YELLOW}Note: Running without GPU (nvidia-container-toolkit not configured)${NC}" >&2
        echo -e "      To enable GPU: sudo apt install nvidia-container-toolkit && sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker" >&2
        echo ""
    fi
}

# -----------------------------------------------------------------------------
# Get CLI credential mounts (for Claude, Codex, Gemini authentication)
# When running with --user flag, HOME=/tmp, so mount credentials there
# -----------------------------------------------------------------------------
get_cli_credential_mounts() {
    local mounts=""
    local found_any=false

    # Explicitly tell Claude Code where to find/store credentials
    mounts="$mounts -e CLAUDE_CONFIG_DIR=/home/neurico/.claude"

    echo -e "${BLUE}Checking CLI credentials...${NC}" >&2

    # Claude Code credentials (~/.claude/)
    # On macOS, Claude Code stores credentials in the Keychain rather than
    # ~/.claude/.credentials.json. Extract them so Docker can mount the file.
    if [[ "$(uname)" == "Darwin" ]]; then
        local creds_file="$HOME/.claude/.credentials.json"
        local keychain_creds
        keychain_creds=$(security find-generic-password -s "Claude Code-credentials" -w 2>/dev/null || true)
        if [ -n "$keychain_creds" ]; then
            mkdir -p "$HOME/.claude"
            echo "$keychain_creds" > "$creds_file"
            echo -e "  ${GREEN}[OK]${NC} Extracted Claude credentials from Keychain" >&2
        fi
    fi

    # Always mount if directory exists (even if empty) so credentials written
    # inside the container persist to the host for subsequent runs.
    if [ -d "$HOME/.claude" ]; then
        mounts="$mounts -v \"$HOME/.claude:/home/neurico/.claude\""
        if [ "$(ls -A "$HOME/.claude" 2>/dev/null)" ]; then
            echo -e "  ${GREEN}[OK]${NC} Mounting Claude credentials" >&2
        else
            echo -e "  ${DIM}[--]${NC} Mounting ~/.claude (empty — run: ./neurico login)" >&2
        fi
        found_any=true
    fi

    # Codex credentials (~/.codex/)
    # Mount READ-ONLY at .codex-host so the entrypoint can copy auth.json into
    # a container-private CODEX_HOME (~/.codex-container). This avoids two
    # problems with the previous RW mount:
    #   1. Codex (≥0.122) chmods config.toml/sessions to 0600 and validates
    #      ownership; with a UID-mismatched bind-mount this fails (EPERM).
    #   2. Container writes through a RW mount clobbered host file ownership,
    #      breaking the user's host-side `codex` until a manual chown.
    # Login flows (cmd_login / setup_login_provider) intentionally do NOT use
    # this helper — they keep an RW mount on ~/.codex so fresh credentials
    # written during OAuth land back on the host.
    if [ -d "$HOME/.codex" ]; then
        mounts="$mounts -v \"$HOME/.codex:/home/neurico/.codex-host:ro\""
        if [ "$(ls -A "$HOME/.codex" 2>/dev/null)" ]; then
            echo -e "  ${GREEN}[OK]${NC} Mounting Codex credentials (read-only)" >&2
        else
            echo -e "  ${DIM}[--]${NC} Mounting ~/.codex (empty, read-only)" >&2
        fi
        found_any=true
    fi

    # Antigravity CLI (agy) credentials and state (~/.gemini/antigravity-cli)
    if [ -d "$HOME/.gemini" ]; then
        mounts="$mounts -v \"$HOME/.gemini:/home/neurico/.gemini\""
        if agy_credentials_present; then
            echo -e "  ${GREEN}[OK]${NC} Mounting agy credentials (~/.gemini)" >&2
        else
            echo -e "  ${DIM}[--]${NC} Mounting ~/.gemini (no agy login; run ./neurico login agy)" >&2
        fi
        found_any=true
    fi

    # Modal credentials (~/.modal.toml, single file from `modal token new`).
    # Only mount if present — neurico runs that don't use the modal-training /
    # modal-vllm skills must not require this. Read-only because we never want
    # the container to clobber the host's auth.
    if [ -f "$HOME/.modal.toml" ]; then
        mounts="$mounts -v \"$HOME/.modal.toml:/home/neurico/.modal.toml:ro\""
        if [ -s "$HOME/.modal.toml" ]; then
            echo -e "  ${GREEN}[OK]${NC} Mounting Modal credentials (read-only)" >&2
        else
            echo -e "  ${DIM}[--]${NC} Mounting ~/.modal.toml (empty, read-only)" >&2
        fi
        found_any=true
    fi

    if [ "$found_any" = false ]; then
        echo -e "  ${YELLOW}[WARN]${NC} No CLI credentials found." >&2
        echo -e "         Run 'claude', 'codex', 'agy', or 'modal token new' on host to login first." >&2
    fi

    echo ""  >&2
    echo "$mounts"
}

# -----------------------------------------------------------------------------
# Get workspace directory from config
# Reads workspace.yaml (or falls back to workspace.yaml.example)
# -----------------------------------------------------------------------------
get_workspace_dir() {
    local config_file="$PROJECT_ROOT/config/workspace.yaml"
    local template_file="$PROJECT_ROOT/config/workspace.yaml.example"
    local parent_dir=""

    # Try user config first, then template
    if [ -f "$config_file" ]; then
        parent_dir=$(grep -E '^\s*parent_dir:' "$config_file" | sed 's/^[[:space:]]*parent_dir:[[:space:]]*//' | tr -d "\"' ")
    elif [ -f "$template_file" ]; then
        parent_dir=$(grep -E '^\s*parent_dir:' "$template_file" | sed 's/^[[:space:]]*parent_dir:[[:space:]]*//' | tr -d "\"' ")
    fi

    # Default to ./workspaces if not found or empty
    if [ -z "$parent_dir" ]; then
        parent_dir="$PROJECT_ROOT/workspaces"
    # Handle relative paths (make them relative to project root)
    elif [[ "$parent_dir" != /* ]]; then
        parent_dir="$PROJECT_ROOT/$parent_dir"
    fi

    echo "$parent_dir"
}

# -----------------------------------------------------------------------------
# Ensure directories exist
# -----------------------------------------------------------------------------
ensure_directories() {
    local workspace_dir=$(get_workspace_dir)
    mkdir -p "$workspace_dir"
    mkdir -p "$PROJECT_ROOT/logs"
    # Pre-create ideas subdirectories on the host so they exist when
    # the volume is mounted into Docker (the mount overlays the image's
    # pre-created dirs, so the container can't rely on them).
    mkdir -p "$PROJECT_ROOT/ideas/submitted"
    mkdir -p "$PROJECT_ROOT/ideas/in_progress"
    mkdir -p "$PROJECT_ROOT/ideas/completed"
    # Make the mount-point directories themselves world-accessible so the
    # container (which runs as neurico, UID 1000) can read/write into them.
    # NOT recursive — workspaces can contain millions of files from research
    # runs, and a recursive chmod hangs for minutes. The container's entrypoint
    # sets umask 000, so all NEW files it creates are already world-writable.
    chmod a+rwX "$PROJECT_ROOT" 2>/dev/null || true
    chmod -R a+rwX "$PROJECT_ROOT/logs" "$PROJECT_ROOT/ideas" "$PROJECT_ROOT/templates" "$PROJECT_ROOT/config" 2>/dev/null || true
    # Workspace may be outside PROJECT_ROOT (configurable in config/workspace.yaml)
    chmod a+rwX "$workspace_dir" 2>/dev/null || true
    # Make CLI credential dirs readable/writable by any UID. The container user
    # (neurico, uid 1000) may differ from the host user. Without this, the
    # container cannot read existing credentials or write new ones during login.
    # These contain OAuth tokens (not raw API keys), so the risk is lower than .env.
    chmod -R a+rwX "$HOME/.claude" "$HOME/.codex" "$HOME/.gemini" 2>/dev/null || true
    # Modal credential is a single file (~/.modal.toml); make readable, NOT
    # writable (we mount it read-only and never want the container to clobber
    # it). Failing chmod is fine — file may not exist if user doesn't use Modal.
    chmod a+r "$HOME/.modal.toml" 2>/dev/null || true
    # Restrict .env to owner-only since it contains raw API keys (important on shared servers)
    chmod 600 "$PROJECT_ROOT/.env" 2>/dev/null || true
}

# -----------------------------------------------------------------------------
# Check for .env file
# -----------------------------------------------------------------------------
check_env_file() {
    if [ ! -f "$PROJECT_ROOT/.env" ]; then
        echo -e "${YELLOW}Warning: .env file not found${NC}"
        if [ -f "$PROJECT_ROOT/.env.example" ]; then
            echo "Create one from the template:"
            echo "  cp .env.example .env"
            echo "  # Edit .env with your API keys"
        fi
        echo ""
    fi
}

# -----------------------------------------------------------------------------
# Update NeuriCo: pull latest code and Docker image
# -----------------------------------------------------------------------------
cmd_update() {
    echo -e "${BLUE}Updating NeuriCo...${NC}"
    echo ""

    # Step 1: Update code
    echo -e "  ${BOLD}Step 1/2: Code${NC}"
    if git -C "$PROJECT_ROOT" rev-parse --is-inside-work-tree &>/dev/null; then
        # Check for uncommitted changes
        if ! git -C "$PROJECT_ROOT" diff --quiet 2>/dev/null || ! git -C "$PROJECT_ROOT" diff --cached --quiet 2>/dev/null; then
            echo -e "    ${YELLOW}[SKIP]${NC} Uncommitted changes detected — pull skipped"
            echo -e "    Commit or stash your changes, then re-run ./neurico update"
        else
            local branch=$(git -C "$PROJECT_ROOT" rev-parse --abbrev-ref HEAD 2>/dev/null)
            if git -C "$PROJECT_ROOT" pull --ff-only 2>/dev/null; then
                echo -e "    ${GREEN}[OK]${NC} Code updated (${branch})"
            else
                echo -e "    ${YELLOW}[WARN]${NC} git pull failed — you may have diverged from upstream"
                echo -e "    Try: cd $PROJECT_ROOT && git pull --rebase"
            fi
        fi
    else
        echo -e "    ${YELLOW}[SKIP]${NC} Not a git repository"
    fi
    echo ""

    # Step 2: Update Docker image
    echo -e "  ${BOLD}Step 2/2: Docker image${NC}"
    local local_digest=$(docker inspect --format='{{index .RepoDigests 0}}' "$IMAGE_NAME" 2>/dev/null | sed 's/.*@//')
    local remote_digest=$(get_remote_digest "$REGISTRY_IMAGE")

    # Force amd64 on macOS — nvidia/cuda has no arm64 build
    local pull_platform=""
    if [[ "$(uname)" == "Darwin" ]]; then
        pull_platform="--platform linux/amd64"
    fi

    if [ -n "$local_digest" ] && [ -n "$remote_digest" ] && [ "$local_digest" = "$remote_digest" ]; then
        echo -e "    ${GREEN}[OK]${NC} Image already up to date"
    elif docker pull $pull_platform "$REGISTRY_IMAGE"; then
        docker tag "$REGISTRY_IMAGE" "$IMAGE_NAME"
        echo -e "    ${GREEN}[OK]${NC} Image updated"
    else
        echo -e "    ${RED}[FAIL]${NC} Pull failed — check your network or try './neurico build'"
    fi
    echo ""

    echo -e "${GREEN}Update complete.${NC}"
}

# -----------------------------------------------------------------------------
# Build the container image
# -----------------------------------------------------------------------------
cmd_build() {
    local version=$(cat "$PROJECT_ROOT/config/VERSION" 2>/dev/null | tr -d '[:space:]')
    echo -e "${BLUE}Building neurico container image${version:+ (v${version})}...${NC}"
    cd "$PROJECT_ROOT"
    # nvidia/cuda base images only exist for linux/amd64.
    # On macOS (Apple Silicon), force amd64 so Docker Desktop uses Rosetta emulation.
    local platform_flag=""
    if [[ "$(uname)" == "Darwin" ]]; then
        platform_flag="--platform linux/amd64"
        echo -e "  ${DIM}macOS detected — building for linux/amd64 (runs via Rosetta emulation)${NC}"
    fi
    docker build $platform_flag -t "$IMAGE_NAME" -f docker/Dockerfile .

    echo -e "${GREEN}Build complete!${version:+ (v${version})}${NC}"
}

# -----------------------------------------------------------------------------
# Bump version across all files
# Usage: ./neurico bump-version <new_version>
#   e.g. ./neurico bump-version 0.3.0
# -----------------------------------------------------------------------------
cmd_bump_version() {
    local new_version="$1"
    if [ -z "$new_version" ]; then
        local current=$(cat "$PROJECT_ROOT/config/VERSION" 2>/dev/null | tr -d '[:space:]')
        echo -e "${RED}Usage: $0 bump-version <new_version>${NC}"
        echo -e "Current version: ${CYAN}${current}${NC}"
        echo ""
        echo "Examples:"
        echo "  $0 bump-version 0.3.0"
        echo "  $0 bump-version 1.0.0"
        exit 1
    fi

    # Validate format: must be X.Y.Z
    if ! echo "$new_version" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+$'; then
        echo -e "${RED}Error: Version must be in X.Y.Z format (e.g., 0.3.0)${NC}"
        exit 1
    fi

    local current=$(cat "$PROJECT_ROOT/config/VERSION" 2>/dev/null | tr -d '[:space:]')
    echo -e "${BLUE}Bumping version: ${current} → ${new_version}${NC}"
    echo ""

    # 1. config/VERSION
    echo "$new_version" > "$PROJECT_ROOT/config/VERSION"
    echo -e "  ${GREEN}[OK]${NC} config/VERSION"

    # 2. src/__version__.py
    sed_inplace "s/__version__ = \".*\"/__version__ = \"$new_version\"/" "$PROJECT_ROOT/src/__version__.py"
    echo -e "  ${GREEN}[OK]${NC} src/__version__.py"

    # 3. pyproject.toml
    sed_inplace "s/^version = \".*\"/version = \"$new_version\"/" "$PROJECT_ROOT/pyproject.toml"
    echo -e "  ${GREEN}[OK]${NC} pyproject.toml"

    # 4. Update uv.lock if uv is available
    if command -v uv &> /dev/null; then
        (cd "$PROJECT_ROOT" && uv lock 2>/dev/null)
        echo -e "  ${GREEN}[OK]${NC} uv.lock"
    else
        echo -e "  ${YELLOW}[SKIP]${NC} uv.lock (uv not installed — run 'uv lock' manually)"
    fi

    echo ""
    echo -e "${GREEN}Version bumped to ${new_version}${NC}"
    echo -e "${DIM}Don't forget to commit and push to trigger a new Docker image build.${NC}"
}

# -----------------------------------------------------------------------------
# Quick update check: compare local image digest against registry
# -----------------------------------------------------------------------------
warn_if_outdated() {
    # Skip check if no network or registry is unreachable (don't slow down the user)
    local local_digest=$(docker inspect --format='{{index .RepoDigests 0}}' "$IMAGE_NAME" 2>/dev/null | sed 's/.*@//')
    local remote_digest=$(get_remote_digest "$REGISTRY_IMAGE")

    if [ -n "$local_digest" ] && [ -n "$remote_digest" ] && [ "$local_digest" != "$remote_digest" ]; then
        echo -e "${YELLOW}Update available: a newer Docker image exists on the registry.${NC}"
        echo -e "${YELLOW}Run './neurico update' to pull the latest image.${NC}"
        echo ""
    fi
}

# -----------------------------------------------------------------------------
# Run interactive shell
# -----------------------------------------------------------------------------
cmd_shell() {
    ensure_directories
    check_env_file
    warn_if_outdated

    local gpu_flags=$(get_gpu_flags)
    local user_flags=$(get_user_flags)
    local credential_mounts=$(get_cli_credential_mounts)
    local workspace_dir=$(get_workspace_dir)

    echo -e "${BLUE}Starting interactive shell...${NC}"
    echo -e "${BLUE}Workspace:${NC} $workspace_dir -> /workspaces"

    eval "docker run -it --rm \
        $gpu_flags \
        $user_flags \
        --env-file \"$PROJECT_ROOT/.env\" \
        -e NEURICO_WORKSPACE=/workspaces \
        -v \"$workspace_dir:/workspaces\" \
        -v \"$PROJECT_ROOT/ideas:/app/ideas\" \
        -v \"$PROJECT_ROOT/logs:/app/logs\" \
        -v \"$PROJECT_ROOT/config:/app/config:ro\" \
        -v \"$PROJECT_ROOT/templates:/app/templates:ro\" \
        $credential_mounts \
        -w /workspaces \
        \"$IMAGE_NAME\" \
        bash"
}

# -----------------------------------------------------------------------------
# Fetch from IdeaHub
# -----------------------------------------------------------------------------
cmd_fetch() {
    if [ -z "$1" ]; then
        echo -e "${RED}Usage: $0 fetch <ideahub_url> [--submit]${NC}"
        exit 1
    fi

    ensure_directories
    check_env_file
    warn_if_outdated

    local gpu_flags=$(get_gpu_flags)
    local user_flags=$(get_user_flags)
    local credential_mounts=$(get_cli_credential_mounts)
    local workspace_dir=$(get_workspace_dir)

    local tty_flag=$(get_tty_flag)

    echo -e "${BLUE}Fetching from IdeaHub...${NC}"
    echo -e "${BLUE}Workspace:${NC} $workspace_dir -> /workspaces"

    # Only parse the flags generated by the Docker helpers. Pass fetch arguments verbatim.
    local docker_args=( run $tty_flag --rm )
    local helper_args=()
    eval "helper_args=( $gpu_flags $user_flags $credential_mounts )"
    docker_args+=(
        "${helper_args[@]}"
        --env-file "$PROJECT_ROOT/.env"
        -e NEURICO_WORKSPACE=/workspaces
        -v "$workspace_dir:/workspaces"
        -v "$PROJECT_ROOT/ideas:/app/ideas"
        -v "$PROJECT_ROOT/logs:/app/logs"
        -v "$PROJECT_ROOT/config:/app/config:ro"
        -v "$PROJECT_ROOT/templates:/app/templates:ro"
        -w /app "$IMAGE_NAME"
        python /app/src/cli/fetch_from_ideahub.py "$@"
    )
    docker "${docker_args[@]}"
}

# -----------------------------------------------------------------------------
# Submit a local idea file (markdown or plain text)
# -----------------------------------------------------------------------------
cmd_submit_local() {
    if [ -z "$1" ]; then
        echo -e "${RED}Usage: $0 submit-local <idea.md> [--submit] [--run] [--provider claude|codex|agy]${NC}"
        exit 1
    fi

    ensure_directories
    check_env_file
    warn_if_outdated

    local idea_file="$1"
    shift

    # Intercept --run: running must happen via the host-side cmd_run (which
    # applies the local-resource mounts from ideas/mounts/<idea_id>.txt),
    # never inside the submission container. Every other flag passes through
    # to submit_local.py unchanged (it uses --provider for repo naming and
    # next-step hints); flags the runner also understands are additionally
    # recorded so the dispatched run behaves as the user asked.
    local do_run=false
    local provider="claude"
    local has_submit=false
    local submit_args=()
    local run_flags=()
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --run) do_run=true ;;
            --provider)
                if [ -z "${2:-}" ]; then
                    echo -e "${RED}Error: --provider requires a value${NC}"
                    exit 1
                fi
                provider="$2"; submit_args+=("$1" "$2"); shift ;;
            --provider=*)
                provider="${1#*=}"; submit_args+=("$1") ;;
            --full-permissions|--no-full-permissions|--write-paper|--no-write-paper|--no-github|--hf-dataset)
                run_flags+=("$1"); submit_args+=("$1") ;;
            --hf-org=*|--hf-collection=*)
                run_flags+=("$1"); submit_args+=("$1") ;;
            --paper-style|--paper-timeout|--hf-org|--hf-collection)
                if [ -z "${2:-}" ]; then
                    echo -e "${RED}Error: $1 requires a value${NC}"
                    exit 1
                fi
                run_flags+=("$1" "$2"); submit_args+=("$1" "$2"); shift ;;
            --submit) has_submit=true; submit_args+=("$1") ;;
            *) submit_args+=("$1") ;;
        esac
        shift
    done
    if [ "$do_run" = true ] && [ "$has_submit" = false ]; then
        echo -e "${RED}Error: --run requires --submit${NC}"
        exit 1
    fi

    local gpu_flags=$(get_gpu_flags)
    local user_flags=$(get_user_flags)
    local credential_mounts=$(get_cli_credential_mounts)
    local workspace_dir=$(get_workspace_dir)

    # The idea file lives on the HOST — relative or absolute, it must be
    # mounted in. Resolving to an absolute path first means a plain
    # `./neurico submit-local idea.md` works instead of probing a
    # nonexistent /app/idea.md inside the container.
    if [ ! -f "$idea_file" ]; then
        echo -e "${RED}Error: idea file not found: $idea_file${NC}"
        exit 1
    fi
    local idea_abs idea_dir idea_name
    idea_abs=$(cd "$(dirname "$idea_file")" && pwd)/$(basename "$idea_file")
    idea_dir=$(dirname "$idea_abs")
    idea_name=$(basename "$idea_abs")
    local idea_path="/input/$idea_name"

    local tty_flag=$(get_tty_flag)

    echo -e "${BLUE}Converting local idea file...${NC}"
    echo -e "${BLUE}Workspace:${NC} $workspace_dir -> /workspaces"

    # argv array: path data is never re-parsed as shell syntax (see cmd_run)
    local docker_args=( run $tty_flag --rm )
    local helper_args=()
    eval "helper_args=( $gpu_flags $user_flags $credential_mounts )"
    docker_args+=(
        "${helper_args[@]}"
        --env-file "$PROJECT_ROOT/.env"
        -e NEURICO_WORKSPACE=/workspaces
        -v "$workspace_dir:/workspaces"
        -v "$PROJECT_ROOT/ideas:/app/ideas"
        -v "$PROJECT_ROOT/logs:/app/logs"
        -v "$PROJECT_ROOT/config:/app/config:ro"
        -v "$PROJECT_ROOT/templates:/app/templates:ro"
        -v "$idea_dir:/input:ro"
    )

    # Mount the host working directory at its identical path (read-only) and
    # tell the converter about it, so relative local_resources paths in the
    # idea can be validated and canonicalized to host-absolute paths that
    # later mount correctly at run time.
    if [ "$PWD" != "/" ] && [ "$PWD" != "$PROJECT_ROOT" ]; then
        docker_args+=( -v "$PWD:$PWD:ro" )
    fi
    docker_args+=( -e NEURICO_HOST_CWD="$PWD" -e NEURICO_IN_DOCKER=1 )

    docker_args+=( -w /app "$IMAGE_NAME"
                   python /app/src/cli/submit_local.py "$idea_path"
                   "${submit_args[@]}" )

    # Capture output so the idea id can drive the host-side run. tee eats
    # the container's exit status, so recover it from PIPESTATUS and
    # propagate a failed submission instead of silently exiting 0.
    local output_file
    output_file=$(mktemp)
    docker "${docker_args[@]}" | tee "$output_file"
    local submit_rc=${PIPESTATUS[0]}
    if [ "$submit_rc" -ne 0 ]; then
        rm -f "$output_file"
        echo -e "${RED}[ERROR]${NC} submit-local failed (exit $submit_rc)"
        exit "$submit_rc"
    fi

    if [ "$do_run" = true ]; then
        local idea_id
        idea_id=$(grep "Idea submitted successfully:" "$output_file" \
                  | tail -1 | sed 's/.*Idea submitted successfully:[[:space:]]*//' \
                  | tr -d '[:space:]')
        rm -f "$output_file"
        if [ -n "$idea_id" ]; then
            echo ""
            cmd_run "$idea_id" --provider "$provider" \
                ${run_flags[@]+"${run_flags[@]}"}
        else
            echo -e "${RED}[ERROR]${NC} Could not extract idea ID from submit output — run manually with: ./neurico run <idea_id>"
        fi
    else
        rm -f "$output_file"
    fi
}

# -----------------------------------------------------------------------------
# Submit a research idea
# -----------------------------------------------------------------------------
cmd_submit() {
    if [ -z "$1" ]; then
        echo -e "${RED}Usage: $0 submit <idea.yaml> [options]${NC}"
        exit 1
    fi

    ensure_directories
    check_env_file
    warn_if_outdated

    local idea_file="$1"
    shift

    # Keep submission and execution flags separate. Both steps must honor
    # --no-github because either can create a research repository.
    local do_run=false
    local provider="claude"
    local provider_given=false
    local model=""
    local submit_args=()
    local run_flags=()
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --run) do_run=true ;;
            --provider) provider="$2"; provider_given=true; shift ;;
            --provider=*) provider="${1#*=}"; provider_given=true ;;
            --model) model="$2"; shift ;;
            --model=*) model="${1#*=}" ;;
            --no-github) submit_args+=("$1"); run_flags+=("$1") ;;
            --full-permissions|--hf-dataset) run_flags+=("$1") ;;
            --hf-org|--hf-collection)
                if [ -z "${2:-}" ]; then
                    echo -e "${RED}Error: $1 requires a value${NC}"
                    exit 1
                fi
                run_flags+=("$1" "$2"); shift ;;
            --hf-org=*|--hf-collection=*) run_flags+=("$1") ;;
            *) submit_args+=("$1") ;;
        esac
        shift
    done
    # submit.py uses provider and model only to name the repository/workspace.
    [ "$provider_given" = true ] && submit_args+=( --provider "$provider" )
    [ -n "$model" ] && submit_args+=( --model "$model" )

    # The idea file always lives on the host. Resolve both relative and
    # absolute inputs before starting Docker, then mount its containing
    # directory at a stable container path. Previously, only absolute paths
    # were mounted; relative paths outside PROJECT_ROOT/ideas were incorrectly
    # treated as if they existed under /app in the image.
    if [ ! -f "$idea_file" ]; then
        echo -e "${RED}Error: idea file not found: $idea_file${NC}"
        exit 1
    fi
    local idea_abs idea_dir idea_name
    idea_abs=$(cd "$(dirname "$idea_file")" && pwd)/$(basename "$idea_file")
    idea_dir=$(dirname "$idea_abs")
    idea_name=$(basename "$idea_abs")
    local idea_path="/input/$idea_name"

    local gpu_flags=$(get_gpu_flags)
    local user_flags=$(get_user_flags)
    local credential_mounts=$(get_cli_credential_mounts)

    local workspace_dir=$(get_workspace_dir)
    local tty_flag=$(get_tty_flag)

    echo -e "${BLUE}Submitting research idea...${NC}"
    echo -e "${BLUE}Workspace:${NC} $workspace_dir -> /workspaces"

    # Build argv as an array so host paths and passthrough options are not
    # re-parsed as shell syntax.
    local docker_args=( run $tty_flag --rm )
    local helper_args=()
    eval "helper_args=( $gpu_flags $user_flags $credential_mounts )"
    docker_args+=(
        "${helper_args[@]}"
        --env-file "$PROJECT_ROOT/.env"
        -e NEURICO_WORKSPACE=/workspaces
        -v "$workspace_dir:/workspaces"
        -v "$PROJECT_ROOT/ideas:/app/ideas"
        -v "$PROJECT_ROOT/logs:/app/logs"
        -v "$PROJECT_ROOT/config:/app/config:ro"
        -v "$PROJECT_ROOT/templates:/app/templates:ro"
        -v "$idea_dir:/input:ro"
        -w /app
        "$IMAGE_NAME"
        python /app/src/cli/submit.py "$idea_path"
        "${submit_args[@]}"
    )

    # Run submit and capture output so we can extract the idea_id for --run.
    # Preserve Docker's status even though the output passes through tee.
    local output_file
    output_file=$(mktemp)
    docker "${docker_args[@]}" | tee "$output_file"
    local submit_rc=${PIPESTATUS[0]}
    if [ "$submit_rc" -ne 0 ]; then
        rm -f "$output_file"
        echo -e "${RED}[ERROR]${NC} submit failed (exit $submit_rc)"
        exit "$submit_rc"
    fi

    if [ "$do_run" = true ]; then
        local idea_id
        idea_id=$(grep "^Idea ID:" "$output_file" | sed 's/^Idea ID:[[:space:]]*//' | tr -d '[:space:]')
        rm -f "$output_file"
        if [ -n "$idea_id" ]; then
            echo ""
            [ -n "$model" ] && run_flags+=( --model "$model" )
            cmd_run "$idea_id" --provider "$provider" "${run_flags[@]}"
        else
            echo -e "${RED}[ERROR]${NC} Could not extract idea ID from submit output — run manually with: ./neurico run <idea_id>"
        fi
    else
        rm -f "$output_file"
    fi
}

# -----------------------------------------------------------------------------
# Run research exploration
# -----------------------------------------------------------------------------
hitl_web_port_from_args() {
    local mode=""
    local port="7890"

    while [ "$#" -gt 0 ]; do
        case "$1" in
            --hitl-autoresearch|--hitl-continue-autoresearch)
                if [ "$#" -lt 2 ]; then
                    echo -e "${RED}$1 requires web or cli.${NC}" >&2
                    return 1
                fi
                mode="$2"
                shift 2
                ;;
            --hitl-autoresearch=*|--hitl-continue-autoresearch=*)
                mode="${1#*=}"
                shift
                ;;
            --hitl-manager-port)
                if [ "$#" -lt 2 ]; then
                    echo -e "${RED}--hitl-manager-port requires a port number.${NC}" >&2
                    return 1
                fi
                port="$2"
                shift 2
                ;;
            --hitl-manager-port=*)
                port="${1#*=}"
                shift
                ;;
            *)
                shift
                ;;
        esac
    done

    if [ "$mode" != "web" ]; then
        return 0
    fi
    if ! [[ "$port" =~ ^[0-9]+$ ]] || [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
        echo -e "${RED}--hitl-manager-port must be between 1 and 65535.${NC}" >&2
        return 1
    fi
    printf '%s\n' "$port"
}

cmd_run() {
    if [ -z "$1" ]; then
        echo -e "${RED}Usage: $0 run <idea_id> [--provider claude|codex|agy] [options]${NC}"
        exit 1
    fi

    ensure_directories
    check_env_file
    warn_if_outdated

    local gpu_flags=$(get_gpu_flags)
    local user_flags=$(get_user_flags)
    local credential_mounts=$(get_cli_credential_mounts)
    local workspace_dir=$(get_workspace_dir)
    local hitl_web_port
    hitl_web_port=$(hitl_web_port_from_args "$@") || exit 1
    local hitl_web_flags=""
    if [ -n "$hitl_web_port" ]; then
        hitl_web_flags="-p 127.0.0.1:${hitl_web_port}:${hitl_web_port} -e NEURICO_HITL_WEB_HOST=0.0.0.0 -e NEURICO_HITL_WEB_CONTAINER_MODE=1 -e NEURICO_HITL_BROWSER_URL=http://localhost:${hitl_web_port}"
    fi

    local tty_flag=$(get_tty_flag)

    # Build the docker invocation as an argv array so path data is never
    # re-parsed as shell syntax. The helper flag strings above are trusted,
    # self-generated quoting shared with the other commands; parse them once
    # into an array here. Untrusted paths (the mounts sidecar below, whose
    # contents come from user idea files) are appended only as literal array
    # elements, so spaces and shell metacharacters in paths are inert.
    local docker_args=( run $tty_flag --rm )
    [ -n "${NEURICO_CONTAINER_NAME:-}" ] && docker_args+=( --name "$NEURICO_CONTAINER_NAME" )
    local helper_args=()
    eval "helper_args=( $gpu_flags $user_flags $credential_mounts $hitl_web_flags )"
    docker_args+=(
        "${helper_args[@]}"
        --env-file "$PROJECT_ROOT/.env"
        -e NEURICO_WORKSPACE=/workspaces
        -v "$workspace_dir:/workspaces"
        -v "$PROJECT_ROOT/ideas:/app/ideas"
        -v "$PROJECT_ROOT/logs:/app/logs"
        -v "$PROJECT_ROOT/config:/app/config:ro"
        -v "$PROJECT_ROOT/templates:/app/templates:ro"
    )

    # Ideas that declare host-local resources (local_resources paths, local
    # papers) get a sidecar written at submit time: ideas/mounts/<idea_id>.txt,
    # one absolute host path per line. Mount each existing path read-only at
    # its identical in-container location so staging works unmodified inside
    # Docker.
    local idea_id="$1"
    local mounts_file="$PROJECT_ROOT/ideas/mounts/${idea_id}.txt"
    if [ -f "$mounts_file" ]; then
        while IFS= read -r host_path; do
            [ -z "$host_path" ] && continue
            if [ -e "$host_path" ]; then
                docker_args+=( -v "$host_path:$host_path:ro" )
                echo -e "${BLUE}Mounting local resource:${NC} $host_path"
            else
                echo -e "${YELLOW}[SKIP]${NC} declared local path not found on this machine: $host_path"
            fi
        done < "$mounts_file"
    fi

    # NEURICO_HF_CACHE keeps Hugging Face downloads on a host directory instead
    # of the container's home, which lives on the Docker (root) disk.
    if [ -n "${NEURICO_HF_CACHE:-}" ]; then
        mkdir -p "$NEURICO_HF_CACHE" && chmod a+rwX "$NEURICO_HF_CACHE" 2>/dev/null || true
        docker_args+=( -v "$NEURICO_HF_CACHE:/hf_cache" -e HF_HOME=/hf_cache )
        echo -e "${BLUE}Hugging Face cache:${NC} $NEURICO_HF_CACHE -> /hf_cache"
    fi

    echo -e "${BLUE}Running research exploration...${NC}"
    echo -e "${BLUE}Workspace:${NC} $workspace_dir -> /workspaces"

    docker_args+=( -w /app "$IMAGE_NAME" python /app/src/core/runner.py "$@" )
    docker "${docker_args[@]}"
}

# -----------------------------------------------------------------------------
# Run a zero-shot baseline (one agent session, one instruction, idea -> paper)
# -----------------------------------------------------------------------------
cmd_baseline() {
    if [ -z "$1" ]; then
        echo -e "${RED}Usage: $0 baseline <idea.yaml> --provider claude|codex [--model <model>] [options]${NC}"
        exit 1
    fi

    ensure_directories
    check_env_file
    warn_if_outdated

    local idea_file="$1"
    shift
    if [ ! -f "$idea_file" ]; then
        echo -e "${RED}Error: idea file not found: $idea_file${NC}"
        exit 1
    fi
    local idea_abs idea_dir idea_name
    idea_abs=$(cd "$(dirname "$idea_file")" && pwd)/$(basename "$idea_file")
    idea_dir=$(dirname "$idea_abs")
    idea_name=$(basename "$idea_abs")

    local gpu_flags=$(get_gpu_flags)
    local user_flags=$(get_user_flags)
    local credential_mounts=$(get_cli_credential_mounts)
    local workspace_dir=$(get_workspace_dir)
    local tty_flag=$(get_tty_flag)

    local docker_args=( run $tty_flag --rm )
    [ -n "${NEURICO_CONTAINER_NAME:-}" ] && docker_args+=( --name "$NEURICO_CONTAINER_NAME" )
    local helper_args=()
    eval "helper_args=( $gpu_flags $user_flags $credential_mounts )"
    docker_args+=(
        "${helper_args[@]}"
        --env-file "$PROJECT_ROOT/.env"
        -e NEURICO_WORKSPACE=/workspaces
        -v "$workspace_dir:/workspaces"
        -v "$PROJECT_ROOT/logs:/app/logs"
        -v "$PROJECT_ROOT/config:/app/config:ro"
        -v "$PROJECT_ROOT/templates:/app/templates:ro"
        -v "$idea_dir:/input:ro"
        -w /app
        "$IMAGE_NAME"
        python /app/baseline/zero_shot.py "/input/$idea_name" "$@"
    )

    echo -e "${BLUE}Running zero-shot baseline...${NC}"
    echo -e "${BLUE}Workspace:${NC} $workspace_dir -> /workspaces"
    docker "${docker_args[@]}"
}

# -----------------------------------------------------------------------------
# Update CLI tools (Claude, Codex, agy) to latest versions
# -----------------------------------------------------------------------------
# Print the script cmd_update_tools runs as root inside the image. The agy
# helper comes from the host checkout so images built before it existed work.
update_tools_script() {
    cat "$SCRIPT_DIR/update-agy.sh"
    cat <<'UPDATE_TOOLS'
echo "Updating Claude Code..."
curl -fsSL https://claude.ai/install.sh | bash 2>&1 | tail -5
# Copy native binary to system path
cp ~/.local/bin/claude /usr/local/bin/claude 2>/dev/null || true
echo ""
echo "Updating Codex..."
npm install -g @openai/codex@latest 2>&1 | tail -1
echo ""
echo "Updating Antigravity CLI (agy)..."
agy_ok=true
neurico_update_agy /usr/local/bin 2>&1 | tail -5
if [ "${PIPESTATUS[0]}" -ne 0 ] || ! agy --version >/dev/null 2>&1; then
    agy_ok=false
fi
echo ""
echo "Versions installed:"
echo "  Claude Code: $(claude --version 2>/dev/null || echo unknown)"
echo "  Codex:       $(codex --version 2>/dev/null || echo unknown)"
echo "  agy:         $(agy --version 2>/dev/null || echo unknown)"
[ "$agy_ok" = true ]
UPDATE_TOOLS
}

cmd_update_tools() {
    echo -e "${BLUE}Updating AI CLI tools to latest versions...${NC}"
    echo ""

    local container_name="neurico-update-tools-$$"

    # Run as root so we can write to /usr/local/bin and /usr/lib/node_modules.
    # The script exits nonzero when agy could not be updated or no longer runs,
    # and the image is then left unchanged.
    local update_script
    update_script="$(update_tools_script)"

    local update_status=0
    docker run --name "$container_name" \
        --user root \
        --entrypoint bash \
        "$IMAGE_NAME" \
        -c "$update_script" || update_status=$?

    if [ "$update_status" -ne 0 ]; then
        docker rm "$container_name" > /dev/null 2>&1 || true
        echo ""
        echo -e "${RED}Update failed (see output above); $IMAGE_NAME was not changed.${NC}"
        return 1
    fi

    # Commit the updated container as the new image
    echo ""
    echo -e "${BLUE}Saving updated image...${NC}"
    docker commit "$container_name" "$IMAGE_NAME" > /dev/null
    docker rm "$container_name" > /dev/null

    echo -e "${GREEN}Done!${NC} CLI tools updated and saved to $IMAGE_NAME"
}

# -----------------------------------------------------------------------------
# Docker Compose operations
# -----------------------------------------------------------------------------
cmd_up() {
    check_env_file
    cd "$PROJECT_ROOT"
    docker compose up -d
    echo -e "${GREEN}Container started in background${NC}"
}

cmd_down() {
    cd "$PROJECT_ROOT"
    docker compose down
    echo -e "${GREEN}Container stopped${NC}"
}

cmd_logs() {
    cd "$PROJECT_ROOT"
    docker compose logs -f
}

# -----------------------------------------------------------------------------
# Login to CLI tools (interactive shell for authentication)
# -----------------------------------------------------------------------------
cmd_login() {
    local provider="${1:-claude}"

    ensure_directories

    echo -e "${BLUE}Starting login shell for $provider...${NC}"
    echo ""
    echo "Run one of these commands inside the container:"
    echo "  claude   # Login to Claude Code"
    echo "  codex    # Login to Codex"
    echo "  agy      # Login to Antigravity CLI (agy)"
    echo ""
    echo "After logging in, exit the shell. Your credentials will be saved."
    echo ""

    mkdir -p "$HOME/.claude" "$HOME/.codex" "$HOME/.gemini"
    # Ensure container user (uid 1000) can read/write credentials
    chmod -R a+rwX "$HOME/.claude" "$HOME/.codex" "$HOME/.gemini" 2>/dev/null || true

    # Skip login if the requested provider's credentials already exist
    case "$provider" in
        claude)
            if [ -s "$HOME/.claude/.credentials.json" ]; then
                echo -e "  ${GREEN}[OK]${NC} Already logged in to Claude (credentials found at ~/.claude/.credentials.json)"
                echo -e "         To force re-login, delete that file and run this command again."
                return 0
            fi
            ;;
        agy)
            if agy_credentials_present; then
                echo -e "  ${GREEN}[OK]${NC} Already logged in to agy (credentials found at ~/.gemini/antigravity-cli/antigravity-oauth-token)"
                echo -e "         To force re-login, delete that file and run this command again."
                return 0
            fi
            ;;
    esac

    local gpu_flags=$(get_gpu_flags)

    eval "docker run -it --rm \
        $gpu_flags \
        --env-file \"$PROJECT_ROOT/.env\" \
        -e NEURICO_LOGIN_ONLY=1 \
        -v \"$HOME/.claude:/home/neurico/.claude\" \
        -v \"$HOME/.codex:/home/neurico/.codex\" \
        -v \"$HOME/.gemini:/home/neurico/.gemini\" \
        -w /home/neurico \
        \"$IMAGE_NAME\" \
        bash"
}

# -----------------------------------------------------------------------------
# Setup wizard helpers
# -----------------------------------------------------------------------------

# Check prerequisites: verify required tools are installed
check_prerequisites() {
    echo -e "  ${BOLD}Step 1/5: Checking prerequisites${NC}"

    local all_ok=true

    if command -v git &> /dev/null; then
        echo -e "    ${GREEN}[OK]${NC} git found"
    else
        echo -e "    ${RED}[MISSING]${NC} git not found — install git first"
        all_ok=false
    fi

    if command -v docker &> /dev/null; then
        echo -e "    ${GREEN}[OK]${NC} docker found"
    else
        echo -e "    ${RED}[MISSING]${NC} docker not found — install Docker first"
        all_ok=false
    fi

    if command -v curl &> /dev/null; then
        echo -e "    ${GREEN}[OK]${NC} curl found"
    else
        echo -e "    ${YELLOW}[WARN]${NC} curl not found (optional, used for IdeaHub)"
    fi

    if docker info 2>/dev/null | grep -qi nvidia; then
        echo -e "    ${GREEN}[OK]${NC} nvidia-container-toolkit (GPU support)"
    else
        echo -e "    ${YELLOW}[WARN]${NC} nvidia-container-toolkit not found (GPU support optional)"
    fi

    echo ""

    if [ "$all_ok" = false ]; then
        echo -e "  ${RED}Missing required tools. Please install them and re-run setup.${NC}"
        exit 1
    fi
}

# Check Docker image: pull if newer version exists on registry
check_image() {
    echo -e "  ${BOLD}Step 2/5: Docker image${NC}"

    local needs_pull=false

    if docker image inspect "$IMAGE_NAME" &> /dev/null; then
        # Image exists — compare digest against registry to detect updates
        local local_digest=$(docker inspect --format='{{index .RepoDigests 0}}' "$IMAGE_NAME" 2>/dev/null | sed 's/.*@//')
        local remote_digest=$(get_remote_digest "$REGISTRY_IMAGE")

        if [ -n "$local_digest" ] && [ -n "$remote_digest" ]; then
            if [ "$local_digest" = "$remote_digest" ]; then
                echo -e "    ${GREEN}[OK]${NC} Image is up to date"
                echo ""
                return
            else
                echo -e "    ${YELLOW}[UPDATE AVAILABLE]${NC} Newer image found on registry"
                echo -e "    Pulling latest image..."
                needs_pull=true
            fi
        else
            # Can't check registry (network issue?) — keep existing image
            echo -e "    ${GREEN}[OK]${NC} Image exists (could not check registry for updates)"
            echo ""
            return
        fi
    else
        echo -e "    No local image found. Pulling $REGISTRY_IMAGE..."
        needs_pull=true
    fi

    if [ "$needs_pull" = true ]; then
        # Force amd64 on macOS — nvidia/cuda has no arm64 build
        local pull_platform=""
        if [[ "$(uname)" == "Darwin" ]]; then
            pull_platform="--platform linux/amd64"
        fi
        if docker pull $pull_platform "$REGISTRY_IMAGE"; then
            docker tag "$REGISTRY_IMAGE" "$IMAGE_NAME"
            echo -e "    ${GREEN}[OK]${NC} Image updated"
        else
            echo -e "    ${YELLOW}[WARN]${NC} Pull failed — build locally with: ./neurico build"
        fi
    fi
    echo ""
}

# Read the current value of an env var from .env (uncommented lines only)
# Usage: get_env_value "VAR_NAME"
get_env_value() {
    local var_name="$1"
    if [ -f "$PROJECT_ROOT/.env" ]; then
        grep -E "^${var_name}=" "$PROJECT_ROOT/.env" 2>/dev/null | head -1 | sed "s/^${var_name}=//"
    fi
}

# Mask a secret for display (first 4 + last 4 chars; values ≤8 chars show ****)
# Usage: mask_value "value"
mask_value() {
    local val="$1"
    local len=${#val}
    if [ "$len" -le 8 ]; then
        echo "****"
    else
        echo "${val:0:4}...${val:len-4:4}"
    fi
}

# Read input with masked display (shows * for each character typed)
# Usage: read_masked VARNAME
# Sets the named variable to the entered value.
#
# Uses stty for echo control instead of read -s, because read -s manipulates
# terminal attributes on stdin — which breaks when stdin is a pipe (curl|bash).
# stty < /dev/tty explicitly targets the real terminal device.
read_masked() {
    local __resultvar="$1"
    local _input="" _char=""

    # Save terminal settings and disable echo via stty on /dev/tty
    local old_stty
    old_stty=$(stty -g < /dev/tty 2>/dev/null)
    stty -echo < /dev/tty 2>/dev/null
    # Restore terminal on unexpected exit (Ctrl-C, etc.)
    trap 'stty '"$old_stty"' < /dev/tty 2>/dev/null; trap - INT TERM' INT TERM

    while true; do
        # Read one character at a time (no -s flag — stty handles echo suppression)
        IFS= read -r -n 1 _char < /dev/tty

        # Enter (empty char) → done
        if [[ -z "$_char" ]]; then
            break
        fi

        # Backspace (0x7f) or Ctrl-H (0x08) → remove last char
        if [[ "$_char" == $'\x7f' ]] || [[ "$_char" == $'\x08' ]]; then
            if [ ${#_input} -gt 0 ]; then
                _input="${_input%?}"
                echo -ne '\b \b' >&2
            fi
        else
            _input+="$_char"
            echo -ne '*' >&2
        fi
    done

    echo "" >&2  # Newline after input

    # Restore terminal settings
    stty "$old_stty" < /dev/tty 2>/dev/null
    trap - INT TERM

    printf -v "$__resultvar" '%s' "$_input"
}

# Return formatted status string for a config variable
# Usage: format_status "VAR_NAME" [is_secret]
# is_secret: "true" to mask the value, anything else shows full value
format_status() {
    local var_name="$1"
    local is_secret="${2:-true}"
    local val
    val=$(get_env_value "$var_name")
    if [ -n "$val" ]; then
        if [ "$is_secret" = "true" ]; then
            echo -e "${GREEN}[SET: $(mask_value "$val")]${NC}"
        else
            printf '%b[SET: %s]%b\n' "$GREEN" "$val" "$NC"
        fi
    else
        echo -e "${DIM}[NOT SET]${NC}"
    fi
}

# Write a value to .env, handling existing patterns (replace, uncomment, or append)
# Usage: config_set_env "VAR_NAME" "value"
config_set_env() {
    local var_name="$1"
    local value="$2"
    # Escape sed replacement syntax and the delimiter only for in-place edits.
    local escaped_value
    escaped_value=$(printf '%s\n' "$value" | sed 's/[\\&|]/\\&/g')
    if grep -q "^${var_name}=" "$PROJECT_ROOT/.env" 2>/dev/null; then
        sed_inplace "s|^${var_name}=.*|${var_name}=${escaped_value}|" "$PROJECT_ROOT/.env"
    elif grep -q "^# *${var_name}=" "$PROJECT_ROOT/.env" 2>/dev/null; then
        sed_inplace "s|^# *${var_name}=.*|${var_name}=${escaped_value}|" "$PROJECT_ROOT/.env"
    else
        printf '%s=%s\n' "$var_name" "$value" >> "$PROJECT_ROOT/.env"
    fi
}

# Read a secret value from user input (masked with *)
# Usage: prompt_secret "Label" "ENV_VAR" "required|optional" "validation_prefix"
prompt_secret() {
    local label="$1"
    local env_var="$2"
    local required="$3"
    local prefix="$4"

    if [ "$required" = "required" ]; then
        echo -e "    ${BOLD}$label${NC} (recommended)"
    else
        echo -e "    ${BOLD}$label${NC} (optional)"
    fi

    if [ -n "$5" ]; then
        echo -e "    ${DIM}$5${NC}"
    fi

    local value=""
    if [ "$required" = "optional" ]; then
        echo -ne "    > ${DIM}[Enter to skip]${NC} "
    else
        echo -ne "    > "
    fi
    read_masked value

    if [ -z "$value" ]; then
        echo -e "    ${DIM}[SKIP]${NC} $label skipped"
        return 1
    fi

    # Show masked confirmation so user can verify what they entered
    echo -e "    ${DIM}Entered: $(mask_value "$value") (${#value} chars)${NC}"

    # Validate prefix if provided (GitHub tokens can be ghp_ or github_pat_)
    if [ -n "$prefix" ] && [[ ! "$value" == $prefix* ]]; then
        if [ "$env_var" = "GITHUB_TOKEN" ] && [[ "$value" == github_pat_* ]]; then
            : # github_pat_ is also valid
        else
            echo -e "    ${YELLOW}[WARN]${NC} Expected value starting with '$prefix' — saving anyway"
        fi
    fi

    # Write to .env
    if grep -q "^${env_var}=" "$PROJECT_ROOT/.env" 2>/dev/null; then
        sed_inplace "s|^${env_var}=.*|${env_var}=${value}|" "$PROJECT_ROOT/.env"
    elif grep -q "^# *${env_var}=" "$PROJECT_ROOT/.env" 2>/dev/null; then
        sed_inplace "s|^# *${env_var}=.*|${env_var}=${value}|" "$PROJECT_ROOT/.env"
    else
        echo "${env_var}=${value}" >> "$PROJECT_ROOT/.env"
    fi

    echo -e "    ${GREEN}[OK]${NC} $env_var saved"
    return 0
}

# Read a visible (non-secret) value from user input
# Usage: prompt_text "Label" "hint" "default_value"
# Sets REPLY to the entered value (or default if empty)
prompt_text() {
    local label="$1"
    local hint="$2"
    local default_val="$3"

    echo -e "    ${BOLD}$label${NC} (optional)"
    if [ -n "$hint" ]; then
        echo -e "    ${DIM}$hint${NC}"
    fi

    if [ -n "$default_val" ]; then
        echo -ne "    > ${DIM}[Enter for '$default_val']${NC} "
    else
        echo -ne "    > ${DIM}[Enter to skip]${NC} "
    fi
    local value=""
    read -r value < /dev/tty

    if [ -z "$value" ]; then
        REPLY="$default_val"
    else
        REPLY="$value"
    fi
}

# Display a numbered menu and return the selection number
# Usage: prompt_choice "Header" "option1" "option2" ...
# Returns: selected number (1-based) in $REPLY
prompt_choice() {
    local header="$1"
    shift
    local options=("$@")

    echo -e "    ${BOLD}$header${NC}"
    local i=1
    for opt in "${options[@]}"; do
        echo "      [$i] $opt"
        ((i++))
    done

    local selection=""
    while true; do
        echo -ne "    > "
        read selection < /dev/tty
        if [[ "$selection" =~ ^[0-9]+$ ]] && [ "$selection" -ge 1 ] && [ "$selection" -le "${#options[@]}" ]; then
            REPLY="$selection"
            return
        fi
        echo -e "    ${YELLOW}Please enter a number between 1 and ${#options[@]}${NC}"
    done
}

# Login a single provider inside Docker with guided instructions
# Usage: setup_login_provider "Display Name" "cli_command" "/host/cred/dir" "/container/cred/dir"
setup_login_provider() {
    local display_name="$1"
    local cli_cmd="$2"
    local host_dir="$3"
    local container_dir="$4"

    # Skip if credentials already exist
    if provider_credentials_present "$cli_cmd" "$host_dir"; then
        echo ""
        echo -e "    ${GREEN}[OK]${NC} $display_name credentials already configured"
        echo -ne "    Re-login? [y/N] "
        local relogin=""
        read relogin < /dev/tty
        if [[ ! "$relogin" =~ ^[Yy] ]]; then
            echo ""
            return
        fi
    fi

    mkdir -p "$host_dir"
    # Ensure container user (uid 1000) can read/write to save credentials during login
    chmod -R a+rwX "$host_dir" 2>/dev/null || true
    echo ""
    echo -e "    ${BOLD}${YELLOW}═══════════════════════════════════════════════════════════${NC}"
    echo -e "    ${BOLD}${YELLOW}  Setting up: $display_name${NC}"
    echo -e "    ${BOLD}${YELLOW}${NC}"
    echo -e "    ${BOLD}${YELLOW}  1. Press Enter to launch $display_name in a container${NC}"
    echo -e "    ${BOLD}${YELLOW}  2. $display_name will prompt you to sign in via your browser${NC}"
    echo -e "    ${BOLD}${YELLOW}     (an OAuth link will appear — click it or paste it)${NC}"
    echo -e "    ${BOLD}${YELLOW}  3. After signing in, you'll see the $display_name chat interface${NC}"
    echo -e "    ${BOLD}${YELLOW}${NC}"
    echo -e "    ${BOLD}${RED}  >>> Once you see the chat prompt, press Ctrl+C TWICE to exit <<<${NC}"
    echo -e "    ${BOLD}${YELLOW}${NC}"
    echo -e "    ${BOLD}${YELLOW}  Your credentials will be saved automatically.${NC}"
    echo -e "    ${BOLD}${YELLOW}═══════════════════════════════════════════════════════════${NC}"
    echo ""
    echo -ne "    Press Enter to launch $display_name..."
    read < /dev/tty

    local gpu_flags=$(get_gpu_flags 2>/dev/null)
    local user_flags=$(get_user_flags)
    # CLAUDE_CONFIG_DIR explicitly tells Claude Code where to write credentials
    eval "docker run -it --rm \
        $gpu_flags \
        $user_flags \
        --env-file \"$PROJECT_ROOT/.env\" \
        -e NEURICO_LOGIN_ONLY=1 \
        -e CLAUDE_CONFIG_DIR=$container_dir \
        -v \"$host_dir:$container_dir\" \
        -w /tmp \
        \"$IMAGE_NAME\" \
        $cli_cmd" < /dev/tty || true

    echo ""
    if provider_credentials_present "$cli_cmd" "$host_dir"; then
        echo -e "    ${GREEN}[OK]${NC} $display_name credentials saved"
    else
        echo -e "    ${YELLOW}[WARN]${NC} No $display_name credentials detected — you can login later with: ./neurico login"
    fi
    echo ""
}

# -----------------------------------------------------------------------------
# Interactive setup wizard
# -----------------------------------------------------------------------------
cmd_setup() {
    # Parse --quick flag
    local quick_mode=false
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --quick) quick_mode=true; shift ;;
            *) shift ;;
        esac
    done

    show_banner

    echo -e "${BOLD}  Welcome to NeuriCo!${NC}"
    echo -e "  ${DIM}This wizard will get you set up in a few minutes.${NC}"
    echo ""

    # If --quick not explicitly passed, ask the user
    if [ "$quick_mode" = false ]; then
        echo -e "  ${BOLD}How do you want to set up NeuriCo?${NC}"
        echo -e "    [1] Quick setup ${DIM}(recommended — just log in and go)${NC}"
        echo -e "    [2] Full setup  ${DIM}(configure GitHub, API keys, workspace)${NC}"
        echo -ne "  > "
        local setup_mode=""
        read setup_mode < /dev/tty
        if [[ "$setup_mode" != "2" ]]; then
            quick_mode=true
        fi
        echo ""
    fi

    if [ "$quick_mode" = true ]; then
        _setup_quick
    else
        _setup_full
    fi
}

# Quick setup: prerequisites → config (defaults) → Claude login → run first idea
_setup_quick() {
    # ── Step 1: Prerequisites ──
    echo -e "  ${BOLD}Step 1/3: Prerequisites${NC}"
    check_prerequisites

    # ── Step 2: Docker image ──
    check_image

    # ── Step 2: Configuration ──
    echo -e "  ${BOLD}Step 2/3: Configuration${NC}"
    if [ ! -f "$PROJECT_ROOT/.env" ]; then
        touch "$PROJECT_ROOT/.env"
    fi
    echo -e "    ${GREEN}[OK]${NC} Configuration ready (using defaults)"
    echo -e "    ${DIM}Research workspaces will be saved to: ./workspaces/${NC}"
    echo -e "    ${DIM}Tip: Run './neurico config' to change this or add GitHub/API keys later.${NC}"
    echo ""

    # ── Step 3: Claude Login ──
    echo -e "  ${BOLD}Step 3/3: Log in to Claude${NC}"
    echo -e "    ${DIM}Claude uses OAuth — you'll sign in via your browser.${NC}"
    echo ""
    setup_login_provider "Claude" "claude" "$HOME/.claude" "/tmp/.claude"
    echo ""

    # ── Run first idea (optional) ──
    echo -e "  ${GREEN}Setup complete!${NC} You're ready to go."
    echo ""
    echo -e "  ${BOLD}Run your first idea (optional)${NC}"

    prompt_choice "How would you like to provide your research idea?" \
        "IdeaHub URL (paste a link from hypogenic.ai/ideahub)" \
        "Try an example idea (built-in)" \
        "Skip — I'll run later"

    local idea_choice="$REPLY"
    local run_cmd=""

    case "$idea_choice" in
        1)
            echo -ne "    Paste your IdeaHub URL: "
            read ideahub_url < /dev/tty
            if [ -n "$ideahub_url" ]; then
                run_cmd="./neurico fetch $ideahub_url --submit --run --provider claude --full-permissions --no-github"
            else
                echo -e "    ${YELLOW}[SKIP]${NC} No URL provided"
            fi
            ;;
        2)
            run_cmd="./neurico submit ideas/examples/math_example.yaml --run --provider claude --full-permissions --no-github"
            ;;
    esac

    echo ""
    echo -e "  ${BOLD}Config files:${NC}"
    echo -e "  ${DIM}  CLI credentials ........... ~/.claude/${NC}"
    echo ""
    echo -e "  ${DIM}To add GitHub, API keys, or change settings later, run: ./neurico config${NC}"
    echo ""

    if [ -n "$run_cmd" ]; then
        echo -e "  Run this to get started:"
        echo ""
        echo -e "    ${BOLD}cd $PROJECT_ROOT && $run_cmd${NC}"
        echo ""

        if [ -t 0 ]; then
            echo -ne "  Run it now? [Y/n] "
            read run_now < /dev/tty
            if [[ ! "$run_now" =~ ^[Nn] ]]; then
                cd "$PROJECT_ROOT"
                exec $run_cmd
            fi
        fi
    else
        echo "  Next steps:"
        echo -e "    ${BOLD}cd $PROJECT_ROOT${NC}"
        echo "    ./neurico fetch <ideahub_url> --submit --run --provider claude --full-permissions --no-github"
        echo "    ./neurico help"
        echo ""
    fi
}

# Full setup: prerequisites → config → multi-provider login → run first idea
_setup_full() {
    # ── Step 1: Prerequisites ──
    check_prerequisites

    # ── Step 2: Docker image ──
    check_image

    # ── Step 3: Configuration (.env) ──
    echo -e "  ${BOLD}Step 3/5: Configuration (.env)${NC}"

    if [ -f "$PROJECT_ROOT/.env" ]; then
        echo -e "    ${GREEN}[OK]${NC} .env file already exists"
        echo -ne "    Reconfigure? [y/N] "
        read reconfigure < /dev/tty
        if [[ ! "$reconfigure" =~ ^[Yy] ]]; then
            echo -e "    ${DIM}Keeping existing configuration${NC}"
            echo ""
        else
            echo ""
            setup_env_interactive
        fi
    else
        # Create from template
        if [ -f "$PROJECT_ROOT/.env.example" ]; then
            cp "$PROJECT_ROOT/.env.example" "$PROJECT_ROOT/.env"
        else
            touch "$PROJECT_ROOT/.env"
        fi
        setup_env_interactive
    fi

    # ── Step 4: AI CLI Login ──
    echo -e "  ${BOLD}Step 4/5: AI CLI Login${NC}"
    echo -e "    ${DIM}Each provider uses OAuth — you'll login inside a Docker container.${NC}"
    echo -e "    ${DIM}You can set up multiple providers now, or add more later with: ./neurico login${NC}"
    echo ""
    # Detect existing credentials
    local claude_status="" codex_status="" agy_status=""
    if [ -d "$HOME/.claude" ] && [ "$(ls -A "$HOME/.claude" 2>/dev/null)" ]; then
        claude_status=" ${GREEN}[already configured]${NC}"
    fi
    if [ -d "$HOME/.codex" ] && [ "$(ls -A "$HOME/.codex" 2>/dev/null)" ]; then
        codex_status=" ${GREEN}[already configured]${NC}"
    fi
    if agy_credentials_present; then
        agy_status=" ${GREEN}[already configured]${NC}"
    fi

    echo -e "    ${BOLD}Which providers do you want to log in to?${NC}"
    echo -e "      [1] Claude (recommended)${claude_status}"
    echo -e "      [2] Codex${codex_status}"
    echo -e "      [3] Antigravity (agy)${agy_status}"
    echo "      [4] Skip for now"
    echo -e "    ${DIM}Enter one or more numbers, e.g. 1 2 or 1,2,3${NC}"
    echo -ne "    > "
    local login_input=""
    read login_input < /dev/tty

    # Normalize: replace commas with spaces
    login_input="${login_input//,/ }"

    # Track which providers were logged in (for step 5 default)
    local provider_choice=""

    for choice in $login_input; do
        case "$choice" in
            1)
                [ -z "$provider_choice" ] && provider_choice="1"
                setup_login_provider "Claude" "claude" "$HOME/.claude" "/tmp/.claude"
                ;;
            2)
                [ -z "$provider_choice" ] && provider_choice="2"
                setup_login_provider "Codex" "codex" "$HOME/.codex" "/tmp/.codex"
                ;;
            3)
                [ -z "$provider_choice" ] && provider_choice="3"
                setup_login_provider "Antigravity (agy)" "agy" "$HOME/.gemini" "/home/neurico/.gemini"
                ;;
            4)
                echo -e "    ${DIM}[SKIP]${NC} You can login later with: ./neurico login"
                ;;
        esac
    done

    # Default to claude if nothing was selected
    [ -z "$provider_choice" ] && provider_choice="1"
    echo ""

    # ── Step 5: Run your first idea ──
    echo -e "  ${BOLD}Step 5/5: Run your first idea (optional)${NC}"

    prompt_choice "How would you like to provide your research idea?" \
        "IdeaHub URL (paste a link from hypogenic.ai/ideahub)" \
        "YAML file (local file path)" \
        "Try an example idea (built-in)" \
        "Skip — I'll run later"

    local idea_choice="$REPLY"

    # Determine provider flag from step 4
    local provider_flag="claude"
    case "$provider_choice" in
        2) provider_flag="codex" ;;
        3) provider_flag="agy" ;;
    esac

    # Build the run command based on user's choice
    local run_cmd=""

    case "$idea_choice" in
        1)
            echo -ne "    Paste your IdeaHub URL: "
            read ideahub_url < /dev/tty
            if [ -n "$ideahub_url" ]; then
                run_cmd="./neurico fetch $ideahub_url --submit --run --provider $provider_flag --full-permissions"
            else
                echo -e "    ${YELLOW}[SKIP]${NC} No URL provided"
            fi
            ;;
        2)
            echo -ne "    Path to YAML file: "
            read yaml_path < /dev/tty
            if [ -n "$yaml_path" ]; then
                run_cmd="./neurico submit $yaml_path --run --provider $provider_flag --full-permissions"
            else
                echo -e "    ${YELLOW}[SKIP]${NC} No path provided"
            fi
            ;;
        3)
            run_cmd="./neurico submit ideas/examples/math_example.yaml --run --provider $provider_flag --full-permissions"
            ;;
    esac

    echo ""
    echo -e "  ${GREEN}Setup complete!${NC} You're ready to go."
    echo ""
    echo -e "  ${BOLD}Config files:${NC}"
    echo -e "  ${DIM}  API keys & credentials .... .env${NC}"
    echo -e "  ${DIM}  Workspace config .......... config/workspace.yaml${NC}"
    echo -e "  ${DIM}  CLI credentials ........... ~/.claude/  ~/.codex/  ~/.gemini/${NC}"
    echo ""
    echo -e "  ${DIM}To change configuration later, run: ./neurico config${NC}"
    echo ""

    if [ -n "$run_cmd" ]; then
        echo -e "  Run this to get started:"
        echo ""
        echo -e "    ${BOLD}cd $PROJECT_ROOT && $run_cmd${NC}"
        echo ""

        # If we have a real TTY, offer to run it now
        if [ -t 0 ]; then
            echo -ne "  Run it now? [Y/n] "
            read run_now < /dev/tty
            if [[ ! "$run_now" =~ ^[Nn] ]]; then
                cd "$PROJECT_ROOT"
                exec $run_cmd
            fi
        fi
    else
        echo "  Next steps:"
        echo -e "    ${BOLD}cd $PROJECT_ROOT${NC}"
        echo "    ./neurico fetch <ideahub_url> --submit --run --provider claude --full-permissions"
        echo "    ./neurico help"
        echo ""
    fi
}

# Helper: interactive .env configuration
setup_env_interactive() {
    # ── GitHub credentials ──
    prompt_secret "GitHub Token" "GITHUB_TOKEN" "required" "ghp_" \
        "Create a Classic token: https://github.com/settings/tokens/new (select 'repo' scope)" || true
    echo ""

    # GitHub Organization
    prompt_text "GitHub Organization" \
        "Repos will be created under this org. Leave empty to use your personal account."
    if [ -n "$REPLY" ]; then
        if grep -q "^GITHUB_ORG=" "$PROJECT_ROOT/.env" 2>/dev/null; then
            sed_inplace "s|^GITHUB_ORG=.*|GITHUB_ORG=$REPLY|" "$PROJECT_ROOT/.env"
        elif grep -q "^# *GITHUB_ORG=" "$PROJECT_ROOT/.env" 2>/dev/null; then
            sed_inplace "s|^# *GITHUB_ORG=.*|GITHUB_ORG=$REPLY|" "$PROJECT_ROOT/.env"
        else
            echo "GITHUB_ORG=$REPLY" >> "$PROJECT_ROOT/.env"
        fi
        echo -e "    ${GREEN}[OK]${NC} GITHUB_ORG set to $REPLY"
    else
        echo -e "    ${DIM}[SKIP]${NC} Using personal GitHub account"
    fi
    echo ""

    # ── Workspace config ──
    # Workspace directory
    prompt_text "Workspace Directory" \
        "Where research workspaces are created. Relative to project root or absolute path." \
        "workspaces"
    if [ -n "$REPLY" ] && [ "$REPLY" != "workspaces" ]; then
        # Create workspace.yaml from template only if it doesn't exist yet
        local ws_config="$PROJECT_ROOT/config/workspace.yaml"
        if [ ! -f "$ws_config" ] && [ -f "$PROJECT_ROOT/config/workspace.yaml.example" ]; then
            cp "$PROJECT_ROOT/config/workspace.yaml.example" "$ws_config"
        fi
        sed_inplace "s|parent_dir:.*|parent_dir: \"$REPLY\"|" "$ws_config"
        echo -e "    ${GREEN}[OK]${NC} Workspace directory set to $REPLY"
    else
        echo -e "    ${DIM}[OK]${NC} Using default: ./workspaces"
    fi
    echo ""

    # ── API keys ──
    prompt_secret "OpenAI API Key" "OPENAI_API_KEY" "optional" "sk-" \
        "Enables IdeaHub + LLM repo naming" || true
    echo ""

    prompt_secret "Semantic Scholar API Key" "S2_API_KEY" "optional" "" \
        "Enables paper-finder literature search (https://www.semanticscholar.org/product/api)" || true
    echo ""

    echo -e "    ${GREEN}[OK]${NC} Configuration complete"
    echo ""
    echo -e "    ${BOLD}Where your settings are stored:${NC}"
    echo -e "    ${DIM}  API keys & credentials .... .env${NC}"
    echo -e "    ${DIM}  Workspace config .......... config/workspace.yaml${NC}"
    echo -e "    ${DIM}  CLI credentials ........... ~/.claude/  ~/.codex/  ~/.gemini/${NC}"
    echo ""
    echo -e "    ${DIM}Tip: To add more API keys or change settings later, run:${NC}"
    echo -e "    ${DIM}  ./neurico config${NC}"
    echo ""
}

# -----------------------------------------------------------------------------
# Interactive configuration menu
# -----------------------------------------------------------------------------
cmd_config() {
    # Create .env from template if missing
    if [ ! -f "$PROJECT_ROOT/.env" ]; then
        if [ -f "$PROJECT_ROOT/.env.example" ]; then
            cp "$PROJECT_ROOT/.env.example" "$PROJECT_ROOT/.env"
        else
            touch "$PROJECT_ROOT/.env"
        fi
        echo -e "  ${GREEN}[OK]${NC} Created .env from template"
        echo ""
    fi

    while true; do
        echo ""
        echo -e "  ${BOLD}Configuration${NC}"
        echo -e "  ${DIM}Select an item to configure, or 'q' to exit.${NC}"
        echo ""

        # GitHub
        echo -e "  ${BOLD}GitHub${NC}  ${DIM}— token required; org optional (personal account used if empty)${NC}"
        echo -e "    ${BOLD}[1]${NC}  GitHub Token ........... $(format_status GITHUB_TOKEN true)"
        echo -e "    ${BOLD}[2]${NC}  GitHub Organization .... $(format_status GITHUB_ORG false)"
        echo ""

        # Paper Finder
        echo -e "  ${BOLD}Paper Finder${NC}  ${DIM}— OpenAI + S2 required; Cohere optional (improves ranking)${NC}"
        echo -e "    ${BOLD}[3]${NC}  OpenAI API Key ......... $(format_status OPENAI_API_KEY true)"
        echo -e "    ${BOLD}[4]${NC}  Semantic Scholar Key ... $(format_status S2_API_KEY true)"
        echo -e "    ${BOLD}[5]${NC}  Cohere API Key ......... $(format_status COHERE_API_KEY true)"
        echo ""

        # Agent Keys
        echo -e "  ${BOLD}Agent API Keys${NC}  ${DIM}— optional, provided to the agent during experiments${NC}"
        echo -e "    ${BOLD}[6]${NC}  Anthropic API Key ...... $(format_status ANTHROPIC_API_KEY true)"
        echo -e "    ${BOLD}[7]${NC}  Google API Key ......... $(format_status GOOGLE_API_KEY true)"
        echo -e "    ${BOLD}[8]${NC}  OpenRouter API Key ..... $(format_status OPENROUTER_KEY true)"
        echo -e "    ${BOLD}[9]${NC}  Hugging Face Token ..... $(format_status HF_TOKEN true)"
        echo -e "    ${BOLD}[10]${NC} Weights & Biases Key ... $(format_status WANDB_API_KEY true)"

        # Workspace status
        local ws_val
        ws_val=$(get_workspace_dir)
        # Show relative to project root if possible
        ws_val="${ws_val#$PROJECT_ROOT/}"
        echo -e "    ${BOLD}[11]${NC} Workspace Directory .... ${GREEN}[SET: $ws_val]${NC}"
        echo ""

        # Hugging Face dataset upload (--hf-dataset / hf-upload); token is [9]
        echo -e "  ${BOLD}Hugging Face Datasets${NC}  ${DIM}— optional; org/collection for --hf-dataset and hf-upload (token: [9])${NC}"
        echo -e "    ${BOLD}[12]${NC} Hugging Face Org ....... $(format_status HF_ORG false)"
        printf '    %b[13]%b HF Collection .......... %s\n' "$BOLD" "$NC" "$(format_status HF_COLLECTION false)"
        echo ""

        echo -e "    ${BOLD}[q]${NC}  Save & exit"
        echo ""
        echo -ne "  > "
        local choice=""
        read choice < /dev/tty

        case "$choice" in
            1)
                echo ""
                prompt_secret "GitHub Token" "GITHUB_TOKEN" "required" "ghp_" \
                    "Create a Classic token: https://github.com/settings/tokens/new (select 'repo' scope)" || true
                ;;
            2)
                echo ""
                prompt_text "GitHub Organization" \
                    "Repos will be created under this org. Leave empty to use your personal account."
                if [ -n "$REPLY" ]; then
                    config_set_env "GITHUB_ORG" "$REPLY"
                    echo -e "    ${GREEN}[OK]${NC} GITHUB_ORG set to $REPLY"
                else
                    echo -e "    ${DIM}[SKIP]${NC} No change"
                fi
                ;;
            3)
                echo ""
                prompt_secret "OpenAI API Key" "OPENAI_API_KEY" "optional" "sk-" \
                    "Required for paper-finder" || true
                ;;
            4)
                echo ""
                prompt_secret "Semantic Scholar API Key" "S2_API_KEY" "optional" "" \
                    "Required for paper-finder (https://www.semanticscholar.org/product/api)" || true
                ;;
            5)
                echo ""
                prompt_secret "Cohere API Key" "COHERE_API_KEY" "optional" "" \
                    "Optional — improves paper-finder ranking (https://cohere.com)" || true
                ;;
            6)
                echo ""
                prompt_secret "Anthropic API Key" "ANTHROPIC_API_KEY" "optional" "sk-ant-" \
                    "For Claude API access" || true
                ;;
            7)
                echo ""
                prompt_secret "Google API Key" "GOOGLE_API_KEY" "optional" "" \
                    "For Google AI/Gemini API access" || true
                ;;
            8)
                echo ""
                prompt_secret "OpenRouter API Key" "OPENROUTER_KEY" "optional" "sk-or-" \
                    "For OpenRouter multi-model access (https://openrouter.ai)" || true
                ;;
            9)
                echo ""
                prompt_secret "Hugging Face Token" "HF_TOKEN" "optional" "hf_" \
                    "For Hugging Face model/dataset access" || true
                ;;
            10)
                echo ""
                prompt_secret "Weights & Biases API Key" "WANDB_API_KEY" "optional" "" \
                    "For experiment tracking (https://wandb.ai)" || true
                ;;
            11)
                echo ""
                prompt_text "Workspace Directory" \
                    "Where research workspaces are created. Relative to project root or absolute path." \
                    "workspaces"
                if [ -n "$REPLY" ]; then
                    local ws_config="$PROJECT_ROOT/config/workspace.yaml"
                    if [ ! -f "$ws_config" ] && [ -f "$PROJECT_ROOT/config/workspace.yaml.example" ]; then
                        cp "$PROJECT_ROOT/config/workspace.yaml.example" "$ws_config"
                    fi
                    sed_inplace "s|parent_dir:.*|parent_dir: \"$REPLY\"|" "$ws_config"
                    echo -e "    ${GREEN}[OK]${NC} Workspace directory set to $REPLY"
                else
                    echo -e "    ${DIM}[SKIP]${NC} No change"
                fi
                ;;
            12)
                echo ""
                prompt_text "Hugging Face Organization" \
                    "Run data datasets are created under this org. Leave empty to use the token owner's namespace."
                if [ -n "$REPLY" ]; then
                    config_set_env "HF_ORG" "$REPLY"
                    echo -e "    ${GREEN}[OK]${NC} HF_ORG set to $REPLY"
                else
                    echo -e "    ${DIM}[SKIP]${NC} No change"
                fi
                ;;
            13)
                echo ""
                prompt_text "Hugging Face Collection" \
                    "Uploaded datasets are added to this collection (created if missing). Leave empty for none."
                if [ -n "$REPLY" ]; then
                    config_set_env "HF_COLLECTION" "$REPLY"
                    printf '    %b[OK]%b HF_COLLECTION set to %s\n' "$GREEN" "$NC" "$REPLY"
                else
                    echo -e "    ${DIM}[SKIP]${NC} No change"
                fi
                ;;
            q|Q|"")
                echo ""
                echo -e "  ${GREEN}Configuration saved to .env${NC}"
                echo ""
                return
                ;;
            *)
                echo -e "  ${YELLOW}Invalid choice. Enter 1-13 or q to exit.${NC}"
                ;;
        esac

        echo ""
        echo -ne "  ${DIM}Press Enter to continue...${NC}"
        read < /dev/tty
    done
}

# -----------------------------------------------------------------------------
# Show help
# -----------------------------------------------------------------------------
# -----------------------------------------------------------------------------
# Interactive mode: run a single agent inside Docker (internal command)
# Used by the interactive manager to invoke individual agents
# -----------------------------------------------------------------------------
cmd__run_agent() {
    if [ -z "$1" ]; then
        echo -e "${RED}Usage: $0 _run-agent <agent_name> --workspace <path> --provider <provider> --run-id <id> --idea-file <path>${NC}"
        echo "Agents: resource_finder, experiment_runner, paper_writer, comment_handler"
        exit 1
    fi

    ensure_directories
    check_env_file

    local gpu_flags=$(get_gpu_flags)
    local user_flags=$(get_user_flags)
    local credential_mounts=$(get_cli_credential_mounts)
    local workspace_dir=$(get_workspace_dir)

    echo -e "${BLUE}Running agent: $1${NC}"
    echo -e "${BLUE}Workspace:${NC} $workspace_dir -> /workspaces"

    # Shell-quote each passthrough argument so values containing spaces (e.g. a
    # workspace path under "/Users/.../chai lab/...") survive the `eval` re-parse
    # below. Without this, `$@` splits on whitespace and agent_runner.py sees the
    # fragments as stray positional args ("unrecognized arguments"). (From #104.)
    local quoted_args
    quoted_args=$(printf ' %q' "$@")

    # Mount the host src/ over the image's baked-in copy so interactive agents
    # always run the current source (our addition, not in #104). Without this
    # read-only mount, an unrebuilt image fails with "No such file" on
    # /app/src/core/agent_runner.py.
    eval "docker run --rm \
        $gpu_flags \
        $user_flags \
        --env-file \"$PROJECT_ROOT/.env\" \
        -e NEURICO_WORKSPACE=/workspaces \
        -v \"$workspace_dir:/workspaces\" \
        -v \"$PROJECT_ROOT/src:/app/src:ro\" \
        -v \"$PROJECT_ROOT/ideas:/app/ideas\" \
        -v \"$PROJECT_ROOT/logs:/app/logs\" \
        -v \"$PROJECT_ROOT/config:/app/config:ro\" \
        -v \"$PROJECT_ROOT/templates:/app/templates:ro\" \
        $credential_mounts \
        -w /app \
        \"$IMAGE_NAME\" \
        python /app/src/core/agent_runner.py$quoted_args"
}

# -----------------------------------------------------------------------------
# Interactive mode: launch the manager on the host
# The manager runs outside Docker and uses _run-agent to invoke agents
# -----------------------------------------------------------------------------
cmd_interactive() {
    if [ -z "$1" ]; then
        echo -e "${RED}Usage: $0 interactive <idea_id> [--provider claude] [--engagement balanced] [--cli] [--port N] [--no-browser]${NC}"
        exit 1
    fi

    # The manager runs on the HOST, not inside Docker
    # It needs Python available on the host
    if ! command -v python3 &> /dev/null && ! command -v python &> /dev/null; then
        echo -e "${RED}Python 3 is required on the host for interactive mode.${NC}"
        echo "Install Python 3.10+ and try again."
        exit 1
    fi

    local python_cmd="python3"
    if ! command -v python3 &> /dev/null; then
        python_cmd="python"
    fi

    echo -e "${BLUE}Starting NeuriCo Interactive Mode...${NC}"
    echo ""

    # Pass all arguments to the manager
    # The manager will handle idea loading, Docker invocations, and user interaction
    NEURICO_PROJECT_ROOT="$PROJECT_ROOT" \
    NEURICO_WORKSPACE_DIR="$(get_workspace_dir)" \
        $python_cmd "$PROJECT_ROOT/src/interactive/manager.py" "$@"
}

# -----------------------------------------------------------------------------
# Resolve the host/container port used by the standalone HITL web command.
# -----------------------------------------------------------------------------
hitl_direct_web_port_from_args() {
    local port="7890"

    while [ "$#" -gt 0 ]; do
        case "$1" in
            --port)
                if [ "$#" -lt 2 ]; then
                    echo -e "${RED}--port requires a port number.${NC}" >&2
                    return 1
                fi
                port="$2"
                shift 2
                ;;
            --port=*)
                port="${1#*=}"
                shift
                ;;
            *)
                shift
                ;;
        esac
    done

    if ! [[ "$port" =~ ^[0-9]+$ ]] || [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
        echo -e "${RED}--port must be between 1 and 65535.${NC}" >&2
        return 1
    fi
    printf '%s\n' "$port"
}

# -----------------------------------------------------------------------------
# Launch a standalone HITL interface inside the NeuriCo container.
# -----------------------------------------------------------------------------
hitl_launch_status_for_request() {
    local workspace_dir="$1"
    local request_id="$2"
    local matches=()
    local candidate

    while IFS= read -r -d '' candidate; do
        if grep -Fq "\"request_id\": \"$request_id\"" "$candidate" 2>/dev/null; then
            matches+=("$candidate")
        fi
    done < <(find "$workspace_dir" -type f -path '*/.neurico/hitl/launch.json' -print0 2>/dev/null)

    if [ "${#matches[@]}" -eq 1 ]; then
        printf '%s\n' "${matches[0]}"
        return 0
    fi
    return 1
}

hitl_mark_launch_failed() {
    local workspace_dir="$1"
    local request_id="$2"
    local reason="$3"
    local message

    case "$reason" in
        idea_missing)
            message="The selected idea is no longer available on the Docker host."
            ;;
        resource_manifest_invalid)
            message="The selected idea has an invalid local-resource mount manifest."
            ;;
        resource_missing)
            message="A declared local resource is unavailable on the Docker host. Check the terminal and idea definition, then try again."
            ;;
        docker_start_failed)
            message="Docker could not start the research container. Check the terminal, then try again."
            ;;
        *)
            message="The research container exited before the run could start. Check the terminal, then try again."
            ;;
    esac

    local status_path
    if ! status_path=$(hitl_launch_status_for_request "$workspace_dir" "$request_id"); then
        echo -e "${YELLOW}[WARN]${NC} Could not locate launch status for request $request_id" >&2
        return 1
    fi

    local failed_at
    failed_at=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
    local temporary_path="${status_path}.tmp.$$.${RANDOM}"
    if ! printf '{\n  "status": "failed",\n  "request_id": "%s",\n  "failed_at": "%s",\n  "updated_at": "%s",\n  "message": "%s"\n}\n' \
        "$request_id" "$failed_at" "$failed_at" "$message" > "$temporary_path"; then
        return 1
    fi
    mv "$temporary_path" "$status_path"
}

hitl_reject_launch_request() {
    local claimed_path="$1"
    local workspace_dir="$2"
    local request_id="$3"
    local reason="$4"

    hitl_mark_launch_failed "$workspace_dir" "$request_id" "$reason" || true
    mv "$claimed_path" "${claimed_path}.failed" 2>/dev/null || true
}

hitl_idea_exists_on_host() {
    local idea_id="$1"
    local state
    for state in submitted in_progress completed; do
        if [ -f "$PROJECT_ROOT/ideas/$state/${idea_id}.yaml" ]; then
            return 0
        fi
    done
    return 1
}

hitl_launch_handoff_watcher() {
    local workspace_dir="$1"
    local gpu_flags="$2"
    local user_flags="$3"
    local credential_mounts="$4"
    local requests_dir="$workspace_dir/.neurico/hitl-launch-requests"
    mkdir -p "$requests_dir"
    shopt -s nullglob

    while true; do
        local request_path
        for request_path in "$requests_dir"/request.*.json; do
            local request_name="${request_path##*/}"
            if [[ ! "$request_name" =~ ^request\.(.+)\.([0-9a-f]{32})\.json$ ]]; then
                continue
            fi
            local idea_id="${BASH_REMATCH[1]}"
            local request_id="${BASH_REMATCH[2]}"
            if [[ ! "$idea_id" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
                continue
            fi
            local claimed_path="${request_path}.claimed"
            if ! mv "$request_path" "$claimed_path" 2>/dev/null; then
                continue
            fi

            if ! hitl_idea_exists_on_host "$idea_id"; then
                echo -e "${RED}[ERROR]${NC} HITL launch references an unavailable idea: $idea_id" >&2
                hitl_reject_launch_request \
                    "$claimed_path" "$workspace_dir" "$request_id" idea_missing
                continue
            fi

            local runner_args=( run -d --rm --name "neurico-hitl-run-${request_id:0:12}" )
            local runner_helpers=()
            eval "runner_helpers=( $gpu_flags $user_flags $credential_mounts )"
            runner_args+=(
                "${runner_helpers[@]}"
                --env-file "$PROJECT_ROOT/.env"
                -e NEURICO_WORKSPACE=/workspaces
                -v "$workspace_dir:/workspaces"
                -v "$PROJECT_ROOT/ideas:/app/ideas"
                -v "$PROJECT_ROOT/logs:/app/logs"
                -v "$PROJECT_ROOT/config:/app/config:ro"
                -v "$PROJECT_ROOT/templates:/app/templates:ro"
            )

            local mounts_file="$PROJECT_ROOT/ideas/mounts/${idea_id}.txt"
            local mount_error=""
            if [ -e "$mounts_file" ] && { [ ! -f "$mounts_file" ] || [ -L "$mounts_file" ]; }; then
                mount_error="manifest"
            elif [ -f "$mounts_file" ]; then
                while IFS= read -r host_path; do
                    [ -z "$host_path" ] && continue
                    if [[ "$host_path" != /* ]]; then
                        echo -e "${RED}[ERROR]${NC} Local resource path is not absolute: $host_path" >&2
                        mount_error="manifest"
                        break
                    fi
                    if [ ! -e "$host_path" ]; then
                        echo -e "${RED}[ERROR]${NC} Declared local resource is unavailable: $host_path" >&2
                        mount_error="missing"
                        break
                    fi
                    runner_args+=( -v "$host_path:$host_path:ro" )
                done < "$mounts_file"
            fi

            if [ "$mount_error" = "manifest" ]; then
                hitl_reject_launch_request \
                    "$claimed_path" "$workspace_dir" "$request_id" resource_manifest_invalid
                continue
            elif [ "$mount_error" = "missing" ]; then
                hitl_reject_launch_request \
                    "$claimed_path" "$workspace_dir" "$request_id" resource_missing
                continue
            fi

            runner_args+=(
                -w /app
                "$IMAGE_NAME"
                python /app/src/cli/hitl_run_worker.py
                --request "/workspaces/.neurico/hitl-launch-requests/${request_name}.claimed"
            )
            local container_id
            if ! container_id=$(docker "${runner_args[@]}"); then
                echo -e "${RED}[ERROR]${NC} Docker could not start HITL run $request_id" >&2
                hitl_reject_launch_request \
                    "$claimed_path" "$workspace_dir" "$request_id" docker_start_failed
                continue
            fi

            # `docker run -d` can succeed even when the container exits during
            # entrypoint startup. Give the worker a moment to persist `running`;
            # if the container has already disappeared and the request is still
            # `starting`, surface the failure instead of leaving the portal stuck.
            sleep 0.5
            if ! docker inspect "$container_id" >/dev/null 2>&1; then
                local status_path=""
                status_path=$(hitl_launch_status_for_request "$workspace_dir" "$request_id") || true
                if [ -n "$status_path" ] && grep -Fq '"status": "starting"' "$status_path"; then
                    hitl_reject_launch_request \
                        "$claimed_path" "$workspace_dir" "$request_id" run_container_exited
                fi
            fi
        done
        sleep 0.25
    done
}

cmd_hitl_container() {
    local interface="$1"
    shift
    local idea_id=""
    if [ -n "$1" ] && [[ "$1" != --* ]]; then
        idea_id="$1"
    fi

    ensure_directories
    check_env_file
    warn_if_outdated

    local gpu_flags=$(get_gpu_flags)
    local user_flags=$(get_user_flags)
    local credential_mounts=$(get_cli_credential_mounts)
    local workspace_dir=$(get_workspace_dir)
    local tty_flag=$(get_tty_flag)

    local docker_args=( run $tty_flag --rm )
    local helper_args=()
    eval "helper_args=( $gpu_flags $user_flags $credential_mounts )"
    docker_args+=(
        "${helper_args[@]}"
        --env-file "$PROJECT_ROOT/.env"
        -e NEURICO_WORKSPACE=/workspaces
        -e NEURICO_HITL_DOCKER_HANDOFF=1
        -v "$workspace_dir:/workspaces"
        -v "$PROJECT_ROOT/ideas:/app/ideas"
        -v "$PROJECT_ROOT/logs:/app/logs"
        -v "$PROJECT_ROOT/config:/app/config:ro"
        -v "$PROJECT_ROOT/templates:/app/templates:ro"
    )

    if [ "$interface" = "web" ]; then
        local port
        port=$(hitl_direct_web_port_from_args "$@") || exit 1
        docker_args+=(
            -p "127.0.0.1:${port}:${port}"
            -e NEURICO_HITL_WEB_HOST=0.0.0.0
            -e NEURICO_HITL_WEB_CONTAINER_MODE=1
            -e "NEURICO_HITL_BROWSER_URL=http://localhost:${port}"
        )
    elif [ "$interface" != "cli" ]; then
        echo -e "${RED}Unknown HITL interface: $interface${NC}" >&2
        exit 1
    fi

    # Match `run`: make declared host-local resources available at their
    # identical paths inside the container without re-parsing path data.
    local mounts_file=""
    if [ -n "$idea_id" ]; then
        mounts_file="$PROJECT_ROOT/ideas/mounts/${idea_id}.txt"
    fi
    if [ -n "$mounts_file" ] && [ -f "$mounts_file" ]; then
        while IFS= read -r host_path; do
            [ -z "$host_path" ] && continue
            if [ -e "$host_path" ]; then
                docker_args+=( -v "$host_path:$host_path:ro" )
                echo -e "${BLUE}Mounting local resource:${NC} $host_path"
            else
                echo -e "${YELLOW}[SKIP]${NC} declared local path not found on this machine: $host_path"
            fi
        done < "$mounts_file"
    fi

    echo -e "${BLUE}Starting HITL ${interface} interface in Docker...${NC}"
    echo -e "${BLUE}Workspace:${NC} $workspace_dir -> /workspaces"

    local script="/app/src/cli/hitl_${interface}.py"
    docker_args+=( -w /app "$IMAGE_NAME" python "$script" "$@" )
    hitl_launch_handoff_watcher \
        "$workspace_dir" "$gpu_flags" "$user_flags" "$credential_mounts" &
    local handoff_watcher_pid=$!
    local interface_status=0
    docker "${docker_args[@]}" || interface_status=$?
    sleep 0.3
    kill "$handoff_watcher_pid" 2>/dev/null || true
    wait "$handoff_watcher_pid" 2>/dev/null || true
    return "$interface_status"
}

# -----------------------------------------------------------------------------
# HITL workspace page: launch the containerized manager for an existing idea.
# -----------------------------------------------------------------------------
cmd_hitl_web() {
    cmd_hitl_container web "$@"
}

# -----------------------------------------------------------------------------
# HITL terminal client: conversation, human requests, and run initiation.
# -----------------------------------------------------------------------------
cmd_hitl_cli() {
    if [ -z "$1" ]; then
        echo -e "${RED}Usage: $0 hitl-cli <idea_id>${NC}"
        exit 1
    fi

    cmd_hitl_container cli "$@"
}

# -----------------------------------------------------------------------------
# HITL run control: request cooperative cancellation without an interface.
# -----------------------------------------------------------------------------
cmd_hitl_stop() {
    if [ -z "$1" ]; then
        echo -e "${RED}Usage: $0 hitl-stop <idea_id> [--yes]${NC}"
        exit 1
    fi

    ensure_directories
    local workspace_dir
    workspace_dir=$(get_workspace_dir)
    docker run --rm -i \
        -e NEURICO_WORKSPACE=/workspaces \
        -v "$workspace_dir:/workspaces" \
        -v "$PROJECT_ROOT/ideas:/app/ideas" \
        -v "$PROJECT_ROOT/config:/app/config:ro" \
        -w /app \
        "$IMAGE_NAME" \
        python /app/src/cli/hitl_stop.py "$@"
}

# -----------------------------------------------------------------------------
# Upload a finished workspace's own data to a Hugging Face dataset repository
# -----------------------------------------------------------------------------
# Translate a host workspace path into the container. Paths under the
# configured workspace directory map to /workspaces/...; any other directory
# is mounted read-only at its identical path. Idea ids pass through unchanged.
hf_upload_container_target() {
    local target="$1"
    local workspace_dir="$2"
    if [ ! -d "$target" ]; then
        printf '%s\n' "$target"
        return 0
    fi
    local abs
    abs=$(cd "$target" && pwd)
    case "$abs" in
        "$workspace_dir") printf '%s\n' "/workspaces" ;;
        "$workspace_dir"/*) printf '%s\n' "/workspaces/${abs#"$workspace_dir"/}" ;;
        *) printf '%s\n' "$abs" ;;
    esac
}

cmd_hf_upload() {
    if [ -z "$1" ]; then
        echo -e "${RED}Usage: $0 hf-upload <idea_id|workspace_path> [--hf-org ORG] [--hf-collection NAME] [--private|--public] [--dry-run]${NC}"
        exit 1
    fi

    ensure_directories
    check_env_file

    local workspace_dir
    workspace_dir=$(get_workspace_dir)
    local user_flags=$(get_user_flags)
    local tty_flag=$(get_tty_flag)
    local target="$1"
    shift
    local container_target
    container_target=$(hf_upload_container_target "$target" "$workspace_dir")

    local docker_args=( run $tty_flag --rm )
    local helper_args=()
    eval "helper_args=( $user_flags )"
    docker_args+=(
        "${helper_args[@]}"
        --env-file "$PROJECT_ROOT/.env"
        -e NEURICO_WORKSPACE=/workspaces
        -v "$workspace_dir:/workspaces"
        -v "$PROJECT_ROOT/ideas:/app/ideas"
        -v "$PROJECT_ROOT/config:/app/config:ro"
    )
    if [ -d "$target" ] && [ "${container_target#/workspaces}" = "$container_target" ]; then
        docker_args+=( -v "$container_target:$container_target:ro" )
    fi
    docker_args+=( -w /app "$IMAGE_NAME" python /app/src/cli/hf_upload.py "$container_target" "$@" )
    docker "${docker_args[@]}"
}

cmd_help() {
    show_banner
    show_status

    echo "Usage: $0 <command> [arguments]"
    echo ""
    echo "Commands:"
    echo "  setup                     Interactive setup wizard (start here!)"
    echo "  setup --quick             Quick setup (skip GitHub & API keys, just log in)"
    echo "  config                    Configure API keys and settings"
    echo "  update                    Pull the latest Docker image from registry"
    echo "  build                     Build the container image locally"
    echo "  login [provider]          Login to CLI tools (claude/codex/agy)"
    echo "  shell                     Start an interactive shell"
    echo "  fetch <url> [--submit]    Fetch idea from IdeaHub"
    echo "  submit-local <idea.md> [--submit]  Convert a local idea file (markdown/text)"
    echo "  submit <idea.yaml>        Submit a research idea"
    echo "  run <id> [options]        Run research exploration"
    echo "  baseline <idea.yaml>      Run a zero-shot baseline (single agent session)"
    echo "  hitl-web [id]             Open the containerized HITL idea portal"
    echo "  hitl-cli <id>             Open the containerized HITL terminal client"
    echo "  hitl-stop <id> [--yes]    Stop HITL research and preserve saved progress"
    echo "  hf-upload <id|path>       Upload a finished run's data to Hugging Face"
    echo "  update-tools              Update Claude/Codex/agy to latest versions"
    echo "  bump-version <version>    Bump version across all files (e.g., 0.3.0)"
    echo "  up                        Start container in background (compose)"
    echo "  down                      Stop background container (compose)"
    echo "  logs                      View container logs (compose)"
    echo "  help                      Show this help message"
    echo ""
    echo "First-time setup:"
    echo "  $0 setup                  # Interactive wizard (choose quick or full)"
    echo "  $0 setup --quick          # Quick setup (recommended for most users)"
    echo ""
    echo "Daily usage:"
    echo "  $0 fetch https://ideahub.example.com/idea/123 --submit --no-github"
    echo "  $0 submit-local my_idea.md --submit --no-github"
    echo "  $0 run my-idea-id --provider claude --full-permissions"
    echo "  $0 run my-idea-id --provider claude --autoresearch --autoresearch-iterations 3"
    echo "  $0 hitl-web my-idea-id"
    echo "  $0 hitl-cli my-idea-id"
    echo "  $0 hitl-stop my-idea-id"
    echo ""
}

# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------

# Keep the helpers sourceable for focused launch-adapter verification without
# dispatching a user command. Normal `./neurico` execution is unchanged.
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
    return 0
fi

# Parse command
ACTION="${1:-help}"
shift 2>/dev/null || true

# Check Docker is available (skip for commands that don't need it)
if [ "$ACTION" != "config" ] && [ "$ACTION" != "help" ] && [ "$ACTION" != "--help" ] && [ "$ACTION" != "-h" ]; then
    check_docker
fi

case "$ACTION" in
    setup)
        cmd_setup "$@"
        ;;
    config)
        cmd_config
        ;;
    update)
        cmd_update
        ;;
    build)
        cmd_build
        ;;
    login)
        cmd_login "$@"
        ;;
    shell)
        cmd_shell
        ;;
    fetch)
        cmd_fetch "$@"
        ;;
    submit-local)
        cmd_submit_local "$@"
        ;;
    submit)
        cmd_submit "$@"
        ;;
    run)
        cmd_run "$@"
        ;;
    baseline)
        cmd_baseline "$@"
        ;;
    _run-agent)
        cmd__run_agent "$@"
        ;;
    interactive)
        cmd_interactive "$@"
        ;;
    hitl-web)
        cmd_hitl_web "$@"
        ;;
    hitl-cli)
        cmd_hitl_cli "$@"
        ;;
    hf-upload)
        cmd_hf_upload "$@"
        ;;
    hitl-stop)
        cmd_hitl_stop "$@"
        ;;
    update-tools)
        cmd_update_tools
        ;;
    bump-version)
        cmd_bump_version "$@"
        ;;
    up)
        cmd_up
        ;;
    down)
        cmd_down
        ;;
    logs)
        cmd_logs
        ;;
    help|--help|-h)
        cmd_help
        ;;
    *)
        echo -e "${RED}Unknown command: $ACTION${NC}"
        cmd_help
        exit 1
        ;;
esac
