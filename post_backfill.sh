#!/bin/bash
LOG=~/ticket-recorder/logs/post_backfill.log
echo "[$(date)] Waiting for backfill to finish..." >> $LOG
wait 66566 2>/dev/null
echo "[$(date)] Backfill done. Syncing episodes on VPS..." >> $LOG
ssh -i ~/.ssh/themarc-digitalocean ticket@68.183.143.199 \
  'cd /var/www/ticket-archive && sudo bash -c "set -a && . .env.local && set +a && node scripts/sync.mjs"' >> $LOG 2>&1
echo "[$(date)] Sync done. Deploying site..." >> $LOG
cd ~/Dropbox/Projects/ticket-archive && bash deploy.sh >> $LOG 2>&1
echo "[$(date)] All done." >> $LOG
