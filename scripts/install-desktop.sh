#!/usr/bin/env bash
# Install Simple Options as a desktop app for this user, on Linux with systemd:
#
#   - a background service, simple-options.service, that runs the app from login on 127.0.0.1:8000
#     and checks your positions for Discord alerts once DISCORD_WEBHOOK_URL is in .env
#   - once DISCORD_BOT_TOKEN and DISCORD_OWNER_ID are in .env, a second one, simple-options-discord,
#     that answers you in Discord about your positions
#   - a "Simple Options" entry in the applications menu that opens it in its own window
#   - a `simple-options` command that does the same from any folder
#
#   scripts/install-desktop.sh              install, or update after moving the repository
#   scripts/install-desktop.sh --uninstall  remove all three
#
# Everything goes in your home folder; no sudo. The command and the icon are links into this
# repository, so `git pull` updates them. After a pull that changes Python code, restart the
# service: systemctl --user restart simple-options
set -euo pipefail

REPO="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd -P)"
NAME=simple-options
PORT=8000
LAUNCHER="$REPO/scripts/simple-options-launch"
ICON_SRC="$REPO/src/simple_options/app/static/icon.svg"
UNIT="$HOME/.config/systemd/user/$NAME.service"
BIN="$HOME/.local/bin/$NAME"
APPS="$HOME/.local/share/applications"
DESKTOP="$APPS/$NAME.desktop"
ICON="$HOME/.local/share/icons/hicolor/scalable/apps/$NAME.svg"
BOT="$NAME-discord"
BOT_UNIT="$HOME/.config/systemd/user/$BOT.service"

die() { echo "$*" >&2; exit 1; }
running() { curl -fs -o /dev/null --max-time 2 "http://127.0.0.1:$PORT/api/status"; }

# ~/.local/bin/simple-options may be something else, such as a pipx install: never replace or
# remove it unless it is this repository's launcher, or a link to the launcher of a copy of this
# repository that has since moved (the documented way to update after a move is to run this again).
bin_is_ours() {
  if [ ! -e "$BIN" ] && [ ! -L "$BIN" ]; then return 0; fi
  if [ "$(readlink -f "$BIN")" = "$LAUNCHER" ]; then return 0; fi
  [ -L "$BIN" ] && [ ! -e "$BIN" ] && [[ "$(readlink "$BIN")" == */scripts/simple-options-launch ]]
}

uninstall() {
  systemctl --user disable --now "$NAME.service" "$BOT.service" 2>/dev/null || true
  rm -f "$UNIT" "$BOT_UNIT" "$DESKTOP" "$ICON"
  if bin_is_ours; then rm -f "$BIN"; else echo "Left $BIN alone: it is not this repository's launcher."; fi
  systemctl --user daemon-reload
  update-desktop-database "$APPS" 2>/dev/null || true
  echo "Removed the Simple Options services, menu entry, icon and command."
  echo "Its window settings are in ~/.local/share/$NAME; delete that folder too if you want them gone."
}

# Before December 2026 the app was called Options101 and this installed options101.service, an
# `options101` command and menu entry, and the cryptoptions package. Those would run a second
# copy of the app from a command that no longer exists, so they go.
remove_old_name() {
  local old=options101
  if [ -e "$HOME/.config/systemd/user/$old.service" ]; then
    systemctl --user disable --now "$old.service" 2>/dev/null || true
    rm -f "$HOME/.config/systemd/user/$old.service" "$APPS/$old.desktop" \
      "$HOME/.local/share/icons/hicolor/scalable/apps/$old.svg"
    # the old command was a link to this repository's launcher under its old name
    if [ "$(readlink "$HOME/.local/bin/$old" 2>/dev/null)" = "$REPO/scripts/options101-launch" ]; then
      rm -f "$HOME/.local/bin/$old"
    fi
    echo "Removed the Options101 service, menu entry and command: the app is now Simple Options."
    echo "The old window settings in ~/.local/share/$old are no longer used; delete that folder if you like."
  fi
  if [ -x "$REPO/.venv/bin/pip" ]; then
    "$REPO/.venv/bin/pip" uninstall --quiet --yes cryptoptions >/dev/null 2>&1 || true
  fi
}

