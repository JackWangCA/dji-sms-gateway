"""SQLite storage: messages, conversations, outgoing queue, push subscriptions, sessions."""
import datetime as dt
import hashlib
import os
import re
import secrets
import sqlite3
import time

SESSION_DAYS = 90


def now_utc():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- text helpers
CODE_KEYWORD = re.compile(r"(验证码|校验码|动态码|确认码|动态密码|安全码|code|otp|passcode|pin\b)", re.I)
CODE_NEAR = re.compile(r"(?:验证码|校验码|动态码|确认码|动态密码|安全码|code|otp|passcode)[^\d]{0,12}?(\d{4,8})(?!\d)", re.I)
CODE_ANY = re.compile(r"(?<![\d+])(\d{4,8})(?!\d)")
HOTLINE = re.compile(r"^(95|10|400|800)\d+$")
BRAND = re.compile(r"^\s*【([^】]{1,20})】|【([^】]{1,20})】\s*$")


def extract_code(text):
    """Best-guess verification code in a text, or None."""
    if not text or not CODE_KEYWORD.search(text):
        return None
    m = CODE_NEAR.search(text)
    if m:
        return m.group(1)
    for m in CODE_ANY.finditer(text):
        v = m.group(1)
        if not HOTLINE.match(v) or len(v) == 6:
            return v
    return None


def brand(text):
    m = BRAND.search(text or "")
    return (m.group(1) or m.group(2)).strip() if m else None


def peer_key(address):
    """Conversation key: +86 numbers and their national form are the same peer."""
    a = re.sub(r"[\s\-()]", "", address or "")
    if a.startswith("+86"):
        a = a[3:]
    elif a.startswith("0086"):
        a = a[4:]
    return a or "?"


def reply_address(peer):
    """Address to send a reply to a conversation."""
    if re.fullmatch(r"1[3-9]\d{9}", peer):     # Chinese mobile number
        return "+86" + peer
    return peer


