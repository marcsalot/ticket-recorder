#!/usr/bin/env python3
"""
ad_breaks.py — find the ad breaks in a recording from captured stream cues, then cut the
content into parts (and optionally re-join them with the commercials removed).

Cue sources (first one that has breaks wins):
  1. Sidecar   <recording>.cues.jsonl written by recorder.py while recording. Positions are exact:
               a cue's "ts_ms" is its position in the recorded audio. The raw-named sidecar
               (2026-12-13_0900_Work_in_Progress.cues.jsonl) is found for the renamed MP3
               ("Work in Progress 20261213.mp3") automatically.
  2. Daily log cues/YYYY-MM-DD.jsonl from the ticket-cues logger service. Break times are absolute
               (station clock), mapped onto the file with the sidecar header's start time plus the
               connect burst (file duration minus wall-clock recording time, ~64 s).

Usage:
  python3 ad_breaks.py show "~/Dropbox/TheTicket/Work in Progress 20261213.mp3"
  python3 ad_breaks.py cut  "<recording>.mp3" [--outdir DIR] [--trim-after 0] [--dry-run]
  python3 ad_breaks.py join "<recording>.mp3"        # cut, then concatenate parts → "<name> (no ads).mp3"
                                                    # (each part kept as an in-order chapter + chapters.json)
  python3 ad_breaks.py batch ~/recordings [--days 2] [--join]   # every finished MP3 with cues, once

Options:
  --source sidecar|log   force a cue source
  --cues PATH            explicit sidecar file
  --trim-after S         extra seconds to drop after each BREAKEND (station promos/imaging)
  --trim-before S        extra seconds to drop before each BREAKBEGIN
  --min-part S           drop content parts shorter than this (default 5)
  --break START[-END]    add/fix a break by hand (times in the full recording, h:mm:ss / m:ss / s).
                         With only START it is paired with the next cue BREAKEND that had no start,
                         e.g. --break 32:46 fixes "break ending at 38:08 has no start cue". Repeatable.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TIMEZONE = ZoneInfo("America/Chicago")
DEFAULT_BURST = 64.0          # seconds of buffered audio Triton sends on connect
PREROLL_WINDOW = 120.0        # inserted "Advertisement" cues this early are the connect pre-roll
AUTO_ROOT = Path.home() / "Dropbox" / "The Ticket" / "_Auto"


# ── Helpers ───────────────────────────────────────────────────────────────────

def parse_time(s: str) -> float:
    secs = 0.0
    for part in s.strip().split(":"):
        secs = secs * 60 + float(part)
    return secs


def apply_manual(spans: list, manual: list[str], dur: float) -> list:
    """Apply --break START[-END] overrides. START-only pairs with the next unmatched BREAKEND."""
    for spec in manual or []:
        if "-" in spec:
            a, b = (parse_time(x) for x in spec.split("-", 1))
            spans.append((a, min(b, dur), "break (manual)"))
            continue
        a = parse_time(spec)
        ends = sorted(s for s in spans if s[2].startswith("unmatched") and 0 < s[0] - a <= MAX_BREAK)
        if not ends:
            sys.exit(f"--break {spec}: no start-less BREAKEND within {MAX_BREAK / 60:.0f} min after it; "
                     f"give START-END instead")
        spans.remove(ends[0])
        spans.append((a, ends[0][0], "break (manual start)"))
    return spans


def fmt(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(int(t), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def duration(path: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True).stdout.strip()
    return float(out)


def parse_name(path: Path) -> tuple[str | None, str | None]:
    """'Work in Progress 20261213.mp3' → ('Work in Progress', '2026-12-13'); raw names too."""
    m = re.match(r"^(.*) (\d{4})(\d{2})(\d{2})$", path.stem)
    if m:
        return m.group(1), f"{m.group(2)}-{m.group(3)}-{m.group(4)}"
    m = re.match(r"^(\d{4}-\d{2}-\d{2})_\d{4}_(.+?)(?:_\d+)?(?:\.cues)?$", path.stem)
    if m:
        return m.group(2).replace("_", " "), m.group(1)
    return None, None


def safe_name(text: str) -> str:   # same as recorder.safe_name
    return re.sub(r"[^\w\s-]", "", text).strip().replace(" ", "_")


def find_sidecar(rec: Path) -> Path | None:
    direct = rec.with_suffix(".cues.jsonl")
    if direct.exists():
        return direct
    show, date = parse_name(rec)
    if not show:
        return None
    hits = sorted(rec.parent.glob(f"{date}_????_{safe_name(show)}*.cues.jsonl"))
    return hits[0] if hits else None     # earliest = the file the MP3 was converted from


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    return rows


# ── Break detection ───────────────────────────────────────────────────────────

def load_sidecar(path: Path) -> tuple[dict | None, dict | None, list[dict]]:
    header = end = None
    events, seen = [], set()
    for r in read_jsonl(path):
        if r.get("event") == "start":
            header = header or r
        elif r.get("event") == "end":
            end = r
        else:
            key = r.get("cue_id") or json.dumps(r, sort_keys=True)
            if key not in seen:
                seen.add(key)
                events.append(r)
    return header, end, events


def burst_seconds(header: dict | None, end: dict | None, dur: float) -> float:
    if header and end:
        b = dur - (end["wall"] - header["wall"])
        if 0 <= b <= 180:
            return b
    return DEFAULT_BURST


WARNINGS: list[str] = []
MID_BREAK_START = 600.0   # an unpaired BREAKEND this early means the recording began mid-break
MAX_BREAK = 900.0         # no break is longer than this


def pair_breaks(marks: list[tuple[float, str]], dur: float,
                ad_starts: list[float] = ()) -> list[tuple[float, float, str]]:
    """marks = [(pos, 'BREAKBEGIN'|'BREAKEND')] → [(start, end, label)].

    A BREAKEND without a BREAKBEGIN happens when Triton replaced the break with its own digital
    ads (the session then gets "Advertisement" cues instead) or the recording began mid-break.
    """
    spans, open_at, prev_end = [], None, float("-inf")
    for pos, title in sorted(marks):
        if title == "BREAKBEGIN":
            if open_at is None:
                open_at = pos
        elif title == "BREAKEND":
            if open_at is not None:
                spans.append((open_at, pos, "break"))
            else:
                ads = [a for a in ad_starts if max(prev_end, pos - MAX_BREAK) <= a < pos]
                if ads:
                    spans.append((min(ads), pos, "break (digital ads)"))
                elif pos <= MID_BREAK_START:
                    spans.append((0.0, pos, "break (began before recording)"))
                else:
                    spans.append((pos, pos, "unmatched BREAKEND"))   # reported, never cut
            open_at, prev_end = None, pos
    if open_at is not None:
        spans.append((open_at, dur, "break (open at end)"))
    return [(max(0.0, a), min(dur, b), lbl) for a, b, lbl in spans if b > 0 and a < dur]


def breaks_from_sidecar(events: list[dict], dur: float) -> list[tuple[float, float, str]]:
    marks = [(e["ts_ms"] / 1000, e["cue_title"]) for e in events
             if e.get("cue_title") in ("BREAKBEGIN", "BREAKEND") and e.get("ts_ms") is not None]
    ad_starts = [e["ts_ms"] / 1000 for e in events
                 if e.get("cue_title") == "Advertisement" and e.get("ts_ms") is not None]
    spans = pair_breaks(marks, dur, ad_starts)
    for e in events:   # digitally inserted ads (connect pre-roll, or any mid-stream insert)
        if e.get("cue_title") == "Advertisement" and e.get("ts_ms") is not None:
            a = e["ts_ms"] / 1000
            b = a + int(e.get("cue_time_duration") or 0) / 1000
            if b > a:
                spans.append((a, min(b, dur), "pre-roll ad" if a < PREROLL_WINDOW else "inserted ad"))
    return spans


def breaks_from_log(log_dir: Path, header: dict, burst: float, dur: float,
                    date: str) -> list[tuple[float, float, str]]:
    path = log_dir / f"{date}.jsonl"
    if not path.exists():
        return []
    rec_start = header["wall"]
    marks = []
    for e in read_jsonl(path):
        if e.get("cue_title") in ("BREAKBEGIN", "BREAKEND") and e.get("cue_time_start"):
            pos = int(e["cue_time_start"]) / 1000 - rec_start + burst
            if -600 < pos < dur + 600:
                marks.append((pos, e["cue_title"]))
    return pair_breaks(marks, dur)


def merge(spans: list[tuple[float, float, str]]) -> list[tuple[float, float, str]]:
    out: list[list] = []
    for a, b, lbl in sorted(spans):
        if out and a <= out[-1][1] + 1.0:
            out[-1][1] = max(out[-1][1], b)
            if lbl not in out[-1][2]:
                out[-1][2] += f" + {lbl}"
        else:
            out.append([a, b, lbl])
    return [tuple(x) for x in out]


def detect(rec: Path, args) -> tuple[list[tuple[float, float, str]], float, str, float | None]:
    """Return (ad spans, file duration, cue source, air_start).

    air_start is the epoch time of file position 0 (recording start minus the connect burst),
    so a position p aired at air_start + p. None when there's no sidecar header.
    """
    WARNINGS.clear()
    dur = duration(rec)
    sidecar = args.cues or find_sidecar(rec)
    header = end = None
    events: list[dict] = []
    if sidecar and sidecar.exists():
        header, end, events = load_sidecar(sidecar)
        # the cue feed closes when ffmpeg stops, which can log a feed_error at (or just after)
        # the end line — that's teardown, not a gap in the recording
        end_wall = end["wall"] if end else float("inf")
        gaps = [r for r in read_jsonl(sidecar)
                if r.get("event") == "feed_error" and r.get("wall", 0) < end_wall - 15]
        if gaps:
            WARNINGS.append(f"cue feed dropped {len(gaps)}x during recording — breaks may be missing")
    spans, source = [], "none"
    if args.source in (None, "sidecar") and events:
        spans = breaks_from_sidecar(events, dur)
        source = f"sidecar {sidecar.name}"
    if args.source in (None, "log"):
        # The logger is a backup: add any of its breaks the sidecar doesn't already cover.
        if header:
            burst = burst_seconds(header, end, dur)
            _, date = parse_name(rec)
            log_spans = breaks_from_log(rec.parent / "cues", header, burst, dur, date or "")
            have = [(a, b) for a, b, lbl in spans if "break" in lbl]
            added = [(a, b, f"{lbl} [logger]") for a, b, lbl in log_spans
                     if not any(a < hb + 5 and b > ha - 5 for ha, hb in have)]
            spans += added
            usable = [s for s in added if not s[2].startswith("unmatched")]
            if usable:
                tag = f"logger cues/{date}.jsonl (+{len(usable)} breaks, burst {burst:.1f}s)"
                source = tag if source == "none" else f"{source} + {tag}"
        elif args.source == "log":
            sys.exit("No sidecar header with the recording start time — can't map logger cues.")
    if args.breaks:
        spans = apply_manual(spans, args.breaks, dur)
        source += f" + {len(args.breaks)} manual"
    for a, _, lbl in spans:
        if lbl.startswith("unmatched"):
            WARNINGS.append(f"break ending at {fmt(a)} has no start cue — NOT cut "
                            f"({'logger' if 'logger' in lbl else 'sidecar'})")
    spans = [s for s in spans if not s[2].startswith("unmatched")]
    # widen breaks by the requested trims
    trimmed = []
    for a, b, lbl in spans:
        if "break" in lbl:
            a, b = a - args.trim_before, b + args.trim_after
        trimmed.append((max(0.0, a), min(dur, b), lbl))
    air_start = header["wall"] - burst_seconds(header, end, dur) if header else None
    return merge(trimmed), dur, source, air_start


AD_SHARE_RANGE = (0.12, 0.40)   # KTCK talk shows run ~25-30% commercials
MIN_BREAKS_PER_HOUR = 2.0
BREAK_LEN_RANGE = (60.0, 600.0)


def confidence(spans, dur: float, warnings: list[str]) -> tuple[float, list[str]]:
    """0-1 score for how much to trust the ad-free cut. Manual breaks count as verified.

    adfree_feed.py posts the ad-free file only at/above its threshold (default 0.8);
    below it, the original recording with ads is posted instead.
    """
    score, why = 1.0, []
    for w in warnings:
        if "no start cue" in w:
            score -= 0.4
            why.append(w)
        elif "feed dropped" in w:
            score -= 0.3
            why.append(w)
    breaks = [(a, b, l) for a, b, l in spans if "break" in l]
    if not breaks:
        return 0.0, why + ["no ad breaks found"]
    ads = sum(b - a for a, b, _ in spans)
    share = ads / dur if dur else 0
    if not AD_SHARE_RANGE[0] <= share <= AD_SHARE_RANGE[1]:
        score -= 0.3
        why.append(f"ads are {share:.0%} of the recording (expected "
                   f"{AD_SHARE_RANGE[0]:.0%}-{AD_SHARE_RANGE[1]:.0%})")
    if dur >= 1800 and len(breaks) / (dur / 3600) < MIN_BREAKS_PER_HOUR:
        score -= 0.3
        why.append(f"only {len(breaks)} breaks in {fmt(dur)}")
    for a, b, l in breaks:
        if "open at end" in l or "before recording" in l or "manual" in l:
            continue                       # clipped by the recording edges, or verified by hand
        if not BREAK_LEN_RANGE[0] <= b - a <= BREAK_LEN_RANGE[1]:
            score -= 0.15
            why.append(f"break at {fmt(a)} is {b - a:.0f}s long")
    return round(max(0.0, min(1.0, score)), 2), why


def content_parts(spans, dur: float, min_part: float) -> list[tuple[float, float]]:
    parts, cur = [], 0.0
    for a, b, _ in spans:
        if a - cur >= min_part:
            parts.append((cur, a))
        cur = max(cur, b)
    if dur - cur >= min_part:
        parts.append((cur, dur))
    return parts


# ── Commands ──────────────────────────────────────────────────────────────────

def report(rec: Path, spans, dur: float, source: str, parts) -> None:
    print(f"{rec.name}  ({fmt(dur)})  — cues from {source}")
    if not spans:
        print("  no ad breaks found")
    ads = sum(b - a for a, b, _ in spans)
    for a, b, lbl in spans:
        print(f"  AD    {fmt(a):>8} – {fmt(b):>8}  ({b - a:5.0f}s)  {lbl}")
    print(f"  {len(parts)} content parts, {fmt(dur - ads)} of show, {fmt(ads)} of ads removed")
    for w in WARNINGS:
        print(f"  WARNING: {w}")
    conf, why = confidence(spans, dur, WARNINGS)
    print(f"  confidence {conf:.2f}" + ("" if not why else "  (" + "; ".join(why) + ")"))
    for i, (a, b) in enumerate(parts, 1):
        print(f"  part {i:02d} {fmt(a):>8} – {fmt(b):>8}  ({fmt(b - a)})")


def outdir_for(rec: Path, args) -> Path:
    if args.outdir:
        return args.outdir
    show, _ = parse_name(rec)
    root = AUTO_ROOT if AUTO_ROOT.parent.exists() else rec.parent / "_Auto"
    return root / (show or "Unknown") / rec.stem


def cut_parts(rec: Path, parts, out: Path, spans, source: str) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    for old in list(out.glob(f"{rec.stem} part *")) + list(out.glob(f"{rec.stem} (no ads)*")):
        old.unlink()                       # re-cut: don't leave stale parts behind
    (out / "no_breaks").unlink(missing_ok=True)
    files = []
    for i, (a, b) in enumerate(parts, 1):
        dst = out / f"{rec.stem} part {i:02d}{rec.suffix}"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-ss", f"{a:.3f}", "-i", str(rec), "-t", f"{b - a:.3f}",
                        "-map", "0:a", "-c", "copy", str(dst)], check=True)
        files.append(dst)
        print(f"  wrote {dst.name}")
    (out / "breaks.json").write_text(json.dumps({
        "recording": str(rec), "source": source,
        "breaks": [{"start": a, "end": b, "label": l} for a, b, l in spans],
        "parts": [{"file": f.name, "start": a, "end": b} for f, (a, b) in zip(files, parts)],
    }, indent=2))
    return files


def chapter_title(i: int, src_start: float, air_start: float | None) -> str:
    title = f"Part {i:02d}"
    if air_start is not None:
        aired = datetime.fromtimestamp(air_start + src_start, TIMEZONE)
        title += f" · {aired.strftime('%I:%M %p').lstrip('0')}"
    return title


def join_parts(rec: Path, files: list[Path], out: Path, parts, air_start: float | None) -> Path:
    """Concatenate the parts in order; each part becomes a chapter in the joined file.

    Chapters are embedded as ID3 CHAP frames (shown by Overcast, Apple Podcasts, etc.) and also
    written to chapters.json (Podcasting 2.0 format) for Transistor/the site.
    """
    lst = out / "concat.txt"
    lst.write_text("".join(f"file '{f.as_posix()}'\n" for f in files))

    chapters, pos = [], 0.0
    for i, (f, (a, _)) in enumerate(zip(files, parts), 1):
        length = duration(f)               # actual part length after cutting
        chapters.append({"title": chapter_title(i, a, air_start), "start": pos, "end": pos + length,
                         "file": f.name, "source_start": a})
        pos += length

    meta = out / "chapters.ffmeta"
    lines = [";FFMETADATA1", f"title={rec.stem} (no ads)"]
    for c in chapters:
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(c['start'] * 1000)}",
                  f"END={int(c['end'] * 1000)}", f"title={c['title']}"]
    meta.write_text("\n".join(lines) + "\n")

    dst = out / f"{rec.stem} (no ads){rec.suffix}"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "concat", "-safe", "0", "-i", str(lst), "-i", str(meta),
                    "-map", "0:a", "-map_metadata", "1", "-map_chapters", "1",
                    "-c", "copy", "-id3v2_version", "3", str(dst)], check=True)
    lst.unlink()
    meta.unlink()

    (out / "chapters.json").write_text(json.dumps({
        "version": "1.2.0",
        "chapters": [{"startTime": round(c["start"], 3), "endTime": round(c["end"], 3),
                      "title": c["title"]} for c in chapters],
    }, indent=2, ensure_ascii=False))
    print(f"  joined → {dst}")
    for c in chapters:
        print(f"    {fmt(c['start']):>8}  {c['title']}")
    return dst


def process(rec: Path, args, join: bool) -> bool:
    spans, dur, source, air_start = detect(rec, args)
    parts = content_parts(spans, dur, args.min_part)
    report(rec, spans, dur, source, parts)
    if not any("break" in s[2] for s in spans):
        return False
    out = outdir_for(rec, args)
    files = cut_parts(rec, parts, out, spans, source)
    if join:
        join_parts(rec, files, out, parts, air_start)
    conf, why = confidence(spans, dur, WARNINGS)
    info = json.loads((out / "breaks.json").read_text())
    info.update(confidence=conf, reasons=why, warnings=list(WARNINGS), air_start=air_start,
                duration=dur, ads_removed=round(sum(b - a for a, b, _ in spans), 1),
                n_breaks=sum(1 for s in spans if "break" in s[2]), manual=args.breaks or [],
                joined=f"{rec.stem} (no ads){rec.suffix}" if join else None)
    (out / "breaks.json").write_text(json.dumps(info, indent=2))
    return True


def batch(folder: Path, args) -> None:
    """Cut every converted recording from the last --days that has cue data and no output yet."""
    import time
    cutoff = time.time() - args.days * 86400
    for rec in sorted(folder.glob("*.mp3")):
        show, date = parse_name(rec)
        if not show or rec.stat().st_mtime < cutoff:
            continue
        if time.time() - rec.stat().st_mtime < 120:
            continue                       # still being converted
        if not find_sidecar(rec):
            continue
        out = outdir_for(rec, args)
        if (out / "breaks.json").exists() or (out / "no_breaks").exists():
            continue
        try:
            if not process(rec, args, args.join):
                out.mkdir(parents=True, exist_ok=True)
                (out / "no_breaks").write_text(json.dumps(
                    {"recording": str(rec), "confidence": 0.0, "reasons": ["no ad breaks found"],
                     "warnings": list(WARNINGS)}, indent=2))
        except Exception as exc:          # noqa: BLE001 — keep going with other files
            print(f"  ERROR {rec.name}: {exc}")
        print()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["show", "cut", "join", "batch"])
    ap.add_argument("recording", type=Path, help="recording file (or folder for batch)")
    ap.add_argument("--days", type=float, default=2, help="batch: only recordings this recent")
    ap.add_argument("--join", action="store_true", help="batch: also write the joined no-ads file")
    ap.add_argument("--source", choices=["sidecar", "log"])
    ap.add_argument("--cues", type=Path)
    ap.add_argument("--outdir", type=Path)
    ap.add_argument("--trim-after", type=float, default=0.0)
    ap.add_argument("--trim-before", type=float, default=0.0)
    ap.add_argument("--min-part", type=float, default=5.0)
    ap.add_argument("--break", dest="breaks", action="append", metavar="START[-END]",
                    help="manual break (repeatable); START alone pairs with the next start-less BREAKEND")
    ap.add_argument("--dry-run", "-n", action="store_true")
    args = ap.parse_args()

    rec = args.recording.expanduser()
    if not rec.exists():
        sys.exit(f"Not found: {rec}")
    if args.command == "batch":
        batch(rec, args)
        return
    if args.command == "show" or args.dry_run:
        spans, dur, source, _ = detect(rec, args)
        report(rec, spans, dur, source, content_parts(spans, dur, args.min_part))
        return
    if not process(rec, args, args.command == "join"):
        sys.exit("No ad-break cues found — nothing cut.")


if __name__ == "__main__":
    main()
