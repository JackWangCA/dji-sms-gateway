"""Configuration file (/etc/smsgate/config.toml) and password hashing."""
import copy
import hashlib
import hmac
import json
import os
import secrets
import tomllib

CONFIG_PATH = os.environ.get("SMSGATE_CONFIG", "/etc/smsgate/config.toml")

DEFAULTS = {
    "web": {
        "listen": "0.0.0.0",       # "127.0.0.1" when behind a reverse proxy on the Pi
        "port": 8080,
        "base_path": "/",          # e.g. "/sms/" when sharing a proxy with other services
        "password_hash": "",
    },
    "modem": {
        "port": "/dev/dongle-at",  # "usb" = raw USB via pyusb (macOS)
        "poll_seconds": 10,
        "delete_after_saving": True,
        "allow_sending": True,
        "max_sends_per_hour": 0,     # 0 = no limit
    },
    "access": {
        "tailscale": "none",       # "serve" (your tailnet only), "funnel" (public internet) or "none"
    },
    "storage": {"db": "/var/lib/smsgate/sms.db"},
    "notify": {"ntfy_url": ""},
}

ITERATIONS = 200_000


def load(path=None):
    path = path or CONFIG_PATH
    cfg = copy.deepcopy(DEFAULTS)
    if os.path.exists(path):
        with open(path, "rb") as f:
            data = tomllib.load(f)
        for section, values in data.items():
            cfg.setdefault(section, {}).update(values)
    cfg["web"]["base_path"] = normalize_base(cfg["web"]["base_path"])
    return cfg


def normalize_base(p):
    p = "/" + (p or "").strip().strip("/")
    return p if p == "/" else p + "/"


def _toml_value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(str(v), ensure_ascii=False)   # JSON strings are valid TOML basic strings


def save(cfg, path=None, group_readable_gid=None):
    path = path or CONFIG_PATH
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    lines = ["# smsgate configuration. Change with `sudo smsgate setup`, or edit and",
             "# run `sudo systemctl restart smsgate`.", ""]
    for section, values in cfg.items():
        lines.append(f"[{section}]")
        lines += [f"{k} = {_toml_value(v)}" for k, v in values.items()]
        lines.append("")
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines))
    if group_readable_gid is not None:
        os.chown(tmp, 0, group_readable_gid)
    os.replace(tmp, path)


def hash_password(password):
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt}${dk.hex()}"


def check_password(password, stored):
    try:
        algo, iters, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(dk.hex(), digest)
    except (ValueError, AttributeError):
        return False
