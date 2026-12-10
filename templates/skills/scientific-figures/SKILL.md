---
name: scientific-figures
description: Fixed style guidelines for creating publication-ready scientific data figures from structured data (starting with JSON) using Matplotlib or Seaborn, with large readable typography, Okabe-Ito colorblind-safe colors, full box frames, grayscale-safe encodings, embedded legends, and dual PDF/PNG export. Use for any data plot or results figure; not for architecture diagrams or AI-generated illustrations.
---

# Scientific Figures

Draw figures from real data using **Matplotlib or Seaborn**, reading structured input data (starting with JSON) so every figure is reproducible, auditable, and easy to regenerate.

The **style rules in this document are fixed** regardless of whether you write custom Matplotlib/Seaborn code or use the optional example renderer in `scripts/plot_figure.py`. When using Seaborn, configure Matplotlib `rcParams` (or `sns.set_theme(..., rc=...)`) so the final output matches every style rule below — do not let Seaborn defaults override the palette, font sizes, or full 4-sided box frame.

## Core Principles

1. **Plot real data only.** Inspect the input data, units, sample sizes, and uncertainty bounds before plotting. Never invent points, smooth away real variation without stating it, or trace a screenshot as data. If required data are missing, ask before generating a figure.
2. **Keep data and code reproducible.** Always separate the input data (JSON) from the plotting code so anyone can re-render or adjust styling without re-running experiments.
3. **Export both PDF and PNG.** Save every figure as both a **vector PDF** (`.pdf`, with TrueType font embedding: `pdf.fonttype = 42`, `ps.fonttype = 42`) and a **high-resolution PNG** (`.png`, at least `300 dpi`) using tight margins (`bbox_inches="tight"`, `pad_inches=0.08`).
4. **No titles by default.** In most cases (papers, reports, READMEs), omit in-figure titles because the surrounding caption explains the figure. Only add a title when explicitly requested (e.g., a standalone slide); when added, keep it concise and factual — **never use AI-style subtitles**, hype phrases, multi-line kicker decks, or takeaway taglines inside the plot.

## Typography and Sizing

Use a clean **sans-serif** font stack (`Helvetica Neue`, `Helvetica`, `Arial`, `DejaVu Sans`) so figures render consistently across macOS, Linux, and Windows.

Keep fonts large enough to stay legible when scaled down to a single-column paper figure or slide:

| Element | Recommended Size (at ~6.8 × 4.8 in) | Rule |
| --- | --- | --- |
| Axis labels (`xlabel`, `ylabel`) | **17 pt** (16–18 pt) | Always readable, include units explicitly, never clipped |
| Tick labels | **15 pt** (14–15 pt) | Avoid overlapping or rotated clutter |
| Legend text | **15 pt** (14–16 pt) | Visible and similar in size to axis labels |
| In-plot annotations (if needed) | **14 pt** | Use sparingly; never below 13 pt |
| Optional title (only if requested) | **18 pt** | Plain, factual, single line; no subtitle |

Prefer enlarging the figure or reducing visual clutter over shrinking text. Avoid going below **13 pt** at final output size.

## Color System

Use the **Okabe-Ito** high-contrast, colorblind-safe palette by default on a clean white background with dark neutral text (`#111111`) and axes (`#222222`):

| Order | Name | Hex | Role |
| --- | --- | --- | --- |
| 1 | Deep Blue | `#0072B2` | Primary / proposed method |
| 2 | Vermilion | `#D55E00` | Main baseline / comparison |
| 3 | Bluish Green | `#009E73` | Secondary comparison |
| 4 | Reddish Purple | `#CC79A7` | Additional series |
| 5 | Amber / Orange | `#E69F00` | Additional series |
| 6 | Sky Blue | `#56B4E9` | Additional series |
| 7 | Neutral Dark | `#4D4D4D` | Reference / auxiliary line |

- Keep method-to-color assignments consistent across related figures.
- Never rely on color alone: pair colors with line styles, markers, or bar hatches so figures remain readable in grayscale and for color-vision deficiency.
- For confidence intervals or uncertainty bands, use a translucent fill (`alpha ≈ 0.20–0.24`) of the **same color** as its mean/center line, with zero edge stroke on the band.

## Frame, Axes, and Grid

