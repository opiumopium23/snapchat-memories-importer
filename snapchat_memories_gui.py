"""Desktop window for the Snapchat Memories importer.

Run with:
    python snapchat_memories_gui.py
"""

import json
import os
import queue
import shutil
import subprocess
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import snapchat_memories

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
ANY = "Any"
POLL_MS = 100  # how often the window checks for messages from the worker thread
SETTINGS_FILE = Path.home() / "Library" / "Application Support" / "Snapchat Memories Importer" / "settings.json"


def load_settings() -> dict:
    """Returns the saved choices, or {} if there are none or the file can't be read."""
    try:
        settings = json.loads(SETTINGS_FILE.read_text())
        return settings if isinstance(settings, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(settings: dict) -> None:
    """Saves the choices for next time. Failing to save never stops a run."""
    try:
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        temp = SETTINGS_FILE.with_suffix(".tmp")
        temp.write_text(json.dumps(settings, indent=2))
        temp.replace(SETTINGS_FILE)
    except OSError:
        pass


class ImportStopped(Exception):
    """Raised on the worker thread when the user presses Stop."""


def format_seconds(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}:{secs:02d}"


class ImporterApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.messages = queue.Queue()  # worker thread -> window
        self.worker = None
        self.stop_requested = threading.Event()
        self.caffeinate = None
        self.stage_started = {}
        self.poll_id = None
        self.inputs_enabled = True

        root.title("Snapchat Memories Importer")
        root.minsize(640, 480)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        frame = ttk.Frame(root, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        # Folder pickers
        self.export_var = tk.StringVar()
        self.output_var = tk.StringVar()
        self.export_button = self.add_folder_row(
            frame, 0, "Export folder:", self.export_var, self.choose_export,
            "The folder with Snapchat's mydata~….zip files")
        self.output_button = self.add_folder_row(
            frame, 2, "Output folder:", self.output_var, self.choose_output,
            "Where finished photos, videos and reports are saved (about the export's size)")

        # Options
        self.merge_var = tk.BooleanVar(value=True)
        self.merge_check = ttk.Checkbutton(
            frame, text="Merge overlays onto videos (recommended)",
            variable=self.merge_var, command=self.update_merge_warning)
        self.merge_check.grid(row=4, column=0, columnspan=3, sticky="w", pady=(12, 0))
        self.merge_warning = ttk.Label(frame, text="", foreground="#c0392b", wraplength=580)
        self.merge_warning.grid(row=5, column=0, columnspan=3, sticky="w")

        # Filters
        filters = ttk.LabelFrame(frame, text="Only include", padding=8)
        filters.grid(row=6, column=0, columnspan=3, sticky="ew", pady=(12, 0))
        self.from_year_var, self.from_month_var = tk.StringVar(value=ANY), tk.StringVar(value=MONTHS[0])
        self.to_year_var, self.to_month_var = tk.StringVar(value=ANY), tk.StringVar(value=MONTHS[-1])
        ttk.Label(filters, text="From").grid(row=0, column=0, sticky="w")
        self.from_year = self.add_combobox(filters, 1, self.from_year_var, 6)
        self.from_month = self.add_combobox(filters, 2, self.from_month_var, 5, MONTHS)
        ttk.Label(filters, text="To").grid(row=0, column=3, sticky="w", padx=(16, 0))
        self.to_year = self.add_combobox(filters, 4, self.to_year_var, 6)
        self.to_month = self.add_combobox(filters, 5, self.to_month_var, 5, MONTHS)
        self.set_years(range(2016, time.localtime().tm_year + 1))
        self.photos_var, self.videos_var = tk.BooleanVar(value=True), tk.BooleanVar(value=True)
        self.photos_check = ttk.Checkbutton(filters, text="Photos", variable=self.photos_var)
        self.photos_check.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.videos_check = ttk.Checkbutton(filters, text="Videos", variable=self.videos_var)
        self.videos_check.grid(row=1, column=2, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(filters, text="Dates are Snapchat's UTC dates.", foreground="gray").grid(
            row=1, column=4, columnspan=2, sticky="w", pady=(6, 0))
        for var in (self.from_year_var, self.to_year_var):
            var.trace_add("write", lambda *_: self.update_month_boxes())

        # Start and Stop buttons
        buttons = ttk.Frame(frame)
        buttons.grid(row=7, column=0, columnspan=3, pady=12)
        self.check_button = ttk.Button(buttons, text="Check first", command=self.check)
        self.check_button.pack(side="left", padx=4)
        self.start_button = ttk.Button(buttons, text="Start", command=self.start)
        self.start_button.pack(side="left", padx=4)
        self.stop_button = ttk.Button(buttons, text="Stop", command=self.stop, state="disabled")
        self.stop_button.pack(side="left", padx=4)
        self.reports_button = ttk.Button(buttons, text="Open reports", command=self.open_reports,
                                         state="disabled")
        self.reports_button.pack(side="left", padx=4)
        self.reports_dir = None

        # Progress
        self.stage_label = ttk.Label(frame, text="Ready.")
        self.stage_label.grid(row=8, column=0, columnspan=3, sticky="w")
        self.progress = ttk.Progressbar(frame, mode="determinate")
        self.progress.grid(row=9, column=0, columnspan=3, sticky="ew", pady=4)
        self.count_label = ttk.Label(frame, text="")
        self.count_label.grid(row=10, column=0, columnspan=3, sticky="w")

        # Log
        frame.rowconfigure(11, weight=1)
        log_frame = ttk.Frame(frame)
        log_frame.grid(row=11, column=0, columnspan=3, sticky="nsew", pady=(8, 0))
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.log_text = tk.Text(log_frame, height=12, wrap="word", state="disabled",
                                font=("Menlo", 11))
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(log_frame, command=self.log_text.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.log_text["yscrollcommand"] = scrollbar.set

        self.apply_settings(load_settings())
        self.update_month_boxes()
        self.load_years()
        self.poll_id = self.root.after(POLL_MS, self.poll_messages)

    # ----- saved choices --------------------------------------------------

    def apply_settings(self, settings: dict):
        if isinstance(settings.get("export_folder"), str):
            self.export_var.set(settings["export_folder"])
        if isinstance(settings.get("output_folder"), str):
            self.output_var.set(settings["output_folder"])
        if isinstance(settings.get("merge_video_overlays"), bool):
            self.merge_var.set(settings["merge_video_overlays"])
            self.update_merge_warning()

    def current_settings(self) -> dict:
        return {
            "export_folder": self.export_var.get().strip(),
            "output_folder": self.output_var.get().strip(),
            "merge_video_overlays": self.merge_var.get(),
        }

    # ----- layout helpers -------------------------------------------------

    def add_folder_row(self, frame, row, label, variable, command, hint):
        ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w")
        ttk.Entry(frame, textvariable=variable).grid(row=row, column=1, sticky="ew", padx=8)
        button = ttk.Button(frame, text="Choose…", command=command)
        button.grid(row=row, column=2)
        ttk.Label(frame, text=hint, foreground="gray").grid(row=row + 1, column=1, sticky="w", padx=8)
        return button

    def add_combobox(self, parent, column, variable, width, values=()):
        box = ttk.Combobox(parent, textvariable=variable, values=list(values), width=width, state="readonly")
        box.grid(row=0, column=column, padx=(4, 0))
        return box

    def set_years(self, years):
        values = [ANY] + [str(y) for y in years]
        for box, var in ((self.from_year, self.from_year_var), (self.to_year, self.to_year_var)):
            box["values"] = values
            if var.get() not in values:
                var.set(ANY)

    def load_years(self):
        """Fills the year lists with the export's years, read on a background thread."""
        export = self.export_var.get().strip()
        if not export:
            return
        def read():
            try:
                years = snapchat_memories.export_years(Path(export).expanduser())
                self.messages.put(("years", years))
            except Exception:
                pass  # keep the default year list
        threading.Thread(target=read, daemon=True).start()

    def update_month_boxes(self):
        for year_var, month_box in ((self.from_year_var, self.from_month), (self.to_year_var, self.to_month)):
            month_box["state"] = "readonly" if self.inputs_enabled and year_var.get() != ANY else "disabled"

    def current_filter(self):
        """Returns the chosen snapchat_memories.Filter."""
        def month(year_var, month_var):
            if year_var.get() == ANY:
                return None
            return int(year_var.get()), MONTHS.index(month_var.get()) + 1
        return snapchat_memories.Filter(
            month(self.from_year_var, self.from_month_var), month(self.to_year_var, self.to_month_var),
            photos=self.photos_var.get(), videos=self.videos_var.get())

    def valid_filter(self):
        """Returns the Filter, or None after telling the user what's wrong."""
        selection = self.current_filter()
        try:
            selection.validate()
        except RuntimeError as e:
            messagebox.showwarning("Check the filters", str(e))
            return None
        return selection

    def choose_export(self):
        folder = filedialog.askdirectory(title="Choose the folder with your Snapchat zip files",
                                         mustexist=True)
        if folder:
            self.export_var.set(folder)
            self.load_years()

    def choose_output(self):
        folder = filedialog.askdirectory(title="Choose or create an output folder")
        if folder:
            self.output_var.set(folder)

    def update_merge_warning(self):
        if self.merge_var.get():
            self.merge_warning["text"] = ""
        else:
            self.merge_warning["text"] = (
                "Videos will be copied WITHOUT their overlays. Overlays can hide sensitive "
                "content (e.g. a hand-drawn redaction), which will then be visible.")

    def set_inputs_enabled(self, enabled: bool):
        state = "normal" if enabled else "disabled"
        for widget in (self.export_button, self.output_button, self.merge_check, self.start_button,
                       self.check_button, self.photos_check, self.videos_check):
            widget["state"] = state
        for box in (self.from_year, self.to_year):
            box["state"] = "readonly" if enabled else "disabled"
        self.inputs_enabled = enabled
        self.update_month_boxes()
        self.stop_button["state"] = "disabled" if enabled else "normal"
        has_reports = enabled and self.reports_dir is not None and self.reports_dir.is_dir()
        self.reports_button["state"] = "normal" if has_reports else "disabled"

    def append_log(self, text: str):
        self.log_text["state"] = "normal"
        self.log_text.insert("end", text + "\n")
        self.log_text.see("end")
        self.log_text["state"] = "disabled"

    # ----- running the importer -------------------------------------------

    def clear_status(self, label: str):
        self.log_text["state"] = "normal"
        self.log_text.delete("1.0", "end")
        self.log_text["state"] = "disabled"
        self.stage_label["text"] = label
        self.progress["value"] = 0
        self.count_label["text"] = ""

    def check(self):
        export = self.export_var.get().strip()
        if not export:
            messagebox.showwarning("Missing folder", "Choose an export folder first.")
            return
        selection = self.valid_filter()
        if selection is None:
            return
        output = self.output_var.get().strip()
        export_dir = Path(export).expanduser()
        output_dir = Path(output).expanduser() if output else None

        save_settings(self.current_settings())
        self.reports_dir = None
        self.set_inputs_enabled(False)
        self.stop_button["state"] = "disabled"  # a check takes seconds and writes nothing
        self.clear_status("Checking…")
        self.worker = threading.Thread(
            target=self.run_check, args=(export_dir, output_dir, self.merge_var.get(), selection),
            daemon=True)
        self.worker.start()

    def run_check(self, export_dir: Path, output_dir, merge_video_overlays: bool, selection):
        """Runs on the worker thread."""
        try:
            result = snapchat_memories.check(
                export_dir, output_dir, merge_video_overlays=merge_video_overlays,
                log=lambda text: self.messages.put(("log", text)), selection=selection)
            self.messages.put(("checked", result))
        except Exception as e:
            self.messages.put(("error", str(e) or type(e).__name__))

    def show_check(self, result: dict):
        self.set_inputs_enabled(True)
        self.stage_label["text"] = "Check finished"
        gb = 1024 ** 3
        lines = [
            f"Photos: {result['photos']:,} ({result['photos_with_overlay']:,} with overlay)",
            f"Videos: {result['videos']:,} ({result['videos_with_overlay']:,} with overlay)",
            f"Matched {result['matched']:,} of {result['groups']:,} media file groups.",
            *([f"Filter: {result['filter']} ({result['selected']:,} memories)"] if result["filter"] else []),
            *([f"Already finished in the output folder: {result['already_done']:,}"]
              if result["already_done"] else []),
            f"Space needed: about {result['size_needed'] / gb:.1f} GB",
        ]
        warnings = []
        if result["free_space"] is not None:
            lines.append(f"Free space at the output folder: {result['free_space'] / gb:.1f} GB")
            if result["free_space"] < result["size_needed"] * 1.1:
                warnings.append("The output drive may not have enough free space.")
            if result["output_not_empty"]:
                warnings.append("The output folder is not empty.")
        if result["unmatched_groups"] or result["missing_main"]:
            warnings.append(f"{result['unmatched_groups'] + result['missing_main']:,} media file group(s) "
                            "will be skipped (details in the log).")
        if warnings:
            lines += ["", *warnings]
        messagebox.showinfo("Check finished", "\n".join(lines), icon="warning" if warnings else "info")

    def start(self):
        export = self.export_var.get().strip()
        output = self.output_var.get().strip()
        if not export or not output:
            messagebox.showwarning("Missing folder", "Choose both an export folder and an output folder.")
            return
        selection = self.valid_filter()
        if selection is None:
            return
        export_dir, output_dir = Path(export).expanduser(), Path(output).expanduser()

        existing = [p for p in output_dir.glob("*") if p.name != "reports" and not p.name.startswith(".")] \
            if output_dir.is_dir() else []
        _, finished = snapchat_memories.read_done_record(output_dir)
        resume = False
        if finished:
            answer = messagebox.askyesnocancel(
                "Earlier import found",
                f"This output folder has {len(finished):,} memories finished by an earlier import.\n\n"
                "Yes: skip them and do the rest.\n"
                "No: start over and redo everything.\n"
                "Cancel: do nothing.")
            if answer is None:
                return
            resume = answer
        elif existing and not messagebox.askyesno(
                "Output folder not empty",
                f"The output folder already contains {len(existing)} item(s). "
                "Files with the same names will be overwritten. Continue?"):
            return

        save_settings(self.current_settings())
        self.set_inputs_enabled(False)
        self.clear_status("Starting…")
        self.stage_started = {}
        self.stop_requested.clear()
        self.reports_dir = None

        if shutil.which("caffeinate"):  # keep the Mac awake while this app runs
            self.caffeinate = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])

        self.worker = threading.Thread(
            target=self.run_importer,
            args=(export_dir, output_dir, self.merge_var.get(), selection, resume),
            daemon=True,
        )
        self.worker.start()

    def run_importer(self, export_dir: Path, output_dir: Path, merge_video_overlays: bool, selection,
                     resume: bool):
        """Runs on the worker thread. Never touches widgets; only puts messages on the queue."""
        def log(text):
            self.messages.put(("log", text))

        def make_progress(stage):
            def update(done, total):
                # Called between files, so stopping here never leaves a half-written file.
                if self.stop_requested.is_set():
                    raise ImportStopped
                self.messages.put(("progress", stage, done, total))
            return update

        try:
            summary = snapchat_memories.run(
                export_dir, output_dir, merge_video_overlays=merge_video_overlays,
                log=log, make_progress=make_progress, selection=selection, resume=resume)
            self.messages.put(("done", summary))
        except ImportStopped:
            self.messages.put(("stopped",))
        except Exception as e:
            self.messages.put(("error", str(e) or type(e).__name__))

    def poll_messages(self):
        """Runs on the window's thread: applies every message the worker has sent."""
        try:
            while True:
                message = self.messages.get_nowait()
                kind = message[0]
                if kind == "log":
                    self.append_log(message[1])
                elif kind == "progress":
                    self.show_progress(*message[1:])
                elif kind == "done":
                    self.finish(message[1])
                elif kind == "years":
                    self.set_years(message[1])
                elif kind == "checked":
                    self.show_check(message[1])
                elif kind == "stopped":
                    self.stopped()
                elif kind == "error":
                    self.fail(message[1])
        except queue.Empty:
            pass
        self.poll_id = self.root.after(POLL_MS, self.poll_messages)

    def show_progress(self, stage, done, total):
        start = self.stage_started.setdefault(stage, time.monotonic())
        elapsed = time.monotonic() - start
        if not self.stop_requested.is_set():
            self.stage_label["text"] = stage
        self.progress["maximum"] = max(total, 1)
        self.progress["value"] = done if total else 1
        timing = f"{format_seconds(elapsed)} elapsed"
        if 0 < done < total:
            timing += f", about {format_seconds(elapsed / done * (total - done))} left"
        self.count_label["text"] = f"{done:,} of {total:,}  ·  {timing}"

    def stop_caffeinate(self):
        if self.caffeinate:
            self.caffeinate.terminate()
            self.caffeinate = None

    def open_reports(self):
        if self.reports_dir and self.reports_dir.is_dir():
            subprocess.run(["open", str(self.reports_dir)])

    def finish(self, summary: dict):
        self.stop_caffeinate()
        self.reports_dir = Path(summary["reports_dir"])
        self.set_inputs_enabled(True)
        self.stage_label["text"] = "Done."
        self.count_label["text"] = ""

        lines = [
            f"Matched {summary['matched']:,} of {summary['groups']:,} memories.",
            *([f"Filter: {summary['filter']} ({summary['selected']:,} memories)"] if summary["filter"] else []),
            f"Wrote {summary['photos']:,} photos and {summary['videos']:,} videos.",
            *([f"Skipped {summary['skipped']:,} already finished."] if summary["skipped"] else []),
        ]
        warnings = []
        if summary["photos_without_overlay"]:
            warnings.append(f"{summary['photos_without_overlay']} photo(s) saved WITHOUT their overlay.")
        if summary["videos_without_overlay"]:
            warnings.append(f"{summary['videos_without_overlay']} video(s) saved WITHOUT their overlay.")
        if summary["metadata_failures"]:
            warnings.append(f"{summary['metadata_failures']} file(s) failed to get their date/location.")
        if warnings:
            lines += ["", "Please review (details in the log and the reports, via Open reports):", *warnings]
        lines += ["", "Open the output folder?"]

        if messagebox.askyesno("Finished", "\n".join(lines), icon="warning" if warnings else "info"):
            subprocess.run(["open", str(summary["output_dir"])])

    def stop(self):
        self.stop_requested.set()
        self.stop_button["state"] = "disabled"
        self.stage_label["text"] = "Stopping after the current file…"

    def stopped(self):
        self.stop_caffeinate()
        self.set_inputs_enabled(True)
        self.stage_label["text"] = "Stopped."
        self.count_label["text"] = ""
        self.append_log("\nStopped by user. The output folder is incomplete; "
                        "press Start again and choose to skip what's finished.")

    def fail(self, error: str):
        self.stop_caffeinate()
        self.set_inputs_enabled(True)
        self.stage_label["text"] = "Stopped with an error."
        self.append_log(f"\nError: {error}")
        messagebox.showerror("Error", error)

    def on_close(self):
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(
                    "Import still running",
                    "Quitting now stops the import and leaves the output folder incomplete. Quit anyway?"):
                return
            self.stop_requested.set()
        self.stop_caffeinate()
        if self.poll_id:
            self.root.after_cancel(self.poll_id)
        self.root.destroy()


def main():
    root = tk.Tk()
    ImporterApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
