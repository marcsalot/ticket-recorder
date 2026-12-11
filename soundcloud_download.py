#!/usr/bin/env python3
"""
soundcloud_download.py — Download tracks from SoundCloud with archive-style filenames.

Filename format:  <Title> YYYYMMdd.mp3
  • If the track title already contains an 8-digit date (YYYYMMDD) the suffix
    is not appended — the existing date is kept as-is.
  • Otherwise the SoundCloud upload date is appended as the suffix.

Usage:
    python3 soundcloud_download.py <url>                    # single track
    python3 soundcloud_download.py <url> --dry-run          # preview filename only
    python3 soundcloud_download.py <url> --output-dir ~/Downloads/SoundCloud
    python3 soundcloud_download.py https://soundcloud.com/theunticket/sets/playlist-name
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

# 8-digit date already in title  e.g. "Jesse the Usher 20101125" or "Tom 2009-11-24"
_DATE_IN_TITLE = re.compile(r"\b(\d{4})\D?(\d{2})\D?(\d{2})\b")


def _has_date(title: str) -> bool:
    return bool(_DATE_IN_TITLE.search(title))


def _safe(text: str) -> str:
    """Remove filesystem-unsafe characters; collapse extra spaces."""
    return re.sub(r"[^\w\s\-\'\.]", "", text).strip()


def _fetch_meta(url: str) -> list[dict]:
    """Return yt-dlp JSON metadata for all tracks at url (playlist-aware)."""
    cmd = [YTDLP_BIN, "--dump-json", "--flat-playlist", url]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        # flat-playlist may not work for single tracks; try without
        cmd2 = [YTDLP_BIN, "--dump-json", "--no-playlist", url]
        result = subprocess.run(cmd2, capture_output=True, text=True)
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


def _resolve_tracks(url: str) -> list[dict]:
    """Resolve a URL to a list of track metadata dicts (single or playlist)."""
    entries = _fetch_meta(url)
    if not entries:
        log.error("No tracks found at: %s", url)
        sys.exit(1)

    tracks = []
    for e in entries:
        # flat-playlist entries may only have url/id; fetch full meta if needed
        if e.get("_type") == "url" and "upload_date" not in e:
            track_url = e.get("url") or e.get("webpage_url") or url
            full = _fetch_meta(track_url)
            if full:
                tracks.extend(full)
        else:
            tracks.append(e)
    return tracks


def _make_filename(meta: dict) -> str:
    """Build the output filename for a track."""
    title = meta.get("title") or meta.get("id") or "Unknown"
    title = _safe(title)

    if _has_date(title):
        # Title already has a date — use as-is
        return f"{title}.mp3"

    # Append the upload date from SoundCloud metadata
    upload_date_str = meta.get("upload_date")  # "YYYYMMDD"
    if upload_date_str and re.fullmatch(r"\d{8}", upload_date_str):
        return f"{title} {upload_date_str}.mp3"

    # Fall back to today if no upload date available
    fallback = datetime.now().strftime("%Y%m%d")
    log.warning("  No upload date in metadata for '%s' — using today (%s)", title, fallback)
    return f"{title} {fallback}.mp3"


def download_track(meta: dict, output_dir: Path, dry_run: bool = False) -> Optional[Path]:
    """Download a single track."""
    filename = _make_filename(meta)
    out_path = output_dir / filename

    track_url = meta.get("webpage_url") or meta.get("url")
    if not track_url:
        log.warning("  No URL for track '%s' — skipping", meta.get("title", "?"))
        return None

    log.info("  %s", filename)
    if dry_run:
        log.info("  [DRY-RUN] Would download to: %s", out_path)
        return None

    if out_path.exists():
        log.info("  Already exists — skipping")
        return out_path

    output_dir.mkdir(parents=True, exist_ok=True)

    # Use a temp template so yt-dlp writes to a predictable path
    stem = out_path.stem
    tmpl = str(output_dir / f"{stem}.%(ext)s")

    cmd = [
        YTDLP_BIN,
        "-x",
        "--audio-format", "mp3",
        "--audio-quality", "0",
        "--no-playlist",
        "-o", tmpl,
        track_url,
    ]

    result = subprocess.run(cmd)
    if result.returncode != 0:
        log.error("  yt-dlp failed for: %s", filename)
        return None

    if out_path.exists():
        size_mb = out_path.stat().st_size / 1_048_576
        log.info("  ✓ Saved: %s (%.1f MB)", filename, size_mb)
        return out_path

    # yt-dlp may have used a slightly different extension before conversion
    candidates = sorted(output_dir.glob(f"{stem}*.mp3"))
    if candidates:
        log.info("  ✓ Saved: %s", candidates[0].name)
        return candidates[0]

    log.warning("  File not found after download: %s", out_path)
    return None


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Download SoundCloud tracks as 'Title YYYYMMdd.mp3'."
    )
    ap.add_argument("url", help="SoundCloud track or playlist URL")
    ap.add_argument(
        "--output-dir", "-o",
        type=Path, default=DEFAULT_OUTPUT,
        help=f"Output directory (default: {DEFAULT_OUTPUT})",
    )
    ap.add_argument(
        "--dry-run", "-n",
        action="store_true",
        help="Show what would be downloaded without downloading",
    )
    args = ap.parse_args()

    log.info("Fetching track info from: %s", args.url)
    tracks = _resolve_tracks(args.url)
    log.info("Found %d track(s)\n", len(tracks))

    for meta in tracks:
        download_track(meta, args.output_dir.expanduser(), dry_run=args.dry_run)

    log.info("\nDone.")


if __name__ == "__main__":
    main()
