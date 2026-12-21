"""Unit tests: python -m unittest discover -s tests"""
import base64
import json
import os
import sqlite3
import tempfile
import unittest

from smsgate import modem as M
from smsgate import push as P
from smsgate import store as ST


def decode_submit(pdu):
    """Test-only SMS-SUBMIT decoder (inverse of encode_submit)."""
    b = bytes.fromhex(pdu)
    p = 1 + b[0]
    first = b[p]; p += 1
    p += 1                                   # message reference
    alen, atype = b[p], b[p + 1]; p += 2
    p += (alen + 1) // 2
    p += 1                                   # PID
    dcs = b[p]; p += 1
    if first & 0x18 == 0x10:
        p += 1                               # relative validity period
    udl = b[p]; p += 1
    ud = b[p:]
    hdr = (ud[0] + 1) if first & 0x40 else 0
    info = (ud[3], ud[4], ud[5]) if hdr else None
    if dcs == 0x08:
        return ud[hdr:udl].decode("utf-16-be"), info
    hchars = (hdr * 8 + 6) // 7
    return M._unpack7(ud, udl - hchars, hchars * 7), info


class TestPdu(unittest.TestCase):
    def test_reference_vector(self):
        self.assertEqual(M.encode_submit("+46708251358", "hellohello"),
                         [(23, "0011000B916407281553F80000AA0AE8329BFD4697D9EC37")])

    def roundtrip(self, number, text, parts):
        pdus = M.encode_submit(number, text, ref=42)
        self.assertEqual(len(pdus), parts)
        out = []
        for i, (length, pdu) in enumerate(pdus, 1):
            self.assertEqual(length, len(pdu) // 2 - 1)
            t, info = decode_submit(pdu)
            if parts > 1:
                self.assertEqual(info, (42, parts, i))
            out.append(t)
        self.assertEqual("".join(out), text)

    def test_gsm_single_and_multipart(self):
        self.roundtrip("+8613800138000", "Hello [world] {€} ~ ^ | \\", 1)
        self.roundtrip("10001", "A" * 160, 1)
        self.roundtrip("10001", "B" * 161, 2)
        self.roundtrip("10001", "x" * 152 + "€" + "y" * 10, 2)      # escape pair not split

    def test_ucs2(self):
        self.roundtrip("+8613800138000", "你好，验证码", 1)
        self.roundtrip("+8613800138000", "中" * 70, 1)
        self.roundtrip("+8613800138000", "中" * 71, 2)
        self.roundtrip("+12065550100", "🙂" * 40, 2)                  # surrogate pairs kept whole

    def test_limits(self):
        with self.assertRaises(ValueError):
            M.encode_submit("12", "hi")
        with self.assertRaises(ValueError):
            M.encode_submit("+123456", "x" * 153 * 11)

    def test_deliver_decoder_still_works(self):
        d = M.decode_pdu("0891683108200005F0040D91683118000000F00008622112703441230A4F60597DFF0C4E16754C")
        self.assertEqual(d["text"], "你好，世界")
        self.assertEqual(d["sender"], "+8613810000000")


@unittest.skipUnless(P.available(), "cryptography not installed")
class TestPush(unittest.TestCase):
    def test_rfc8291_vector(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        as_priv = ec.derive_private_key(int.from_bytes(P.b64u_dec("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"),
                                        ec.SECP256R1())
        body = P.encrypt(b"When I grow up, I want to be a watermelon",
                         "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
                         "BTBZMqHH6r4Tts7J_aSIgg", _as_private=as_priv, _salt=P.b64u_dec("DGv6ra1nlYgDCS1FRnbzlw"))
        self.assertEqual(P.b64u(body),
                         "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6Tlz"
                         "AC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")

    def test_vapid_jwt_verifies(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        with tempfile.TemporaryDirectory() as d:
            wp = P.WebPush(os.path.join(d, "k.pem"))
            self.assertEqual(oct(os.stat(os.path.join(d, "k.pem")).st_mode & 0o777), "0o600")
            jwt = wp.vapid_jwt("https://web.push.apple.com/QWERTY")
            head, body, sig = jwt.split(".")
            claims = json.loads(P.b64u_dec(body))
            self.assertEqual(claims["aud"], "https://web.push.apple.com")
            raw = P.b64u_dec(sig)
            der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
            pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), P.b64u_dec(wp.public_key))
            pub.verify(der, f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))   # raises if bad
            self.assertEqual(P.WebPush(os.path.join(d, "k.pem")).public_key, wp.public_key)  # key persists


class TestDiscovery(unittest.TestCase):
    def test_find_tty_in_sysfs(self):
        with tempfile.TemporaryDirectory() as root:
            def mk(path, text=None):
                full = os.path.join(root, path)
                if text is None:
                    os.makedirs(full, exist_ok=True)
                else:
                    os.makedirs(os.path.dirname(full), exist_ok=True)
                    open(full, "w").write(text)
            mk("1-1/idVendor", "2c7c\n"); mk("1-1/idProduct", "0125\n")
            for i, n in [(0, 0), (1, 1), (2, 2), (3, 3)]:
                mk(f"1-1:1.{i}/ttyUSB{n}")
            mk("1-2/idVendor", "1d6b\n"); mk("1-2/idProduct", "0002\n")
            self.assertEqual(M.find_tty(root), "/dev/ttyUSB2")
            self.assertIsNone(M.find_tty(os.path.join(root, "nothing")))


class TestText(unittest.TestCase):
    def test_codes(self):
        self.assertEqual(ST.extract_code("【支付宝】支付宝验证码：6693，请勿向他人泄露您的验证码！唯一热线95188"), "6693")
        self.assertEqual(ST.extract_code("Your verification code is 482913. It expires in 10 minutes."), "482913")
        self.assertEqual(ST.extract_code("G-552012 is your Google verification code."), "552012")
        self.assertIsNone(ST.extract_code("外交部全球领事保护与服务应急热线+86-10-12308"))
        self.assertIsNone(ST.extract_code("Call 95188 for help"))

    def test_brand_and_peer(self):
        self.assertEqual(ST.brand("【支付宝】支付宝验证码：6693"), "支付宝")
        self.assertEqual(ST.peer_key("+8610001"), "10001")
        self.assertEqual(ST.peer_key("10001"), "10001")
        self.assertEqual(ST.peer_key("+1 (206) 555-0100"), "+12065550100")
        self.assertEqual(ST.reply_address("13800138000"), "+8613800138000")
        self.assertEqual(ST.reply_address("10001"), "10001")


class TestStore(unittest.TestCase):
    def test_upgrade_v01_database(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sms.db")
            con = sqlite3.connect(path)
            con.executescript("""
              CREATE TABLE messages(id INTEGER PRIMARY KEY, sender TEXT, sent_utc TEXT, received_utc TEXT,
                text TEXT, complete INTEGER DEFAULT 1, digest TEXT UNIQUE);
              INSERT INTO messages(sender, sent_utc, received_utc, text, digest) VALUES
                ('+8610001','2026-12-20T22:39:25+00:00','2026-12-20T23:00:00+00:00','hello','a'),
                ('10001','2026-12-20T22:49:24+00:00','2026-12-20T23:00:00+00:00','【支付宝】验证码：1234','b');""")
            con.commit(); con.close()
            s = ST.Store(path)
            convs = s.conversations()
            self.assertEqual(len(convs), 1)                       # +8610001 and 10001 merged
            self.assertEqual(convs[0]["count"], 2)
            self.assertEqual(convs[0]["unread"], 0)               # old rows marked read
            self.assertEqual(convs[0]["display"], "支付宝")
            mid = s.queue_outgoing("+8613800138000", "hi")
            self.assertEqual(s.queued()[0]["id"], mid)
            s.set_status(mid, "failed", "x"); self.assertEqual(s.retry(mid), 1)
            s.update_conversation("10001", name="China Telecom", pinned=True, muted=True)
            c = {c["peer"]: c for c in s.conversations()}["10001"]
            self.assertEqual((c["display"], c["pinned"], c["muted"]), ("China Telecom", True, True))
            self.assertTrue(s.is_muted("10001"))
            t = s.new_session(); self.assertTrue(s.valid_session(t)); s.end_all_sessions(); self.assertFalse(s.valid_session(t))
            # sliding sessions: a session used after 30 days is renewed to a full 90 days again
            import time as _t
            t = s.new_session()
            self.assertIs(s.check_session(t), False)                 # fresh: no renewal write
            with s.db() as con:
                con.execute("UPDATE sessions SET expires=?", (_t.time() + 60 * 86400,))
            self.assertIs(s.check_session(t), True)
            with s.db() as con:
                left = con.execute("SELECT expires FROM sessions").fetchone()[0] - _t.time()
            self.assertGreater(left, 89.9 * 86400)
            with s.db() as con:
                con.execute("UPDATE sessions SET expires=?", (_t.time() - 1,))
            self.assertIsNone(s.check_session(t))                   # expired stays expired
            ST.Store(path)                                         # migrating twice is harmless


class TestLiveUpdates(unittest.TestCase):
    def fake_gateway(self):
        import threading, types
        from smsgate.server import Gateway
        g = types.SimpleNamespace(stop=threading.Event(), wake=threading.Event(),
                                  version=0, changed=threading.Condition())
        for name in ("bump", "wait_change", "wait_for_sms"):
            setattr(g, name, getattr(Gateway, name).__get__(g))
        return g

    def test_wakes_on_new_text_notice(self):
        import time
        class Port:
            def __init__(self): self.chunks = [b"", b"\r\n+CM", b'TI: "SM",3\r\n']
            def read(self, timeout):
                time.sleep(0.01)
                return self.chunks.pop(0) if self.chunks else b""
        g = self.fake_gateway()
        m = type("M", (), {"port": Port()})()
        t = time.time(); g.wait_for_sms(m, 30)
        self.assertLess(time.time() - t, 2)                 # split notice still wakes it, well before 30 s

    def test_change_feed(self):
        import threading, time
        g = self.fake_gateway()
        self.assertEqual(g.wait_change(-1, 5), 0)          # unknown version: answers at once
        threading.Timer(0.2, g.bump).start()
        t = time.time(); v = g.wait_change(0, 5)
        self.assertEqual(v, 1); self.assertLess(time.time() - t, 2)
        t = time.time(); self.assertEqual(g.wait_change(1, 0.3), 1); self.assertGreaterEqual(time.time() - t, 0.25)



class LightTest(unittest.TestCase):
    def test_light_commands(self):
        from smsgate import config as C, server as SV
        d = tempfile.mkdtemp()
        cfg = C.load(os.path.join(d, "none.toml"))
        cfg["storage"]["db"] = os.path.join(d, "sms.db")
        gw = SV.Gateway(cfg)
        sent = []

        class FakeModem:
            def cmd(self, c, **kw):
                sent.append(c)
        m = FakeModem()
        gw.apply_light(m)                       # default on: nothing to undo
        self.assertEqual(sent, [])
        gw.store.set_setting("light", "off")
        gw.apply_light(m); gw.apply_light(m)    # sent once...
        self.assertEqual(sent, ['AT+QLEDTEST="mode","start"'])
        gw.apply_light(m, periodic=True)        # ...and again on each health check
        self.assertEqual(len(sent), 2)
        gw.store.set_setting("light", "on")
        gw.apply_light(m); gw.apply_light(m)
        self.assertEqual(sent[-1], 'AT+QLEDTEST="mode","stop"')
        self.assertEqual(len(sent), 3)
        self.assertTrue(gw.full_status()["dongle"]["light"])


def _cbor(v):
    """Tiny CBOR encoder for the fake authenticator."""
    def head(major, n):
        if n < 24: return bytes([major << 5 | n])
        for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
            if n < 1 << (8 * size): return bytes([major << 5 | info]) + n.to_bytes(size, "big")
    if isinstance(v, bool): return bytes([0xF5 if v else 0xF4])
    if isinstance(v, int): return head(0, v) if v >= 0 else head(1, -1 - v)
    if isinstance(v, bytes): return head(2, len(v)) + v
    if isinstance(v, str): return head(3, len(v.encode())) + v.encode()
    if isinstance(v, dict): return head(5, len(v)) + b"".join(_cbor(k) + _cbor(x) for k, x in v.items())
    raise TypeError(v)


class FakeAuthenticator:
    """Creates and signs like a platform authenticator (ES256, UP+UV, sign count 0)."""
    def __init__(self, rp_id, origin=None):
        from cryptography.hazmat.primitives.asymmetric import ec
        self.rp_id, self.origin = rp_id, origin or "https://" + rp_id
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(16)

    def _cd(self, kind, challenge):
        return json.dumps({"type": kind, "challenge": challenge, "origin": self.origin}).encode()

    def create(self, options):
        import hashlib
        from smsgate.passkeys import b64e
        n = self.key.public_key().public_numbers()
        cose = {1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")}
        ad = (hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x45]) + (0).to_bytes(4, "big")
              + bytes(16) + len(self.cred_id).to_bytes(2, "big") + self.cred_id + _cbor(cose))
        return {"clientDataJSON": b64e(self._cd("webauthn.create", options["challenge"])),
                "attestationObject": b64e(_cbor({"fmt": "none", "attStmt": {}, "authData": ad}))}

    def get(self, options, count=0):
        import hashlib
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from smsgate.passkeys import b64e
        cd = self._cd("webauthn.get", options["challenge"])
        ad = hashlib.sha256(self.rp_id.encode()).digest() + bytes([0x05]) + count.to_bytes(4, "big")
        sig = self.key.sign(ad + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64e(self.cred_id), "clientDataJSON": b64e(cd),
                "authenticatorData": b64e(ad), "signature": b64e(sig)}


class PasskeyTest(unittest.TestCase):
    HOST = "pi.example.ts.net"

    def setUp(self):
        import http.server, threading
        from smsgate import config as C, server as SV, web as W
        d = tempfile.mkdtemp()
        cfg = C.load(os.path.join(d, "none.toml"))
        cfg["storage"]["db"] = os.path.join(d, "sms.db")
        self.gw = SV.Gateway(cfg)
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), W.make_handler(self.gw))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.session = self.gw.store.new_session()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def call(self, method, path, body=None, authed=True, host=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        h = {"Host": host or self.HOST, "Content-Type": "application/json", "X-Requested-With": "smsgate"}
        if authed:
            h["Cookie"] = "smsgate_session=" + self.session
        c.request(method, "/" + path, json.dumps(body or {}) if method != "GET" else None, h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, (json.loads(data) if data else {}), r.getheader("Set-Cookie") or ""

    def register(self, auth):
        st, opts, _ = self.call("POST", "api/passkeys/options")
        self.assertEqual(st, 200)
        self.assertEqual(opts["rp"]["id"], self.HOST)
        return self.call("POST", "api/passkeys", {"name": "Created on iPhone", **auth.create(opts)})

    def login(self, auth, **kw):
        st, opts, _ = self.call("POST", "login/passkey/options", authed=False)
        self.assertEqual(st, 200)
        return self.call("POST", "login/passkey", auth.get(opts, **kw), authed=False)

    def test_register_and_sign_in(self):
        auth = FakeAuthenticator(self.HOST)
        st, out, _ = self.register(auth)
        self.assertEqual((st, out.get("ok")), (200, True))
        st, out, cookie = self.login(auth)
        self.assertEqual(st, 200)
        self.assertIn("smsgate_session=", cookie)
        token = cookie.split("smsgate_session=")[1].split(";")[0]
        self.assertIsNotNone(self.gw.store.check_session(token))
        st, out, _ = self.call("GET", "api/passkeys")
        self.assertEqual(len(out["passkeys"]), 1)
        self.assertIsNotNone(out["passkeys"][0]["last_used"])

    def test_rejections(self):
        auth = FakeAuthenticator(self.HOST)
        self.register(auth)
        # another key claiming the same credential id
        impostor = FakeAuthenticator(self.HOST); impostor.cred_id = auth.cred_id
        self.assertEqual(self.login(impostor)[0], 401)
        # right key, wrong site
        phish = FakeAuthenticator(self.HOST, origin="https://evil.example"); phish.key, phish.cred_id = auth.key, auth.cred_id
        self.assertEqual(self.login(phish)[0], 401)
        # replayed challenge
        st, opts, _ = self.call("POST", "login/passkey/options", authed=False)
        a = auth.get(opts)
        self.assertEqual(self.call("POST", "login/passkey", a, authed=False)[0], 200)
        self.assertEqual(self.call("POST", "login/passkey", a, authed=False)[0], 401)
        # creating needs a session and https
        self.assertEqual(self.call("POST", "api/passkeys/options", authed=False)[0], 401)
        self.assertEqual(self.call("POST", "api/passkeys/options", host="192.168.1.5:8080")[0], 400)
        # removed passkeys stop working
        cid = self.call("GET", "api/passkeys")[1]["passkeys"][0]["id"]
        self.assertEqual(self.call("DELETE", "api/passkeys/" + cid)[0], 200)
        self.assertEqual(self.login(auth)[0], 401)

    def test_password_still_works(self):
        import http.client, urllib.parse
        from smsgate import config as C
        self.gw.store.set_setting("password_hash", C.hash_password("correct horse"))
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=10)
        c.request("POST", "/login", urllib.parse.urlencode({"password": "correct horse"}),
                  {"Host": self.HOST, "Content-Type": "application/x-www-form-urlencoded"})
        r = c.getresponse(); r.read()
        self.assertEqual(r.status, 303)
        self.assertIn("smsgate_session=", r.getheader("Set-Cookie"))

if __name__ == "__main__":
    unittest.main()