install() {
  [ "$(uname -s)" = Linux ] || die "This installer is for Linux."
  systemctl --user show-environment >/dev/null 2>&1 || die "This needs systemd user services (systemctl --user)."
  command -v curl >/dev/null || die "This needs curl: sudo apt install curl"
  bin_is_ours || die "$BIN already exists and is not this repository's launcher. Move it away and run this again."
  remove_old_name

  if [ ! -x "$REPO/.venv/bin/simple-options" ]; then
    echo "Setting up the app's Python environment in $REPO/.venv (first time only)..."
    python3 -m venv "$REPO/.venv" || die "Could not create it. On Ubuntu, Debian and Mint: sudo apt install python3-venv"
    "$REPO/.venv/bin/pip" install --quiet -e "$REPO[app]"
  fi

  mkdir -p "$(dirname "$UNIT")" "$(dirname "$BIN")" "$APPS" "$(dirname "$ICON")"
  chmod +x "$LAUNCHER"
  ln -sfn "$LAUNCHER" "$BIN"
  ln -sfn "$ICON_SRC" "$ICON"

  cat >"$UNIT" <<EOF
[Unit]
Description=Simple Options crypto options desk on http://127.0.0.1:$PORT (read-only)

[Service]
Type=simple
# The app reads your Bybit key from .env in the folder it starts in.
WorkingDirectory=$REPO
Environment=PYTHONUNBUFFERED=1
# --alerts: this copy, and only this one, checks your positions for Discord alerts
ExecStart="$REPO/.venv/bin/simple-options" --no-browser --port $PORT --alerts
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF

  cat >"$DESKTOP" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=Simple Options
GenericName=Crypto options desk
Comment=Bybit crypto options: prices, what-ifs and trade ideas
Exec="$BIN"
Icon=$ICON
Terminal=false
Categories=Office;Finance;
Keywords=options;crypto;bybit;
StartupNotify=true
StartupWMClass=SimpleOptions
EOF
  if command -v desktop-file-validate >/dev/null; then desktop-file-validate "$DESKTOP"; fi
  update-desktop-database "$APPS" 2>/dev/null || true

  if running && ! systemctl --user is-active --quiet "$NAME.service"; then
    echo "Note: a copy of Simple Options started by hand is using port $PORT. The service takes over"
    echo "within a few seconds of it stopping."
  fi
  systemctl --user daemon-reload
  systemctl --user --quiet enable "$NAME.service"
  # restart rather than start, so that running this again applies an update
  systemctl --user restart "$NAME.service"
  for _ in $(seq 40); do
    if running; then break; fi
    sleep 0.25
  done
  running || echo "The service has not answered yet. If it does not, see why with: journalctl --user -u $NAME -n 50"

  # The Discord bot runs once its token and your user ID are in .env: until then it has nothing to connect with.
  if grep -qs '^DISCORD_BOT_TOKEN=.' "$REPO/.env" && grep -qs '^DISCORD_OWNER_ID=[0-9]' "$REPO/.env"; then
    if ! "$REPO/.venv/bin/python" -c "import discord" 2>/dev/null || [ ! -x "$REPO/.venv/bin/$BOT" ]; then
      echo "Installing the Discord bot's package, discord.py..."
      "$REPO/.venv/bin/pip" install --quiet -e "$REPO[app,discord]"
    fi
    cat >"$BOT_UNIT" <<EOF
[Unit]
Description=Simple Options Discord bot: answers its owner about positions (read-only)
After=$NAME.service

[Service]
Type=simple
# The bot reads its token from .env in the folder it starts in, and asks the app on port $PORT.
WorkingDirectory=$REPO
Environment=PYTHONUNBUFFERED=1
ExecStart="$REPO/.venv/bin/$BOT" --app-url http://127.0.0.1:$PORT
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload
    systemctl --user --quiet enable "$BOT.service"
    systemctl --user restart "$BOT.service"
    bot_note="  - the Discord bot runs too; its log: journalctl --user -u $BOT"
  elif [ -e "$BOT_UNIT" ]; then
    systemctl --user disable --now "$BOT.service" 2>/dev/null || true
    rm -f "$BOT_UNIT"
    systemctl --user daemon-reload
    bot_note="  - the Discord bot is off: DISCORD_BOT_TOKEN or DISCORD_OWNER_ID is no longer in .env"
  else
    bot_note="  - for the Discord bot, add DISCORD_BOT_TOKEN and DISCORD_OWNER_ID to .env and run this again"
  fi

  echo "Installed Simple Options:"
  echo "  - it runs in the background from login, on http://127.0.0.1:$PORT"
  echo "  - open it from the applications menu, or type: $NAME"
  echo "  - stop or restart it: systemctl --user stop $NAME, systemctl --user restart $NAME"
  echo "  - its log: journalctl --user -u $NAME"
  echo "$bot_note"
  echo "  - remove it: $REPO/scripts/install-desktop.sh --uninstall"
}

case "${1:-}" in
  "") install ;;
  --uninstall) uninstall ;;
  *) die "Usage: scripts/install-desktop.sh [--uninstall]" ;;
esac
