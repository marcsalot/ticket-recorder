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
import argparse, json, os, re, subprocess, sys, time, urllib.parse, urllib.request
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

# VPS transcript hosting
VPS_USER            = "ticket"
VPS_HOST            = "68.183.143.199"
VPS_SSH_KEY         = os.path.expanduser("~/.ssh/themarc-digitalocean")
VPS_TRANSCRIPTS_DIR = "/var/www/transcripts"
TRANSCRIPT_URL_BASE = "https://theticketarchive.net/transcripts"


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
    """Search Transistor for an episode matching the filename stem and date."""
    stem = mp3_path.stem  # e.g. "Odeck 20261130"
    stem_lower = stem.lower()

    # Extract YYYYMMDD date from filename if present (e.g. "Odeck 20261130" → "2026-11-30")
    date_match = re.search(r'(\d{4})(\d{2})(\d{2})', stem)
    required_date: Optional[str] = None  # "YYYY-MM-DD" prefix to match against published_at
    if date_match:
        required_date = f"{date_match.group(1)}-{date_match.group(2)}-{date_match.group(3)}"

    # Build keyword list from filename words, excluding the date digits
    keywords_raw = re.sub(r'\d{8}', '', stem_lower)  # strip the date
    keywords = [kw for kw in re.sub(r'[_\-]', ' ', keywords_raw).split() if len(kw) > 3]

    # Also resolve filename aliases used by segment_post (odeck → observation deck).
    # Phrase aliases (values containing spaces) are kept as single search terms so they
    # match as exact substrings in episode titles rather than splitting into loose words
    # (e.g. "da news" stays intact so it won't accidentally match "send news").
    ALIASES = {"odeck": "observation deck", "ebrake": "e-brake", "gym": "generic youth minister",
               "pwf": "picks with friends", "mitn": "muse in the news", "danews": "da news"}
    expanded = set(keywords)
    # Also check the full normalized stem (catches short compound names like "da news"
    # whose individual words are filtered out by the len > 3 guard above).
    full_stem = re.sub(r'[^a-z0-9]', '', keywords_raw)
    for kw in list(expanded) + ([full_stem] if full_stem and full_stem not in expanded else []):
        if kw in ALIASES:
            alias = ALIASES[kw]
            # Preserve phrases as single terms; split single-word expansions normally
            expanded.update([alias] if ' ' in alias else alias.split())
    keywords = list(expanded)

    best: Optional[dict] = None
    page = 1
    while True:
        time.sleep(1.2)
        resp = t_req("GET", f"/episodes?show_id={TRANSISTOR_SHOW}&pagination[page]={page}&pagination[per]=50")
        for ep in resp.get("data", []):
            title = ep["attributes"].get("title", "").lower()
            pub = ep["attributes"].get("published_at", "")  # "2026-11-30T..."
            # Must match at least one keyword (normalize hyphens for matching)
            title_norm = title.replace("-", "")
            if not any(kw in title_norm for kw in keywords):
                continue
            # If we have a required date, prefer date-matching episodes
            if required_date:
                if pub.startswith(required_date):
                    return ep  # exact date + keyword match — return immediately
                # Keep as fallback only if no date match found yet
                if best is None:
                    best = ep
            else:
                return ep  # no date constraint — first keyword match wins
        if page >= resp.get("meta", {}).get("totalPages", 1):
            break
        page += 1
    if best:
        print(f"  Warning: no date-exact match found; falling back to '{best['attributes']['title']}'", flush=True)
    return best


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

IMPORTANT: When you identify tags, prefer the CHARACTER VERSION over the real person.
For example: if Jerry Jones is discussed in a bit voice, use "fake jerry jones", not "jerry jones".
If you hear "Marge", that's "marge schwimdiddler". If you hear "Norm and the Goose", that's "norm & the goose".

CONFIRMED TAG TAXONOMY (use exact spelling from this list):
{tag_list}

Your job: produce a JSON response with:
1. description: A comma-separated list of the specific stories and topics covered.
   NEVER name the segment, the show, or the hosts at the top — do not start with "The crew discusses",
   "Gordon and Craig cover", "The Observation Deck", or anything like that.
   Jump straight into the content. Be specific — name the actual thing, not the category.
   Use "and" before the final item. Light sarcasm when it fits.
   Target style (this is a real Observation Deck description, use it as your model):
     "Japanese anti-diarrhea underwear called Omapon designed for year-end parties, George’s legendary story about being hand-fed a chili dog by Jerry Jones in the back of a New Orleans police car, Facebook Marketplace finds including a stolen NASA lunar rover wheel, and a debate about whether buying used items online is worth the hassle."
   No em dashes. No earnest praise. No preamble.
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

