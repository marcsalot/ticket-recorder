# The Ticket Archive — Operations Context for Claude

This document gives you everything needed to assist with the KTCK 1310 The Ticket audio archive project. The archive is at https://theticketarchive.net (also https://theunticket.com). The goal is to preserve and surface Ticket audio — daily segments, rare clips, and archival content.

---

## Infrastructure Overview

| Item | Value |
|---|---|
| VPS IP | 68.183.143.199 |
| VPS user | ticket |
| SSH key | ~/.ssh/themarc-digitalocean |
| Dropbox (recordings sync target) | ~/Dropbox/TheTicket/ |
| Dropbox (segment library) | ~/Dropbox/The Ticket/ |
| Transistor show (auto-posts) | The Ticket (ID 78274) |
| Transistor show (segments/archive) | The Ticket Archive (ID 497) |
| WordPress site | https://www.theunticket.com |
| Archive site | https://theticketarchive.net |
| Archive site source | ~/Dropbox/Projects/ticket-archive |
| Credentials file | ~/.segment_post_env |

Add SSH key before VPS commands: `ssh-add ~/.ssh/themarc-digitalocean`

---

## Repository Structure

### ticket-recorder (this repo)
Scripts that run on the local Mac or VPS to record, process, and post Ticket audio.

Key scripts:
- `segment_post.py` — Post a segment MP3 to Transistor + WordPress
- `segment_cut.py` — Auto-detect and cut segments from full recordings using audio fingerprinting
- `ticket_transcribe.py` — Transcribe audio, identify speakers, generate Claude summary, patch Transistor
- `voice_enroll.py` — Build/update voice profiles for speaker identification
- `voice_harvest.py` — Learn from corrected VTT transcripts to improve voice profiles
- `backfill_tags.py` — Apply current AUTO_TAG_RULES retroactively to all Transistor episodes
- `soundcloud_download.py` — Download SoundCloud tracks with correct air-date filenames
- `youtube_recorder.py` — Download YouTube audio as MP3
- `gk_interview_download.py` — Batch-download Gordon Keith interview videos as MP3
- `gk_interview_video_download.py` — Batch-download GK interview videos as MP4 for backup

The VPS runs `recorder.py` as a systemd service (`ticket-recorder`) to record KTCK daily.

### ticket-archive (separate repo at ~/Dropbox/Projects/ticket-archive)
The Next.js site at theticketarchive.net. See CLAUDE.md there for site-specific context.

---

## Daily Workflow

### Posting a segment

```bash
python3 ~/ticket-recorder/segment_post.py
```

Prompts: pick file, confirm title, add description, edit tags, set Transistor date/time, confirm, then optionally transcribe.

Flags:
- `--file <path>` — skip the file picker
- `--vault` — post to archive at original air date with Vault tag (no WordPress)
- `--transistor-only` — skip WordPress
- `--draft` — post WordPress as draft
- `--dry-run` — preview without posting

**File naming convention** (determines title and date):
- `Segment Name YYYYMMDD.mp3` → title = "Segment Name - Show Folder M.D.YYYY"
- `Segment Name YYYYMMDD Subtitle.mp3` → title = "Segment Name: Subtitle - Show Folder M.D.YYYY"
- `YYYY-MM-DD_HHMM_Show_Name.mp3` → VPS recorder format, parses show + date
- `YYYY-MM-DD_Full Title.mp3` → title = "Full Title" (no show/date appended)

**Show folder defaults** (auto-applied by folder name):
- `The Musers` → Gordon Keith, George Dunham, Craig Miller, KTCK
- `The Hardline` → Corby Davidson, Bob Sturm, Dave Lane, KTCK
- `WTDS` → Corby Davidson, Bob Sturm, Dave Lane, KTCK, DJ, wtds, Sean Bass, Mino, Monty
- `The Sweet Spot` → Sean Bass, Mino, Monty, KTCK
- `The Invasion` → Donovan Lewis, Matt McClearin, KTCK
- `Work in Progress` → Work in Progress, WIP, DJ, Monty, KTCK
- `The Rant` → Gordon Keith, Dave Lane, Corby Davidson, KTCK
- `GK Show` → Talking Hard, talking hard, Gordon Keith, KTCK
- `Talking Hard` → same as GK Show
- `Gordo's Funhouse` → Gordo's Funhouse, talking hard, Gordon Keith, KTCK
- `Cirque du Sirois` → Cirque Du Sirois, Mike Sirois, Cash Sirois, KTCK

