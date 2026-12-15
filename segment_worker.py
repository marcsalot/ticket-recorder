#!/usr/bin/env python3
"""
segment_worker.py — turn the VPS's ad-free parts into named, transcribed segments.

The VPS (ad_breaks.py batch) cuts every recording at its ad breaks and rclone copies the
result to Dropbox:  ~/Dropbox/TheTicket/_Auto/<Show>/<Show YYYYMMDD>/breaks.json + "part NN.mp3".
That folder is the queue. This worker runs on the Mac whenever it is awake (LaunchAgent
com.theticket.segmentworker) and works through it oldest first, so nothing is lost while the
Mac is closed: it just catches up later.

For each part of a recording whose ad-break confidence is >= THRESHOLD:
  1. post it to Transistor (The Ticket Archive) as an UNLISTED DRAFT titled "Part NN - Show M.D.YYYY"
  2. transcribe it with ticket_transcribe.py (no Anthropic API; summary queued for Claude)
  3. look for a known segment name in the first ~90 s of the transcript
       found  → retitle "Segment - Show M.D.YYYY", add tags, publish at its original air time
       absent → stays a draft and is listed by `pending` for Claude/Marcus to name

Usage:
  python3 segment_worker.py run [--since YYYYMMDD] [--limit N] [--dry-run] [--no-transcribe]
  python3 segment_worker.py status                  # counts per step
  python3 segment_worker.py pending                 # drafts that still need a name
  python3 segment_worker.py name EPISODE_ID "Segment Name" [--tags "a, b"]   # name + publish
  python3 segment_worker.py skip EPISODE_ID         # leave it unpublished for good

State: ~/.segment_worker_state.json   Log: logs/segment_worker.log
"""

from __future__ import annotations

import argparse
import fcntl
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import segment_post as sp  # noqa: E402  (Transistor helpers, tag rules, env loading)

QUEUE_ROOT = Path("~/Dropbox/TheTicket/_Auto").expanduser()
STATE_FILE = Path("~/.segment_worker_state.json").expanduser()
LOG_FILE = HERE / "logs" / "segment_worker.log"
LOCK_FILE = Path("/tmp/segment_worker.lock")
ARCHIVE_SHOW_ID = "497"          # The Ticket Archive
THRESHOLD = 0.8                  # same bar adfree_feed.py uses for "ads are really gone"
NAME_WINDOW = 90.0               # seconds at the start of a part searched for a segment intro
MIN_PART_SECS = 60.0             # shorter parts (bumpers, show close) are skipped
SETTLE_SECS = 300                # ignore files Dropbox touched in the last 5 min (still syncing)
CENTRAL = ZoneInfo("America/Chicago")
PYTHON = "/usr/bin/python3"      # the interpreter that has faster-whisper + pyannote

