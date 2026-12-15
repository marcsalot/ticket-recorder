#!/usr/bin/env python3
"""
voice_enroll.py — Build voice profiles for Ticket hosts and characters from known recordings.

Extracts speaker embeddings from segments where we KNOW who's talking,
saves them to voice_profiles.json for use in ticket_transcribe.py.

Usage:
    python3 voice_enroll.py                    # enroll all hosts + characters from default sources
    python3 voice_enroll.py --hosts            # enroll show hosts only
    python3 voice_enroll.py --characters       # enroll bit characters only
    python3 voice_enroll.py --host "Fake Jerry Jones" --file recording.mp3 --start 0 --end 0
    python3 voice_enroll.py --host "Marge" --files '[["file1.mp3",0,0],["file2.mp3",0,0]]'
    python3 voice_enroll.py --list             # show current profiles
    python3 voice_enroll.py --test file.mp3    # run diarization and show who's speaking

end=0 (or omitted) means use the full file.
The enrollment sources below use files from your Dropbox where we know
exactly who's on (e.g. dedicated character bits, host-only segments).
"""
import argparse, json, os, sys, time, warnings
warnings.filterwarnings("ignore")
from pathlib import Path

# ── Load credentials ──────────────────────────────────────────────────────────
ENV_FILE = Path("~/.segment_post_env").expanduser()
for line in ENV_FILE.read_text().splitlines():
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, _, v = line.partition("=")
    if k.strip() not in os.environ:
        os.environ[k.strip()] = v.strip().strip('"').strip("'")

HF_TOKEN              = os.environ.get("HF_TOKEN", "")
DROPBOX               = Path.home() / "Library/CloudStorage/Dropbox/The Ticket"
PROFILES_FILE         = Path(__file__).parent / "voice_profiles.json"
CHARACTER_PROFILES_FILE = Path(__file__).parent / "character_profiles.json"

# Names that belong in character_profiles.json (multi-character segment casts).
# These are distinct character voices within a single bit, not host profiles.
MULTI_CHAR_NAMES: set[str] = {
    "Tony Amenjola", "Sal from South Philly", "Jimmy",
}

