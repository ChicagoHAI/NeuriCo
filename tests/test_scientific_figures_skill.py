"""The scientific-figures skill is wired into paper writing and its renderer works."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from templates.prompt_generator import PromptGenerator  # noqa: E402

SKILL_DIR = REPO_ROOT / "templates" / "skills" / "scientific-figures"
PROVIDER_ROOTS = [("claude", ".claude/skills"), ("codex", ".codex/skills"), ("agy", ".agents/skills")]
DOMAINS = ["general", "finance", "mathematics", "mathematics_lean"]


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize(("provider", "skill_root"), PROVIDER_ROOTS)
def test_paper_writer_prompt_points_to_figure_skill(tmp_path, provider, skill_root, domain):
    (tmp_path / "REPORT.md").write_text("# Report\n", encoding="utf-8")
    prompt = PromptGenerator().generate_paper_writer_prompt(
        tmp_path, provider=provider, domain=domain
    )
    assert f"{skill_root}/scientific-figures/SKILL.md" in prompt
    assert "figures_skill_path" not in prompt
    assert "paper_draft/figures/data/" in prompt


@pytest.mark.parametrize(("provider", "skill_root"), PROVIDER_ROOTS)
def test_installed_plot_instructions_use_provider_paths(tmp_path, provider, skill_root):
    from agents.paper_writer import _ensure_paper_writer_skills

    _ensure_paper_writer_skills(tmp_path, provider)
    root = Path(skill_root)
    figures = root / "scientific-figures"
    writer = (tmp_path / root / "paper-writer/SKILL.md").read_text(encoding="utf-8")
    instructions = (tmp_path / figures / "SKILL.md").read_text(encoding="utf-8")
    assert (figures / "SKILL.md").as_posix() in writer
    command = next(line for line in instructions.splitlines() if "plot_figure.py path/to/" in line)
    assert command.split()[1] == (figures / "scripts/plot_figure.py").as_posix()
    assert (tmp_path / command.split()[1]).is_file()


def test_incomplete_skill_warns_and_preserves_edits(tmp_path, capsys):
    from agents.paper_writer import _ensure_paper_writer_skills

    skill = tmp_path / ".codex/skills/scientific-figures"
    skill.mkdir(parents=True)
    notes = skill / "SKILL.md"
    notes.write_text("custom instructions", encoding="utf-8")
    _ensure_paper_writer_skills(tmp_path, "codex")
    output = capsys.readouterr().out
    assert str(skill / "scripts/plot_figure.py") in output
    assert str(skill / "schema/figure.schema.json") in output
    assert notes.read_text(encoding="utf-8") == "custom instructions"


def _load_plot_figure():
    pytest.importorskip("matplotlib")
    spec = importlib.util.spec_from_file_location(
        "scientific_figures_plot_figure", SKILL_DIR / "scripts" / "plot_figure.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "example", sorted((SKILL_DIR / "examples" / "data").glob("*.json")), ids=lambda p: p.stem
)
def test_example_specs_render_to_pdf_and_png(tmp_path, example):
    plot_figure = _load_plot_figure()
    json.loads(example.read_text(encoding="utf-8"))
    pdf, png = plot_figure.render_figure(example, tmp_path / example.stem, dpi=72)
    assert pdf.read_bytes().startswith(b"%PDF")
    assert png.read_bytes().startswith(b"\x89PNG")


def _bar_spec(**series_fields):
    return {
        "plot_type": "bar",
        "x_label": "Method",
        "y_label": "Accuracy (%)",
        "categories": ["A", "B"],
        "series": [{"name": "Model", "y": [70.0, 80.0], **series_fields}],
    }


def _error_bar_extents(ax):
    from matplotlib.container import ErrorbarContainer

    containers = [c for c in ax.containers if isinstance(c, ErrorbarContainer)]
    assert containers, "bar plot drew no error bars"
    segments = containers[0].lines[2][0].get_segments()
    return [(float(seg[0][1]), float(seg[1][1])) for seg in segments]


def test_bar_plot_draws_asymmetric_error_bars_from_bounds():
    plot_figure = _load_plot_figure()
    import matplotlib.pyplot as plt

    spec = _bar_spec(y_low=[68.0, 77.0], y_high=[71.0, 84.0])
    plot_figure._validate_spec(spec)
    fig, ax = plt.subplots()
    try:
        plot_figure._plot_bar(ax, spec)
        assert _error_bar_extents(ax) == [(68.0, 71.0), (77.0, 84.0)]
    finally:
        plt.close(fig)


def test_bar_plot_still_draws_symmetric_error_bars():
    plot_figure = _load_plot_figure()
    import matplotlib.pyplot as plt

    spec = _bar_spec(y_err=[1.0, 2.0])
    fig, ax = plt.subplots()
    try:
        plot_figure._plot_bar(ax, spec)
        assert _error_bar_extents(ax) == [(69.0, 71.0), (78.0, 82.0)]
    finally:
        plt.close(fig)


@pytest.mark.parametrize("plot_type", ["bar", "line", "confidence_interval"])
@pytest.mark.parametrize("given", ["y_low", "y_high"])
def test_single_uncertainty_bound_is_rejected(tmp_path, plot_type, given):
    plot_figure = _load_plot_figure()
    spec = _bar_spec(**{given: [69.0, 79.0] if given == "y_low" else [71.0, 81.0]})
    spec["plot_type"] = plot_type
    if plot_type != "bar":
        spec["series"][0]["x"] = [1, 2]
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    with pytest.raises(ValueError, match="without"):
        plot_figure.render_figure(path, tmp_path / "out", dpi=72)


@pytest.mark.parametrize(
    "fields, match",
    [
        ({"y_err": [1.0, 1.0], "y_low": [69.0, 79.0], "y_high": [71.0, 81.0]}, "only one"),
        ({"y_low": [71.0, 79.0], "y_high": [72.0, 81.0]}, "y_low <= y <= y_high"),
        ({"y_low": [69.0], "y_high": [71.0]}, "length"),
    ],
)
def test_inconsistent_bar_uncertainty_is_rejected(fields, match):
    plot_figure = _load_plot_figure()
    with pytest.raises(ValueError, match=match):
        plot_figure._validate_spec(_bar_spec(**fields))


def _schema_validator():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((SKILL_DIR / "schema" / "figure.schema.json").read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


@pytest.mark.parametrize(
    "example", sorted((SKILL_DIR / "examples" / "data").glob("*.json")), ids=lambda p: p.stem
)
def test_example_specs_match_schema(example):
    _schema_validator().validate(json.loads(example.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    "source", ["results/metrics.json; mean over 5 seeds", {"file": "results/metrics.json"}]
)
def test_schema_accepts_source_note(source):
    spec = _bar_spec(y_err=[1.0, 1.0], _source=source)
    spec["_source"] = source
    _schema_validator().validate(spec)


def test_schema_rejects_single_bound_and_mixed_uncertainty():
    validator = _schema_validator()
    assert not validator.is_valid(_bar_spec(y_low=[69.0, 79.0]))
    assert not validator.is_valid(
        _bar_spec(y_err=[1.0, 1.0], y_low=[69.0, 79.0], y_high=[71.0, 81.0])
    )


def test_standalone_paper_writer_adds_missing_figure_skill(tmp_path, monkeypatch):
    """An older workspace without the skill gets it before the agent launches."""
    from agents import paper_writer
    from core import agent_runner

    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    (work_dir / "REPORT.md").write_text("# Report\n", encoding="utf-8")
    custom_skill = work_dir / ".codex" / "skills" / "paper-writer" / "SKILL.md"
    custom_skill.parent.mkdir(parents=True)
    custom_skill.write_text("user-edited paper-writer skill\n", encoding="utf-8")

    seen = {}

    def fake_launch(**kwargs):
        skill_dir = kwargs["work_dir"] / ".codex" / "skills" / "scientific-figures"
        seen["prompt"] = kwargs["prompt"]
        seen["skill_md"] = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        seen["script"] = (skill_dir / "scripts" / "plot_figure.py").is_file()
        seen["schema"] = (skill_dir / "schema" / "figure.schema.json").is_file()
        return {"success": True, "return_code": 0}

    monkeypatch.setattr(agent_runner, "run_prebuilt_cli_agent", fake_launch)
    monkeypatch.setattr(paper_writer, "_copy_example_papers", lambda work_dir: None)

    result = paper_writer.run_paper_writer(work_dir, provider="codex", timeout=None)

    assert result["success"]
    assert ".codex/skills/scientific-figures/SKILL.md" in seen["prompt"]
    assert seen["script"] and seen["schema"]
    assert "{{ research_python_path }}" not in seen["skill_md"]
    assert custom_skill.read_text(encoding="utf-8") == "user-edited paper-writer skill\n"


def test_dotted_figure_names_produce_distinct_files(tmp_path):
    plot_figure = _load_plot_figure()
    example = SKILL_DIR / "examples/data/bar_plot.json"
    for name in ("accuracy.v1", "accuracy.v2"):
        pdf, png = plot_figure.render_figure(example, tmp_path / name, dpi=72)
        assert pdf.name == f"{name}.pdf"
        assert png.name == f"{name}.png"
    assert len(list(tmp_path.glob("accuracy.*"))) == 4


def test_managed_figure_skill_repairs_missing_script_and_preserves_edits(tmp_path):
    from agents.paper_writer import _ensure_paper_writer_skills
    from core.workspace_skills import managed_skill_files

    _ensure_paper_writer_skills(tmp_path, "agy")
    skill = tmp_path / ".agents/skills/scientific-figures"
    script = skill / "scripts/plot_figure.py"
    notes = skill / "SKILL.md"
    assert "SKILL.md" in managed_skill_files(skill)
    script.unlink()
    notes.write_text("my instructions", encoding="utf-8")

    _ensure_paper_writer_skills(tmp_path, "agy")
    assert script.read_bytes() == (SKILL_DIR / "scripts/plot_figure.py").read_bytes()
    assert notes.read_text(encoding="utf-8") == "my instructions"
    assert "SKILL.md" not in managed_skill_files(skill)


def test_standalone_skips_linked_provider_root(tmp_path):
    from agents.paper_writer import _ensure_paper_writer_skills

    external = tmp_path / "external"
    external.mkdir()
    (tmp_path / ".agents").symlink_to(external, target_is_directory=True)
    _ensure_paper_writer_skills(tmp_path, "agy")
    assert not list(external.iterdir())
