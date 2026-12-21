"""Modem configuration for receiving China Telecom texts while roaming,
WITHOUT internet data. Used by `smsgate dongle setup|check|revert`.

  1. USB identity Quectel EC25 (2c7c:0125), usbnet 0 (QMI). Never ECM/RNDIS.
  2. Carrier profile (MBN): auto-select off, "Volte_OpenMkt-Commercial-CMCC".
     China Telecom's own profile won't join networks abroad; the generic one
     joins but never signs in to VoLTE, and CT delivers roaming texts only
     over VoLTE.
  3. IMS (VoLTE) on.
  4. APN slots 1 and 2 = "ims": the carrier's VoLTE system only, no internet.
  5. New texts stored on the SIM (40 slots; the dongle's own storage holds 23).
"""
import json
import os
import sys
import time

from . import modem as M

PROFILE = "Volte_OpenMkt-Commercial-CMCC"
APN = "ims"


def backup_path():
    if sys.platform.startswith("linux") and os.geteuid() == 0:
        return "/var/lib/smsgate/dongle_backup.json"
    return os.path.expanduser("~/.smsgate/dongle_backup.json")


def say(*a):
    print(*a, flush=True)


def present():
    return M.usb_ids_present()


def _open(port):
    ids = M.usb_ids_present()
    if ids is None:
        raise SystemExit("Dongle not found. Check it's plugged in with a data cable (not charge-only).")
    return ids, M.Modem(M.UsbPort(ids) if ids == M.DJI else M.open_port(port))


def snapshot(m, ids):
    s = {"ids": "%04x:%04x" % ids, "time": time.strftime("%Y-%m-%d %H:%M:%S")}
    for key, cmd in [("usbnet", 'AT+QCFG="usbnet"'), ("autosel", 'AT+QMBNCFG="AutoSel"'),
                     ("ims", 'AT+QCFG="ims"'), ("roamservice", 'AT+QCFG="roamservice"')]:
        try:
            s[key] = m.cmd(cmd)
        except M.ATError as e:
            s[key] = [str(e)]
    try:
        s["mbn"] = M.active_mbn(m)
        s["apn"] = {str(cid): M.apn(m, cid) for cid in (1, 2, 3)}
    except M.ATError:
        pass
    return s


def status_rows(m):
    def safe(f, *a):
        try:
            return f(*a)
        except M.ATError as e:
            return f"ERR {e}"
    return [
        ("USB network mode", safe(m.query, 'AT+QCFG="usbnet"', "+QCFG:"), lambda v: str(v).endswith(",0")),
        ("Carrier profile", safe(M.active_mbn, m), lambda v: v == PROFILE),
        ("Profile auto-select", safe(m.query, 'AT+QMBNCFG="AutoSel"', "+QMBNCFG:"), lambda v: str(v).endswith(",0")),
        ("VoLTE (IMS) enabled, signed in", safe(m.query, 'AT+QCFG="ims"', "+QCFG:"), lambda v: '"ims",1,1' in str(v)),
        ("APN slot 1", safe(M.apn, m, 1), lambda v: v == APN),
        ("APN slot 2", safe(M.apn, m, 2), lambda v: v == APN),
        ("SIM", safe(m.query, "AT+CPIN?"), lambda v: v == "READY"),
        ("LTE registration", safe(m.query, "AT+CEREG?"), lambda v: M.parse_reg(v) in (1, 5)),
        ("Carrier", safe(m.query, "AT+COPS?"), None),
        ("Signal (CSQ, 10-31 good)", safe(m.query, "AT+CSQ"), None),
        ("Text storage", safe(m.query, "AT+CPMS?"), None),
        ("Data counter (sent,recv bytes)", safe(m.query, "AT+QGDCNT?"), None),
    ]


def print_status(m):
    ok = True
    for name, val, good in status_rows(m):
        if good is None:
            say(f"       {name:32} {val}")
            continue
        g = not str(val).startswith("ERR") and bool(good(val))
        ok &= g
        say(f"  {'OK ' if g else 'XX '}  {name:32} {val}")
    return ok


def check(port=None):
    ids, m = _open(port)
    try:
        say(f"Dongle {ids[0]:04x}:{ids[1]:04x} on {m.port.name}")
        if ids == M.DJI:
            say("Still in factory DJI mode: run `sudo smsgate dongle setup`.")
        return print_status(m)
    finally:
        m.close()


def wait_ready(m, timeout=300):
    say("Waiting for registration and VoLTE sign-in (usually 2-3 minutes)...")
    end = time.time() + timeout
    while time.time() < end:
        try:
            reg = M.parse_reg(m.query("AT+CEREG?"))
            ims = m.query('AT+QCFG="ims"', "+QCFG:") or ""
            volte = '"ims",1,1' in ims
            say(f"  {time.strftime('%H:%M:%S')}  LTE: {M.REG_TEXT.get(reg, reg)}   "
                f"VoLTE: {'signed in' if volte else 'not yet'}")
            if reg in (1, 5) and volte:
                return True
        except M.ATError:
            pass
        time.sleep(10)
    return False


