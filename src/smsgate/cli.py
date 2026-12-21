"""`smsgate` command line."""
import argparse
import getpass
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request

from . import REPO, __version__, config as C

IS_LINUX = sys.platform.startswith("linux")


# ---------------------------------------------------------------- helpers
def need_root():
    if IS_LINUX and os.geteuid() != 0:
        sys.exit("This needs root. Run it with sudo.")


def need_linux(what):
    if not IS_LINUX:
        sys.exit(f"`smsgate {what}` manages the Raspberry Pi service and only runs on Linux.")


def ask(prompt, default=None):
    suffix = f" [{default}]" if default not in (None, "") else ""
    try:
        ans = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        ans = ""
    return ans or (default if default is not None else "")


def yes(prompt, default=True):
    ans = ask(prompt + (" (Y/n)" if default else " (y/N)")).lower()
    return default if not ans else ans.startswith("y")


def choose_password(interactive):
    if not interactive:
        pw = secrets.token_urlsafe(12)
        print(f"Generated inbox password: {pw}")
        return pw
    while True:
        pw = getpass.getpass("Inbox password (leave empty to generate one): ")
        if not pw:
            pw = secrets.token_urlsafe(12)
            print(f"Generated password: {pw}   <- write this down")
            return pw
        if len(pw) < 8:
            print("Use at least 8 characters.")
            continue
        if getpass.getpass("Again: ") == pw:
            return pw
        print("They didn't match.")


def service(*args):
    if IS_LINUX:
        from . import system
        return system.systemctl(*args)


def service_active():
    if not IS_LINUX:
        return False
    from . import system
    return system.service_state() == "active"


def local_url(cfg, path=""):
    host = "127.0.0.1" if cfg["web"]["listen"] in ("0.0.0.0", "::", "127.0.0.1") else cfg["web"]["listen"]
    return f"http://{host}:{cfg['web']['port']}{cfg['web']['base_path']}{path}"


def public_urls(cfg):
    w = cfg["web"]
    ts_url = cfg.get("access", {}).get("url")
    if ts_url:
        return [ts_url]
    if w["listen"] in ("127.0.0.1", "::1"):
        return [f"(behind your reverse proxy) -> http://127.0.0.1:{w['port']}{w['base_path']}"]
    return [f"http://{socket.gethostname()}.local:{w['port']}{w['base_path']}"]


