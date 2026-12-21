"""Linux system integration: data safeguards, service user, systemd, udev."""
import grp
import os
import shutil
import subprocess

VENV = "/opt/smsgate/venv"
BIN_LINK = "/usr/local/bin/smsgate"
UNIT = "/etc/systemd/system/smsgate.service"
STATE_DIR = "/var/lib/smsgate"
CONF_DIR = "/etc/smsgate"
USER = "smsgate"

MODPROBE = "/etc/modprobe.d/smsgate-no-cellular-data.conf"
NM_CONF = "/etc/NetworkManager/conf.d/99-smsgate-unmanaged.conf"
UDEV = "/etc/udev/rules.d/99-smsgate-dongle.rules"

MODPROBE_TEXT = """# smsgate: never expose the cellular dongle as a network interface
blacklist qmi_wwan
blacklist cdc_mbim
install qmi_wwan /bin/false
install cdc_mbim /bin/false
"""
NM_TEXT = """[keyfile]
unmanaged-devices=driver:qmi_wwan;driver:cdc_mbim;driver:cdc_ether;driver:rndis_host;interface-name:wwan*
"""
UDEV_TEXT = ('SUBSYSTEM=="tty", ATTRS{idVendor}=="2c7c", ATTRS{idProduct}=="0125", '
             'ATTRS{bInterfaceNumber}=="02", SYMLINK+="dongle-at", GROUP="dialout", MODE="0660"\n')

UNIT_TEXT = f"""[Unit]
Description=smsgate: DJI dongle SMS gateway
After=network-online.target
Wants=network-online.target

[Service]
User={USER}
Group={USER}
SupplementaryGroups=dialout
Environment=SMSGATE_CONFIG={CONF_DIR}/config.toml
ExecStart={VENV}/bin/smsgate serve
Restart=always
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
ReadWritePaths={STATE_DIR}

[Install]
WantedBy=multi-user.target
"""


def run(*cmd, check=False, quiet=True):
    return subprocess.run(cmd, check=check, text=True,
                          stdout=subprocess.PIPE if quiet else None,
                          stderr=subprocess.STDOUT if quiet else None)


def systemctl(*args):
    return run("systemctl", *args)


def service_state():
    r = run("systemctl", "is-active", "smsgate")
    return (r.stdout or "").strip() or "unknown"


def _write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)


def install_safeguards():
    """Make sure nothing on the Pi can use the dongle for mobile data."""
    systemctl("disable", "--now", "ModemManager")
    systemctl("mask", "ModemManager")
    _write(MODPROBE, MODPROBE_TEXT)
    run("modprobe", "-r", "qmi_wwan")
    run("modprobe", "-r", "cdc_mbim")
    if os.path.isdir("/etc/NetworkManager"):
        _write(NM_CONF, NM_TEXT)
        systemctl("reload", "NetworkManager")
    _write(UDEV, UDEV_TEXT)
    run("udevadm", "control", "--reload-rules")
    run("udevadm", "trigger", "--subsystem-match=tty")


def remove_safeguards():
    for p in (MODPROBE, NM_CONF, UDEV):
        if os.path.exists(p):
            os.remove(p)
    systemctl("unmask", "ModemManager")
    run("udevadm", "control", "--reload-rules")
    if os.path.isdir("/etc/NetworkManager"):
        systemctl("reload", "NetworkManager")


def ensure_user_and_dirs():
    if run("id", USER).returncode != 0:
        run("useradd", "--system", "--home", STATE_DIR, "--shell", "/usr/sbin/nologin", USER, check=True)
    run("usermod", "-aG", "dialout", USER)
    os.makedirs(STATE_DIR, exist_ok=True)
    shutil.chown(STATE_DIR, USER, USER)
    os.chmod(STATE_DIR, 0o750)
    os.makedirs(CONF_DIR, exist_ok=True)
    os.chmod(CONF_DIR, 0o755)
    return grp.getgrnam(USER).gr_gid


def install_unit():
    _write(UNIT, UNIT_TEXT)
    systemctl("daemon-reload")
    systemctl("enable", "smsgate")


def remove_unit():
    systemctl("disable", "--now", "smsgate")
    if os.path.exists(UNIT):
        os.remove(UNIT)
    systemctl("daemon-reload")