# ---------------------------------------------------------------- store
class Store:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.migrate()

    def db(self):
        con = sqlite3.connect(self.path, timeout=10)
        con.row_factory = sqlite3.Row
        return con

    def migrate(self):
        with self.db() as con:
            con.executescript("""
            CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY, sender TEXT, sent_utc TEXT, received_utc TEXT,
                text TEXT, complete INTEGER DEFAULT 1, digest TEXT UNIQUE);
            CREATE TABLE IF NOT EXISTS parts(
                sender TEXT, ref INTEGER, total INTEGER, part INTEGER, text TEXT,
                sent_utc TEXT, first_seen REAL, PRIMARY KEY(sender, ref, total, part));
            CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, expires REAL);
            CREATE TABLE IF NOT EXISTS conversations(
                peer TEXT PRIMARY KEY, name TEXT, pinned INTEGER DEFAULT 0, muted INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS passkeys(
                id TEXT PRIMARY KEY, rp_id TEXT, alg INTEGER, public_key BLOB,
                sign_count INTEGER DEFAULT 0, name TEXT, created REAL, last_used REAL);
            CREATE TABLE IF NOT EXISTS push_subs(
                endpoint TEXT PRIMARY KEY, p256dh TEXT, auth TEXT, created REAL,
                hide_content INTEGER DEFAULT 0, label TEXT);
            """)
            cols = {r[1] for r in con.execute("PRAGMA table_info(messages)")}
            upgrading = "direction" not in cols
            for col, ddl in [("direction", "TEXT DEFAULT 'in'"), ("peer", "TEXT"),
                             ("status", "TEXT DEFAULT 'received'"), ("read", "INTEGER DEFAULT 0"),
                             ("error", "TEXT"), ("code", "TEXT")]:
                if col not in cols:
                    con.execute(f"ALTER TABLE messages ADD COLUMN {col} {ddl}")
            if upgrading:                       # rows from v0.1: mark read, fill peer and code
                for r in con.execute("SELECT id, sender, text FROM messages").fetchall():
                    con.execute("UPDATE messages SET peer=?, code=?, read=1 WHERE id=?",
                                (peer_key(r["sender"]), extract_code(r["text"]), r["id"]))
            con.execute("CREATE INDEX IF NOT EXISTS messages_peer ON messages(peer, id)")
            con.execute("CREATE INDEX IF NOT EXISTS messages_status ON messages(status)")

    # ------------------------------------------------------------ incoming
    def add_incoming(self, con, sender, sent_utc, text, complete=True):
        """Insert a received text. Returns its row dict, or None if it was a duplicate."""
        digest = hashlib.sha256(f"{sender}|{sent_utc}|{text}".encode()).hexdigest()
        cur = con.execute(
            "INSERT OR IGNORE INTO messages(sender, peer, sent_utc, received_utc, text, complete, digest,"
            " direction, status, read, code) VALUES(?,?,?,?,?,?,?,'in','received',0,?)",
            (sender, peer_key(sender), sent_utc, now_utc(), text, int(complete), digest, extract_code(text)))
        if cur.rowcount != 1:
            return None
        return dict(con.execute("SELECT * FROM messages WHERE id=?", (cur.lastrowid,)).fetchone())

    # ------------------------------------------------------------ outgoing
    def queue_outgoing(self, to, text):
        with self.db() as con:
            cur = con.execute(
                "INSERT INTO messages(sender, peer, sent_utc, received_utc, text, complete, digest, direction,"
                " status, read) VALUES(?,?,?,?,?,1,?,'out','queued',1)",
                (to, peer_key(to), now_utc(), now_utc(), text, "out:" + secrets.token_hex(16)))
            return cur.lastrowid

    def queued(self):
        with self.db() as con:
            return [dict(r) for r in con.execute(
                "SELECT * FROM messages WHERE direction='out' AND status='queued' ORDER BY id")]

    def set_status(self, mid, status, error=None):
        with self.db() as con:
            if status == "sent":
                con.execute("UPDATE messages SET status=?, error=NULL, sent_utc=? WHERE id=?",
                            (status, now_utc(), mid))
            else:
                con.execute("UPDATE messages SET status=?, error=? WHERE id=?", (status, error, mid))

    def retry(self, mid):
        with self.db() as con:
            return con.execute("UPDATE messages SET status='queued', error=NULL"
                               " WHERE id=? AND direction='out' AND status='failed'", (mid,)).rowcount

    def sends_last_hour(self):
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).isoformat(timespec="seconds")
        with self.db() as con:
            return con.execute("SELECT COUNT(*) FROM messages WHERE direction='out' AND received_utc > ?",
                               (cutoff,)).fetchone()[0]

    # ------------------------------------------------------------ conversations
    def conversations(self, q=None):
        with self.db() as con:
            rows = con.execute("""
                SELECT m.peer, COUNT(*) n, MAX(m.id) last_id,
                       SUM(CASE WHEN m.direction='in' AND m.read=0 THEN 1 ELSE 0 END) unread,
                       c.name, COALESCE(c.pinned,0) pinned, COALESCE(c.muted,0) muted
                FROM messages m LEFT JOIN conversations c ON c.peer = m.peer
                GROUP BY m.peer""").fetchall()
            out = []
            for r in rows:
                last = con.execute("SELECT * FROM messages WHERE id=?", (r["last_id"],)).fetchone()
                last_in = con.execute("SELECT sender, text FROM messages WHERE peer=? AND direction='in'"
                                      " ORDER BY id DESC LIMIT 1", (r["peer"],)).fetchone()
                auto = brand(last_in["text"]) if last_in else None
                item = {
                    "peer": r["peer"], "name": r["name"], "auto_name": auto,
                    "display": r["name"] or auto or (last_in["sender"] if last_in else r["peer"]),
                    "address": last_in["sender"] if last_in else r["peer"],
                    "count": r["n"], "unread": r["unread"], "pinned": bool(r["pinned"]),
                    "muted": bool(r["muted"]), "last_text": last["text"], "last_at": last["sent_utc"],
                    "last_direction": last["direction"], "last_status": last["status"],
                    "last_code": last["code"], "last_id": r["last_id"],
                }
                out.append(item)
            if q:
                ql = q.lower()
                hits = {r[0] for r in con.execute("SELECT DISTINCT peer FROM messages WHERE text LIKE ?",
                                                  (f"%{q}%",))}
                out = [c for c in out if c["peer"] in hits or ql in (c["display"] or "").lower()
                       or ql in c["peer"].lower()]
        out.sort(key=lambda c: (not c["pinned"], -c["last_id"]))
        return out

    def messages(self, peer, before=None, limit=200):
        with self.db() as con:
            if before:
                rows = con.execute("SELECT * FROM messages WHERE peer=? AND id<? ORDER BY id DESC LIMIT ?",
                                   (peer, before, limit))
            else:
                rows = con.execute("SELECT * FROM messages WHERE peer=? ORDER BY id DESC LIMIT ?", (peer, limit))
            return [dict(r) for r in rows][::-1]

    def conversation_meta(self, peer):
        with self.db() as con:
            r = con.execute("SELECT * FROM conversations WHERE peer=?", (peer,)).fetchone()
            return dict(r) if r else {"peer": peer, "name": None, "pinned": 0, "muted": 0}

    def mark_read(self, peer):
        with self.db() as con:
            return con.execute("UPDATE messages SET read=1 WHERE peer=? AND read=0", (peer,)).rowcount

    def mark_all_read(self):
        with self.db() as con:
            return con.execute("UPDATE messages SET read=1 WHERE read=0").rowcount

    def update_conversation(self, peer, **fields):
        allowed = {k: v for k, v in fields.items() if k in ("name", "pinned", "muted")}
        if not allowed:
            return
        with self.db() as con:
            con.execute("INSERT OR IGNORE INTO conversations(peer) VALUES(?)", (peer,))
            for k, v in allowed.items():
                if k == "name":
                    v = (str(v).strip()[:60] or None) if v is not None else None
                else:
                    v = 1 if v else 0
                con.execute(f"UPDATE conversations SET {k}=? WHERE peer=?", (v, peer))

    def delete_conversation(self, peer):
        with self.db() as con:
            n = con.execute("DELETE FROM messages WHERE peer=?", (peer,)).rowcount
            con.execute("DELETE FROM conversations WHERE peer=?", (peer,))
            return n

    def delete_message(self, mid):
        with self.db() as con:
            return con.execute("DELETE FROM messages WHERE id=?", (mid,)).rowcount

    def unread_total(self):
        with self.db() as con:
            return con.execute("SELECT COUNT(*) FROM messages m LEFT JOIN conversations c ON c.peer=m.peer"
                               " WHERE m.direction='in' AND m.read=0").fetchone()[0]

    def latest_code(self, within_minutes=15):
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=within_minutes)).isoformat(
            timespec="seconds")
        with self.db() as con:
            r = con.execute("SELECT id, peer, sender, code, text, received_utc, sent_utc FROM messages"
                            " WHERE code IS NOT NULL AND direction='in' AND received_utc > ?"
                            " ORDER BY id DESC LIMIT 1", (cutoff,)).fetchone()
        if not r:
            return None
        return {"id": r["id"], "peer": r["peer"], "code": r["code"], "at": r["received_utc"],
                "from": brand(r["text"]) or r["sender"]}

    def counts(self):
        with self.db() as con:
            r = con.execute("SELECT SUM(direction='in') received, SUM(direction='out' AND status='sent') sent,"
                            " MAX(CASE WHEN direction='in' THEN received_utc END) last_in FROM messages").fetchone()
            return {"received": r["received"] or 0, "sent": r["sent"] or 0, "last_received": r["last_in"]}

    # ------------------------------------------------------------ push subscriptions
    def add_push(self, endpoint, p256dh, auth, hide_content=False, label=None):
        with self.db() as con:
            con.execute("INSERT OR REPLACE INTO push_subs VALUES(?,?,?,?,?,?)",
                        (endpoint, p256dh, auth, time.time(), int(hide_content), (label or "")[:80]))

    def update_push(self, endpoint, hide_content):
        with self.db() as con:
            return con.execute("UPDATE push_subs SET hide_content=? WHERE endpoint=?",
                               (int(hide_content), endpoint)).rowcount

    def remove_push(self, endpoint):
        with self.db() as con:
            return con.execute("DELETE FROM push_subs WHERE endpoint=?", (endpoint,)).rowcount

    def push_subs(self):
        with self.db() as con:
            return [dict(r) for r in con.execute("SELECT * FROM push_subs")]

    def is_muted(self, peer):
        with self.db() as con:
            r = con.execute("SELECT muted FROM conversations WHERE peer=?", (peer,)).fetchone()
            return bool(r and r["muted"])

    # ------------------------------------------------------------ settings
    def get_setting(self, key, default=None):
        with self.db() as con:
            r = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def set_setting(self, key, value):
        with self.db() as con:
            if value is None:
                con.execute("DELETE FROM settings WHERE key=?", (key,))
            else:
                con.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, value))

    # ------------------------------------------------------------ sessions
    @staticmethod
    def _h(token):
        return hashlib.sha256(token.encode()).hexdigest()

    # ------------------------------------------------------------ passkeys
    def passkeys(self):
        with self.db() as con:
            return [dict(r) for r in con.execute(
                "SELECT id, rp_id, name, created, last_used FROM passkeys ORDER BY created")]

    def passkey(self, cid):
        with self.db() as con:
            r = con.execute("SELECT * FROM passkeys WHERE id=?", (cid,)).fetchone()
        return dict(r) if r else None

    def add_passkey(self, cid, rp_id, alg, public_key, sign_count, name):
        with self.db() as con:
            con.execute("INSERT OR REPLACE INTO passkeys VALUES(?,?,?,?,?,?,?,NULL)",
                        (cid, rp_id, alg, public_key, sign_count, name, time.time()))

    def used_passkey(self, cid, sign_count):
        with self.db() as con:
            con.execute("UPDATE passkeys SET sign_count=?, last_used=? WHERE id=?", (sign_count, time.time(), cid))

    def delete_passkey(self, cid):
        with self.db() as con:
            return con.execute("DELETE FROM passkeys WHERE id=?", (cid,)).rowcount

    def new_session(self):
        token = secrets.token_urlsafe(32)
        with self.db() as con:
            con.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
            con.execute("INSERT INTO sessions VALUES(?, ?)", (self._h(token), time.time() + SESSION_DAYS * 86400))
        return token

    def valid_session(self, token):
        return self.check_session(token) is not None

    def check_session(self, token):
        """None if the session is invalid; otherwise True if it was just renewed, else False.

        Sessions slide: any use extends them to SESSION_DAYS from now (at most one write a day),
        so you're only asked to sign in again after SESSION_DAYS without opening the app."""
        if not token:
            return None
        now, full = time.time(), SESSION_DAYS * 86400
        with self.db() as con:
            r = con.execute("SELECT expires FROM sessions WHERE token_hash=?", (self._h(token),)).fetchone()
            if not r or r["expires"] <= now:
                return None
            if r["expires"] - now < full - 86400:
                con.execute("UPDATE sessions SET expires=? WHERE token_hash=?", (now + full, self._h(token)))
                return True
        return False

    def end_session(self, token):
        if token:
            with self.db() as con:
                con.execute("DELETE FROM sessions WHERE token_hash=?", (self._h(token),))

    def end_all_sessions(self):
        with self.db() as con:
            con.execute("DELETE FROM sessions")
