#!/usr/bin/env python3
"""
Comprehensive tag backfill for items 1-14 from the Nov 28 task list.
Runs against local episodes.json (fast) then patches Transistor via API.
"""
import json, os, re, urllib.parse, urllib.request, time
from pathlib import Path
from typing import Optional

env_file = Path("~/.segment_post_env").expanduser()
for line in env_file.read_text().splitlines():
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, _, v = line.partition("=")
    if k.strip() not in os.environ:
        os.environ[k.strip()] = v.strip().strip('"').strip("'")

API_KEY = os.environ["TRANSISTOR_API_KEY"]
BASE = "https://api.transistor.fm/v1"

def req(method, url, data=None):
    headers = {"x-api-key": API_KEY, "Content-Type": "application/x-www-form-urlencoded"}
    for attempt in range(4):
        r = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(r, timeout=60) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(12 * (attempt + 1))
                continue
            raise
    raise RuntimeError("Max retries exceeded")

# Load episodes from local file
ep_file = Path.home() / "Dropbox/Projects/ticket-archive/data/episodes.json"
if not ep_file.exists():
    ep_file = Path.home() / "ticket-archive/data/episodes.json"
if not ep_file.exists():
    ep_file = Path("/var/www/ticket-archive/data/episodes.json")
episodes = json.loads(ep_file.read_text())
print(f"Loaded {len(episodes)} episodes")

# ── Tag rules: (keywords_in_title, tags_to_add) ──────────────────────────────
# keywords are matched case-insensitively against episode title
RULES = [
    # Characters (item 11)
    (["touchdown bros"],            ["touchdown bros", "840 bit"]),
    (["skinlonnen"],                ["skinlonnen", "840 bit"]),
    (["santa claus"],               ["fake santa claus", "840 bit"]),
    (["fake tiger"],                ["fake tiger", "840 bit"]),
    (["fake stephen jones"],        ["fake stephen jones", "840 bit"]),
    (["political ad", "fake political"], ["fake political ads", "840 bit"]),
    (["fake nico harrison"],        ["fake nico harrison", "840 bit"]),
    (["fake michael irvin"],        ["fake michael irvin", "840 bit"]),
    (["fake mark cuban"],           ["fake mark cuban", "840 bit"]),
    (["fake mike mccarthy", "fake mike mc"], ["fake mike mccarthy", "840 bit"]),
    (["fake nick saban"],           ["fake nick saban", "840 bit"]),
    (["fake marv albert"],          ["fake marv albert", "840 bit"]),
    (["fake mack brown"],           ["fake mack brown", "840 bit"]),
    (["fake luka"],                 ["fake luka", "840 bit"]),
    (["fake kim mulkey"],           ["fake kim mulkey", "840 bit"]),
    (["fake ken curry", "brendan sorsby"], ["fake ken curry and brendan sorsby", "840 bit"]),
    (["fake jason kidd"],           ["fake jason kidd", "840 bit"]),
    (["fake jay leno"],             ["fake jay leno", "840 bit"]),
    (["fake hockey"],               ["fake hockey show", "840 bit"]),
    (["fake greg olsen"],           ["fake greg olsen", "840 bit"]),
    (["fake george oshea", "fake george o'shea"], ["fake george oshea", "840 bit"]),
    (["fake dusty may"],            ["fake dusty may", "840 bit"]),
    (["fake dan campbell"],         ["fake dan campbell", "840 bit"]),
    (["fake elon musk"],            ["fake elon musk", "840 bit"]),
    (["fake elmo"],                 ["fake elmo", "840 bit"]),
    (["fake cristy cooper"],        ["fake cristy cooper", "840 bit"]),
    (["fake caitlyn clark", "fake caitlin clark"], ["fake caitlyn clark", "840 bit"]),
    (["fake chan gailey", "fake wade phillips", "fake chan and wade"], ["fake chan and wade", "840 bit"]),
    (["fake charles manson"],       ["fake charles manson", "840 bit"]),
    (["fake carlie irsay"],         ["fake carlie irsay", "840 bit"]),
    (["fake bruce bochy"],          ["fake bruce bochy", "840 bit"]),
    (["fake al pacino"],            ["fake al pacino", "840 bit"]),
    (["dirty doug out"],            ["dirty doug out", "840 bit"]),
    (["big tex"],                   ["big tex", "840 bit"]),
    # Segments / other
    (["fun with country music"],    ["fun with country music"]),
    (["eye on"],                    ["eye on"]),
    (["craig goes to"],             ["craig goes to"]),
    (["dawson's creek", "dawsons creek"], ["dawson's creek", "840 bit"]),
    (["7th heaven", "seventh heaven"], ["7th heaven", "840 bit"]),
    (["overqueefer"],               ["overqueefer", "840 bit"]),
    (["microphone johnson"],        ["microphone johnson", "840 bit"]),
    (["gordos corner", "gordo's corner"], ["gordos corner"]),
    (["you're an ass if", "you are an ass if", "ass if"], ["you're an ass if"]),
    # C.U.N.T. (item 1)
    (["c.u.n.t.", "cunt"],          ["c.u.n.t."]),
]

# Item 12: "Marge" in title but no marge schwimdiddler tag
# Item 13: GYM files → generic youth minister
# Handled separately below

updated = skipped = 0
grape_fest_ids = []

for ep in episodes:
    title = ep["attributes"].get("title") or ""
    title_lower = title.lower()
    kw = ep["attributes"].get("keywords") or ""
    tags = [t.strip() for t in kw.split(",") if t.strip()]
    tags_lower = {t.lower() for t in tags}
    new_tags = list(tags)
    new_title = title

    # Grape Fest title fix (item 7)
    if "grape fest" in title_lower and "grapefest" not in title_lower:
        new_title = re.sub(r"grape fest", "Grapefest", title, flags=re.IGNORECASE)
        grape_fest_ids.append(ep["id"])

    # Grape Fest tag
    if ("grape fest" in title_lower or "grapefest" in title_lower) and "grapefest" not in tags_lower:
        new_tags.append("grapefest")

    # Main rules
    for keywords, tags_to_add in RULES:
        if any(kw_check in title_lower for kw_check in keywords):
            for t in tags_to_add:
                if t.lower() not in tags_lower and t not in new_tags:
                    new_tags.append(t)

    # Item 12: Marge → marge schwimdiddler
    if re.search(r'\bmarge\b', title_lower) and "marge schwimdiddler" not in tags_lower:
        for t in ["marge schwimdiddler", "840 bit"]:
            if t.lower() not in tags_lower and t not in new_tags:
                new_tags.append(t)

    # Item 13: GYM → generic youth minister
    if re.search(r'\bgym\b', title_lower) or "generic youth minister" in title_lower:
        for t in ["generic youth minister", "840 bit"]:
            if t.lower() not in tags_lower and t not in new_tags:
                new_tags.append(t)

    # Check if anything changed
    new_kw = ", ".join(new_tags)
    title_changed = new_title != title
    tags_changed = set(t.lower() for t in new_tags) != tags_lower

    if not title_changed and not tags_changed:
        skipped += 1
        continue

    # Patch
    fields: dict = {"episode[keywords]": new_kw}
    if title_changed:
        fields["episode[title]"] = new_title
    time.sleep(1.2)
    req("PATCH", f"{BASE}/episodes/{ep['id']}",
        urllib.parse.urlencode(fields).encode())
    updated += 1
    if updated % 50 == 0:
        print(f"  ...{updated} updated")

print(f"\nDone — {updated} updated, {skipped} unchanged")
if grape_fest_ids:
    print(f"Grape Fest title fixes: {len(grape_fest_ids)} episodes")
