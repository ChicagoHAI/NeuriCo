#!/usr/bin/env python3
"""Example publication-ready figure renderer from structured JSON input.

Reference Matplotlib implementation of the fixed style guidelines in SKILL.md.
Reads a JSON figure specification (see schema/figure.schema.json) and writes
both a vector PDF (.pdf) and high-resolution PNG (.png, 300 dpi).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

# Okabe-Ito high-contrast colorblind-safe palette
OKABE_ITO: list[str] = [
    "#0072B2",  # Deep Blue
    "#D55E00",  # Vermilion
    "#009E73",  # Bluish Green
    "#CC79A7",  # Reddish Purple
    "#E69F00",  # Amber / Orange
    "#56B4E9",  # Sky Blue
    "#4D4D4D",  # Neutral Dark
]

LINE_STYLES: list[Any] = [
    "-",
    "--",
    "-.",
    ":",
    (0, (5, 1.5)),
    (0, (3, 1, 1, 1)),
]

MARKERS: list[str] = ["o", "s", "^", "D", "v", "P", "X"]

BAR_HATCHES: list[str] = ["///", "...", "xxx", "\\\\", "+++", ""]

SANS_FONTS: list[str] = ["Helvetica Neue", "Helvetica", "Arial", "DejaVu Sans"]

STYLE_RC: dict[str, Any] = {
    "font.family": "sans-serif",
    "font.sans-serif": SANS_FONTS,
    "figure.facecolor": "white",
    "axes.facecolor": "white",
    "axes.edgecolor": "#222222",
    "axes.linewidth": 1.2,
    "axes.labelcolor": "#111111",
    "axes.labelsize": 17,
    "axes.titlesize": 18,
    "xtick.color": "#222222",
    "ytick.color": "#222222",
    "xtick.labelsize": 15,
    "ytick.labelsize": 15,
    "legend.fontsize": 15,
    "legend.title_fontsize": 15,
    "pdf.fonttype": 42,
    "ps.fonttype": 42,
    "hatch.linewidth": 0.9,
}


def _validate_spec(spec: dict[str, Any]) -> None:
    required = ("plot_type", "x_label", "y_label", "series")
    for key in required:
        if key not in spec:
            raise ValueError(f"Missing required field '{key}' in figure JSON.")

    plot_type = spec["plot_type"]
    valid_types = ("line", "bar", "loglog", "confidence_interval")
    if plot_type not in valid_types:
        raise ValueError(f"Unsupported plot_type '{plot_type}'. Expected one of {valid_types}.")

    series = spec["series"]
    if not isinstance(series, list) or len(series) == 0:
        raise ValueError("'series' must be a non-empty list.")

    if plot_type == "bar":
        categories = spec.get("categories")
        if not categories:
            raise ValueError("Bar plots require a non-empty 'categories' list.")
        for s in series:
            if len(s["y"]) != len(categories):
                raise ValueError(
                    f"Series '{s.get('name')}' length ({len(s['y'])}) does not match "
                    f"categories length ({len(categories)})."
                )
    else:
        for s in series:
            if "x" not in s or len(s["x"]) != len(s["y"]):
                raise ValueError(
                    f"Series '{s.get('name')}' must provide 'x' and 'y' arrays of equal length."
                )

    for s in series:
        _uncertainty_bounds(s, require_bounds_contain_y=(plot_type == "bar"))


def _uncertainty_bounds(
    s: dict[str, Any],
    require_bounds_contain_y: bool = False,
) -> tuple[np.ndarray, np.ndarray] | None:
    """Return the (lower, upper) uncertainty bounds for a series, or None.

    A series gives its uncertainty either as a symmetric ``y_err`` or as explicit
    ``y_low`` and ``y_high`` bounds. Supplying only one bound, or both forms at
    once, is an error so that error bars are never silently dropped.
    """
    name = s.get("name")
    y = np.asarray(s["y"], dtype=float)
    has_low = s.get("y_low") is not None
    has_high = s.get("y_high") is not None
    has_err = s.get("y_err") is not None

    if has_low != has_high:
        given, missing = ("y_low", "y_high") if has_low else ("y_high", "y_low")
        raise ValueError(
            f"Series '{name}' provides '{given}' without '{missing}'. "
            "Give both bounds, or use 'y_err' for symmetric uncertainty."
        )
    if has_err and has_low:
        raise ValueError(
            f"Series '{name}' provides both 'y_err' and 'y_low'/'y_high'. Use only one."
        )

    if has_low:
        low = np.asarray(s["y_low"], dtype=float)
        high = np.asarray(s["y_high"], dtype=float)
        for key, arr in (("y_low", low), ("y_high", high)):
            if arr.shape != y.shape:
                raise ValueError(
                    f"Series '{name}' '{key}' length ({arr.size}) does not match 'y' length ({y.size})."
                )
        if np.any(low > high):
            raise ValueError(f"Series '{name}' has 'y_low' greater than 'y_high'.")
        if require_bounds_contain_y and (np.any(low > y) or np.any(high < y)):
            raise ValueError(
                f"Series '{name}' error bars must satisfy y_low <= y <= y_high."
            )
        return low, high

    if has_err:
        err = np.asarray(s["y_err"], dtype=float)
        if err.shape != y.shape:
            raise ValueError(
                f"Series '{name}' 'y_err' length ({err.size}) does not match 'y' length ({y.size})."
            )
        if np.any(err < 0):
            raise ValueError(f"Series '{name}' 'y_err' values must be non-negative.")
        return y - err, y + err

    return None


def _should_use_markers(spec: dict[str, Any], series_len: int, series_override: Any) -> bool:
    if series_override is not None:
        return bool(series_override)
    mode = spec.get("markers", "auto")
    if mode == "auto":
        threshold = int(spec.get("marker_threshold", 15))
        return series_len <= threshold
    return bool(mode)


def _apply_axes_style(ax: plt.Axes, spec: dict[str, Any]) -> None:
    # Full 4-sided box frame
    for side in ("top", "right", "bottom", "left"):
        ax.spines[side].set_visible(True)
        ax.spines[side].set_color("#222222")
        ax.spines[side].set_linewidth(1.2)

    ax.tick_params(axis="both", which="major", width=1.1, length=5.5, direction="out")
    ax.tick_params(axis="both", which="minor", width=0.8, length=3.0, direction="out")
    ax.set_axisbelow(True)

    default_grid = "y" if spec["plot_type"] == "bar" else "both"
    grid_mode = spec.get("grid", default_grid)
    if grid_mode == "both":
        ax.grid(axis="both", which="major", linestyle="--", linewidth=0.75, alpha=0.35, color="#999999")
    elif grid_mode == "y":
        ax.grid(axis="y", which="major", linestyle="--", linewidth=0.75, alpha=0.38, color="#999999")
        ax.grid(axis="x", visible=False)
    elif grid_mode == "x":
        ax.grid(axis="x", which="major", linestyle="--", linewidth=0.75, alpha=0.38, color="#999999")
        ax.grid(axis="y", visible=False)
    else:
        ax.grid(False)

    ax.set_xlabel(spec["x_label"], labelpad=8)
    ax.set_ylabel(spec["y_label"], labelpad=8)

    title = spec.get("title")
    if title:
        ax.set_title(title, pad=10, fontweight="medium")


def _apply_scales_and_limits(ax: plt.Axes, spec: dict[str, Any]) -> None:
    plot_type = spec["plot_type"]
    x_scale = "log" if plot_type == "loglog" else spec.get("x_scale", "linear")
    y_scale = "log" if plot_type == "loglog" else spec.get("y_scale", "linear")

    if x_scale == "log2":
        ax.set_xscale("log", base=2)
    elif x_scale == "log":
        ax.set_xscale("log", base=10)

    if y_scale == "log2":
        ax.set_yscale("log", base=2)
    elif y_scale == "log":
        ax.set_yscale("log", base=10)

    if "x_ticks" in spec and spec["x_ticks"] is not None:
        ax.set_xticks(spec["x_ticks"])
        if "x_tick_labels" in spec and spec["x_tick_labels"] is not None:
            ax.set_xticklabels(spec["x_tick_labels"])
        elif x_scale == "log2":
            ax.set_xticklabels([f"{t:g}" for t in spec["x_ticks"]])

    if "y_ticks" in spec and spec["y_ticks"] is not None:
        ax.set_yticks(spec["y_ticks"])

    if "x_lim" in spec and spec["x_lim"] is not None:
        ax.set_xlim(spec["x_lim"][0], spec["x_lim"][1])
    if "y_lim" in spec and spec["y_lim"] is not None:
        ax.set_ylim(spec["y_lim"][0], spec["y_lim"][1])


def _apply_legend(ax: plt.Axes, spec: dict[str, Any]) -> None:
    legend_cfg = spec.get("legend", {})
    if not legend_cfg.get("show", True):
        return

    loc = legend_cfg.get("loc", "best")
    ncol = int(legend_cfg.get("ncol", 1))
    title = legend_cfg.get("title")

    if loc == "above":
        ax.legend(
            loc="lower center",
            bbox_to_anchor=(0.5, 1.02),
            ncol=ncol,
            title=title,
            frameon=False,
            columnspacing=1.2,
            handlelength=2.4,
            handletextpad=0.6,
        )
    else:
        ax.legend(
            loc=loc,
            ncol=ncol,
            title=title,
            frameon=True,
            facecolor="white",
            edgecolor="#CCCCCC",
            framealpha=0.92,
            borderpad=0.5,
            handlelength=2.4,
            handletextpad=0.6,
            columnspacing=1.1,
        )


def _plot_line_like(ax: plt.Axes, spec: dict[str, Any]) -> None:
    ci_alpha = float(spec.get("ci_alpha", 0.22))
    for i, s in enumerate(spec["series"]):
        x = np.asarray(s["x"], dtype=float)
        y = np.asarray(s["y"], dtype=float)
        color = s.get("color") or OKABE_ITO[i % len(OKABE_ITO)]
        ls = s.get("linestyle") or LINE_STYLES[i % len(LINE_STYLES)]

        use_marker = _should_use_markers(spec, len(x), s.get("marker"))
        marker = None
        if use_marker:
            marker = s.get("marker") if isinstance(s.get("marker"), str) else MARKERS[i % len(MARKERS)]

        # Optional confidence interval band (y_low/y_high or y +/- y_err)
        bounds = _uncertainty_bounds(s)
        if bounds is not None:
            ax.fill_between(
                x,
                bounds[0],
                bounds[1],
                color=color,
                alpha=ci_alpha,
                linewidth=0,
                zorder=2,
            )

        ax.plot(
            x,
            y,
            label=s["name"],
            color=color,
            linestyle=ls,
            linewidth=2.6,
            marker=marker,
            markersize=9.5 if marker else 0,
            markerfacecolor=color,
            markeredgecolor="white",
            markeredgewidth=1.0,
            zorder=3,
        )


def _plot_bar(ax: plt.Axes, spec: dict[str, Any]) -> None:
    categories = spec["categories"]
    series = spec["series"]
    n_series = len(series)
    x = np.arange(len(categories), dtype=float)

    total_width = min(0.80, 0.27 * n_series)
    bar_width = total_width / n_series
    use_hatches = bool(spec.get("bar_hatches", True))

    for i, s in enumerate(series):
        y = np.asarray(s["y"], dtype=float)
        bounds = _uncertainty_bounds(s, require_bounds_contain_y=True)
        # Matplotlib takes asymmetric error bars as [distance below, distance above].
        y_err = None if bounds is None else np.vstack([y - bounds[0], bounds[1] - y])
        color = s.get("color") or OKABE_ITO[i % len(OKABE_ITO)]
        hatch = None
        if use_hatches:
            hatch = s.get("hatch") if s.get("hatch") is not None else BAR_HATCHES[i % len(BAR_HATCHES)]

        offset = (i - (n_series - 1) / 2.0) * bar_width
        ax.bar(
            x + offset,
            y,
            width=bar_width,
            yerr=y_err,
            capsize=4.5 if y_err is not None else 0,
            label=s["name"],
            color=color,
            alpha=0.88,
            edgecolor="#222222",
            linewidth=1.1,
            hatch=hatch if hatch else None,
            error_kw={"elinewidth": 1.35, "ecolor": "#222222", "capthick": 1.25},
            zorder=3,
        )

    ax.set_xticks(x)
    ax.set_xticklabels(categories)


def render_figure(
    json_path: Path | str,
    out_stem: Path | str,
    dpi: int = 300,
) -> tuple[Path, Path]:
    """Render a JSON figure spec to both <out_stem>.pdf and <out_stem>.png."""
    json_path = Path(json_path)
    out_stem = Path(out_stem)
    out_stem.parent.mkdir(parents=True, exist_ok=True)

    with json_path.open("r", encoding="utf-8") as f:
        spec = json.load(f)

    _validate_spec(spec)

    figsize = tuple(spec.get("figsize", [6.8, 4.8]))
    with plt.rc_context(STYLE_RC):
        fig, ax = plt.subplots(figsize=figsize)

        if spec["plot_type"] == "bar":
            _plot_bar(ax, spec)
        else:
            _plot_line_like(ax, spec)

        _apply_scales_and_limits(ax, spec)
        _apply_axes_style(ax, spec)
        _apply_legend(ax, spec)

        fig.tight_layout()

        pdf_path = out_stem.with_suffix(".pdf")
        png_path = out_stem.with_suffix(".png")

        fig.savefig(pdf_path, bbox_inches="tight", pad_inches=0.08)
        fig.savefig(png_path, dpi=dpi, bbox_inches="tight", pad_inches=0.08)
        plt.close(fig)

    return pdf_path, png_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Render a scientific figure from JSON to PDF and PNG.")
    parser.add_argument("input_json", type=Path, help="Path to input figure JSON file.")
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output path stem without extension (e.g. examples/figures/line_plot).",
    )
    parser.add_argument("--dpi", type=int, default=300, help="PNG resolution in DPI (default: 300).")
    args = parser.parse_args()

    out_stem = args.out if args.out is not None else args.input_json.with_suffix("")
    pdf_path, png_path = render_figure(args.input_json, out_stem, dpi=args.dpi)
    print(f"Saved {pdf_path} and {png_path}")


if __name__ == "__main__":
    main()
