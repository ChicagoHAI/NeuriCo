"""agy (Antigravity CLI) command construction and stdin prompt encoding."""

import json
import shlex
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.agent_cli import (  # noqa: E402
    build_agent_command,
    command_uses_agy,
    encode_agent_prompt,
    provider_skill_root,
)


def test_agy_command_reads_stream_json_from_stdin(monkeypatch):
    monkeypatch.delenv("NEURICO_AGENT_MODEL", raising=False)
    argv = shlex.split(build_agent_command("agy", full_permissions=True))
    assert argv[0] == "agy"
    # agy's -p flag consumes the next token as the prompt, so it must not be used.
    assert "-p" not in argv and "--print" not in argv
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert argv.count("--output-format") == 1
    assert "--dangerously-skip-permissions" in argv


def test_agy_model_override(monkeypatch):
    monkeypatch.setenv("NEURICO_AGENT_MODEL", "gemini-4-neon-xhigh")
    argv = shlex.split(build_agent_command("agy", full_permissions=False))
    assert argv[argv.index("--model") + 1] == "gemini-4-neon-xhigh"
    assert "--dangerously-skip-permissions" not in argv


def test_agy_prompt_is_one_stream_json_user_message():
    prompt = 'line one\nline "two"\n'
    payload = encode_agent_prompt("agy --input-format stream-json", prompt)
    assert payload.endswith("\n") and payload.count("\n") == 1
    message = json.loads(payload)
    assert message == {
        "event": "user",
        "message": {"role": "user", "content": prompt},
    }


def test_other_providers_receive_raw_prompt():
    for command in ("claude -p --verbose", ["codex", "exec", "--json"]):
        assert not command_uses_agy(command)
        assert encode_agent_prompt(command, "hello") == "hello"
    assert command_uses_agy(["/usr/local/bin/agy", "--output-format", "stream-json"])


def test_agy_skills_live_under_dot_agents():
    assert provider_skill_root("agy") == ".agents/skills"


def test_agy_rejects_scribe():
    with pytest.raises(ValueError, match="--use-scribe does not support --provider agy"):
        build_agent_command("agy", full_permissions=True, use_scribe=True)
    assert build_agent_command("claude", full_permissions=False, use_scribe=True).startswith("scribe claude")