def queue_pending_summary(ep_id, txt_path) -> None:
    """Record an episode that still needs a Claude-written summary (no API use)."""
    try:
        log_dir = Path(__file__).resolve().parent / "logs"
        log_dir.mkdir(exist_ok=True)
        with open(log_dir / "summaries_pending.tsv", "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')}\t{ep_id or ''}\t{txt_path}\n")
        print("  Summary skipped (no API); queued in logs/summaries_pending.tsv", flush=True)
    except Exception as e:
        print(f"  Could not queue pending summary: {e}", flush=True)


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
            max_tokens=400,
            system=build_system_prompt(CONFIRMED_TAGS),
            messages=[{
                "role": "user",
                "content": f"Existing tags: {', '.join(existing_tags)}\n\nTranscript:\n{transcript}"
            }]
        )
        raw = msg.content[0].text.strip()
        raw = re.sub(r'^```json\s*|\s*```$', '', raw, flags=re.S).strip()
        data = json.loads(raw)
        desc = data.get("description", "").replace("\u2014", ",").replace(" , ", ", ")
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
    "Dave Lane", "Donovan Lewis", "Matt McClearin", "Travis", "Sean Bass", "Mino", "Monty", "DJ",
    "Pat from Sales",
    "Mike Rhyner", "Greg Williams", "Dan McDowell", "Tom Gribble", "Danny Balis",
    # Segments
    "observation deck", "ebrake", "nit brake", "wtds", "snake pit", "hardline helpline",
    "trifecta", "Afternoon Jub", "Rent Free", "birdhouse", "am i the jerk", "boy music",
    "picks with friends",
    "ham radio", "friday fun", "friday frivolity", "gordo goes wireless", "the ramp",
    "bobs world", "daveland", "the list", "show & tell", "wip around", "stumpin",
    "soaking wednesday", "dog talk", "road trip talk", "audio depot", "sweet spot cinema",
    "musical musers", "deep throat informant", "craig's book club", "community quick hits",
    "the rant revival", "c.u.n.t.", "fun time for the disabled", "sam gannon", "gordos corner",
    "fun with country music", "grapefest", "eye on", "craig goes to", "e-news",
    "concert calendar", "muse in the news", "scattershooting", "people say the darndest things",
    "frank caliendo", "you're an ass if", "white people land", "da news",
    "hardline bit",
    "Cirque du Sirois", "Talking Hard", "Gordo's Funhouse", "talking hard",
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
    "scoops callahan", "fake tom hicks",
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
    (["scoops callahan", "scoops calahan", r"\bscoops\b"], "scoops callahan"),
    (["fake tom hicks"], "fake tom hicks"),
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
    ([r"picks with friends", r"\bpwf\b"], "picks with friends"),
    ([r"da news", r"\bda news\b"], "da news"),
]


# ── Speaker diarization + identification ─────────────────────────────────────

PROFILES_FILE           = Path(__file__).parent / "voice_profiles.json"
CHARACTER_PROFILES_FILE = Path(__file__).parent / "character_profiles.json"
ID_THRESHOLD      = 0.45   # cosine similarity; below this → "Unknown"
REVIEW_THRESHOLD  = 0.60

# Filename keywords → character names expected in that segment.
# When a file matches, diarization uses character_profiles.json instead
# of voice_profiles.json so hosts-in-character-voice are correctly identified.
CHARACTER_SEGMENTS: dict[str, list[str]] = {
    # Touchdown Brothers: Jimmy (Gordon), Tony Amenjola (George), Sal from South Philly
    "touchdown": ["Jimmy", "Tony Amenjola", "Sal from South Philly"],
    # Scoops Callahan (Tom Gribble): Sweet Spot character bit
    "scoops": ["Scoops Callahan"],
    "calahan": ["Scoops Callahan"],  # covers the common filename misspelling
    # Picks with Friends: George Dunham plays Moose; also has an intro jingle (expected Unknown)
    "pwf": ["Moose"],
    # Marge Schwimdiddler (Gordon Keith)
    "marge": ["Marge Schwimdiddler"],
    # Mushmouth Thomas: voiced by all three Musers hosts
    "mushmouth": ["Mushmouth"],
    # Add more as characters are enrolled:
    # "ribby":    ["Ribby Paultz"],
    # "fake jerry": ["Fake Jerry Jones"],
}


