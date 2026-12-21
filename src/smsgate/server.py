"""The gateway service: modem polling loop + web inbox.

- Polls the modem, saves each text to SQLite, then deletes it from the
  dongle (so SIM storage never fills up). Joins multi-part texts.
- Guards the no-data rule: APN slots 1 and 2 must be "ims"; fixes them if not.
- Web inbox with a login page and session cookie, mountable under a base path
  (e.g. /sms/) behind a reverse proxy. /healthz for update checks.
"""
import datetime as dt
import hashlib
import http.server
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from importlib import resources

from . import __version__, config as C, modem as M

log = logging.getLogger("smsgate")
APN = "ims"
PARTIAL_AFTER = 15 * 60        # save an incomplete multi-part text after 15 min
SESSION_DAYS = 90
COOKIE = "smsgate_session"
LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def now_utc():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class Gateway:
    def __init__(self, cfg):
        self.cfg = cfg
        self.db_path = cfg["storage"]["db"]
        self.status = {"started": now_utc(), "version": __version__}
        self.lock = threading.Lock()
        self.fails = {}                       # ip -> (count, locked_until)
        self.stop = threading.Event()
        self.init_db()

    # ------------------------------------------------------------ database
    def db(self):
        con = sqlite3.connect(self.db_path, timeout=10)
        con.row_factory = sqlite3.Row
        return con

    def init_db(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        with self.db() as con:
            con.executescript("""
            CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY, sender TEXT, sent_utc TEXT, received_utc TEXT,
                text TEXT, complete INTEGER DEFAULT 1, digest TEXT UNIQUE);
            CREATE TABLE IF NOT EXISTS parts(
                sender TEXT, ref INTEGER, total INTEGER, part INTEGER, text TEXT,
                sent_utc TEXT, first_seen REAL, PRIMARY KEY(sender, ref, total, part));
            CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, expires REAL);
            """)

    def save_message(self, con, sender, sent_utc, text, complete=True):
        digest = hashlib.sha256(f"{sender}|{sent_utc}|{text}".encode()).hexdigest()
        cur = con.execute(
            "INSERT OR IGNORE INTO messages(sender, sent_utc, received_utc, text, complete, digest)"
            " VALUES(?,?,?,?,?,?)", (sender, sent_utc, now_utc(), text, int(complete), digest))
        return cur.rowcount == 1

    # ------------------------------------------------------------ notifications
    def notify(self, sender, text):
        url = self.cfg["notify"].get("ntfy_url")
        if not url:
            return
        try:
            full = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(
                {"title": f"SMS from {sender}", "tags": "speech_balloon"})
            urllib.request.urlopen(urllib.request.Request(full, data=text.encode(), method="POST"),
                                   timeout=10).read()
        except Exception as e:
            log.warning("ntfy failed: %s", e)

    # ------------------------------------------------------------ modem
    def ensure_no_internet_apn(self, m):
        bad = [cid for cid in (1, 2) if M.apn(m, cid) != APN]
        if not bad:
            return False
        log.warning("APN slot(s) %s not '%s'; fixing", bad, APN)
        m.cmd("AT+CFUN=4", timeout=30)
        for cid in bad:
            m.cmd(f'AT+QICSGP={cid},3,"{APN}","","",0')
        m.cmd("AT+CFUN=1", timeout=30)
        return True

    def refresh_status(self, m):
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
        with self.lock:
            self.status.update(s)

    def poll_once(self, m):
        delete = self.cfg["modem"].get("delete_after_saving", True)
        new = []
        with self.db() as con:
            for storage in ("SM", "ME"):
                for idx, d in M.list_pdus(m, storage):
                    if d is None:
                        if delete:
                            m.cmd(f"AT+CMGD={idx}", check=False)
                        continue
                    if d["total"] and d["total"] > 1:
                        con.execute("INSERT OR IGNORE INTO parts VALUES(?,?,?,?,?,?,?)",
                                    (d["sender"], d["ref"], d["total"], d["part"], d["text"],
                                     d["sent_utc"], time.time()))
                    elif self.save_message(con, d["sender"], d["sent_utc"], d["text"]):
                        new.append((d["sender"], d["text"]))
                    con.commit()                      # saved before deleting from the dongle
                    if delete:
                        m.cmd(f"AT+CMGD={idx}", check=False)
            m.cmd('AT+CPMS="SM","SM","SM"')

            groups = con.execute("SELECT sender, ref, total, COUNT(*) n, MIN(first_seen) fs, MIN(sent_utc) st"
                                 " FROM parts GROUP BY sender, ref, total").fetchall()
            for g in groups:
                complete = g["n"] >= g["total"]
                if complete or time.time() - g["fs"] > PARTIAL_AFTER:
                    rows = con.execute("SELECT text FROM parts WHERE sender=? AND ref=? AND total=? ORDER BY part",
                                       (g["sender"], g["ref"], g["total"])).fetchall()
                    text = "".join(r["text"] for r in rows)
                    if not complete:
                        text += f"\n[only {g['n']} of {g['total']} parts arrived]"
                    if self.save_message(con, g["sender"], g["st"], text, complete):
                        new.append((g["sender"], text))
                    con.execute("DELETE FROM parts WHERE sender=? AND ref=? AND total=?",
                                (g["sender"], g["ref"], g["total"]))
                    con.commit()
        for sender, text in new:
            log.info("new text from %s", sender)
            self.notify(sender, text)

    def modem_loop(self):
        m, last_health = None, 0
        port = self.cfg["modem"].get("port")
        poll = float(self.cfg["modem"].get("poll_seconds", 10))
        while not self.stop.is_set():
            try:
                if m is None:
                    m = M.Modem(M.open_port(port))
                    m.cmd("AT")
                    m.cmd("AT+CMGF=0")
                    m.cmd("AT+CNMI=2,1,0,0,0")
                    m.cmd('AT+CPMS="SM","SM","SM"')
                    log.info("modem connected on %s", m.port.name)
                    with self.lock:
                        self.status["modem"] = m.port.name
                    last_health = 0
                if time.time() - last_health > 60:
                    if self.ensure_no_internet_apn(m):
                        with self.lock:
                            self.status["apn_fixed_at"] = now_utc()
                    self.refresh_status(m)
                    last_health = time.time()
                self.poll_once(m)
                with self.lock:
                    self.status["last_poll"] = now_utc()
                    self.status.pop("error", None)
            except Exception as e:
                log.warning("modem error: %s", e)
                with self.lock:
                    self.status["error"] = str(e)
                    self.status["modem"] = None
                if m:
                    m.close()
                m = None
                self.stop.wait(10)
                continue
            self.stop.wait(poll)
        if m:
            m.close()

    # ------------------------------------------------------------ sessions
    def new_session(self):
        token = secrets.token_urlsafe(32)
        with self.db() as con:
            con.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
            con.execute("INSERT INTO sessions VALUES(?, ?)",
                        (hashlib.sha256(token.encode()).hexdigest(), time.time() + SESSION_DAYS * 86400))
        return token

    def valid_session(self, token):
        if not token:
            return False
        with self.db() as con:
            row = con.execute("SELECT expires FROM sessions WHERE token_hash=?",
                              (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        return bool(row and row["expires"] > time.time())

    def end_session(self, token):
        if token:
            with self.db() as con:
                con.execute("DELETE FROM sessions WHERE token_hash=?",
                            (hashlib.sha256(token.encode()).hexdigest(),))


LOGIN_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-title" content="SMS">
<title>SMS inbox · sign in</title>
<style>
 :root{--bg:#f6f6f4;--card:#fff;--text:#1b1b1b;--muted:#6b6b6b;--line:#e3e3df;--accent:#1f6feb;--warn:#b35900}
 @media (prefers-color-scheme:dark){:root{--bg:#161616;--card:#202020;--text:#ececec;--muted:#9a9a9a;--line:#333;--accent:#6aa5ff;--warn:#f0a24a}}
 body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--text);
      font:16px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC","Segoe UI",sans-serif}
 form{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:24px;width:min(340px,90vw)}
 h1{font-size:20px;margin:0 0 16px} label{font-size:14px;color:var(--muted)}
 input{width:100%;box-sizing:border-box;font-size:17px;padding:12px;margin:6px 0 16px;border:1px solid var(--line);
       border-radius:10px;background:var(--bg);color:var(--text)}
 button{width:100%;font-size:17px;font-weight:600;padding:12px;border:0;border-radius:10px;background:var(--accent);color:#fff}
 .err{color:var(--warn);font-size:14px;margin:0 0 12px}
</style></head><body>
<form method="post" action="login"><h1>SMS inbox</h1>{error}
<label for="pw">Password</label>
<input id="pw" name="password" type="password" autocomplete="current-password" autofocus required>
<button type="submit">Sign in</button></form></body></html>"""


def make_handler(gw):
    base = gw.cfg["web"]["base_path"]

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "smsgate"

        def log_message(self, fmt, *args):
            log.debug("%s " + fmt, self.client_address[0], *args)

        # -------------------------------------------------- helpers
        def peer_is_local(self):
            return self.client_address[0] in LOOPBACK and not self.headers.get("X-Forwarded-For")

        def client_ip(self):
            peer = self.client_address[0]
            xff = self.headers.get("X-Forwarded-For")
            if peer in LOOPBACK and xff:                 # behind a local reverse proxy
                return xff.split(",")[0].strip()
            return peer

        def cookie_token(self):
            for part in self.headers.get("Cookie", "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == COOKIE:
                    return v
            return None

        def send(self, code, body=b"", ctype="application/json; charset=utf-8", headers=None):
            data = body if isinstance(body, bytes) else body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def redirect(self, where, headers=None):
            self.send(303, b"", "text/plain", {"Location": base + where, **(headers or {})})

        def route(self):
            path = urllib.parse.urlparse(self.path).path
            if base != "/" and path == base.rstrip("/"):
                return None                                  # needs trailing slash
            if not path.startswith(base):
                return False
            return path[len(base):]

        def cookie_header(self, value, max_age):
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "") == "https" else ""
            return f"{COOKIE}={value}; Path={base}; Max-Age={max_age}; HttpOnly; SameSite=Lax{secure}"

        # -------------------------------------------------- GET
        def do_GET(self):
            rel = self.route()
            if rel is None:
                return self.redirect("")
            if rel is False:
                return self.send(404, '{"error":"not found"}')
            if rel == "healthz":
                body = {"ok": True, "version": __version__}
                if self.peer_is_local():
                    with gw.lock:
                        body["status"] = dict(gw.status)
                return self.send(200, json.dumps(body, ensure_ascii=False))
            if rel == "login":
                return self.send(200, LOGIN_HTML.replace("{error}", ""), "text/html; charset=utf-8")

            authed = gw.valid_session(self.cookie_token())
            if rel in ("", "index.html"):
                if not authed:
                    return self.redirect("login")
                page = resources.files("smsgate").joinpath("inbox.html").read_bytes()
                return self.send(200, page, "text/html; charset=utf-8")
            if rel.startswith("api/"):
                if not authed:
                    return self.send(401, '{"error":"login required"}')
                if rel == "api/messages":
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    try:
                        after = int(q.get("after", ["0"])[0])
                    except ValueError:
                        after = 0
                    with gw.db() as con:
                        rows = con.execute("SELECT id, sender, sent_utc, received_utc, text, complete"
                                           " FROM messages WHERE id > ? ORDER BY id DESC LIMIT 500",
                                           (after,)).fetchall()
                    return self.send(200, json.dumps([dict(r) for r in rows], ensure_ascii=False))
                if rel == "api/status":
                    with gw.lock:
                        return self.send(200, json.dumps(gw.status, ensure_ascii=False))
            self.send(404, '{"error":"not found"}')

        do_HEAD = do_GET

        # -------------------------------------------------- POST
        def do_POST(self):
            rel = self.route()
            if rel == "logout":
                gw.end_session(self.cookie_token())
                return self.redirect("login", {"Set-Cookie": self.cookie_header("", 0)})
            if rel != "login":
                return self.send(404, '{"error":"not found"}')
            ip = self.client_ip()
            count, until = gw.fails.get(ip, (0, 0))
            if until > time.time():
                wait = int(until - time.time()) + 1
                msg = f'<p class="err">Too many attempts. Try again in {wait} s.</p>'
                return self.send(429, LOGIN_HTML.replace("{error}", msg), "text/html; charset=utf-8")
            length = min(int(self.headers.get("Content-Length") or 0), 4096)
            form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
            password = form.get("password", [""])[0]
            if password and C.check_password(password, gw.cfg["web"].get("password_hash", "")):
                gw.fails.pop(ip, None)
                token = gw.new_session()
                log.info("login from %s", ip)
                return self.redirect("", {"Set-Cookie": self.cookie_header(token, SESSION_DAYS * 86400)})
            count += 1
            gw.fails[ip] = (count, time.time() + min(2 ** count, 900) if count >= 5 else 0)
            log.warning("failed login from %s (%d)", ip, count)
            time.sleep(0.5)
            msg = '<p class="err">Wrong password.</p>'
            return self.send(401, LOGIN_HTML.replace("{error}", msg), "text/html; charset=utf-8")

    return Handler


def run(cfg):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not cfg["web"].get("password_hash"):
        raise SystemExit("No password set. Run: sudo smsgate setup   (or: sudo smsgate passwd)")
    gw = Gateway(cfg)
    t = threading.Thread(target=gw.modem_loop, daemon=True)
    t.start()
    host, port = cfg["web"]["listen"], int(cfg["web"]["port"])
    srv = http.server.ThreadingHTTPServer((host, port), make_handler(gw))
    log.info("smsgate %s: inbox on http://%s:%s%s (db %s)", __version__, host, port,
             cfg["web"]["base_path"], gw.db_path)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        gw.stop.set()
        srv.server_close()
        t.join(timeout=15)

