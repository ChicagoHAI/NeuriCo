"""Offline process cleanup checks for native Antigravity manager turns."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core import agent_runner
from interactive.llm_backend import LLMBackend, McpReadinessTimeout


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
@pytest.mark.parametrize("stop", ["timeout", "discovery", "cancel"])
def test_manager_stops_lingering_child(tmp_path, monkeypatch, stop):
    # The parent exits on TERM. Its child ignores TERM and tries to write
    # after control has returned to the caller.
    child = f"""
from pathlib import Path
import signal, time
root = Path({str(tmp_path)!r})
signal.signal(signal.SIGTERM, signal.SIG_IGN)
(root / 'ready').touch()
for _ in range(1000):
    if (root / 'returned').exists():
        (root / 'late-write').touch()
        break
    time.sleep(0.01)
"""
    cli = tmp_path / "agy"
    cli.write_text(
        f"#!{sys.executable}\n"
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "time.sleep(10)\n"
    )
    cli.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    cleanup = Mock(wraps=agent_runner.finish_cli_process)
    monkeypatch.setattr(agent_runner, "finish_cli_process", cleanup)
    backend = LLMBackend("agy_cli")
    messages = [{"role": "user", "content": "hello"}]
    if stop == "cancel":
        with ThreadPoolExecutor(max_workers=1) as pool:
            turn = pool.submit(backend.send, messages, timeout_seconds=5)
            deadline = time.monotonic() + 3
            while not (tmp_path / "ready").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            backend.cancel_active()
            with pytest.raises(RuntimeError, match="Antigravity manager exited"):
                turn.result(timeout=5)
    elif stop == "discovery":
        config = tmp_path / "config.json"
        config.write_text(json.dumps({"mcpServers": {"test": {"env": {}}}}))
        with pytest.raises(McpReadinessTimeout):
            backend.send(
                messages, timeout_seconds=5, mcp_config_path=str(config),
                allowed_mcp_tools=["mcp__test__read_workspace_file"],
                mcp_startup_timeout_seconds=1,
            )
    else:
        with pytest.raises(TimeoutError, match="manager turn timed out"):
            backend.send(messages, timeout_seconds=1)

    cleanup.assert_called_once()
    assert backend._active_process is None
    assert (tmp_path / "ready").exists()
    (tmp_path / "returned").touch()
    time.sleep(0.3)
    assert not (tmp_path / "late-write").exists()


def test_manager_cleans_up_on_unexpected_io_error():
    backend = LLMBackend("agy_cli")
    with patch("interactive.llm_backend.subprocess.Popen") as launch, \
            patch.object(agent_runner, "finish_cli_process") as cleanup:
        process = launch.return_value
        process.poll.return_value = None
        process.communicate.side_effect = OSError("broken pipe")
        with pytest.raises(OSError, match="broken pipe"):
            backend.send([{"role": "user", "content": "hello"}])
        cleanup.assert_called_once_with(process, terminate=True)
        assert backend._active_process is None
