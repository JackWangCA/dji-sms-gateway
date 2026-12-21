"""Passkeys (WebAuthn) for signing in, alongside the password.

Only what this app needs from the WebAuthn spec, with no extra dependencies:
- registration with attestation "none" (no device certificates are checked;
  you're already signed in when you create one),
- sign-in with a discoverable credential and user verification (Face ID,
  Touch ID or the device passcode),
- ES256 (what Apple, Google and Microsoft use) and RS256 keys.

Passkeys are bound to the address they were made on (the relying party ID is
the host name, e.g. pizero.example.ts.net), which needs HTTPS.
"""
import base64
import hashlib
import json
import re
import secrets
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

CHALLENGE_SECONDS = 300
ES256, RS256 = -7, -257


class PasskeyError(Exception):
    pass


def b64d(s):
    s = str(s)
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def b64e(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


# ------------------------------------------------------------------ CBOR (decode only)
def cbor_decode(data, i=0):
    """Decode one CBOR item at data[i:]. Returns (value, next index)."""
    if i >= len(data):
        raise PasskeyError("truncated CBOR")
    ib = data[i]
    major, info = ib >> 5, ib & 31
    i += 1
    if info < 24:
        arg = info
    elif info in (24, 25, 26, 27):
        n = 1 << (info - 24)
        if i + n > len(data):
            raise PasskeyError("truncated CBOR")
        arg = int.from_bytes(data[i:i + n], "big")
        i += n
    else:
        raise PasskeyError("unsupported CBOR")
    if major == 0:
        return arg, i
    if major == 1:
        return -1 - arg, i
    if major in (2, 3):
        if i + arg > len(data):
            raise PasskeyError("truncated CBOR")
        raw = data[i:i + arg]
        return (raw if major == 2 else raw.decode("utf-8")), i + arg
    if major == 4:
        out = []
        for _ in range(arg):
            v, i = cbor_decode(data, i)
            out.append(v)
        return out, i
    if major == 5:
        out = {}
        for _ in range(arg):
            k, i = cbor_decode(data, i)
            v, i = cbor_decode(data, i)
            out[k] = v
        return out, i
    if major == 7 and info in (20, 21, 22):
        return {20: False, 21: True, 22: None}[info], i
    raise PasskeyError("unsupported CBOR")


# ------------------------------------------------------------------ authenticator data
UP, UV, AT = 0x01, 0x04, 0x40


def parse_auth_data(ad):
    if len(ad) < 37:
        raise PasskeyError("authenticator data too short")
    out = {"rp_id_hash": ad[:32], "flags": ad[32], "sign_count": int.from_bytes(ad[33:37], "big")}
    if out["flags"] & AT:
        if len(ad) < 55:
            raise PasskeyError("attested credential data too short")
        n = int.from_bytes(ad[53:55], "big")
        out["cred_id"] = ad[55:55 + n]
        out["cose_key"], _ = cbor_decode(ad, 55 + n)
    return out


def cose_to_key(cose):
    """COSE public key -> (alg, SubjectPublicKeyInfo DER)."""
    kty, alg = cose.get(1), cose.get(3)
    if kty == 2 and alg == ES256 and cose.get(-1) == 1:
        x, y = cose.get(-2), cose.get(-3)
        key = ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"),
                                            ec.SECP256R1()).public_key()
    elif kty == 3 and alg == RS256:
        key = rsa.RSAPublicNumbers(int.from_bytes(cose[-2], "big"), int.from_bytes(cose[-1], "big")).public_key()
    else:
        raise PasskeyError("unsupported key type")
    return alg, key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def verify_signature(alg, spki, signature, signed):
    key = serialization.load_der_public_key(spki)
    try:
        if alg == ES256:
            key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
        elif alg == RS256:
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
        else:
            raise PasskeyError("unsupported key type")
    except InvalidSignature:
        raise PasskeyError("signature doesn't match")


def origin_ok(origin, rp_id):
    """The page's origin must be the passkey's own https address. Browsers also
    allow http://localhost, which is handy for testing on the Pi itself."""
    if origin == "https://" + rp_id:
        return True
    return rp_id == "localhost" and bool(re.fullmatch(r"http://localhost(:[0-9]+)?", origin or ""))