def healthz(cfg, timeout=3):
    try:
        with urllib.request.urlopen(local_url(cfg, "healthz"), timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None


def version_tuple(v):
    try:
        return tuple(int(x) for x in v.lstrip("v").split("."))
    except ValueError:
        return (0,)


def with_service_stopped(fn):
    """Dongle commands need the AT port, which the running service holds."""
    was = service_active()
    if was:
        print("Pausing the smsgate service while talking to the dongle...")
        service("stop", "smsgate")
        time.sleep(2)
    try:
        return fn()
    finally:
        if was:
            service("start", "smsgate")
            print("smsgate service resumed.")


# ---------------------------------------------------------------- commands
def cmd_version(a):
    print(f"smsgate {__version__}")


def cmd_serve(a):
    from .server import run
    run(C.load(a.config))


def cmd_setup(a):
    need_linux("setup")
    need_root()
    from . import dongle, system
    interactive = sys.stdin.isatty() and not a.yes
    first_time = not os.path.exists(C.CONFIG_PATH)
    cfg = C.load()
    print(f"smsgate {__version__} setup{' (first run)' if first_time else ' (updating settings)'}\n")

    print("1/6  Mobile-data safeguards (block cellular network drivers, ModemManager)...")
    system.install_safeguards()
    gid = system.ensure_user_and_dirs()

    print("\n2/6  Inbox password")
    if a.password:
        cfg["web"]["password_hash"] = C.hash_password(a.password)
    elif first_time or not cfg["web"]["password_hash"] or (interactive and yes("Change the password?", False)):
        cfg["web"]["password_hash"] = C.hash_password(choose_password(interactive))
    else:
        print("     keeping the current password")

    print("\n3/6  Web address")
    w = cfg["web"]
    if a.listen:
        w["listen"] = "127.0.0.1" if a.listen == "local" else "0.0.0.0"
    elif interactive:
        print("     a) Open on your home network (http://<pi>.local:PORT)")
        print("     b) Only behind a reverse proxy on this Pi (Caddy, Tailscale serve...)")
        choice = ask("     Choose a or b", "b" if w["listen"] == "127.0.0.1" else "a").lower()
        w["listen"] = "127.0.0.1" if choice.startswith("b") else "0.0.0.0"
    w["port"] = int(a.port or (ask("     Port", w["port"]) if interactive else w["port"]))
    w["base_path"] = C.normalize_base(a.base_path or (ask("     URL path (e.g. /sms when sharing the Pi "
                                                           "with other services)", w["base_path"])
                                                       if interactive else w["base_path"]))

    print("\n4/6  Phone access over HTTPS (needed for the iPhone app and notifications)")
    access = cfg.setdefault("access", {})
    if a.tailscale:
        access["tailscale"] = a.tailscale
    elif interactive:
        print("     a) Tailscale, private: only your devices running Tailscale can open it (recommended)")
        print("     b) Tailscale Funnel, public: anyone with the link reaches the login page")
        print("     c) None: home network only, no HTTPS (notifications won't work on iPhone)")
        cur = {"serve": "a", "funnel": "b"}.get(access.get("tailscale"), "a")
        access["tailscale"] = {"a": "serve", "b": "funnel"}.get(ask("     Choose a, b or c", cur).lower()[:1], "none")
    if access.get("tailscale") in ("serve", "funnel"):
        w["listen"] = "127.0.0.1"           # only reachable through Tailscale
        from . import tailscale
        url = tailscale.configure(access["tailscale"], w["port"], w["base_path"], interactive)
        if url:
            access["url"] = url

    print("\n5/6  Sending and ntfy (optional)")
    m = cfg["modem"]
    if a.no_sending:
        m["allow_sending"] = False
    elif interactive:
        m["allow_sending"] = yes("     Allow sending texts from the app? (roaming texts may cost money)",
                                 bool(m.get("allow_sending", True)))
        if m["allow_sending"]:
            m["max_sends_per_hour"] = int(ask("     Max texts per hour (0 = no limit; also adjustable in the app)",
                                              m.get("max_sends_per_hour", 0)))
    if a.ntfy_url is not None:
        cfg["notify"]["ntfy_url"] = a.ntfy_url
    elif interactive:
        print("     ntfy push: https://ntfy.sh/<long-random-topic>. Anyone who knows the topic can read")
        print("     your texts, so make it long and random. Leave empty for none.")
        cfg["notify"]["ntfy_url"] = ask("     ntfy URL", cfg["notify"]["ntfy_url"])

    C.save(cfg, group_readable_gid=gid)
    system.install_unit()
    print(f"     saved {C.CONFIG_PATH}")

    print("\n6/6  Dongle")
    if a.skip_dongle:
        print("     skipped (run `sudo smsgate dongle setup` later)")
    elif dongle.present() is None:
        print("     No dongle found. Plug it in (USB data cable), then run: sudo smsgate dongle setup")
    else:
        service("stop", "smsgate")
        time.sleep(1)
        dongle.apply(cfg["modem"]["port"])

    service("restart", "smsgate")
    h = None
    for _ in range(20):                     # a Pi Zero needs several seconds to start Python
        time.sleep(1.5)
        h = healthz(cfg)
        if h:
            break
    print("\n" + ("smsgate is running." if h else "smsgate didn't respond yet; check: journalctl -u smsgate -e"))
    for u in public_urls(cfg):
        print(f"  Inbox: {u}")
    print("  Status: sudo smsgate status    Logs: journalctl -u smsgate -f")


def cmd_status(a):
    cfg = C.load(a.config)
    print(f"smsgate {__version__}")
    if IS_LINUX:
        from . import system
        print(f"  service:  {system.service_state()}")
    print(f"  config:   {C.CONFIG_PATH if os.path.exists(C.CONFIG_PATH) else 'not set up (run: sudo smsgate setup)'}")
    for u in public_urls(cfg):
        print(f"  app:      {u}")
    h = healthz(cfg)
    if not h:
        print("  gateway:  not responding")
        print("  (for the dongle alone: sudo smsgate dongle check)")
        return 1
    s = h.get("status", {})
    if s.get("error") or not s.get("modem"):
        print(f"  dongle:   NOT CONNECTED  {s.get('error', '')}")
        return 1
    csq = (s.get("csq") or "").split(",")[0]
    print(f"  dongle:   {s.get('modem')}")
    print(f"  network:  {s.get('registration')}  {s.get('cops', '')}  signal {csq}/31")
    print(f"  VoLTE:    {'signed in' if s.get('volte') else 'NOT signed in (texts will not arrive)'}")
    print(f"  storage:  {s.get('cpms')}")
    print(f"  data:     {s.get('bytes')} bytes sent,received (VoLTE signaling only)")
    print(f"  checked:  {s.get('checked')}   last poll: {s.get('last_poll')}")
    if s.get("apn_fixed_at"):
        print(f"  NOTE: an APN was found changed and reset to 'ims' at {s['apn_fixed_at']}")
    return 0 if s.get("registered") and s.get("volte") else 1


def cmd_texts(a):
    cfg = C.load(a.config)
    db = cfg["storage"]["db"]
    if not os.path.exists(db):
        sys.exit(f"No database yet at {db}")
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = con.execute("SELECT sent_utc, sender, text, complete FROM messages ORDER BY id DESC LIMIT ?",
                       (a.n,)).fetchall()
    for sent, sender, text, complete in reversed(rows):
        print(f"\n[{sent}] {sender}{'' if complete else '  (incomplete)'}\n{text}")
    print(f"\n{len(rows)} text(s)")


def cmd_passwd(a):
    if IS_LINUX:
        need_root()
    cfg = C.load(a.config)
    cfg["web"]["password_hash"] = C.hash_password(choose_password(sys.stdin.isatty()))
    gid = None
    if IS_LINUX:
        import grp
        try:
            gid = grp.getgrnam("smsgate").gr_gid
        except KeyError:
            pass
    C.save(cfg, a.config, group_readable_gid=gid)
    db = cfg["storage"]["db"]
    if os.path.exists(db):
        with sqlite3.connect(db) as con:
            con.execute("DELETE FROM sessions")
            try:
                con.execute("DELETE FROM settings WHERE key='password_hash'")   # set from the app
            except sqlite3.OperationalError:
                pass
    print("Password changed; everyone has been signed out.")
    if service_active():
        service("restart", "smsgate")


def cmd_dongle(a):
    from . import dongle
    if IS_LINUX and a.action != "check":
        need_root()
    port = C.load(a.config)["modem"]["port"]
    fn = {"check": dongle.check, "setup": dongle.apply, "revert": dongle.revert}[a.action]
    ok = with_service_stopped(lambda: fn(port))
    return 0 if ok else 1


def latest_release():
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/releases/latest",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "smsgate"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)["tag_name"]


def pip_install(tag):
    url = f"https://github.com/{REPO}/archive/refs/tags/{tag}.tar.gz"
    return subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--upgrade",
                           "--disable-pip-version-check", url]).returncode == 0


