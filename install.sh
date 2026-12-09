#!/usr/bin/env bash
# Run once:  bash install.sh
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"

# 1. Python venv support (only installs if missing)
if ! python3 -c "import venv, ensurepip" 2>/dev/null; then
  echo "Installing python3-venv..."
  sudo apt update && sudo apt install -y python3-venv python3-pip
fi
command -v tmux >/dev/null || { echo "Installing tmux..."; sudo apt install -y tmux; }

# 2. Folders
mkdir -p "$HOME/bots"
cp "$HERE/bots.sh" "$HOME/bots.sh"

# 3. Manager bot (optional, Telegram control panel)
if [ ! -d "$HOME/bots/manager" ]; then
  cp -r "$HERE/manager" "$HOME/bots/manager"
  cp "$HOME/bots/manager/env.example" "$HOME/bots/manager/.env"
fi

cat <<MSG

Install done.

Your own bots: put each one in its own folder, e.g.
  ~/bots/bot1/main.py   ~/bots/bot1/requirements.txt   ~/bots/bot1/.env
then run:   bash ~/bots.sh start bot1

Optional manager bot (control from Telegram):
  nano ~/bots/manager/.env     (BOT_TOKEN and OWNER_ID)
  bash ~/bots.sh start manager
MSG