# ── Default enrollment sources ────────────────────────────────────────────────
# Each entry: name → list of (file_path_relative_to_DROPBOX, start_sec, end_sec)
# end_sec = 0 means use the full file from start_sec to end.
# 60+ seconds of clean solo speech per voice is ideal.
# Character files are dedicated bits — the whole file is that character.
HOST_SOURCES: dict[str, list[tuple[str, float, float]]] = {
    # Hardline hosts (windows confirmed by listening)
    "Bob Sturm":        [("The Hardline/WTDS 20261124.mp3",        122, 158)],
    "Corby Davidson":   [("The Hardline/WTDS 20261124.mp3",        468, 504)],
    "Dave Lane":        [("The Hardline/Daveland 20260803.mp3",      30,  90)],
    # Hardline regulars
    "Kevin Landrum":    [("The Hardline/WTDS 20261124.mp3",          31,  70),
                         ("The Sweet Spot/Rent Free 20261202.mp3",    75, 105)],
    "EA":               [("The Hardline/WTDS 20261124.mp3",          12,  28),
                         ("The Sweet Spot/Montys Grabber Hand 20261203.mp3", 43.8, 68.1)],  # 0:43-1:08 confirmed by ear 12/5/26
    "Announcer":        [("The Sweet Spot/Montys Grabber Hand 20261203.mp3", 68.4, 81.7)],  # 1:08-1:21 station announcer confirmed 12/5/26
    "Trifecta Intro":   [("The Hardline/Trifecta 20261203.mp3",              0,    7)],  # 0:00-0:07 segment jingle confirmed 12/5/26
    "Friday Fun Intro":  [("The Hardline/Friday Fun 20261204.mp3",             0,   12)],  # 0:00-0:12 'I know you don't smoke weed' Friday movie quote confirmed 12/7/26
    "Peter Welpton":    [("The Hardline/CQH 20261124.mp3",                    10,  50),   # original enrollment
                         ("The Hardline/Friday Fun 20261204.mp3",              37,  52),  # 0:37-0:52 Miller Lite read confirmed 12/7/26
                         ("The Hardline/Concert Calendar 20261211.mp3",        47, 100)],  # 0:47-1:40 Concert Calendar intro confirmed 12/12/26
    "Da News Intro":    [("The Invasion/Da News 20261204.mp3",              12,   22)],  # 0:12-0:22 jingle voiceover confirmed 12/7/26
    "Baldy":            [("The Invasion/Da News 20261204.mp3",              25,   28)],  # 0:25-0:28 'No, but he did wear an ascot' — short, expand when longer sample found
    "Cam Lafata":       [("The Sweet Spot/NIT Brake 20261204.mp3",         497, 504)],  # 8:17-8:24 confirmed by ear 12/7/26 — expand when longer sample found
    # Musers hosts (best windows from scan)
    # Musers — re-attributed 2026-12-05. The old sources were rotated: Odeck 11/24 0:01 is
    # Craig's intro read ("...observation deck with Gordo") and 0:22 is Gordon ("Thank you,
    # Miller-Man"). Verified by cross-similarity against clips you confirmed by ear.
    "Gordon Keith":     [("The Musers/Odeck 20261124.mp3",           22,  54),
                         ("The Musers/Odeck 20261130.mp3",           54, 170)],
    "George Dunham":    [("The Sweet Spot/Afternoon Jub 20261201.mp3", 51, 180)],  # confirmed at 0:51
    "Craig Miller":     [("The Musers/Odeck 20261124.mp3",            1,  21),
                         ("The Musers/Odeck 20261130.mp3",            0,  21),
                         ("The Musers/Touchdown Bros 20261201.mp3",   0,  17)],  # confirmed
    # Former hosts / guests
    "Dan McDowell":     [("Bad Radio/Dans Wife, Sex & Jerry Sandusky 20111130.mp3", 209, 265)],  # 3:29-4:25 confirmed, before Sean Bass enters at 4:26
    "Norm Hitzges":     [("The Invasion/Boy Music 20261203.mp3",        0,  18)],  # Mozart quote opener confirmed 12/5/26 — short, expand when longer sample found
    # Invasion hosts
    "Donovan Lewis":    [("The Invasion/Birdhouse 20261118.mp3",     30,  81),
                         ("The Invasion/Da News 20261208.mp3",          0,  43),  # Da News intro before Matt joins at 0:43
                         ("The Invasion/Boy Music 20261203.mp3",      197, 206)],  # 3:17-3:26, softer register confirmed by ear 12/5/26
    "Matt McClearin":   [("The Invasion/Boy Music 20261029.mp3",      35,  90),
                         ("The Invasion/White People Land 20261201.mp3", 334, 420)],
    "Travis":           [("The Invasion/Am I the Jerk 20261203.mp3", 120.8, 127.5)],  # confirmed 2:00.8 — short, improve when better source found
    # Sweet Spot
    "Sean Bass":        [("The Sweet Spot/Rent Free 20261118.mp3",                4,  69),
                         ("The Sweet Spot/Afternoon Jub 20261201.mp3",          56, 180)],  # confirmed at 0:56
    # Work in Progress
    "Monty":            [("The Hardline/WTDS 20261130.mp3",          142, 180),
                         ("The Sweet Spot/Montys Grabber Hand 20261203.mp3",  95, 116)],  # 1:35-1:56 McKinney promo confirmed 12/5/26
    "Pat from Sales":  [("The Hardline/Hardline Helpline 20261203.mp3", 166, 240)],  # Indiana monologue confirmed 2:46–4:00
    "Ham":              [("The Hardline/WTDS 20261130.mp3",           50,  58),
                         ("The Hardline/Snake Pit 20261202.mp3",        7.7,  9.3)],  # "frankel and frankel" confirmed
    "DJ":               [("The Hardline/WTDS 20261130.mp3",          200, 240),
                         ("The Hardline/Snake Pit 20261202.mp3",       32,  90)],   # confirmed by ear 12/4/26
    "Mike Rhyner":      [("The Hardline/CQH 20101214.mp3",             21,  41),   # 0:21-0:41 confirmed by ear 12/14/26
                         ("The Hardline/CQH 20101214.mp3",             46,  65)],  # 0:46-1:05 confirmed by ear 12/14/26
    "Danny Balis":      [("The Hardline/Sadies Sleigh 20261208.mp3",  325, 347),   # 5:25-5:47 confirmed by ear 12/9/26
                         ("The Hardline/Sadies Sleigh 20261208.mp3",  371, 382),  # 6:11-6:22 confirmed by ear 12/9/26
                         ("The Hardline/CQH 20101214.mp3",             44,  65)],  # 0:44-1:05 confirmed 12/14/26 — older voice for Vault coverage
    "Mino":             [("White Elephant/2026/Morning Show 20261209.mp3", 1312, 1372)],  # 21:52-22:52 confirmed by ear 12/10/26
    # Cirque Du Sirois
    "Mike Sirois":      [("Cirque Du Sirois/Ask a Cruise Ship Survivor 20120123.mp3",   0,  11)],  # 0:00-0:11 opening confirmed by ear 12/12/26 — short, expand with future episodes
    "Cash Sirois":      [("Cirque Du Sirois/Ask a Cruise Ship Survivor 20120123.mp3",  11,  90)],  # 0:11-1:30 confirmed by ear 12/12/26 — improve with future episodes
}

