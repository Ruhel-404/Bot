MULTIBOT PACKAGE
================
bots.sh          run many bots, one tmux session each (auto-restart on crash)
install.sh       one-time setup
manager/         optional Telegram control panel (fixed bot.py)

QUICK START (prized.dev terminal)
1. python3 -m zipfile -e multibot.zip .
2. cd multibot && bash install.sh
3. Put each bot in ~/bots/<name>/  (main.py, requirements.txt, .env with ITS OWN token)
4. bash ~/bots.sh start <name>

COMMANDS
bash ~/bots.sh list | logs <name> | restart <name> | stop <name> | startall

IMPORTANT
- Turn off box auto-pause, otherwise the box sleeps and all bots stop:
    prized box auto-pause BOXNAME off
    prized box extend BOXNAME --no-deadline
- After a box restart run:  bash ~/bots.sh startall
- Every bot needs its own Telegram token (same token twice = "Conflict" error).
- Revoke any token that was ever pasted in chat/files (BotFather -> /revoke).
