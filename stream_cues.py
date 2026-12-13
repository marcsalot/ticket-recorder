#!/usr/bin/env python3
"""
stream_cues.py — capture ad-break cue points from the KTCK (Triton/StreamTheWorld) stream.

Triton serves a "sideband" session: audio at  https://<host>/KTCKAMAAC_SC?sbmid=<uuid>
and a Server-Sent-Events feed of cue points at https://<host>/KTCKAMAAC_SBM?sbmid=<uuid>.
Cue events include:
  • BREAKBEGIN / BREAKEND  (ad_type break/endbreak) with cue_time_start = epoch ms (station clock)
  • "Advertisement" cues for digitally inserted ads (e.g. the pre-roll on connect) with a duration
Every event's "timestamp" is the position (ms) in *that session's* audio, so audio recorded from
the same sbmid lines up exactly with its cues. A new connection starts with ~64 s of buffered audio.

Gotchas learned the hard way (WIP 2026-12-13):
  • Only ONE cue listener per sbmid — a second/reconnected listener gets HTTP 409 Conflict until
    Triton drops the old one, and every cue in between is lost. So the sidecar keeps a single
    listener open with NO read timeout (the feed sends nothing between breaks).
  • Triton may replace a break with its own digital ads for some clients: those sessions get
    "Advertisement" cues and a BREAKEND but no BREAKBEGIN. A session pulled by urllib got this;
    an ffmpeg-pulled session at the same moment got the normal BREAKBEGIN, so the logger pulls
    its audio with ffmpeg like the recorder does.

Two uses:
  1. Library — recorder.py records the _SC URL with ffmpeg and runs SidecarCapture, which writes
     <recording>.cues.jsonl next to the .aac (header line, cue lines, end line).
  2. Standalone logger — `python3 stream_cues.py --outdir ~/recordings/cues` keeps its own session
     open and appends every cue to cues/YYYY-MM-DD.jsonl (runs as the ticket-cues systemd service).
     Only BREAKBEGIN/BREAKEND (absolute times) are meaningful for other recordings.

Stdlib only (runs on the VPS without extra packages).
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import threading
import time
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

MOUNT = "KTCKAMAAC"
PLAYER_API = f"https://playerservices.streamtheworld.com/api/livestream?version=1.9&mount={MOUNT}&lang=en"
TIMEZONE = ZoneInfo("America/Chicago")
LOGGER_READ_TIMEOUT = 3600   # logger only: no cue for an hour → assume a dead feed, new session

log = logging.getLogger("stream_cues")


# ── Session helpers ───────────────────────────────────────────────────────────

def resolve_host(timeout: float = 10) -> str:
    """Ask Triton's player services for a live server for the mount."""
    xml = urllib.request.urlopen(PLAYER_API, timeout=timeout).read().decode("utf-8", "replace")
    m = re.search(r"<ip>([^<]+)</ip>", xml)
    if not m:
        raise RuntimeError("no server in Triton livestream config")
    return m.group(1).strip()


def new_session(host: str | None = None) -> dict:
    """Return {'sbmid','host','audio_url','cues_url'} for a fresh sideband session."""
    host = host or resolve_host()
    sbmid = str(uuid.uuid4())
    return {
        "sbmid": sbmid,
        "host": host,
        "audio_url": f"https://{host}/{MOUNT}_SC?sbmid={sbmid}",
        "cues_url": f"https://{host}/{MOUNT}_SBM?sbmid={sbmid}",
    }


def _flatten(ev: dict) -> dict:
    params = dict(ev.get("parameters") or {})
    params.pop("ad_vast", None)          # huge VAST XML — not needed
    return {"type": ev.get("type"), "name": ev.get("name"), "ts_ms": ev.get("timestamp"), **params}


def iter_events(cues_url: str, stop: threading.Event, timeout: float | None = None):
    """Yield flattened cue events from the SSE feed until stop is set or the connection ends.

    timeout=None blocks indefinitely between cues (the feed is silent between breaks).
    The connection is always closed on exit so Triton frees the sbmid's single listener slot.
    """
    resp = urllib.request.urlopen(cues_url, timeout=timeout)
    try:
        buf: list[str] = []
        while not stop.is_set():
            raw = resp.readline()
            if not raw:
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                buf.append(line[5:])
            elif not line.strip() and buf:
                try:
                    ev = json.loads("\n".join(buf))
                except ValueError:
                    ev = None
                buf = []
                if isinstance(ev, dict):
                    yield _flatten(ev)
    finally:
        try:
            resp.close()
        except Exception:                 # noqa: BLE001
            pass


def describe(ev: dict) -> str:
    title = ev.get("cue_title") or ev.get("name")
    at = ev.get("cue_time_start")
    when = ""
    if at and at not in ("0", 0):
        when = datetime.fromtimestamp(int(at) / 1000, TIMEZONE).strftime(" @%H:%M:%S")
    return f"{title}{when} ts={ev.get('ts_ms')}"