# 840-bit character voices — full-file enrollment (end=0 means full file).
# Each file is a dedicated character bit so the whole file = that voice.
CHARACTER_SOURCES: dict[str, list[tuple[str, float, float]]] = {
    # Gordon Keith characters
    "Fake Jerry Jones": [
        ("The Hardline/Fake Jerry Jones 20250511.mp3",                              0, 0),
        ("The Hardline/Fake Jerry Jones 20260511.mp3",                              0, 0),
        ("The Musers/Fake Jerry 20261130.mp3",                                      0, 0),
        ("The Musers/2026-04-04_Fake Jerry Jones – The Musers 3.31.2026.mp3",       0, 0),
        ("The Musers/2025-11-05_Fake Jerry Jones – The Musers 11.4.2025.mp3",       0, 0),
    ],
    "Fake Tiger": [
        ("The Musers/Fake Tiger 20000208.mp3",                                      0, 0),
        ("The Musers/2026-02-15_Fake Tiger – The Musers 2.11.2026.mp3",             0, 0),
        ("The Musers/2025-10-09_Fake Tiger – The Musers 10.1.2025.mp3",             0, 0),
        ("The Musers/2025-05-26_Fake Tiger – The Musers 5.20.2025.mp3",             0, 0),
    ],
    "Fake Jason Kidd": [
        ("The Musers/2026-03-31_Fake Jason Kidd – The Musers 3.23.2026.mp3",        0, 0),
        ("The Musers/2025-05-15_Fake Jason Kidd – The Musers 5.13.2025.mp3",        0, 0),
        ("The Musers/2025-04-22_Fake Jason Kidd – The Musers 4.21.2025.mp3",        0, 0),
        ("Other/2024-05-09_Fake Jason Kidd – The Musers 4.19.2024.mp3",             0, 0),
    ],
    "Fake Luka": [
        ("The Musers/2026-04-09_Fake Luka – The Musers 4.8.2026.mp3",               0, 0),
        ("The Musers/2026-01-31_Fake Luka – The Musers 1.27.2026.mp3",              0, 0),
        ("The Musers/2025-08-04_Fake Luka – The Musers 7.30.2025.mp3",              0, 0),
    ],
    "Generic Youth Minister": [
        ("The Musers/2026-04-05_Generic Youth Minister – The Musers 4.3.2026.mp3",  0, 0),
        ("The Musers/2025-08-21_Generic Youth Minister – The Musers 8.19.2025.mp3", 0, 0),
        ("The Musers/2025-06-26_Generic Youth Minister – The Musers 6.19.2025.mp3", 0, 0),
        ("The Musers/2025-04-22_Generic Youth Minister – The Musers 4.18.2025.mp3", 0, 0),
    ],
    "Jesse the Usher": [
        ("The Musers/Jesse the Usher 20101125.mp3",                                 0, 0),
        ("The Musers/2026-02-15_Jesse the Usher – The Musers 2.9.2026.mp3",         0, 0),
        ("The Musers/2025-10-26_Jesse the Usher – The Musers 10.23.2025.mp3",       0, 0),
        ("The Musers/2025-01-25_Jesse the Usher – The Musers 1.21.2025.mp3",        0, 0),
    ],
    # Gordon Keith characters
    "Marge Schwimdiddler": [
        ("The Musers/2026-04-26_Marge Schwimdiddler – The Musers 4.24.2026.mp3",    0, 0),
        ("The Musers/2025-11-11_Marge Schwimdiddler – The Musers 11.7.2025.mp3",    0, 0),
        ("The Musers/2025-10-12_Marge Schwimdiddler – The Musers 10.8.2025.mp3",    0, 0),
        ("The Musers/2025-08-19_Marge Schwimdiddler – The Musers 8.14.2025.mp3",    0, 0),
        ("The Musers/2025-05-04_Marge Schwimdiddler – The Musers 4.30.2025.mp3",    0, 0),
        ("The Musers/Marge 20261204.mp3",                                             0, 0),
    ],
    "Carlton Maxwell": [
        ("The Musers/Carlton Maxwell 20260603.mp3",                                 0, 0),
        ("The Musers/Carlton Maxwell 20260213.mp3",                                 0, 0),
        ("The Musers/Carlton Maxwell 20260107.mp3",                                 0, 0),
        ("The Musers/Carlton Maxwell 20251030.mp3",                                 0, 0),
        ("The Musers/Carlton Maxwell 20250807.mp3",                                 0, 0),
    ],
    "Ribby Paultz": [
        ("The Hardline/2026-01-28_Ribby Paultz – The Musers 1.20.2026.mp3",         0, 0),
        ("The Musers/2026-04-26_Ribby Paultz – The Musers 4.21.2026.mp3",           0, 0),
        ("The Musers/2025-09-12_Ribby Paultz – The Musers 9.11.2025.mp3",           0, 0),
        ("The Musers/2025-04-27_Ribby Paultz – The Musers 4.24.2025.mp3",           0, 0),
    ],
    "Mushmouth": [
        ("The Musers/2025-08-17_Mushmouth Thomas – The Musers 8.13.2025.mp3",       0, 0),
        ("The Musers/2025-06-02_Mushmouth – The Musers 5.29.2025.mp3",              0, 0),
        ("The Musers/2025-11-17_Mushmouth – The Musers 11.10.2025.mp3",             0, 0),
    ],
    # Touchdown Brothers (multi-character bit — saved to character_profiles.json)
    # Jimmy (Gordon Keith), Tony Amenjola (George Dunham), Sal from South Philly
    "Tony Amenjola":       [("The Musers/Touchdown Bros 20261201.mp3",  20, 200)],
    "Sal from South Philly": [("The Musers/Touchdown Bros 20261201.mp3", 298, 438)],
    # Jimmy enrollment TBD — voiced by Gordon Keith in character
    # White Elephant recurring characters
    "Fake Michael Dixon": [("White Elephant/2026/Morning Show 20261209.mp3",  105, 160)],  # 1:45-2:40 Ham as Fake Michael Dixon, confirmed 12/10/26
    "Fake Bruce Levine": [("White Elephant/2026/Morning Show 20261209.mp3",  100, 150)],  # 1:40-2:30 Fake Bruce Levine confirmed 12/10/26
    # George Dunham characters
    "Fake Stephen Jones": [
        ("The Musers/2026-04-26_Fake Stephen Jones – The Musers 4.23.2026.mp3",     0, 0),
        ("The Musers/2025-08-25_Fake Stephen Jones – The Musers 8.21.2025.mp3",     0, 0),
        ("The Musers/2025-04-29_Fake Stephen Jones – The Musers 4.28.2025.mp3",     0, 0),
    ],
}

