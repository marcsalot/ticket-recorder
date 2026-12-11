# The Ticket & YouTube Recorder Runbook

Operations reference for the KTCK stream recorder (VPS) and YouTube audio downloader.

---

## SSH Setup

Add key to agent before any VPS commands (required after each reboot or session):

```shell
ssh-add ~/.ssh/themarc-digitalocean
```

---

## The Ticket Recorder — VPS

### Check recorder status

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "sudo systemctl status ticket-recorder --no-pager | grep -E 'Active|Main PID' && tail -5 ~/ticket-recorder/logs/recorder.log"
```

### Check today's recordings

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "ls -lh ~/recordings/$(date +%Y-%m-%d)* 2>/dev/null || echo 'No recordings yet today'"
```

### Check all recordings on VPS

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "ls -lh ~/recordings/"
```

### Force sync to Dropbox now

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "rclone copy ~/recordings dropbox:TheTicket --progress"
```

### Check Transistor posting log

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "tail -30 ~/ticket-recorder/logs/transistor.log | grep -v 'Still recording\|Too recent\|Looking up\|Found show\|Loaded'"
```

### Check disk space

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "df -h / && du -sh ~/recordings/"
```

### Restart recorder after config change

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "cd ~/ticket-recorder && git pull && sudo systemctl restart ticket-recorder"
```

> The VPS copy has local edits not in git (`cleanup.py`, `transistor_post.py`, `recorder.py`), so `git pull` may refuse.
> Until they're reconciled, edit on the VPS directly and just run `sudo systemctl restart ticket-recorder`.

### Change a show's recording time

Times are in `SHOW_SCHEDULE` in `~/ticket-recorder/recorder.py` (Central time). The Hardline currently records
**14:40–19:00** on weekdays (20 min early — extended to capture the full WTDS opening). Edit on the VPS, restart the service, and mirror the change in the repo.

### Edit overrides (special events like Campound)

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "nano ~/ticket-recorder/overrides.json"
```

### View cron jobs

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "crontab -l"
```

---

## The Ticket Recorder — Post missed episode to Transistor

Use this when an episode shows `"existing"` in the state file but isn't actually on Transistor.

### Clear stale state entry and re-queue

Replace the filename stem (e.g. `2026-05-20_0600_The_Musers`) with the correct one:

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "python3 -c \"
import json
from pathlib import Path
sf = Path('/home/ticket/ticket-recorder/transistor_uploaded.json')
s = json.loads(sf.read_text())
s.pop('{{episode_stem}}', None)
sf.write_text(json.dumps(s, indent=2))
print('Cleared — will post on next cron run')
\""
```

### Manually trigger Transistor post now

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "set -a && . ~/.transistor_env && set +a && python3 ~/ticket-recorder/transistor_post.py --dir ~/recordings"
```

### Post a specific MP3 file

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "set -a && . ~/.transistor_env && set +a && python3 ~/ticket-recorder/transistor_post.py --file ~/recordings/{{filename}}.mp3"
```

---

## The Ticket Recorder — Local Mac tools

### Clean up orphan AAC files (MP3 already exists, preview only)

```shell
aac2mp3 ~/Dropbox/TheTicket/ --delete-source --dry-run
```

### Convert AAC to MP3 — whole folder (delete source)

```shell
aac2mp3 ~/Dropbox/TheTicket/ --delete-source
```

### Convert a single file

```shell
aac2mp3 {{file.aac}} --delete-source
```

---

## Segment Cut Tool

Automatically finds and cuts a recurring segment out of a full show recording using
audio fingerprinting (start/end sting matching). Output files are named `<Segment> YYYYMMDD.mp3`
and saved to `~/Dropbox/The Ticket/<show>/` — ready for `segment_post.py`.

Full episode recordings are read from `~/Dropbox/TheTicket/` (the VPS rclone target).
Stings live in `~/ticket-recorder/stings/`.

### Defined segments

| Segment | Show | Method |
|---|---|---|
| `wtds` | The Hardline | Start + end sting (3–45 min window) |
| `ebrake` | The Musers | Start sting only → fixed 30 min cut |

### Dry-run (show detected cut times, write nothing)

```shell
python3 ~/ticket-recorder/segment_cut.py --segment wtds --dry-run
python3 ~/ticket-recorder/segment_cut.py --segment ebrake --dry-run
```

