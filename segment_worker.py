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
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import segment_post as sp  # noqa: E402  (Transistor helpers, tag rules, env loading)

QUEUE_ROOT = Path("~/Dropbox/TheTicket/_Auto").expanduser()
STATE_FILE = Path("~/.segment_worker_state.json").expanduser()
LIBRARY_ROOT = Path("~/Dropbox/The Ticket").expanduser()
SEGMENT_MAP_FILE = HERE / "segment_map.json"   # part number → segment, per show (+ dated overrides)
ADFREE_MOVE_AFTER_DAYS = 6       # VPS deletes its _Auto copy after 5 days
ORIGINAL_KEEP_DAYS = 14          # recordings with ads, same as the VPS
REGULAR_SHOWS = {"The Musers", "The Invasion", "The Sweet Spot", "The Hardline", "Work in Progress"}
PART_KEEP_DAYS = 30              # unused parts are deleted this long after processing
DONE_STEPS = ("published", "scheduled", "review", "needs_name", "skipped")
PUBLISH_DELAY = 24 * 3600        # approved segments publish 24 h after air
FILL_INS_FILE = HERE / "fill_ins.json"   # [{"slot": "The Musers", "show": "Work in Progress", "from": "YYYYMMDD", "to": "YYYYMMDD"}]
LOG_FILE = HERE / "logs" / "segment_worker.log"
LOCK_FILE = Path("/tmp/segment_worker.lock")
ARCHIVE_SHOW_ID = "497"          # The Ticket Archive
THRESHOLD = 0.8                  # same bar adfree_feed.py uses for "ads are really gone"
NAME_WINDOW = 150.0              # seconds searched for a segment intro (ticker + promos can run ~75 s)
MIN_PART_SECS = 60.0             # shorter parts (bumpers, show close) are skipped
SETTLE_SECS = 300                # ignore files Dropbox touched in the last 5 min (still syncing)
CENTRAL = ZoneInfo("America/Chicago")
_LOG_LOCK = threading.Lock()
PYTHON = sys.executable          # same interpreter as the worker (the one launchd has Full Disk Access for)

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
    ("The Ramp",              ["the ramp"],                                  ["Work in Progress"]),
    ("WIP News",              ["wip news", "work in progress news"],         ["Work in Progress"]),
]


# ── small helpers ───────────────────────────────────────────────────────────────

def log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line, flush=True)
    LOG_FILE.parent.mkdir(exist_ok=True)
    with _LOG_LOCK, LOG_FILE.open("a", encoding="utf-8") as fh:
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


def fill_in_for(slot: str, day: str) -> Optional[str]:
    """The show filling in for `slot` on YYYYMMDD `day`, per fill_ins.json, else None."""
    if not FILL_INS_FILE.exists():
        return None
    for f in json.loads(FILL_INS_FILE.read_text()):
        if f["slot"] == slot and f["from"] <= day <= f["to"]:
            return f["show"]
    return None


def effective_show(item: dict) -> str:
    return item.get("fill_in") or item["show"]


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


def name_episode(key: str, item: dict, segment: str, extra_tags: list[str]) -> None:
    """Retitle + retag the draft. It stays a draft (step 'review') until `publish`."""
    air = datetime.fromisoformat(item["air"])
    show = effective_show(item)
    title = f"{segment} - {show} {date_label(air)}"
    tags = current_keywords(key, item["episode_id"])          # keep tags the transcriber added
    if item.get("fill_in"):                                   # fill-in week: drop the regular hosts' tags
        regular = {t.lower() for t in sp.default_tags_for(item["show"])} - {"ktck"}
        tags = [t for t in tags if t.lower() not in regular]
    for t in tags_for(show, title, air) + extra_tags:
        if t.lower() not in {x.lower() for x in tags}:
            tags.append(t)
    sp.t_patch(f"/episodes/{item['episode_id']}", key, {
        "episode[title]": title, "episode[keywords]": ", ".join(tags)})
    item.update(step="review", title=title, segment=segment)
    log(f"  named {item['episode_id']}: {title}  (draft, awaiting review)")