# Known recurring segments: (title used in posts, phrases heard in the intro, shows it airs on).
# Phrases are matched against normalized transcript text (lowercase, no punctuation/hyphens).
SEGMENTS: list[tuple[str, list[str], list[str]]] = [
    ("Observation Deck",      ["observation deck"],                          ["The Musers", "Work in Progress", "The Sweet Spot", "The Hardline"]),
    ("Ebrake",                ["e brake", "ebrake", "emergency brake"],      ["The Musers", "Work in Progress"]),
    ("Muse in the News",      ["muse in the news", "musers in the news"],    ["The Musers"]),
    ("Gordo Goes Wireless",   ["gordo goes wireless"],                       ["The Musers"]),
    ("Craigs Book Club",      ["book club"],                                 ["The Musers"]),
    ("Musical Musers",        ["musical musers"],                            ["The Musers"]),
    ("Ticket Mouse",          ["ticket mouse"],                              ["The Musers"]),
    ("Generic Youth Minister", ["generic youth minister"],                   ["The Musers"]),
    ("Am I the Jerk",         ["am i the jerk"],                             ["The Invasion"]),
    ("Birdhouse",             ["birdhouse", "bird house"],                   ["The Invasion"]),
    ("Boy Music",             ["boy music"],                                 ["The Invasion"]),
    ("Friday Frivolity",      ["friday frivolity"],                          ["The Invasion"]),
    ("Da News",               ["da news"],                                   ["The Invasion"]),
    ("Rent Free",             ["rent free"],                                 ["The Sweet Spot", "The Invasion"]),
    ("NIT Brake",             ["nit brake", "nit break"],                    ["The Sweet Spot"]),
    ("Afternoon Jub",         ["afternoon jub"],                             ["The Sweet Spot", "The Musers"]),
    ("Audio Depot",           ["audio depot"],                               ["The Sweet Spot"]),
    ("WTDS",                  ["why today doesnt suck", "why today does not suck"], ["The Hardline", "The Sweet Spot"]),
    ("Trifecta",              ["trifecta"],                                  ["The Hardline"]),
    ("Snake Pit",             ["snake pit"],                                 ["The Hardline", "The Sweet Spot"]),
    ("Friday Fun",            ["friday fun"],                                ["The Hardline"]),
    ("Hardline Helpline",     ["hardline helpline"],                         ["The Hardline"]),
    ("Bobs World",            ["bobs world"],                                ["The Hardline"]),
    ("Daveland",              ["daveland"],                                  ["The Hardline"]),
    ("Community Quick Hits",  ["community quick hits", "quick hits"],        ["The Hardline"]),
    ("E-News",                ["e news", "enews"],                           ["The Hardline"]),
    ("Concert Calendar",      ["concert calendar"],                          ["The Hardline"]),
    ("Sturmcenter",           ["sturm center", "sturmcenter"],               ["The Hardline"]),
    ("Ham Radio",             ["ham radio"],                                 ["Work in Progress"]),
    ("WIP News",              ["wip news", "work in progress news"],         ["Work in Progress"]),
]


# ── small helpers ───────────────────────────────────────────────────────────────

def log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line, flush=True)
    LOG_FILE.parent.mkdir(exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(STATE_FILE)


def api_key() -> str:
    sp.load_env()
    key = sp.os.environ.get("TRANSISTOR_API_KEY", "")
    if not key:
        sys.exit("TRANSISTOR_API_KEY missing from ~/.segment_post_env")
    return key


def normalize(text: str) -> str:
    text = text.lower().replace("-", " ").replace("’", "").replace("'", "")
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def show_and_date(stem: str) -> tuple[str, datetime]:
    m = re.match(r"^(.*) (\d{4})(\d{2})(\d{2})$", stem)
    if not m:
        raise ValueError(f"unexpected recording name: {stem}")
    return m.group(1), datetime(int(m.group(2)), int(m.group(3)), int(m.group(4)))


def date_label(d: datetime) -> str:
    return f"{d.month}.{d.day}.{d.year}"


def vtt_text_before(vtt: Path, limit: float) -> str:
    """Text of the VTT cues that start within the first `limit` seconds."""
    out, start = [], None
    for line in vtt.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"(\d+):(\d+):(\d+)[.,]\d+\s+-->", line) or re.match(r"(\d+):(\d+)[.,]\d+\s+-->", line)
        if m:
            parts = [int(x) for x in m.groups()]
            start = parts[0] * 3600 + parts[1] * 60 + parts[2] if len(parts) == 3 else parts[0] * 60 + parts[1]
            continue
        if start is not None and start <= limit and line.strip() and not line.startswith(("WEBVTT", "NOTE")):
            out.append(re.sub(r"<[^>]+>", "", line))   # drop <v Speaker> voice tags
    return " ".join(out)


def detect_segment(show: str, intro_text: str) -> Optional[str]:
    text = f" {normalize(intro_text)} "
    for title, phrases, shows in SEGMENTS:
        if shows and show not in shows:
            continue
        if any(f" {p} " in text for p in phrases):
            return title
    return None


def tags_for(show: str, title: str, air: datetime) -> list[str]:
    tags = sp.default_tags_for(show)
    add, remove = sp.auto_tags_for(title, title)
    tags = [t for t in tags if t not in remove] + [t for t in add if t not in tags]
    if str(air.year) not in tags:
        tags.append(str(air.year))
    return tags


# ── Transistor ──────────────────────────────────────────────────────────────────

