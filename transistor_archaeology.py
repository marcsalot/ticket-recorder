#!/usr/bin/env python3
"""
transistor_archaeology.py
=========================
Loads the local episodes.json cache and retroactively applies all tag rules
to The Ticket Archive (Transistor show 497).  PATCHes only episodes that
need changes; sleeps 1.2 s between PATCH calls only.

Usage:
    python3 transistor_archaeology.py           # live run
    python3 transistor_archaeology.py --dry-run # preview only
"""
from __future__ import annotations
import json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path
from collections import defaultdict

# ── Config ─────────────────────────────────────────────────────────────────────
API_BASE    = "https://api.transistor.fm/v1"
SHOW_ID     = "497"
ENV_FILE    = Path("~/.segment_post_env").expanduser()
EPISODES_JSON = Path("~/Dropbox/Projects/ticket-archive/data/episodes.json").expanduser()
LOG_FILE    = Path("~/ticket-recorder/logs/archaeology.log").expanduser()
REPORT_FILE = Path("~/ticket-recorder/logs/archaeology_report.txt").expanduser()
RATE_SLEEP  = 1.2

DRY_RUN = "--dry-run" in sys.argv or "-n" in sys.argv

# ── Logging ────────────────────────────────────────────────────────────────────
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"{ts} {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")

# ── Credentials ────────────────────────────────────────────────────────────────
def load_api_key() -> str:
    if ENV_FILE.exists():
        for raw in ENV_FILE.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() == "TRANSISTOR_API_KEY":
                return v.strip().strip('"').strip("'")
    return os.environ.get("TRANSISTOR_API_KEY", "")

API_KEY = load_api_key()
if not API_KEY:
    sys.exit("TRANSISTOR_API_KEY not found in ~/.segment_post_env")

# ── API helpers ────────────────────────────────────────────────────────────────
def _request(method: str, url: str, data: bytes | None = None) -> dict:
    headers = {"x-api-key": API_KEY, "Content-Type": "application/x-www-form-urlencoded"}
    for attempt in range(6):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait = 20 * (attempt + 1)
                log(f"  Rate limited — waiting {wait}s …")
                time.sleep(wait)
                continue
            body = e.read().decode(errors="replace")[:300]
            raise RuntimeError(f"HTTP {e.code}: {body}") from e
        except OSError as e:
            wait = 10 * (attempt + 1)
            log(f"  Network error attempt {attempt+1}: {e} — retrying in {wait}s …")
            time.sleep(wait)
    raise RuntimeError("Max retries exceeded")

def t_patch(ep_id: str, fields: dict) -> dict:
    time.sleep(RATE_SLEEP)
    return _request("PATCH", f"{API_BASE}/episodes/{ep_id}",
                    data=urllib.parse.urlencode(fields).encode())

# ── Keyword helpers ────────────────────────────────────────────────────────────
def kw_lower_set(kw_str: str | None) -> set[str]:
    """Return a set of lowercased, stripped keyword strings."""
    if not kw_str:
        return set()
    return {k.strip().lower() for k in kw_str.split(",") if k.strip()}

def kw_list(kw_str: str | None) -> list[str]:
    """Return a list of stripped keywords (preserving original case)."""
    if not kw_str:
        return []
    return [k.strip() for k in kw_str.split(",") if k.strip()]

