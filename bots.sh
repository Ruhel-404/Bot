#!/usr/bin/env bash
# bots.sh - run many Python bots, each in its own tmux session.
#
# Layout:   ~/bots/<bot-name>/main.py  (+ requirements.txt, + .env)
# Usage:    bash bots.sh start <name>     create venv, install, run (auto-restarts on crash)
#           bash bots.sh stop <name>
#           bash bots.sh restart <name>
#           bash bots.sh logs <name>      last 50 log lines
#           bash bots.sh list             running bots
#           bash bots.sh startall         start every folder in ~/bots

BOTS_DIR="${BOTS_DIR:-$HOME/bots}"
cmd="$1"; name="$2"

die() { echo "ERROR: $*" >&2; exit 1; }
command -v tmux >/dev/null || die "tmux not found"

start_bot() {
  local n="$1" dir="$BOTS_DIR/$1" entry=""
  [ -d "$dir" ] || die "Folder not found: $dir"
  if tmux has-session -t "$n" 2>/dev/null; then echo "[$n] already running"; return 0; fi

  for f in main.py bot.py app.py run.py; do
    [ -f "$dir/$f" ] && entry="$f" && break
  done
  [ -n "$entry" ] || die "[$n] no main.py / bot.py / app.py / run.py in $dir"

  cd "$dir" || die "cannot cd to $dir"
  if [ ! -x venv/bin/python ]; then
    rm -rf venv
    python3 -m venv venv || die "[$n] venv failed. Try: sudo apt install python3-venv"
  fi
  if [ -f requirements.txt ]; then
    echo "[$n] installing requirements..."
    venv/bin/pip install -q -r requirements.txt || die "[$n] pip install failed"
  fi

  # runner: loads .env, restarts the bot 5s after a crash, logs to bot.log
  cat > .runner.sh <<RUNNER
#!/usr/bin/env bash
cd "$dir"
[ -f .env ] && set -a && . ./.env && set +a
while true; do
  venv/bin/python -u "$entry" >> bot.log 2>&1
  echo "--- \$(date) bot exited, restarting in 5s ---" >> bot.log
  sleep 5
done
RUNNER
  chmod +x .runner.sh
  tmux new -d -s "$n" "$dir/.runner.sh"
  echo "[$n] started (entry: $entry)"
}

case "$cmd" in
  start)    [ -n "$name" ] || die "usage: bots.sh start <name>"; start_bot "$name" ;;
  stop)     [ -n "$name" ] || die "usage: bots.sh stop <name>"
            tmux kill-session -t "$name" 2>/dev/null && echo "[$name] stopped" || echo "[$name] not running" ;;
  restart)  [ -n "$name" ] || die "usage: bots.sh restart <name>"
            tmux kill-session -t "$name" 2>/dev/null; sleep 1; start_bot "$name" ;;
  logs)     [ -n "$name" ] || die "usage: bots.sh logs <name>"
            tail -n 50 "$BOTS_DIR/$name/bot.log" ;;
  list)     tmux ls 2>/dev/null || echo "no bots running" ;;
  startall) for d in "$BOTS_DIR"/*/; do start_bot "$(basename "$d")"; done ;;
  *)        sed -n 2,12p "$0" ;;
esac
