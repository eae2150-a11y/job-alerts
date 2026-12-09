#!/bin/bash
# Run the watcher from the Mac mini every 30 minutes, in place of GitHub's
# scheduler, which ran the 2-hourly cron only about 2.5 times a day in Nov/Dec 2026.
#
#   ./mini.sh install [seconds-between-runs]   default 120 (2 minutes; the slow big-company
#                                              boards run every 30 minutes, FULL_EVERY)
#   ./mini.sh status                           is it loaded, last lines of the log
#   ./mini.sh run                              one run now, same as the scheduled one
#   ./mini.sh uninstall
#
# Each run pulls the latest watchlist and config from GitHub, checks the boards,
# then commits and pushes state.json, so edits made from the laptop reach the mini
# and the seen-job history stays in one place.
#
# Secrets live in ~/.config/jobwatch/env, outside this public repo:
#   NTFY_TOPIC=...
#   GMAIL_USER=...            (optional, for email alerts)
#   GMAIL_APP_PASSWORD=...    (optional)
#   ALERT_TO=...              (optional)
#   IMESSAGE_TO=...           (optional: phone alerts by iMessage, ntfy as fallback)
#   NOTION_TOKEN=...          (optional, read-only integration: syncs the watchlist
#   DATABASE_ID=...            from the Notion Outreach tracker, see watchlist_sync.py)
#
# Run this from a clone of the repo (git clone into ~/job-alerts), not from the
# iCloud folder: iCloud can evict files and sync .git between two Macs.

set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LABEL="com.emilia.jobwatch"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
ENVFILE="$HOME/.config/jobwatch/env"
LOG="$REPO/local-run.log"

run_once() {
  cd "$REPO" || exit 1
  echo "=== $(date '+%Y-%m-%d %H:%M:%S') ==="
  if [ -f "$ENVFILE" ]; then
    set -a; . "$ENVFILE"; set +a
  else
    echo "No $ENVFILE, alerts will not send."
  fi
  git pull --rebase --autostash -q origin main || echo "git pull failed, running on the local copy"
  # Add any company newly in the Notion Outreach tracker before checking the boards.
  # Companies approved in the Notion Company Radar queue go into Outreach first.
  if [ -n "${NOTION_TOKEN:-}" ]; then
    /usr/bin/python3 radar_approve.py || echo "radar approvals failed, continuing"
    # Replies to the emailed Company Radar brief ("add 1 3") go into Outreach.
    /usr/bin/python3 radar.py replies || echo "radar replies failed, continuing"
    /usr/bin/python3 watchlist_sync.py || echo "watchlist sync failed, checking the current watchlist"
  fi
  # Most boards every run; Microsoft, Amazon and Google, which take about two minutes,
  # only when the last full run is more than FULL_EVERY seconds old.
  STAMP="$REPO/.last_full_run"
  now=$(date +%s); last=$(cat "$STAMP" 2>/dev/null || echo 0)
  if [ $((now - last)) -ge "${FULL_EVERY:-1800}" ]; then
    /usr/bin/python3 run.py && echo "$now" > "$STAMP"
  else
    /usr/bin/python3 run.py --fast
  fi
  # Keep the log from growing without limit at one run every couple of minutes.
  if [ "$(wc -c < "$LOG" 2>/dev/null || echo 0)" -gt 2000000 ]; then
    tail -n 4000 "$LOG" > "$LOG.tmp" && cat "$LOG.tmp" > "$LOG" && rm -f "$LOG.tmp"
  fi
  git add -A
  if git diff --cached --quiet; then
    return 0
  fi
  git commit -q -m "state: $(date -u '+%Y-%m-%d %H:%M UTC') (mac mini)"
  git push -q origin HEAD:main || { git pull --rebase -q origin main && git push -q origin HEAD:main; } \
    || echo "git push failed, state is saved locally and will go up next run"
}

case "${1:-}" in
run)
  run_once
  ;;
install)
  EVERY="${2:-120}"
  if [[ "$REPO" == *"Mobile Documents"* ]]; then
    echo "This is the iCloud copy. Clone the repo to ~/job-alerts and install from there." >&2
    exit 1
  fi
  if [ ! -f "$ENVFILE" ]; then
    mkdir -p "$(dirname "$ENVFILE")"
    printf 'NTFY_TOPIC=\nGMAIL_USER=\nGMAIL_APP_PASSWORD=\nALERT_TO=\n' > "$ENVFILE"
    chmod 600 "$ENVFILE"
    echo "Created $ENVFILE. Fill in NTFY_TOPIC (and the Gmail lines for email), then run install again."
    exit 1
  fi
  mkdir -p "$HOME/Library/LaunchAgents"
  cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>$REPO/mini.sh</string>
    <string>run</string>
  </array>
  <key>WorkingDirectory</key><string>$REPO</string>
  <key>StartInterval</key><integer>$EVERY</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PLISTEOF
  launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$UID" "$PLIST"
  echo "Installed. Runs every $((EVERY / 60)) minutes while you are logged in. Log: $LOG"
  ;;
status)
  if launchctl print "gui/$UID/$LABEL" >/dev/null 2>&1; then
    launchctl print "gui/$UID/$LABEL" | grep -E "state =|last exit code|runs =" || true
  else
    echo "Not installed."
  fi
  echo "--- last lines of log ---"
  tail -15 "$LOG" 2>/dev/null || echo "(no log yet)"
  ;;
uninstall)
  launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "Removed."
  ;;
*)
  sed -n '2,20p' "${BASH_SOURCE[0]}"
  exit 1
  ;;
esac
