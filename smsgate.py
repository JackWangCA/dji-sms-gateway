#!/usr/bin/env python3
"""SMS gateway for the DJI Cellular Dongle.

- Polls the modem over AT commands, saves each text to SQLite, then deletes it
  from the SIM/dongle (so the 40-slot SIM storage never fills up).
- Joins multi-part texts, even when parts arrive across several polls.
- Guards the no-data rule: if an APN slot is ever not "ims", it fixes it.
- Serves a password-protected inbox (HTTP Basic auth) and a JSON API.
- Optional ntfy push (NTFY_URL).

Standard library only on the Pi. Configuration via environment
(/etc/smsgate.env when run by systemd):
  SMSGATE_PASSWORD   required: inbox password (any user name)
  SMSGATE_PORT       AT port (default /dev/dongle-at, else raw USB via pyusb)
  SMSGATE_DB         default /var/lib/smsgate/sms.db
  SMSGATE_LISTEN     default 0.0.0.0:8080
  SMSGATE_POLL       seconds between polls, default 10
  SMSGATE_DELETE     1 (default) = delete texts from the dongle once saved
  NTFY_URL           optional, e.g. https://ntfy.sh/<long-random-topic>
"""
import base64
import datetime as dt
import hashlib
import hmac
import http.server
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import modem as M  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PASSWORD = os.environ.get("SMSGATE_PASSWORD", "")
DB_PATH = os.environ.get("SMSGATE_DB", "/var/lib/smsgate/sms.db")
LISTEN = os.environ.get("SMSGATE_LISTEN", "0.0.0.0:8080")
POLL = float(os.environ.get("SMSGATE_POLL", "10"))
DELETE = os.environ.get("SMSGATE_DELETE", "1") == "1"
NTFY_URL = os.environ.get("NTFY_URL", "")
APN = "ims"
PARTIAL_AFTER = 15 * 60      # save an incomplete multi-part text after 15 min