# Filename keywords → {host_real_name: character_name} speaker relabeling.
# When a known character bit is identified, the diarizer correctly matches the
# host's voice but the transcript should label those turns with the character
# name instead. Add an entry here whenever you confirm who plays whom.
CHARACTER_ALIASES: dict[str, dict[str, str]] = {
    # Craig Miller characters
    "fake brian schottenheimer": {"Craig Miller": "Fake Brian Schottenheimer"},
    # Gordon Keith characters
    "fake jerry":                {"Gordon Keith": "Fake Jerry Jones"},
    "fake tiger":                {"Gordon Keith": "Fake Tiger"},
    "fake jason kidd":           {"Gordon Keith": "Fake Jason Kidd"},
    # George Dunham characters
    "fake mike mccarthy":        {"George Dunham": "Fake Mike McCarthy"},
    "fake stephen jones":        {"George Dunham": "Fake Stephen Jones"},
    "fake luka":                 {"George Dunham": "Fake Luka"},
    # Tom Gribble characters
    "scoops":                    {"Tom Gribble": "Scoops Callahan"},
    "calahan":                   {"Tom Gribble": "Scoops Callahan"},
    # Picks with Friends
    "pwf":                       {"George Dunham": "Moose"},
    # Marge Schwimdiddler
    "marge":                     {"Gordon Keith": "Marge Schwimdiddler"},
    # Fake Tom Hicks
    "fake tom hicks":            {"Gordon Keith": "Fake Tom Hicks"},
}


def _character_aliases(mp3_path: Path) -> dict[str, str]:
    """Return {host_name: character_name} aliases for this file, or {} if none."""
    key = mp3_path.stem.lower()
    for kw, aliases in CHARACTER_ALIASES.items():
        if kw in key:
            return aliases
    return {}


def _character_cast(mp3_path: Path) -> Optional[list[str]]:
    """Return the expected character list if the file is a known 840-bit segment."""
    key = mp3_path.stem.lower()
    for kw, cast in CHARACTER_SEGMENTS.items():
        if kw in key:
            return cast
    # Any "fake <X>" segment is an 840-bit with hosts doing character voices;
    # low speaker-similarity scores are expected so skip the review gate.
    if "fake " in key:
        return ["(character voice)"]
    return None


def load_voice_profiles() -> dict:
    if not PROFILES_FILE.exists():
        return {}
    return json.loads(PROFILES_FILE.read_text())


def load_character_profiles(cast: list[str]) -> dict:
    """Load only the named characters from character_profiles.json."""
    if not CHARACTER_PROFILES_FILE.exists():
        return {}
    all_chars = json.loads(CHARACTER_PROFILES_FILE.read_text())
    found = {k: v for k, v in all_chars.items() if k in cast}
    return found