def publish_episode(key: str, item: dict) -> None:
    air = datetime.fromisoformat(item["air"])
    sp.t_patch(f"/episodes/{item['episode_id']}/publish", key, {
        "episode[status]": "published",
        "episode[published_at]": air.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")})
    item.update(step="published", published=time.time())
    log(f"  ✓ published {item['episode_id']}: {item.get('title', '')}")


def expand_title(short: str) -> str:
    """Library short name → post title, using segment_post's aliases (Odeck → Observation Deck)."""
    title = short
    for pat, repl in sp.FILENAME_ALIASES.items():
        title = re.sub(pat, repl, title, flags=re.IGNORECASE)
    return title


def file_to_library(item: dict, short: str) -> Path:
    """Move the part and its transcripts to The Ticket/<Show>/ as '<Short> YYYYMMDD'."""
    dest_dir = LIBRARY_ROOT / effective_show(item)
    dest_dir.mkdir(parents=True, exist_ok=True)
    base = f"{short} {item['day']}"
    n = 1
    while (dest_dir / f"{base}.mp3").exists() and str(dest_dir / f"{base}.mp3") != item["mp3"]:
        n += 1
        base = f"{short} {item['day']} {n}"
    src = Path(item["mp3"])
    for ext in (".mp3", ".txt", ".vtt"):
        f = src.with_suffix(ext)
        if f.exists():
            f.replace(dest_dir / f"{base}{ext}")
    item["mp3"] = str(dest_dir / f"{base}.mp3")
    log(f"  filed → {dest_dir.name}/{base}.mp3 (+ transcripts)")
    return dest_dir / f"{base}.mp3"


def schedule_episode(key: str, item: dict) -> None:
    """Publish PUBLISH_DELAY after air time (or now, if that has already passed)."""
    air = datetime.fromisoformat(item["air"])
    when = max(air.timestamp() + PUBLISH_DELAY, time.time() + 120)
    at = datetime.fromtimestamp(when, timezone.utc)
    # Transistor reads a *scheduled* published_at in the show's time zone (Central), not UTC
    sp.t_patch(f"/episodes/{item['episode_id']}/publish", key, {
        "episode[status]": "scheduled",
        "episode[published_at]": at.astimezone(CENTRAL).strftime("%Y-%m-%d %H:%M:%S")})
    item.update(step="scheduled", publish_at=at.isoformat())
    log(f"  scheduled {item['episode_id']} for {at.astimezone(CENTRAL):%a %m/%d %I:%M %p} CT")


def approve(key: str, item: dict, short: str, extra_tags: list[str]) -> None:
    """Approved segment: usual title, scheduled 24 h after air, filed in the show folder."""
    name_episode(key, item, expand_title(short), extra_tags)
    schedule_episode(key, item)
    file_to_library(item, short)


def mapped_segment(item: dict) -> Optional[str]:
    """Short segment name for this part number from segment_map.json (date overrides win)."""
    if not SEGMENT_MAP_FILE.exists():
        return None
    m = json.loads(SEGMENT_MAP_FILE.read_text())
    part = str(item["part"])
    for o in m.get("overrides", []):
        if o["slot"] == item["show"] and o["from"] <= item["day"] <= o["to"] and part in o["parts"]:
            return o["parts"][part]
    weekday = datetime.strptime(item["day"], "%Y%m%d").weekday()
    if weekday < 5:
        return m.get("weekday", {}).get(item["show"], {}).get(part)
    return None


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
                "fill_in": fill_in_for(show, day.strftime("%Y%m%d")),
                "part": i, "mp3": str(mp3), "length": p["end"] - p["start"], "confidence": conf,
                "air": (datetime.fromtimestamp(air_start + p["start"], CENTRAL) if air_start
                        else day.replace(tzinfo=CENTRAL)).isoformat(),
                "ready": mp3.exists() and now - mp3.stat().st_mtime > SETTLE_SECS,
            })
    found.sort(key=lambda x: (x["day"], x["air"]))
    return found


# ── commands ────────────────────────────────────────────────────────────────────

