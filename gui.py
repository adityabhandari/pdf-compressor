#!/usr/bin/env python3
"""Tkinter GUI for the PDF & image compressor.

Features:
- Input / output folder pickers.
- Quick-tweak profiles: a size preset (500KB ... 20KB / Custom) and a
  quality-priority preset (Max legibility / Balanced / Smallest file).
- A predictive "Estimate sizes" pass (fast, no files written).
- A "Compress" run, both on a worker thread with a progress bar and a
  results table so the window stays responsive.
"""

from __future__ import annotations

import os
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from compressor import (
    DEFAULT_TARGET_KB,
    PROFILES,
    SIZE_PRESETS,
    CompressionResult,
    EstimateResult,
    compress_folder,
    estimate_folder,
    get_profile,
)

DEFAULT_INPUT = "original files"
DEFAULT_OUTPUT = "compressed files"
CUSTOM_LABEL = "Custom"

# Quality dropdown: label -> profile key.
_QUALITY_LABELS = {p.label: key for key, p in PROFILES.items()}


def _fmt_kb(kb: float) -> str:
    if kb >= 1024:
        return f"{kb / 1024:.2f} MB"
    return f"{kb:.1f} KB"


class CompressorApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title("PDF & Image Compressor")
        root.minsize(760, 520)

        # Thread-safe channel for worker -> UI messages.
        self._msgq: "queue.Queue[tuple]" = queue.Queue()
        self._busy = False

        self.input_var = tk.StringVar(value=os.path.abspath(DEFAULT_INPUT))
        self.output_var = tk.StringVar(value=os.path.abspath(DEFAULT_OUTPUT))
        self.size_preset_var = tk.StringVar(value="500 KB")
        self.target_var = tk.StringVar(value=str(DEFAULT_TARGET_KB))
        self.quality_var = tk.StringVar(value="Balanced")
        self.enhance_var = tk.BooleanVar(value=True)
        self.status_var = tk.StringVar(value="Ready.")

        self._build_ui()
        self.root.after(100, self._drain_queue)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        pad = {"padx": 8, "pady": 4}
        main = ttk.Frame(self.root, padding=12)
        main.pack(fill="both", expand=True)
        main.columnconfigure(1, weight=1)

        # Folders
        ttk.Label(main, text="Input folder:").grid(row=0, column=0, sticky="w", **pad)
        ttk.Entry(main, textvariable=self.input_var).grid(row=0, column=1, sticky="ew", **pad)
        ttk.Button(main, text="Browse...", command=self._pick_input).grid(row=0, column=2, **pad)

        ttk.Label(main, text="Output folder:").grid(row=1, column=0, sticky="w", **pad)
        ttk.Entry(main, textvariable=self.output_var).grid(row=1, column=1, sticky="ew", **pad)
        ttk.Button(main, text="Browse...", command=self._pick_output).grid(row=1, column=2, **pad)

        # Profiles row
        profiles = ttk.LabelFrame(main, text="Profiles (quick tweaks)", padding=8)
        profiles.grid(row=2, column=0, columnspan=3, sticky="ew", **pad)
        for c in (1, 3, 5):
            profiles.columnconfigure(c, weight=1)

        ttk.Label(profiles, text="Size preset:").grid(row=0, column=0, sticky="w", padx=6, pady=4)
        size_box = ttk.Combobox(
            profiles, textvariable=self.size_preset_var, state="readonly",
            values=list(SIZE_PRESETS.keys()) + [CUSTOM_LABEL], width=10,
        )
        size_box.grid(row=0, column=1, sticky="w", padx=6, pady=4)
        size_box.bind("<<ComboboxSelected>>", self._on_size_preset)

        ttk.Label(profiles, text="Target (KB):").grid(row=0, column=2, sticky="e", padx=6, pady=4)
        self.target_entry = ttk.Entry(profiles, textvariable=self.target_var, width=10)
        self.target_entry.grid(row=0, column=3, sticky="w", padx=6, pady=4)
        self.target_entry.configure(state="disabled")  # locked unless Custom
        self.target_entry.bind("<KeyRelease>", lambda e: self._to_custom_if_needed())

        ttk.Label(profiles, text="Quality:").grid(row=0, column=4, sticky="e", padx=6, pady=4)
        quality_box = ttk.Combobox(
            profiles, textvariable=self.quality_var, state="readonly",
            values=[p.label for p in PROFILES.values()], width=16,
        )
        quality_box.grid(row=0, column=5, sticky="w", padx=6, pady=4)

        ttk.Checkbutton(
            profiles, text="Enhance contrast (fix faded scans)",
            variable=self.enhance_var,
        ).grid(row=1, column=0, columnspan=6, sticky="w", padx=6, pady=(2, 4))

        # Action buttons
        actions = ttk.Frame(main)
        actions.grid(row=3, column=0, columnspan=3, sticky="ew", **pad)
        self.estimate_btn = ttk.Button(actions, text="Estimate sizes", command=self._start_estimate)
        self.estimate_btn.pack(side="left", padx=(0, 8))
        self.compress_btn = ttk.Button(actions, text="Compress", command=self._start_compress)
        self.compress_btn.pack(side="left")

        # Progress
        self.progress = ttk.Progressbar(main, mode="determinate")
        self.progress.grid(row=4, column=0, columnspan=3, sticky="ew", **pad)

        # Results table
        cols = ("file", "current", "result", "saved", "status")
        self.tree = ttk.Treeview(main, columns=cols, show="headings", height=12)
        headings = {
            "file": "File", "current": "Current",
            "result": "Est./Final", "saved": "Saved", "status": "Status",
        }
        widths = {"file": 300, "current": 90, "result": 100, "saved": 70, "status": 120}
        for c in cols:
            self.tree.heading(c, text=headings[c])
            anchor = "w" if c == "file" else "center"
            self.tree.column(c, width=widths[c], anchor=anchor)
        self.tree.grid(row=5, column=0, columnspan=3, sticky="nsew", **pad)
        main.rowconfigure(5, weight=1)

        vsb = ttk.Scrollbar(main, orient="vertical", command=self.tree.yview)
        vsb.grid(row=5, column=3, sticky="ns")
        self.tree.configure(yscrollcommand=vsb.set)

        ttk.Label(main, textvariable=self.status_var, relief="sunken", anchor="w").grid(
            row=6, column=0, columnspan=4, sticky="ew", padx=8, pady=(6, 0)
        )

    # -------------------------------------------------------------- handlers
    def _pick_input(self) -> None:
        d = filedialog.askdirectory(initialdir=self._safe_dir(self.input_var.get()))
        if d:
            self.input_var.set(d)

    def _pick_output(self) -> None:
        d = filedialog.askdirectory(initialdir=self._safe_dir(self.output_var.get()))
        if d:
            self.output_var.set(d)

    @staticmethod
    def _safe_dir(path: str) -> str:
        return path if os.path.isdir(path) else os.getcwd()

    def _on_size_preset(self, _event=None) -> None:
        preset = self.size_preset_var.get()
        if preset == CUSTOM_LABEL:
            self.target_entry.configure(state="normal")
            self.target_entry.focus_set()
        else:
            self.target_entry.configure(state="disabled")
            self.target_var.set(str(SIZE_PRESETS[preset]))

    def _to_custom_if_needed(self) -> None:
        if str(self.target_entry.cget("state")) == "normal":
            self.size_preset_var.set(CUSTOM_LABEL)

    def _read_target(self) -> float | None:
        try:
            value = float(self.target_var.get())
            if value <= 0:
                raise ValueError
            return value
        except ValueError:
            messagebox.showerror("Invalid target", "Target size must be a positive number of KB.")
            return None

    # ------------------------------------------------------------- run: estimate
    def _start_estimate(self) -> None:
        self._start_job(estimate=True)

    def _start_compress(self) -> None:
        self._start_job(estimate=False)

    def _start_job(self, estimate: bool) -> None:
        if self._busy:
            return
        target = self._read_target()
        if target is None:
            return
        in_dir = self.input_var.get().strip()
        out_dir = self.output_var.get().strip()
        if not os.path.isdir(in_dir):
            messagebox.showerror("Missing folder", f"Input folder not found:\n{in_dir}")
            return

        profile = get_profile(_QUALITY_LABELS.get(self.quality_var.get(), "balanced"))
        enhance = bool(self.enhance_var.get())
        self._clear_results()
        self._set_busy(True)
        verb = "Estimating" if estimate else "Compressing"
        self.status_var.set(
            f"{verb}... (profile: {profile.label}, target: {_fmt_kb(target)}"
            f", enhance: {'on' if enhance else 'off'})"
        )

        args = (in_dir, out_dir, target, profile, estimate, enhance)
        threading.Thread(target=self._worker, args=args, daemon=True).start()

    def _worker(self, in_dir, out_dir, target, profile, estimate, enhance) -> None:
        try:
            if estimate:
                def cb(i, total, result: EstimateResult) -> None:
                    self._msgq.put(("progress", i, total))
                    self._msgq.put(("est_row", result))
                estimate_folder(
                    in_dir, target, profile, progress_cb=cb, enhance_contrast=enhance
                )
            else:
                def cb(i, total, result: CompressionResult) -> None:
                    self._msgq.put(("progress", i, total))
                    self._msgq.put(("comp_row", result))
                compress_folder(
                    in_dir, out_dir, target, profile, progress_cb=cb, enhance_contrast=enhance
                )
            self._msgq.put(("done", estimate, None))
        except Exception as exc:  # noqa: BLE001
            self._msgq.put(("done", estimate, str(exc)))

    # ------------------------------------------------------------- UI updates
    def _drain_queue(self) -> None:
        try:
            while True:
                msg = self._msgq.get_nowait()
                kind = msg[0]
                if kind == "progress":
                    _, i, total = msg
                    self.progress.configure(maximum=max(total, 1), value=i)
                    self.status_var.set(f"Processing {i}/{total}...")
                elif kind == "est_row":
                    self._add_estimate_row(msg[1])
                elif kind == "comp_row":
                    self._add_compress_row(msg[1])
                elif kind == "done":
                    self._on_done(estimate=msg[1], error=msg[2])
        except queue.Empty:
            pass
        self.root.after(100, self._drain_queue)

    def _add_estimate_row(self, r: EstimateResult) -> None:
        if r.status == "error":
            values = (r.name, _fmt_kb(r.current_kb), "-", "-", f"ERROR: {r.message}")
        elif r.status == "skipped":
            values = (r.name, _fmt_kb(r.current_kb), "-", "-", "skipped")
        elif r.status == "already_ok":
            values = (r.name, _fmt_kb(r.current_kb), _fmt_kb(r.current_kb), "0.0%", "already OK")
        else:
            fits = "fits" if r.will_meet_target else "over target"
            values = (
                r.name, _fmt_kb(r.current_kb), f"~{_fmt_kb(r.estimated_kb)}",
                f"{r.percent_saved:.0f}%", fits,
            )
        self.tree.insert("", "end", values=values)

    def _add_compress_row(self, r: CompressionResult) -> None:
        label = {
            "copied": "copied (already OK)", "compressed": "compressed",
            "over_target": "over target (smallest kept)", "skipped": "skipped",
            "error": f"ERROR: {r.message}",
        }.get(r.status, r.status)
        if r.status == "error":
            values = (r.name, "-", "-", "-", label)
        else:
            values = (
                r.name, _fmt_kb(r.original_kb), _fmt_kb(r.new_kb),
                f"{r.percent_saved:.0f}%", label,
            )
        self.tree.insert("", "end", values=values)

    def _on_done(self, estimate: bool, error) -> None:
        self._set_busy(False)
        if error:
            self.status_var.set("Error.")
            messagebox.showerror("Error", error)
            return
        n = len(self.tree.get_children())
        if estimate:
            self.status_var.set(f"Estimate complete: {n} file(s). No files written.")
        else:
            self.status_var.set(
                f"Done: {n} file(s) written to {self.output_var.get()}"
            )

    def _clear_results(self) -> None:
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.progress.configure(value=0)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        self.estimate_btn.configure(state=state)
        self.compress_btn.configure(state=state)


def main() -> None:
    root = tk.Tk()
    CompressorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