- **Full 4-sided box frame:** Keep all four spines (`top`, `right`, `bottom`, `left`) visible with a crisp stroke (`linewidth = 1.2`, color `#222222`).
- **Subtle gridlines:** Place light dashed gridlines (`linestyle="--"`, `linewidth=0.7`, `alpha=0.35`, color `#999999`) behind the data (`ax.set_axisbelow(True)`). Use horizontal gridlines (`y`) for bar plots and both axes (`both`) for line, log-log, and confidence-interval plots.
- **Readable axes:** Always provide clear `x_label` and `y_label` with units (e.g., `Compute Budget (FLOPs × 10¹⁸)`, `Accuracy (%)`, `Training Steps (thousands)`). For log axes, preserve clean powers-of-10 or explicit tick labels rather than cramped decimal strings.

## Plot-Type Conventions

### Line Plots
- Use thick strokes (`linewidth = 2.6`) and distinct line styles (`-`, `--`, `-.`, `:`).
- **Markers:** When a series has sparse or moderate data points (default `<= 15` points), pair line styles with **large, clearly visible markers** (`markersize = 9.5`, distinct shapes `o`, `s`, `^`, `D`, `v`, white edge `markeredgecolor="white"`, `markeredgewidth=1.0`).
- **Dense curves:** When a series has many data points (`> 15`), automatically omit markers (`marker=None`) so curves stay clean and uncluttered.

### Bar Plots
- Encode series with both color and **hatches** (`///`, `...`, `xxx`, `\\\\`, `+++`, solid) plus dark bar outlines (`edgecolor="#222222"`, `linewidth=1.1`) for grayscale and print legibility.
- Show uncertainty with capped error bars (`capsize=4`, `elinewidth=1.3`, `ecolor="#222222"`).
- Start linear value bars at zero unless a truncated axis is explicitly justified and clearly marked.

### Log-Log Plots
- Set both axes to logarithmic scale (`x_scale="log"`, `y_scale="log"`), show subtle gridlines on both axes, and verify tick labels do not collide.
- Apply the same sparse-vs-dense marker rule and distinct line styles so scaling trends stay easy to compare.

### Confidence Interval Plots
- Plot the central estimate (mean or median) as a clear line (`linewidth = 2.6`) with distinct line styles (and markers when sparse).
- Plot the confidence interval or spread using `fill_between(x, y_low, y_high)` (or `y ± y_err`) in the same series color with `alpha = 0.22` and no outline.
- State what the shaded band represents (e.g., 95% CI, ±1 SD, ±1 SE) in the legend or accompanying figure caption.

## Legends

- **Always visible and readable:** Use a legend font size close to the axis labels (`15 pt` when axis labels are `17 pt`).
- **Placement:** Embed the legend **inside an open corner** of the plot (`loc="best"` or an explicit open corner) with a clean white semi-opaque frame (`facecolor="white"`, `edgecolor="#CCCCCC"`, `framealpha=0.92`).
- **Zero overlap:** Check the rendered image to confirm the legend does not cover any line, marker, bar, error bar, or confidence band. If every interior corner is crowded, add a bit of axis headroom (`y_lim`) or place the legend cleanly above the plot (`loc="lower center"`, `bbox_to_anchor=(0.5, 1.02)`).

## JSON Input Format and Example Implementation

Keep figure data separated from plotting code, starting with structured JSON (see `schema/figure.schema.json` for a reference schema):

```json
{
  "plot_type": "line",
  "x_label": "Rank (r)",
  "y_label": "Task Score (%)",
  "x_scale": "log2",
  "x_ticks": [1, 2, 4, 8, 16, 32],
  "y_lim": [62, 87],
  "markers": "auto",
  "legend": { "show": true, "loc": "lower right" },
  "series": [
    { "name": "Adapter", "x": [1, 2, 4, 8, 16, 32], "y": [72.1, 75.4, 78.9, 81.2, 83.0, 83.6] }
  ]
}
```

Key fields in the reference schema:
- `plot_type`: `"line"`, `"bar"`, `"loglog"`, or `"confidence_interval"`.
- `x_label`, `y_label`: Required human-readable axis labels with units.
- `title`: Optional (default `null` — omit unless explicitly requested).
- `series`: Array of series objects (`name`, `x`, `y`, plus optional `y_err`, `y_low`, `y_high`, `color`, `linestyle`, `marker`, `hatch`, `_source`).
- Uncertainty: give either `y_err` (symmetric, `y ± y_err`) or both `y_low` and `y_high` (explicit bounds, e.g. a bootstrap CI). Both forms work for bar error bars and line/CI bands; `plot_figure.py` rejects a series with only one bound or with both forms.
- `_source`: Optional provenance note (string or object), at the top level or on a series: which result files the numbers came from and how derived quantities were computed. The renderer ignores it.
- `categories`: Category labels along the x-axis for `bar` plots.
- `markers`: `"auto"` (default: large markers if `len(x) <= marker_threshold`, else none), `true`, or `false`.
- `bar_hatches`: `true` by default for bar plots.
- `legend`: `{ "show": true, "loc": "best", "ncol": 1 }`.

