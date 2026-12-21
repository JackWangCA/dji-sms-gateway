"""The gateway service: modem loop (receive, send, guard) + web app server."""
import http.server
import logging
import os
import threading
import time
import urllib.parse
import urllib.request

from . import __version__, modem as M, push as P
from .passkeys import Passkeys
from .store import Store, brand, now_utc
from .web import make_handler

log = logging.getLogger("smsgate")
APN = "ims"
PARTIAL_AFTER = 15 * 60        # save an incomplete multi-part text after 15 min


class Gateway:
    def __init__(self, cfg):
        self.cfg = cfg
        self.store = Store(cfg["storage"]["db"])
        self.passkeys = Passkeys(self.store)
        self.started = time.time()
        self.status = {}
        self.lock = threading.Lock()
        self.fails = {}
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.version = 0                       # bumped on any change the app should show
        self.changed = threading.Condition()
        self._last_brief = None
        self._light_sent = None                # what we last told this modem session: "on"/"off"
        self.push = None
        if P.available():
            key = os.path.join(os.path.dirname(os.path.abspath(cfg["storage"]["db"])), "vapid_private.pem")
            try:
                self.push = P.WebPush(key)
            except Exception as e:
                log.warning("web push disabled: %s", e)
        else:
            log.warning("web push disabled: python 'cryptography' package not installed")

    # ------------------------------------------------------------ settings
    def password_hash(self):
        return self.store.get_setting("password_hash") or self.cfg["web"].get("password_hash", "")

    def can_send(self):
        return bool(self.cfg["modem"].get("allow_sending", True))

    def light_on(self):
        """The dongle's status light. Off is kept by the app's setting, default on."""
        return self.store.get_setting("light") != "off"

    def send_limit(self):
        """Texts allowed per hour; 0 means no limit. Set in the app, else in the config."""
        v = self.store.get_setting("max_sends_per_hour")
        if v is None:
            v = self.cfg["modem"].get("max_sends_per_hour", 0)
        try:
            return max(0, int(v))
        except (TypeError, ValueError):
            return 0

    # ------------------------------------------------------------ change feed (app long-polls this)
    def bump(self):
        with self.changed:
            self.version += 1
            self.changed.notify_all()

    def wait_change(self, since, timeout):
        with self.changed:
            self.changed.wait_for(lambda: self.version != since or self.stop.is_set(), timeout)
            return self.version

    def _bump_if_status_changed(self):
        b = self.brief_status()
        key = (b["modem"], b["registered"], b["volte"], b["error"])
        if key != self._last_brief:
            self._last_brief = key
            self.bump()

    def wait_for_sms(self, m, seconds):
        """Sleep up to `seconds`, but return at once when the modem announces a new text
        (+CMTI, enabled by AT+CNMI=2,1) or when something is queued to send."""
        end, buf = time.time() + seconds, b""
        while not self.stop.is_set() and not self.wake.is_set():
            left = end - time.time()
            if left <= 0:
                break
            chunk = m.port.read(min(0.5, left))
            if chunk:
                buf = (buf + chunk)[-256:]
                if b"+CMTI" in buf or b"+CMT:" in buf:
                    time.sleep(0.3)            # let the rest of the notice (and other parts) land
                    break
        self.wake.clear()

    # ------------------------------------------------------------ status
    def status_snapshot(self):
        with self.lock:
            return dict(self.status)

    def brief_status(self):
        s = self.status_snapshot()
        return {"modem": bool(s.get("modem")), "registered": bool(s.get("registered")),
                "volte": bool(s.get("volte")), "error": s.get("error"), "checked": s.get("checked")}

    def full_status(self):
        s = self.status_snapshot()
        csq = None
        try:
            csq = int((s.get("csq") or "").split(",")[0])
        except ValueError:
            pass
        sent = recv = None
        try:
            sent, recv = (int(x) for x in (s.get("bytes") or "").split(","))
        except ValueError:
            pass
        storage = None
        try:
            f = (s.get("cpms") or "").split(",")
            storage = {"used": int(f[1]), "total": int(f[2])}
        except (IndexError, ValueError):
            pass
        carrier = None
        if s.get("cops") and '"' in s["cops"]:
            carrier = s["cops"].split('"')[1]
        return {
            "gateway": {"version": __version__, "uptime_s": int(time.time() - self.started),
                        "last_poll": s.get("last_poll"), "error": s.get("error")},
            "dongle": {"connected": bool(s.get("modem")), "port": s.get("modem"),
                       "registered": bool(s.get("registered")), "registration": s.get("registration"),
                       "carrier": carrier, "volte": bool(s.get("volte")),
                       "signal": None if csq in (None, 99) else csq, "storage": storage,
                       "data_sent": sent, "data_received": recv, "checked": s.get("checked"),
                       "apn_fixed_at": s.get("apn_fixed_at"), "light": self.light_on()},
            "counts": self.store.counts(),
            "push": {"available": bool(self.push), "devices": len(self.store.push_subs())},
            "sending": {"allowed": self.can_send(),
                        "per_hour_limit": self.send_limit(),
                        "used_last_hour": self.store.sends_last_hour()},
        }

    # ------------------------------------------------------------ notifications
    def notify(self, msg):
        if self.store.is_muted(msg["peer"]):
            return
        threading.Thread(target=self._notify, args=(msg,), daemon=True).start()

    def _notify(self, msg):
        name = brand(msg["text"]) or msg["sender"]
        unread = self.store.unread_total()
        url = "./#/c/" + urllib.parse.quote(msg["peer"], safe="")
        for sub in self.store.push_subs() if self.push else []:
            if sub["hide_content"]:
                payload = {"title": "New text", "body": "Open Texts to read it.", "tag": msg["peer"],
                           "url": url, "unread": unread}
            else:
                title = f"{msg['code']} · {name}" if msg.get("code") else name
                payload = {"title": title, "body": msg["text"][:240], "tag": msg["peer"], "url": url,
                           "unread": unread}
            if self.push.send(sub, payload) in (404, 410):
                log.info("removing expired push subscription")
                self.store.remove_push(sub["endpoint"])
        ntfy = self.cfg["notify"].get("ntfy_url")
        if ntfy:
            try:
                full = ntfy + ("&" if "?" in ntfy else "?") + urllib.parse.urlencode(
                    {"title": f"SMS from {name}", "tags": "speech_balloon"})
                urllib.request.urlopen(urllib.request.Request(full, data=msg["text"].encode(), method="POST"),
                                       timeout=10).read()
            except Exception as e:
                log.warning("ntfy failed: %s", e)

    # ------------------------------------------------------------ modem work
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

    def apply_light(self, m, periodic=False):
        """DJI dongles have a factory light test: "start" pauses the light program and
        turns the light off, "stop" gives it back. The modem forgets it when it
        restarts, so "off" is re-sent with each health check."""
        want = "on" if self.light_on() else "off"
        if want == "off" and (periodic or self._light_sent != "off"):
            m.cmd('AT+QLEDTEST="mode","start"', check=False)
        elif want == "on" and self._light_sent == "off":
            m.cmd('AT+QLEDTEST="mode","stop"', check=False)
        self._light_sent = want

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

    def send_queued(self, m):
        for msg in self.store.queued():
            self.store.set_status(msg["id"], "sending")
            try:
                m.cmd("AT+CMGF=0")
                for length, pdu in M.encode_submit(msg["sender"], msg["text"]):
                    m.send_pdu(length, pdu)
                self.store.set_status(msg["id"], "sent")
                self.bump()
                log.info("sent text to %s", msg["sender"])
            except (M.ATError, ValueError) as e:
                self.store.set_status(msg["id"], "failed", str(e)[:200])
                self.bump()
                log.warning("send to %s failed: %s", msg["sender"], e)

    def poll_once(self, m):
        delete = self.cfg["modem"].get("delete_after_saving", True)
        new = []
        with self.store.db() as con:
            for storage in ("SM", "ME"):
                for idx, d in M.list_pdus(m, storage):
                    if d is not None:
                        if d["total"] and d["total"] > 1:
                            con.execute("INSERT OR IGNORE INTO parts VALUES(?,?,?,?,?,?,?)",
                                        (d["sender"], d["ref"], d["total"], d["part"], d["text"],
                                         d["sent_utc"], time.time()))
                        else:
                            row = self.store.add_incoming(con, d["sender"], d["sent_utc"], d["text"])
                            if row:
                                new.append(row)
                        con.commit()                   # saved before deleting from the dongle
                    if delete:
                        m.cmd(f"AT+CMGD={idx}", check=False)
            m.cmd('AT+CPMS="SM","SM","SM"')

            for g in con.execute("SELECT sender, ref, total, COUNT(*) n, MIN(first_seen) fs, MIN(sent_utc) st"
                                 " FROM parts GROUP BY sender, ref, total").fetchall():
                complete = g["n"] >= g["total"]
                if complete or time.time() - g["fs"] > PARTIAL_AFTER:
                    rows = con.execute("SELECT text FROM parts WHERE sender=? AND ref=? AND total=? ORDER BY part",
                                       (g["sender"], g["ref"], g["total"])).fetchall()
                    text = "".join(r["text"] for r in rows)
                    if not complete:
                        text += f"\n[only {g['n']} of {g['total']} parts arrived]"
                    row = self.store.add_incoming(con, g["sender"], g["st"], text, complete)
                    if row:
                        new.append(row)
                    con.execute("DELETE FROM parts WHERE sender=? AND ref=? AND total=?",
                                (g["sender"], g["ref"], g["total"]))
                    con.commit()
        for row in new:
            log.info("new text from %s", row["sender"])
            self.notify(row)
        if new:
            self.bump()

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
                        self.status.pop("error", None)
                    last_health = 0
                    self._light_sent = None
                if time.time() - last_health > 60:
                    self.apply_light(m, periodic=True)
                    if self.ensure_no_internet_apn(m):
                        with self.lock:
                            self.status["apn_fixed_at"] = now_utc()
                    self.refresh_status(m)
                    last_health = time.time()
                self.apply_light(m)
                self.send_queued(m)
                self.poll_once(m)
                with self.lock:
                    self.status["last_poll"] = now_utc()
                    self.status.pop("error", None)
                self._bump_if_status_changed()
            except Exception as e:
                log.warning("modem error: %s", e)
                with self.lock:
                    self.status.update({"error": str(e), "modem": None, "registered": False, "volte": False})
                if m:
                    m.close()
                m = None
                self._bump_if_status_changed()
                self.stop.wait(10)
                continue
            self.wait_for_sms(m, poll)
        if m:
            m.close()


def run(cfg):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    gw = Gateway(cfg)
    if not gw.password_hash():
        raise SystemExit("No password set. Run: sudo smsgate setup   (or: sudo smsgate passwd)")
    t = threading.Thread(target=gw.modem_loop, daemon=True)
    t.start()
    host, port = cfg["web"]["listen"], int(cfg["web"]["port"])
    srv = http.server.ThreadingHTTPServer((host, port), make_handler(gw))
    srv.daemon_threads = True
    log.info("smsgate %s on http://%s:%s%s (db %s, push %s)", __version__, host, port,
             cfg["web"]["base_path"], cfg["storage"]["db"], "on" if gw.push else "off")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        gw.stop.set()
        gw.wake.set()
        srv.server_close()
        t.join(timeout=15)
