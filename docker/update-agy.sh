#!/bin/bash
# =============================================================================
# Update the Antigravity CLI (agy) without losing the working binary.
#
# Sourced by docker/entrypoint.sh (NEURICO_UPDATE_TOOLS=1) and streamed into
# the container by `./neurico update-tools`. Defines neurico_update_agy, which
# installs the latest agy into a scratch directory, checks that the new binary
# runs, and only then renames it over the installed one. On any failure the
# existing agy stays in place and the function returns nonzero.
# =============================================================================

neurico_update_agy() {
    local target_dir="${1:-/usr/local/bin}"
    local installer_url="${NEURICO_AGY_INSTALLER_URL:-https://antigravity.google/cli/install.sh}"
    local scratch
    scratch="$(mktemp -d "${TMPDIR:-/tmp}/neurico-agy-update.XXXXXX")" || return 1

    # The installer refuses to overwrite an existing agy, stages downloads under
    # $HOME, and appends its --dir to shell profiles. Point it at an empty
    # directory with a throwaway HOME so none of that touches the live install.
    local new_bin="$scratch/bin/agy"
    local status=0
    if ! curl -fsSL "$installer_url" \
            | HOME="$scratch/home" bash -s -- --dir "$scratch/bin"; then
        echo "agy update: installer failed" >&2
        status=1
    elif [ ! -x "$new_bin" ]; then
        echo "agy update: installer did not produce an executable agy" >&2
        status=1
    elif ! HOME="$scratch/home" "$new_bin" --version >/dev/null 2>&1; then
        echo "agy update: downloaded agy does not run (agy --version failed)" >&2
        status=1
    fi

    if [ "$status" -eq 0 ]; then
        # Copy next to the target first so the final mv is a same-filesystem
        # rename, which replaces the old binary atomically.
        local staged="$target_dir/.agy.new.$$"
        if cp "$new_bin" "$staged" && chmod 0755 "$staged" && mv -f "$staged" "$target_dir/agy"; then
            :
        else
            rm -f "$staged"
            echo "agy update: could not install the new binary into $target_dir" >&2
            status=1
        fi
    fi

    rm -rf "$scratch"
    if [ "$status" -ne 0 ] && [ -x "$target_dir/agy" ]; then
        echo "agy update: keeping existing $("$target_dir/agy" --version 2>/dev/null || echo agy)" >&2
    fi
    return "$status"
}