def cmd_update(a):
    need_linux("update")
    need_root()
    current = __version__
    try:
        target = a.to or latest_release()
    except Exception as e:
        sys.exit(f"Couldn't reach GitHub to check for updates: {e}")
    if version_tuple(target) == version_tuple(current) and not a.force:
        print(f"Already up to date (smsgate {current}).")
        return 0
    if a.check:
        print(f"Update available: {current} -> {target}")
        return 0
    print(f"Updating smsgate {current} -> {target} ...")
    if not pip_install(target):
        sys.exit("Download/install failed; nothing changed.")
    cfg = C.load()
    service("restart", "smsgate")
    for _ in range(15):
        time.sleep(2)
        h = healthz(cfg)
        if h and version_tuple(h.get("version", "")) == version_tuple(target):
            print(f"Updated to {target}; service is running.")
            print("If the release notes mention new options, run `sudo smsgate setup` to review them.")
            return 0
    print(f"The new version didn't start properly; rolling back to {current} ...")
    if pip_install(f"v{current}"):
        service("restart", "smsgate")
        print(f"Rolled back to {current}. See: journalctl -u smsgate -e")
    else:
        print("Rollback download failed too. See: journalctl -u smsgate -e")
    return 1


def cmd_uninstall(a):
    need_linux("uninstall")
    need_root()
    from . import system
    if sys.stdin.isatty() and not a.yes:
        what = "the program, its settings and ALL saved texts" if a.purge else \
            "the program (settings and saved texts are kept)"
        if not yes(f"Remove {what}?", False):
            return 1
    if a.restore_dongle:
        from . import dongle
        with_service_stopped(lambda: dongle.revert(C.load()["modem"]["port"]))
    cfg = C.load()
    from . import tailscale
    tailscale.remove(cfg.get("access", {}).get("tailscale"), cfg["web"]["base_path"])
    system.remove_unit()
    system.remove_safeguards()
    if a.purge:
        import shutil
        shutil.rmtree(system.CONF_DIR, ignore_errors=True)
        shutil.rmtree(system.STATE_DIR, ignore_errors=True)
        subprocess.run(["userdel", system.USER], stderr=subprocess.DEVNULL)
    if os.path.islink(system.BIN_LINK):
        os.remove(system.BIN_LINK)
    import shutil
    shutil.rmtree(os.path.dirname(system.VENV), ignore_errors=True)
    print("smsgate removed." + ("" if a.purge else
          f" Settings kept in {system.CONF_DIR}, texts in {system.STATE_DIR}."))
    return 0


