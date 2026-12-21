#!/usr/bin/env bash
# Install or reinstall smsgate on Raspberry Pi OS (Bookworm or newer).
#
#   curl -fsSL https://raw.githubusercontent.com/JackWangCA/dji-sms-gateway/main/install.sh | sudo bash
#
# Then run:  sudo smsgate setup
# Pin a version:  ... | sudo SMSGATE_VERSION=v0.1.0 bash
set -euo pipefail
REPO="JackWangCA/dji-sms-gateway"
VENV=/opt/smsgate/venv

if [ "$(id -u)" != 0 ]; then
  echo "Run as root:  curl -fsSL https://raw.githubusercontent.com/$REPO/main/install.sh | sudo bash"
  exit 1
fi

echo "== Installing system packages (can take 5-10 minutes on a Pi Zero; waits if the Pi is busy with its own updates)"
apt-get -o DPkg::Lock::Timeout=900 update
apt-get -o DPkg::Lock::Timeout=900 install -y --no-install-recommends \
  python3 python3-venv python3-pip python3-usb python3-cryptography sqlite3 curl

if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo "smsgate needs Python 3.11 or newer (Raspberry Pi OS Bookworm or later)."
  exit 1
fi

VERSION="${SMSGATE_VERSION:-}"
if [ -z "$VERSION" ]; then
  VERSION="$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"])')"
fi

echo "== Installing smsgate $VERSION into $VENV"
# --system-site-packages: reuse Debian's python3-cryptography (push) and python3-usb (factory DJI mode)
[ -x "$VENV/bin/python" ] || python3 -m venv --system-site-packages "$VENV"
"$VENV/bin/pip" install --quiet --upgrade --disable-pip-version-check \
  "https://github.com/$REPO/archive/refs/tags/$VERSION.tar.gz"
ln -sf "$VENV/bin/smsgate" /usr/local/bin/smsgate

echo
echo "smsgate $("$VENV/bin/smsgate" version | cut -d' ' -f2) installed."
if [ -f /etc/smsgate/config.toml ]; then
  systemctl restart smsgate 2>/dev/null || true
  echo "Existing settings kept; service restarted. Check with: sudo smsgate status"
else
  echo "Next: plug in the dongle, then run:  sudo smsgate setup"
fi