def diarize_and_identify(mp3_path: Path) -> tuple[list[dict], dict[str, str], dict[str, float]]:
    """
    Run pyannote diarization, then match each speaker against voice_profiles.json.
    Returns:
      speaker_turns: [{start, end, speaker_id, speaker_name}]
      mapping:       {speaker_id: speaker_name}
      scores:        {speaker_id: best_similarity}  (ID_THRESHOLD for Unknown speakers)
    """
    import warnings, torch, torchaudio, numpy as np
    warnings.filterwarnings("ignore")

    # Use character-specific profiles for known 840-bit segments, host profiles otherwise.
    # For mixed segments (hosts speak as themselves AND as a character), merge both so
    # the diarizer can identify both host-as-host turns AND character-voice turns.
    cast = _character_cast(mp3_path)
    if cast:
        char_profiles = load_character_profiles(cast)
        host_profiles = load_voice_profiles()
        if char_profiles:
            # Merge: host profiles + character profiles so hosts-as-themselves are
            # still matched even when they also do character voices in the same clip.
            profiles = {**host_profiles, **char_profiles}
            print(f"  Character segment — merged {len(char_profiles)} character "
                  f"+ {len(host_profiles)} host profiles", flush=True)
        else:
            print(f"  Character segment detected but no profiles enrolled yet for {cast}", flush=True)
            print(f"  Using host profiles.", flush=True)
            profiles = host_profiles
    else:
        profiles = load_voice_profiles()
    if not profiles:
        print("  No voice profiles — skipping speaker ID (run voice_enroll.py first)", flush=True)
        return [], {}, {}

    _orig = torch.load
    torch.load = lambda *a, **kw: _orig(*a, **{**kw, "weights_only": False})

    HF_TOKEN = os.environ.get("HF_TOKEN", "")
    from pyannote.audio import Pipeline
    device = torch.device("mps") if torch.backends.mps.is_available() else torch.device("cpu")
    pipeline = Pipeline.from_pretrained("pyannote/speaker-diarization-3.1", use_auth_token=HF_TOKEN)
    pipeline.to(device)
    embedding_model = pipeline._embedding

    # Raise min_duration_off so tiny silence gaps don't fragment speaker turns
    try:
        params = pipeline.parameters(instantiated=True)
        params["segmentation"]["min_duration_off"] = 0.5
        pipeline.instantiate(params)
    except Exception as e:
        print(f"  Note: could not set segmentation params ({e})", flush=True)

    print(f"  Diarizing on {device}…", flush=True)
    t0 = time.time()
    try:
        diarization = pipeline(str(mp3_path), min_speakers=2, max_speakers=5)
    except RuntimeError as _diar_err:
        # pyannote can crash with a tensor-size mismatch when audio segments are
        # shorter than its internal 10-second window (e.g. very old or unusual encodings).
        # Retry without speaker count constraints so it can adapt its window handling.
        print(f"  Warning: diarization crashed ({_diar_err}); retrying without speaker constraints…", flush=True)
        try:
            diarization = pipeline(str(mp3_path))
        except RuntimeError as _diar_err2:
            print(f"  Diarization failed again ({_diar_err2}) — skipping speaker ID.", flush=True)
            return [], {}, {}
    print(f"  Diarization done in {time.time()-t0:.0f}s", flush=True)

    # Collect audio segments per speaker to build representative embeddings
    waveform, sr = torchaudio.load(str(mp3_path))
    if waveform.shape[0] > 1:
        waveform = waveform.mean(dim=0, keepdim=True)
    if sr != 16000:
        waveform = torchaudio.transforms.Resample(sr, 16000)(waveform)
    sr = 16000

    speaker_embeddings: dict[str, list] = {}
    speaker_turns: list[dict] = []

    for turn, _, spk in diarization.itertracks(yield_label=True):
        speaker_turns.append({"start": round(turn.start, 2), "end": round(turn.end, 2), "speaker_id": spk})
        # Collect up to 5 segments per speaker for embedding averaging
        if spk not in speaker_embeddings:
            speaker_embeddings[spk] = []
        if len(speaker_embeddings[spk]) < 5:
            s = int(turn.start * sr)
            e = int(turn.end * sr)
            seg = waveform[:, s:e]
            # Need at least 1 second of audio for a meaningful embedding
            if seg.shape[1] >= sr:
                speaker_embeddings[spk].append(seg)

    # Build per-speaker averaged embedding
    def embed_segments(segs):
        embs = []
        for seg in segs:
            try:
                inp = seg.to(device).unsqueeze(0)  # (1, 1, N)
                with torch.no_grad():
                    e = embedding_model(inp)
                # e is numpy (1, 256) or torch tensor
                arr = e.flatten() if isinstance(e, np.ndarray) else e.cpu().numpy().flatten()
                arr = arr / (np.linalg.norm(arr) + 1e-9)
                embs.append(arr)
            except Exception as ex:
                print(f"    embed error: {ex}", flush=True)
        if not embs:
            return None
        avg = np.mean(embs, axis=0)
        return avg / (np.linalg.norm(avg) + 1e-9)

    # Match each speaker against profiles using cosine similarity
    def cosine(a, b):
        return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-9))

    profile_vecs = {name: np.array(data["embedding"]) for name, data in profiles.items()}
    mapping: dict[str, str] = {}
    scores: dict[str, float] = {}

    for spk, segs in speaker_embeddings.items():
        emb = embed_segments(segs)
        if emb is None:
            mapping[spk] = "Unknown"
            scores[spk] = 0.0
            continue
        best_name, best_sim = "Unknown", ID_THRESHOLD
        for name, vec in profile_vecs.items():
            sim = cosine(emb, vec)
            if sim > best_sim:
                best_name, best_sim = name, sim
        mapping[spk] = best_name
        scores[spk] = best_sim
        print(f"  {spk} → {best_name} (similarity {best_sim:.2f})", flush=True)

    for t in speaker_turns:
        t["speaker_name"] = mapping.get(t["speaker_id"], "Unknown")

    speaker_turns = smooth_speaker_turns(speaker_turns)
    return speaker_turns, mapping, scores


