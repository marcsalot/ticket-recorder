#!/usr/bin/env python3
"""
ticket_transcribe.py — Transcribe a Ticket segment, summarize it, extract tags,
                        and patch the corresponding Transistor episode.

Usage:
    python3 ticket_transcribe.py <path/to/file.mp3>
    python3 ticket_transcribe.py <path/to/file.mp3> --episode-id 3761116
    python3 ticket_transcribe.py <path/to/file.mp3> --dry-run
    python3 ticket_transcribe.py <path/to/file.mp3> --model small   # faster, less accurate
    python3 ticket_transcribe.py <path/to/file.mp3> --no-transistor  # local only

Requires:
    pip install faster-whisper anthropic

Optional (for Transistor patching):
    TRANSISTOR_API_KEY in ~/.segment_post_env

Optional (for Claude summarization):
    ANTHROPIC_API_KEY in ~/.segment_post_env
"""
from __future__ import annotations
import argparse, json, os, re, sys, time, urllib.parse, urllib.request
from pathlib import Path
from typing import Optional

# ── Load credentials ─────────────────────────────────────────────────────────

ENV_FILE = Path("~/.segment_post_env").expanduser()
for line in ENV_FILE.read_text().splitlines():
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, _, v = line.partition("=")
    if k.strip() not in os.environ:
        os.environ[k.strip()] = v.strip().strip('"').strip("'")

TRANSISTOR_KEY = os.environ.get("TRANSISTOR_API_KEY", "")
ANTHROPIC_KEY  = os.environ.get("ANTHROPIC_API_KEY", "")
TRANSISTOR_SHOW = "497"
TRANSISTOR_BASE = "https://api.transistor.fm/v1"


# ── Transistor helpers ────────────────────────────────────────────────────────

