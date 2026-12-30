"""Provider-specific CLI construction shared by NeuriCo agent launchers."""

from __future__ import annotations

import json
import os
import re
import shlex
from typing import Mapping, Optional

from core.security import remove_github_credentials


CLI_COMMANDS = {
    "claude": "claude -p",
    "codex": "codex exec",
    # Antigravity CLI (Google). Its -p flag only accepts the prompt as an argument,
    # so NeuriCo feeds the prompt through stdin as one stream-json user message
    # (see encode_agent_prompt). stream-json input requires stream-json output, so
    # the output format is part of the base command rather than a transcript flag.
    "agy": "agy --no-server --input-format stream-json --output-format stream-json",
}

TRANSCRIPT_FLAGS = {
    "claude": "--verbose --output-format stream-json",
    "codex": "--json",
    "agy": "",
}

# Optional model override. The provider CLI's own default applies when unset.
MODEL_ENV_VAR = "NEURICO_AGENT_MODEL"

MODEL_FLAGS = {
    "claude": "--model",
    "codex": "--model",
    "agy": "--model",
}

PROVIDER_WORKSPACE_ROOTS = {
    "claude": ".claude",
    "codex": ".codex",
    # agy discovers workspace skills under .agents/skills/.
    "agy": ".agents",
}


def resolve_agent_model(model: Optional[str] = None) -> Optional[str]:
    """Return the explicit model, else the run-wide override, else None."""
    selected = (model or os.environ.get(MODEL_ENV_VAR) or "").strip()
    return selected or None


def agent_model_flag(provider: str, model: Optional[str] = None) -> str:
    """Return the provider's model-selection flag, or "" for the CLI default."""
    selected = resolve_agent_model(model)
    flag = MODEL_FLAGS.get(provider)
    if not selected or not flag:
        return ""
    return f"{flag} {shlex.quote(selected)}"


def model_slug(provider: str, model: Optional[str]) -> str:
    """Return a repository-name-safe model label without a repeated provider prefix."""
    slug = re.sub(r"[^a-z0-9]+", "-", (model or "").lower()).strip("-")
    prefix = f"{provider}-"
    if slug.startswith(prefix):
        slug = slug[len(prefix):]
    return slug


# scribe launches the provider CLI itself. NeuriCo talks to agy only through
# stream-json on stdin/stdout, and `scribe agy` is not known to pass agy's
# --input-format/--output-format stream-json flags, so the combination is
# rejected before any work starts.
SCRIBE_UNSUPPORTED_PROVIDERS = frozenset({"agy"})


def check_scribe_provider(provider: str, use_scribe: bool) -> None:
    """Raise ValueError when ``--use-scribe`` cannot drive ``provider``."""
    if use_scribe and provider in SCRIBE_UNSUPPORTED_PROVIDERS:
        raise ValueError(
            f"--use-scribe does not support --provider {provider}. NeuriCo sends "
            f"{provider} its prompt as stream-json on stdin, and scribe does not "
            f"launch {provider} in stream-json mode. Run without --use-scribe, "
            "or use --provider claude or codex with scribe."
        )


def build_agent_command(
    provider: str,
    *,
    full_permissions: bool,
    use_scribe: bool = False,
    transcript_flags: Optional[Mapping[str, str]] = None,
    model: Optional[str] = None,
) -> str:
    """Build a provider command while leaving launch/completion policy to callers."""
    if provider not in CLI_COMMANDS:
        raise ValueError(
            f"Unsupported provider: {provider}. Choose from: {list(CLI_COMMANDS.keys())}"
        )
    check_scribe_provider(provider, use_scribe)
    command = f"scribe {provider}" if use_scribe else CLI_COMMANDS[provider]
    if full_permissions:
        if provider == "codex":
            command += " --yolo"
        elif provider == "claude":
            command += " --dangerously-skip-permissions"
        elif provider == "agy":
            command += " --dangerously-skip-permissions"
    model_flag = agent_model_flag(provider, model)
    if model_flag:
        command += f" {model_flag}"
    active_transcript_flags = TRANSCRIPT_FLAGS if transcript_flags is None else transcript_flags
    transcript_flag = active_transcript_flags.get(provider, "")
    if transcript_flag:
        command += f" {transcript_flag}"
    return command


