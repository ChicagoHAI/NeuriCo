"""Exercise the managed launch interfaces up to the real detached-worker request."""
from io import StringIO
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cli.hitl_launcher import HitlRunController, workspace_for_idea
from cli.hitl_run_worker import _load_request
from core.hitl_manager_host import HitlTerminalChannel
from core.hitl_paths import hitl_launch_requests_dir
from core.idea_manager import IdeaManager
from core.native_slurm import NATIVE
from core.slurm_resources import ScorerResources
from interactive.channel import WebChannel
from interactive.hitl_web_portal_server import HitlWebPortalServer

CUSTOM = ScorerResources("ai+s", 2, "a100", 12, "48G", "1-02:30:00",
                         "project", "normal", "avx2&ssd", "node[01-02]")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURICO_HITL_DOCKER_HANDOFF", "1")
    monkeypatch.setenv("NEURICO_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("NEURICO_IDEAS", str(tmp_path / "ideas"))
    ideas = IdeaManager(tmp_path / "ideas")
    sessions = {}
    for title in ("Alpha", "Beta"):
        idea = ideas.submit_idea({"idea": {
            "title": title, "domain": "general",
            "hypothesis": "Measure the stability of medians and means across test sets.",
        }})
        work = workspace_for_idea(ROOT, idea)
        (work / ".neurico/hitl").mkdir(parents=True, exist_ok=True)
        controller = HitlRunController(idea_id=idea, work_dir=work, project_root=ROOT,
                                       host=object(), interface="web")
        sessions[idea] = SimpleNamespace(controller=controller, channel=WebChannel(), title=title)
    return sessions


def read_request(tmp_path):
    path, = hitl_launch_requests_dir(tmp_path).glob("request.*.json")
    return _load_request(path)


def terminal(controller, monkeypatch, answers):
    output = StringIO()
    monkeypatch.setattr(sys, "stdin", StringIO("\n".join(answers) + "\n"))
    controller.interface = "cli"
    channel = HitlTerminalChannel(controller.work_dir, output=output)
    channel.set_run_launcher(controller.launch, controller.snapshot)
    result = channel.submit_input("/run")
    return result["status"], output.getvalue()


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("workflow", ["ordinary", "autoresearch"])
def test_terminal_real_request(tmp_path, setup, monkeypatch, mode, focused, workflow):
    controller = next(iter(setup.values())).controller
    answers = ["codex", workflow, "y" if mode == "auto" else "n", NATIVE]
    if workflow == "autoresearch":
        answers.extend(["ai+s --exclusive", "ai+s", "-1", "2", "a100", "0", "12", "bad", "48g",
                        "01:60:00", "1-02:30:00", "y", "project", "normal", "avx2&ssd", "node[01-02]"])
    answers.append("y" if focused else "n")
    if workflow == "autoresearch":
        answers.extend(["single", "single", "3", "7200"])
    status, output = terminal(controller, monkeypatch, answers + ["n", "n"])
    assert status == "accepted", output
    request = read_request(tmp_path)
    assert request["focused_autoresearch"] is focused
    assert request["hitl_mode"] == mode and request["workflow"] == workflow
    if workflow == "autoresearch":
        assert "Invalid Slurm partition" in output
        assert "Host memory must" in output and "Time per scoring job must" in output
        assert request["scorer_resources"] == CUSTOM.to_dict()
        assert request["time_limit_seconds"] == 7200
    else:
        assert "Scoring resources" not in output and "scorer_resources" not in request
        assert request["compute_backend"] == NATIVE


def test_terminal_saved_cpu_clear_and_cancel(tmp_path, setup, monkeypatch):
    controller = next(iter(setup.values())).controller
    CUSTOM.save(controller.work_dir)
    start = ["", "autoresearch", "", NATIVE, "", "0", "", "", "", "y"]
    status, output = terminal(controller, monkeypatch, start + ["/cancel"])
    assert status == "cancelled" and "Account=project" in output and "GPU type" not in output
    assert not hitl_launch_requests_dir(tmp_path).exists()
    assert ScorerResources.load(controller.work_dir) == CUSTOM
    status, output = terminal(controller, monkeypatch, start + [
        "-", "", "-", "", "n", "single", "single", "3", "", "n", "n",
    ])
    assert status == "accepted", output
    assert read_request(tmp_path)["scorer_resources"] == {
        **CUSTOM.to_dict(), "gpu_count": 0, "gpu_type": None, "account": None, "constraint": None,
    }


def test_terminal_local_omits_resources(tmp_path, setup, monkeypatch):
    controller = next(iter(setup.values())).controller
    CUSTOM.save(controller.work_dir)
    status, output = terminal(controller, monkeypatch, ["", "ordinary", "", "local", "n", "n", "n"])
    assert status == "accepted" and "Scoring resources" not in output
    assert "scorer_resources" not in read_request(tmp_path)


@pytest.fixture(scope="module")
def browser():
    api = pytest.importorskip("playwright.sync_api")
    with api.sync_playwright() as pw:
        chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        executable = str(chrome) if chrome.exists() else shutil.which("google-chrome") or shutil.which("chromium")
        if not executable and not Path(pw.chromium.executable_path).exists():
            pytest.skip("Install Chromium for the browser integration tests")
        instance = pw.chromium.launch(executable_path=executable)
        yield instance
        instance.close()


@pytest.fixture
def portal(setup, browser):
    def snapshot(idea):
        live = setup[idea].controller.snapshot()
        return {"workspace": idea, "live": live}

    registry = SimpleNamespace(
        session=setup.__getitem__, snapshot=snapshot,
        catalog=lambda: {"ideas": [{"idea_id": k, "title": v.title, "display_name": v.title}
                                   for k, v in setup.items()]},
    )
    server = HitlWebPortalServer(registry=registry, initial_idea_id=next(iter(setup)),
                                 host="127.0.0.1", port=0)
    page = browser.new_page()
    page.set_default_timeout(5000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    server.start()
    try:
        page.goto(server.url)
        page.locator(".topbar [title='Start research']").click()
        yield page
        assert not errors
    finally:
        page.close()
        server.stop()


def submit_form(page, status=202):
    with page.expect_response(lambda r: r.url.endswith("/run")) as response:
        page.locator(".run-start").click()
    assert response.value.status == status, response.value.text()


@pytest.mark.parametrize("mode", ["auto", "full"])
@pytest.mark.parametrize("focused", [False, True])
@pytest.mark.parametrize("workflow", ["ordinary", "autoresearch"])
def test_browser_real_request(portal, tmp_path, mode, focused, workflow):
    page = portal
    assert not page.locator(".run-scoring").count()
    page.select_option("#run-compute", NATIVE)
    assert page.input_value("#run-scorer-time") == "01:00:00"
    page.locator(".run-scoring summary").click()
    for key, value in CUSTOM.to_dict().items():
        page.fill("#run-scorer-" + key.replace("_", "-"), str(value))
    page.select_option("#run-workflow", "ordinary")
    assert not page.locator(".run-scoring").count()
    page.select_option("#run-hitl-mode", mode)
    page.locator("#run-focused-autoresearch").set_checked(focused)
    if workflow == "autoresearch":
        page.select_option("#run-workflow", workflow)
        assert page.input_value("#run-scorer-gpu-type") == "a100"
        page.fill("#run-scorer-partition", "ai+s --exclusive")
        submit_form(page, 400)
        assert "Invalid Slurm partition" in page.inner_text(".run-panel [role=alert]")
        assert not hitl_launch_requests_dir(tmp_path).exists()
        page.fill("#run-scorer-partition", "ai+s")
    submit_form(page)
    request = read_request(tmp_path)
    assert request["compute_backend"] == NATIVE and request["interface"] == "web"
    assert request["hitl_mode"] == mode and request["workflow"] == workflow
    assert request["focused_autoresearch"] is focused
    if workflow == "ordinary":
        assert request["version"] == 8 and "scorer_resources" not in request
    else:
        assert request["version"] == 9 and request["scorer_resources"] == CUSTOM.to_dict()


def test_browser_workspace_drafts_and_validation(portal, tmp_path):
    page = portal
    page.select_option("#run-compute", NATIVE)
    page.fill("#run-scorer-gpu-type", "a100")
    page.fill("#run-scorer-memory", "0G")
    page.locator(".run-start").click()
    assert page.locator("#run-scorer-memory:invalid").count()
    page.fill("#run-scorer-memory", "64G")
    page.fill("#run-scorer-time", "99:75:00")
    submit_form(page, 400)
    assert "Time per scoring job" in page.inner_text(".run-panel [role=alert]")
    assert not hitl_launch_requests_dir(tmp_path).exists()
    page.fill("#run-scorer-time", "00:25:00")
    page.select_option("#run-compute", "local")
    assert not page.locator(".run-scoring").count()
    page.select_option("#run-compute", NATIVE)
    assert page.input_value("#run-scorer-memory") == "64G"
    page.locator(".portal-idea-select[title=Beta]").click()
    assert page.input_value("#run-compute") == "local"
    page.select_option("#run-compute", NATIVE)
    assert page.input_value("#run-scorer-memory") == "32G"
    page.locator(".portal-idea-select[title=Alpha]").click()
    assert page.input_value("#run-scorer-gpu-type") == "a100"
    page.fill("#run-scorer-gpu-count", "0")
    assert page.is_disabled("#run-scorer-gpu-type")
    submit_form(page)
    assert read_request(tmp_path)["scorer_resources"] == ScorerResources(
        gpu_count=0, memory="64G", time="00:25:00").to_dict()


@pytest.mark.parametrize("field,value", [
    ("partition", "+"), ("partition", "+ai"), ("partition", "ai+s,general"),
    ("partition", "ai+s\n--exclusive"), ("partition", "ai+s;id"),
    ("account", "ai+s"), ("qos", "ai+s"), ("gpu_type", "ai+s"),
    ("partition", ""), ("partition", "--chdir=/tmp"), ("gpu_count", -1), ("gpu_count", True),
    ("gpu_count", "2"), ("gpu_count", 1.2), ("gpu_type", "a100:9"), ("gpu_type", "a,b"),
    ("cpus", 0), ("cpus", False), ("cpus", "1"), ("time", "00:00:00"), ("time", "1-24:00:00"),
    ("time", "10:20:60"), ("time", "1"), ("memory", "0G"), ("memory", "2GB"),
    ("account", "a\nb"), ("constraint", "a --time=5"), ("qos", "a b"),
    ("exclude", "--partition=bad"), ("unknown", "foo"), ("gpu_count", 0),
])
def test_reject_invalid_fields(field, value):
    with pytest.raises(ValueError):
        ScorerResources.parse({**CUSTOM.to_dict(), field: value})


def test_resource_arguments():
    assert CUSTOM.arguments() == (
        "--partition=ai+s", "--gres=gpu:a100:2", "--cpus-per-task=12", "--mem=48G",
        "--time=1-02:30:00", "--account=project", "--qos=normal",
        "--constraint=avx2&ssd", "--exclude=node[01-02]",
    )
    assert ScorerResources().arguments() == (
        "--partition=general", "--gres=gpu:1", "--cpus-per-task=8", "--mem=32G", "--time=01:00:00",
    )
    assert not any("gres" in arg for arg in ScorerResources(gpu_count=0).arguments())
    for missing in ("memory", "partition", "time", "gpu_count", "cpus"):
        with pytest.raises(ValueError, match=missing):
            ScorerResources.parse({k: v for k, v in CUSTOM.to_dict().items() if k != missing})


def test_validate_both_sides_of_handoff(tmp_path, setup):
    controller = next(iter(setup.values())).controller
    payload = {"compute_backend": NATIVE, "provider": "codex", "scorer_resources": CUSTOM.to_dict()}
    for invalid in ({"scorer_resources": None}, {"compute_backend": "local"}, {"workflow": "ordinary"}):
        with pytest.raises(ValueError):
            controller.launch({**payload, **invalid})
    assert not hitl_launch_requests_dir(tmp_path).exists()
    controller.launch(payload)
    path, = hitl_launch_requests_dir(tmp_path).glob("request.*.json")
    data = _load_request(path)
    path.write_text(json.dumps({**data, "workflow": "ordinary"}))
    assert "scorer_resources" not in _load_request(path)
    for invalid in ({"version": 8}, {"version": 10}, {"scorer_resources": None},
                    {"compute_backend": "local"}, {"scorer_resources": {"cpus": 5}}):
        path.write_text(json.dumps({**data, **invalid}))
        with pytest.raises(ValueError):
            _load_request(path)
    data.pop("scorer_resources")
    path.write_text(json.dumps({**data, "version": 8}))
    assert _load_request(path)["version"] == 8


def test_direct_resource_file(tmp_path, monkeypatch):
    from core import runner

    path = tmp_path / "profile.json"
    path.write_text(json.dumps(CUSTOM.to_dict()))
    mocked = Mock()
    mocked.return_value.run_research.return_value = {"success": True, "work_dir": tmp_path}
    monkeypatch.setattr(runner, "ResearchRunner", mocked)
    args = ["runner", "idea", "--scorer-resources", str(path)]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as invalid:
        runner.main()
    assert invalid.value.code == 2
    args.extend(["--compute-backend", NATIVE, "--hitl-research", "cli", "--focused-autoresearch"])
    with pytest.raises(SystemExit) as invalid:
        runner.main()
    assert invalid.value.code == 2
    args[args.index("--hitl-research")] = "--hitl-autoresearch"
    runner.main()
    assert mocked.return_value.run_research.call_args.kwargs["scorer_resources"] == CUSTOM.to_dict()
    path.write_text("not JSON")
    with pytest.raises(SystemExit) as invalid:
        runner.main()
    assert invalid.value.code == 2


def test_browser_local_omits_native_draft(portal, tmp_path):
    portal.select_option("#run-compute", NATIVE)
    portal.fill("#run-scorer-partition", "custom")
    portal.select_option("#run-compute", "local")
    submit_form(portal)
    assert "scorer_resources" not in read_request(tmp_path)


@pytest.fixture
def saved_baseline(setup, monkeypatch):
    controller = next(iter(setup.values())).controller
    CUSTOM.save(controller.work_dir)
    monkeypatch.setattr("core.hitl_autoresearch.managed_baseline_construction_eligibility",
                        lambda work, **kwargs: {"available": True})
    return controller


def test_browser_saved_baseline(saved_baseline, portal, tmp_path):
    portal.select_option("#run-operation", "construct_baseline")
    portal.select_option("#run-compute", NATIVE)
    assert portal.input_value("#run-scorer-account") == "project"
    portal.fill("#run-scorer-account", "")
    submit_form(portal)
    request = read_request(tmp_path)
    assert request["operation"] == "construct_baseline"
    assert request["scorer_resources"] == {**CUSTOM.to_dict(), "account": None}


@pytest.fixture
def invalid_saved_setup(setup):
    from core.hitl_paths import hitl_scorer_resources_path

    controller = next(iter(setup.values())).controller
    path = hitl_scorer_resources_path(controller.work_dir)
    path.parent.mkdir(exist_ok=True)
    path.write_text("broken")
    return controller


def test_browser_requires_explicit_repair(invalid_saved_setup, portal, tmp_path):
    portal.select_option("#run-compute", NATIVE)
    portal.locator(".run-start").click()
    assert portal.locator(".run-scoring input:invalid").count() == 1
    assert not hitl_launch_requests_dir(tmp_path).exists()
    portal.get_by_label("Replace invalid settings").check()
    submit_form(portal)
    assert read_request(tmp_path)["scorer_resources"] == ScorerResources().to_dict()


def test_terminal_repair_can_be_declined(invalid_saved_setup, monkeypatch, tmp_path):
    status, text = terminal(invalid_saved_setup, monkeypatch, ["", "autoresearch", "", NATIVE, ""])
    assert status == "cancelled" and "Replace invalid scoring settings" in text
    assert not hitl_launch_requests_dir(tmp_path).exists()
    status, text = terminal(invalid_saved_setup, monkeypatch, ["", "ordinary", "", NATIVE, "n", "n", "n"])
    assert status == "accepted" and "Replace invalid scoring settings" not in text
    assert "scorer_resources" not in read_request(tmp_path)


def test_browser_ordinary_ignores_invalid_preferences(invalid_saved_setup, portal, tmp_path):
    portal.select_option("#run-workflow", "ordinary")
    portal.select_option("#run-compute", NATIVE)
    assert not portal.locator(".run-scoring").count()
    submit_form(portal)
    assert "scorer_resources" not in read_request(tmp_path)
