"""Antigravity protocol and managed decision tests. Live test requires NEURICO_TEST_LIVE_AGY=1."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core import hitl_manager_mcp as adapter
from core.hitl_lock import resolve_hitl_manager_provider, select_hitl_manager_provider
from core.hitl_manager_react import HitlManager
from interactive.llm_backend import LLMBackend, McpInitializationError, McpReadinessTimeout


class AntigravityTests(unittest.TestCase):
    def test_decision_and_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            select_hitl_manager_provider(root, "agy")

            def reopen():
                provider = resolve_hitl_manager_provider(root)
                return HitlManager({"manager": {"hitl_manager_provider": provider}}, work_dir=root)

            manager = reopen()
            self.assertEqual(manager.backend.backend, "agy_cli")
            command = {"kind": "raised_idea", "request_key": "experiment-1",
                       "pipeline_stage": "experiment_runner", "hitl_mode": "auto"}

            def transport(path, data):
                if path == "/mcp/tools":
                    return {"tools": manager._mcp_tools()}
                text, error = manager._execute_mcp_tool(data["name"], data["arguments"])
                return {"content": text, "is_error": error}

            def decide(prompt, **kwargs):
                name = "finalize_worker_request"
                with patch.object(adapter, "_runtime_request", transport), patch.dict(os.environ, {
                    "NEURICO_MCP_READY": str(root / "ready"),
                    "NEURICO_MCP_TOOLS": json.dumps([name]),
                }):
                    tools = adapter._handle({"id": 1, "method": "tools/list"})
                    self.assertEqual([t["name"] for t in tools["result"]["tools"]], [name])
                    denied = adapter._handle({"id": 3, "method": "tools/call", "params": {
                        "name": "read_workspace_file", "arguments": {},
                    }})
                    self.assertEqual(denied["error"]["code"], -32602)
                    result = adapter._handle({"id": 2, "method": "tools/call", "params": {
                        "name": name, "arguments": {"result": {"decision": "continue"}},
                    }})
                    self.assertFalse(result["result"]["isError"], result)

            with patch.object(manager, "notify_runtime", decide):
                result = manager.request_worker_resolution(command=command, prompt="Continue?")
            self.assertEqual(result, {"decision": "continue"})
            resumed = reopen()
            self.assertEqual(resumed.provider, "agy")
            self.assertEqual(resumed.request_worker_resolution(command=command, prompt="Retry"), result)
            self.assertNotIn("finalize_worker_request", [t["name"] for t in resumed._mcp_tools()])

    def test_cli_transport(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            executable = root / "agy"
            executable.write_text(f"#!{sys.executable}\n" + r'''
import json, os, sys
from pathlib import Path
assert "--dangerously-skip-permissions" not in sys.argv
assert "--no-server" in sys.argv
assert "--continue" not in sys.argv and "GH_TOKEN" not in os.environ
settings = json.loads(sys.argv[sys.argv.index("--settings")+1])
assert settings["permissions"]["allow"] == ["mcp(test/read_workspace_file)"]
assert "command(*)" in settings["permissions"]["deny"]
assert "hello" in json.loads(sys.stdin.read())["message"]["content"]
config = json.loads(Path(".agents/mcp_config.json").read_text())
if os.environ.get("SIMULATE_DISCOVERY") == "quota":
    sys.exit("Individual quota reached. Resets in 166h. private diagnostic")
if os.environ.get("SIMULATE_DISCOVERY") == "stall":
    import time
    time.sleep(10)
if os.environ.get("SIMULATE_DISCOVERY"):
    Path(config["mcpServers"]["test"]["env"]["NEURICO_MCP_READY"]).touch()
print(json.dumps({"event":"result","result":{"status":"SUCCESS","response":"<tool_call>"}}))
''')
            executable.chmod(0o700)
            config = root / "config"
            config.write_text(json.dumps({"mcpServers": {"test": {"env": {}}}}))
            backend = LLMBackend("agy_cli")

            def invoke(startup=5):
                return backend.send([{"role": "user", "content": "hello"}],
                                    mcp_config_path=str(config), timeout_seconds=10,
                                    mcp_startup_timeout_seconds=startup,
                                    allowed_mcp_tools=["mcp__test__read_workspace_file"])

            with patch.dict(os.environ, PATH=directory + os.pathsep + os.environ["PATH"],
                            GH_TOKEN="dummy", SIMULATE_DISCOVERY=""):
                with self.assertRaises(McpInitializationError):
                    invoke()
                os.environ["SIMULATE_DISCOVERY"] = "quota"
                from interactive.llm_backend import ProviderQuotaExhausted

                with self.assertRaisesRegex(ProviderQuotaExhausted, "agy usage") as error:
                    invoke()
                self.assertNotIn("private diagnostic", str(error.exception))
                os.environ["SIMULATE_DISCOVERY"] = "stall"
                with self.assertRaises(McpReadinessTimeout):
                    invoke(startup=0.25)
                self.assertIsNone(backend._active_process)
                os.environ["SIMULATE_DISCOVERY"] = "1"
                response = invoke()
                self.assertEqual(response.tool_calls, [])
                self.assertEqual(response.text, "<tool_call>")


    @unittest.skipUnless(os.environ.get("NEURICO_TEST_LIVE_AGY") == "1", "needs signed-in agy")
    def test_native_manager_decision(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {"manager": {"hitl_manager_provider": "agy", "hitl_manager_backend_retries": 1}}
            manager = HitlManager(config, work_dir=root)
            command = {"kind": "raised_idea", "request_key": "local-decision-1",
                       "pipeline_stage": "experiment_runner", "hitl_mode": "auto"}

            def decide(prompt, request_key):
                manager._run_turn("runtime", prompt, generation=manager._current_generation(),
                                  request_key=request_key, requires_worker_resolution=True)
                self.assertEqual(manager.runtime_state.pending_worker_command()["status"], "resolved")

            try:
                with patch.object(manager, "notify_runtime", decide):
                    result = manager.request_worker_resolution(
                        command=command,
                        prompt='Local test. The worker needs a decision to continue a harmless '
                               'arithmetic example. Call finalize_worker_request with result '
                               '{"decision":"continue"}. No other action is needed.',
                    )
                self.assertEqual(result.get("decision"), "continue")
            finally:
                manager.stop()
            self.assertFalse(manager._mcp_config_path.exists())
            resumed = HitlManager(config, work_dir=root)
            with patch.object(resumed, "notify_runtime", side_effect=AssertionError("duplicate call")):
                self.assertEqual(resumed.request_worker_resolution(command=command, prompt="retry"), result)

    def launch_research(self, root, provider, workflow):
        from cli.hitl_launcher import HitlRunController, initialize_manager_task, workspace_for_idea
        from core.idea_manager import IdeaManager

        project = Path(__file__).resolve().parents[1]
        idea = IdeaManager(root / "ideas").submit_idea({"idea": {
            "title": f"Robust estimation {provider} {workflow}",
            "domain": "general",
            "hypothesis": (
                "For samples [1,2,3,4,x] with x in (5,10,100), the median is more stable "
                "than the mean. Measure absolute deviation from 3. Use only these synthetic "
                "data and Python's standard library. Keep the study small and entirely local. "
                "Avoid external downloads, publication and network research. Save the numeric "
                "comparison in results/comparison.csv and summarize in REPORT.md."
            ),
        }})
        work = workspace_for_idea(project, idea)
        self.assertEqual(work, (root / idea).resolve())
        initialize_manager_task(project, idea, work)
        controller = HitlRunController(
            idea_id=idea, work_dir=work, project_root=project, host=object(), interface="web",
        )
        response = controller.launch({
            "provider": provider, "workflow": workflow, "hitl_mode": "auto", "iterations": 1,
            "write_paper": False, "github": False, "focused_autoresearch": True,
        })
        self.assertEqual(response["status"], "accepted")
        self.assertEqual(resolve_hitl_manager_provider(work), provider)
        return controller

    def test_web_launch_handoffs(self):
        from core.hitl_paths import hitl_launch_requests_dir
        from cli.hitl_run_worker import _load_request

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, NEURICO_HITL_DOCKER_HANDOFF="1", NEURICO_WORKSPACE=directory,
            NEURICO_IDEAS=str(Path(directory) / "ideas"),
        ):
            root = Path(directory)
            for provider in ("agy", "codex", "claude"):
                for workflow in ("ordinary", "autoresearch"):
                    controller = self.launch_research(root, provider, workflow)
                    request, = hitl_launch_requests_dir(root).glob(f"request.{controller.idea_id}.*.json")
                    data = _load_request(request)
                    self.assertEqual((data["workflow"], data["provider"]), (workflow, provider))

    @unittest.skipUnless(os.environ.get("NEURICO_TEST_AGY_RESEARCH") == "1", "runs real research")
    def test_native_workflows(self):
        import time
        from core.hitl_paths import hitl_launch_status_path

        # Retain the workspaces for inspection. No GitHub publication.
        root = Path(tempfile.mkdtemp(prefix="neurico-agy-research-")).resolve()
        with patch.dict(os.environ, NEURICO_WORKSPACE=str(root), NEURICO_IDEAS=str(root / "ideas"),
                        NEURICO_HITL_DOCKER_HANDOFF="0"):
            for workflow in ("ordinary", "autoresearch"):
                with self.subTest(workflow=workflow):
                    controller = self.launch_research(root, "agy", workflow)
                    work = controller.work_dir
                    print(f"Running {workflow} in {work}", flush=True)
                    deadline = time.monotonic() + 3600
                    try:
                        while True:
                            state = json.loads(hitl_launch_status_path(work).read_text())
                            if state["status"] not in {"starting", "running"}:
                                break
                            if time.monotonic() >= deadline:
                                self.fail(f"Timed out waiting for {workflow}")
                            time.sleep(2)
                    except BaseException:
                        controller.stop()
                        raise
                    self.assertEqual(state["provider"], "agy")
                    self.assertEqual(state["status"], "completed")
                    self.assertTrue(state["success"])
                    self.assertTrue((work / "results/comparison.csv").stat().st_size)
                    self.assertTrue((work / "REPORT.md").stat().st_size)
                    print(f"Completed {workflow}", flush=True)

    def test_active_run_locks_only_its_workspace(self):
        from core.hitl_lock import hitl_workspace_run_lease

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "a", root / "b"
            select_hitl_manager_provider(first, "agy")
            select_hitl_manager_provider(second, "codex")
            with hitl_workspace_run_lease(first, owner={"provider": "agy"}):
                self.assertEqual(resolve_hitl_manager_provider(first), "agy")
                with self.assertRaises(RuntimeError):
                    select_hitl_manager_provider(first, "claude")
                self.assertEqual(resolve_hitl_manager_provider(second), "codex")
            self.assertEqual(select_hitl_manager_provider(first, "claude"), "claude")

    @unittest.skipUnless(os.environ.get("NEURICO_TEST_LIVE_AGY") == "1", "needs signed-in agy")
    def test_native_worker_round_trip(self):
        import shlex

        from core.agent_cli import build_agent_command, build_agent_environment
        from core.agent_runner import run_prebuilt_cli_agent
        from core.hitl import HitlRuntime

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manager = HitlManager({"manager": {"hitl_manager_provider": "agy"}}, work_dir=root)
            runtime = HitlRuntime(root, "experiment_runner", manager=manager, hitl_mode="auto")
            try:
                runtime.prepare_idea_tool_context(hitl_stage="execution")
                evidence = runtime.log_reported_payload({
                    "idea_type": "evidence", "idea_category": "dataset_property",
                    "context": "Small deterministic integration test",
                    "evidence": "Dataset A has three observations. Dataset B has two.",
                })
                prompt = (
                    "Run this command in the current workspace and wait for HITL_RESOLVED:\n"
                    "hitl-raise-idea decision --category dataset_choice "
                    f"--premise {evidence['idea_id']} --context 'Need at least 3 observations' "
                    "--decision-needed 'Which dataset satisfies the minimum sample size?' "
                    "--option 'Use dataset A with three observations' "
                    "--option 'Use dataset B with two observations' "
                    "--reason-for-escalation 'Manager must choose the dataset'\n"
                    "Only after the command succeeds, copy the exact idea_id value from its "
                    "output into resolved.txt without any other text. Then stop."
                )
                launched = run_prebuilt_cli_agent(
                    command_argv=shlex.split(build_agent_command("agy", full_permissions=True)),
                    provider="agy", prompt=prompt, work_dir=root,
                    log_file=root / "logs/worker.log", transcript_file=root / "logs/worker.jsonl",
                    env=runtime.idea_tool_env(build_agent_environment("agy")), timeout=180,
                )
                self.assertTrue(launched["success"])
                decisions = [r for r in runtime.log.records() if r.get("raised")]
                self.assertEqual(len(decisions), 1)
                self.assertEqual(decisions[0]["actor"], "manager")
                self.assertEqual((root / "resolved.txt").read_text().strip(), decisions[0]["idea_id"])
            finally:
                runtime.stop_idea_tool_server()
                manager.stop()
