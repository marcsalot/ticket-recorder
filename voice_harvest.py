#!/usr/bin/env python3
"""
voice_harvest.py — Grow voice profiles from transcripts you've already corrected.

After you fix the speaker labels in a .vtt, run this on it. It finds each
speaker's longest uninterrupted stretches, embeds them, checks them against the
existing profiles, and folds the clean ones into voice_profiles.json (hosts) or
character_profiles.json (multi-character bits like Touchdown Bros).

Safety:
  * Dry-run by default. Nothing is written without --apply.
  * Purity check: a window that sounds more like someone else's profile than the
    labelled speaker's is rejected (catches mislabels and crosstalk — e.g. the
    WTDS Monty sample that started pulling Corby).
  * Accuracy guardrail: every harvested window is classified with the current
    profiles and with the updated ones (leave-one-out, so a window never grades
    itself). If overall accuracy drops, --apply refuses unless --force.
  * Profiles are backed up to backups/ before every write.
  * Every window is recorded in harvest_log.json and skipped on later runs.

Usage:
  python3 voice_harvest.py "~/Dropbox/The Ticket/The Hardline/WTDS 20261130.vtt"
  python3 voice_harvest.py a.vtt b.vtt --apply
  python3 voice_harvest.py --replay --apply   # re-add harvested windows after a full voice_enroll.py run

The audio is expected next to the .vtt with the same name (.mp3). Use --audio
to point elsewhere when harvesting a single .vtt.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import warnings
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np

warnings.filterwarnings("ignore")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import voice_enroll as ve  # noqa: E402  (loads credentials + profile paths)

HARVEST_LOG = HERE / "harvest_log.json"
BACKUP_DIR = HERE / "backups"
ID_THRESHOLD = 0.45            # same as ticket_transcribe.py
SKIP_LABELS = {"", "unknown", "(none)", "clip"}   # "Clip" = audio clips, not a voice to learn
MIN_AUDIO_SEC = 3.0            # never embed less than this

_TS_RE = re.compile(
    r"(\d+):(\d{2}):(\d{2}(?:\.\d+)?)\s*-->\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)"
)
_VOICE_RE = re.compile(r"^<v ([^>]+)>")


# ── Data ──────────────────────────────────────────────────────────────────────

@dataclass
class Window:
    speaker: str
    start: float
    end: float
    audio: Path
    pool: str                       # "host" or "char"
    emb: Optional[np.ndarray] = None
    verdict: str = ""
    own: Optional[float] = None
    other: tuple[str, float] = ("", 0.0)

    @property
    def dur(self) -> float:
        return self.end - self.start

    @property
    def key(self) -> str:
        try:
            rel = self.audio.resolve().relative_to(ve.DROPBOX.resolve())
        except ValueError:
            rel = self.audio
        return f"{rel}@{self.start:.1f}-{self.end:.1f}"

    @property
    def accepted(self) -> bool:
        return self.verdict in ("ok", "new")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _unit(v: np.ndarray) -> np.ndarray:
    return v / (np.linalg.norm(v) + 1e-9)


def _cos(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))


def _mmss(sec: float) -> str:
    return f"{int(sec // 60)}:{int(sec % 60):02d}"


def nearest(emb: np.ndarray, vecs: dict[str, np.ndarray],
            exclude: Optional[str] = None) -> tuple[str, float]:
    best = ("", -1.0)
    for name, v in vecs.items():
        if name == exclude:
            continue
        s = _cos(emb, v)
        if s > best[1]:
            best = (name, s)
    return best


def pool_vecs(profiles: dict) -> dict[str, np.ndarray]:
    return {k: np.array(v["embedding"]) for k, v in profiles.items() if v.get("embedding")}


def load_log() -> dict:
    if HARVEST_LOG.exists():
        return json.loads(HARVEST_LOG.read_text())
    return {}


# ── VTT parsing & window selection ───────────────────────────────────────────

def parse_vtt(path: Path) -> list[tuple[float, float, str]]:
    cues = []
    for block in re.split(r"\n\s*\n", path.read_text(encoding="utf-8")):
        m = _TS_RE.search(block)
        if not m:
            continue
        start = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
        end = int(m[4]) * 3600 + int(m[5]) * 60 + float(m[6])
        speaker = ""
        for line in block.splitlines():
            v = _VOICE_RE.match(line.strip())
            if v:
                speaker = v[1].strip()
                break
        cues.append((start, end, speaker))
    return cues


def speaker_runs(cues, max_gap: float) -> list[list]:
    """Merge consecutive same-speaker cues into [start, end, speaker] runs."""
    runs: list[list] = []
    for s, e, spk in cues:
        if runs and runs[-1][2] == spk and s - runs[-1][1] <= max_gap:
            runs[-1][1] = max(runs[-1][1], e)
        else:
            runs.append([s, e, spk])
    return runs


def select_windows(vtt: Path, audio: Path, args, char_names: set[str]) -> list[Window]:
    runs = speaker_runs(parse_vtt(vtt), args.max_gap)
    by_spk: dict[str, list[Window]] = defaultdict(list)
    for s, e, spk in runs:
        if spk.lower() in SKIP_LABELS:
            continue
        # Trim both edges: Whisper segment boundaries rarely line up with speaker changes
        s, e = s + args.trim, e - args.trim
        if e - s < args.min_sec:
            continue
        if e - s > args.max_sec:                     # centre a max-length window
            mid = (s + e) / 2
            s, e = mid - args.max_sec / 2, mid + args.max_sec / 2
        pool = "char" if spk in char_names else "host"
        by_spk[spk].append(Window(spk, round(s, 1), round(e, 1), audio, pool))
    out = []
    for ws in by_spk.values():
        out += sorted(ws, key=lambda w: w.dur, reverse=True)[: args.per_file]
    return out


# ── Embedding ─────────────────────────────────────────────────────────────────

def embed_windows(windows: list[Window]) -> None:
    import torch
    import torchaudio

    print("\nLoading embedding model…", flush=True)
    _, embedding_model, device = ve.load_pipeline()

    by_audio: dict[Path, list[Window]] = defaultdict(list)
    for w in windows:
        by_audio[w.audio].append(w)

    for audio, ws in by_audio.items():
        print(f"  Embedding {len(ws)} window(s) from {audio.name}…", flush=True)
        wav, sr = torchaudio.load(str(audio))
        if wav.shape[0] > 1:
            wav = wav.mean(dim=0, keepdim=True)
        if sr != 16000:
            wav = torchaudio.transforms.Resample(sr, 16000)(wav)
            sr = 16000
        for w in ws:
            seg = wav[:, int(w.start * sr): int(w.end * sr)]
            if seg.shape[1] < MIN_AUDIO_SEC * sr:
                w.verdict = "too short"
                continue
            with torch.no_grad():
                e = embedding_model(seg.to(device).unsqueeze(0))
            arr = e.flatten() if isinstance(e, np.ndarray) else e.cpu().numpy().flatten()
            w.emb = _unit(arr.astype(np.float64))


# ── Purity check ──────────────────────────────────────────────────────────────

def judge(windows: list[Window], vecs: dict[str, dict[str, np.ndarray]], args) -> None:
    for w in windows:
        if w.emb is None:
            continue
        pool = vecs[w.pool]
        own_vec = pool.get(w.speaker)
        w.other = nearest(w.emb, pool, exclude=w.speaker)
        if own_vec is None:
            w.verdict = "new" if w.other[1] < args.new_max_other else f"sounds like {w.other[0]}"
            continue
        w.own = _cos(w.emb, own_vec)
        if w.other[1] > w.own + args.margin:
            w.verdict = f"sounds like {w.other[0]}"
        elif w.own < args.min_own:
            w.verdict = "outlier"
        else:
            w.verdict = "ok"

    # Cap how many new windows any one speaker absorbs per run (avoid sudden swings)
    by_spk: dict[str, list[Window]] = defaultdict(list)
    for w in windows:
        if w.accepted:
            by_spk[w.speaker].append(w)
    for ws in by_spk.values():
        for w in sorted(ws, key=lambda x: x.dur, reverse=True)[args.max_per_speaker:]:
            w.verdict = "over cap"


# ── Profile update ────────────────────────────────────────────────────────────

def build_updated(profiles: dict, windows: list[Window]):
    """Return (new_profiles, totals) where totals are unnormalised sums for LOO eval."""
    new = json.loads(json.dumps(profiles))
    groups: dict[str, list[Window]] = defaultdict(list)
    for w in windows:
        if w.accepted and w.emb is not None:
            groups[w.speaker].append(w)

    totals: dict[str, np.ndarray] = {}
    for spk, ws in groups.items():
        entry = new.get(spk)
        if entry and entry.get("embedding"):
            weight = entry.get("weight") or max(1, len(set(entry.get("sources", []))))
            total = np.array(entry["embedding"]) * weight
            n = weight
        else:
            entry = new.setdefault(spk, {"sources": []})
            total = np.zeros_like(ws[0].emb)
            n = 0
        for w in ws:
            total = total + w.emb
            n += 1
        totals[spk] = total
        entry["embedding"] = _unit(total).tolist()
        entry["weight"] = n
        entry["sources"] = entry.get("sources", []) + [w.key for w in ws]
        entry["harvested"] = entry.get("harvested", []) + [w.key for w in ws]
    return new, totals


# ── Evaluation ────────────────────────────────────────────────────────────────

def evaluate(windows: list[Window], vecs: dict[str, dict[str, np.ndarray]],
             totals: Optional[dict[str, dict[str, np.ndarray]]] = None):
    per: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    conf: Counter = Counter()
    for w in windows:
        if w.emb is None:
            continue
        pool = vecs[w.pool]
        t = (totals or {}).get(w.pool, {})
        if w.accepted and w.speaker in t:          # leave this window out of its own profile
            pool = dict(pool)
            loo = t[w.speaker] - w.emb
            if np.linalg.norm(loo) > 1e-6:
                pool[w.speaker] = _unit(loo)
            else:
                pool.pop(w.speaker, None)
        name, sim = nearest(w.emb, pool)
        pred = name if sim >= ID_THRESHOLD else "Unknown"
        per[w.speaker][1] += 1
        if pred == w.speaker:
            per[w.speaker][0] += 1
        else:
            conf[(w.speaker, pred)] += 1
    return per, conf


def _total_acc(per) -> tuple[int, int]:
    return sum(v[0] for v in per.values()), sum(v[1] for v in per.values())


# ── Write ─────────────────────────────────────────────────────────────────────

def backup_and_write(hosts: dict, chars: dict) -> None:
    BACKUP_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for f in (ve.PROFILES_FILE, ve.CHARACTER_PROFILES_FILE):
        if f.exists():
            shutil.copy2(f, BACKUP_DIR / f"{f.stem}.{stamp}.json")
    ve.PROFILES_FILE.write_text(json.dumps(hosts, indent=2))
    ve.CHARACTER_PROFILES_FILE.write_text(json.dumps(chars, indent=2))
    print(f"  Backed up previous profiles → backups/*.{stamp}.json")
    print(f"  Wrote {ve.PROFILES_FILE.name} ({len(hosts)}) and "
          f"{ve.CHARACTER_PROFILES_FILE.name} ({len(chars)})")


def record_log(log: dict, windows: list[Window]) -> None:
    today = datetime.now().strftime("%Y-%m-%d")
    for w in windows:
        if w.emb is None and w.verdict != "too short":
            continue
        rec = {"speaker": w.speaker, "pool": w.pool, "verdict": w.verdict, "date": today}
        if w.accepted:
            rec["emb"] = [round(x, 6) for x in w.emb.tolist()]
        log[w.key] = rec
    HARVEST_LOG.write_text(json.dumps(log, indent=1))


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(description="Harvest voice samples from corrected transcripts.")
    ap.add_argument("vtts", nargs="*", type=Path, help="Corrected .vtt files")
    ap.add_argument("--audio", type=Path, help="Audio file (only with a single .vtt)")
    ap.add_argument("--apply", action="store_true", help="Write updated profiles (default: dry-run)")
    ap.add_argument("--force", action="store_true", help="Apply even if accuracy drops")
    ap.add_argument("--replay", action="store_true",
                    help="Re-add logged harvested windows missing from profiles (after voice_enroll.py)")
    ap.add_argument("--recheck", action="store_true",
                    help="Re-evaluate previously rejected windows (e.g. after fixing their labels)")
    ap.add_argument("--min-sec", type=float, default=15, help="Shortest usable run (default 15s)")
    ap.add_argument("--max-sec", type=float, default=45, help="Longest window to embed (default 45s)")
    ap.add_argument("--trim", type=float, default=1.0, help="Seconds trimmed off each run edge")
    ap.add_argument("--max-gap", type=float, default=1.5, help="Max silence inside one run")
    ap.add_argument("--per-file", type=int, default=3, help="Max windows per speaker per file")
    ap.add_argument("--max-per-speaker", type=int, default=6, help="Max new windows per speaker per run")
    ap.add_argument("--margin", type=float, default=0.02,
                    help="Reject if another profile beats the labelled one by more than this")
    ap.add_argument("--min-own", type=float, default=0.35, help="Reject if similarity to own profile is below this")
    ap.add_argument("--new-max-other", type=float, default=0.70,
                    help="For a new speaker, reject if already this close to someone else")
    args = ap.parse_args()

    hosts, chars = ve.load_profiles(), ve.load_char_profiles()
    char_names = set(chars) | set(ve.MULTI_CHAR_NAMES)
    log = load_log()

    # ── Replay mode ──
    if args.replay:
        windows = []
        for key, rec in log.items():
            if "emb" not in rec:
                continue
            store = chars if rec["pool"] == "char" else hosts
            if key in store.get(rec["speaker"], {}).get("harvested", []):
                continue
            audio, _, span = key.rpartition("@")
            s, _, e = span.partition("-")
            windows.append(Window(rec["speaker"], float(s), float(e), Path(audio), rec["pool"],
                                  emb=np.array(rec["emb"]), verdict="ok"))
        if not windows:
            print("Nothing to replay — all logged windows are already in the profiles.")
            return
        print(f"Replaying {len(windows)} harvested window(s):")
        for spk, n in Counter(w.speaker for w in windows).most_common():
            print(f"  {spk}: {n}")
        new_hosts, _ = build_updated(hosts, [w for w in windows if w.pool == "host"])
        new_chars, _ = build_updated(chars, [w for w in windows if w.pool == "char"])
        if args.apply:
            backup_and_write(new_hosts, new_chars)
        else:
            print("\nDry-run — add --apply to write.")
        return

    if not args.vtts:
        ap.error("give one or more corrected .vtt files (or --replay)")
    if args.audio and len(args.vtts) != 1:
        ap.error("--audio only works with a single .vtt")

    # ── Select windows ──
    windows: list[Window] = []
    for vtt in args.vtts:
        vtt = vtt.expanduser()
        audio = (args.audio.expanduser() if args.audio else vtt.with_suffix(".mp3"))
        if not vtt.exists() or not audio.exists():
            sys.exit(f"Missing file: {vtt if not vtt.exists() else audio}")
        ws = select_windows(vtt, audio, args, char_names)

        def done(w: Window) -> bool:
            rec = log.get(w.key)
            if rec is None:
                return False
            # --recheck revisits rejections only; accepted windows are already in a profile
            return rec.get("verdict") in ("ok", "new") if args.recheck else True

        fresh = [w for w in ws if not done(w)]
        skipped = len(ws) - len(fresh)
        print(f"{vtt.name}: {len(fresh)} window(s) from "
              f"{len({w.speaker for w in fresh})} speaker(s)"
              + (f", {skipped} already harvested" if skipped else ""))
        windows += fresh

    if not windows:
        print("No new windows to harvest.")
        return

    embed_windows(windows)

    vecs = {"host": pool_vecs(hosts), "char": pool_vecs(chars)}
    judge(windows, vecs, args)

    # ── Per-window report ──
    print("\n── Windows ─────────────────────────────────────────────────────────────")
    for w in sorted(windows, key=lambda x: (x.speaker, x.audio.name, x.start)):
        own = f"own {w.own:.2f}" if w.own is not None else "own  —  "
        other = f"next {w.other[0]} {w.other[1]:.2f}" if w.other[0] else ""
        mark = "✓" if w.accepted else "✗"
        print(f"  {mark} {w.speaker:22} {w.audio.stem[:28]:28} {_mmss(w.start)}-{_mmss(w.end)} "
              f"({w.dur:4.0f}s)  {own}  {other:28}  {w.verdict}")

    # ── Build candidates & evaluate ──
    new_hosts, host_tot = build_updated(hosts, [w for w in windows if w.pool == "host"])
    new_chars, char_tot = build_updated(chars, [w for w in windows if w.pool == "char"])
    new_vecs = {"host": pool_vecs(new_hosts), "char": pool_vecs(new_chars)}

    before, conf_before = evaluate(windows, vecs)
    after, conf_after = evaluate(windows, new_vecs, {"host": host_tot, "char": char_tot})

    print("\n── Accuracy on these windows (after = leave-one-out) ────────────────────")
    print(f"  {'Speaker':22} {'before':>8} {'after':>8}  {'+windows':>8}")
    added = Counter(w.speaker for w in windows if w.accepted)
    for spk in sorted(set(before) | set(after)):
        b, a = before.get(spk, [0, 0]), after.get(spk, [0, 0])
        print(f"  {spk:22} {b[0]:>3}/{b[1]:<4} {a[0]:>3}/{a[1]:<4}  {added.get(spk, 0):>8}")
    bc, bn = _total_acc(before)
    ac, an = _total_acc(after)
    print(f"  {'TOTAL':22} {bc:>3}/{bn:<4} {ac:>3}/{an:<4}  {sum(added.values()):>8}")

    if conf_after:
        print("\n  Remaining confusions (labelled → predicted):")
        for (lab, pred), n in conf_after.most_common(8):
            print(f"    {lab} → {pred}: {n}")

    # ── Separation check: did any updated profile drift toward a neighbour? ──
    drift = []
    for pool, old_p, new_p in (("host", vecs["host"], new_vecs["host"]),
                               ("char", vecs["char"], new_vecs["char"])):
        for spk in added:
            if spk not in new_p:
                continue
            n_name, n_sim = nearest(new_p[spk], new_p, exclude=spk)
            o_sim = _cos(old_p[spk], old_p[n_name]) if spk in old_p and n_name in old_p else None
            if n_sim > 0.80 or (o_sim is not None and n_sim - o_sim > 0.05):
                drift.append(f"{spk} ↔ {n_name}: {o_sim if o_sim is not None else float('nan'):.2f} → {n_sim:.2f}")
    if drift:
        print("\n  ⚠ Profiles moving closer together:")
        for d in drift:
            print(f"    {d}")

    # ── Apply ──
    regressed = ac / max(an, 1) < bc / max(bn, 1)
    print()
    if not args.apply:
        print("Dry-run — nothing written. Re-run with --apply to update profiles.")
        return
    if not added:
        print("No windows accepted — nothing to apply.")
        record_log(log, windows)
        return
    if regressed and not args.force:
        print("✗ Accuracy dropped — not applying. Review the rejected windows/labels, or use --force.")
        return
    backup_and_write(new_hosts, new_chars)
    record_log(log, windows)
    print(f"  Logged {len(windows)} window(s) → {HARVEST_LOG.name}")


if __name__ == "__main__":
    main()
