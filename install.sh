#!/usr/bin/env bash
# Install the SMS gateway on Raspberry Pi OS (Bookworm or later).
# Usage: sudo ./install.sh
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo: sudo ./install.sh"; exit 1; }
SRC="$(cd "$(dirname "$0")" && pwd)"

echo "== Packages"
apt-get update -qq
apt-get install -y -qq python3 python3-usb sqlite3 >/dev/null

echo "== Making sure nothing can use the dongle for mobile data"
# ModemManager would grab the modem (and could start data); the gateway talks AT itself.
systemctl disable --now ModemManager 2>/dev/null || true
systemctl mask ModemManager 2>/dev/null || true
# No Linux network driver for the modem at all: no wwan0 interface can ever appear.
cat > /etc/modprobe.d/smsgate-no-cellular-data.conf <<'EOF'
# smsgate: never expose the cellular dongle as a network interface
blacklist qmi_wwan
blacklist cdc_mbim
install qmi_wwan /bin/false
install cdc_mbim /bin/false
EOF
modprobe -r qmi_wwan 2>/dev/null || true
modprobe -r cdc_mbim 2>/dev/null || true
# Belt and braces: NetworkManager ignores any cellular/USB-modem interface.
if [ -d /etc/NetworkManager/conf.d ]; then
  cat > /etc/NetworkManager/conf.d/99-smsgate-unmanaged.conf <<'EOF'
[keyfile]
unmanaged-devices=driver:qmi_wwan;driver:cdc_mbim;driver:cdc_ether;driver:rndis_host;interface-name:wwan*
EOF
  systemctl reload NetworkManager 2>/dev/null || true
fi

echo "== Stable name for the AT port (/dev/dongle-at)"
cat > /etc/udev/rules.d/99-smsgate-dongle.rules <<'EOF'
SUBSYSTEM=="tty", ATTRS{idVendor}=="2c7c", ATTRS{idProduct}=="0125", ATTRS{bInterfaceNumber}=="02", SYMLINK+="dongle-at", GROUP="dialout", MODE="0660"
EOF
udevadm control --reload-rules
udevadm trigger --subsystem-match=tty || true

echo "== Service user and files"
id smsgate >/dev/null 2>&1 || useradd --system --home /var/lib/smsgate --shell /usr/sbin/nologin smsgate
usermod -aG dialout smsgate
install -d -o smsgate -g smsgate -m 0750 /var/lib/smsgate
install -d -m 0755 /opt/smsgate
install -m 0644 "$SRC/modem.py" "$SRC/smsgate.py" "$SRC/inbox.html" /opt/smsgate/
install -m 0755 "$SRC/dongle_setup.py" /opt/smsgate/

if [ ! -f /etc/smsgate.env ]; then
  PW="$(python3 -c 'import secrets; print(secrets.token_urlsafe(12))')"
  cat > /etc/smsgate.env <<EOF
SMSGATE_PASSWORD=$PW
SMSGATE_PORT=/dev/dongle-at
SMSGATE_DB=/var/lib/smsgate/sms.db
SMSGATE_LISTEN=0.0.0.0:8080
SMSGATE_POLL=10
SMSGATE_DELETE=1
# Optional push via ntfy. Use a long random topic: anyone who knows it can read your texts.
#NTFY_URL=https://ntfy.sh/replace-with-a-long-random-topic
EOF
  chmod 600 /etc/smsgate.env
  echo "   Generated inbox password: $PW   (stored in /etc/smsgate.env)"
fi

cat > /etc/systemd/system/smsgate.service <<'EOF'
[Unit]
Description=DJI dongle SMS gateway
After=network-online.target
Wants=network-online.target

[Service]
User=smsgate
Group=smsgate
SupplementaryGroups=dialout
EnvironmentFile=/etc/smsgate.env
ExecStart=/usr/bin/python3 /opt/smsgate/smsgate.py
Restart=always
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths=/var/lib/smsgate

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable smsgate >/dev/null

cat <<EOF

Installed. Next:
  1. Plug in the dongle (USB-C data cable via OTG adapter).
  2. One-time modem setup:   sudo python3 /opt/smsgate/dongle_setup.py
  3. Start the gateway:      sudo systemctl start smsgate
  4. Open the inbox:         http://$(hostname).local:8080   (any user name + the password above)
Logs: journalctl -u smsgate -f
EOF
