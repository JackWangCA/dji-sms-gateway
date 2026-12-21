"""HTTP layer: login, JSON API, installable web app (manifest, icons, service worker)."""
import gzip
import html
import http.server
import json
import logging
import re
import time
import urllib.parse
from importlib import resources

from . import __version__, config as C, icons, modem as M
from .passkeys import PasskeyError
from .store import reply_address

log = logging.getLogger("smsgate.web")
COOKIE = "smsgate_session"
LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
SESSION_SECONDS = 90 * 86400

LOGIN_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><base href="__BASE__">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="apple-mobile-web-app-title" content="Texts">
<link rel="manifest" href="manifest.webmanifest"><link rel="apple-touch-icon" href="icon-180.png?v=__VERSION__">
<meta name="theme-color" content="#FAF9F5" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#1A1918" media="(prefers-color-scheme: dark)">
<link rel="preload" href="fonts/serif-latin.woff2" as="font" type="font/woff2" crossorigin>
<title>Sign in to Texts</title>
<style>
@font-face{font-family:"Texts Serif";src:url(fonts/serif-latin.woff2) format("woff2");font-weight:200 900;font-display:swap}
@font-face{font-family:"Texts Sans";src:url(fonts/sans-latin.woff2) format("woff2");font-weight:100 900;font-display:swap}
:root{--bg:#FAF9F5;--surface:#FFFFFF;--ink:#141413;--body:#3D3D3A;--muted:#73726C;--line:#DEDCD1;--accent:#B4552F;--on-accent:#fff;--bad:#A3486A}
@media (prefers-color-scheme:dark){:root{--bg:#1A1918;--surface:#262624;--ink:#FAF9F5;--body:#D1CFC5;--muted:#9C9A92;--line:#3D3D3A;--accent:#D97757;--on-accent:#141413;--bad:#E08AA6}}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;background:var(--bg);color:var(--body);-webkit-font-smoothing:antialiased;
 font:17px/1.5 "Texts Sans",-apple-system,"PingFang SC","Hiragino Sans GB",sans-serif}
main{width:min(400px,100% - 48px);margin:0 auto;padding-top:max(16vh,calc(env(safe-area-inset-top) + 56px))}
img{width:56px;height:56px;border-radius:13px;display:block}
h1{font:500 40px/1.1 "Texts Serif",Georgia,serif;color:var(--ink);letter-spacing:-.01em;margin:28px 0 10px}
p.sub{margin:0 0 32px}
label{display:block;color:var(--ink);font-weight:600;font-size:15px;margin-bottom:8px}
input{width:100%;font:inherit;padding:12px 14px;border:1px solid var(--line);border-radius:10px;background:var(--surface);color:var(--ink);outline:none}
input:focus-visible{border-color:var(--accent);outline:3px solid color-mix(in srgb,var(--accent) 25%,transparent);outline-offset:0}
button{margin-top:16px;width:100%;font:inherit;font-weight:600;padding:13px;border:0;border-radius:10px;background:var(--accent);color:var(--on-accent);cursor:pointer}
button:focus-visible{outline:3px solid var(--ink);outline-offset:2px}
.err{color:var(--bad);font-size:15px;margin:12px 0 0}
.foot{font-size:14px;color:var(--muted);margin-top:40px}
button.quiet{background:transparent;color:var(--ink);border:1px solid var(--line)}
.or{text-align:center;color:var(--muted);font-size:14px;margin:22px 0 4px}
</style></head><body><main>
<img src="icon-180.png?v=__VERSION__" alt="">
<h1>Texts</h1><p class="sub">Sign in to read the texts arriving at your DJI dongle.</p>
<div id="pk" hidden><button type="button" id="pkbtn">Sign in with a passkey</button>
<p class="or">or use your password</p></div>
<form method="post" action="login">
<label for="pw">Password</label>
<input id="pw" name="password" type="password" autocomplete="current-password" autofocus required>
{error}<button type="submit" id="pwbtn">Sign in</button></form>
<p class="foot">smsgate __VERSION__</p></main>
<script>
(() => {
  if (!window.PublicKeyCredential || !isSecureContext) return;
  const d = s => Uint8Array.from(atob(s.replaceAll("-", "+").replaceAll("_", "/")), c => c.charCodeAt(0));
  const e = b => btoa(String.fromCharCode(...new Uint8Array(b))).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
  const box = document.getElementById("pk"), btn = document.getElementById("pkbtn");
  box.hidden = false;
  document.getElementById("pwbtn").classList.add("quiet");
  document.getElementById("pw").removeAttribute("autofocus");
  const post = (url, body) => fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)})
    .then(async r => { const j = await r.json().catch(() => ({})); if (!r.ok) throw new Error(j.error || "Couldn't sign in"); return j; });
  function show(msg) {
    let p = document.querySelector(".err");
    if (!p) { p = document.createElement("p"); p.className = "err"; p.setAttribute("role", "alert"); box.after(p); }
    p.textContent = msg;
  }
  btn.onclick = async () => {
    btn.disabled = true;
    try {
      const o = await post("login/passkey/options", {});
      const cred = await navigator.credentials.get({publicKey: {...o, challenge: d(o.challenge)}});
      const r = cred.response;
      await post("login/passkey", {id: cred.id, clientDataJSON: e(r.clientDataJSON),
        authenticatorData: e(r.authenticatorData), signature: e(r.signature)});
      location.replace("./");
    } catch (err) {
      if (err.name !== "NotAllowedError" && err.name !== "AbortError") show(err.message);
    } finally { btn.disabled = false; }
  };
})();
</script></body></html>"""

COMPRESSIBLE = {"text/html", "text/javascript", "application/json", "application/manifest+json", "text/plain"}

SW_JS = r"""// smsgate service worker: offline cache + notifications
const VERSION = "__VERSION__";
const SHELL = "smsgate-shell-" + VERSION;
const DATA = "smsgate-data";
const STATIC = ["manifest.webmanifest", "icon-180.png", "icon-192.png", "icon-512.png",
                "fonts/serif-latin.woff2", "fonts/sans-latin.woff2"];

