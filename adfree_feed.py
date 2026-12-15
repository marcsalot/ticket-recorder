#!/usr/bin/env python3
"""
adfree_feed.py — keep the ad-free Transistor show (ID 243, feeds.transistor.fm/the-ticket-vault) filled.

Commands
  setup-show            one-time: rename show 243 and set its description (drafts are left alone)
  post                  post each recent recording: the ad-free version from ad_breaks.py when its
                        confidence is >= --threshold, otherwise the ORIGINAL recording with ads.
                        A with-ads episode is upgraded in place (audio/title/notes swapped) once its
                        cut is fixed (e.g. ad_breaks.py join ... --break 32:46) and scores high enough.
  talking-hard          import new Talking Hard episodes from the remote gist feed (links expire, so
                        the feed is re-fetched every run); backs each MP3 up to Dropbox.
  status                show what's been posted / held
  prune                 free VPS disk: delete part files of recordings already posted ad-free, and
                        whole _Auto/<Show>/<recording> folders older than --keep-days (default 5).
                        Also runs at the end of every `post`. Dropbox keeps its synced copies.

Safety: loads all existing titles in the show first (no duplicates), paces API calls (Transistor allows
10 requests / 10 s), and records progress per item in adfree_state.json so an interrupted or
rate-limited run resumes where it stopped. Uploads at most --max episodes per run.

Runs on the VPS (stdlib + ffmpeg/ffprobe + rclone). Cron:
  20,50 * * * *  flock -n /tmp/adfree.lock python3 adfree_feed.py post
  10 */2 * * *   flock -n /tmp/adfree.lock python3 adfree_feed.py talking-hard
"""

from __future__ import annotations

import argparse
import email.utils
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ad_breaks  # noqa: E402  (find_sidecar, load_sidecar, outdir_for, parse_name, fmt, duration)

SHOW_ID = "243"
SHOW_TITLE = "The Ticket (Ad-Free)"
SHOW_DESCRIPTION = ("Recordings of The Ticket (KTCK Sports Radio 96.7/1310) with the commercial breaks "
                    "removed automatically, plus Talking Hard. When a show's breaks can't be found "
                    "reliably, the full recording is posted with ads and marked \"(with ads)\".")
API = "https://api.transistor.fm/v1"
RECORDINGS = Path.home() / "recordings"
STATE_FILE = HERE / "adfree_state.json"
TZ = ZoneInfo("America/Chicago")
UTC = timezone.utc
THRESHOLD = 0.8
CUT_GRACE_HOURS = 3        # no ad_breaks output after this long → post the original with ads
AUTO_KEEP_DAYS = 5         # _Auto folders older than this are deleted from the VPS

TALKING_HARD_FEED = ("https://gist.githubusercontent.com/ws9775/02766b47a858a02b78e49adc5ca2ad65"
                     "/raw/feed_remote_925.xml")
TALKING_HARD_DROPBOX = "dropbox:The Ticket/Talking Hard"


def log(msg: str) -> None:
    print(f"{datetime.now(TZ):%Y-%m-%d %H:%M:%S}  {msg}", flush=True)


# ── Transistor client (rate limited) ──────────────────────────────────────────

def api_key() -> str:
    if os.environ.get("TRANSISTOR_API_KEY"):
        return os.environ["TRANSISTOR_API_KEY"]
    for env in (Path.home() / ".transistor_env", Path.home() / ".segment_post_env"):
        if env.exists():
            for line in env.read_text().splitlines():
                k, _, v = line.strip().removeprefix("export ").partition("=")
                if k.strip() == "TRANSISTOR_API_KEY":
                    return v.strip().strip('"').strip("'")
    sys.exit("TRANSISTOR_API_KEY not found (env, ~/.transistor_env or ~/.segment_post_env)")


