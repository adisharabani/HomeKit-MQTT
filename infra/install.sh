#!/bin/bash
# Install or update homekit-mqtt on this host. Safe to run again.
#     ./infra/install.sh           (as a normal user with sudo rights)
#
# What it does:
#   - a 'homekit-mqtt' system user (nologin, no special rights)
#   - a Python venv in /opt/homekit-mqtt/venv, code copied to /opt/homekit-mqtt/app
#   - /etc/homekit-mqtt.yaml (from config.example.yaml the first time; holds the broker login, 640)
#   - /etc/homekit-mqtt/ (750) for the identity file, /var/lib/homekit-mqtt/ for the layout
#   - if Homebridge runs here (HOMEBRIDGE_DIR, default /var/lib/homebridge/persist): the key helper, a socket
#     where homekit-mqtt gets the public part of its pairing files (they are private to Homebridge's user)
#   - the systemd service, enabled; (re)started only once an identity file is in place
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
APP=/opt/homekit-mqtt/app
VENV=/opt/homekit-mqtt/venv
CONF=/etc/homekit-mqtt.yaml
KEYS=/etc/homekit-mqtt
SVC_USER=homekit-mqtt
ME="${SUDO_USER:-$(id -un)}"
MY_GROUP="$(id -gn "$ME")"
as_me() { if [ "$(id -u)" = 0 ] && [ "$ME" != root ]; then sudo -u "$ME" "$@"; else "$@"; fi; }

echo "== user"
id "$SVC_USER" >/dev/null 2>&1 || \
  sudo useradd --system --user-group --home-dir /var/lib/homekit-mqtt --shell /usr/sbin/nologin "$SVC_USER"

echo "== folders"
sudo install -d -m 755 -o "$ME" -g "$MY_GROUP" /opt/homekit-mqtt
sudo install -d -m 750 -o root -g "$SVC_USER" "$KEYS"
sudo install -d -m 755 -o "$SVC_USER" -g "$SVC_USER" /var/lib/homekit-mqtt
# camera pictures (snapshots: in the config) are private: only the service and the group named here may look,
# e.g. SNAPSHOT_GROUP=jarvis ./infra/install.sh  (setgid, so every picture gets that group)
if [ -n "${SNAPSHOT_GROUP:-}" ]; then
  sudo install -d -m 2750 -o "$SVC_USER" -g "$SNAPSHOT_GROUP" /var/lib/homekit-mqtt/snapshots
fi

echo "== python venv"
[ -x "$VENV/bin/python" ] || as_me python3 -m venv "$VENV"
as_me "$VENV/bin/pip" install -q --upgrade pip >/dev/null
as_me "$VENV/bin/pip" install -q -r "$REPO/requirements.txt"

echo "== code -> $APP"
sudo rsync -a --delete --exclude .git --exclude __pycache__ --exclude .pytest_cache \
  --exclude tests --exclude '.venv' --exclude 'identity*.json' --exclude '*.export' "$REPO/" "$APP/"
sudo chown -R root:root "$APP"
sudo chmod -R a+rX "$APP"

echo "== config"
if ! sudo test -f "$CONF"; then
  sudo install -m 640 -o root -g "$SVC_USER" "$REPO/config.example.yaml" "$CONF"
  echo "   created $CONF from the example — set the broker in it:  sudo nano $CONF"
fi
sudo chown root:"$SVC_USER" "$CONF"
sudo chmod 640 "$CONF"

echo "== service"
sudo install -m 644 "$REPO/systemd/homekit-mqtt.service" /etc/systemd/system/homekit-mqtt.service
HB="${HOMEBRIDGE_DIR:-/var/lib/homebridge/persist}"
if sudo test -d "$HB"; then
  sudo install -m 644 "$REPO/systemd/homekit-mqtt-keys.socket" /etc/systemd/system/homekit-mqtt-keys.socket
  sed -e "s|@USER@|$(sudo stat -c %U "$HB")|" -e "s|@FOLDER@|$HB|" "$REPO/systemd/homekit-mqtt-keys@.service" \
    | sudo tee /etc/systemd/system/homekit-mqtt-keys@.service >/dev/null
  sudo chmod 644 /etc/systemd/system/homekit-mqtt-keys@.service
fi
sudo systemctl daemon-reload
if sudo test -d "$HB"; then
  sudo systemctl enable -q homekit-mqtt-keys.socket
  sudo systemctl restart homekit-mqtt-keys.socket
  sudo grep -q '^homebridge: */run/homekit-mqtt-keys.sock' "$CONF" || \
    echo "   to use Homebridge's keys, put in $CONF:  homebridge: /run/homekit-mqtt-keys.sock"
fi
sudo systemctl enable -q homekit-mqtt
if sudo test -f "$KEYS/identity.json"; then
  sudo chown root:"$SVC_USER" "$KEYS/identity.json"
  sudo chmod 640 "$KEYS/identity.json"
  sudo systemctl restart homekit-mqtt || true
  sleep 3
  printf '   homekit-mqtt %s\n' "$(systemctl is-active homekit-mqtt)"
  systemctl is-active --quiet homekit-mqtt || sudo journalctl -u homekit-mqtt -n 20 --no-pager || true
else
  echo "   not started: there is no $KEYS/identity.json yet (see the README: 'Getting the keys')."
  echo "   Once you have an export:"
  echo "     sudo $VENV/bin/python -m homekit_mqtt import <export file> --out $KEYS/identity.json"
  echo "     sudo chown root:$SVC_USER $KEYS/identity.json && sudo chmod 640 $KEYS/identity.json"
  echo "     ./infra/install.sh"
fi
echo "Done."
