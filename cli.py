#!/usr/bin/env python3
"""Command-line interface for the PDF & image compressor.

Usage:
    python cli.py [input_dir] [-o output_dir] [-t target_kb]
                  [--quality {max,balanced,smallest}] [--estimate]

Defaults to compressing everything in "original files" into "compressed files"
with a 500KB target using the "balanced" quality profile.
"""

from __future__ import annotations

import argparse
import sys
from typing import List

from compressor import (
    DEFAULT_TARGET_KB,
    PROFILES,
    CompressionResult,
    EstimateResult,
    compress_folder,
    estimate_folder,
    get_profile,
)

DEFAULT_INPUT = "original files"
DEFAULT_OUTPUT = "compressed files"

_STATUS_LABEL = {
    "copied": "COPIED",
    "compressed": "OK",
    "over_target": "OVER",
    "skipped": "SKIP",
    "error": "ERROR",
    "estimated": "EST",
    "already_ok": "COPIED",
}


def _fmt_kb(kb: float) -> str:
    if kb >= 1024:
        return f"{kb / 1024:.2f} MB"
    return f"{kb:.1f} KB"


def _print_compress_report(results: List[CompressionResult], target_kb: float) -> int:
    if not results:
        print("No supported files found to compress.")
        return 0

    name_w = max(max(len(r.name) for r in results), len("File"))
    header = f"{'File':<{name_w}}  {'Original':>10}  {'New':>10}  {'Saved':>7}  Status"
    print(header)
    print("-" * len(header))

    n_ok = n_over = n_error = 0
    for r in results:
        label = _STATUS_LABEL.get(r.status, r.status.upper())
        if r.status == "error":
            n_error += 1
            print(f"{r.name:<{name_w}}  {'-':>10}  {'-':>10}  {'-':>7}  {label}: {r.message}")
            continue
        if r.status == "over_target":
            n_over += 1
        else:
            n_ok += 1
        print(
            f"{r.name:<{name_w}}  {_fmt_kb(r.original_kb):>10}  "
            f"{_fmt_kb(r.new_kb):>10}  {r.percent_saved:>6.1f}%  {label}"
        )

    print("-" * len(header))
    print(
        f"Target: {_fmt_kb(target_kb)}  |  "
        f"{n_ok} under target, {n_over} over target, {n_error} error(s)"
    )
    if n_over:
        print(
            "Note: files marked OVER could not be reduced below the target; "
            "the smallest achievable version was kept."
        )
    return 1 if n_error else 0


def _print_estimate_report(results: List[EstimateResult], target_kb: float) -> int:
    if not results:
        print("No supported files found to estimate.")
        return 0

    name_w = max(max(len(r.name) for r in results), len("File"))
    header = f"{'File':<{name_w}}  {'Current':>10}  {'Est.':>10}  {'Saved':>7}  Fits?"
    print(header)
    print("-" * len(header))

    n_fit = n_error = 0
    for r in results:
        if r.status == "error":
            n_error += 1
            print(f"{r.name:<{name_w}}  {'-':>10}  {'-':>10}  {'-':>7}  ERROR: {r.message}")
            continue
        fits = "YES" if r.will_meet_target else "NO"
        if r.will_meet_target:
            n_fit += 1
        print(
            f"{r.name:<{name_w}}  {_fmt_kb(r.current_kb):>10}  "
            f"{_fmt_kb(r.estimated_kb):>10}  {r.percent_saved:>6.1f}%  {fits}"
        )

    print("-" * len(header))
    print(
        f"Target: {_fmt_kb(target_kb)}  |  estimate only (no files written)  |  "
        f"{n_fit}/{len(results) - n_error} predicted to fit"
    )
    return 1 if n_error else 0


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compress PDFs and images to under a target size (default 500KB)."
    )
    parser.add_argument(
        "input_dir", nargs="?", default=DEFAULT_INPUT,
        help=f'Folder of files to process (default: "{DEFAULT_INPUT}")',
    )
    parser.add_argument(
        "-o", "--output", default=DEFAULT_OUTPUT,
        help=f'Output folder (default: "{DEFAULT_OUTPUT}")',
    )
    parser.add_argument(
        "-t", "--target", type=float, default=DEFAULT_TARGET_KB,
        help=f"Target size in KB (default: {DEFAULT_TARGET_KB})",
    )
    parser.add_argument(
        "-q", "--quality", choices=sorted(PROFILES.keys()), default="balanced",
        help="Quality profile: max (legibility), balanced, or smallest (default: balanced)",
    )
    parser.add_argument(
        "--estimate", action="store_true",
        help="Only predict achievable sizes (fast); do not write output files.",
    )
    parser.add_argument(
        "--enhance",
        dest="enhance_contrast",
        action="store_true",
        default=True,
        help="Boost contrast/sharpness so scans stay legible (default: on).",
    )
    parser.add_argument(
        "--no-enhance",
        dest="enhance_contrast",
        action="store_false",
        help="Disable automatic contrast enhancement.",
    )
    args = parser.parse_args(argv)

    profile = get_profile(args.quality)
    enhance = args.enhance_contrast
    enhance_note = "enhance on" if enhance else "enhance off"

    if args.estimate:
        print(
            f'Estimating "{args.input_dir}" '
            f"(target {_fmt_kb(args.target)}, profile: {profile.label}, {enhance_note})\n"
        )

        def est_progress(i: int, total: int, result: EstimateResult) -> None:
            print(f"[{i}/{total}] {result.name} ... ~{_fmt_kb(result.estimated_kb)}")

        try:
            results = estimate_folder(
                args.input_dir, args.target, profile,
                progress_cb=est_progress, enhance_contrast=enhance,
            )
        except (NotADirectoryError, RuntimeError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print()
        return _print_estimate_report(results, args.target)

    print(
        f'Compressing "{args.input_dir}" -> "{args.output}" '
        f"(target {_fmt_kb(args.target)}, profile: {profile.label}, {enhance_note})\n"
    )

    def progress(i: int, total: int, result: CompressionResult) -> None:
        print(f"[{i}/{total}] {result.name} ... {result.status}")

    try:
        results = compress_folder(
            args.input_dir, args.output, args.target, profile,
            progress_cb=progress, enhance_contrast=enhance,
        )
    except (NotADirectoryError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    print()
    return _print_compress_report(results, args.target)


if __name__ == "__main__":
    raise SystemExit(main())
