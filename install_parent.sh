#!/bin/zsh
# Installs FocusGuard Parent on the PARENT's Mac: receives the activity recorded on the
# child's Mac and shows it. Needs no administrator password. Run it again to update.
# Remove it with: zsh install_parent.sh uninstall
set -euo pipefail

SRC="${0:A:h}"
DATA="$HOME/Library/Application Support/FocusGuard Parent"
LABEL="com.focusguard.parent"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
APP="$HOME/Applications/FocusGuard Parent.app"
PY="/usr/bin/python3"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
if [[ "${1:-}" == "uninstall" ]]; then
  rm -f "$PLIST"
  rm -rf "$APP" "$DATA/app"
  echo "FocusGuard Parent removed. Your records are still in:"
  echo "  $DATA"
  echo "  $HOME/Pictures/FocusGuard"
  exit 0
fi

if ! "$PY" -c 'import ssl, sqlite3' 2>/dev/null; then
  echo "Python isn't set up on this Mac yet. Click Install in the window that opens,"
  echo "wait for it to finish, then run this again."
  xcode-select --install 2>/dev/null || true
  exit 1
fi

# A copy outside Documents/Downloads: macOS doesn't let background programs read those.
mkdir -p "$DATA" "$HOME/Library/LaunchAgents" "$HOME/Applications"
chmod 700 "$DATA"
rm -rf "$DATA/app"
mkdir "$DATA/app"
cp -R "$SRC/focusguard" "$SRC/assets" "$SRC/launch" "$DATA/app/"

cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$PY</string><string>-I</string><string>$DATA/app/launch/parent.py</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardErrorPath</key><string>$DATA/parent.log</string>
</dict>
</plist>
PLISTEOF
for i in {1..10}; do   # the old copy may take a moment to stop
  launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null && break
  sleep 1
done

rm -rf "$APP"
osacompile -o "$APP" -e "do shell script quoted form of \"$PY\" & \" -I \" & quoted form of \"$DATA/app/launch/parent.py\" & \" open\""

for i in {1..20}; do
  curl -s -o /dev/null "http://127.0.0.1:47616/" && break
  sleep 0.5
done
if ! curl -s -o /dev/null "http://127.0.0.1:47616/"; then
  echo "FocusGuard Parent didn't start. See: $DATA/parent.log"
  exit 1
fi
echo "Installed. Open \"FocusGuard Parent\" (in your home folder's Applications) any time."
[[ "${1:-}" == "--no-open" ]] || open "$APP"