class Transistor:
    MIN_INTERVAL = 1.1     # ≤ 10 requests / 10 s

    def __init__(self, key: str):
        self.key = key
        self._last = 0.0

    def _req(self, method: str, path: str, params: dict | None = None, fields: dict | None = None):
        url = API + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
        data = urllib.parse.urlencode(fields).encode() if fields is not None else None
        for attempt in range(6):
            wait = self.MIN_INTERVAL - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
            req = urllib.request.Request(url, data=data, method=method, headers={
                "x-api-key": self.key, "Content-Type": "application/x-www-form-urlencoded"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    return json.loads(r.read() or b"{}")
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    log("  rate limited — waiting 11s")
                    time.sleep(11)
                    continue
                raise RuntimeError(f"Transistor {method} {path}: HTTP {e.code} "
                                   f"{e.read().decode(errors='replace')[:300]}") from e
            except OSError as e:
                if attempt < 5:
                    time.sleep(5)
                    continue
                raise
        raise RuntimeError(f"Transistor {method} {path}: too many retries")

    def get(self, path, **params):
        return self._req("GET", path, params=params)

    def post(self, path, fields):
        return self._req("POST", path, fields=fields)

    def patch(self, path, fields):
        return self._req("PATCH", path, fields=fields)

    def titles(self) -> dict[str, str]:
        """All episode titles in the show (trimmed) → episode id."""
        out, page = {}, 1
        while True:
            d = self.get("/episodes", **{"show_id": SHOW_ID, "pagination[per]": 100,
                                         "pagination[page]": page, "fields[episode][]": "title"})
            for e in d.get("data", []):
                out[(e["attributes"].get("title") or "").strip()] = e["id"]
            if page >= d.get("meta", {}).get("totalPages", 1):
                return out
            page += 1

    def upload(self, path: Path) -> str:
        """Upload an audio file; returns the audio_url to attach to an episode."""
        a = self.get("/episodes/authorize_upload", filename=path.name)["data"]["attributes"]
        size = path.stat().st_size
        log(f"  uploading {path.name} ({size / 1_048_576:.0f} MB)")
        with path.open("rb") as fh:            # streamed — the VPS has ~1 GB of RAM
            req = urllib.request.Request(a["upload_url"], data=fh, method="PUT",
                                         headers={"Content-Type": "audio/mpeg",
                                                  "Content-Length": str(size)})
            with urllib.request.urlopen(req, timeout=1800) as r:
                if r.status not in (200, 204):
                    raise RuntimeError(f"S3 upload failed: HTTP {r.status}")
        return a["audio_url"]


# ── State ─────────────────────────────────────────────────────────────────────

def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"items": {}}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


def set_published(t: Transistor, episode_id: str, pub_dt: datetime) -> None:
    """Publish at the original air time. Transistor reads published_at as UTC."""
    t.patch(f"/episodes/{episode_id}/publish",
            {"episode[status]": "published",
             "episode[published_at]": pub_dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")})


def publish_episode(t: Transistor, state: dict, key: str, item: dict, src: Path,
                    title: str, description: str, pub_dt: datetime) -> None:
    """Resumable upload → create → publish for one state item."""
    if item.get("step") not in ("created", "published"):
        if not item.get("audio_url") or item.get("audio_name") != src.name:
            item.update(audio_url=t.upload(src), audio_name=src.name, step="uploaded")
            save_state(state)
        ep = t.post("/episodes", {"episode[show_id]": SHOW_ID, "episode[title]": title,
                                  "episode[audio_url]": item["audio_url"],
                                  "episode[description]": description})
        item.update(episode_id=ep["data"]["id"], title=title, step="created")
        save_state(state)
        log(f"  created episode {item['episode_id']}")
    if item.get("step") == "created":
        set_published(t, item["episode_id"], pub_dt)
        item.update(step="published", published_at=pub_dt.isoformat(), posted=time.time())
        save_state(state)
        log(f"  ✓ published '{title}' ({pub_dt:%Y-%m-%d %H:%M} CT)")


def date_title(name: str, d: datetime) -> str:
    return f"{name} - {d.month}.{d.day}.{d.year}"


# ── setup-show ────────────────────────────────────────────────────────────────

def cmd_setup_show(t: Transistor, args) -> None:
    t.patch(f"/shows/{SHOW_ID}", {"show[title]": SHOW_TITLE, "show[description]": SHOW_DESCRIPTION})
    a = t.get(f"/shows/{SHOW_ID}")["data"]["attributes"]
    log(f"show {SHOW_ID}: '{a['title']}'  feed {a.get('feed_url')}")


# ── post (ad-free recordings) ─────────────────────────────────────────────────

def decide(rec: Path) -> dict | None:
    """What to post for a recording right now: {'mode', 'file', 'info'}, or None to wait."""
    out = ad_breaks.outdir_for(rec, SimpleNamespace(outdir=None))
    bj, nb = out / "breaks.json", out / "no_breaks"
    info: dict = {}
    if bj.exists():
        info = json.loads(bj.read_text())
        joined = out / (info.get("joined") or f"{rec.stem} (no ads){rec.suffix}")
        if info.get("confidence", 0) >= THRESHOLD and joined.exists():
            return {"mode": "ad_free", "file": joined, "info": info, "chapters": out / "chapters.json"}
        return {"mode": "with_ads", "file": rec, "info": info}
    if nb.exists():
        try:
            info = json.loads(nb.read_text())
        except ValueError:
            info = {"confidence": 0.0, "reasons": ["no ad breaks found"]}
        return {"mode": "with_ads", "file": rec, "info": info}
    if time.time() - rec.stat().st_mtime > CUT_GRACE_HOURS * 3600:
        return {"mode": "with_ads", "file": rec,
                "info": {"confidence": 0.0, "reasons": ["ad-break cut never ran"]}}
    return None                                    # ad_breaks batch hasn't processed it yet


def air_time(rec: Path, info: dict) -> datetime:
    sidecar = ad_breaks.find_sidecar(rec)
    header = ad_breaks.load_sidecar(sidecar)[0] if sidecar else None
    if header:
        dt = datetime.fromtimestamp(header["wall"], TZ)
    else:
        _, date = ad_breaks.parse_name(rec)
        dt = datetime.strptime(date, "%Y-%m-%d").replace(hour=12, tzinfo=TZ)
    return dt.replace(second=0, microsecond=0)


def describe_recording(d: dict) -> str:
    info = d["info"]
    if d["mode"] == "ad_free":
        parts = [f"<p>Commercial breaks removed automatically ({info.get('n_breaks', '?')} breaks, "
                 f"{ad_breaks.fmt(info.get('ads_removed', 0))} removed).</p>"]
        try:
            ch = json.loads(d["chapters"].read_text())["chapters"]
            parts.append("<p>" + "<br>".join(
                f"{ad_breaks.fmt(c['startTime'])} {html.escape(c['title'])}" for c in ch) + "</p>")
        except (OSError, ValueError, KeyError):
            pass
        return "".join(parts)
    why = "; ".join(info.get("reasons") or []) or "low confidence"
    return (f"<p>Full recording with commercials. The ad breaks couldn't be removed reliably "
            f"(confidence {info.get('confidence', 0):.2f}: {html.escape(why)}).</p>")


def cmd_post(t: Transistor, args) -> None:
    state = load_state()
    items = state["items"]
    existing = t.titles()
    cutoff = time.time() - args.days * 86400
    uploads = 0
    for rec in sorted(RECORDINGS.glob("*.mp3"), key=lambda p: p.stat().st_mtime):
        show, date = ad_breaks.parse_name(rec)
        if not show or not re.match(r".* \d{8}$", rec.stem) or rec.stat().st_mtime < cutoff:
            continue
        if not ad_breaks.find_sidecar(rec):
            continue                               # recorded before cue capture existed
        key = f"rec:{rec.stem}"
        d = decide(rec)
        if d is None:
            log(f"{rec.name}: waiting for ad_breaks")
            continue
        dt = datetime.strptime(date, "%Y-%m-%d")
        title = date_title(show, dt) + ("" if d["mode"] == "ad_free" else " (with ads)")
        item = items.get(key)
        if item is None:
            if title in existing or date_title(show, dt) in existing \
                    or date_title(show, dt) + " (with ads)" in existing:
                log(f"{rec.name}: '{title}' already in the show (not ours) — skipping")
                items[key] = {"step": "external", "title": title}
                save_state(state)
                continue
            item = items[key] = {"mode": d["mode"], "step": "new"}
        if item.get("step") == "external":
            continue
        upgrade = item.get("step") == "published" and item.get("mode") == "with_ads" \
            and d["mode"] == "ad_free"
        if item.get("step") == "published" and not upgrade:
            continue
        if uploads >= args.max:
            log(f"{rec.name}: deferred (max {args.max} uploads per run)")
            continue
        conf = d["info"].get("confidence", 0)
        log(f"{rec.name}: {'UPGRADE to ad-free' if upgrade else d['mode']} (confidence {conf:.2f})")
        if args.dry_run:
            continue
        uploads += 1
        desc = describe_recording(d)
        if upgrade:
            audio = t.upload(d["file"])
            t.patch(f"/episodes/{item['episode_id']}",
                    {"episode[audio_url]": audio, "episode[title]": title,
                     "episode[description]": desc})
            item.update(mode="ad_free", title=title, audio_url=audio, audio_name=d["file"].name,
                        upgraded=time.time())
            save_state(state)
            log(f"  ✓ upgraded episode {item['episode_id']} → '{title}'")
            continue
        item["mode"] = d["mode"]
        publish_episode(t, state, key, item, d["file"], title, desc, air_time(rec, d["info"]))
        existing[title] = item.get("episode_id", "")
    cmd_prune(t, args)


# ── prune (VPS disk) ──────────────────────────────────────────────────────────

def cmd_prune(t, args) -> None:
    """Delete part files once posted ad-free; delete whole _Auto folders past AUTO_KEEP_DAYS."""
    import shutil
    auto = RECORDINGS / "_Auto"
    if not auto.is_dir():
        return
    keep_days = getattr(args, "keep_days", AUTO_KEEP_DAYS)
    # parts go once posted ad-free AND at least an hour ago, so the */15 rclone sync has copied
    # them to Dropbox first
    posted = {k[4:] for k, v in load_state()["items"].items()
              if k.startswith("rec:") and v.get("step") == "published" and v.get("mode") == "ad_free"
              and time.time() - max(v.get("posted", 0), v.get("upgraded", 0)) > 3600}
    freed, cutoff = 0, time.time() - keep_days * 86400
    for d in auto.glob("*/*"):
        if not d.is_dir():
            continue
        marker = d / "breaks.json" if (d / "breaks.json").exists() else d
        if marker.stat().st_mtime < cutoff:
            size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
            if not getattr(args, "dry_run", False):
                shutil.rmtree(d)
            freed += size
            log(f"prune: removed {d.relative_to(auto)} ({size / 1_048_576:.0f} MB, > {keep_days} days)")
        elif d.name in posted:
            for f in d.glob(f"{d.name} part *"):
                freed += f.stat().st_size
                if not getattr(args, "dry_run", False):
                    f.unlink()
    if freed:
        log(f"prune: freed {freed / 1_048_576:.0f} MB")


# ── talking-hard (remote gist feed) ───────────────────────────────────────────

def fetch_feed(url: str) -> list[dict]:
    raw = urllib.request.urlopen(urllib.request.Request(url, headers={"Cache-Control": "no-cache"}),
                                 timeout=60).read()
    items = []
    for it in ET.fromstring(raw).findall("./channel/item"):
        enc = it.find("enclosure")
        items.append({"title": (it.findtext("title") or "").strip(), "guid": it.findtext("guid"),
                      "pubDate": it.findtext("pubDate"),
                      "url": enc.get("url") if enc is not None else None,
                      "length": int(enc.get("length") or 0) if enc is not None else 0})
    return items


def download(url: str, dst: Path) -> None:
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=120) as r, dst.open("wb") as f:
                expected = int(r.headers.get("Content-Length") or 0)
                while chunk := r.read(1 << 20):
                    f.write(chunk)
            got = dst.stat().st_size
            if expected and got != expected:
                raise OSError(f"short download {got}/{expected} bytes")
            if ad_breaks.duration(dst) < 60:
                raise OSError("downloaded file isn't valid audio")
            return
        except (OSError, ValueError) as e:
            log(f"  download attempt {attempt + 1} failed: {e}")
            time.sleep(10)
    raise RuntimeError("download failed")


def cmd_talking_hard(t: Transistor, args) -> None:
    state = load_state()
    items = state["items"]
    feed = [i for i in fetch_feed(args.feed) if re.search(r"TalkingHARD_\d{4}-\d{2}-\d{2}", i["title"])]
    log(f"feed: {len(feed)} Talking Hard episodes")
    existing = t.titles()
    uploads = 0
    for i in sorted(feed, key=lambda x: x["title"]):           # oldest first → feed order
        d = datetime.strptime(re.search(r"(\d{4}-\d{2}-\d{2})", i["title"]).group(1), "%Y-%m-%d")
        title = date_title("Talking Hard", d)
        key = f"th:{i['guid']}"
        item = items.get(key)
        if item and item.get("step") in ("published", "external"):
            continue
        if item is None and title in existing:
            items[key] = {"step": "external", "title": title}
            save_state(state)
            log(f"{title}: already in the show — skipping")
            continue
        if uploads >= args.max:
            log(f"{title}: deferred (max {args.max} uploads per run)")
            continue
        pub = datetime.fromtimestamp(email.utils.parsedate_to_datetime(i["pubDate"]).timestamp(), TZ)
        log(f"{title}: importing (aired {pub:%Y-%m-%d %H:%M} CT)")
        if args.dry_run:
            continue
        item = items.setdefault(key, {"step": "new", "source_title": i["title"]})
        uploads += 1
        fname = re.search(r"(TalkingHARD_[\d-]+\.mp3)", i["title"]).group(1)
        with tempfile.TemporaryDirectory(dir=Path.home()) as tmpd:
            mp3 = Path(tmpd) / fname
            if not (item.get("audio_url") and item.get("audio_name") == fname):
                download(i["url"], mp3)
                note = Path(tmpd) / f"{title}.txt"
                note.write_text(f"{title}\nAired: {pub:%Y-%m-%d %H:%M} CT\nSource: {i['title']}\n")
                for f in (mp3, note):                       # Dropbox backup (show folder)
                    subprocess.run(["rclone", "copy", str(f), TALKING_HARD_DROPBOX], check=False)
            desc = (f"<p>Talking Hard with Gordon Keith, {pub:%A %B %-d, %Y}.</p>")
            publish_episode(t, state, key, item, mp3, title, desc, pub.replace(second=0))


def cmd_fix_dates(t: Transistor, args) -> None:
    """Re-apply published_at (as UTC) for everything we've published."""
    for k, v in load_state()["items"].items():
        if v.get("step") == "published" and v.get("published_at"):
            dt = datetime.fromisoformat(v["published_at"])
            set_published(t, v["episode_id"], dt)
            log(f"  {v['title']}: published_at {dt:%Y-%m-%d %H:%M %Z}")


def cmd_status(t: Transistor | None, args) -> None:
    for k, v in sorted(load_state()["items"].items(), key=lambda kv: kv[1].get("published_at", "")):
        print(f"{v.get('step', ''):10} {v.get('mode', ''):9} {v.get('episode_id', ''):>9}  "
              f"{v.get('title', k)}")


def main() -> None:
    global THRESHOLD
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["setup-show", "post", "talking-hard", "status", "fix-dates",
                                        "prune"])
    ap.add_argument("--keep-days", type=float, default=AUTO_KEEP_DAYS,
                    help="prune: delete _Auto folders older than this")
    ap.add_argument("--days", type=float, default=3, help="post: recordings this recent")
    ap.add_argument("--max", type=int, default=3, help="max uploads per run")
    ap.add_argument("--threshold", type=float, default=THRESHOLD,
                    help="post: minimum confidence for the ad-free version (else original with ads)")
    ap.add_argument("--feed", default=TALKING_HARD_FEED)
    ap.add_argument("--dry-run", "-n", action="store_true")
    args = ap.parse_args()
    THRESHOLD = args.threshold
    if args.command == "status":
        return cmd_status(None, args)
    if args.command == "prune":
        return cmd_prune(None, args)
    t = Transistor(api_key())
    {"setup-show": cmd_setup_show, "post": cmd_post, "talking-hard": cmd_talking_hard,
     "fix-dates": cmd_fix_dates}[args.command](t, args)


if __name__ == "__main__":
    main()
