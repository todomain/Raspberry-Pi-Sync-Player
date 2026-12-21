#!/usr/bin/env bash
# syncplayer installer for Raspberry Pi OS.
#
# 1. Copy this folder to every Pi.
# 2. Put each screen's video in the folder, named after the screen:
#      screen1.mp4 on the Pi for screen 1, screen2.mp4 on screen 2, and so on.
#    All videos must have the same length and the same frame rate.
# 3. On every Pi, open a terminal in this folder and run:  sudo bash install.sh
#    (This works even when the folder was copied from Windows, because
#    the file may lose its "executable" mark there.)
#
# The Pi with screen1.mp4 is the host. It starts all the other screens.
# After the install the show starts by itself every time the Pis are powered on.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Please run it with sudo:   sudo bash install.sh"
    exit 1
fi

HERE="$(cd "$(dirname "$0")" && pwd)"

# The show runs under the user who ran sudo.
USER_NAME="${SUDO_USER:-pi}"
if ! id "$USER_NAME" >/dev/null 2>&1; then
    echo "User '$USER_NAME' does not exist."
    echo "Log in as the user you want, then run:   sudo bash install.sh"
    exit 1
fi
USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"

# Which screen is this Pi? The video name tells: screen3.mp4 -> screen 3.
VIDEO=""
FOUND=""
for f in "$HERE"/screen*.mp4; do
    [ -e "$f" ] || continue
    n="${f##*/screen}"; n="${n%.mp4}"
    case "$n" in ''|*[!0-9]*) continue ;; esac
    VIDEO="$f"; SCREEN="$n"; FOUND="$FOUND $(basename "$f")"
done
if [ -z "$VIDEO" ]; then
    echo "No screen video found in this folder."
    echo "Put the video for this screen here and name it screen1.mp4, screen2.mp4, ..."
    echo "(To try it first, use the videos in the test-video folder. See README.md.)"
    exit 1
fi
if [ "$FOUND" != " $(basename "$VIDEO")" ]; then
    echo "More than one screen video in this folder:$FOUND"
    echo "Keep only the video of the screen this Pi is connected to."
    exit 1
fi
if [ "$SCREEN" = "1" ]; then ROLE=host; else ROLE=slave; fi

DEST=/opt/syncplayer

echo "==> This Pi is screen $SCREEN ($ROLE)."
echo "==> Installing the video player (mpv). This needs internet once."
apt-get update -qq || { echo "Could not reach the internet. Connect this Pi to the internet for the install."; exit 1; }
apt-get install -y -qq mpv python3

echo "==> Copying the player and the video to $DEST"
mkdir -p "$DEST"
cp "$HERE/syncplayer.py" "$DEST/"
if [ "$VIDEO" != "$DEST/show.mp4" ]; then
    cp "$VIDEO" "$DEST/show.mp4"
fi
chown -R root:root "$DEST"
chmod 755 "$DEST"
chmod 644 "$DEST/syncplayer.py" "$DEST/show.mp4"

# Every Pi uses the same video name inside the system.
cat > /etc/syncplayer.conf <<EOF
{
  "role": "$ROLE",
  "channel": "screen$SCREEN",
  "media_dir": "$DEST",
  "port": 5005
}
EOF

# Wi-Fi power saving makes the network slow and jittery.
for i in $(iw dev 2>/dev/null | awk '/Interface/ {print $2}'); do
    iw dev "$i" set power_save off 2>/dev/null || true
done
mkdir -p /etc/NetworkManager/conf.d
printf '[connection]\nwifi.powersave = 2\n' > /etc/NetworkManager/conf.d/wifi-powersave-off.conf

echo "==> Installing the service. It starts at every power-on."
cat > /etc/systemd/system/syncplayer.service <<EOF
[Unit]
Description=syncplayer (screen $SCREEN, $ROLE)
After=network-online.target
Wants=network-online.target

[Service]
User=$USER_NAME
Group=$USER_NAME
SupplementaryGroups=video render
ExecStart=/usr/bin/python3 $DEST/syncplayer.py --config /etc/syncplayer.conf
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

# This file tells the player which video to start by itself at power-on.
printf '{"file": "show.mp4", "loop": true}\n' > "$USER_HOME/.syncplayer_last.json"
chown "$USER_NAME:$USER_NAME" "$USER_HOME/.syncplayer_last.json"

systemctl daemon-reload
systemctl enable syncplayer.service 2>/dev/null
systemctl restart syncplayer.service

echo
echo "Done. This Pi is screen $SCREEN."
echo "When every Pi is installed, power them all off and on. The show starts by itself."
echo "Status:   sudo journalctl -u syncplayer -f"
