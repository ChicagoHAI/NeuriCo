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
DOMAINS = ["general", "finance", "mathematics", "mathematics_lean"]


@pytest.mark.parametrize("domain", DOMAINS)
@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_paper_writer_prompt_points_to_figure_skill(tmp_path, provider, domain):
    (tmp_path / "REPORT.md").write_text("# Report\n", encoding="utf-8")
    prompt = PromptGenerator().generate_paper_writer_prompt(
        tmp_path, provider=provider, domain=domain
    )
    assert f".{provider}/skills/scientific-figures/SKILL.md" in prompt
    assert "figures_skill_path" not in prompt
    assert "paper_draft/figures/data/" in prompt


def test_paper_writer_skill_references_figure_skill():
    text = (REPO_ROOT / "templates" / "skills" / "paper-writer" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert ".claude/skills/scientific-figures/SKILL.md" in text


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