# ------------------------------------------------------------------ ceremonies
class Passkeys:
    """Challenges live in memory: one use each, five minutes."""

    def __init__(self, store):
        self.store = store
        self.pending = {}

    def _challenge(self, purpose, rp_id):
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v[1] > now}
        c = secrets.token_bytes(32)
        self.pending[b64e(c)] = (purpose, now + CHALLENGE_SECONDS, rp_id)
        return b64e(c)

    def _client_data(self, raw_b64, kind, purpose):
        raw = b64d(raw_b64)
        try:
            cd = json.loads(raw)
        except ValueError:
            raise PasskeyError("bad client data")
        if cd.get("type") != kind:
            raise PasskeyError("wrong request type")
        got = self.pending.pop(cd.get("challenge", ""), None)
        if not got or got[0] != purpose or got[1] < time.time():
            raise PasskeyError("this request expired; try again")
        return cd, raw, got[2]

    def user_id(self):
        uid = self.store.get_setting("passkey_user_id")
        if not uid:
            uid = b64e(secrets.token_bytes(16))
            self.store.set_setting("passkey_user_id", uid)
        return uid

    def creation_options(self, rp_id):
        return {
            "challenge": self._challenge("create", rp_id),
            "rp": {"id": rp_id, "name": "Texts"},
            "user": {"id": self.user_id(), "name": "Texts", "displayName": "Texts"},
            "pubKeyCredParams": [{"type": "public-key", "alg": ES256}, {"type": "public-key", "alg": RS256}],
            "authenticatorSelection": {"residentKey": "required", "requireResidentKey": True,
                                       "userVerification": "required"},
            "attestation": "none",
            "timeout": CHALLENGE_SECONDS * 1000,
            "excludeCredentials": [{"type": "public-key", "id": p["id"]} for p in self.store.passkeys()
                                   if p["rp_id"] == rp_id],
        }

    def register(self, body, name):
        cd, _, rp_id = self._client_data(body.get("clientDataJSON", ""), "webauthn.create", "create")
        if not origin_ok(cd.get("origin"), rp_id):
            raise PasskeyError("wrong address")
        att, _ = cbor_decode(b64d(body.get("attestationObject", "")))
        ad = parse_auth_data(att.get("authData", b""))
        if ad["rp_id_hash"] != hashlib.sha256(rp_id.encode()).digest():
            raise PasskeyError("wrong address")
        if not ad["flags"] & UP or not ad["flags"] & UV or "cred_id" not in ad:
            raise PasskeyError("the device didn't confirm it's you")
        alg, spki = cose_to_key(ad["cose_key"])
        cid = b64e(ad["cred_id"])
        self.store.add_passkey(cid, rp_id, alg, spki, ad["sign_count"], (name or "Passkey")[:60])
        return cid

    def request_options(self, rp_id):
        return {"challenge": self._challenge("get", rp_id), "rpId": rp_id,
                "userVerification": "required", "timeout": CHALLENGE_SECONDS * 1000, "allowCredentials": []}

    def authenticate(self, body):
        cred = self.store.passkey(str(body.get("id", "")))
        if not cred:
            raise PasskeyError("this passkey isn't set up here (it may have been removed)")
        cd, raw_cd, _ = self._client_data(body.get("clientDataJSON", ""), "webauthn.get", "get")
        if not origin_ok(cd.get("origin"), cred["rp_id"]):
            raise PasskeyError("wrong address")
        auth_data = b64d(body.get("authenticatorData", ""))
        ad = parse_auth_data(auth_data)
        if ad["rp_id_hash"] != hashlib.sha256(cred["rp_id"].encode()).digest():
            raise PasskeyError("wrong address")
        if not ad["flags"] & UP or not ad["flags"] & UV:
            raise PasskeyError("the device didn't confirm it's you")
        verify_signature(cred["alg"], cred["public_key"], b64d(body.get("signature", "")),
                         auth_data + hashlib.sha256(raw_cd).digest())
        # Synced passkeys (iCloud Keychain) always report 0; others count up.
        if ad["sign_count"] and ad["sign_count"] <= cred["sign_count"]:
            raise PasskeyError("this passkey looks copied; remove it and make a new one")
        self.store.used_passkey(cred["id"], ad["sign_count"])
        return cred