# Combined — used when enrolling all
ENROLLMENT_SOURCES: dict[str, list[tuple[str, float, float]]] = {**HOST_SOURCES, **CHARACTER_SOURCES}


def load_pipeline():
    """Load pyannote pipeline on MPS/CPU. Reuse its internal embedding model."""
    import torch
    _orig = torch.load
    torch.load = lambda *a, **kw: _orig(*a, **{**kw, "weights_only": False})

    from pyannote.audio import Pipeline

    device = torch.device("mps") if torch.backends.mps.is_available() else torch.device("cpu")
    print(f"Device: {device}")

    pipeline = Pipeline.from_pretrained("pyannote/speaker-diarization-3.1", use_auth_token=HF_TOKEN)
    pipeline.to(device)

    # Use the wespeaker embedding model already baked into the diarization pipeline
    embedding_model = pipeline._embedding
    return pipeline, embedding_model, device


def extract_embedding(audio_file: Path, start: float, end: float, embedding_model, device):
    """Extract speaker embedding from a time window using the pipeline's wespeaker model.

    end=0 means use the full file from start to the end.
    """
    import torch, torchaudio
    import numpy as np

    waveform, sr = torchaudio.load(str(audio_file))
    if waveform.shape[0] > 1:
        waveform = waveform.mean(dim=0, keepdim=True)  # mono

    start_frame = int(start * sr)
    end_frame   = waveform.shape[1] if end == 0 else int(end * sr)
    segment     = waveform[:, start_frame:end_frame]

    # Resample to 16kHz if needed
    if sr != 16000:
        resampler = torchaudio.transforms.Resample(sr, 16000)
        segment   = resampler(segment)

    segment = segment.to(device)

    with torch.no_grad():
        # wespeaker model expects (batch, channel, time)
        inp = segment.unsqueeze(0) if segment.dim() == 2 else segment.unsqueeze(0).unsqueeze(0)
        embedding = embedding_model(inp)

    arr = embedding.cpu().numpy() if hasattr(embedding, 'numpy') else np.array(embedding)
    arr = arr.flatten()
    arr = arr / (np.linalg.norm(arr) + 1e-9)
    return arr.tolist()


