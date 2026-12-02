#!/usr/bin/env python3
"""
voice_enroll.py — Build voice profiles for Ticket hosts from known recordings.

Extracts speaker embeddings from segments where we KNOW who's talking,
saves them to voice_profiles.json for use in ticket_transcribe.py.

Usage:
    python3 voice_enroll.py                    # enroll all hosts from default sources
    python3 voice_enroll.py --host "Bob Sturm" --file recording.mp3 --start 60 --end 120
    python3 voice_enroll.py --list             # show current profiles
    python3 voice_enroll.py --test file.mp3   # run diarization and show who's speaking

The enrollment sources below use files from your Dropbox where we know
exactly who's on (e.g. show-specific segments with no guests).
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

HF_TOKEN    = os.environ.get("HF_TOKEN", "")
DROPBOX     = Path.home() / "Library/CloudStorage/Dropbox/The Ticket"
PROFILES_FILE = Path(__file__).parent / "voice_profiles.json"

# ── Default enrollment sources ────────────────────────────────────────────────
# Each entry: host name → list of (file_glob, start_sec, end_sec)
# start/end define the window to extract — pick moments with clean solo speech.
# 60-90 seconds of clear solo speech per host is ideal.
ENROLLMENT_SOURCES: dict[str, list[tuple[str, float, float]]] = {
    # Hardline hosts (windows confirmed by listening)
    "Bob Sturm":        [("The Hardline/WTDS 20261124.mp3",        122, 158)],
    "Corby Davidson":   [("The Hardline/WTDS 20261124.mp3",        468, 504)],
    "Dave Lane":        [("The Hardline/Daveland 20260803.mp3",      30,  90)],
    # Hardline regulars
    "Kevin Landrum":    [("The Hardline/WTDS 20261124.mp3",          31,  70)],
    "EA":               [("The Hardline/WTDS 20261124.mp3",          12,  28)],
    # Musers hosts (best windows from scan — confirm after test)
    "Gordon Keith":     [("The Musers/Odeck 20261124.mp3",            1,  21)],
    "George Dunham":    [("The Musers/Odeck 20261124.mp3",           22,  54)],  # 0.97 confidence
    "Craig Miller":     [("The Musers/Odeck 20261124.mp3",          523, 544)],
    # Invasion hosts (best windows from scan — confirm after test)
    "Donovan Lewis":    [("The Invasion/Birdhouse 20261118.mp3",     30,  81)],
    "Matt McClearin":   [("The Invasion/Birdhouse 20261118.mp3",    280, 320)],
    # Sweet Spot
    "Sean Bass":        [("The Sweet Spot/Rent Free 20261118.mp3",    4,  69)],
    # Work in Progress
    "Monty":            [("The Hardline/WTDS 20261130.mp3",          142, 180)],  # 2:22-3:00, 0.78
    "Ham":              [("The Hardline/WTDS 20261130.mp3",           50,  58)],
    "DJ":               [("The Hardline/WTDS 20261130.mp3",          200, 240)],
}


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
    """Extract speaker embedding from a time window using the pipeline's wespeaker model."""
    import torch, torchaudio
    import numpy as np

    waveform, sr = torchaudio.load(str(audio_file))
    if waveform.shape[0] > 1:
        waveform = waveform.mean(dim=0, keepdim=True)  # mono

    start_frame = int(start * sr)
    end_frame   = int(end * sr)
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


def save_profiles(profiles: dict):
    PROFILES_FILE.write_text(json.dumps(profiles, indent=2))
    print(f"Saved {len(profiles)} profiles → {PROFILES_FILE.name}")


def enroll_host(name: str, sources: list[tuple[str, float, float]], embedding_model, device) -> list:
    """Extract and average embeddings across all sources for a host."""
    import numpy as np
    embeddings = []
    for file_path_str, start, end in sources:
        audio_file = DROPBOX / file_path_str
        if not audio_file.exists():
            print(f"  ⚠ File not found: {audio_file.name} — skipping")
            continue
        print(f"  Extracting {start:.0f}s-{end:.0f}s from {audio_file.name}…", flush=True)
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
    ap = argparse.ArgumentParser(description="Enroll Ticket host voices.")
    ap.add_argument("--host", help="Specific host to enroll")
    ap.add_argument("--file", type=Path, help="Audio file for enrollment")
    ap.add_argument("--start", type=float, default=30, help="Start time in seconds")
    ap.add_argument("--end",   type=float, default=90,  help="End time in seconds")
    ap.add_argument("--list",  action="store_true", help="List current profiles")
    ap.add_argument("--test",  type=Path, help="Test diarization on a file")
    args = ap.parse_args()

    profiles = load_profiles()

    if args.list:
        if not profiles:
            print("No profiles enrolled yet.")
        else:
            print(f"{len(profiles)} enrolled profiles:")
            for name, data in profiles.items():
                dim = len(data.get("embedding", []))
                src = ", ".join(data.get("sources", []))
                print(f"  {name}  (dim={dim}, sources={src})")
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
        # Enroll a specific host from a custom file
        if not args.file:
            sys.exit("--file required when using --host")
        print(f"\nEnrolling {args.host}…")
        emb = extract_embedding(args.file, args.start, args.end, embedding_model, device)
        if emb:
            existing = profiles.get(args.host, {})
            profiles[args.host] = {
                "embedding": emb,
                "sources": existing.get("sources", []) + [str(args.file)],
            }
            save_profiles(profiles)
        return

    # Enroll all hosts from default sources
    print("\nEnrolling all hosts from default sources…\n")
    for name, sources in ENROLLMENT_SOURCES.items():
        print(f"► {name}")
        emb = enroll_host(name, sources, embedding_model, device)
        if emb:
            profiles[name] = {
                "embedding": emb,
                "sources": [s[0] for s in sources],
            }
            print(f"  ✓ Enrolled\n")
        else:
            print(f"  ✗ No embedding extracted\n")

    save_profiles(profiles)
    print("\nEnrollment complete.")


if __name__ == "__main__":
    main()
