#!/usr/bin/env python3
"""Render all example JSON specifications into PDF and PNG figures."""

from __future__ import annotations

import argparse
from pathlib import Path

from plot_figure import render_figure


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Render all JSON figure test cases.")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=repo_root / "examples" / "data",
        help="Directory containing input .json files.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=repo_root / "examples" / "figures",
        help="Directory to write rendered .pdf and .png files.",
    )
    parser.add_argument("--dpi", type=int, default=300, help="PNG resolution in DPI (default: 300).")
    args = parser.parse_args()

    json_files = sorted(args.data_dir.glob("*.json"))
    if not json_files:
        raise SystemExit(f"No .json files found in {args.data_dir}")

    for json_path in json_files:
        out_stem = args.out_dir / json_path.stem
        pdf_path, png_path = render_figure(json_path, out_stem, dpi=args.dpi)
        print(f"Rendered {json_path.name} -> {pdf_path.name}, {png_path.name}")


if __name__ == "__main__":
    main()