def load_profiles() -> dict:
    if PROFILES_FILE.exists():
        return json.loads(PROFILES_FILE.read_text())
    return {}


def load_char_profiles() -> dict:
    if CHARACTER_PROFILES_FILE.exists():
        return json.loads(CHARACTER_PROFILES_FILE.read_text())
    return {}


def save_profiles(profiles: dict):
    PROFILES_FILE.write_text(json.dumps(profiles, indent=2))
    print(f"Saved {len(profiles)} profiles → {PROFILES_FILE.name}")


def save_char_profiles(profiles: dict):
    CHARACTER_PROFILES_FILE.write_text(json.dumps(profiles, indent=2))
    print(f"Saved {len(profiles)} character profiles → {CHARACTER_PROFILES_FILE.name}")


def enroll_host(name: str, sources: list[tuple[str, float, float]], embedding_model, device) -> list:
    """Extract and average embeddings across all sources for a host."""
    import numpy as np
    embeddings = []
    for file_path_str, start, end in sources:
        p = Path(file_path_str)
        audio_file = p if p.is_absolute() else DROPBOX / file_path_str
        if not audio_file.exists():
            print(f"  \u26a0 File not found: {audio_file.name} \u2014 skipping")
            continue
        end_label = "end" if end == 0 else f"{end:.0f}s"
        print(f"  Extracting {start:.0f}s-{end_label} from {audio_file.name}\u2026", flush=True)
        try:
            emb = extract_embedding(audio_file, start, end, embedding_model, device)
            embeddings.append(emb)
            print(f"  ✓ Got embedding (dim={len(emb)})", flush=True)
        except Exception as e:
            print(f"  ✗ Error: {e}")

    if not embeddings:
        return []
    # Average all embeddings for this host
    avg = np.mean(embeddings, axis=0)
    avg = avg / (np.linalg.norm(avg) + 1e-9)  # normalize
    return avg.tolist()


def identify_speakers(diarization, profiles: dict) -> dict[str, str]:
    """
    Map SPEAKER_XX labels to host names by comparing embeddings.
    Returns {speaker_id: host_name}.
    """
    # This is called post-diarization when we have embeddings per speaker
    # For now returns empty — full implementation in ticket_transcribe.py
    return {}