**Transcription**: After posting, the script asks "Transcribe after posting? [Y/n]". Auto-defaults to yes for CQH, Enews, Odeck, and other segments in TRANSCRIBE_BY_DEFAULT.

**Vault mode**: Posts to The Ticket Archive (ID 497) with the air date baked into the title for historical ordering. The Transistor publish date (shown in the feed) can be set to any future date to drip them out.

---

## Transcription Pipeline

```bash
python3 -W ignore ~/ticket-recorder/ticket_transcribe.py '<path>' --episode-id <id> --model small
```

Steps: Whisper transcription → pyannote diarization → voice profile matching → review gate → save .txt/.vtt → Claude summary → patch Transistor.

Flags:
- `--no-diarize` — skip speaker ID (faster)
- `--no-summary` — skip the summary step entirely
- `--api-summary` — write the summary via the Anthropic API (costs money; OFF by default). By default no API is used: the episode is queued in `logs/summaries_pending.tsv` and Claude writes the summary in-session, then patches Transistor's description.
- `--no-transistor` — local only, don't patch Transistor
- `--use-existing` — skip transcription/diarization, upload existing .vtt and generate summary
- `--model small/medium/large-v3` — Whisper model size

**Review gate**: If any speaker scores below 0.60 similarity, the script pauses for review. Pipe `y` to auto-continue. Character/bit segments (fake, marge, etc.) skip the gate since voices will naturally score low.

**Voice profiles**: Stored in `voice_profiles.json`. Enroll or update with `voice_enroll.py`. Use `--host "Name" --file <path> --start <sec> --end <sec>` for single enrollment. Use `--characters` to enroll bit characters. Run `--list` to see current profiles.

**Confirmed speaker profiles**:
- Gordon Keith (0.91), George Dunham (0.97), Craig Miller (0.75), Bob Sturm (0.86), Corby Davidson (0.87), Dave Lane, Donovan Lewis (0.98), Matt McClearin (0.75), Sean Bass (0.96), Mino (0.57), Kevin Landrum (0.53), EA, Monty, Ham

---

## Segment Cutting (Auto-detecting from full recordings)

```bash
python3 ~/ticket-recorder/segment_cut.py --segment wtds --dry-run
python3 ~/ticket-recorder/segment_cut.py --segment wtds
```

Defined segments:
- `wtds` — The Hardline, start + end sting (3-45 min window)
- `ebrake` — The Musers, start sting only (30 min cut)
- `boymusic` — The Invasion, start sting only (25 min cut)
- `jub` — The Musers (Afternoon Jub), start sting only (20 min cut)

Stings live in `stings/`. Full episode recordings are read from `~/Dropbox/TheTicket/` (synced from VPS via rclone). Outputs go to `~/Dropbox/The Ticket/<show>/`.

---

## Batch Vault Posting (GK Show / archival content)

The GK Show folder at `~/Library/CloudStorage/Dropbox/The Ticket/GK Show/` is TCC-restricted — Python `glob` and `ls` can't read it in a shell context, but `segment_post.py` can access it. When batch-posting:

```bash
printf '\n\n\n\n\n\n\ny\ny\ny\n' | python3 ~/ticket-recorder/segment_post.py --vault --file '/Users/marcus/Library/CloudStorage/Dropbox/The Ticket/GK Show/<filename>.mp3'
```

The piped inputs handle: subtitle, title, description, tags, date, time, proceed (y), transcribe (y), review gate (y).

---

## Backfill Tags

```bash
python3 ~/ticket-recorder/backfill_tags.py --keyword "norm hitzges"
python3 ~/ticket-recorder/backfill_tags.py --keyword "mike rhyner" --tag "Mike Rhyner"
python3 ~/ticket-recorder/backfill_tags.py  # full run (~2.5 hours)
```

After each run, `backfill_unknowns.json` captures unmatched segment names for new rule discovery.

---

## SoundCloud Downloads

```bash
python3 ~/ticket-recorder/soundcloud_download.py "<url>" --dry-run
python3 ~/ticket-recorder/soundcloud_download.py "<url>" --output-dir '<destination>'
```