def build_agent_environment(
    provider: str,
    env_extra: Optional[Mapping[str, object]] = None,
) -> dict[str, str]:
    """Return the standard provider environment plus caller-owned overrides."""
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    if env_extra:
        env.update({str(key): str(value) for key, value in env_extra.items()})
    remove_github_credentials(env)
    return env


def provider_workspace_root(provider: str) -> str:
    """Return the provider's workspace-local configuration directory."""
    return PROVIDER_WORKSPACE_ROOTS.get(provider, f".{provider}")


def provider_skill_root(provider: str) -> str:
    """Return the provider's workspace-local skills directory."""
    return f"{provider_workspace_root(provider)}/skills"


def encode_agent_prompt(provider: Optional[str], prompt: str) -> str:
    """Send one user event to agy. Other providers and local scripts use raw stdin."""
    if provider != "agy":
        return prompt
    message = {"event": "user", "message": {"role": "user", "content": prompt}}
    return json.dumps(message, ensure_ascii=False) + "\n"


class AgyPermissionDeniedError(ValueError):
    """Raised when headless agy terminates with empty SUCCESS after auto-denying a tool."""


_AGY_HEADLESS_PERMISSION_DENIAL_RE = re.compile(
    r"^agy:\s+no output produced\s+(?:—|--|-)\s+"
    r"a tool required the\s+\"([A-Za-z0-9_.:/-]+)\"\s+permission\s+"
    r"that headless mode cannot prompt for,\s+so it was auto-denied(?:\.(?:\s+.*)?|$)",
    re.IGNORECASE,
)


class AgyTurn:
    """Parse one headless turn incrementally, retaining only the terminal event."""

    def __init__(self) -> None:
        self.count = 0
        self.result = None
        self.permission_denied = False
        self.terminal_permission_denial: Optional[str] = None

    def feed(self, line: str) -> None:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            # Worker logs may also contain stderr diagnostics from the agy CLI.
            stripped = line.strip()
            match = _AGY_HEADLESS_PERMISSION_DENIAL_RE.match(stripped)
            if match:
                self.permission_denied = True
                self.terminal_permission_denial = match.group(1)
            elif "permission denied" in stripped.lower() or "requires approval" in stripped.lower():
                self.permission_denied = True
            return
        if not isinstance(event, dict):
            return
        if event.get("event") == "result":
            self.count += 1
            self.result = event.get("result")

    def response(self, *, require_text: bool = False) -> str:
        if not self.count:
            raise ValueError("agy output has no final result event")
        if self.count != 1 or not isinstance(self.result, dict):
            raise ValueError("agy expected exactly one valid final result")
        if self.result.get("status") != "SUCCESS":
            raise ValueError("agy result status was missing or unsuccessful")
        text = self.result.get("response", "")
        if not isinstance(text, str):
            raise ValueError("agy result event has an invalid or empty response")
        if not text.strip():
            if self.terminal_permission_denial is not None:
                raise AgyPermissionDeniedError(
                    "agy headless turn produced no output: a tool required the "
                    f'"{self.terminal_permission_denial}" permission that headless '
                    "mode cannot prompt for, so it was auto-denied"
                )
            if require_text:
                raise ValueError("agy result event has an invalid or empty response")
        return text


def agy_final_response(stream: str, *, require_text: bool = False) -> str:
    turn = AgyTurn()
    for line in stream.splitlines():
        turn.feed(line)
    return turn.response(require_text=require_text)


def append_prompt_block(prompt: str, block: str) -> str:
    """Append one optional prompt block with stable blank-line separation."""
    if not block.strip():
        return prompt
    return f"{prompt.rstrip()}\n\n{block.strip()}\n"


def managed_experiment_prompt(prompt: str, *, provider: str, full_permissions: bool) -> str:
    """Add launch-time guidance without changing the stored continuation."""
    if provider != "agy" or full_permissions or not prompt.strip():
        return prompt
    return append_prompt_block(
        prompt,
        "Headless agy cannot request interactive approval. Leave Git writes "
        "to NeuriCo. Do not run `git add`, `git commit`, or `git push`. "
        "When the current phase permits edits, save progress directly in "
        "the files it authorizes.",
    )