def main():
    ap = argparse.ArgumentParser(description="Enroll Ticket host and character voices.")
    ap.add_argument("--host",       help="Specific name to enroll")
    ap.add_argument("--file",       type=Path, help="Single audio file for --host enrollment")
    ap.add_argument("--files",      help="JSON list of [file, start, end] tuples for --host enrollment")
    ap.add_argument("--start",      type=float, default=0,   help="Start time in seconds (default: 0)")
    ap.add_argument("--end",        type=float, default=0,   help="End time in seconds (0 = full file)")
    ap.add_argument("--hosts",      action="store_true", help="Enroll show hosts only")
    ap.add_argument("--characters", action="store_true", help="Enroll bit characters only")
    ap.add_argument("--list",       action="store_true", help="List current profiles")
    ap.add_argument("--test",       type=Path, help="Test diarization on a file")
    args = ap.parse_args()

    profiles = load_profiles()

    if args.list:
        if not profiles:
            print("No profiles enrolled yet.")
        else:
            hosts = {k: v for k, v in profiles.items() if k in HOST_SOURCES}
            chars = {k: v for k, v in profiles.items() if k in CHARACTER_SOURCES}
            other = {k: v for k, v in profiles.items() if k not in HOST_SOURCES and k not in CHARACTER_SOURCES}
            for label, group in [("Show hosts", hosts), ("Characters", chars), ("Other", other)]:
                if not group:
                    continue
                print(f"\n{label} ({len(group)}):")
                for name, data in group.items():
                    dim = len(data.get("embedding", []))
                    src = ", ".join(Path(s).name for s in data.get("sources", []))
                    print(f"  {name}  (dim={dim})  ← {src}")
        return

    print("Loading models…", flush=True)
    pipeline, embedding_model, device = load_pipeline()

    if args.test:
        print(f"\nRunning diarization on {args.test.name}…", flush=True)
        t0 = time.time()
        diarization = pipeline(str(args.test))
        print(f"Done in {time.time()-t0:.0f}s\n")
        speakers = {}
        for turn, _, spk in diarization.itertracks(yield_label=True):
            if spk not in speakers:
                speakers[spk] = 0
            speakers[spk] += turn.end - turn.start
        for spk, dur in sorted(speakers.items(), key=lambda x: -x[1]):
            print(f"  {spk}: {dur:.0f}s of speech")
        return

    if args.host:
        # Enroll from one or more files passed on the command line
        if args.files:
            # JSON list: [["path", start, end], ...]
            sources = json.loads(args.files)
            sources = [(Path(f), s, e) for f, s, e in sources]
        elif args.file:
            sources = [(args.file, args.start, args.end)]
        else:
            # Fall back to ENROLLMENT_SOURCES if name matches
            if args.host not in ENROLLMENT_SOURCES:
                sys.exit("--file or --files required when using --host with an unknown name")
            raw = ENROLLMENT_SOURCES[args.host]
            sources = [(DROPBOX / f, s, e) for f, s, e in raw]
        print(f"\nEnrolling {args.host} from {len(sources)} source(s)…")
        emb = enroll_host(args.host, [(str(f), s, e) for f, s, e in sources], embedding_model, device)
        if emb:
            if args.host in MULTI_CHAR_NAMES:
                char_profiles = load_char_profiles()
                existing = char_profiles.get(args.host, {})
                all_sources = existing.get("sources", []) + [str(f) for f, _, _ in sources]
                char_profiles[args.host] = {"embedding": emb, "sources": all_sources}
                save_char_profiles(char_profiles)
            else:
                existing = profiles.get(args.host, {})
                all_sources = existing.get("sources", []) + [str(f) for f, _, _ in sources]
                profiles[args.host] = {"embedding": emb, "sources": all_sources}
                save_profiles(profiles)
        return

    # Batch enrollment
    if args.hosts:
        batch = HOST_SOURCES
        print("\nEnrolling show hosts…\n")
    elif args.characters:
        batch = CHARACTER_SOURCES
        print("\nEnrolling bit characters…\n")
    else:
        batch = ENROLLMENT_SOURCES
        print("\nEnrolling all hosts and characters…\n")

    char_profiles = load_char_profiles()
    for name, sources in batch.items():
        print(f"► {name}")
        emb = enroll_host(name, sources, embedding_model, device)
        if emb:
            entry = {"embedding": emb, "sources": [s[0] for s in sources]}
            if name in MULTI_CHAR_NAMES:
                char_profiles[name] = entry
            else:
                profiles[name] = entry
            print(f"  ✓ Enrolled\n")
        else:
            print(f"  ✗ No embedding extracted\n")

    save_profiles(profiles)
    if char_profiles:
        save_char_profiles(char_profiles)
    print("\nEnrollment complete.")
    if (Path(__file__).parent / "harvest_log.json").exists():
        print("Note: this rebuilt profiles from scratch and dropped harvested samples.")
        print("      Re-add them with:  python3 voice_harvest.py --replay --apply")


if __name__ == "__main__":
    main()