# ── Tag-rule engine ────────────────────────────────────────────────────────────
# Returns (tags_to_add: list[str], new_title: str | None, stats_buckets: list[str])
def compute_changes(title: str, existing_kw_str: str | None) -> tuple[list[str], str | None, list[str]]:
    t = title.lower()
    existing_lower = kw_lower_set(existing_kw_str)

    # candidates: lower → canonical-case  (last write wins, fine for our rules)
    candidates: dict[str, str] = {}
    stats: list[str] = []
    needs_840 = False
    new_title: str | None = None

    def add(tag: str, bucket: str) -> None:
        """Queue a candidate tag, noting the stats bucket."""
        nonlocal stats
        if tag.lower() not in existing_lower:
            candidates[tag.lower()] = tag
            if bucket not in stats:
                stats.append(bucket)

    # ── CHARACTER RULES (most add 840 bit) ─────────────────────────────────────
    char_matched = False

    def char(tag: str) -> None:
        nonlocal char_matched, needs_840
        add(tag, "character")
        char_matched = True
        needs_840 = True

    # fake jerry / fake jerry jones
    if "fake jerry" in t:
        char("fake jerry jones")

    # fake jason kidd
    if "fake jason kidd" in t:
        char("fake jason kidd")

    # fake stephen jones
    if "fake stephen jones" in t:
        char("fake stephen jones")

    # fake tiger / fake tiger woods
    if "fake tiger" in t:
        char("fake tiger")

    # fake followill / fake mark followill
    if "fake followill" in t or "fake mark followill" in t:
        char("fake followill")

    # fake schottenheimer / fake brian schottenheimer
    if "fake schottenheimer" in t or "fake brian schottenheimer" in t:
        char("fake brian schottenheimer")

    # fake mark cuban
    if "fake mark cuban" in t:
        char("fake mark cuban")

    # fake nick saban
    if "fake nick saban" in t:
        char("fake nick saban")

    # fake marv albert
    if "fake marv albert" in t:
        char("fake marv albert")

    # fake kim mulkey
    if "fake kim mulkey" in t:
        char("fake kim mulkey")

    # fake ken curry / brendan sorsby
    if "fake ken curry" in t or "brendan sorsby" in t:
        char("fake ken curry and brendan sorsby")

    # fake jay leno
    if "fake jay leno" in t:
        char("fake jay leno")

    # fake george o'shea
    if "fake george oshea" in t or "fake george o'shea" in t:
        char("fake george oshea")

    # fake dan campbell
    if "fake dan campbell" in t:
        char("fake dan campbell")

    # fake elmo
    if "fake elmo" in t:
        char("fake elmo")

    # fake cristy cooper
    if "fake cristy cooper" in t:
        char("fake cristy cooper")

    # fake caitlyn/caitlin clark
    if "fake caitlyn clark" in t or "fake caitlin clark" in t:
        char("fake caitlyn clark")

    # fake chan gailey / fake wade phillips / fake chan and wade
    if "fake chan gailey" in t or "fake wade phillips" in t or "fake chan and wade" in t:
        char("fake chan and wade")

    # fake charles manson
    if "fake charles manson" in t:
        char("fake charles manson")

    # fake carlie irsay
    if "fake carlie irsay" in t:
        char("fake carlie irsay")

    # fake al pacino
    if "fake al pacino" in t:
        char("fake al pacino")

    # fake bruce bochy
    if "fake bruce bochy" in t:
        char("fake bruce bochy")

    # fake nolan ryan
    if "fake nolan ryan" in t:
        char("fake nolan ryan")

    # fake nico harrison
    if "fake nico harrison" in t:
        char("fake nico harrison")

    # fake michael irvin
    if "fake michael irvin" in t:
        char("fake michael irvin")

    # fake mike mccarthy / fake mike mc
    if "fake mike mccarthy" in t or "fake mike mc" in t:
        char("fake mike mccarthy")

    # fake mack brown
    if "fake mack brown" in t:
        char("fake mack brown")

    # fake luka
    if "fake luka" in t:
        char("fake luka")

    # fake greg olsen
    if "fake greg olsen" in t:
        char("fake greg olsen")

    # fake dusty may
    if "fake dusty may" in t:
        char("fake dusty may")

    # fake elon musk
    if "fake elon musk" in t:
        char("fake elon musk")

    # fake hockey show
    if "fake hockey" in t:
        char("fake hockey show")

    # fake cooper flagg
    if "fake cooper flagg" in t:
        char("fake cooper flagg")

    # political ad / fake political (adds 840 bit)
    if "political ad" in t or "fake political" in t:
        char("fake political ads")

    # marge schwimdiddler (whole-word "marge")
    if "marge schwimdiddler" in t or re.search(r"\bmarge\b", t):
        char("marge schwimdiddler")

    # skinlonnen
    if "skinlonnen" in t:
        char("skinlonnen")

    # touchdown bros
    if "touchdown bros" in t:
        char("touchdown bros")

    # dirty doug out
    if "dirty doug out" in t:
        char("dirty doug out")

    # santa claus
    if "santa claus" in t:
        char("fake santa claus")

    # big tex
    if "big tex" in t:
        char("big tex")

    # microphone johnson
    if "microphone johnson" in t:
        char("microphone johnson")

    # dawson's creek
    if "dawson's creek" in t or "dawsons creek" in t:
        char("dawson's creek")

    # 7th heaven / seventh heaven
    if "7th heaven" in t or "seventh heaven" in t:
        char("7th heaven")

    # overqueefer
    if "overqueefer" in t:
        char("overqueefer")

    # veruca jones
    if "veruca jones" in t:
        char("veruca jones")

    # myrtle
    if "myrtle" in t:
        char("myrtle")

    # sgt buck maverick / buck maverick
    if "sgt buck maverick" in t or "buck maverick" in t:
        char("sgt buck maverick")

    # gordo goes wireless
    if "gordo goes wireless" in t:
        char("gordo goes wireless")

    # generic youth minister (whole-word "gym")
    if "generic youth minister" in t or re.search(r"\bgym\b", t):
        char("generic youth minister")

    # deep throat informant / deep throat
    if "deep throat" in t:
        char("deep throat informant")

    # norm & the goose
    if "norm & the goose" in t or "norm and the goose" in t:
        char("norm & the goose")

    # michael irvin school closings
    if "michael irvin school" in t:
        char("michael irvin school closings")

    # hints from heloise
    if "hints from heloise" in t:
        char("hints from heloise")

    # the crazy prospector (also standalone)
    if "crazy prospector" in t:
        char("the crazy prospector")

    # clarence the maintenance man (whole-word "clarence")
    if "clarence the maintenance" in t or re.search(r"\bclarence\b", t):
        char("clarence the maintenance man")

    # koko the gorilla
    if "koko the gorilla" in t:
        char("koko the gorilla")

    # slapshot brothers
    if "slapshot brothers" in t:
        char("slapshot brothers")

    # infrastructure man
    if "infrastructure man" in t:
        char("infrastructure man")

    # gas cap louie
    if "gas cap louie" in t:
        char("gas cap louie")

    # zippy the clown
    if "zippy the clown" in t:
        char("zippy the clown")

    # big jim jack
    if "big jim jack" in t:
        char("big jim jack")

    # ribby paultz (standalone "ribby")
    if "ribby paultz" in t or re.search(r"\bribby\b", t):
        char("ribby paultz")

    # shorty defazio
    if "shorty defazio" in t:
        char("shorty defazio")

    # ticket mouse
    if "ticket mouse" in t:
        char("ticket mouse")

    # randy cody
    if "randy cody" in t:
        char("randy cody")

    # guy sportts
    if "guy sportts" in t:
        char("guy sportts")

    # greg rosengarden
    if "greg rosengarden" in t:
        char("greg rosengarden")

    # johnny pants
    if "johnny pants" in t:
        char("johnny pants")

    # mushmouth
    if "mushmouth" in t:
        char("mushmouth")

    # willy tubbs
    if "willy tubbs" in t:
        char("willy tubbs")

    # steve in the attic
    if "steve in the attic" in t:
        char("steve in the attic")

    # elmer wayne
    if "elmer wayne" in t:
        char("elmer wayne")

    # chris chris
    if "chris chris" in t:
        char("chris chris")

    # carlton maxwell
    if "carlton maxwell" in t:
        char("carlton maxwell")

    # jesse the usher
    if "jesse the usher" in t:
        char("jesse the usher")

    # nit brake / nit break
    if "nit brake" in t or "nit break" in t:
        char("nit brake")

    # friday frivolity
    if "friday frivolity" in t:
        char("friday frivolity")

    # ── NO 840 BIT CHARACTER RULES ──────────────────────────────────────────────

    # gordo's corner (NO 840 bit)
    if "gordos corner" in t or "gordo's corner" in t:
        add("gordos corner", "character")

    # sam gannon (NO 840 bit)
    if "sam gannon" in t:
        add("sam gannon", "character")

    # fun time for the disabled (NO 840 bit)
    if "fun time for the disabled" in t:
        add("fun time for the disabled", "character")

    # standalone "fake" catch-all → 840 bit only
    if "fake" in t:
        needs_840 = True

    # apply 840 bit if any character rule needs it
    if needs_840:
        add("840 bit", "840bit")

    # ── SEGMENT RULES (no 840 bit) ──────────────────────────────────────────────

    def seg(tag: str) -> None:
        add(tag, "segment")

    if "wtds" in t:
        seg("wtds")

    if "odeck" in t or "o-deck" in t or "observation deck" in t:
        seg("observation deck")

    if "ebrake" in t or "e-brake" in t:
        seg("ebrake")

    if "birdhouse" in t or "the bird house" in t:
        seg("birdhouse")

    if "afternoon jub" in t:
        seg("Afternoon Jub")

    if "rent free" in t:
        seg("Rent Free")

    if "ham radio" in t:
        seg("ham radio")

    if "snake pit" in t:
        seg("snake pit")

    if re.search(r"\bfriday fun\b", t):
        seg("friday fun")

    if "bobs world" in t or "bob's world" in t:
        seg("bobs world")

    if "am i the jerk" in t:
        seg("am i the jerk")

    if "you're an ass if" in t or "ass if" in t:
        seg("you're an ass if")

    if "boy music" in t:
        seg("boy music")

    if "the ramp" in t:
        seg("the ramp")

    if "daveland" in t:
        seg("daveland")

    if "hardline helpline" in t:
        seg("hardline helpline")

    if "audio depot" in t:
        seg("audio depot")

    if "show & tell" in t or "show and tell" in t:
        seg("show & tell")

    if "sweet spot cinema" in t:
        seg("sweet spot cinema")

    if "craig's book club" in t or "craigs book club" in t:
        seg("craig's book club")

    if "darndest" in t or "people say" in t:
        seg("people say the darndest things")

    if "musical musers" in t:
        seg("musical musers")

    if "dog talk" in t:
        seg("dog talk")

    if "road trip talk" in t:
        seg("road trip talk")

    if "ticketstock" in t:
        seg("ticketstock")

    if "white elephant" in t:
        seg("white elephant")

    if "hamdom drops" in t:
        seg("hamdom drops")

    if "summer camp talk" in t:
        seg("summer camp talk")

    if "campound" in t:
        seg("campound")

    if "soaking wednesday" in t:
        seg("soaking wednesday")

    if "training camp" in t:
        seg("training camp")

    if "junior xmas" in t:
        seg("junior xmas stories")

    if "trifecta" in t:
        seg("trifecta")
        add("Donovan Lewis", "segment")

    if "the rant revival" in t or "c.u.n.t." in t or "cunt" in t:
        seg("c.u.n.t.")
        add("Gordon Keith", "segment")

    if "concert calendar" in t:
        seg("concert calendar")

    if "muse in the news" in t:
        seg("muse in the news")

    if "scattershooting" in t:
        seg("scattershooting")

    if "e-news" in t or "enews" in t:
        seg("e-news")

    if "fun with country music" in t:
        seg("fun with country music")

    # grapefest — also fix title
    if "grapefest" in t or "grape fest" in t:
        seg("grapefest")
        # Fix title: replace "Grape Fest" (any case) with "Grapefest"
        fixed = re.sub(r"[Gg]rape [Ff]est", "Grapefest", title)
        if fixed != title:
            new_title = fixed
            if "title_fix" not in stats:
                stats.append("title_fix")

    if "eye on" in t:
        seg("eye on")

    if "craig goes to" in t:
        seg("craig goes to")

    # ── YEAR RULE ──────────────────────────────────────────────────────────────
    years_found: set[str] = set()

    # M.D.YYYY or MM.DD.YYYY
    for m in re.finditer(r"\b\d{1,2}\.\d{1,2}\.(\d{4})\b", title):
        y = m.group(1)
        if 1990 <= int(y) <= 2030:
            years_found.add(y)

    # YYYYMMDD (8-digit block where leading 4 are a valid year)
    for m in re.finditer(r"\b(\d{8})\b", title):
        y = m.group(1)[:4]
        if 1990 <= int(y) <= 2030:
            years_found.add(y)

    # Standalone 4-digit year
    for m in re.finditer(r"\b(\d{4})\b", title):
        y = m.group(1)
        if 1990 <= int(y) <= 2030:
            years_found.add(y)

    for y in sorted(years_found):
        add(y, "year")

    # ── PERSONALITY RULES (check existing show tags) ───────────────────────────
    if "the musers" in existing_lower or "musers" in existing_lower:
        for p in ["Gordon Keith", "George Dunham", "Craig Miller"]:
            add(p, "personality")

    if "the hardline" in existing_lower or "hardline" in existing_lower:
        for p in ["Corby Davidson", "Bob Sturm", "Dave Lane"]:
            add(p, "personality")

    if "the invasion" in existing_lower or "invasion" in existing_lower:
        for p in ["Donovan Lewis", "Matt McClearin"]:
            add(p, "personality")

    if "the sweet spot" in existing_lower or "sweet spot" in existing_lower:
        add("Sean Bass", "personality")

    if "bad radio" in existing_lower or "bad" in existing_lower:
        for p in ["Bob Sturm", "Dan McDowell", "Donovan Lewis"]:
            add(p, "personality")

    # ── Build final tag list ────────────────────────────────────────────────────
    # Only return tags not already present (candidates dict holds only new ones)
    new_tags = list(candidates.values())
    return new_tags, new_title, stats

