#!/usr/bin/env python3
import urllib.request, xml.etree.ElementTree as ET, time
from pathlib import Path

DEST = Path.home() / 'Library/CloudStorage/Dropbox/The Ticket/Talking Hard'
DEST.mkdir(parents=True, exist_ok=True)
FEED = "https://gist.githubusercontent.com/ws9775/02766b47a858a02b78e49adc5ca2ad65/raw/feed_remote_925.xml"

xml_data = urllib.request.urlopen(FEED, timeout=30).read()
items = ET.fromstring(xml_data).findall('.//item')
print(f"Downloading {len(items)} episodes...", flush=True)

done = skipped = failed = 0
for item in items:
    title = item.findtext('title', '').strip()
    enc = item.find('enclosure')
    url = enc.get('url') if enc is not None else ''
    if not url:
        continue
    fname = title.split(' - ', 1)[-1] if ' - ' in title else title
    if not fname.endswith('.mp3'):
        fname += '.mp3'
    out = DEST / fname
    if out.exists():
        print(f"  skip: {fname}", flush=True)
        skipped += 1
        continue
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=120) as resp:
            out.write_bytes(resp.read())
        mb = out.stat().st_size / 1_048_576
        print(f"  OK ({mb:.0f}MB): {fname}", flush=True)
        done += 1
    except Exception as e:
        print(f"  FAIL: {fname} — {e}", flush=True)
        failed += 1
    time.sleep(0.5)

print(f"\nDone: {done} downloaded, {skipped} skipped, {failed} failed", flush=True)