log = logging.getLogger("smsgate")
STATUS = {"started": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
STATUS_LOCK = threading.Lock()


def now_utc():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- database
def db():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS messages(
            id INTEGER PRIMARY KEY, sender TEXT, sent_utc TEXT, received_utc TEXT,
            text TEXT, complete INTEGER DEFAULT 1, digest TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS parts(
            sender TEXT, ref INTEGER, total INTEGER, part INTEGER, text TEXT,
            sent_utc TEXT, first_seen REAL, PRIMARY KEY(sender, ref, total, part));
        """)


def save_message(con, sender, sent_utc, text, complete=True):
    digest = hashlib.sha256(f"{sender}|{sent_utc}|{text}".encode()).hexdigest()
    cur = con.execute("INSERT OR IGNORE INTO messages(sender, sent_utc, received_utc, text, complete, digest)"
                      " VALUES(?,?,?,?,?,?)", (sender, sent_utc, now_utc(), text, int(complete), digest))
    return cur.rowcount == 1


# ---------------------------------------------------------------- notifications
def notify(sender, text):
    if not NTFY_URL:
        return
    try:
        url = NTFY_URL + ("&" if "?" in NTFY_URL else "?") + urllib.parse.urlencode(
            {"title": f"SMS from {sender}", "tags": "speech_balloon"})
        req = urllib.request.Request(url, data=text.encode("utf-8"), method="POST")
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:
        log.warning("ntfy failed: %s", e)


# ---------------------------------------------------------------- modem loop
def ensure_no_internet_apn(m):
    """Keep APN slots 1 and 2 on 'ims' (no internet path). Returns True if it had to fix."""
    bad = [cid for cid in (1, 2) if M.apn(m, cid) != APN]
    if not bad:
        return False
    log.warning("APN slot(s) %s not '%s'; fixing", bad, APN)
    m.cmd("AT+CFUN=4", timeout=30)
    for cid in bad:
        m.cmd(f'AT+QICSGP={cid},3,"{APN}","","",0')
    m.cmd("AT+CFUN=1", timeout=30)
    return True


def refresh_status(m):
    s = {}
    for key, cmd, prefix in [("cereg", "AT+CEREG?", None), ("ims", 'AT+QCFG="ims"', "+QCFG:"),
                             ("csq", "AT+CSQ", None), ("cops", "AT+COPS?", None),
                             ("cpms", "AT+CPMS?", None), ("bytes", "AT+QGDCNT?", None)]:
        try:
            s[key] = m.query(cmd, prefix)
        except M.ATError as e:
            s[key] = f"error: {e}"
    reg = M.parse_reg(s.get("cereg"))
    s["registered"] = reg in (1, 5)
    s["registration"] = M.REG_TEXT.get(reg, str(reg))
    s["volte"] = '"ims",1,1' in (s.get("ims") or "")
    s["checked"] = now_utc()
    with STATUS_LOCK:
        STATUS.update(s)


def poll_once(m):
    new = []
    with db() as con:
        for storage in ("SM", "ME"):
            for idx, d in M.list_pdus(m, storage):
                if d is None:            # not a deliverable text (e.g. status report)
                    if DELETE:
                        m.cmd(f"AT+CMGD={idx}", check=False)
                    continue
                if d["total"] and d["total"] > 1:
                    con.execute("INSERT OR IGNORE INTO parts VALUES(?,?,?,?,?,?,?)",
                                (d["sender"], d["ref"], d["total"], d["part"], d["text"], d["sent_utc"], time.time()))
                elif save_message(con, d["sender"], d["sent_utc"], d["text"]):
                    new.append((d["sender"], d["text"]))
                con.commit()                     # saved before deleting from the dongle
                if DELETE:
                    m.cmd(f"AT+CMGD={idx}", check=False)
        m.cmd('AT+CPMS="SM","SM","SM"')

        # assemble multi-part texts
        groups = con.execute("SELECT sender, ref, total, COUNT(*) n, MIN(first_seen) fs, MIN(sent_utc) st"
                             " FROM parts GROUP BY sender, ref, total").fetchall()
        for g in groups:
            complete = g["n"] >= g["total"]
            if complete or time.time() - g["fs"] > PARTIAL_AFTER:
                rows = con.execute("SELECT part, text FROM parts WHERE sender=? AND ref=? AND total=? ORDER BY part",
                                   (g["sender"], g["ref"], g["total"])).fetchall()
                text = "".join(r["text"] for r in rows)
                if not complete:
                    text += f"\n[only {g['n']} of {g['total']} parts arrived]"
                if save_message(con, g["sender"], g["st"], text, complete):
                    new.append((g["sender"], text))
                con.execute("DELETE FROM parts WHERE sender=? AND ref=? AND total=?",
                            (g["sender"], g["ref"], g["total"]))
                con.commit()
    for sender, text in new:
        log.info("new text from %s: %s", sender, text[:60].replace("\n", " "))
        notify(sender, text)
    return len(new)


def modem_loop(stop):
    m, last_health = None, 0
    while not stop.is_set():
        try:
            if m is None:
                m = M.Modem(M.open_port())
                m.cmd("AT")
                m.cmd("AT+CMGF=0")
                m.cmd("AT+CNMI=2,1,0,0,0")
                m.cmd('AT+CPMS="SM","SM","SM"')
                log.info("modem connected on %s", m.port.name)
                with STATUS_LOCK:
                    STATUS["modem"] = m.port.name
            if time.time() - last_health > 60:
                if ensure_no_internet_apn(m):
                    with STATUS_LOCK:
                        STATUS["apn_fixed_at"] = now_utc()
                refresh_status(m)
                last_health = time.time()
            poll_once(m)
            with STATUS_LOCK:
                STATUS["last_poll"] = now_utc()
                STATUS.pop("error", None)
        except Exception as e:
            log.warning("modem error: %s", e)
            with STATUS_LOCK:
                STATUS["error"] = str(e)
                STATUS["modem"] = None
            if m:
                m.close()
            m = None
            stop.wait(10)
            continue
        stop.wait(POLL)
    if m:
        m.close()


# ---------------------------------------------------------------- web
FAILS = {}            # ip -> (count, until)
FAILS_LOCK = threading.Lock()


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "smsgate"

    def log_message(self, fmt, *args):
        log.debug("%s " + fmt, self.client_address[0], *args)

    def _authorized(self):
        ip = self.client_address[0]
        with FAILS_LOCK:
            count, until = FAILS.get(ip, (0, 0))
            if until > time.time():
                return None                       # locked out
        hdr = self.headers.get("Authorization", "")
        ok = False
        if hdr.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(hdr[6:]).decode("utf-8").partition(":")
                ok = hmac.compare_digest(pw.encode(), PASSWORD.encode())
            except Exception:
                ok = False
        with FAILS_LOCK:
            if ok:
                FAILS.pop(ip, None)
            elif hdr:
                count += 1
                FAILS[ip] = (count, time.time() + min(2 ** count, 900) if count >= 5 else 0)
        return ok

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        auth = self._authorized()
        if auth is None:
            return self._send(429, '{"error":"too many attempts, try later"}')
        if not auth:
            return self._send(401, '{"error":"login required"}',
                              extra={"WWW-Authenticate": 'Basic realm="SMS inbox", charset="UTF-8"'})
        url = urllib.parse.urlparse(self.path)
        if url.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "inbox.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if url.path == "/api/messages":
            q = urllib.parse.parse_qs(url.query)
            after = int(q.get("after", ["0"])[0])
            with db() as con:
                rows = con.execute("SELECT id, sender, sent_utc, received_utc, text, complete FROM messages"
                                   " WHERE id > ? ORDER BY id DESC LIMIT 500", (after,)).fetchall()
            return self._send(200, json.dumps([dict(r) for r in rows], ensure_ascii=False))
        if url.path == "/api/status":
            with STATUS_LOCK:
                return self._send(200, json.dumps(STATUS, ensure_ascii=False))
        self._send(404, '{"error":"not found"}')


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not PASSWORD:
        sys.exit("Set SMSGATE_PASSWORD (see /etc/smsgate.env)")
    init_db()
    stop = threading.Event()
    t = threading.Thread(target=modem_loop, args=(stop,), daemon=True)
    t.start()
    host, _, port = LISTEN.rpartition(":")
    srv = http.server.ThreadingHTTPServer((host or "0.0.0.0", int(port)), Handler)
    log.info("inbox on http://%s:%s  (db %s, delete=%s)", host, port, DB_PATH, DELETE)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        srv.server_close()
        t.join(timeout=15)


if __name__ == "__main__":
    main()