self.addEventListener("install", e => {
  // cache: "reload" skips the browser's HTTP cache, so a new version never re-caches old files
  e.waitUntil(caches.open(SHELL).then(c => c.addAll(STATIC.map(u => new Request(u, {cache: "reload"}))))
    .then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(
    keys.filter(k => k.startsWith("smsgate-shell-") && k !== SHELL).map(k => caches.delete(k))
  )).then(() => self.clients.claim()));
});

const scope = () => new URL(self.registration.scope);
const rel = url => url.pathname.startsWith(scope().pathname) ? url.pathname.slice(scope().pathname.length) : null;

async function fromCache(cacheName, key, extraHeaders) {
  const hit = await (await caches.open(cacheName)).match(key);
  if (!hit) return null;
  if (!extraHeaders) return hit;
  const headers = new Headers(hit.headers);
  for (const [k, v] of Object.entries(extraHeaders)) headers.set(k, v);
  return new Response(await hit.blob(), {status: hit.status, headers});
}

self.addEventListener("fetch", e => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== location.origin) return;
  const path = rel(url);
  if (path === null) return;

  // The app page: open instantly from the saved copy and refresh that copy in the background.
  // (A new app version clears the old copy on activation, so updates still show up right away.)
  if (req.mode === "navigate" && (path === "" || path === "index.html")) {
    e.respondWith((async () => {
      const cached = await fromCache(SHELL, "./");
      const network = fetch(req).then(async res => {
        if (res.ok && !res.redirected && (res.headers.get("Content-Type") || "").includes("text/html")
            && res.headers.get("X-Smsgate-Page") === "app") {
          await (await caches.open(SHELL)).put("./", res.clone());
        }
        return res;
      });
      if (cached) { e.waitUntil(network.catch(() => {})); return cached; }
      try { return await network; }
      catch {
        return new Response("<h1 style='font-family:system-ui'>Offline</h1><p style='font-family:system-ui'>Can't reach your Pi, and this phone has no saved copy yet.</p>",
                            {headers: {"Content-Type": "text/html; charset=utf-8"}});
      }
    })());
    return;
  }
  if (path === "api/wait") return;      // live change feed: never cached
  // Data: network first; remember the last good answer for offline use.
  if (path.startsWith("api/") && !path.startsWith("api/push")) {
    e.respondWith((async () => {
      try {
        const res = await fetch(req);
        if (res.ok) (await caches.open(DATA)).put(req.url, res.clone());
        return res;
      } catch {
        return (await fromCache(DATA, req.url, {"X-From-Cache": "1"})) ||
          new Response(JSON.stringify({error: "offline"}), {status: 503,
            headers: {"Content-Type": "application/json", "X-From-Cache": "1"}});
      }
    })());
    return;
  }
  if (STATIC.includes(path)) {
    e.respondWith(fromCache(SHELL, req).then(hit => hit || fetch(req)));
  }
});