def apply(port=None):
    ids, m = _open(port)
    say(f"Found dongle {ids[0]:04x}:{ids[1]:04x} on {m.port.name}")
    bp = backup_path()
    if not os.path.exists(bp):
        os.makedirs(os.path.dirname(bp), exist_ok=True)
        with open(bp, "w") as f:
            json.dump(snapshot(m, ids), f, indent=1, ensure_ascii=False)
        say(f"Saved the dongle's current settings to {bp} (used by `smsgate dongle revert`)")

    reboot = False
    if not (m.query('AT+QCFG="usbnet"', "+QCFG:") or "").endswith(",0"):
        say("Setting usbnet 0 (no USB network adapter)")
        m.cmd('AT+QCFG="usbnet",0')
        reboot = True
    if ids == M.DJI:
        say("Switching USB identity from DJI mode to Quectel EC25 (2c7c:0125)")
        m.cmd('AT+QCFG="usbid",11388,293')
        reboot = True
    if not (m.query('AT+QMBNCFG="AutoSel"', "+QMBNCFG:") or "").endswith(",0"):
        say("Turning off carrier-profile auto-select")
        m.cmd('AT+QMBNCFG="AutoSel",0')
    if M.active_mbn(m) != PROFILE:
        say(f"Loading carrier profile {PROFILE}")
        m.cmd('AT+QMBNCFG="Deactivate"', timeout=30, check=False)
        m.cmd(f'AT+QMBNCFG="Select","{PROFILE}"', timeout=30)
        reboot = True
    if not (m.query('AT+QCFG="ims"', "+QCFG:") or "").startswith('"ims",1'):
        say("Turning on VoLTE (IMS)")
        m.cmd('AT+QCFG="ims",1')
        reboot = True
    if not (m.query('AT+QCFG="roamservice"', "+QCFG:") or "").endswith(",2"):
        say("Allowing roaming")
        m.cmd('AT+QCFG="roamservice",2,1')

    if reboot:
        say("Restarting the module to apply (about 30 s)...")
        m.reboot()
        m = M.wait_for_modem(port)

    # Loading a profile resets the APNs, so set them after any restart.
    if M.apn(m, 1) != APN or M.apn(m, 2) != APN:
        say(f'Setting APN slots 1 and 2 to "{APN}" (no internet)')
        m.cmd("AT+CFUN=4", timeout=30)
        m.cmd(f'AT+QICSGP=1,3,"{APN}","","",0')
        m.cmd(f'AT+QICSGP=2,3,"{APN}","","",0')
        m.cmd("AT+CFUN=1", timeout=30)
    m.cmd('AT+CPMS="SM","SM","SM"')
    m.cmd("AT+CNMI=2,1,0,0,0")

    try:
        ready = wait_ready(m)
        say("")
        ok = print_status(m)
    finally:
        m.close()
    if ready and ok:
        say("\nDongle ready: registered, VoLTE signed in, texts will arrive.")
        return True
    say("\nNot fully ready yet. Check again in a few minutes with `sudo smsgate dongle check`.")
    return False


def revert(port=None):
    bp = backup_path()
    if not os.path.exists(bp):
        raise SystemExit(f"No saved settings at {bp}")
    with open(bp) as f:
        b = json.load(f)
    ids, m = _open(port)
    say(f"Restoring the dongle settings saved {b.get('time')}")
    if any(",1" in line for line in b.get("autosel", [])):
        m.cmd('AT+QMBNCFG="AutoSel",1')
    elif b.get("mbn"):
        m.cmd('AT+QMBNCFG="Deactivate"', timeout=30, check=False)
        m.cmd(f'AT+QMBNCFG="Select","{b["mbn"]}"', timeout=30)
    if any('"ims",0' in line for line in b.get("ims", [])):
        m.cmd('AT+QCFG="ims",0')
    if b.get("ids") == "2ca3:4006":
        say("Restoring DJI USB identity")
        m.cmd('AT+QCFG="usbid",11427,16390')
    say("Restarting the module...")
    m.reboot()
    m = M.wait_for_modem(port)
    try:
        apns = b.get("apn", {})
        m.cmd("AT+CFUN=4", timeout=30)
        for cid in ("1", "2"):
            if apns.get(cid) is not None:
                m.cmd(f'AT+QICSGP={cid},1,"{apns[cid]}","","",0')
        m.cmd("AT+CFUN=1", timeout=30)
        print_status(m)
    finally:
        m.close()
    return True