### Cut all matching recordings

```shell
python3 ~/ticket-recorder/segment_cut.py --segment wtds
python3 ~/ticket-recorder/segment_cut.py --segment ebrake
```

### Cut a specific recording file

```shell
python3 ~/ticket-recorder/segment_cut.py --segment wtds ~/Dropbox/TheTicket/"The Hardline 20261119.mp3"
```

### Overwrite existing output files

```shell
python3 ~/ticket-recorder/segment_cut.py --segment wtds --force
```

### Tune match sensitivity

Default threshold is `0.6` (0–1). Lower it if the sting isn't detected; run dry-run first to check scores:

```shell
python3 ~/ticket-recorder/segment_cut.py --segment wtds --threshold 0.5 --dry-run
```

### Add a new segment

1. Drop a start sting (and optionally an end sting) MP3 into `~/ticket-recorder/stings/`.
2. Add an entry to `SEGMENTS` in `segment_cut.py`.
   - With end sting: set `"end"` to the sting path; pairs start→end matches within `min_minutes`–`max_minutes`.
   - Without end sting: set `"end": None` and `"cut_minutes"` for a fixed-duration cut from the start match.
3. Commit and deploy.

---

## Segment Post Tool

Posts an audio segment from `~/Dropbox/The Ticket/` to both Transistor.fm
(show: **The Ticket Archive**) and theunticket.com (WordPress) in one step.

### First-time setup

Fill in credentials in `~/.segment_post_env`:

```shell
nano ~/.segment_post_env
```

```
TRANSISTOR_API_KEY=your_key
WP_URL=https://www.theunticket.com
WP_USER=your_wp_username
WP_APP_PASSWORD=xxxx xxxx xxxx xxxx xxxx xxxx
```

Generate a WordPress Application Password at:
**WP Admin → Users → Your Profile → Application Passwords**

### Post a segment (standard — Transistor + WordPress)

```shell
python3 ~/ticket-recorder/segment_post.py
```

Prompt order — press Enter to accept every default for a fast post:

1. Pick MP3 from numbered list (newest-first, with show folder)
2. **Title** — auto-filled as `Segment Name - Show Folder M.D.YYYY`; edit or Enter
3. **Description** — optional single line; Enter to skip
4. **Tags** — show-specific defaults (plus any auto-tags for this file) displayed; Enter to keep, or `+Tag, -Tag` to edit
   - If you edit, you're asked whether to save your edits as the show's new default (defaults to **No**)
5. **WordPress category** — defaults to show folder name; Enter to accept
6. **Transistor date / time** — original air date pre-filled from filename
   - If the last post was on the **same date**, time defaults to last post + 1 minute (keeps feed order)
   - First post of a new date defaults to 12:00 CT
   - WordPress always posts at current UTC time (no scheduling)
7. Review summary and confirm → uploads to Transistor, then uploads MP3 and creates WP post

### Editing tags inline

At the tags prompt, type edits as a single comma-separated line:

```
  Edit (+add / -remove, Enter to keep): +Donovan Lewis, -KTCK
```

After editing, the script shows the proposed new default for the show and asks `Save as default? [y/N]`.
Only your typed edits are saved — auto-tags added because of the filename (e.g. `steve in the attic`,
`840 bit`) apply to that one post only and are never saved as show defaults.
Saved defaults are stored in `~/.segment_post_tags.json` and used automatically next time.

### Default tags by show

Built-in defaults (a saved default from `--tags` or the post prompt overrides these):

| Show folder | Tags |
|---|---|
| The Musers | The Musers, Musers, Gordon Keith, George Dunham, Craig Miller, KTCK |
| The Hardline | The Hardline, Hardline, Corby Davidson, Bob Sturm, Dave Lane, KTCK |
| The Sweet Spot | The Sweet Spot, Sweet Spot, Sean Bass, Mino, Monty, KTCK |
| The Invasion | The Invasion, Invasion, Donovan Lewis, Matt McClearin, KTCK |
| Work in Progress | Work in Progress, WIP, DJ, Monty, KTCK |
| The Rant | The Rant, Rant, Gordon Keith, Dave Lane, Corby Davidson, KTCK |
| BaD Radio | BaD Radio, BaD, Bob Sturm, Dan McDowell, KTCK |
| *(other)* | The Ticket, KTCK |

