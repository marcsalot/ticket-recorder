#!/usr/bin/env python3
"""
segment_cut.py — Find a recurring segment in full show recordings by its opening
audio ("sting") and cut it out automatically.

How it works
  1. Decode the recording and sting(s) to 8 kHz mono (ffmpeg).
  2. Turn each into a coarse spectrogram (40 log-spaced bands, 32 ms frames).
  3. Slide the start sting along the recording (normalized correlation via FFT)
     and pick the spots where it matches.
  4a. If an end sting is defined: pair each start match with the next end match.
  4b. If no end sting: cut a fixed duration (cut_minutes) from the start match.
  5. Cut with ffmpeg (no re-encode) into the show folder, named the way
     segment_post.py expects:  <Name> YYYYMMDD.mp3

Usage
  python3 segment_cut.py --dry-run                     # WTDS in all Hardline recordings, show cut times
  python3 segment_cut.py                               # cut them
  python3 segment_cut.py --segment ebrake              # cut Ebrake from all Musers recordings
  python3 segment_cut.py ~/Dropbox/TheTicket/"The Hardline 20261111.mp3" --dry-run
  python3 segment_cut.py --segment wtds --force        # overwrite existing cuts

Add a new segment by putting its start sting in stings/ and adding an entry to SEGMENTS.
An end sting is optional — omit it (set to None) to cut a fixed cut_minutes instead.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np

HERE = Path(__file__).resolve().parent
TICKET = Path("~/Dropbox/The Ticket").expanduser()   # segment output (organized by show)
RECORDINGS = Path("~/Dropbox/TheTicket").expanduser()  # full episode recordings from VPS

SR = 8000          # analysis sample rate
WIN = 1024         # FFT window (128 ms)
HOP = 256          # hop (32 ms per frame)
N_BANDS = 40
FMIN, FMAX = 100.0, 3800.0

# Segments whose cuts should be transcribed by default
TRANSCRIBE_BY_DEFAULT: set[str] = {
    "enews", "enews", "cqh", "communityquickhits",
    "observationdeck", "odeck",
    "concertcalendar",
    "museinthenews",
    "therantrevival", "rantrevival",
    "cunt",
    "afternounjub",
    "rentfree",
    "amitkejerk", "amitkjerk",
    "birdhouse",
    "touchdownbros",
}


def _transcribe_default(seg: dict) -> bool:
    """True if this segment type should transcribe by default."""
    key = re.sub(r"[^a-z0-9]", "", seg["name"].lower())
    return key in TRANSCRIBE_BY_DEFAULT


SEGMENTS: dict[str, dict] = {
    "wtds": {
        "name": "WTDS",
        "show": "The Hardline",            # which recordings to scan (stays The Hardline)
        "folder": "WTDS",                 # output folder (own top-level dir, not show-specific)
        "start": HERE / "stings" / "wtds_start.mp3",
        "end":   HERE / "stings" / "wtds_end.mp3",
        "min_minutes": 3,
        "max_minutes": 45,
    },
    "ebrake": {
        "name": "Ebrake",
        "show": "The Musers",
        "start": HERE / "stings" / "ebrake_start.mp3",
        "end":   None,          # no consistent ending — cuts cut_minutes from start match
        "cut_minutes": 30,
        "min_minutes": 0,
        "max_minutes": 45,
    },
    "jub": {
        "name": "Afternoon Jub",
        "show": "The Musers",
        "start": HERE / "stings" / "jub_start.mp3",
        "end":   None,          # set to jub_end.mp3 if an end sting exists
        "cut_minutes": 20,      # adjust once duration is confirmed
        "min_minutes": 0,
        "max_minutes": 45,
    },
    "boymusic": {
        "name": "Boy Music",
        "show": "The Invasion",
        "start": HERE / "stings" / "boy_music_start.mp3",
        "end":   None,
        "cut_minutes": 25,      # adjust once duration is confirmed
        "min_minutes": 0,
        "max_minutes": 60,
    },
}


# ── Audio → features ───────────────────────────────────────────────────────────

def decode(path: Path) -> np.ndarray:
    """Decode any audio file to 8 kHz mono int16 via ffmpeg."""
    cmd = ["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.int16)


_edges = np.geomspace(FMIN, FMAX, N_BANDS + 1)
_freqs = np.fft.rfftfreq(WIN, 1 / SR)
_band_of_bin = np.digitize(_freqs, _edges) - 1  # -1 / N_BANDS = out of range
_window = np.hanning(WIN).astype(np.float32)


def features(x: np.ndarray, chunk_frames: int = 20000) -> np.ndarray:
    """(frames, N_BANDS) log band energies. Processed in chunks to bound memory."""
    n_frames = max(0, 1 + (len(x) - WIN) // HOP)
    out = np.empty((n_frames, N_BANDS), dtype=np.float32)
    valid = (_band_of_bin >= 0) & (_band_of_bin < N_BANDS)
    bins = _band_of_bin[valid]
    for f0 in range(0, n_frames, chunk_frames):
        f1 = min(n_frames, f0 + chunk_frames)
        idx = np.arange(f0, f1)[:, None] * HOP + np.arange(WIN)[None, :]
        frames = x[idx].astype(np.float32) * _window
        power = np.abs(np.fft.rfft(frames, axis=1)) ** 2
        bands = np.zeros((f1 - f0, N_BANDS), dtype=np.float32)
        np.add.at(bands.T, bins, power[:, valid].T)
        out[f0:f1] = np.log1p(bands)
    return out


def match_scores(sig: np.ndarray, tpl: np.ndarray) -> np.ndarray:
    """Pearson correlation of the template against every window of the signal."""
    T, B = tpl.shape
    N = sig.shape[0]
    if N < T:
        return np.zeros(0, dtype=np.float32)
    tz = tpl - tpl.mean()
    tz /= np.linalg.norm(tz) + 1e-9
    n = 1 << int(np.ceil(np.log2(N + T)))
    num = np.zeros(N - T + 1, dtype=np.float64)
    for b in range(B):
        c = np.fft.irfft(np.fft.rfft(sig[:, b], n) * np.conj(np.fft.rfft(tz[:, b], n)), n)
        num += c[: N - T + 1]
    # window sums for the normalization term
    row = sig.sum(axis=1, dtype=np.float64)
    row2 = (sig.astype(np.float64) ** 2).sum(axis=1)
    cs = np.concatenate([[0.0], np.cumsum(row)])
    cs2 = np.concatenate([[0.0], np.cumsum(row2)])
    s = cs[T:] - cs[:-T]
    s2 = cs2[T:] - cs2[:-T]
    m = T * B
    var = np.maximum(s2 - s * s / m, 1e-9)
    return (num / np.sqrt(var)).astype(np.float32)


def peaks(scores: np.ndarray, width: int, threshold: float, limit: int = 20) -> list[tuple[int, float]]:
    """Greedy non-max suppression: best matches at least `width` frames apart."""
    s = scores.copy()
    out = []
    while len(out) < limit and s.size:
        i = int(np.argmax(s))
        if s[i] < threshold:
            break
        out.append((i, float(s[i])))
        s[max(0, i - width): i + width] = -np.inf
    return sorted(out)


# ── Segment detection ──────────────────────────────────────────────────────────

@dataclass
class Cut:
    start: float
    end: float
    start_score: float
    end_score: float


def fmt(t: float) -> str:
    h, rem = divmod(int(t), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


def find_cuts(recording: Path, seg: dict, threshold: float, verbose: bool) -> list[Cut]:
    start_f = features(decode(seg["start"]))
    sig = features(decode(recording))
    to_sec = HOP / SR

    s_scores = match_scores(sig, start_f)
    starts = peaks(s_scores, len(start_f), threshold)

    # End sting matching (optional)
    has_end = seg.get("end") is not None
    if has_end:
        end_f = features(decode(seg["end"]))
        end_len = len(decode(seg["end"])) / SR
        e_scores = match_scores(sig, end_f)
        ends = peaks(e_scores, len(end_f), threshold)
    else:
        end_len = 0.0
        e_scores = None
        ends = []

    if verbose:
        best_s = float(s_scores.max()) if s_scores.size else 0
        print(f"   start sting: {len(starts)} match(es) ≥ {threshold}  (best {best_s:.2f})"
              + "".join(f"\n      {fmt(i * to_sec)}  score {sc:.2f}" for i, sc in starts))
        if has_end:
            best_e = float(e_scores.max()) if e_scores.size else 0
            print(f"   end sting:   {len(ends)} match(es) ≥ {threshold}  (best {best_e:.2f})"
                  + "".join(f"\n      {fmt(i * to_sec + end_len)}  score {sc:.2f}" for i, sc in ends))
        else:
            print(f"   end sting:   none — cutting {seg['cut_minutes']} min from each start match")

    cuts: list[Cut] = []
    lo, hi = seg["min_minutes"] * 60, seg["max_minutes"] * 60

    if has_end:
        # Pair each start with the next valid end match
        used: set[int] = set()
        for si, ss in starts:
            t0 = si * to_sec
            for k, (ei, es) in enumerate(ends):
                t1 = ei * to_sec + end_len
                if k not in used and lo <= t1 - t0 <= hi:
                    cuts.append(Cut(t0, t1, ss, es))
                    used.add(k)
                    break
    else:
        # Fixed duration from start match
        dur = seg["cut_minutes"] * 60
        for si, ss in starts:
            t0 = si * to_sec
            cuts.append(Cut(t0, t0 + dur, ss, 0.0))

    return cuts


def recording_date(path: Path) -> str | None:
    m = re.search(r"(20\d{6})", path.stem) or re.search(r"(20\d\d)-(\d\d)-(\d\d)", path.stem)
    if not m:
        return None
    return "".join(m.groups()) if len(m.groups()) > 1 else m.group(1)


def cut_audio(src: Path, dst: Path, start: float, end: float) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.3f}", "-i", str(src),
           "-t", f"{end - start:.3f}", "-c", "copy", str(dst)]
    subprocess.run(cmd, check=True)


def transcribe_cut(dst: Path, model: str = "small") -> None:
    """Run ticket_transcribe.py on the cut output file."""
    script = HERE / "ticket_transcribe.py"
    print(f"\n   Transcribing {dst.name}…", flush=True)
    subprocess.run(
        [sys.executable, "-W", "ignore", str(script), str(dst), "--model", model],
        check=False,
    )


def pick_files(all_files: list[Path], show: str) -> list[Path]:
    """Interactive file picker — returns selected subset."""
    if not all_files:
        return []
    print(f"\nAvailable {show} recordings:")
    for i, f in enumerate(all_files, 1):
        print(f"  {i:3}.  {f.name}")
    print()
    raw = input("Select files (numbers/ranges e.g. 1,3,5-7 — Enter for all): ").strip()
    if not raw:
        return all_files
    selected: list[Path] = []
    for part in raw.split(","):
        part = part.strip()
        if "-" in part:
            lo, hi = part.split("-", 1)
            for idx in range(int(lo), int(hi) + 1):
                if 1 <= idx <= len(all_files):
                    selected.append(all_files[idx - 1])
        elif part.isdigit():
            idx = int(part)
            if 1 <= idx <= len(all_files):
                selected.append(all_files[idx - 1])
    return selected


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="*", type=Path, help="recordings (default: interactive picker)")
    ap.add_argument("--segment", default="wtds", choices=sorted(SEGMENTS))
    ap.add_argument("--threshold", type=float, default=0.6, help="match score 0-1 (default 0.6)")
    ap.add_argument("--dry-run", "-n", action="store_true", help="show detected cut times; write nothing")
    ap.add_argument("--force", action="store_true", help="overwrite existing output files")
    ap.add_argument("--outdir", type=Path, help="output folder (default ~/TheTicket/<show>)")
    ap.add_argument("--all", dest="pick_all", action="store_true",
                    help="process all matching recordings without prompting")
    ap.add_argument("--transcribe", action=argparse.BooleanOptionalAction, default=None,
                    help="transcribe each cut after writing (default: on for Enews/Odeck/etc.)")
    ap.add_argument("--transcribe-model", default="small",
                    choices=["tiny", "base", "small", "medium", "large-v3"],
                    help="Whisper model for transcription (default: small)")
    args = ap.parse_args()

    seg = SEGMENTS[args.segment]
    if not Path(seg["start"]).exists():
        sys.exit(f"Missing sting: {seg['start']}")
    if seg.get("end") and not Path(seg["end"]).exists():
        sys.exit(f"Missing sting: {seg['end']}")

    # Resolve transcription default
    do_transcribe = args.transcribe if args.transcribe is not None else _transcribe_default(seg)

    # File selection
    if args.files:
        files = [f.expanduser() for f in args.files]
    elif args.pick_all or args.dry_run:
        files = sorted(RECORDINGS.glob(f"{seg['show']} *.mp3"))
    else:
        all_files = sorted(RECORDINGS.glob(f"{seg['show']} *.mp3"))
        files = pick_files(all_files, seg["show"])

    if not files:
        sys.exit(f"No recordings found for '{seg['show']}' in {RECORDINGS}")
    outdir = args.outdir or TICKET / seg.get("folder", seg["show"])

    if do_transcribe and not args.dry_run:
        print(f"   Transcription: ON (model={args.transcribe_model})")

    made = skipped = missed = 0
    transcribed = 0
    for rec in files:
        rec = rec.expanduser()
        print(f"\n{rec.name}", flush=True)
        cuts = find_cuts(rec, seg, args.threshold, verbose=args.dry_run)
        if not cuts:
            print("   no complete segment found (try --dry-run to see match scores)")
            missed += 1
            continue
        date = recording_date(rec) or "undated"
        for n, c in enumerate(cuts, 1):
            suffix = "" if len(cuts) == 1 else f" {n}"
            dst = outdir / f"{seg['name']} {date}{suffix}.mp3"
            line = (f"   {seg['name']}: {fmt(c.start)} -> {fmt(c.end)}  ({(c.end - c.start) / 60:.1f} min, "
                    f"scores {c.start_score:.2f}/{c.end_score:.2f})  -> {dst.name}")
            if args.dry_run:
                print(line + ("  [exists]" if dst.exists() else ""))
            elif dst.exists() and not args.force:
                print(line + "  -- exists, skipped (use --force)")
                skipped += 1
            else:
                cut_audio(rec, dst, c.start, c.end)
                print(line + "  OK")
                made += 1
                if do_transcribe:
                    transcribe_cut(dst, model=args.transcribe_model)
                    transcribed += 1

    if not args.dry_run:
        t_note = f", {transcribed} transcribed" if do_transcribe else ""
        print(f"\nDone: {made} cut{t_note}, {skipped} skipped (already existed), {missed} with no match.")


if __name__ == "__main__":
    main()