Air-date logic (priority order):
1. MM.DD.YY pattern in title ("10.18.11") → converted to YYYYMMDD
2. Month-name + day in title ("Jan 28") + upload year → e.g., 20110128
3. Upload date as-is
4. Today as fallback

Strips .asf/.mp3 extensions from titles. Deduplicates by URL.

---

## Gordon Keith Show Content

The `GK Show` Dropbox folder stores Gordon Keith's solo content:
- Talking Hard streams (TalkingHARD_YYYY-MM-DD.mp3) — weekly Twitch show
- Celebrity interview audio (YYYY-MM-DD_0000_Title.mp3)

The GK interview videos were also downloaded as MP4 for backup. 31 videos were posted to the Transistor vault (episodes 3828893–3829015).

The `/videos` page at theticketarchive.net embeds YouTube thumbnails (click-to-load) in sections: The Gordon Keith Show (32 videos), The Musers (2), The Ticket (7).

---

## VPS Recorder

The VPS records KTCK daily. Schedule is in `recorder.py` (Central time). Edit directly on VPS, restart service:

```bash
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 "sudo systemctl restart ticket-recorder"
```

Current schedule: The Hardline records 14:35-19:00 (25 min early to capture WTDS open).

After recording, rclone syncs to Dropbox (`TheTicket/`), then `transistor_post.py` cron posts full shows to The Ticket (ID 78274).

---

## Key Configuration

### ~/.segment_post_env
```
TRANSISTOR_API_KEY=...
ANTHROPIC_API_KEY=...  # for Claude summaries in ticket_transcribe.py
HF_TOKEN=...           # for pyannote speaker diarization
WP_URL=https://www.theunticket.com
WP_USER=...
WP_APP_PASSWORD=... ... ... ... ... ...
WP_ENABLED=0           # set to disable WordPress posting permanently
```

### ~/.segment_post_state.json
Stores the last Transistor publish date/time. Edit to adjust for re-sequencing.

### ~/.segment_post_tags.json
Per-show saved tag defaults (overrides built-in SHOW_DEFAULT_TAGS).

---

## Segment Auto-Tag Rules Summary

Key rules (from AUTO_TAG_RULES in segment_post.py):
- `fake` → 840 bit
- `wtds` → wtds
- `ebrake`, `e-brake` → ebrake
- `odeck` → observation deck
- `enews`, `e-news` → e-news
- `cqh`, `community quick hits` → community quick hits
- `birdhouse` → birdhouse, Corby Davidson
- `afternoon jub` → Afternoon Jub, George Dunham
- `trifecta` → Donovan Lewis, trifecta
- `talking hard`, `gordos funhouse` → talking hard
- `ask a blank` → ask a blank
- `ticket songs` → ticket songs
- `marge`, `fake jerry`, etc. → 840 bit + specific character tag

Filename aliases: `odeck` → Observation Deck, `FF` → Friday Fun, `GYM` → Generic Youth Minister, `Enews` → E-News.

---

## Segment Submission Emails (for context)

- Am I the Jerk: amithejerk1310@gmail.com
- Rent Free: rentfree1310@gmail.com
- Birdhouse: Tweet to @corbydavidson

---

## Common Issues & Notes

- **TCC permission errors** on `~/Library/CloudStorage/Dropbox/The Ticket/GK Show/` — `ls`, `find`, `glob` fail but `segment_post.py` can still access files. Use hardcoded paths in loops.
- **Transcript save timing** — `.txt`/`.vtt` are saved BEFORE the review gate prompt, so stopping for evaluation doesn't lose the transcript.
- **Duplicate Transistor episodes** — About 3,100 of 8,235 episodes are accidental duplicates. The site deduplicates by title for display but Transistor still has them.
- **GK Show folder** uses `YYYY-MM-DD_0000_Title.mp3` format (from youtube_recorder.py). The Subtitle-after-date format `Segment YYYYMMDD Subtitle.mp3` creates titles like "Segment: Subtitle - Show M.D.YYYY".
- **Voice profiles** — Gordon's profile may confuse with fake voices. 840-bit segments skip the review gate (`_character_cast()` check).
- **Transistor rate limits** — 10 req/10s. Scripts sleep 1.2s between calls; 429s trigger 12-45s backoffs.
