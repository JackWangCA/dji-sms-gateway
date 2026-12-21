#!/usr/bin/env python3
"""One-time setup of the DJI Cellular Dongle for receiving China Telecom texts
while roaming in the US, WITHOUT internet data.

What it configures (each step is skipped if already correct):
  1. USB identity Quectel EC25 (2c7c:0125) with usbnet 0 (QMI). Never ECM/RNDIS.
  2. Carrier profile (MBN): auto-select off, "Volte_OpenMkt-Commercial-CMCC".
     (China Telecom's own profile won't join networks abroad; the generic
     profile joins but never signs in to VoLTE, and CT only delivers roaming
     texts over VoLTE.)
  3. IMS (VoLTE) on.
  4. APN slots 1 and 2 = "ims": reaches only the carrier's VoLTE system, never
     the internet.
  5. New texts stored on the SIM (40 slots; the dongle's own storage holds 23).
Then it waits for network registration and VoLTE sign-in.

Usage (stop the smsgate service first, it holds the AT port):
  sudo systemctl stop smsgate
  sudo python3 dongle_setup.py            # apply
  sudo python3 dongle_setup.py --check    # read-only status
  sudo python3 dongle_setup.py --revert   # restore the backed-up settings
Options: --port /dev/ttyUSB2 (default /dev/dongle-at, else raw USB via pyusb)
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import modem as M  # noqa: E402

PROFILE = "Volte_OpenMkt-Commercial-CMCC"
APN = "ims"
BACKUP = "/var/lib/smsgate/dongle_backup.json" if os.geteuid() == 0 and sys.platform.startswith("linux") \
    else os.path.join(os.path.dirname(os.path.abspath(__file__)), "dongle_backup.json")


def say(*a):
    print(*a, flush=True)


def snapshot(m):
    s = {}
    for key, cmd in [("usbnet", 'AT+QCFG="usbnet"'), ("usbid", 'AT+QCFG="usbid"'),
                     ("autosel", 'AT+QMBNCFG="AutoSel"'), ("ims", 'AT+QCFG="ims"'),
                     ("roamservice", 'AT+QCFG="roamservice"'), ("nwscanmode", 'AT+QCFG="nwscanmode"'),
                     ("cpms", "AT+CPMS?")]:
        try:
            s[key] = m.cmd(cmd)
        except M.ATError as e:
            s[key] = [str(e)]
    s["mbn"] = M.active_mbn(m)
    s["apn"] = {cid: M.apn(m, cid) for cid in (1, 2, 3)}
    return s


def status(m):
    def safe(f, *a):
        try:
            return f(*a)
        except M.ATError as e:
            return f"ERR {e}"
    rows = [
        ("USB network mode", safe(m.query, 'AT+QCFG="usbnet"', "+QCFG:"), lambda v: v and v.endswith(",0")),
        ("Carrier profile", safe(M.active_mbn, m), lambda v: v == PROFILE),
        ("Profile auto-select", safe(m.query, 'AT+QMBNCFG="AutoSel"', "+QMBNCFG:"), lambda v: v and v.endswith(",0")),
        ("IMS enabled / signed in", safe(m.query, 'AT+QCFG="ims"', "+QCFG:"), lambda v: v and '"ims",1,1' in v),
        ("APN slot 1", safe(M.apn, m, 1), lambda v: v == APN),
        ("APN slot 2", safe(M.apn, m, 2), lambda v: v == APN),
        ("SIM", safe(m.query, "AT+CPIN?"), lambda v: v == "READY"),
        ("LTE registration", safe(m.query, "AT+CEREG?"), lambda v: M.parse_reg(v) in (1, 5)),
        ("Carrier", safe(m.query, "AT+COPS?"), lambda v: True),
        ("Signal (CSQ)", safe(m.query, "AT+CSQ"), lambda v: True),
        ("Text storage", safe(m.query, "AT+CPMS?"), lambda v: True),
        ("Data counter (sent,recv bytes)", safe(m.query, "AT+QGDCNT?"), lambda v: True),
    ]
    ok = True
    for name, val, good in rows:
        g = bool(good(val)) if not str(val).startswith("ERR") else False
        ok &= g
        say(f"  {'OK ' if g else '-- '} {name:32} {val}")
    return ok


def open_modem(port):
    ids = M.usb_ids_present()
    if ids is None:
        sys.exit("Dongle not found. Check the cable (must be a data cable).")
    return ids, M.Modem(M.UsbPort(ids) if ids == M.DJI else M.open_port(port))


def wait_ready(m, timeout=300):
    say("Waiting for registration and VoLTE sign-in (can take 2-3 minutes)...")
    end = time.time() + timeout
    while time.time() < end:
        try:
            reg = M.parse_reg(m.query("AT+CEREG?"))
            ims = m.query('AT+QCFG="ims"', "+QCFG:") or ""
            say(f"  {time.strftime('%H:%M:%S')}  LTE: {M.REG_TEXT.get(reg, reg)}   IMS: {ims}")
            if reg in (1, 5) and '"ims",1,1' in ims:
                return True
        except M.ATError:
            pass
        time.sleep(10)
    return False


def apply(port):
    ids, m = open_modem(port)
    say(f"Found dongle {ids[0]:04x}:{ids[1]:04x} on {m.port.name}")

    if not os.path.exists(BACKUP):
        os.makedirs(os.path.dirname(BACKUP), exist_ok=True)
        snap = snapshot(m)
        snap["ids"] = "%04x:%04x" % ids
        snap["time"] = time.strftime("%Y-%m-%d %H:%M:%S")
        json.dump(snap, open(BACKUP, "w"), indent=1, ensure_ascii=False)
        say(f"Backed up current settings to {BACKUP}")
    else:
        say(f"Backup already exists at {BACKUP} (kept)")

    reboot = False
    usbnet = m.query('AT+QCFG="usbnet"', "+QCFG:") or ""
    if not usbnet.endswith(",0"):
        say("Setting usbnet 0 (no USB network adapter)"); m.cmd('AT+QCFG="usbnet",0'); reboot = True
    if ids == M.DJI:
        say("Switching USB identity from DJI mode to Quectel EC25 (2c7c:0125)")
        m.cmd('AT+QCFG="usbid",11388,293'); reboot = True

    if not (m.query('AT+QMBNCFG="AutoSel"', "+QMBNCFG:") or "").endswith(",0"):
        say("Turning off carrier-profile auto-select"); m.cmd('AT+QMBNCFG="AutoSel",0')
    if M.active_mbn(m) != PROFILE:
        say(f"Loading carrier profile {PROFILE}")
        m.cmd('AT+QMBNCFG="Deactivate"', timeout=30, check=False)
        m.cmd(f'AT+QMBNCFG="Select","{PROFILE}"', timeout=30)
        reboot = True
    if not (m.query('AT+QCFG="ims"', "+QCFG:") or "").startswith('"ims",1'):
        say("Turning on IMS (VoLTE)"); m.cmd('AT+QCFG="ims",1'); reboot = True
    if not (m.query('AT+QCFG="roamservice"', "+QCFG:") or "").endswith(",2"):
        say("Allowing roaming"); m.cmd('AT+QCFG="roamservice",2,1')

    if reboot:
        say("Rebooting the module to apply...")
        m.reboot()
        m = M.wait_for_modem(port)
        say(f"Back on {m.port.name}")

    # Loading a profile resets the APNs, so set them after any reboot.
    if M.apn(m, 1) != APN or M.apn(m, 2) != APN:
        say(f'Setting APN slots 1 and 2 to "{APN}" (no internet)')
        m.cmd("AT+CFUN=4", timeout=30)
        m.cmd(f'AT+QICSGP=1,3,"{APN}","","",0')
        m.cmd(f'AT+QICSGP=2,3,"{APN}","","",0')
        m.cmd("AT+CFUN=1", timeout=30)
    m.cmd('AT+CPMS="SM","SM","SM"')
    m.cmd("AT+CNMI=2,1,0,0,0")

    ready = wait_ready(m)
    say("\nStatus:")
    ok = status(m)
    m.close()
    if ready and ok:
        say("\nDone: registered, VoLTE signed in, texts will arrive. Start the gateway: sudo systemctl start smsgate")
    else:
        say("\nNot fully ready yet. Re-run with --check in a few minutes; see README troubleshooting.")
        return 1
    return 0


def revert(port):
    if not os.path.exists(BACKUP):
        sys.exit(f"No backup at {BACKUP}")
    b = json.load(open(BACKUP))
    ids, m = open_modem(port)
    say(f"Restoring settings from {BACKUP} (saved {b.get('time')})")
    if b.get("autosel") and any(",1" in l for l in b["autosel"]):
        m.cmd('AT+QMBNCFG="AutoSel",1')
    elif b.get("mbn"):
        m.cmd('AT+QMBNCFG="Deactivate"', timeout=30, check=False)
        m.cmd(f'AT+QMBNCFG="Select","{b["mbn"]}"', timeout=30)
    if b.get("ims") and any('"ims",0' in l for l in b["ims"]):
        m.cmd('AT+QCFG="ims",0')
    if b.get("ids") == "2ca3:4006":
        say("Restoring DJI USB identity")
        m.cmd('AT+QCFG="usbid",11427,16390')
    say("Rebooting...")
    m.reboot()
    m = M.wait_for_modem(port)
    apns = b.get("apn", {})
    m.cmd("AT+CFUN=4", timeout=30)
    for cid in ("1", "2"):
        if apns.get(cid) is not None:
            m.cmd(f'AT+QICSGP={cid},1,"{apns[cid]}","","",0')
    m.cmd("AT+CFUN=1", timeout=30)
    status(m)
    m.close()
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="read-only status")
    ap.add_argument("--revert", action="store_true", help="restore backed-up settings")
    ap.add_argument("--port", help="AT serial port (default /dev/dongle-at, else raw USB)")
    a = ap.parse_args()
    if a.check:
        ids, m = open_modem(a.port)
        say(f"Dongle {ids[0]:04x}:{ids[1]:04x} on {m.port.name}")
        if ids == M.DJI:
            say("Still in factory DJI mode: run without --check to set it up.")
        ok = status(m)
        m.close()
        return 0 if ok else 1
    return revert(a.port) if a.revert else apply(a.port)


if __name__ == "__main__":
    sys.exit(main())