def transcribe(item: dict, model: str) -> tuple[dict, Optional[str]]:
    """Run ticket_transcribe.py on one part (called from worker threads). Returns (item, error)."""
    mp3 = Path(item["mp3"])
    vtt = mp3.with_suffix(".vtt")
    cmd = [PYTHON, "-W", "ignore", str(HERE / "ticket_transcribe.py"), str(mp3),
           "--episode-id", item["episode_id"], "--model", model, "--no-review"]
    if vtt.exists():
        cmd.append("--use-existing")
    t0 = time.time()
    r = subprocess.run(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    with _LOG_LOCK, (LOG_FILE.parent / "segment_worker_transcribe.log").open("a") as fh:
        fh.write(r.stdout)
    if r.returncode != 0 or not vtt.exists():
        return item, f"transcription failed (exit {r.returncode}); see segment_worker_transcribe.log"
    log(f"  transcribed {item['episode_id']} in {time.time() - t0:.0f}s  ({Path(item['mp3']).name})")
    return item, None


def cmd_run(args) -> None:
    lock = LOCK_FILE.open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another segment_worker run is in progress")
        return
    key = api_key()
    state = load_state()

    # Which parts need work this run
    todo = []
    for part in scan(args.since):
        item = state.get(part["id"])
        if item and item.get("step") in ("published", "scheduled", "review", "needs_name", "skipped"):
            continue
        if not part["ready"]:
            continue
        if item is None:
            why = (f"ad-break confidence {part['confidence']:.2f}" if part["confidence"] < THRESHOLD
                   else "shorter than a minute" if part["length"] < MIN_PART_SECS else None)
            if why:
                state[part["id"]] = {**part, "step": "skipped", "why": why, "processed": time.time()}
                save_state(state)
                continue
        todo.append(item or dict(part))
        if args.limit and len(todo) >= args.limit:
            break
    if not todo:
        log("run finished: nothing new")
        tidy()
        tidy_originals()
        return
    for item in todo:
        air = datetime.fromisoformat(item["air"])
        log(f"{item['id']}  (aired {air:%a %m/%d %I:%M %p})" + (f"  fill-in: {item['fill_in']}" if item.get("fill_in") else ""))
    if args.dry_run:
        log(f"[dry-run] would post {len(todo)} draft(s), transcribe with {args.workers} worker(s), and name them")
        return

    # 1. Post drafts one at a time (Transistor rate limit)
    for item in todo:
        if item.get("episode_id"):
            continue
        air = datetime.fromisoformat(item["air"])
        show = effective_show(item)
        title = f"Part {item['part']:02d} - {show} {date_label(air)}"
        try:
            item["episode_id"] = post_draft(key, Path(item["mp3"]), title, tags_for(show, title, air))
            item.update(step="draft", title=title)
            log(f"  draft {item['episode_id']}: {title}")
        except Exception as exc:          # noqa: BLE001 — retried next run
            item["error"] = str(exc)[:500]
            log(f"  ERROR posting {item['id']}: {exc}")
        state[item["id"]] = item
        save_state(state)

    # 2. Transcribe in parallel
    pending = [i for i in todo if i.get("step") == "draft" and not args.no_transcribe]
    if pending:
        log(f"transcribing {len(pending)} part(s) with {args.workers} worker(s)")
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for fut in as_completed([pool.submit(transcribe, i, args.model) for i in pending]):
                item, err = fut.result()
                if err:
                    item["error"] = err
                    log(f"  ERROR {item['id']}: {err}")
                else:
                    item.pop("error", None)
                    item["step"] = "transcribed"
                state[item["id"]] = item
                save_state(state)

    # 3. Mapped parts are approved (scheduled +24 h, filed); others stay drafts for review
    for item in todo:
        if item.get("step") != "transcribed":
            continue
        vtt = Path(item["mp3"]).with_suffix(".vtt")
        try:
            short = mapped_segment(item)
            draft_only = isinstance(short, dict) and short.get("draft")
            if isinstance(short, dict):
                short = short.get("name")
            segment = None if short else detect_segment(effective_show(item), vtt_text_before(vtt, NAME_WINDOW))
            if short and draft_only:
                # mapped, but only posted occasionally: name it, keep it a draft
                name_episode(key, item, expand_title(short), [])
                item["step"] = "review"
                log(f"  {item['episode_id']}: {short} (draft by default)")
            elif short and short.lower().startswith("840 bit"):
                # 840 bits are titled by character ("Fake Jerry"), which needs a listen/read
                name_episode(key, item, expand_title(short), ["840 bit"])
                item.update(step="needs_name", hint=f"{short}: needs the character name")
                log(f"  {item['episode_id']}: mapped to {short}, needs the character name")
            elif short:
                approve(key, item, short, [])                 # Marcus's map = approved
            elif segment:
                name_episode(key, item, segment, [])          # detected, not mapped → review
                if args.auto_publish:
                    publish_episode(key, item)
            else:
                if item.get("fill_in"):
                    name_episode(key, item, f"Part {item['part']:02d}", [])   # swap to fill-in tags
                item["step"] = "needs_name"
                log(f"  {item['episode_id']}: no known segment intro, needs a name")
        except Exception as exc:          # noqa: BLE001
            item["error"] = str(exc)[:500]
            log(f"  ERROR naming {item['id']}: {exc}")
        item.setdefault("processed", time.time())
        state[item["id"]] = item
        save_state(state)
    log(f"run finished: {len(todo)} part(s) handled")
    tidy()
    tidy_originals()


def tidy(dry_run: bool = False) -> None:
    """Dropbox housekeeping for the _Auto queue (rclone only ever adds files, never deletes).

    - The ad-free show file moves to The Ticket/<Show>/Ad Free/ once the VPS has dropped its copy
      (VPS keeps _Auto for 5 days; moving sooner would make rclone copy it right back).
    - A recording's leftover folder (unused parts + their transcripts) is deleted PART_KEEP_DAYS
      after its parts were processed. Approved segments were already moved to the show folder.
    """
    import shutil
    state = load_state()
    now = time.time()
    for info_path in sorted(QUEUE_ROOT.glob("*/*/breaks.json")):
        rec_dir = info_path.parent
        try:
            show, day = show_and_date(rec_dir.name)
        except ValueError:
            continue
        age_days = (now - day.replace(tzinfo=CENTRAL).timestamp()) / 86400
        joined = rec_dir / f"{rec_dir.name} (no ads).mp3"
        if joined.exists() and age_days > ADFREE_MOVE_AFTER_DAYS:
            dest_show = fill_in_for(show, day.strftime("%Y%m%d")) or show
            dest = LIBRARY_ROOT / dest_show / "Ad Free" / joined.name
            log(f"tidy: {'[dry-run] ' if dry_run else ''}move {joined.name} → {dest_show}/Ad Free/")
            if not dry_run:
                dest.parent.mkdir(parents=True, exist_ok=True)
                joined.replace(dest)
                chapters = rec_dir / "chapters.json"
                if chapters.exists():
                    chapters.replace(dest.with_name(f"{rec_dir.name} (no ads) chapters.json"))
        parts = [v for k, v in state.items() if k.startswith(f"{show}/{rec_dir.name}/")]
        processed = [v.get("processed") or v.get("published") for v in parts]
        all_done = parts and all(v.get("step") in DONE_STEPS for v in parts)
        last = max([t for t in processed if t] or [day.replace(tzinfo=CENTRAL).timestamp()])
        if all_done and not joined.exists() and (now - last) / 86400 > PART_KEEP_DAYS:
            log(f"tidy: {'[dry-run] ' if dry_run else ''}delete leftover parts in _Auto/{show}/{rec_dir.name}")
            if not dry_run:
                shutil.rmtree(rec_dir)


def tidy_originals(dry_run: bool = False) -> None:
    """Delete regular-show recordings WITH ads from ~/Dropbox/TheTicket after ORIGINAL_KEEP_DAYS.

    Matches the VPS (cleanup.py --days 14 --keep-special): only the scheduled shows are removed;
    specials (games, all-day coverage, ...) are kept.
    """
    root = QUEUE_ROOT.parent
    cutoff = (datetime.now(CENTRAL).date().toordinal() - ORIGINAL_KEEP_DAYS)
    pats = [re.compile(r"^(?P<show>.+) (?P<d>\d{8})\.(mp3|aac)$"),
            re.compile(r"^(?P<d>\d{4}-\d{2}-\d{2})_\d{4}_(?P<show>.+?)\.(cues\.jsonl|aac|mp3)$")]
    for f in sorted(root.iterdir()):
        if not f.is_file():
            continue
        for pat in pats:
            m = pat.match(f.name)
            if not m:
                continue
            show = m.group("show").replace("_", " ")
            d = datetime.strptime(m.group("d").replace("-", ""), "%Y%m%d").date()
            if show in REGULAR_SHOWS and d.toordinal() < cutoff:
                log(f"tidy: {'[dry-run] ' if dry_run else ''}delete original {f.name}")
                if not dry_run:
                    f.unlink()
            break


def cmd_tidy(args) -> None:
    tidy(args.dry_run)
    tidy_originals(args.dry_run)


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
    """Drafts awaiting a human: 'review' = auto-named, check it; 'needs_name' = no known intro."""
    for k, v in sorted(load_state().items(), key=lambda kv: kv[1].get("air", "")):
        if v.get("step") in ("review", "needs_name"):
            hint = v.get("hint", "")
            txt = Path(v["mp3"]).with_suffix(".txt")
            print(f"{v['step']:<10}\t{v['episode_id']}\t{v['air'][:16]}\t{int(v['length'] // 60)} min\t"
                  f"{v.get('title', '')}\t{txt}")


def find_by_episode(state: dict, ep_id: str) -> dict:
    for v in state.values():
        if str(v.get("episode_id")) == str(ep_id):
            return v
    sys.exit(f"episode {ep_id} is not in the segment worker state")


def cmd_name(args) -> None:
    state = load_state()
    item = find_by_episode(state, args.episode_id)
    extra = [t.strip() for t in (args.tags or "").split(",") if t.strip()]
    key = api_key()
    name_episode(key, item, args.segment, extra)
    if args.publish:
        publish_episode(key, item)
    save_state(state)


def cmd_approve(args) -> None:
    """Name with the usual pattern, schedule 24 h after air, move file + transcripts to the show folder."""
    state = load_state()
    item = find_by_episode(state, args.episode_id)
    extra = [t.strip() for t in (args.tags or "").split(",") if t.strip()]
    approve(api_key(), item, args.short_name, extra)
    save_state(state)


def cmd_publish(args) -> None:
    state = load_state()
    key = api_key()
    for ep in args.episode_ids:
        item = find_by_episode(state, ep)
        publish_episode(key, item)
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
    r.add_argument("--workers", type=int, default=3, help="parts transcribed in parallel (default 3)")
    r.add_argument("--auto-publish", action="store_true", help="publish auto-named parts (off: drafts for review)")
    s = sub.add_parser("status")
    s.add_argument("--since", default="20261215")
    sub.add_parser("pending")
    n = sub.add_parser("name")
    n.add_argument("episode_id")
    n.add_argument("segment", help='e.g. "Observation Deck" or "Monty Gets in a Wreck"')
    n.add_argument("--tags", help="extra comma-separated tags")
    n.add_argument("--publish", action="store_true", help="also publish at its air time")
    ap2 = sub.add_parser("approve", help="usual title, publish 24 h after air, file to show folder")
    ap2.add_argument("episode_id")
    ap2.add_argument("short_name", help='library name, e.g. "Odeck" or "Fake Jerry"')
    ap2.add_argument("--tags")
    pb = sub.add_parser("publish")
    pb.add_argument("episode_ids", nargs="+")
    td = sub.add_parser("tidy", help="move ad-free files to <Show>/Ad Free, delete old unused parts")
    td.add_argument("--dry-run", "-n", action="store_true")
    k = sub.add_parser("skip")
    k.add_argument("episode_id")
    args = ap.parse_args()
    {"run": cmd_run, "status": cmd_status, "pending": cmd_pending, "name": cmd_name, "approve": cmd_approve, "publish": cmd_publish, "skip": cmd_skip, "tidy": cmd_tidy}[args.command](args)


if __name__ == "__main__":
    main()
