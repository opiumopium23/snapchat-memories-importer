"""Snapchat Memories importer.

Matches the media files in a Snapchat "Memories" export to their entries in
memories_history.json, merges overlays onto photos and videos, writes the real
date and GPS location into each file, and names each file by its timestamp.
The output is ready to import into Apple Photos.

Reads the export either straight from Snapchat's mydata~*.zip files, or from
an unzipped export folder.

Usage:
    python snapchat_memories.py <export folder> --output <folder> [options]

Run with --help to see all options.
"""

import argparse
import calendar
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import uuid
import zipfile
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import exiftool
from PIL import Image

MEDIA_EXTENSIONS = {".jpg", ".jpeg", ".png", ".mp4", ".mov"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg"}
VIDEO_EXTENSIONS = {".mp4", ".mov"}
TOLERANCE_SECONDS = 2
LOCATION_PATTERN = re.compile(r"Latitude,\s*Longitude:\s*(-?\d+\.?\d*),\s*(-?\d+\.?\d*)")

ZIP_NAME_PATTERN = re.compile(r"^(mydata~[^-.]+)(?:-(\d+))?\.zip$")
TEMP_PREFIX = ".snapchat-memories-tmp-"
DONE_FILE = ".snapchat-memories-done.txt"  # in the output folder: memories already finished

UNREDACTED_WARNING = (
    "Overlays can cover sensitive content (e.g. a hand-drawn redaction). Whatever\n"
    "these overlays covered is visible in the output files listed below.\n"
)


# ---------------------------------------------------------------------------
# Progress
# ---------------------------------------------------------------------------

def format_seconds(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}:{secs:02d}"


def make_progress_bar(stage: str = "", width: int = 30):
    """Returns an update(done, total) function that redraws a one-line progress bar
    in the terminal. (stage is unused here; other front ends can show it.)"""
    start = time.monotonic()

    def update(done: int, total: int) -> None:
        step = max(1, total // 200)  # redraw at most ~200 times per stage
        if done % step and done != total:
            return
        filled = width * done // total if total else width
        bar = "#" * filled + "-" * (width - filled)
        elapsed = time.monotonic() - start
        timing = f"{format_seconds(elapsed)} elapsed"
        if 0 < done < total:
            timing += f", ~{format_seconds(elapsed / done * (total - done))} left"
        print(f"\r  [{bar}] {done:>5}/{total}  {timing}   ", end="", flush=True)
        if done == total:
            print()

    return update


def no_progress(done: int, total: int) -> None:
    """Progress callback that does nothing."""


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

def prefer_tools_next_to_python() -> None:
    """Puts this Python's own bin folder first on PATH, so exiftool, perl and ffmpeg
    installed in the same environment (e.g. conda) are used over system or Homebrew copies."""
    python_bin = str(Path(sys.executable).parent)
    os.environ["PATH"] = python_bin + os.pathsep + os.environ.get("PATH", "")


def check_setup(merge_video_overlays: bool, log=print) -> None:
    """Raises an error if a required tool is missing or doesn't run."""
    tools = [("exiftool", "-ver", "conda install -c conda-forge exiftool")]
    if merge_video_overlays:
        tools += [
            ("ffmpeg", "-version", "conda install -c conda-forge ffmpeg, or run with --no-video-overlays"),
            ("ffprobe", "-version", "conda install -c conda-forge ffmpeg, or run with --no-video-overlays"),
        ]
    for tool, version_flag, install_hint in tools:
        path = shutil.which(tool)
        if not path:
            raise RuntimeError(f"{tool} not found. Install it: {install_hint}")
        try:
            proc = subprocess.run([tool, version_flag], capture_output=True, text=True, timeout=30)
            ok, detail = proc.returncode == 0, proc.stderr.strip()
        except subprocess.TimeoutExpired:
            ok, detail = False, "timed out"
        if not ok:
            first_line = detail.splitlines()[0] if detail else "no error message"
            raise RuntimeError(f"{tool} at {path} doesn't run: {first_line}")
        log(f"Using {tool}: {path}")


# ---------------------------------------------------------------------------
# Reading the export (zip files or an unzipped folder)
# ---------------------------------------------------------------------------

class MediaFile:
    """A media file from the export: either a file in a folder or an entry in a zip.

    mtime is the file's modification time as a Unix timestamp (UTC).
    """

    def __init__(self, name: str, mtime: float, path: Path = None,
                 zip_file: zipfile.ZipFile = None, zip_info: zipfile.ZipInfo = None):
        self.name = name
        self.stem = Path(name).stem
        self.suffix = Path(name).suffix
        self.mtime = mtime
        self.path = path
        self.zip_file = zip_file
        self.zip_info = zip_info

    @property
    def size(self) -> int:
        """Size in bytes (uncompressed, for zip entries)."""
        if self.path is not None:
            return self.path.stat().st_size
        return self.zip_info.file_size

    def open(self):
        """Opens the file for reading bytes."""
        if self.path is not None:
            return open(self.path, "rb")
        return self.zip_file.open(self.zip_info)

    def copy_to(self, dest: Path) -> None:
        """Writes the file's bytes to dest."""
        if self.path is not None:
            shutil.copy(self.path, dest)
        else:
            with self.open() as src, open(dest, "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)

    @contextmanager
    def local_path(self, temp_dir: Path):
        """Yields a path to the file on disk. Zip entries are extracted to a
        temporary file in temp_dir, which is deleted afterwards."""
        if self.path is not None:
            yield self.path
            return
        temp_path = temp_dir / f"{TEMP_PREFIX}{uuid.uuid4().hex}{self.suffix.lower()}"
        try:
            self.copy_to(temp_path)
            yield temp_path
        finally:
            temp_path.unlink(missing_ok=True)


def zip_entry_mtime(info: zipfile.ZipInfo) -> tuple:
    """Returns (Unix timestamp, exact) for a zip entry.

    Uses the entry's extended timestamp field (0x5455, exact UTC) if present;
    otherwise the basic zip date/time, which Snapchat writes in UTC to 2-second precision.
    """
    extra = info.extra
    i = 0
    while i + 4 <= len(extra):
        header_id, size = struct.unpack("<HH", extra[i:i + 4])
        data = extra[i + 4:i + 4 + size]
        if header_id == 0x5455 and len(data) >= 5 and data[0] & 1:
            return struct.unpack("<I", data[1:5])[0], True
        i += 4 + size
    return calendar.timegm(info.date_time + (0, 0, 0)), False


def find_zips(export_root: Path) -> list:
    """Returns the export's mydata~*.zip files, first part first. Empty if there are none."""
    zips = []
    for f in export_root.iterdir():
        m = ZIP_NAME_PATTERN.match(f.name)
        if m and f.is_file():
            zips.append((m.group(1), int(m.group(2) or 1), f))
    export_ids = {export_id for export_id, _, _ in zips}
    if len(export_ids) > 1:
        names = "\n  ".join(sorted(export_ids))
        raise RuntimeError(
            f"Found zips from {len(export_ids)} different exports in {export_root}:\n  {names}\n"
            "Keep only one export's zips in this folder."
        )
    return [f for _, _, f in sorted(zips)]


def is_media_name(name: str) -> bool:
    return not name.startswith("._") and Path(name).suffix.lower() in MEDIA_EXTENSIONS


def read_zip_export(zip_paths: list, stack: ExitStack) -> tuple:
    """Opens the zips and returns (entries, media files, number of inexact timestamps).

    The zips stay open until stack is closed.
    """
    json_infos = []
    media_files = []
    inexact = 0
    for zip_path in zip_paths:
        zf = stack.enter_context(zipfile.ZipFile(zip_path))
        for info in zf.infolist():
            parts = Path(info.filename).parts
            if info.is_dir():
                continue
            if parts[-2:] == ("json", "memories_history.json"):
                json_infos.append((zf, info))
            elif len(parts) >= 2 and parts[-2] == "memories" and is_media_name(parts[-1]):
                mtime, exact = zip_entry_mtime(info)
                inexact += not exact
                media_files.append(MediaFile(parts[-1], mtime, zip_file=zf, zip_info=info))

    if len(json_infos) != 1:
        raise RuntimeError(
            f"Expected exactly one json/memories_history.json across the zips, found {len(json_infos)}."
        )
    zf, info = json_infos[0]
    with zf.open(info) as f:
        entries = load_entries(f)
    return entries, media_files, inexact


def read_folder_export(export_root: Path, media_dir: Path) -> tuple:
    """Returns (entries, media files) from an unzipped export folder."""
    mydata_dirs = sorted(d for d in export_root.glob("mydata~*") if d.is_dir())
    if not mydata_dirs:
        raise FileNotFoundError(
            f"No 'mydata~...' zip files or export folder found in {export_root}"
        )
    if len(mydata_dirs) > 1:
        names = "\n  ".join(d.name for d in mydata_dirs)
        raise RuntimeError(
            f"Found {len(mydata_dirs)} 'mydata~...' folders in {export_root}:\n  {names}\n"
            "Keep only the one that belongs to your media files."
        )
    if not media_dir.is_dir():
        raise FileNotFoundError(f"Media folder not found: {media_dir}")

    with open(mydata_dirs[0] / "json" / "memories_history.json", "rb") as f:
        entries = load_entries(f)
    media_files = [
        MediaFile(f.name, f.stat().st_mtime, path=f)
        for f in media_dir.iterdir()
        if f.is_file() and is_media_name(f.name)
    ]
    return entries, media_files


# ---------------------------------------------------------------------------
# Loading and matching
# ---------------------------------------------------------------------------

def parse_memory_datetime(date_str: str) -> datetime:
    """Parses a JSON 'Date' (UTC) into a naive datetime."""
    return datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S UTC")


def parse_location(location_str):
    """Returns (lat, lon), or None if missing, unparseable, or Snapchat's 0,0 placeholder."""
    match = LOCATION_PATTERN.search(location_str or "")
    if not match:
        return None
    lat, lon = float(match.group(1)), float(match.group(2))
    if lat == 0.0 and lon == 0.0:
        return None
    return lat, lon


def load_entries(json_file) -> list:
    """Returns the list of 'Saved Media' entries from an open memories_history.json."""
    return json.load(json_file)["Saved Media"]


def group_media_files(media_files: list) -> dict:
    """Groups media files by UUID, so each '-main' file sits with its '-overlay' file.

    Returns {uuid: [MediaFile, ...]}.
    """
    file_groups = defaultdict(list)
    for f in media_files:
        stem = f.stem
        if stem.endswith("-main"):
            key = stem[: -len("-main")]
        elif stem.endswith("-overlay"):
            key = stem[: -len("-overlay")]
        else:
            key = stem
        file_groups[key].append(f)
    return dict(file_groups)


def match_groups(file_groups: dict, entries: list) -> tuple:
    """Matches each file group to one JSON entry by file modification time.

    A group matches only if exactly one entry is within TOLERANCE_SECONDS of its
    mtime (read as UTC) and no other group matched that same entry.

    Returns (matches, unmatched, unmatched_entries):
      matches           {group_key: entry index}
      unmatched         [{"group_key", "reason", "candidates"}]
      unmatched_entries [entry indexes with no matching file group]
    """
    entries_by_second = defaultdict(list)
    for idx, entry in enumerate(entries):
        entries_by_second[parse_memory_datetime(entry["Date"])].append(idx)

    matches = {}
    unmatched = []
    for group_key, files in file_groups.items():
        raw_mtime = round(files[0].mtime)
        group_dt = datetime.fromtimestamp(raw_mtime, tz=timezone.utc).replace(tzinfo=None)

        candidates = set()
        for offset in range(-TOLERANCE_SECONDS, TOLERANCE_SECONDS + 1):
            candidates.update(entries_by_second.get(group_dt + timedelta(seconds=offset), []))

        if len(candidates) == 1:
            matches[group_key] = next(iter(candidates))
        elif not candidates:
            unmatched.append({"group_key": group_key, "reason": "no_candidate", "candidates": []})
        else:
            unmatched.append({"group_key": group_key, "reason": "ambiguous", "candidates": sorted(candidates)})

    # An entry claimed by two or more groups is unreliable: unmatch all of them.
    claim_counts = Counter(matches.values())
    contested = {idx for idx, n in claim_counts.items() if n > 1}
    for group_key in list(matches):
        if matches[group_key] in contested:
            entry_idx = matches.pop(group_key)
            unmatched.append({
                "group_key": group_key,
                "reason": "entry_claimed_by_multiple_groups",
                "candidates": [entry_idx],
            })

    matched_indices = set(matches.values())
    unmatched_entries = [i for i in range(len(entries)) if i not in matched_indices]
    return matches, unmatched, unmatched_entries


def output_path_for(entry: dict, output_dir: Path, used_names: set, suffix: str) -> Path:
    """Returns output_dir/<YYYY-MM-DD_HH-MM-SS><suffix>, adding _2, _3... on collisions.

    used_names tracks names already given out in this run (not files on disk),
    so re-running produces the same names instead of duplicates.
    """
    base_name = parse_memory_datetime(entry["Date"]).strftime("%Y-%m-%d_%H-%M-%S")
    name = f"{base_name}{suffix}"
    n = 2
    while name in used_names:
        name = f"{base_name}_{n}{suffix}"
        n += 1
    used_names.add(name)
    return output_dir / name


@dataclass
class Filter:
    """Which matched memories to process. Months are (year, month) tuples and
    inclusive; None means no limit. Dates are the export's UTC dates."""
    date_from: tuple = None
    date_to: tuple = None
    photos: bool = True
    videos: bool = True

    def is_active(self) -> bool:
        return bool(self.date_from or self.date_to or not self.photos or not self.videos)

    def validate(self) -> None:
        if not self.photos and not self.videos:
            raise RuntimeError("Choose photos, videos or both.")
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise RuntimeError("The From month is after the To month.")

    def describe(self) -> str:
        def month(m):
            return f"{m[0]}-{m[1]:02d}"
        parts = []
        if self.date_from and self.date_to:
            parts.append(f"{month(self.date_from)} to {month(self.date_to)}")
        elif self.date_from:
            parts.append(f"from {month(self.date_from)}")
        elif self.date_to:
            parts.append(f"up to {month(self.date_to)}")
        if not self.videos:
            parts.append("photos only")
        elif not self.photos:
            parts.append("videos only")
        return ", ".join(parts) or "everything"

    def apply(self, matches: dict, entries: list) -> dict:
        """Returns the matches {group_key: entry index} that pass the filter."""
        start = datetime(self.date_from[0], self.date_from[1], 1) if self.date_from else None
        end = None
        if self.date_to:
            year, month = self.date_to
            end = datetime(year + month // 12, month % 12 + 1, 1)  # first day after the To month
        media_types = {"Image"} if self.photos else set()
        if self.videos:
            media_types.add("Video")

        selected = {}
        for group_key, entry_idx in matches.items():
            entry = entries[entry_idx]
            if entry["Media Type"] not in media_types:
                continue
            taken = parse_memory_datetime(entry["Date"])
            if (start and taken < start) or (end and taken >= end):
                continue
            selected[group_key] = entry_idx
        return selected


def find_files(files: list, main_extensions: set) -> tuple:
    """Returns (main file, overlay file) from a group; either may be None."""
    main_file = next((f for f in files if f.stem.endswith("-main") and f.suffix.lower() in main_extensions), None)
    overlay_file = next((f for f in files if f.stem.endswith("-overlay")), None)
    return main_file, overlay_file


# ---------------------------------------------------------------------------
# Photos
# ---------------------------------------------------------------------------

def process_photos(matches: dict, file_groups: dict, entries: list, output_dir: Path,
                   progress=no_progress) -> dict:
    """Writes every matched photo to output_dir, with its overlay merged on if it has one.

    If an overlay can't be read, the plain photo is written and recorded in
    "overlay_fallbacks".
    """
    result = {
        "outputs": {},             # entry index -> output path
        "merged": 0,
        "copied": 0,
        "overlay_fallbacks": [],   # (group_key, output path, error)
        "failures": [],            # (group_key, reason)
    }
    used_names = set()

    jobs = [(k, i) for k, i in matches.items() if entries[i]["Media Type"] == "Image"]
    progress(0, len(jobs))
    for n, (group_key, entry_idx) in enumerate(jobs, 1):
        if n > 1:
            progress(n - 1, len(jobs))

        main_file, overlay_file = find_files(file_groups[group_key], IMAGE_EXTENSIONS)
        if main_file is None:
            result["failures"].append((group_key, "no main image file found in group"))
            continue

        out_path = output_path_for(entries[entry_idx], output_dir, used_names, ".jpg")
        result["outputs"][entry_idx] = out_path

        if overlay_file is None:
            main_file.copy_to(out_path)
            result["copied"] += 1
            continue

        try:
            with main_file.open() as main_stream, overlay_file.open() as overlay_stream, \
                    Image.open(main_stream) as main_img, Image.open(overlay_stream) as overlay_img:
                main_rgb = main_img.convert("RGB")
                overlay_rgba = overlay_img.convert("RGBA")
                if overlay_rgba.size != main_rgb.size:
                    overlay_rgba = overlay_rgba.resize(main_rgb.size, Image.LANCZOS)
                merged = Image.alpha_composite(main_rgb.convert("RGBA"), overlay_rgba).convert("RGB")
                merged.save(out_path, quality=95)
            result["merged"] += 1
        except Exception as e:
            main_file.copy_to(out_path)
            result["overlay_fallbacks"].append((group_key, out_path, str(e)))

    if jobs:
        progress(len(jobs), len(jobs))
    return result


def write_photo_metadata(photo_outputs: dict, entries: list, progress=no_progress,
                         on_done=None) -> dict:
    """Writes EXIF date (with a +00:00 offset) and GPS into each output photo.
    Calls on_done(entry_idx) after each photo that succeeds."""
    result = {"written": 0, "no_gps": [], "failures": []}

    total = len(photo_outputs)
    progress(0, total)
    with exiftool.ExifToolHelper() as et:
        for n, (entry_idx, out_path) in enumerate(photo_outputs.items(), 1):
            entry = entries[entry_idx]
            exif_dt = parse_memory_datetime(entry["Date"]).strftime("%Y:%m:%d %H:%M:%S")
            tags = {
                "DateTimeOriginal": exif_dt,
                "OffsetTimeOriginal": "+00:00",
                "CreateDate": exif_dt,
                "OffsetTimeDigitized": "+00:00",
            }

            location = parse_location(entry.get("Location"))
            if location is None:
                result["no_gps"].append(entry_idx)
            else:
                lat, lon = location
                tags["GPSLatitude"] = abs(lat)
                tags["GPSLatitudeRef"] = "N" if lat >= 0 else "S"
                tags["GPSLongitude"] = abs(lon)
                tags["GPSLongitudeRef"] = "E" if lon >= 0 else "W"

            try:
                et.set_tags([str(out_path)], tags=tags, params=["-overwrite_original"])
                result["written"] += 1
                if on_done:
                    on_done(entry_idx)
            except Exception as e:
                result["failures"].append((entry_idx, out_path, str(e)))
            progress(n, total)

    return result


# ---------------------------------------------------------------------------
# Videos
# ---------------------------------------------------------------------------

def merge_video_overlay(main_file: Path, overlay_file: MediaFile, out_path: Path) -> None:
    """Draws overlay_file onto every frame of main_file and writes out_path.

    Uses the Mac hardware encoder with the source's codec and color range.
    Audio is copied unchanged. Raises RuntimeError if ffprobe or ffmpeg fails.
    """
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams", "-of", "json", str(main_file)],
        capture_output=True, text=True,
    )
    if probe.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {probe.stderr.strip()}")
    stream = json.loads(probe.stdout)["streams"][0]

    # Use the displayed size: rotated videos are turned upright before the overlay is drawn.
    width, height = stream["width"], stream["height"]
    rotation = next((d.get("rotation", 0) for d in stream.get("side_data_list", []) if "rotation" in d), 0)
    if rotation in (90, -90, 270, -270):
        width, height = height, width

    full_range = stream.get("color_range") == "pc" or stream.get("pix_fmt", "").startswith("yuvj")
    out_range, range_tag = ("full", "pc") if full_range else ("limited", "tv")

    if stream["codec_name"] == "hevc":
        encoder = ["-c:v", "hevc_videotoolbox", "-q:v", "65", "-tag:v", "hvc1"]
    else:
        encoder = ["-c:v", "h264_videotoolbox", "-q:v", "65"]

    # Pillow reads the overlay (often WebP despite the .png name) and pipes raw pixels to ffmpeg.
    with overlay_file.open() as overlay_stream, Image.open(overlay_stream) as ov:
        overlay_pixels = ov.convert("RGBA").resize((width, height), Image.LANCZOS).tobytes()

    filters = f"[0:v][1:v]overlay=0:0:format=auto,scale=out_range={out_range},format=yuv420p[v]"
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-i", str(main_file),
        "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{width}x{height}", "-i", "pipe:0",
        "-filter_complex", filters,
        "-map", "[v]", "-map", "0:a?",
        *encoder, "-color_range", range_tag,
        "-c:a", "copy", "-movflags", "+faststart",
        str(out_path),
    ]
    result = subprocess.run(cmd, input=overlay_pixels, capture_output=True)
    if result.returncode != 0:
        lines = result.stderr.decode(errors="replace").strip().splitlines()
        raise RuntimeError(f"ffmpeg failed: {lines[-1] if lines else 'unknown error'}")


def process_videos(matches: dict, file_groups: dict, entries: list, output_dir: Path,
                   merge_video_overlays: bool, progress=no_progress) -> dict:
    """Writes every matched video to output_dir, with its overlay merged on if it has one.

    If merging fails, the plain video is written and recorded in "overlay_fallbacks".
    With merge_video_overlays off, videos with overlays are copied plain and
    recorded in "unmerged".
    """
    result = {
        "outputs": {},             # entry index -> output path
        "merged": [],              # (group_key, output path)
        "overlay_fallbacks": [],   # (group_key, output path, error)
        "unmerged": [],            # (group_key, output path)
        "failures": [],            # (group_key, reason)
    }
    used_names = set()

    jobs = [(k, i) for k, i in matches.items() if entries[i]["Media Type"] == "Video"]
    progress(0, len(jobs))
    for n, (group_key, entry_idx) in enumerate(jobs, 1):
        if n > 1:
            progress(n - 1, len(jobs))

        main_file, overlay_file = find_files(file_groups[group_key], VIDEO_EXTENSIONS)
        if main_file is None:
            result["failures"].append((group_key, "no main video file found in group"))
            continue

        out_path = output_path_for(entries[entry_idx], output_dir, used_names, main_file.suffix.lower())
        result["outputs"][entry_idx] = out_path

        if overlay_file is None:
            main_file.copy_to(out_path)
        elif not merge_video_overlays:
            main_file.copy_to(out_path)
            result["unmerged"].append((group_key, out_path))
        else:
            try:
                with main_file.local_path(output_dir) as main_path:
                    merge_video_overlay(main_path, overlay_file, out_path)
                result["merged"].append((group_key, out_path))
            except Exception as e:
                main_file.copy_to(out_path)  # replaces any partial ffmpeg output
                result["overlay_fallbacks"].append((group_key, out_path, str(e)))

    if jobs:
        progress(len(jobs), len(jobs))
    return result


def write_video_metadata(video_outputs: dict, entries: list, progress=no_progress,
                         on_done=None) -> dict:
    """Writes QuickTime dates and GPS into each output video (one exiftool call per video).
    Calls on_done(entry_idx) after each video that succeeds."""
    result = {"written": 0, "no_gps": [], "failures": []}

    total = len(video_outputs)
    progress(0, total)
    for n, (entry_idx, out_path) in enumerate(video_outputs.items(), 1):
        entry = entries[entry_idx]
        qt_dt = parse_memory_datetime(entry["Date"]).strftime("%Y:%m:%d %H:%M:%S")
        args = [
            "exiftool", "-q",
            f"-QuickTime:CreateDate={qt_dt}",
            f"-QuickTime:ModifyDate={qt_dt}",
            f"-TrackCreateDate={qt_dt}",
            f"-TrackModifyDate={qt_dt}",
            f"-MediaCreateDate={qt_dt}",
            f"-MediaModifyDate={qt_dt}",
        ]

        location = parse_location(entry.get("Location"))
        if location is None:
            result["no_gps"].append(entry_idx)
        else:
            lat, lon = location
            gps_str = f"{abs(lat):.6f} {'N' if lat >= 0 else 'S'}, {abs(lon):.6f} {'E' if lon >= 0 else 'W'}"
            # Apple Photos reads Keys; other apps read ItemList.
            args.append(f"-Keys:GPSCoordinates={gps_str}")
            args.append(f"-ItemList:GPSCoordinates={gps_str}")

        args += ["-overwrite_original", str(out_path)]
        proc = subprocess.run(args, capture_output=True, text=True)
        if proc.returncode != 0:
            result["failures"].append((entry_idx, out_path, proc.stderr.strip()))
        else:
            result["written"] += 1
            if on_done:
                on_done(entry_idx)
        progress(n, total)

    return result


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

def write_match_report(path: Path, matches: dict, unmatched: list, unmatched_entries: list,
                       entries: list) -> None:
    total = len(matches) + len(unmatched)
    pct = (len(matches) / total * 100) if total else 0
    reasons = Counter(u["reason"] for u in unmatched)
    explanations = {
        "no_candidate": f"no metadata entry within {TOLERANCE_SECONDS}s of the file's timestamp",
        "ambiguous": f"more than one metadata entry within {TOLERANCE_SECONDS}s; can't tell which is right",
        "entry_claimed_by_multiple_groups": "two files matched the same metadata entry; neither is trusted",
    }

    with open(path, "w") as f:
        f.write("=== Match Report ===\n\n")
        f.write("Files are matched to metadata by timestamp. Anything uncertain is skipped, not guessed.\n\n")
        f.write(f"File groups found:                   {total}\n")
        f.write(f"Matched:                             {len(matches)} ({pct:.1f}%)\n")
        f.write(f"Unmatched file groups:               {len(unmatched)}\n")
        for reason, count in sorted(reasons.items()):
            f.write(f"  {reason}: {count} -- {explanations.get(reason, reason)}\n")
        f.write(f"Metadata entries with no file:       {len(unmatched_entries)}\n\n")

        f.write("--- Unmatched file groups ---\n")
        for u in sorted(unmatched, key=lambda u: u["group_key"]):
            f.write(f"{u['group_key']}  reason={u['reason']}  candidates={u['candidates']}\n")

        f.write("\n--- Metadata entries with no file ---\n")
        for i in unmatched_entries:
            entry = entries[i]  # download links are left out
            f.write(f"[{i}] {entry.get('Date')}  {entry.get('Media Type')}  location={entry.get('Location')}\n")


def write_photo_report(path: Path, photos: dict) -> None:
    with open(path, "w") as f:
        f.write("=== Photo Overlay Report ===\n\n")
        f.write(f"Merged with overlay:                   {photos['merged']}\n")
        f.write(f"Copied (no overlay):                   {photos['copied']}\n")
        f.write(f"Overlay unreadable, plain photo used:  {len(photos['overlay_fallbacks'])}\n")
        f.write(f"Failed:                                {len(photos['failures'])}\n\n")

        if photos["overlay_fallbacks"]:
            f.write("*** WARNING: overlays not applied ***\n" + UNREDACTED_WARNING + "\n")
            for group_key, out_path, err in photos["overlay_fallbacks"]:
                f.write(f"  {group_key} -> {out_path.name}  (error: {err})\n")
            f.write("\n")

        if photos["failures"]:
            f.write("--- Failures ---\n")
            for group_key, reason in photos["failures"]:
                f.write(f"  {group_key}: {reason}\n")


def write_video_report(path: Path, videos: dict, merge_video_overlays: bool) -> None:
    with open(path, "w") as f:
        f.write("=== Video Overlay Report ===\n\n")
        f.write(f"Merge video overlays:                  {merge_video_overlays}\n")
        f.write(f"Videos written:                        {len(videos['outputs'])}\n")
        f.write(f"  with overlay merged:                 {len(videos['merged'])}\n")
        f.write(f"Overlay merge failed, plain video used: {len(videos['overlay_fallbacks'])}\n")
        f.write(f"Overlay not merged (setting off):      {len(videos['unmerged'])}\n")
        f.write(f"No video file in export (skipped):     {len(videos['failures'])}\n\n")

        if videos["overlay_fallbacks"]:
            f.write("*** WARNING: overlays not applied ***\n" + UNREDACTED_WARNING + "\n")
            for group_key, out_path, err in videos["overlay_fallbacks"]:
                f.write(f"  {group_key} -> {out_path.name}  (error: {err})\n")
            f.write("\n")

        if videos["unmerged"]:
            f.write("*** WARNING: overlays not applied (--no-video-overlays) ***\n" + UNREDACTED_WARNING + "\n")
            for group_key, out_path in videos["unmerged"]:
                f.write(f"  {group_key} -> {out_path.name}\n")
            f.write("\n")

        if videos["failures"]:
            f.write("--- No video file in export ---\n")
            f.write("Only the overlay exists for these; Snapchat's export did not include the video.\n")
            for group_key, reason in videos["failures"]:
                f.write(f"  {group_key}: {reason}\n")


def write_metadata_report(path: Path, title: str, metadata: dict, outputs: dict, entries: list) -> None:
    with open(path, "w") as f:
        f.write(f"=== {title} ===\n\n")
        f.write(f"Metadata written:     {metadata['written']}\n")
        f.write(f"  without GPS:        {len(metadata['no_gps'])}\n")
        f.write(f"Failed:               {len(metadata['failures'])}\n\n")
        f.write("No GPS means Snapchat recorded the location as 0,0 (no location available).\n")
        f.write("The date was still written.\n\n")

        if metadata["no_gps"]:
            f.write("--- Date only, no GPS ---\n")
            for entry_idx in metadata["no_gps"]:
                f.write(f"[{entry_idx}] {outputs[entry_idx].name}  {entries[entry_idx]['Date']}\n")
            f.write("\n")

        if metadata["failures"]:
            f.write("--- Failures ---\n")
            for entry_idx, out_path, err in metadata["failures"]:
                f.write(f"[{entry_idx}] {out_path.name}  error: {err}\n")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def log_overlay_warning(label: str, items: list, log=print) -> None:
    log("=" * 70)
    log(f"WARNING: {len(items)} {label} written WITHOUT their overlay.")
    log(UNREDACTED_WARNING.rstrip())
    for item in items[:20]:
        log(f"  {item[0]} -> {item[1].name}")
    if len(items) > 20:
        log(f"  ...and {len(items) - 20} more (see reports)")
    log("=" * 70)


def read_export(export_root: Path, media_dir: Path, stack: ExitStack) -> tuple:
    """Reads the zips in export_root, or the unzipped export if there are none
    (or media_dir is given). Returns (entries, media files sorted by name,
    inexact count, description)."""
    if not export_root.is_dir():
        raise FileNotFoundError(f"Folder not found: {export_root}")
    zip_paths = [] if media_dir else find_zips(export_root)
    if zip_paths:
        entries, media_files, inexact = read_zip_export(zip_paths, stack)
        source = f"{len(zip_paths)} zip file(s) in {export_root}"
    else:
        media_dir = media_dir or export_root / "all_memories"
        entries, media_files = read_folder_export(export_root, media_dir)
        inexact, source = 0, f"folder {media_dir}"
    media_files.sort(key=lambda f: f.name)
    return entries, media_files, inexact, source


def done_record_header(entries: list, merge_video_overlays: bool) -> dict:
    """Identifies the export and the setting that changes output files, so a
    resume never mixes files from a different export or setting."""
    export_id = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()[:16]
    return {"format": 1, "export": export_id, "merge_video_overlays": merge_video_overlays}


def read_done_record(output_dir: Path) -> tuple:
    """Returns (header, {group_key: output file name}) from the output folder's
    record of finished memories, or (None, {}) if there is none."""
    try:
        lines = (output_dir / DONE_FILE).read_text().splitlines()
        header = json.loads(lines[0])
    except (OSError, ValueError, IndexError):
        return None, {}
    done = {}
    for line in lines[1:]:
        key, sep, name = line.partition("\t")
        if sep and name:  # skips a line cut short by a crash
            done[key] = name
    return header, done


def finished_memories(output_dir: Path, header: dict) -> dict:
    """Returns {group_key: output name} for memories an earlier run into output_dir
    finished with the same export and settings, and whose file still exists."""
    old_header, done = read_done_record(output_dir)
    if old_header != header:
        return {}
    return {key: name for key, name in done.items() if (output_dir / name).is_file()}


def export_years(export_root: Path, media_dir: Path = None) -> list:
    """Returns the sorted years (UTC) that the export's memories were taken in."""
    with ExitStack() as stack:
        entries = read_export(export_root, media_dir, stack)[0]
    return sorted({parse_memory_datetime(e["Date"]).year for e in entries})


def nearest_existing_folder(path: Path) -> Path:
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def check(export_root: Path, output_dir: Path = None, media_dir: Path = None,
          merge_video_overlays: bool = True, log=print, selection: Filter = None) -> dict:
    """Reads and matches the export without writing anything. Returns a summary dict
    and logs what a full run would do."""
    selection = selection or Filter()
    selection.validate()
    prefer_tools_next_to_python()
    check_setup(merge_video_overlays, log)
    with ExitStack() as stack:
        entries, media_files, inexact, source = read_export(export_root, media_dir, stack)
        file_groups = group_media_files(media_files)
        matches, unmatched, unmatched_entries = match_groups(file_groups, entries)
        selected = selection.apply(matches, entries)

        counts = {"Image": 0, "Video": 0}
        overlays = {"Image": 0, "Video": 0}
        size_needed = 0
        missing_main = 0
        for group_key, entry_idx in selected.items():
            media_type = entries[entry_idx]["Media Type"]
            if media_type not in counts:
                continue
            main_file, overlay_file = find_files(
                file_groups[group_key], IMAGE_EXTENSIONS if media_type == "Image" else VIDEO_EXTENSIONS)
            if main_file is None:
                missing_main += 1
                continue
            counts[media_type] += 1
            overlays[media_type] += overlay_file is not None
            size_needed += main_file.size

    result = {
        "source": source,
        "entries": len(entries),
        "groups": len(file_groups),
        "matched": len(matches),
        "unmatched_groups": len(unmatched),
        "filter": selection.describe() if selection.is_active() else None,
        "selected": len(selected),
        "missing_main": missing_main,
        "already_done": 0,
        "entries_without_media": len(unmatched_entries),
        "photos": counts["Image"],
        "photos_with_overlay": overlays["Image"],
        "videos": counts["Video"],
        "videos_with_overlay": overlays["Video"],
        "inexact_timestamps": inexact,
        "size_needed": size_needed,
        "free_space": None,
        "output_not_empty": False,
    }
    if output_dir is not None:
        done = finished_memories(output_dir, done_record_header(entries, merge_video_overlays))
        result["already_done"] = sum(key in done for key in selected)
        result["free_space"] = shutil.disk_usage(nearest_existing_folder(output_dir)).free
        result["output_not_empty"] = output_dir.is_dir() and any(
            p.name != "reports" and not p.name.startswith(".") for p in output_dir.iterdir())

    gb = 1024 ** 3
    log(f"Reading: {source}")
    log(f"Memories listed in the export: {result['entries']:,}")
    log(f"Media file groups: {result['groups']:,}, matched: {result['matched']:,}, "
        f"not matched: {result['unmatched_groups']:,}")
    log(f"Memories without a media file: {result['entries_without_media']:,}")
    if selection.is_active():
        log(f"Filter: {selection.describe()}: {len(selected):,} of {len(matches):,} matched memories selected")
    if missing_main:
        log(f"Matched but only the overlay is in the export (will be skipped): {missing_main:,}")
    log(f"Photos: {result['photos']:,} ({result['photos_with_overlay']:,} with overlay)")
    log(f"Videos: {result['videos']:,} ({result['videos_with_overlay']:,} with overlay)")
    if inexact:
        log(f"Note: {inexact} zip entries have no exact timestamp; using the 2-second zip time.")
    log(f"Space needed: about {size_needed / gb:.1f} GB")
    if result["free_space"] is not None:
        log(f"Free space at the output folder: {result['free_space'] / gb:.1f} GB")
        if result["free_space"] < size_needed * 1.1:
            log("WARNING: the output drive may not have enough free space.")
        if result["already_done"]:
            log(f"Already finished in the output folder: {result['already_done']:,} (Resume skips them)")
        if result["output_not_empty"]:
            log("Note: the output folder is not empty; files with the same names will be overwritten.")
    log("Check finished")
    return result


def run(export_root: Path, output_dir: Path, media_dir: Path = None,
        merge_video_overlays: bool = True, log=print, make_progress=make_progress_bar,
        selection: Filter = None, resume: bool = False) -> dict:
    """Runs the full pipeline: match, process photos and videos, write metadata and reports.

    export_root holds either the mydata~*.zip files or the unzipped export
    (a mydata~* folder plus media_dir, default export_root/all_memories).

    log(text) receives each status line. make_progress(stage) must return an
    update(done, total) function for that stage. selection limits which matched
    memories are processed. resume skips memories an earlier run into output_dir
    finished with the same export and video setting. Returns a summary dict.
    """
    selection = selection or Filter()
    selection.validate()
    with ExitStack() as stack:
        return _run(export_root, output_dir, media_dir, merge_video_overlays, log, make_progress,
                    selection, resume, stack)


def _run(export_root, output_dir, media_dir, merge_video_overlays, log, make_progress, selection,
         resume, stack):
    if not export_root.is_dir():
        raise FileNotFoundError(f"Folder not found: {export_root}")
    reports_dir = output_dir / "reports"

    prefer_tools_next_to_python()
    check_setup(merge_video_overlays, log)

    entries, media_files, inexact, source = read_export(export_root, media_dir, stack)

    reports_dir.mkdir(parents=True, exist_ok=True)
    for leftover in output_dir.glob(f"{TEMP_PREFIX}*"):
        leftover.unlink()

    log(f"Reading: {source}")
    log(f"Output:  {output_dir}")
    log(f"Merge video overlays: {merge_video_overlays}\n")
    if inexact:
        log(f"Note: {inexact} zip entries have no exact timestamp; using the 2-second zip time.")

    file_groups = group_media_files(media_files)
    matches, unmatched, unmatched_entries = match_groups(file_groups, entries)
    write_match_report(reports_dir / "unmatched_report.txt", matches, unmatched, unmatched_entries, entries)
    log(f"Matching: {len(matches)} of {len(file_groups)} file groups matched "
        f"({len(entries)} metadata entries)")
    selected = selection.apply(matches, entries)
    if selection.is_active():
        log(f"Filter: {selection.describe()}: {len(selected)} of {len(matches)} matched memories selected")

    header = done_record_header(entries, merge_video_overlays)
    done = {}
    if resume:
        old_header, _ = read_done_record(output_dir)
        if old_header is not None and old_header != header:
            raise RuntimeError("Can't resume: the earlier import into this folder used a different "
                               "export or video overlay setting. Start over instead.")
        done = finished_memories(output_dir, header)
    skipped = sum(key in done for key in selected)
    selected = {key: idx for key, idx in selected.items() if key not in done}
    if resume:
        log(f"Resume: skipping {skipped} memories already finished")

    record_path = output_dir / DONE_FILE
    if done:  # keep the earlier record, rewritten without entries whose files are gone
        record_path.write_text(json.dumps(header) + "\n"
                               + "".join(f"{k}\t{n}\n" for k, n in done.items()))
    else:
        record_path.write_text(json.dumps(header) + "\n")
    record = stack.enter_context(open(record_path, "a"))
    key_for_entry = {idx: key for key, idx in selected.items()}

    def make_on_done(outputs):
        def on_done(entry_idx):
            record.write(f"{key_for_entry[entry_idx]}\t{outputs[entry_idx].name}\n")
            record.flush()
        return on_done

    stage = "Photos: merging overlays"
    log(stage + "...")
    photos = process_photos(selected, file_groups, entries, output_dir, progress=make_progress(stage))
    write_photo_report(reports_dir / "merge_report.txt", photos)
    log(f"  {len(photos['outputs'])} written ({photos['merged']} with overlay)")

    stage = "Photos: writing metadata"
    log(stage + "...")
    photo_meta = write_photo_metadata(photos["outputs"], entries, progress=make_progress(stage),
                                      on_done=make_on_done(photos["outputs"]))
    write_metadata_report(reports_dir / "metadata_report.txt", "Photo Metadata Report",
                          photo_meta, photos["outputs"], entries)
    log(f"  {photo_meta['written']} written, {len(photo_meta['failures'])} failed")

    stage = "Videos: merging overlays" if merge_video_overlays else "Videos: copying"
    log(stage + "...")
    videos = process_videos(selected, file_groups, entries, output_dir, merge_video_overlays,
                            progress=make_progress(stage))
    write_video_report(reports_dir / "video_copy_report.txt", videos, merge_video_overlays)
    log(f"  {len(videos['outputs'])} written ({len(videos['merged'])} with overlay)")

    stage = "Videos: writing metadata"
    log(stage + "...")
    video_meta = write_video_metadata(videos["outputs"], entries, progress=make_progress(stage),
                                      on_done=make_on_done(videos["outputs"]))
    write_metadata_report(reports_dir / "video_metadata_report.txt", "Video Metadata Report",
                          video_meta, videos["outputs"], entries)
    log(f"  {video_meta['written']} written, {len(video_meta['failures'])} failed")

    photo_warnings = photos["overlay_fallbacks"]
    video_warnings = videos["overlay_fallbacks"] + videos["unmerged"]
    for label, items in (("photo(s)", photo_warnings), ("video(s)", video_warnings)):
        if items:
            log("")
            log_overlay_warning(label, items, log)

    log(f"\nDone. Reports are in {reports_dir}")
    return {
        "photos": len(photos["outputs"]),
        "videos": len(videos["outputs"]),
        "matched": len(matches),
        "groups": len(file_groups),
        "filter": selection.describe() if selection.is_active() else None,
        "selected": len(selected) + skipped,
        "skipped": skipped,
        "photos_without_overlay": len(photo_warnings),
        "videos_without_overlay": len(video_warnings),
        "metadata_failures": len(photo_meta["failures"]) + len(video_meta["failures"]),
        "output_dir": output_dir,
        "reports_dir": reports_dir,
    }


def parse_month(text: str) -> tuple:
    """Parses YYYY-MM into (year, month) for argparse."""
    try:
        when = datetime.strptime(text, "%Y-%m")
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM, got {text!r}")
    return when.year, when.month


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Prepare a Snapchat Memories export for import into Apple Photos."
    )
    parser.add_argument("export_root", type=Path,
                        help="folder containing Snapchat's mydata~*.zip files, "
                             "or the unzipped 'mydata~...' folder")
    parser.add_argument("--output", type=Path, default=None,
                        help="folder to write the finished photos, videos and reports to "
                             "(required unless --check)")
    parser.add_argument("--media", type=Path, default=None,
                        help="unzipped exports only: folder with all media files "
                             "(default: <export_root>/all_memories)")
    parser.add_argument("--no-video-overlays", action="store_true",
                        help="copy videos without merging their overlays (faster, but overlays are not applied)")
    parser.add_argument("--from", dest="date_from", type=parse_month, default=None, metavar="YYYY-MM",
                        help="only memories from this month on (UTC dates)")
    parser.add_argument("--to", dest="date_to", type=parse_month, default=None, metavar="YYYY-MM",
                        help="only memories up to and including this month (UTC dates)")
    parser.add_argument("--only", choices=["photos", "videos"], default=None,
                        help="only process photos or only videos")
    parser.add_argument("--resume", action="store_true",
                        help="skip memories an earlier run into the same output folder already finished")
    parser.add_argument("--check", action="store_true",
                        help="only read and match the export and report what a run would do; write nothing")
    args = parser.parse_args()
    if args.output is None and not args.check:
        parser.error("--output is required (or use --check)")

    export_root = args.export_root.expanduser()
    output_dir = args.output.expanduser() if args.output else None
    media_dir = args.media.expanduser() if args.media else None
    selection = Filter(args.date_from, args.date_to,
                       photos=args.only != "videos", videos=args.only != "photos")

    try:
        if args.check:
            check(export_root, output_dir, media_dir, merge_video_overlays=not args.no_video_overlays,
                  selection=selection)
        else:
            run(export_root, output_dir, media_dir, merge_video_overlays=not args.no_video_overlays,
                selection=selection, resume=args.resume)
    except (FileNotFoundError, RuntimeError) as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    main()