**Reference plotting script (optional, not required):** `scripts/plot_figure.py` is an example Matplotlib implementation that renders conforming JSON files to both `.pdf` and `.png`:

```bash
uv add --project {{ research_env_dir }} matplotlib numpy   # once, if not installed
{{ research_python_path }} .claude/skills/scientific-figures/scripts/plot_figure.py path/to/data.json --out path/to/output_stem
```

Example inputs for every supported plot type are in `examples/data/` next to this file.

You are free to write custom **Matplotlib or Seaborn** plotting scripts instead of calling `scripts/plot_figure.py` (especially for custom layouts, multi-panel figures, or statistical plots), provided that your code reads data from structured files (JSON by default) and strictly adheres to all fixed style guidelines in this skill.

## Using This Skill in NeuriCo

In NeuriCo, the skill lives at `.claude/skills/scientific-figures/` (also copied to the other providers' skill directories). Use it for every data figure: plots in `REPORT.md` and, above all, figures in `paper_draft/`.

### Paper figure workflow

1. **Find the real numbers.** Read them from the experiment outputs (`results/`, logs, metrics files, `REPORT.md` tables). Never type in values that do not appear in those outputs, and never reuse a figure image whose underlying data you cannot find.
2. **Write the data file.** Save one JSON spec per figure to `paper_draft/figures/data/<figure_name>.json` (or a CSV plus a small script for plot types the reference schema does not cover). Copy values exactly; note derived quantities (means, CIs) and how they were computed in a `"_source"` key or a comment in the plotting script.
3. **Render.** Run `plot_figure.py` (or your own Matplotlib/Seaborn script that follows every rule above) with `--out paper_draft/figures/<figure_name>`, producing `<figure_name>.pdf` and `<figure_name>.png`. Keep any custom plotting script in `paper_draft/figures/scripts/` so the figure can be regenerated.
4. **Include the PDF** in LaTeX: `\includegraphics[width=...]{figures/<figure_name>.pdf}`.
5. **Look at the PNG** (open the image file) and run the Final Visual Check below before writing the caption. Fix and re-render until it passes.
6. **Write the caption from the data:** what is plotted, what the error bars or bands mean (e.g., 95% CI over 5 seeds), and the key observation.

### Size for where the figure goes

The typography table assumes a figure about 6.8 in wide shown roughly at that size. Set `figsize` for the final placement so axis and tick text stays at least about 6 pt on the printed page:

| LaTeX placement | Suggested `figsize` (in) |
| --- | --- |
| Full width, `0.95\linewidth` (single-column paper) | `[6.8, 4.8]` (default) |
| One column of a two-column paper, or `0.48\textwidth` subfigure | `[5.0, 3.8]` |
| `0.32\textwidth` subfigure (3 panels) | `[4.2, 3.4]` with at most ~4 series |

For multi-panel figures, use the same `figsize`, axis limits (where comparable), and method-to-color mapping in every panel. Show the legend in one panel only, or render it once as a shared legend (`\input{figures/legend}`), instead of repeating it in each panel.

### When not to plot

- A handful of numbers with no trend is usually clearer as a table.
- Architecture or method diagrams are not data figures; this skill does not apply to them.

## Final Visual Check

Before delivering any figure, open and inspect the rendered PNG at its intended viewing size:
1. All values, error bars, and intervals match the JSON input.
2. Axis labels, tick labels, and legend entries are large, sharp, and unclipped.
3. No title appears unless requested — and if present, there is no AI-style subtitle.
4. The legend does not obscure data points, curves, bars, or CI bands.
5. Series remain distinguishable in grayscale (via line styles, markers, or hatches).
6. Both `.pdf` and `.png` outputs exist and regenerate cleanly from the JSON input.

## Source

Adapted from the ChicagoHAI visualizer (https://github.com/ChicagoHAI/visualizer, commit 5e0a892). The style rules, `scripts/plot_figure.py`, `scripts/render_all.py`, `schema/figure.schema.json`, and `examples/data/` are copied from there unchanged; NeuriCo-specific usage is in "Using This Skill in NeuriCo". Update them from upstream rather than diverging locally.