def t_req(method: str, path: str, data: Optional[bytes] = None) -> dict:
    headers = {"x-api-key": TRANSISTOR_KEY, "Content-Type": "application/x-www-form-urlencoded"}
    for attempt in range(4):
        r = urllib.request.Request(TRANSISTOR_BASE + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(r, timeout=60) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(12 * (attempt + 1))
                continue
            raise
    raise RuntimeError("Transistor: max retries")


def find_transistor_episode(mp3_path: Path) -> Optional[dict]:
    """Search Transistor for an episode matching the filename stem."""
    stem = mp3_path.stem.lower()
    # Try to match by title keywords from the filename
    keywords = re.sub(r'[_\-]', ' ', stem).strip()
    page = 1
    while True:
        time.sleep(1.2)
        resp = t_req("GET", f"/episodes?show_id={TRANSISTOR_SHOW}&pagination[page]={page}&pagination[per]=50")
        for ep in resp.get("data", []):
            title = ep["attributes"].get("title", "").lower()
            if any(kw in title for kw in keywords.split() if len(kw) > 3):
                return ep
        if page >= resp.get("meta", {}).get("totalPages", 1):
            break
        page += 1
    return None


# ── Transcription ─────────────────────────────────────────────────────────────

def transcribe(mp3_path: Path, model_size: str = "medium") -> tuple[str, list[dict]]:
    """Return (plain_text, segments) where each segment has start/end/text."""
    print(f"  Loading Whisper model '{model_size}'…", flush=True)
    from faster_whisper import WhisperModel
    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    print("  Transcribing…", flush=True)
    t0 = time.time()
    segs, info = model.transcribe(str(mp3_path), beam_size=5, language="en")
    segments = []
    text_parts = []
    for s in segs:
        segments.append({"start": round(s.start, 1), "end": round(s.end, 1), "text": s.text.strip()})
        text_parts.append(s.text.strip())
    elapsed = time.time() - t0
    plain = " ".join(text_parts)
    print(f"  Done in {elapsed:.0f}s — {len(segments)} segments, {len(plain.split())} words", flush=True)
    return plain, segments


def save_transcript(mp3_path: Path, segments: list[dict]) -> Path:
    out = mp3_path.with_suffix(".txt")
    lines = [f"[{s['start']}s] {s['text']}" for s in segments]
    out.write_text("\n".join(lines))
    print(f"  Transcript saved: {out.name}", flush=True)
    return out


# ── Summarization ─────────────────────────────────────────────────────────────

# System prompt is built dynamically using the confirmed taxonomy
def build_system_prompt(confirmed_tags: set[str]) -> str:
    tag_list = ", ".join(sorted(confirmed_tags))
    return f"""You are summarizing audio segments from The Ticket (KTCK 1310 AM / 96.7 FM), 
a Dallas sports radio station known for personality-driven talk radio.

Hosts: Gordon Keith, George Dunham, Craig Miller (The Musers); Bob Sturm, Corby Davidson, Dave Lane (The Hardline); Donovan Lewis, Matt McClearin (The Invasion); Sean Bass (The Sweet Spot).

IMPORTANT: When you identify tags, prefer the CHARACTER VERSION over the real person.
For example: if Jerry Jones is discussed in a bit voice, use "fake jerry jones", not "jerry jones".
If you hear "Marge", that's "marge schwimdiddler". If you hear "Norm and the Goose", that's "norm & the goose".

CONFIRMED TAG TAXONOMY (use exact spelling from this list):
{tag_list}

Your job: produce a JSON response with:
1. description: 1-2 sentences for the podcast episode page — what happens, who's involved, notable moments
2. confirmed_tags: tags from the CONFIRMED TAXONOMY that apply to this transcript (exact spelling required)
3. new_suggestions: topics NOT in the confirmed list worth noting — these will NOT be auto-applied,
   just logged for review. Keep these to truly notable Ticket-relevant content only.
   Do NOT suggest generic topics like "golf", "weather", or "local news".

Output (JSON only, no markdown):
{{
  "description": "...",
  "confirmed_tags": ["tag1", "tag2"],
  "new_suggestions": ["notable-ticket-relevant-thing"]
}}"""

def summarize_with_claude(transcript: str, existing_tags: list[str]) -> tuple[str, list[str], list[str]]:
    """Return (description, confirmed_tags_to_apply, new_suggestions).
    Only confirmed_tags_to_apply gets patched to Transistor.
    new_suggestions are logged only."""
    if not ANTHROPIC_KEY:
        print("  No ANTHROPIC_API_KEY — using extractive summary", flush=True)
        sentences = re.split(r'(?<=[.!?])\s+', transcript)
        desc = " ".join(sentences[:3])[:300]
        return desc, [], []

    try:
        import anthropic
        client = anthropic.Anthropic(api_key=ANTHROPIC_KEY)
        words = transcript.split()
        if len(words) > 8000:
            transcript = " ".join(words[:8000]) + "… [truncated]"
        msg = client.messages.create(
            model="claude-haiku-4-5",
            max_tokens=600,
            system=build_system_prompt(CONFIRMED_TAGS),
            messages=[{
                "role": "user",
                "content": f"Existing tags: {', '.join(existing_tags)}\n\nTranscript:\n{transcript}"
            }]
        )
        raw = msg.content[0].text.strip()
        raw = re.sub(r'^```json\s*|\s*```$', '', raw, flags=re.S).strip()
        data = json.loads(raw)
        desc = data.get("description", "")
        existing_lower = {x.lower() for x in existing_tags}
        # Only apply tags that are in the confirmed taxonomy AND not already on the episode
        confirmed = [
            t for t in data.get("confirmed_tags", [])
            if t.lower() not in existing_lower and t.lower() in {c.lower() for c in CONFIRMED_TAGS}
        ]
        suggestions = data.get("new_suggestions", [])
        print(f"  Claude summary: {desc[:80]}…", flush=True)
        if confirmed:
            print(f"  Confirmed tags to apply: {confirmed}", flush=True)
        if suggestions:
            print(f"  Suggestions (not applied): {suggestions}", flush=True)
        return desc, confirmed, suggestions
    except Exception as e:
        print(f"  Claude error ({e}) — using extractive", flush=True)
        sentences = re.split(r'(?<=[.!?])\s+', transcript)
        return " ".join(sentences[:3])[:300], [], []


# ── Confirmed tag taxonomy (derived from segment_post.py rules) ───────────────
# These are the ONLY tags Claude is allowed to auto-apply.
# Everything else is a suggestion only (shown but not patched).

CONFIRMED_TAGS: set[str] = {
    # Show tags
    "The Musers", "Musers", "The Hardline", "Hardline", "The Invasion", "Invasion",
    "The Sweet Spot", "Sweet Spot", "Work in Progress", "BaD Radio", "BaD", "The Rant", "Rant",
    # Personalities
    "Gordon Keith", "George Dunham", "Craig Miller", "Corby Davidson", "Bob Sturm",
    "Dave Lane", "Donovan Lewis", "Matt McClearin", "Sean Bass", "Mino", "Monty", "DJ",
    "Mike Rhyner", "Greg Williams", "Dan McDowell",
    # Segments
    "observation deck", "ebrake", "nit brake", "wtds", "snake pit", "hardline helpline",
    "trifecta", "Afternoon Jub", "Rent Free", "birdhouse", "am i the jerk", "boy music",
    "ham radio", "friday fun", "friday frivolity", "gordo goes wireless", "the ramp",
    "bobs world", "daveland", "the list", "show & tell", "wip around", "stumpin",
    "soaking wednesday", "dog talk", "road trip talk", "audio depot", "sweet spot cinema",
    "musical musers", "deep throat informant", "craig's book club", "community quick hits",
    "the rant revival", "c.u.n.t.", "fun time for the disabled", "sam gannon", "gordos corner",
    "fun with country music", "grapefest", "eye on", "craig goes to", "e-news",
    "concert calendar", "muse in the news", "scattershooting", "people say the darndest things",
    "frank caliendo", "you're an ass if",
    # Characters (840-bit)
    "840 bit", "marge schwimdiddler", "ribby paultz", "generic youth minister",
    "norm & the goose", "skinlonnen", "touchdown bros", "dirty doug out",
    "deep throat informant", "the crazy prospector", "gordo goes wireless",
    "clarence the maintenance man", "hints from heloise", "michael irvin school closings",
    "slapshot brothers", "koko the gorilla", "infrastructure man", "gas cap louie",
    "big jim jack", "zippy the clown", "steve in the attic", "willy tubbs",
    "mushmouth", "johnny pants", "greg rosengarden", "guy sportts",
    "randy cody", "ticket mouse", "shorty defazio", "elmer wayne",
    "jesse the usher", "carlton maxwell", "chris chris", "friday funnies",
    "microphone johnson", "myrtle", "sgt buck maverick", "fake santa claus",
    "veruca jones", "dawson's creek", "7th heaven", "overqueefer", "big tex",
    # Fake characters
    "fake jerry jones", "fake jason kidd", "fake followill", "fake brian schottenheimer",
    "fake stephen jones", "fake tiger", "fake nolan ryan", "fake nico harrison",
    "fake michael irvin", "fake mike mccarthy", "fake political ads", "fake mack brown",
    "fake luka", "fake greg olsen", "fake dusty may", "fake elon musk",
    "fake hockey show", "fake cooper flagg", "fake bruce bochy", "fake mark cuban",
    "fake nick saban", "fake marv albert", "fake kim mulkey",
    "fake ken curry and brendan sorsby", "fake jay leno", "fake george oshea",
    "fake dan campbell", "fake elmo", "fake cristy cooper", "fake caitlyn clark",
    "fake chan and wade", "fake charles manson", "fake carlie irsay", "fake al pacino",
    # Events
    "campound", "white elephant", "ticketstock", "super bowl", "training camp",
    # Other confirmed
    "Vault", "KTCK", "The Ticket",
}

# Transcript text → confirmed tag mappings
# Maps what someone SAYS in audio to the right character/segment tag
TRANSCRIPT_MAPPINGS: list[tuple[list[str], str]] = [
    # Character mentions in speech → character tags
    (["fake jerry", r"\bjerry jones\b.*fake", r"fake.*jerry jones"], "fake jerry jones"),
    (["fake jason kidd", r"fake.*kidd"], "fake jason kidd"),
    ([r"marge schwimdiddler", r"\bmarge\b"], "marge schwimdiddler"),
    (["touchdown bros", "touchdown brothers"], "touchdown bros"),
    (["fake tiger woods", "fake tiger"], "fake tiger"),
    (["fake stephen jones"], "fake stephen jones"),
    (["fake luka", r"fake.*doncic"], "fake luka"),
    (["fake elon", "fake elon musk"], "fake elon musk"),
    (["fake mike mccarthy", "fake mccarthy"], "fake mike mccarthy"),
    (["gordos corner", "gordo's corner"], "gordos corner"),
    # Segment mentions in speech
    ([r"what.s the deal saturday", r"\bwtds\b"], "wtds"),
    ([r"community quick hits", r"\bcqh\b"], "community quick hits"),
    (["observation deck", r"\bodeck\b"], "observation deck"),
    ([r"e.?brake", r"e.brake of the week"], "ebrake"),
    (["hardline helpline", "help line"], "hardline helpline"),
    (["bobs world", "bob's world"], "bobs world"),
    (["fun with country music"], "fun with country music"),
    ([r"muse in the news"], "muse in the news"),
    (["concert calendar"], "concert calendar"),
    (["nit brake", "nit break"], "nit brake"),
]


# ── Auto-tag from transcript ──────────────────────────────────────────────────

def extract_tags_from_transcript(transcript: str, existing_tags: list[str]) -> list[str]:
    """Match transcript text against confirmed tag mappings."""
    t = transcript.lower()
    existing_lower = {x.lower() for x in existing_tags}
    new_tags = []
    for keywords, tag in TRANSCRIPT_MAPPINGS:
        if tag.lower() in existing_lower:
            continue
        if any(re.search(kw, t) for kw in keywords):
            new_tags.append(tag)
    return new_tags


# ── Transistor patcher ────────────────────────────────────────────────────────

def patch_transistor(ep_id: str, description: str, new_tags: list[str],
                     existing_tags: list[str], dry_run: bool) -> None:
    merged_tags = list(existing_tags) + [t for t in new_tags if t.lower() not in {x.lower() for x in existing_tags}]
    fields: dict = {}
    if new_tags:
        fields["episode[keywords]"] = ", ".join(merged_tags)
    if description:
        fields["episode[description]"] = description
    if not fields:
        print("  Nothing to patch.", flush=True)
        return
    if dry_run:
        print(f"  [DRY-RUN] Would PATCH episode {ep_id}:")
        for k, v in fields.items():
            print(f"    {k}: {str(v)[:100]}")
        return
    time.sleep(1.2)
    t_req("PATCH", f"/episodes/{ep_id}", urllib.parse.urlencode(fields).encode())
    print(f"  ✓ Patched episode {ep_id} — {len(new_tags)} new tags, description updated", flush=True)


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description="Transcribe, summarize and tag a Ticket MP3.")
    ap.add_argument("mp3", type=Path, help="Path to the MP3 file")
    ap.add_argument("--episode-id", help="Transistor episode ID (skips auto-discovery)")
    ap.add_argument("--model", default="medium", choices=["tiny", "base", "small", "medium", "large-v3"],
                    help="Whisper model size (default: medium)")
    ap.add_argument("--dry-run", "-n", action="store_true", help="Don't write anything")
    ap.add_argument("--no-transistor", action="store_true", help="Skip Transistor patching")
    ap.add_argument("--no-summary", action="store_true", help="Skip Claude summarization")
    args = ap.parse_args()

    mp3 = args.mp3.expanduser().resolve()
    if not mp3.exists():
        sys.exit(f"File not found: {mp3}")

    print(f"\n── Transcribing: {mp3.name} ──", flush=True)

    # 1. Transcribe
    plain, segments = transcribe(mp3, args.model)

    # 2. Save transcript
    if not args.dry_run:
        save_transcript(mp3, segments)

    # 3. Find Transistor episode
    ep = None
    existing_tags: list[str] = []
    if not args.no_transistor and TRANSISTOR_KEY:
        if args.episode_id:
            time.sleep(1.2)
            resp = t_req("GET", f"/episodes/{args.episode_id}")
            ep = resp.get("data")
        else:
            print("  Searching Transistor for matching episode…", flush=True)
            ep = find_transistor_episode(mp3)
        if ep:
            kw = ep["attributes"].get("keywords") or ""
            existing_tags = [t.strip() for t in kw.split(",") if t.strip()]
            print(f"  Found: {ep['attributes']['title']} (ID {ep['id']})", flush=True)
        else:
            print("  No matching Transistor episode found — use --episode-id to specify", flush=True)

    # 4. Extract tags from transcript
    transcript_tags = extract_tags_from_transcript(plain, existing_tags)
    if transcript_tags:
        print(f"  Tags from transcript: {transcript_tags}", flush=True)

    # 5. Summarize
    description, llm_confirmed, llm_suggestions = "", [], []
    if not args.no_summary:
        description, llm_confirmed, llm_suggestions = summarize_with_claude(plain, existing_tags + transcript_tags)

    all_new_tags = list(dict.fromkeys(transcript_tags + llm_confirmed))  # dedup; suggestions NOT included

    # 6. Patch Transistor
    if ep and not args.no_transistor:
        patch_transistor(ep["id"], description, all_new_tags, existing_tags, args.dry_run)
    elif all_new_tags or description:
        print(f"\n── Summary ──")
        if description:
            print(f"  Description: {description}")
        if all_new_tags:
            print(f"  New tags: {all_new_tags}")
        if args.no_transistor:
            print("  (--no-transistor: not patched)")
        elif not TRANSISTOR_KEY:
            print("  (no TRANSISTOR_API_KEY: not patched)")

    print("\n── Done ──\n", flush=True)


if __name__ == "__main__":
    main()