def post_draft(key: str, mp3: Path, title: str, tags: list[str]) -> str:
    auth = sp.t_get("/episodes/authorize_upload", key, {"filename": mp3.name})
    attrs = auth["data"]["attributes"]
    sp.upload_to_s3(attrs["upload_url"], mp3)
    ep = sp.t_post("/episodes", key, {
        "episode[show_id]": ARCHIVE_SHOW_ID,
        "episode[title]": title,
        "episode[audio_url]": attrs["audio_url"],
        "episode[keywords]": ", ".join(tags),
    })
    return ep["data"]["id"]


def current_keywords(key: str, ep_id: str) -> list[str]:
    attrs = sp.t_get(f"/episodes/{ep_id}", key)["data"]["attributes"]
    return [k.strip() for k in (attrs.get("keywords") or "").split(",") if k.strip()]


def name_and_publish(key: str, item: dict, segment: str, extra_tags: list[str]) -> None:
    air = datetime.fromisoformat(item["air"])
    title = f"{segment} - {item['show']} {date_label(air)}"
    tags = current_keywords(key, item["episode_id"])          # keep tags the transcriber added
    for t in tags_for(item["show"], title, air) + extra_tags:
        if t.lower() not in {x.lower() for x in tags}:
            tags.append(t)
    sp.t_patch(f"/episodes/{item['episode_id']}", key, {
        "episode[title]": title, "episode[keywords]": ", ".join(tags)})
    sp.t_patch(f"/episodes/{item['episode_id']}/publish", key, {
        "episode[status]": "published",
        "episode[published_at]": air.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")})
    item.update(step="published", title=title, segment=segment, published=time.time())
    log(f"  ✓ published {item['episode_id']}: {title}")


# ── queue scan ──────────────────────────────────────────────────────────────────

def scan(since: str) -> list[dict]:
    """Every usable part in the Dropbox queue, oldest recording first."""
    found = []
    now = time.time()
    for info_path in sorted(QUEUE_ROOT.glob("*/*/breaks.json")):
        rec_dir = info_path.parent
        try:
            show, day = show_and_date(rec_dir.name)
        except ValueError:
            continue
        if day.strftime("%Y%m%d") < since:
            continue
        info = json.loads(info_path.read_text())
        conf = info.get("confidence", 0)
        air_start = info.get("air_start")
        for i, p in enumerate(info.get("parts", []), 1):
            mp3 = rec_dir / p["file"]
            found.append({
                "id": f"{show}/{rec_dir.name}/{p['file']}", "show": show, "day": day.strftime("%Y%m%d"),
                "part": i, "mp3": str(mp3), "length": p["end"] - p["start"], "confidence": conf,
                "air": (datetime.fromtimestamp(air_start + p["start"], CENTRAL) if air_start
                        else day.replace(tzinfo=CENTRAL)).isoformat(),
                "ready": mp3.exists() and now - mp3.stat().st_mtime > SETTLE_SECS,
            })
    found.sort(key=lambda x: (x["day"], x["air"]))
    return found


# ── commands ────────────────────────────────────────────────────────────────────

def cmd_run(args) -> None:
    lock = LOCK_FILE.open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another segment_worker run is in progress")
        return
    key = api_key()
    state = load_state()
    done = 0
    for part in scan(args.since):
        item = state.get(part["id"])
        if item and item.get("step") in ("published", "needs_name", "skipped"):
            continue
        if not part["ready"]:
            continue
        if item is None:
            if part["confidence"] < THRESHOLD:
                state[part["id"]] = {**part, "step": "skipped", "why": f"ad-break confidence {part['confidence']:.2f}"}
                save_state(state)
                continue
            if part["length"] < MIN_PART_SECS:
                state[part["id"]] = {**part, "step": "skipped", "why": "shorter than a minute"}
                save_state(state)
                continue
        if args.limit and done >= args.limit:
            break
        item = item or dict(part)
        mp3 = Path(item["mp3"])
        air = datetime.fromisoformat(item["air"])
        log(f"{item['id']}  (aired {air:%a %m/%d %I:%M %p})")
        if args.dry_run:
            log("  [dry-run] would post draft, transcribe, and name")
            done += 1
            continue
        try:
            if not item.get("episode_id"):
                title = f"Part {item['part']:02d} - {item['show']} {date_label(air)}"
                item["episode_id"] = post_draft(key, mp3, title, tags_for(item["show"], title, air))
                item["step"] = "draft"
                state[item["id"]] = item
                save_state(state)
                log(f"  draft {item['episode_id']}: {title}")
            vtt = mp3.with_suffix(".vtt")
            if item["step"] == "draft" and not args.no_transcribe:
                cmd = [PYTHON, "-W", "ignore", str(HERE / "ticket_transcribe.py"), str(mp3),
                       "--episode-id", item["episode_id"], "--model", args.model, "--no-review"]
                if vtt.exists():
                    cmd.append("--use-existing")
                r = subprocess.run(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                (LOG_FILE.parent / "segment_worker_transcribe.log").open("a").write(r.stdout)
                if r.returncode != 0 or not vtt.exists():
                    raise RuntimeError(f"transcription failed (exit {r.returncode}); see segment_worker_transcribe.log")
                item["step"] = "transcribed"
                state[item["id"]] = item
                save_state(state)
            if item["step"] in ("draft", "transcribed"):
                segment = detect_segment(item["show"], vtt_text_before(vtt, NAME_WINDOW)) if vtt.exists() else None
                if segment:
                    name_and_publish(key, item, segment, [])
                else:
                    item["step"] = "needs_name"
                    log("  no known segment intro — left as a draft for naming")
            state[item["id"]] = item
            save_state(state)
            done += 1
        except Exception as exc:          # noqa: BLE001 — log and move on; retried next run
            item["error"] = str(exc)[:500]
            state[item["id"]] = item
            save_state(state)
            log(f"  ERROR {exc}")
    log(f"run finished: {done} part(s) processed")


def cmd_status(args) -> None:
    state = load_state()
    counts: dict[str, int] = {}
    for v in state.values():
        counts[v.get("step", "?")] = counts.get(v.get("step", "?"), 0) + 1
    waiting = [p for p in scan(args.since) if p["id"] not in state]
    print(json.dumps({"by_step": counts, "not_started": len(waiting),
                      "errors": [k for k, v in state.items() if v.get("error") and v.get("step") != "published"]},
                     indent=2))


def cmd_pending(args) -> None:
    for k, v in sorted(load_state().items(), key=lambda kv: kv[1].get("air", "")):
        if v.get("step") == "needs_name":
            txt = Path(v["mp3"]).with_suffix(".txt")
            print(f"{v['episode_id']}\t{v['show']}\t{v['air'][:16]}\t{int(v['length'] // 60)} min\t{txt}")


def find_by_episode(state: dict, ep_id: str) -> dict:
    for v in state.values():
        if str(v.get("episode_id")) == str(ep_id):
            return v
    sys.exit(f"episode {ep_id} is not in the segment worker state")


def cmd_name(args) -> None:
    state = load_state()
    item = find_by_episode(state, args.episode_id)
    extra = [t.strip() for t in (args.tags or "").split(",") if t.strip()]
    name_and_publish(api_key(), item, args.segment, extra)
    save_state(state)


def cmd_skip(args) -> None:
    state = load_state()
    item = find_by_episode(state, args.episode_id)
    item.update(step="skipped", why="skipped by hand")
    save_state(state)
    log(f"skipped {args.episode_id} (stays an unpublished draft)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run")
    r.add_argument("--since", default="20261215", help="only recordings on/after YYYYMMDD")
    r.add_argument("--limit", type=int, default=0, help="max parts per run (0 = all)")
    r.add_argument("--model", default="small")
    r.add_argument("--dry-run", "-n", action="store_true")
    r.add_argument("--no-transcribe", action="store_true")
    s = sub.add_parser("status")
    s.add_argument("--since", default="20261215")
    sub.add_parser("pending")
    n = sub.add_parser("name")
    n.add_argument("episode_id")
    n.add_argument("segment", help='e.g. "Observation Deck" or "Monty Gets in a Wreck"')
    n.add_argument("--tags", help="extra comma-separated tags")
    k = sub.add_parser("skip")
    k.add_argument("episode_id")
    args = ap.parse_args()
    {"run": cmd_run, "status": cmd_status, "pending": cmd_pending, "name": cmd_name, "skip": cmd_skip}[args.command](args)


if __name__ == "__main__":
    main()
