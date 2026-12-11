#!/usr/bin/env python3
"""
soundcloud_download.py — Download SoundCloud tracks with archive-style filenames.

Filename format:  <Title> YYYYMMdd.mp3

Air-date resolution (in order):
  1. MM.DD.YY / MM-DD-YY in title  ("10.18.11")  → converted to full YYYYMMDD
  2. Month-name + day in title  ("Jan 28", "Feb 04")  → year inferred from upload date
  3. No date in title  → upload date appended as-is
  4. No upload date available  → today's date

Titles with .asf / .mp3 / .wav extensions are stripped before use.

Usage:
    python3 soundcloud_download.py <url>
    python3 soundcloud_download.py <url> --dry-run
    python3 soundcloud_download.py <url> --output-dir ~/Downloads/SoundCloud
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("soundcloud_download")

YTDLP_BIN = "yt-dlp"
DEFAULT_OUTPUT = Path("~/Downloads/SoundCloud").expanduser()

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _air_date(title: str, upload_date: str) -> str:
    """
    Determine the best YYYYMMDD date for a track.

    Priority:
      1. MM.DD.YY or MM-DD-YY pattern in title   e.g. "10.18.11" → "20111018"
      2. Month-name + day in title + upload year  e.g. "Jan 28" + 2011 → "20110128"
      3. upload_date as-is
      4. Today
    """
    # 1. MM.DD.YY or MM-DD-YY style
    m = re.search(r"\b(\d{1,2})[.\-](\d{1,2})[.\-](\d{2})\b", title)
    if m:
        mo, dy, yr2 = int(m.group(1)), int(m.group(2)), int(m.group(3))
        year = 2000 + yr2
        return f"{year:04d}{mo:02d}{dy:02d}"

    # 2. Month-name + day  (uses upload year for the year component)
    m = re.search(
        r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*[\s\-]+(\d{1,2})\b",
        title, re.I,
    )
    if m and upload_date and re.fullmatch(r"\d{8}", upload_date):
        month_num = _MONTHS.get(m.group(1).lower()[:3])
        day = int(m.group(2))
        year = int(upload_date[:4])
        if month_num:
            return f"{year:04d}{month_num:02d}{day:02d}"

    # 3. Use upload date directly
    if upload_date and re.fullmatch(r"\d{8}", upload_date):
        return upload_date

    # 4. Fallback
    return datetime.now().strftime("%Y%m%d")


def _clean_title(title: str) -> str:
    """Strip audio extensions and filesystem-unsafe characters from a title."""
    # Remove trailing .asf / .mp3 / .wav / .aac that appear in SoundCloud titles
    title = re.sub(r"\.(asf|mp3|wav|aac|m4a|ogg|flac)$", "", title, flags=re.I).strip()
    # Remove filesystem-unsafe characters (keep spaces, hyphens, apostrophes, dots)
    title = re.sub(r"[^\w\s\-\'\.\(\)]", "", title).strip()
    return title


def _make_filename(meta: dict) -> str:
    raw_title   = meta.get("title") or meta.get("id") or "Unknown"
    upload_date = meta.get("upload_date") or ""
    title       = _clean_title(raw_title)
    date_str    = _air_date(raw_title, upload_date)
    return f"{title} {date_str}.mp3"


def _fetch_meta(url: str) -> list[dict]:
    """Return full yt-dlp metadata for all tracks at url."""
    cmd    = [YTDLP_BIN, "--dump-json", url]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        log.error("yt-dlp metadata fetch failed:\n%s", result.stderr.strip())
        sys.exit(1)
    entries = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if line:
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return entries


def download_track(meta: dict, output_dir: Path, dry_run: bool = False) -> Optional[Path]:
    filename  = _make_filename(meta)
    out_path  = output_dir / filename
    track_url = meta.get("webpage_url") or meta.get("url")

    if not track_url:
        log.warning("  No URL for '%s' — skipping", meta.get("title", "?"))
        return None

    log.info("  %s", filename)

    if dry_run:
        log.info("    [DRY-RUN] → %s", out_path)
        return None

    if out_path.exists():
        log.info("    Already exists — skipping")
        return out_path

    output_dir.mkdir(parents=True, exist_ok=True)

    stem = out_path.stem
    tmpl = str(output_dir / f"{stem}.%(ext)s")

    cmd = [
        YTDLP_BIN,
        "-x", "--audio-format", "mp3", "--audio-quality", "0",
        "--no-playlist",
        "-o", tmpl,
        track_url,
    ]

    result = subprocess.run(cmd)
    if result.returncode != 0:
        log.error("    yt-dlp failed for: %s", filename)
        return None

    if out_path.exists():
        log.info("    ✓ %.1f MB", out_path.stat().st_size / 1_048_576)
        return out_path

    candidates = sorted(output_dir.glob(f"{stem}*.mp3"))
    if candidates:
        log.info("    ✓ %s", candidates[0].name)
        return candidates[0]

    log.warning("    File not found after download: %s", out_path)
    return None


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Download SoundCloud tracks as 'Title YYYYMMdd.mp3'."
    )
    ap.add_argument("url", help="SoundCloud track, playlist, or profile URL")
    ap.add_argument("--output-dir", "-o", type=Path, default=DEFAULT_OUTPUT,
                    help=f"Output directory (default: {DEFAULT_OUTPUT})")
    ap.add_argument("--dry-run", "-n", action="store_true",
                    help="Preview filenames without downloading")
    args = ap.parse_args()

    log.info("Fetching metadata from: %s\n", args.url)
    tracks = _fetch_meta(args.url)

    # Deduplicate by webpage_url
    seen: set[str] = set()
    unique: list[dict] = []
    for t in tracks:
        key = t.get("webpage_url") or t.get("url") or t.get("id", "")
        if key not in seen:
            seen.add(key)
            unique.append(t)

    log.info("Found %d unique track(s)\n", len(unique))
    output_dir = args.output_dir.expanduser()

    for meta in unique:
        download_track(meta, output_dir, dry_run=args.dry_run)

    log.info("\nDone.")


if __name__ == "__main__":
    main()