# ── Main ───────────────────────────────────────────────────────────────────────
def main() -> None:
    log(f"{'[DRY-RUN] ' if DRY_RUN else ''}Loading episodes from {EPISODES_JSON} …")

    if not EPISODES_JSON.exists():
        sys.exit(f"Episodes JSON not found: {EPISODES_JSON}")

    with open(EPISODES_JSON) as f:
        episodes: list[dict] = json.load(f)

    log(f"Loaded {len(episodes)} episodes.")

    # Stats
    total         = len(episodes)
    checked       = 0
    updated       = 0
    skipped       = 0
    errors        = 0
    cat_counts: dict[str, int] = defaultdict(int)

    # Dry-run preview: show first 5 that would change
    if DRY_RUN:
        shown = 0
        for ep in episodes:
            ep_id  = ep["id"]
            attrs  = ep.get("attributes", {})
            title  = attrs.get("title", "")
            kw_str = attrs.get("keywords", "") or ""
            new_tags, new_title, stat_buckets = compute_changes(title, kw_str)
            if new_tags or new_title:
                log(f"  [DRY] [{ep_id}] {title!r}")
                log(f"         + tags: {new_tags}")
                if new_title:
                    log(f"         title fix → {new_title!r}")
                shown += 1
                if shown >= 5:
                    break
        need_update = sum(
            1 for ep in episodes
            if compute_changes(ep["attributes"].get("title",""),
                               ep["attributes"].get("keywords","") or "")[0]
            or compute_changes(ep["attributes"].get("title",""),
                               ep["attributes"].get("keywords","") or "")[1]
        )
        log(f"[DRY-RUN] Would update {need_update} / {total} episodes.")
        return

    # Live run
    for i, ep in enumerate(episodes, 1):
        ep_id  = ep["id"]
        attrs  = ep.get("attributes", {})
        title  = attrs.get("title", "")
        kw_str = attrs.get("keywords", "") or ""

        checked += 1

        try:
            new_tags, new_title, stat_buckets = compute_changes(title, kw_str)
        except Exception as e:
            log(f"ERROR computing changes for [{ep_id}] {title!r}: {e}")
            errors += 1
            continue

        if not new_tags and not new_title:
            skipped += 1
            if i % 500 == 0:
                log(f"Progress: {i}/{total} checked, {updated} updated, {skipped} skipped …")
            continue

        # Build updated keyword string
        orig_list = kw_list(kw_str)
        full_kw   = orig_list + new_tags
        kw_out    = ", ".join(full_kw)

        fields: dict[str, str] = {"episode[keywords]": kw_out}
        if new_title:
            fields["episode[title]"] = new_title

        try:
            t_patch(ep_id, fields)
            added_str = ", ".join(new_tags)
            title_note = f" | title→{new_title!r}" if new_title else ""
            log(f"[{ep_id}] {title} → added: {added_str}{title_note}")
            updated += 1
            for b in stat_buckets:
                cat_counts[b] += 1
        except Exception as e:
            log(f"ERROR patching [{ep_id}] {title!r}: {e}")
            errors += 1

        if i % 100 == 0:
            log(f"Progress: {i}/{total} checked, {updated} updated, {errors} errors …")

    # ── Summary ────────────────────────────────────────────────────────────────
    summary_lines = [
        "=" * 60,
        "ARCHAEOLOGY COMPLETE",
        "=" * 60,
        f"Episodes checked : {checked}",
        f"Episodes updated : {updated}",
        f"Episodes skipped : {skipped}",
        f"Errors           : {errors}",
        "",
        "Updates by category:",
    ]
    for cat, cnt in sorted(cat_counts.items()):
        summary_lines.append(f"  {cat:20s}: {cnt}")
    summary_lines.append("=" * 60)

    summary = "\n".join(summary_lines)
    log(summary)

    REPORT_FILE.write_text(summary + "\n")
    log(f"Report written to {REPORT_FILE}")


if __name__ == "__main__":
    main()