# ---------------------------------------------------------------- main
def main(argv=None):
    p = argparse.ArgumentParser(prog="smsgate", description="SMS gateway for the DJI Cellular Dongle.")
    p.add_argument("--config", help=f"config file (default {C.CONFIG_PATH})")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("setup", help="first-run setup / change settings (sudo)")
    s.add_argument("--yes", action="store_true", help="non-interactive, keep defaults")
    s.add_argument("--password", help="set the inbox password (avoid: ends up in shell history)")
    s.add_argument("--listen", choices=["network", "local"], help="network = whole LAN, local = behind a proxy")
    s.add_argument("--port", type=int)
    s.add_argument("--base-path", help="URL path, e.g. /sms")
    s.add_argument("--ntfy-url")
    s.add_argument("--skip-dongle", action="store_true")
    s.add_argument("--tailscale", choices=["serve", "funnel", "none"], help="HTTPS phone access via Tailscale")
    s.add_argument("--no-sending", action="store_true", help="disable sending texts from the app")
    s.set_defaults(fn=cmd_setup)

    sub.add_parser("serve", help="run the gateway (used by systemd)").set_defaults(fn=cmd_serve)
    sub.add_parser("status", help="service, dongle, network and VoLTE status").set_defaults(fn=cmd_status)
    t = sub.add_parser("texts", help="print the latest saved texts")
    t.add_argument("-n", type=int, default=10)
    t.set_defaults(fn=cmd_texts)
    sub.add_parser("passwd", help="change the inbox password (sudo)").set_defaults(fn=cmd_passwd)

    d = sub.add_parser("dongle", help="modem setup/check/revert")
    d.add_argument("action", choices=["check", "setup", "revert"])
    d.set_defaults(fn=cmd_dongle)

    u = sub.add_parser("update", help="install the latest release (sudo)")
    u.add_argument("--check", action="store_true", help="only say whether an update exists")
    u.add_argument("--to", help="install a specific release tag, e.g. v0.1.0")
    u.add_argument("--force", action="store_true", help="reinstall even if up to date")
    u.set_defaults(fn=cmd_update)

    x = sub.add_parser("uninstall", help="remove smsgate (sudo)")
    x.add_argument("--purge", action="store_true", help="also delete settings and saved texts")
    x.add_argument("--restore-dongle", action="store_true", help="put the dongle's original settings back first")
    x.add_argument("--yes", action="store_true")
    x.set_defaults(fn=cmd_uninstall)

    sub.add_parser("version", help="print the version").set_defaults(fn=cmd_version)

    a = p.parse_args(argv)
    if a.config:
        C.CONFIG_PATH = a.config
    try:
        sys.exit(a.fn(a) or 0)
    except PermissionError as e:
        # settings and texts are readable only by root and the service
        sys.exit(f"Permission denied: {e.filename}\nRun it with sudo:  sudo smsgate {' '.join(argv or sys.argv[1:])}")


if __name__ == "__main__":
    main()