def smooth_speaker_turns(turns: list[dict]) -> list[dict]:
    """Remove diarization glitches without swallowing real speaker turns.

    Pass 1 — merge adjacent same-speaker segments (pyannote emits these as
             many small consecutive entries for the same speaker).
    Pass 2 — absorb sandwiched turns that are almost certainly glitches:
             • "Unknown" turns of any length between the same named speaker
             • Named-speaker turns < 0.5 s between the same named speaker
               (true boundary artifacts; real interjections are longer)
    Named speaker turns >= 0.5 s are kept even if brief — these are real
    back-and-forth exchanges ("yeah", "right", "I think...").
    """
    def merge_adjacent(ts: list[dict]) -> list[dict]:
        out: list[dict] = []
        for t in ts:
            if out and out[-1]["speaker_name"] == t["speaker_name"]:
                out[-1]["end"] = t["end"]
            else:
                out.append(dict(t))
        return out

    turns = merge_adjacent(turns)

    for _ in range(10):
        changed = False
        new: list[dict] = []
        for i, t in enumerate(turns):
            dur = t["end"] - t["start"]
            prev_spk = new[-1]["speaker_name"] if new else None
            next_spk = turns[i + 1]["speaker_name"] if i < len(turns) - 1 else None
            is_glitch = (
                prev_spk is not None
                and prev_spk == next_spk
                and (
                    t["speaker_name"] == "Unknown"   # Unknown between same speaker
                    or dur < 0.5                      # sub-0.5 s named artifact
                )
            )
            if is_glitch:
                new[-1]["end"] = t["end"]
                changed = True
            else:
                new.append(dict(t))
        turns = merge_adjacent(new)
        if not changed:
            break

    return turns


