#!/usr/bin/env python3
"""Download 31 Gordon Keith interview/show videos as MP4 to GK Show folder."""
import subprocess, json, re, os
from pathlib import Path
from datetime import datetime

DEST = os.path.expanduser('~/Library/CloudStorage/Dropbox/The Ticket/GK Show')
Path(DEST).mkdir(parents=True, exist_ok=True)

URLS = [
    "https://www.youtube.com/watch?v=pXXjzjtCiAg",
    "https://www.youtube.com/watch?v=HsFoFiq3yYk",
    "https://youtu.be/j_W9uhBkaxM",
    "https://youtu.be/6mml1DFsqw8",
    "https://youtu.be/uR0FIsNA7qA",
    "https://youtu.be/gZwwaTAe_W0",
    "https://youtu.be/bSDpzEou2Rg",
    "https://youtu.be/V82-kQyz4go",
    "https://youtu.be/NJhvegHFWNI",
    "https://youtu.be/EqJ-7lBquL8",
    "https://youtu.be/ZbfgcwOvyvA",
    "https://youtu.be/6rE9QR7s0qQ",
    "https://youtu.be/YCKVu6UR-Pg",
    "https://youtu.be/U1VBpGTVXeo",
    "https://youtu.be/4kWK2DzanQc",
    "https://youtu.be/6QD7iRmQ-Xg",
    "https://youtu.be/M8xxT1Ies28",
    "https://youtu.be/Rpt0qf5qowg",
    "https://youtu.be/a9mlXy2TDbk",
    "https://www.youtube.com/watch?v=R8bJ02u4o3Y",
    "https://youtu.be/Yi6kyjySiLc",
    "https://youtu.be/6H2XSuSzLoE",
    "https://youtu.be/kHtaG9fXRgc",
    "https://youtu.be/t4dkF5lVAik",
    "https://youtu.be/Ap16js05dA8",
    "https://youtu.be/Q-fM0rtPrus",
    "https://youtu.be/RZbrYN-myxI",
    "https://youtu.be/VBxuy2abGHk",
    "https://youtu.be/p7Py437kAG4",
    "https://youtu.be/tf_PxPuXmvo",
    "https://youtu.be/0gksDmv3dPk",
]

def safe(text):
    return re.sub(r'[^\w\s\-]', '', text).strip().replace(' ', '_')

ok = failed = skipped = 0
for url in URLS:
    r = subprocess.run(["yt-dlp", "--dump-json", "--no-playlist", url],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(f"META ERROR: {url}"); failed += 1; continue
    d = json.loads(r.stdout)
    title = d.get('title', 'Unknown')
    upload = d.get('upload_date', '00000000')
    try:
        dt = datetime.strptime(upload, "%Y%m%d")
        date_str = dt.strftime("%Y-%m-%d_0000")
    except:
        date_str = "0000-00-00_0000"
    filename = f"{date_str}_{safe(title)}.mp4"
    outpath = os.path.join(DEST, filename)
    if os.path.exists(outpath):
        print(f"SKIP: {filename}"); skipped += 1; continue
    tmpl = os.path.join(DEST, f"{date_str}_{safe(title)}.%(ext)s")
    print(f"DL: {title[:60]}", flush=True)
    result = subprocess.run([
        "yt-dlp",
        "-f", "bestvideo+bestaudio/best",
        "--merge-output-format", "mp4",
        "--no-playlist",
        "-o", tmpl,
        url
    ])
    if result.returncode == 0:
        candidates = list(Path(DEST).glob(f"{date_str}_{safe(title)}*.mp4"))
        mb = candidates[0].stat().st_size / 1_048_576 if candidates else 0
        print(f"OK {mb:.0f}MB: {filename}"); ok += 1
    else:
        print(f"FAILED: {filename}"); failed += 1

print(f"\nDone: {ok} downloaded, {skipped} skipped, {failed} failed")