### Post to Transistor only

```shell
python3 ~/ticket-recorder/segment_post.py --transistor-only
```

### Post to WordPress only (e.g. retry after partial failure)

```shell
python3 ~/ticket-recorder/segment_post.py --wp-only --file '{{path/to/file.mp3}}'
```

### Post WordPress as draft

```shell
python3 ~/ticket-recorder/segment_post.py --draft
```

### Skip the file picker

```shell
python3 ~/ticket-recorder/segment_post.py --file '{{path/to/file.mp3}}'
```

### Dry-run (full prompt flow, nothing posted)

```shell
python3 ~/ticket-recorder/segment_post.py --dry-run
```

### Check segment post log

```shell
tail -30 ~/ticket-recorder/logs/segment_post.log
```

### Post a Vault episode (rare / archival audio)

```shell
python3 ~/ticket-recorder/segment_post.py --vault --file '{{path/to/file.mp3}}'
```

- Posts to **The Ticket Archive** on the original air date (so it sits in its historical spot) with the `Vault` tag. No title prefix, no WordPress.
- The site builds the Vault feed from that tag, dated by upload time so new additions show as new episodes:
  - Page: `https://theticketarchive.net/vault`
  - Feed: `https://theticketarchive.net/api/feed/vault` (for Apple/Spotify submission, set `FEED_OWNER_EMAIL` in the site's `.env.local` first)
- The separate Transistor show "The Ticket Vault" (ID 243) is retired.

### Edit default tags per show (no posting)

```shell
python3 ~/ticket-recorder/segment_post.py --tags                # pick a show from a list
python3 ~/ticket-recorder/segment_post.py --tags "The Musers"   # jump straight to one show
```

At the `Edit` prompt:

- `+Tag` adds, `-Tag` removes; combine with commas: `+Junior, -KTCK`
- A bare word (no `+`/`-`) is also treated as an add
- `reset` drops the saved override and goes back to the built-in defaults
- Enter finishes; every change is saved immediately

The raw file is `~/.segment_post_tags.json` if you'd rather edit by hand.

### Reset / check the last Transistor publish time

View or edit `~/.segment_post_state.json` to adjust the last publish time
if you need to re-sequence posts:

```shell
cat ~/.segment_post_state.json
```

```shell
nano ~/.segment_post_state.json
```

### Partial failure recovery

If one side fails the script prints an exact retry command, e.g.:

```
  Transistor succeeded (episode ID 3278937).
  Retry WordPress with:
    python3 segment_post.py --wp-only --file 'path/to/file.mp3'
```

### Disable WordPress posting permanently

Add to `~/.segment_post_env` to skip WordPress on every run (Transistor-only mode):

```
WP_ENABLED=0
```

Remove or set to `1` to re-enable. The `--transistor-only` flag still works per-run.

### Switch media source (Dropbox ↔ Google Drive)

By default the script reads from `~/Dropbox/The Ticket`. To switch to the
local Google Drive copy (`~/TheTicket`) without editing the script, add to
`~/.segment_post_env`:

```
TICKET_MEDIA_DIR=~/TheTicket
```

Remove or comment it out to go back to Dropbox.

### Auto-tag rules (filename-based)

The script automatically injects tags based on keywords in the episode title/filename.
Rules live in `AUTO_TAG_RULES` in `segment_post.py`.

Examples of what fires automatically:

| Keyword in title | Tags added |
|---|---|
| `wtds` | `wtds` |
| `trifecta` | `Donovan Lewis`, `trifecta` |
| `ebrake` or `e-brake` | `ebrake` |
| `birdhouse` | `Birdhouse`, `Corby Davidson` |
| `afternoon jub` | `afternoon jub`, `Afternoon Jub`, `George Dunham` |
| `fake`, `touchdown bros`, `dirty doug out`, `fake stephen jones`, etc. | `840 bit` |
| `generic youth minister` / `GYM` | `generic youth minister`, `840 bit` |
| `odeck` | `observation deck` |

Filename aliases (rename the title before posting):

| Filename contains | Becomes in title |
|---|---|
| `odeck` | Observation Deck |
| `FF` (whole word) | Friday Fun |
| `GYM` (whole word) | Generic Youth Minister |
| `CUNT` | C.U.N.T. |

To add a new rule, append to `AUTO_TAG_RULES` in `segment_post.py` and commit.

---

## Transcription Pipeline

Transcribes a Ticket segment, identifies speakers by voice, generates a Claude summary,
extracts tags, and patches the corresponding Transistor episode.

Outputs a labeled `.txt` (timecoded, speaker names) and `.vtt` (WebVTT for Transistor) alongside the MP3.

**Requirements:** `pip install faster-whisper anthropic pyannote.audio`

**Credentials in `~/.segment_post_env`:**
```
TRANSISTOR_API_KEY=...
ANTHROPIC_API_KEY=...     # for Claude summarization
HF_TOKEN=...              # HuggingFace token for pyannote speaker diarization
```

### Full pipeline (transcribe + speakers + summary + patch Transistor)

```shell
/bin/bash -c "export PATH=/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin; cd ~/ticket-recorder && python3 -W ignore ticket_transcribe.py '{{path/to/file.mp3}}' --episode-id {{transistor_episode_id}} --model small"
```

### Transcribe + speakers only (no Transistor)

```shell
/bin/bash -c "export PATH=/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin; cd ~/ticket-recorder && python3 -W ignore ticket_transcribe.py '{{path/to/file.mp3}}' --no-transistor --no-summary --model small"
```

### Skip speaker diarization (faster, text only)

```shell
/bin/bash -c "export PATH=/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin; cd ~/ticket-recorder && python3 -W ignore ticket_transcribe.py '{{path/to/file.mp3}}' --no-diarize --model small"
```

### Model sizes

| Model | Speed | Quality | Use for |
|---|---|---|---|
| `small` | ~2 min/episode | Good | Daily segments |
| `medium` | ~4 min/episode | Better | Vault/archival |
| `large-v3` | ~10 min/episode | Best | Critical posts |

---

## Voice Enrollment

Builds voice profiles for host identification. Run once — profiles are permanent.
Profiles stored in `~/ticket-recorder/voice_profiles.json`.

### Enrolled voices (13 profiles)

| Host | Show | Confidence | Source |
|---|---|---|---|
| Bob Sturm | Hardline | 0.86 | WTDS 20261124, 2:02–2:38 |
| Corby Davidson | Hardline | 0.87 | Birdhouse 20261118, 1:21–1:54 |
| Dave Lane | Hardline | — | Daveland 20260803, 0:30–1:30 |
| Kevin Landrum | Hardline | 0.53 | WTDS 20261124, 0:31–1:10 |
| EA | Hardline | — | WTDS 20261124, 0:12–0:28 |
| Gordon Keith | Musers | — | Odeck 20261124, 0:22–0:54; Odeck 20261130, 0:54–2:50 |
| George Dunham | Musers | — | Afternoon Jub 20261201, 0:51–3:00 |
| Craig Miller | Musers | — | Odeck 20261124, 0:01–0:21; Odeck 20261130, 0:00–0:21; Touchdown Bros 20261201, 0:00–0:17 |
| Donovan Lewis | Invasion | 0.98 | Birdhouse 20261118, 0:30–1:21 |
| Matt McClearin | Invasion | 0.75 | Boy Music 20261029, 0:35–1:30 |
| Sean Bass | Sweet Spot | 0.96 | Rent Free 20261118, 0:04–1:09 |
| Mino | Sweet Spot | 0.57 | Rent Free 20261118, 7:05–8:00 |
| Peter Welpton | Guest | — | CQH 20261124, 0:10–0:50 |

> Musers sources were re-attributed 12/5/26 — the original Gordon/George/Craig windows were rotated
> (Craig reads the Odeck intro; Gordon answers "Thank you, Miller-Man"). See `HOST_SOURCES` in `voice_enroll.py`.

### View current profiles

```shell
/bin/bash -c "export PATH=/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin; cd ~/ticket-recorder && python3 -W ignore voice_enroll.py --list"
```

### Enroll a new host or guest

```shell
/bin/bash -c "export PATH=/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin; cd ~/ticket-recorder && python3 -W ignore voice_enroll.py --host '{{Name}}' --file '{{path/to/file.mp3}}' --start {{start_seconds}} --end {{end_seconds}}"
```

### Re-run full enrollment from defaults

```shell
/bin/bash -c "export PATH=/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin; cd ~/ticket-recorder && python3 -W ignore voice_enroll.py"
```

### Scan a file for clean speaker windows (before enrolling)

```shell
/bin/bash -c "export PATH=/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin; cd ~/ticket-recorder && python3 -W ignore voice_enroll.py --test '{{path/to/file.mp3}}'"
```

---

## Voice Harvest — learn from corrected transcripts

After you fix speaker labels in a `.vtt`, harvest it. The script takes each speaker's longest
uninterrupted stretches (15–45s, edges trimmed), embeds them, and folds the clean ones into
`voice_profiles.json` (hosts) or `character_profiles.json` (multi-character bits).

Only harvest transcripts whose labels you have actually checked — bad labels teach bad profiles.

### Preview (dry-run, writes nothing)

```shell
/bin/bash -c "export PATH=/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin; cd ~/ticket-recorder && python3 -W ignore voice_harvest.py '{{path/to/corrected.vtt}}'"
```

### Apply

```shell
/bin/bash -c "export PATH=/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin; cd ~/ticket-recorder && python3 -W ignore voice_harvest.py '{{path/to/corrected.vtt}}' --apply"
```

Reading the report:

- `✓ ok` / `✓ new` — window accepted (`new` creates a profile for a speaker not yet enrolled)
- `✗ sounds like X` — rejected: closer to X's profile than the labelled speaker's. Usually a
  mislabel or crosstalk — worth listening to that timestamp.
- `✗ outlier` — too far from the speaker's own profile (bad audio, character voice, etc.)
- **Accuracy table** — each window classified with current vs. updated profiles
  (leave-one-out). `--apply` refuses if the total drops; `--force` overrides.
- **⚠ Profiles moving closer together** — two voices becoming harder to tell apart. Watch these.

Safety: profiles are backed up to `backups/` before every write, and every window is logged in
`harvest_log.json` so it's never harvested twice.

### Re-check a transcript after fixing more labels

Windows already in the log are skipped. After correcting a rejected label, re-run with `--recheck`.

### After a full `voice_enroll.py` re-run

Full re-enrollment rebuilds profiles from `HOST_SOURCES` and drops harvested samples. Re-add them
(uses stored embeddings, no audio needed):

```shell
/bin/bash -c "export PATH=/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin; cd ~/ticket-recorder && python3 -W ignore voice_harvest.py --replay --apply"
```

### Roll back

```shell
ls ~/ticket-recorder/backups/
cp ~/ticket-recorder/backups/voice_profiles.{{stamp}}.json ~/ticket-recorder/voice_profiles.json
cp ~/ticket-recorder/backups/character_profiles.{{stamp}}.json ~/ticket-recorder/character_profiles.json
```

---

## Backfill Tags — Retroactive Tagging

Applies current `AUTO_TAG_RULES` to all existing Transistor Archive episodes.

### Full backfill (~2.5 hours)

```shell
python3 ~/ticket-recorder/backfill_tags.py
```

### Preview first (no changes)

```shell
python3 ~/ticket-recorder/backfill_tags.py --dry-run
```

### Fast backfill — only previously unmatched episodes (~30–90 min)

Requires `backfill_unknowns.json` from a previous full run:

```shell
python3 ~/ticket-recorder/backfill_tags.py --from-cache
```

### Tag episodes by a single keyword

Search all titles for a keyword and add a tag — no rule needed:

```shell
# Keyword becomes the tag (lowercase)
python3 ~/ticket-recorder/backfill_tags.py --keyword "norm hitzges"

# Specify a different display tag
python3 ~/ticket-recorder/backfill_tags.py --keyword "mike rhyner" --tag "Mike Rhyner"

# Preview first
python3 ~/ticket-recorder/backfill_tags.py --keyword "mike rhyner" --tag "Mike Rhyner" --dry-run
```

### Run in background (safe to close tab)

```shell
nohup python3 -u ~/ticket-recorder/backfill_tags.py --keyword "norm hitzges" > ~/ticket-recorder/logs/kw_norm.log 2>&1 &
echo PID:$!
```

Check progress:

```shell
tail -10 ~/ticket-recorder/logs/kw_norm.log
```

After each run, `backfill_unknowns.json` is saved with recurring unmatched segment names — a list for discovering new rules.

---

## theticketarchive.net

Next.js site on the VPS displaying the Transistor Archive. Source: `~/Dropbox/Projects/ticket-archive` (GitHub `marcsalot/ticket-archive`, private). Runs as systemd service `ticket-archive` (starts on boot). Episode cache syncs hourly via root cron.

### Check site status

```shell
curl -s -o /dev/null -w "%{http_code}" https://theticketarchive.net/
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "systemctl status ticket-archive --no-pager | head -5; tail -20 /var/www/ticket-archive/logs/app.log"
```

### Deploy code changes

```shell
cd ~/Dropbox/Projects/ticket-archive && bash deploy.sh
```

### Restart site

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "sudo systemctl restart ticket-archive"
```

### Resync episode cache now (otherwise hourly)

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "
cd /var/www/ticket-archive && sudo bash -c 'set -a && . .env.local && set +a && node scripts/sync.mjs'
"
```

### Review listener tag suggestions

```shell
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "cd /var/www/ticket-archive && node scripts/suggestions.mjs"
```

### Edit bios / browse categories

Bios: `~/Dropbox/Projects/ticket-archive/src/data/bios.ts`. Categories: `~/Dropbox/Projects/ticket-archive/src/lib/categories.ts`. Then `bash deploy.sh`.

### Site URLs

| Page | URL |
|---|---|
| Home (newest, On This Day, Popular) | `https://theticketarchive.net/` |
| Home (oldest first) | `https://theticketarchive.net/?sort=asc` |
| Browse (shows, people, segments, bits, events) | `https://theticketarchive.net/browse` |
| Topic page | `https://theticketarchive.net/topics/wtds` |
| Day view | `https://theticketarchive.net/date/2026-08-27` |
| Podcast feeds | `https://theticketarchive.net/podcasts` |
| Per-show / per-topic RSS feed | `https://theticketarchive.net/api/feed/the-hardline` |
| Search (with filters) | `https://theticketarchive.net/search?q=ebrake` |
| Favorites (per device) | `https://theticketarchive.net/favorites` |
| Sitemap | `https://theticketarchive.net/sitemap.xml` |

---

## YouTube Audio Recorder

Script location: `~/ticket-recorder/youtube_recorder.py`
Default output: `~/Downloads/YouTube Audio/`

### Download a video (dry run first)

```shell
python3 ~/ticket-recorder/youtube_recorder.py {{url}} --dry-run
```

### Download a video

```shell
python3 ~/ticket-recorder/youtube_recorder.py {{url}}
```

### Download to a named subfolder

```shell
python3 ~/ticket-recorder/youtube_recorder.py {{url}} --folder "{{folder_name}}"
```

### Download and group by channel name

```shell
python3 ~/ticket-recorder/youtube_recorder.py {{url}} --by-channel
```

### Record a live stream

```shell
python3 ~/ticket-recorder/youtube_recorder.py {{url}} --live
```

### Download to a custom directory

```shell
python3 ~/ticket-recorder/youtube_recorder.py {{url}} --output-dir {{output_dir}}
```

### Install / update dependencies

```shell
brew install yt-dlp ffmpeg && yt-dlp --version && ffmpeg -version | head -1
```

---

## Useful reference

| Item | Value |
|---|---|
| VPS IP | `68.183.143.199` |
| VPS user | `ticket` |
| SSH key | `~/.ssh/themarc-digitalocean` |
| Recordings dir (VPS) | `/home/ticket/recordings/` |
| Transistor show (auto) | The Ticket (ID 78274) |
| Transistor show (segments) | The Ticket Archive |
| Dropbox folder | `~/Dropbox/The Ticket/` |
| Transistor log | `/home/ticket/ticket-recorder/logs/transistor.log` |
| State file | `/home/ticket/ticket-recorder/transistor_uploaded.json` |
| Segment post credentials | `~/.segment_post_env` |
| Segment post log | `~/ticket-recorder/logs/segment_post.log` |
| WordPress site | `https://www.theunticket.com` |
| Archive site | `https://theticketarchive.net` |
| Archive site source | `~/Dropbox/Projects/ticket-archive` (GitHub `marcsalot/ticket-archive`); deployed to `/var/www/ticket-archive/` |
| Backfill unknowns cache | `~/ticket-recorder/backfill_unknowns.json` |
| Segment auto-tag rules | `AUTO_TAG_RULES` in `segment_post.py` |
| SoundCloud source | `https://soundcloud.com/theunticket/` |