# ── Sidecar capture (used by recorder.py) ─────────────────────────────────────

class SidecarCapture:
    """Writes <recording>.cues.jsonl for one ffmpeg recording of session['audio_url'].

    Never raises into the caller: all errors are logged and retried until stop().
    If session is None only the header/end lines are written (plain-stream fallback) so the
    recording's wall-clock start is still known for mapping the standalone logger's cues.
    """

    def __init__(self, path: Path, session: dict | None, meta: dict | None = None):
        self.path = path
        self.session = session
        self.meta = meta or {}
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._seen: set[str] = set()
        self._thread: threading.Thread | None = None

    def _write(self, rec: dict) -> None:
        with self._lock:
            with self.path.open("a") as f:
                f.write(json.dumps(rec) + "\n")

    def start(self) -> None:
        hdr = {"event": "start", "wall": time.time(), **self.meta}
        if self.session:
            hdr.update(sbmid=self.session["sbmid"], host=self.session["host"])
        else:
            hdr["plain_stream"] = True
        self._write(hdr)
        if self.session:
            self._thread = threading.Thread(target=self._run, daemon=True, name="cue-sidecar")
            self._thread.start()

    def _run(self) -> None:
        time.sleep(2)                     # let ffmpeg open the audio session first
        while not self._stop.is_set():
            try:
                # One long-lived listener, no read timeout: reconnecting to the same sbmid gets
                # 409 Conflict while Triton still holds the old connection, losing cues.
                for ev in iter_events(self.session["cues_url"], self._stop, timeout=None):
                    key = ev.get("cue_id") or json.dumps(ev, sort_keys=True)
                    if key in self._seen:
                        continue          # SSE reconnects replay recent cues
                    self._seen.add(key)
                    self._write({"recv": time.time(), **ev})
                    log.info("cue: %s", describe(ev))
            except Exception as exc:     # noqa: BLE001 — must never break recording
                if self._stop.is_set():
                    break
                log.info("cue feed dropped (%s) — reconnecting", exc)
                self._write({"event": "feed_error", "wall": time.time(), "error": str(exc)})
            self._stop.wait(5)

    def stop(self) -> None:
        self._stop.set()
        try:
            self._write({"event": "end", "wall": time.time()})
        except OSError as exc:
            log.warning("could not finish cue sidecar %s: %s", self.path.name, exc)


# ── Standalone logger service ─────────────────────────────────────────────────

def run_logger(outdir: Path) -> None:
    outdir.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    while True:
        stop = threading.Event()
        audio = None
        try:
            sess = new_session()
            # Pull the audio with ffmpeg (like recorder.py) and discard it: the cue feed only runs
            # while audio is being consumed, and an ffmpeg client gets the real BREAKBEGIN instead
            # of Triton's digital-ad replacement.
            audio = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", sess["audio_url"],
                 "-c", "copy", "-f", "adts", "-y", "/dev/null"],
                stdin=subprocess.DEVNULL, start_new_session=True)
            log.info("session %s on %s", sess["sbmid"], sess["host"])

            def watch() -> None:          # audio died → end this session
                audio.wait()
                stop.set()

            threading.Thread(target=watch, daemon=True).start()
            time.sleep(2)
            for ev in iter_events(sess["cues_url"], stop, timeout=LOGGER_READ_TIMEOUT):
                if ev.get("cue_title") not in ("BREAKBEGIN", "BREAKEND"):
                    continue              # this session's own inserted ads aren't in any recording
                key = ev.get("cue_id") or json.dumps(ev, sort_keys=True)
                if key in seen:
                    continue
                seen.add(key)
                if len(seen) > 5000:
                    seen.clear()
                at = int(ev.get("cue_time_start") or 0) / 1000 or time.time()
                at_dt = datetime.fromtimestamp(at, TIMEZONE)
                rec = {"recv": time.time(), "at": at_dt.isoformat(), "sbmid": sess["sbmid"], **ev}
                with (outdir / f"{at_dt:%Y-%m-%d}.jsonl").open("a") as f:
                    f.write(json.dumps(rec) + "\n")
                log.info("%s", describe(ev))
            log.info("cue feed ended — reconnecting")
        except Exception as exc:          # noqa: BLE001
            log.warning("logger error: %s — reconnecting in 15s", exc)
        finally:
            stop.set()
            if audio is not None and audio.poll() is None:
                audio.terminate()
                try:
                    audio.wait(10)
                except Exception:          # noqa: BLE001
                    audio.kill()
        time.sleep(15)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--outdir", type=Path, default=Path.home() / "recordings" / "cues",
                    help="where daily YYYY-MM-DD.jsonl cue logs go")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run_logger(args.outdir)


if __name__ == "__main__":
    main()