self.addEventListener("message", e => {
  if (e.data && e.data.type === "logout") {
    e.waitUntil(caches.keys().then(keys => Promise.all(keys.map(k => caches.delete(k)))));
  }
});

self.addEventListener("push", e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch { d = {body: e.data && e.data.text()}; }
  const jobs = [self.registration.showNotification(d.title || "New text", {
    body: d.body || "", tag: d.tag || "smsgate", renotify: true,
    icon: "icon-192.png", badge: "icon-192.png", data: {url: d.url || "./"},
  })];
  if (typeof d.unread === "number" && self.navigator.setAppBadge) {
    jobs.push(d.unread ? self.navigator.setAppBadge(d.unread) : self.navigator.clearAppBadge());
  }
  e.waitUntil(Promise.all(jobs).catch(() => {}));
});

self.addEventListener("notificationclick", e => {
  e.notification.close();
  const target = new URL(e.notification.data && e.notification.data.url || "./", self.registration.scope).href;
  e.waitUntil(clients.matchAll({type: "window", includeUncontrolled: true}).then(list => {
    for (const w of list) {
      if (w.url.startsWith(self.registration.scope) && "focus" in w) {
        w.postMessage({type: "open", url: target});
        return w.focus();
      }
    }
    return clients.openWindow(target);
  }));
});
"""


def manifest():
    return {
        "name": "Texts", "short_name": "Texts", "id": "./", "start_url": "./", "scope": "./",
        "display": "standalone", "background_color": "#FAF9F5", "theme_color": "#FAF9F5",
        "icons": [{"src": f"icon-{s}.png?v={__version__}", "sizes": f"{s}x{s}", "type": "image/png", "purpose": "any"}
                  for s in (192, 512)] + [{"src": f"icon-512.png?v={__version__}", "sizes": "512x512", "type": "image/png",
                                           "purpose": "maskable"}],
    }


ROUTES = []


def route(method, pattern):
    def deco(fn):
        ROUTES.append((method, re.compile(pattern + "$"), fn))
        return fn
    return deco


class ApiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def make_handler(gw):
    base = gw.cfg["web"]["base_path"]
    base_attr = html.escape(base, quote=True)

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "smsgate"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            log.debug("%s " + fmt, self.client_address[0], *args)

        # -------------------------------------------------- helpers
        def peer_is_local(self):
            return self.client_address[0] in LOOPBACK and not self.headers.get("X-Forwarded-For")

        def client_ip(self):
            peer, xff = self.client_address[0], self.headers.get("X-Forwarded-For")
            return xff.split(",")[0].strip() if peer in LOOPBACK and xff else peer

        def https(self):
            host = (self.headers.get("Host") or "").split(":")[0]
            return self.headers.get("X-Forwarded-Proto", "") == "https" or host.endswith(".ts.net")

        def rp_id(self):
            host = (self.headers.get("Host") or "").split(":")[0].lower()
            if host == "localhost" and self.peer_is_local():
                return host
            if not self.https() or not host or not re.fullmatch(r"[a-z0-9.-]+", host):
                raise ApiError(400, "Passkeys only work at the app's https:// address")
            return host

        def token(self):
            for part in self.headers.get("Cookie", "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == COOKIE:
                    return v
            return None

        def cookie(self, value, max_age):
            secure = "; Secure" if self.https() else ""
            return f"{COOKIE}={value}; Path={base}; Max-Age={max_age}; HttpOnly; SameSite=Lax{secure}"

        def send(self, code, body=b"", ctype="application/json; charset=utf-8", headers=None):
            data = body if isinstance(body, bytes) else body.encode()
            gz = (len(data) > 1024 and ctype.split(";")[0] in COMPRESSIBLE
                  and "gzip" in self.headers.get("Accept-Encoding", ""))
            if gz:
                data = gzip.compress(data, 6)
            self.send_response(code)
            if getattr(self, "_renewed_cookie", None) and "Set-Cookie" not in (headers or {}):
                self.send_header("Set-Cookie", self._renewed_cookie)    # sliding session: refresh the browser's copy
            self._renewed_cookie = None
            self.send_header("Content-Type", ctype)
            if gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            hdrs = {"Cache-Control": "no-store", **(headers or {})}
            for k, v in hdrs.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def json(self, obj, code=200):
            self.send(code, json.dumps(obj, ensure_ascii=False))

        def redirect(self, where, headers=None):
            self.send(303, b"", "text/plain", {"Location": base + where, **(headers or {})})

        def rel(self):
            path = urllib.parse.urlparse(self.path).path
            if base != "/" and path == base.rstrip("/"):
                return None                       # add the trailing slash
            if path.startswith(base):
                return path[len(base):]
            return path.lstrip("/")               # proxy that strips the mount path

        def page(self, name):
            text = resources.files("smsgate").joinpath(name).read_text("utf-8")
            return text.replace("__BASE__", base_attr).replace("__VERSION__", __version__)

        def read_body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 65536:
                self.close_connection = True
                raise ApiError(413, "request too large")
            self._body = self.rfile.read(n) if n else b""

        def body_json(self):
            try:
                return json.loads(self._body or b"{}")
            except ValueError:
                raise ApiError(400, "invalid JSON")

        # -------------------------------------------------- dispatch
        def do_GET(self):
            self.dispatch("GET")

        def do_HEAD(self):
            self.dispatch("GET")

        def do_POST(self):
            self.dispatch("POST")

        def do_DELETE(self):
            self.dispatch("DELETE")

        def dispatch(self, method):
            self._body = b""
            self._renewed_cookie = None
            rel = self.rel()
            try:
                if method != "GET":
                    self.read_body()             # always consume it: keeps HTTP keep-alive in sync
                if rel is None:
                    return self.redirect("")
                if rel == "healthz" and method == "GET":
                    out = {"ok": True, "version": __version__}
                    if self.peer_is_local():
                        out["status"] = gw.status_snapshot()
                    return self.json(out)
                if rel == "login":
                    return self.login(method)
                if rel in ("login/passkey/options", "login/passkey") and method == "POST":
                    return self.passkey_login(rel.endswith("options"))
                if rel == "logout" and method == "POST":
                    gw.store.end_session(self.token())
                    return self.redirect("login", {"Set-Cookie": self.cookie("", 0)})
                if method == "GET" and rel in ("fonts/serif-latin.woff2", "fonts/sans-latin.woff2"):
                    data = (resources.files("smsgate") / rel).read_bytes()
                    return self.send(200, data, "font/woff2", {"Cache-Control": "public, max-age=31536000, immutable"})
                if method == "GET" and rel in ("icon-180.png", "icon-192.png", "icon-512.png"):
                    size = int(rel[5:-4])
                    return self.send(200, icons.icon(size), "image/png", {"Cache-Control": "no-cache"})   # icon changes between versions
                if method == "GET" and rel == "manifest.webmanifest":
                    return self.send(200, json.dumps(manifest()), "application/manifest+json")
                if method == "GET" and rel == "sw.js":
                    return self.send(200, SW_JS.replace("__VERSION__", __version__), "text/javascript; charset=utf-8",
                                     {"Cache-Control": "no-cache", "Service-Worker-Allowed": base})

                renewed = gw.store.check_session(self.token())
                authed = renewed is not None
                if renewed:
                    self._renewed_cookie = self.cookie(self.token(), SESSION_SECONDS)
                if method == "GET" and rel in ("", "index.html"):
                    if not authed:
                        return self.redirect("login")
                    return self.send(200, self.page("app.html"), "text/html; charset=utf-8",
                                     {"X-Smsgate-Page": "app"})
                if rel.startswith("api/"):
                    if not authed:
                        raise ApiError(401, "login required")
                    if method != "GET" and self.headers.get("X-Requested-With") != "smsgate":
                        raise ApiError(403, "missing X-Requested-With header")
                    for m, rx, fn in ROUTES:
                        match = rx.match(rel)
                        if m == method and match:
                            args = [urllib.parse.unquote(g) for g in match.groups()]
                            result = fn(self, gw, *args)
                            if method != "GET":
                                gw.bump()                # let other open devices refresh now
                            if result is not None:       # None = route already sent its response
                                self.json(result)
                            return
                raise ApiError(404, "not found")
            except ApiError as e:
                self.json({"error": e.message}, e.code)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                log.exception("request failed")
                try:
                    self.json({"error": f"server error: {e}"}, 500)
                except Exception:
                    pass

        def passkey_login(self, options):
            ip = self.client_ip()
            count, until = gw.fails.get(ip, (0, 0))
            if until > time.time():
                raise ApiError(429, f"Too many attempts. Try again in {int(until - time.time()) + 1} seconds.")
            if options:
                return self.json(gw.passkeys.request_options(self.rp_id()))
            try:
                cred = gw.passkeys.authenticate(self.body_json())
            except (PasskeyError, ValueError, KeyError, TypeError) as e:
                count += 1
                gw.fails[ip] = (count, time.time() + min(2 ** count, 900) if count >= 5 else 0)
                log.warning("failed passkey login from %s: %s", ip, e)
                raise ApiError(401, f"Couldn't sign in with that passkey: {e}")
            gw.fails.pop(ip, None)
            log.info("passkey login (%s) from %s", cred["name"], ip)
            return self.send(200, json.dumps({"ok": True}),
                             headers={"Set-Cookie": self.cookie(gw.store.new_session(), SESSION_SECONDS)})

        def login(self, method):
            def form(msg="", code=200):
                err = f'<p class="err" role="alert">{html.escape(msg)}</p>' if msg else ""
                return self.send(code, LOGIN_HTML.replace("{error}", err).replace("__BASE__", base_attr)
                                 .replace("__VERSION__", __version__), "text/html; charset=utf-8")
            if method == "GET":
                if gw.store.valid_session(self.token()):
                    return self.redirect("")
                return form()
            ip = self.client_ip()
            count, until = gw.fails.get(ip, (0, 0))
            if until > time.time():
                return form(f"Too many attempts. Try again in {int(until - time.time()) + 1} seconds.", 429)
            fields = urllib.parse.parse_qs(self._body[:4096].decode("utf-8", "replace"))
            password = fields.get("password", [""])[0]
            if password and C.check_password(password, gw.password_hash()):
                gw.fails.pop(ip, None)
                log.info("login from %s", ip)
                return self.redirect("", {"Set-Cookie": self.cookie(gw.store.new_session(), SESSION_SECONDS)})
            count += 1
            gw.fails[ip] = (count, time.time() + min(2 ** count, 900) if count >= 5 else 0)
            log.warning("failed login from %s (%d)", ip, count)
            time.sleep(0.5)
            return form("That password isn't right.", 401)

    return Handler


# ---------------------------------------------------------------- API routes
@route("GET", r"api/conversations")
def api_conversations(h, gw):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(h.path).query).get("q", [""])[0].strip()
    return {"conversations": gw.store.conversations(q or None), "unread": gw.store.unread_total(),
            "latest_code": gw.store.latest_code(), "status": gw.brief_status()}


@route("GET", r"api/conversations/([^/]+)/messages")
def api_messages(h, gw, peer):
    meta = gw.store.conversation_meta(peer)
    convs = {c["peer"]: c for c in gw.store.conversations()}
    c = convs.get(peer, {})
    return {"peer": peer, "display": c.get("display", peer), "address": c.get("address", peer),
            "reply_to": reply_address(peer), "name": meta.get("name"), "auto_name": c.get("auto_name"),
            "pinned": bool(meta.get("pinned")), "muted": bool(meta.get("muted")),
            "messages": gw.store.messages(peer), "can_send": gw.can_send()}


@route("POST", r"api/conversations/([^/]+)/read")
def api_read(h, gw, peer):
    gw.store.mark_read(peer)
    return {"ok": True, "unread": gw.store.unread_total()}


@route("POST", r"api/read-all")
def api_read_all(h, gw):
    gw.store.mark_all_read()
    return {"ok": True, "unread": 0}


@route("POST", r"api/conversations/([^/]+)")
def api_update_conversation(h, gw, peer):
    body = h.body_json()
    gw.store.update_conversation(peer, **{k: body[k] for k in ("name", "pinned", "muted") if k in body})
    return {"ok": True}


@route("DELETE", r"api/conversations/([^/]+)")
def api_delete_conversation(h, gw, peer):
    return {"ok": True, "deleted": gw.store.delete_conversation(peer)}


@route("DELETE", r"api/messages/(\d+)")
def api_delete_message(h, gw, mid):
    return {"ok": True, "deleted": gw.store.delete_message(int(mid))}


@route("POST", r"api/messages/(\d+)/retry")
def api_retry(h, gw, mid):
    if not gw.store.retry(int(mid)):
        raise ApiError(404, "nothing to retry")
    gw.wake.set()
    return {"ok": True}


@route("POST", r"api/send")
def api_send(h, gw):
    body = h.body_json()
    to = re.sub(r"[\s\-().]", "", str(body.get("to", "")))
    text = str(body.get("text", ""))
    if not gw.can_send():
        raise ApiError(403, "sending is turned off on this gateway")
    if not re.fullmatch(r"\+?\d{3,20}", to):
        raise ApiError(400, "Enter a phone number (digits, optional + and country code)")
    if not text.strip():
        raise ApiError(400, "Message is empty")
    try:
        parts = M.segments(text)
    except Exception:
        raise ApiError(400, "Message can't be encoded")
    if parts > M.MAX_PARTS:
        raise ApiError(400, f"Message is too long ({parts} texts; limit {M.MAX_PARTS})")
    limit = gw.send_limit()
    if limit and gw.store.sends_last_hour() >= limit:
        raise ApiError(429, f"Sending limit reached ({limit} per hour). Try again later.")
    mid = gw.store.queue_outgoing(to, text)
    gw.wake.set()
    from .store import peer_key
    return {"ok": True, "id": mid, "peer": peer_key(to), "parts": parts}


@route("GET", r"api/wait")
def api_wait(h, gw):
    """Long poll: answers as soon as anything changes (or after ~20 s) with the change counter."""
    q = urllib.parse.parse_qs(urllib.parse.urlparse(h.path).query)
    try:
        since = int(q.get("since", ["-1"])[0])
    except ValueError:
        since = -1
    return {"version": gw.wait_change(since, 20)}


@route("GET", r"api/status")
def api_status(h, gw):
    return gw.full_status()


@route("GET", r"api/push/key")
def api_push_key(h, gw):
    if not gw.push:
        raise ApiError(501, "notifications unavailable: install python3-cryptography on the Pi")
    return {"key": gw.push.public_key}


@route("POST", r"api/push/subscribe")
def api_push_subscribe(h, gw):
    if not gw.push:
        raise ApiError(501, "notifications unavailable")
    body = h.body_json()
    sub = body.get("subscription") or {}
    keys = sub.get("keys") or {}
    endpoint = sub.get("endpoint", "")
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise ApiError(400, "invalid subscription")
    gw.store.add_push(endpoint, keys["p256dh"], keys["auth"], bool(body.get("hide_content")),
                      str(body.get("label", ""))[:80])
    return {"ok": True}


@route("POST", r"api/push/settings")
def api_push_settings(h, gw):
    body = h.body_json()
    return {"ok": bool(gw.store.update_push(str(body.get("endpoint", "")), bool(body.get("hide_content"))))}


@route("POST", r"api/push/unsubscribe")
def api_push_unsubscribe(h, gw):
    return {"ok": bool(gw.store.remove_push(str(h.body_json().get("endpoint", ""))))}


@route("POST", r"api/push/test")
def api_push_test(h, gw):
    endpoint = str(h.body_json().get("endpoint", ""))
    subs = [s for s in gw.store.push_subs() if not endpoint or s["endpoint"] == endpoint]
    if not subs or not gw.push:
        raise ApiError(404, "This device isn't subscribed to notifications")
    results = [gw.push.send(s, {"title": "Notifications are on", "body": "New texts will show up here.",
                                "tag": "smsgate-test", "url": "./#/settings"}) for s in subs]
    if not any(200 <= r < 300 for r in results):
        raise ApiError(502, f"Push service answered {results}")
    return {"ok": True}


@route("POST", r"api/password")
def api_password(h, gw):
    body = h.body_json()
    if not C.check_password(str(body.get("current", "")), gw.password_hash()):
        raise ApiError(400, "Current password isn't right")
    new = str(body.get("new", ""))
    if len(new) < 8:
        raise ApiError(400, "Use at least 8 characters")
    gw.store.set_setting("password_hash", C.hash_password(new))
    gw.store.end_all_sessions()
    token = gw.store.new_session()
    h.send(200, json.dumps({"ok": True}), headers={"Set-Cookie": h.cookie(token, SESSION_SECONDS)})
    return None


@route("POST", r"api/sending")
def api_sending(h, gw):
    try:
        limit = int(h.body_json().get("per_hour", 0))
    except (TypeError, ValueError):
        raise ApiError(400, "Limit must be a whole number")
    if not 0 <= limit <= 10000:
        raise ApiError(400, "Limit must be between 0 (no limit) and 10000")
    gw.store.set_setting("max_sends_per_hour", str(limit))
    return {"ok": True, "per_hour": limit}


@route("POST", r"api/light")
def api_light(h, gw):
    on = h.body_json().get("on")
    if not isinstance(on, bool):
        raise ApiError(400, "Say on: true or false")
    gw.store.set_setting("light", "on" if on else "off")
    gw.wake.set()                              # the modem loop applies it right away
    return {"ok": True, "on": on}


@route("GET", r"api/passkeys")
def api_passkeys(h, gw):
    return {"passkeys": [{k: p[k] for k in ("id", "name", "created", "last_used")} for p in gw.store.passkeys()],
            "here": h.https() or (h.headers.get("Host", "").split(":")[0] == "localhost" and h.peer_is_local())}


@route("POST", r"api/passkeys/options")
def api_passkey_options(h, gw):
    return gw.passkeys.creation_options(h.rp_id())


@route("POST", r"api/passkeys")
def api_passkey_add(h, gw):
    body = h.body_json()
    try:
        cid = gw.passkeys.register(body, str(body.get("name") or "Passkey"))
    except (PasskeyError, ValueError, KeyError, TypeError) as e:
        raise ApiError(400, f"Couldn't save the passkey: {e}")
    log.info("passkey added: %s", body.get("name"))
    return {"ok": True, "id": cid}


@route("DELETE", r"api/passkeys/([A-Za-z0-9_-]+)")
def api_passkey_delete(h, gw, cid):
    if not gw.store.delete_passkey(cid):
        raise ApiError(404, "No such passkey")
    return {"ok": True}


@route("POST", r"api/logout-all")
def api_logout_all(h, gw):
    gw.store.end_all_sessions()
    h.send(200, json.dumps({"ok": True}), headers={"Set-Cookie": h.cookie("", 0)})
    return None