def _first_turns(spk_id: str, speaker_turns: list[dict], n: int = 3) -> str:
    """Return a compact timecode string for the first N turns of a speaker ID.

    e.g. '0:07.4, 0:19.1, 2:45.3'
    """
    seen: list[str] = []
    for t in speaker_turns:
        if t.get("speaker_id") == spk_id:
            sec = t["start"]
            m = int(sec // 60)
            s = sec % 60
            seen.append(f"{m}:{s:04.1f}")
            if len(seen) >= n:
                break
    return ", ".join(seen) if seen else "?"


def dominant_speaker_in(start: float, end: float, turns: list[dict]) -> str:
    """Return the speaker with the most overlap time within [start, end].

    Uses the full Whisper segment window rather than a single point, so
    speaker changes mid-segment are resolved by majority rather than
    whichever speaker happens to own the first millisecond.
    """
    if not turns:
        return ""
    tally: dict[str, float] = {}
    for turn in turns:
        overlap = min(end, turn["end"]) - max(start, turn["start"])
        if overlap > 0:
            spk = turn.get("speaker_name", "")
            tally[spk] = tally.get(spk, 0.0) + overlap
    if not tally:
        return ""
    return max(tally, key=lambda s: tally[s])


def save_labeled_transcript(mp3_path: Path, segments: list[dict], speaker_turns: list[dict]) -> Path:
    """Save .txt with speaker labels and .vtt WebVTT file."""
    txt_lines = []
    vtt_lines = ["WEBVTT", ""]
    last_speaker = ""

    def ts(secs: float) -> str:
        h = int(secs // 3600)
        m = int((secs % 3600) // 60)
        s = secs % 60
        return f"{h:02d}:{m:02d}:{s:06.3f}"

    def mss(secs: float) -> str:
        m = int(secs // 60)
        s = secs % 60
        return f"{m}:{s:05.2f}"

    for seg in segments:
        spk = dominant_speaker_in(seg["start"], seg["end"], speaker_turns) if speaker_turns else ""
        # TXT — group consecutive same-speaker lines
        if spk and spk != last_speaker:
            txt_lines.append(f"\n[{mss(seg['start'])}] {spk}:")
            last_speaker = spk
        elif not spk:
            txt_lines.append(f"[{mss(seg['start'])}]")
            last_speaker = ""
        txt_lines.append(f"  {seg['text']}")
        # VTT
        vtt_lines.append(f"{ts(seg['start'])} --> {ts(seg['end'])}")
        vtt_lines.append(f"<v {spk}>{seg['text']}" if spk else seg["text"])
        vtt_lines.append("")

    txt_out = mp3_path.with_suffix(".txt")
    vtt_out = mp3_path.with_suffix(".vtt")
    txt_out.write_text("\n".join(txt_lines))
    vtt_out.write_text("\n".join(vtt_lines))
    print(f"  Saved: {txt_out.name}, {vtt_out.name}", flush=True)
    return txt_out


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


# ── VTT upload ───────────────────────────────────────────────────────────────

def upload_vtt_to_vps(vtt_path: Path, episode_id: str) -> Optional[str]:
    """SCP the VTT file to the VPS and return its public URL, or None on failure."""
    remote_name = f"{episode_id}.vtt"
    remote_dest = f"{VPS_USER}@{VPS_HOST}:{VPS_TRANSCRIPTS_DIR}/{remote_name}"
    cmd = [
        "scp", "-i", VPS_SSH_KEY,
        "-o", "StrictHostKeyChecking=no",
        "-o", "BatchMode=yes",
        str(vtt_path), remote_dest,
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=30)
        url = f"{TRANSCRIPT_URL_BASE}/{remote_name}"
        print(f"  ✓ VTT uploaded → {url}", flush=True)
        return url
    except Exception as e:
        print(f"  VTT upload failed: {e}", flush=True)
        return None


# ── HTML formatting ──────────────────────────────────────────────────────────

def summary_to_html(text: str) -> str:
    """Wrap summary paragraphs (separated by blank lines) in <p> tags."""
    return "\n".join(f"<p>{p.strip()}</p>" for p in text.split("\n\n") if p.strip())


def build_transcript_html(segments: list[dict], speaker_turns: list[dict]) -> str:
    """Convert transcript segments + speaker turns into formatted HTML paragraphs."""
    def mss(secs: float) -> str:
        m = int(secs // 60)
        s = secs % 60
        return f"{m}:{s:05.2f}"

    html_parts: list[str] = []
    last_speaker = ""
    pending_text: list[str] = []
    pending_time = ""
    pending_speaker = ""

    def flush() -> None:
        if not pending_text:
            return
        text = " ".join(pending_text)
        if pending_speaker:
            label = f"<strong>[{pending_time}] {pending_speaker}:</strong> "
        else:
            label = f"<em>[{pending_time}]</em> "
        html_parts.append(f"<p>{label}{text}</p>")

    for seg in segments:
        spk = dominant_speaker_in(seg["start"], seg["end"], speaker_turns) if speaker_turns else ""
        if spk != last_speaker:
            flush()
            pending_text = [seg["text"]]
            pending_time = mss(seg["start"])
            pending_speaker = spk
            last_speaker = spk
        else:
            pending_text.append(seg["text"])
    flush()
    return "\n".join(html_parts)


# ── Transistor patcher ────────────────────────────────────────────────────────

def patch_transistor(ep_id: str, description: str, new_tags: list[str],
                     existing_tags: list[str], dry_run: bool,
                     transcript_text: Optional[str] = None) -> None:
    merged_tags = list(existing_tags) + [t for t in new_tags if t.lower() not in {x.lower() for x in existing_tags}]
    fields: dict = {}
    if new_tags:
        fields["episode[keywords]"] = ", ".join(merged_tags)
    if description:
        fields["episode[description]"] = description
    if transcript_text:
        fields["episode[transcript_text]"] = transcript_text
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
    transcript_note = ", transcript uploaded" if transcript_text else ""
    print(f"  ✓ Patched episode {ep_id} — {len(new_tags)} new tags, description updated{transcript_note}", flush=True)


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
    ap.add_argument("--api-summary", action="store_true",
                    help="Write the summary with the Anthropic API (costs money). Off by default: "
                         "summaries are written by Claude in-session and the episode is queued in logs/summaries_pending.tsv")
    ap.add_argument("--no-diarize", action="store_true", help="Skip speaker diarization")
    ap.add_argument("--use-existing", action="store_true",
                    help="Use existing .vtt/.txt on disk — skip Whisper and diarization entirely. "
                         "Useful when a previous run saved the transcript but stopped before uploading.")
    ap.add_argument("--no-review", action="store_true",
                    help="Auto-continue past the speaker review gate without prompting. "
                         "Unknowns and low-confidence speakers are still printed for post-hoc correction.")
    args = ap.parse_args()

    mp3 = args.mp3.expanduser().resolve()
    if not mp3.exists():
        sys.exit(f"File not found: {mp3}")

    # ── Use-existing shortcut ──────────────────────────────────────────────────
    # When .vtt and .txt already exist from a previous run, skip Whisper and
    # diarization entirely and jump straight to Claude summary + Transistor patch.
    if args.use_existing:
        vtt_path = mp3.with_suffix(".vtt")
        txt_path = mp3.with_suffix(".txt")
        if not vtt_path.exists() or not txt_path.exists():
            sys.exit(
                f"  --use-existing requires both {vtt_path.name} and {txt_path.name} to be present "
                f"next to the MP3.  Run without --use-existing to generate them."
            )
        print(f"\n── Using existing transcript: {mp3.name} ──", flush=True)
        print(f"  VTT:  {vtt_path}", flush=True)
        print(f"  Text: {txt_path}", flush=True)
        # Build a speaker-labeled transcript for Claude so it knows who says what.
        # The .txt format is:
        #   [M:SS.ss] Speaker Name:
        #     text line
        # We convert this to "Speaker Name: text" paragraphs, preserving attribution.
        raw_lines = txt_path.read_text(encoding="utf-8").splitlines()
        labeled_parts: list[str] = []
        current_speaker = ""
        current_text: list[str] = []
        def _flush_speaker() -> None:
            if current_text:
                prefix = f"{current_speaker}: " if current_speaker else ""
                labeled_parts.append(prefix + " ".join(t.strip() for t in current_text if t.strip()))
                current_text.clear()
        for line in raw_lines:
            if line.startswith("[") and line.rstrip().endswith(":"):
                _flush_speaker()
                # Extract speaker name from "[M:SS.ss] Speaker Name:"
                current_speaker = re.sub(r'^\[.*?\]\s*', '', line).rstrip(':').strip()
            else:
                current_text.append(line)
        _flush_speaker()
        plain = "\n".join(labeled_parts)
        # Also keep plain (unlabeled) version for tag extraction which uses keyword matching
        plain_unl = " ".join(l.strip() for l in raw_lines if l.strip() and not l.startswith("["))
        # Find / patch Transistor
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
        transcript_tags = extract_tags_from_transcript(plain_unl, existing_tags)
        if transcript_tags:
            print(f"  Tags from transcript: {transcript_tags}", flush=True)
        description, llm_confirmed, llm_suggestions = "", [], []
        if not args.no_summary and args.api_summary:
            description, llm_confirmed, llm_suggestions = summarize_with_claude(plain, existing_tags + transcript_tags)
        elif not args.no_summary:
            queue_pending_summary(ep["id"] if ep else "", mp3.with_suffix(".txt"))
        all_new_tags = list(dict.fromkeys(transcript_tags + llm_confirmed))
        summary_html = summary_to_html(description) if description else ""
        transcript_text: Optional[str] = None
        if ep and not args.no_transistor:
            upload_vtt_to_vps(vtt_path, ep["id"])
            if vtt_path.exists():
                transcript_text = vtt_path.read_text(encoding="utf-8")
            patch_transistor(ep["id"], summary_html, all_new_tags, existing_tags, args.dry_run, transcript_text)
        elif all_new_tags or description:
            print(f"\n── Summary ──")
            if description:
                print(f"  Description: {description}")
            if all_new_tags:
                print(f"  New tags: {all_new_tags}")
        print("\n── Done ──\n", flush=True)
        return
    # ── End use-existing shortcut ─────────────────────────────────────────────

    print(f"\n── Transcribing: {mp3.name} ──", flush=True)

    # 1. Transcribe
    plain, segments = transcribe(mp3, args.model)

    # 2. Diarize + identify speakers
    speaker_turns: list[dict] = []
    mapping: dict[str, str] = {}
    scores: dict[str, float] = {}
    unknowns: list[str] = []
    low_conf: list[str] = []
    if not args.no_diarize:
        print("\n── Identifying speakers ──", flush=True)
        speaker_turns, mapping, scores = diarize_and_identify(mp3)
        if mapping:
            print(f"  Speaker map: {mapping}", flush=True)
        unknowns = [spk for spk, name in mapping.items() if name == "Unknown"]
        low_conf = [spk for spk, sim in scores.items()
                    if mapping.get(spk) != "Unknown" and sim < REVIEW_THRESHOLD]

        # Apply character aliases: rename host labels to character names for known bits
        aliases = _character_aliases(mp3)
        if aliases:
            renamed: list[str] = []
            for t in speaker_turns:
                new_name = aliases.get(t["speaker_name"])
                if new_name:
                    t["speaker_name"] = new_name
                    if new_name not in renamed:
                        renamed.append(new_name)
            for spk_id in list(mapping):
                if mapping[spk_id] in aliases:
                    mapping[spk_id] = aliases[mapping[spk_id]]
            if renamed:
                print(f"  Character aliases applied: {aliases}", flush=True)

    # 3. Save labeled transcript (before review gate so the file is available to inspect)
    vtt_path: Optional[Path] = None
    if not args.dry_run:
        save_labeled_transcript(mp3, segments, speaker_turns)
        vtt_path = mp3.with_suffix(".vtt")

    # Review gate — flag unknown or low-confidence speakers and stop for evaluation.
    # Skipped for 840-bit / character-voice segments: hosts use fake accents so
    # low similarity scores are expected and do not indicate a real problem.
    if not args.no_diarize and (unknowns or low_conf):
        if _character_cast(mp3):
            print("  Note: character/bit segment — low speaker scores expected, skipping review gate.", flush=True)
        else:
            # Check the saved VTT for '<v Unknown>' — this is what dominant_speaker_in
            # actually produced. speaker_turns may still contain Unknown entries after
            # smoothing (e.g. Unknown between *different* named speakers isn't absorbed),
            # but those entries may never dominate a full Whisper segment on overlap time,
            # so the transcript can be clean even when speaker_turns has Unknown entries.
            if vtt_path and vtt_path.exists():
                vtt_text = vtt_path.read_text(encoding="utf-8")
                unknown_in_output = "<v Unknown>" in vtt_text
                # Low-conf speakers only need review if their identified label actually
                # appears in the VTT (meaning their turns dominated at least one Whisper
                # segment). If dominant_speaker_in always gave a different speaker more
                # overlap, the low-conf label is absent from the output — no review needed.
                low_conf_visible = [spk for spk in low_conf
                                    if f"<v {mapping[spk]}>" in vtt_text]
            else:
                # dry-run / VTT not written: fall back to speaker_turns
                unknown_in_output = any(t["speaker_name"] == "Unknown" for t in speaker_turns)
                low_conf_visible = list(low_conf)
            if not unknown_in_output and not low_conf_visible:
                for spk in unknowns:
                    tc = _first_turns(spk, speaker_turns)
                    print(f"  Note: {spk} unmatched (similarity \u2264 {ID_THRESHOLD:.2f}), "
                          f"absorbed \u2014 diarization turns at: {tc}", flush=True)
                for spk in low_conf:
                    tc = _first_turns(spk, speaker_turns)
                    print(f"  Note: {spk} low-conf ({mapping[spk]} {scores[spk]:.2f}), "
                          f"absorbed \u2014 diarization turns at: {tc}", flush=True)
                print("  Transcript is clean, continuing.", flush=True)
            else:
                print("\n  \u26a0\ufe0f  Speaker identification needs review:", flush=True)
                for spk in unknowns:
                    if unknown_in_output:
                        tc = _first_turns(spk, speaker_turns)
                        print(f"    {spk}: Unknown (no profile match above {ID_THRESHOLD:.2f})  \u2192 first at: {tc}", flush=True)
                for spk in low_conf_visible:
                    tc = _first_turns(spk, speaker_turns)
                    print(f"    {spk}: {mapping[spk]} (low confidence {scores[spk]:.2f} < {REVIEW_THRESHOLD:.2f})  \u2192 first at: {tc}", flush=True)
                txt_path = mp3.with_suffix(".txt")
                print(f"  Review transcript: {txt_path}", flush=True)
                if args.no_review:
                    print("  --no-review: continuing automatically.", flush=True)
                else:
                    ans = input("  Continue anyway? [y/N] ").strip().lower()
                    if ans not in ("y", "yes"):
                        print(f"  Stopped. Transcript saved to: {txt_path}", flush=True)
                        sys.exit(0)

    # 4. Find Transistor episode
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

    # 5. Extract tags from transcript
    transcript_tags = extract_tags_from_transcript(plain, existing_tags)
    if transcript_tags:
        print(f"  Tags from transcript: {transcript_tags}", flush=True)

    # 6. Summarize
    description, llm_confirmed, llm_suggestions = "", [], []
    if not args.no_summary and args.api_summary:
        description, llm_confirmed, llm_suggestions = summarize_with_claude(plain, existing_tags + transcript_tags)
    elif not args.no_summary:
        queue_pending_summary(ep["id"] if ep else "", mp3.with_suffix(".txt"))

    all_new_tags = list(dict.fromkeys(transcript_tags + llm_confirmed))  # dedup; suggestions NOT included

    # 7. Build description: summary only (transcript stored separately via transcript_text)
    summary_html = summary_to_html(description) if description else ""
    description_html = summary_html

    # 8. Upload VTT and patch Transistor
    transcript_text: Optional[str] = None
    if ep and vtt_path and not args.no_transistor:
        upload_vtt_to_vps(vtt_path, ep["id"])
        if vtt_path.exists():
            transcript_text = vtt_path.read_text(encoding="utf-8")

    if ep and not args.no_transistor:
        patch_transistor(ep["id"], description_html, all_new_tags, existing_tags, args.dry_run, transcript_text)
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
