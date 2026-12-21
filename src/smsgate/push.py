"""Web Push (RFC 8030/8291/8292) with VAPID, using the `cryptography` package.

Works with iPhone Home Screen web apps (iOS 16.4+), Android and desktop browsers.
No third-party push service: the Pi posts directly to the browser vendor's
push endpoint (e.g. web.push.apple.com).
"""
import base64
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("smsgate.push")
SUBJECT = "https://github.com/JackWangCA/dji-sms-gateway"


def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64u_dec(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _crypto():
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return hashes, serialization, ec, decode_dss_signature, AESGCM, HKDF


def available():
    try:
        _crypto()
        return True
    except ImportError:
        return False


def encrypt(payload, p256dh, auth, _as_private=None, _salt=None):
    """aes128gcm content encoding (RFC 8291). Returns the request body."""
    hashes, serialization, ec, _, AESGCM, HKDF = _crypto()
    ua_pub_bytes = b64u_dec(p256dh)
    auth_secret = b64u_dec(auth)
    ua_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub_bytes)
    as_priv = _as_private or ec.generate_private_key(ec.SECP256R1())
    as_pub_bytes = as_priv.public_key().public_bytes(serialization.Encoding.X962,
                                                     serialization.PublicFormat.UncompressedPoint)
    shared = as_priv.exchange(ec.ECDH(), ua_pub)
    ikm = HKDF(hashes.SHA256(), 32, auth_secret,
               b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes).derive(shared)
    salt = _salt or os.urandom(16)
    cek = HKDF(hashes.SHA256(), 16, salt, b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(hashes.SHA256(), 12, salt, b"Content-Encoding: nonce\x00").derive(ikm)
    ciphertext = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    header = salt + (4096).to_bytes(4, "big") + bytes([len(as_pub_bytes)]) + as_pub_bytes
    return header + ciphertext


class WebPush:
    def __init__(self, key_path):
        hashes, serialization, ec, *_ = _crypto()
        self._hashes, self._ec = hashes, ec
        if os.path.exists(key_path):
            with open(key_path, "rb") as f:
                self.key = serialization.load_pem_private_key(f.read(), None)
        else:
            self.key = ec.generate_private_key(ec.SECP256R1())
            pem = self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption())
            fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(pem)
        self.public_key = b64u(self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
        self._jwt_cache = {}

    def vapid_jwt(self, endpoint):
        _, _, _, decode_dss_signature, _, _ = _crypto()
        u = urllib.parse.urlsplit(endpoint)
        aud = f"{u.scheme}://{u.netloc}"
        cached = self._jwt_cache.get(aud)
        if cached and cached[1] > time.time() + 3600:
            return cached[0]
        exp = int(time.time()) + 12 * 3600
        head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
        body = b64u(json.dumps({"aud": aud, "exp": exp, "sub": SUBJECT}, separators=(",", ":")).encode())
        signing_input = f"{head}.{body}".encode()
        r, s = decode_dss_signature(self.key.sign(signing_input, self._ec.ECDSA(self._hashes.SHA256())))
        token = f"{head}.{body}.{b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
        self._jwt_cache[aud] = (token, exp)
        return token

    def send(self, sub, message, ttl=86400, urgency="high"):
        """POST one notification. Returns HTTP status (410/404 = subscription gone)."""
        body = encrypt(json.dumps(message, ensure_ascii=False).encode(), sub["p256dh"], sub["auth"])
        req = urllib.request.Request(sub["endpoint"], data=body, method="POST", headers={
            "Authorization": f"vapid t={self.vapid_jwt(sub['endpoint'])}, k={self.public_key}",
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(ttl),
            "Urgency": urgency,
        })
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status
        except urllib.error.HTTPError as e:
            if e.code not in (404, 410):
                log.warning("push to %s failed: %s %s", urllib.parse.urlsplit(sub["endpoint"]).netloc,
                            e.code, e.read()[:200])
            return e.code
        except Exception as e:
            log.warning("push failed: %s", e)
            return 0
