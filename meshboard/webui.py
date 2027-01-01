"""The web page: the same board, for browsers on the local network.

People sign in with a code texted to their radio, so there are no passwords, and nobody can sign in as
someone else without holding their radio. With web.sign_in_code off, a name is enough. Traffic is plain HTTP: anyone who can watch the network could read it."""
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import socket
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .db import HANDLE

log = logging.getLogger("meshboard.webui")
CODE_SECONDS = 600
ACCOUNT_CODE_SECONDS = 86400        # for people without a radio, who may need the code passed on
SESSION_SECONDS = 30 * 86400
WAIT = 25                           # how long a page's request for news is held open
TRIES, ALL_TRIES, TRY_SECONDS = 6, 30, 600       # wrong codes allowed, per address and altogether
PER_MINUTE = 60
MAX_BODY = 8192
# Which lists have numbered lines that can be clicked, and what a click sends
OPENS = {"B": "B #", "M": "M R #", "N": "N R #", "V": "V #", "J": "J #", "K": "K #", "S R": "S R #", "J OLD": "J #"}


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def local(address):
    """Is this address on this computer or the local network?"""
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_private or ip.is_loopback or ip.is_link_local


class WebUI:
    def __init__(self, srv):
        self.srv, self.cfg = srv, srv.cfg["web"]
        self.http = None
        self.news = threading.Condition()
        self.feeds, self.last_id = {}, int(time.time() * 1000)     # ids keep rising across restarts
        self.wrong, self.recent = deque(), {}
        self.expected = {}           # node -> what clicking a line of its next reply should send
        self.stopped = False

    def start(self):
        if not self.cfg["enabled"]:
            return
        try:
            self.http = Listener(("0.0.0.0", self.cfg["port"]), Handler)
        except OSError as e:                 # the radio side matters more, so carry on without the page
            log.error("web page is off: can't use port %s (%s)", self.cfg["port"], e)
            return
        self.http.ui = self
        threading.Thread(target=self.http.serve_forever, daemon=True, name="web").start()
        log.info("web page at %s", self.address())

    def stop(self):
        with self.news:
            self.stopped = True
            self.news.notify_all()
        if self.http:
            self.http.shutdown()
            self.http.server_close()

    def address(self):
        if self.cfg["url"]:
            return self.cfg["url"]
        host = "127.0.0.1"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            try:
                s.connect(("192.0.2.1", 9))      # sends nothing: it only shows which of our addresses is used
                host = s.getsockname()[0]
            except OSError:
                pass
        port = self.http.server_address[1] if self.http else self.cfg["port"]
        return f"http://{host}:{port}"

    # signing in
    def code(self, node, seconds):
        db, now = self.srv.db, time.time()
        db.run("DELETE FROM web_codes WHERE node=? OR expires<?", node, now)
        code = f"{secrets.randbelow(10 ** 8):08}"
        db.run("INSERT OR REPLACE INTO web_codes VALUES(?,?,?)", digest(code), node, now + seconds)
        return f"{code[:4]} {code[4:]}"

    def invite(self, user):
        """The reply to WEB."""
        if not self.cfg["enabled"]:
            return "The web page is turned off"
        if self.srv.on_web():
            return "You're already on the web page"
        if not self.cfg["sign_in_code"]:
            return f"Open {self.address()}\nand type your name: {user['handle']}\nYou must be on the same network"
        return (f"Web code: {self.code(user['node'], CODE_SECONDS)}\nGood for {CODE_SECONDS // 60} minutes at\n"
                f"{self.address()}\nYou must be on the same network")

    def account(self, name, any_user=False):
        """A code for someone without a radio, creating them if they're new. Codes for people who do have
        a radio are only given at the server itself, or an admin could sign in as anyone and read their mail."""
        db = self.srv.db
        if not self.cfg["enabled"]:
            return "The web page is turned off"
        who = db.find_user(name)
        if not who:
            if not HANDLE.fullmatch(name):
                return "Names are 2-8 letters or digits, no spaces"
            node = "web-" + secrets.token_hex(4)
            who = db.add_user(node, name, "user", "")
        elif who["node"].startswith("!") and not any_user:
            return f"{who['handle']} has a radio, and can send WEB from it"
        if who["role"] in ("pending", "banned"):
            return f"{who['handle']} is {who['role']}"
        if not self.cfg["sign_in_code"]:
            return f"{who['handle']} can sign in with that name at {self.address()}"
        long = not who["node"].startswith("!")
        code = self.code(who["node"], ACCOUNT_CODE_SECONDS if long else CODE_SECONDS)
        return f"Web code for {who['handle']}: {code}\nGood for {'24 hours' if long else '10 minutes'} at {self.address()}"

    def sign_in(self, code, address):
        """(session token, None) or (None, what went wrong)"""
        db, now = self.srv.db, time.time()
        with self.news:
            while self.wrong and now - self.wrong[0][0] > TRY_SECONDS:
                self.wrong.popleft()
            if len(self.wrong) >= ALL_TRIES or sum(a == address for _, a in self.wrong) >= TRIES:
                return None, "Too many wrong codes. Wait 10 minutes."
            wanted = digest(re.sub(r"\D", "", code))
            row = db.one("SELECT node FROM web_codes WHERE code=? AND expires>?", wanted, now)
            if not row:
                self.wrong.append((now, address))
                return None, "That code isn't right, or it's too old. Send WEB from your radio for a new one."
            db.run("DELETE FROM web_codes WHERE code=?", wanted)
        return self.session(row["node"]), None

    def session(self, node):
        db, now, token = self.srv.db, time.time(), secrets.token_urlsafe(32)
        db.run("DELETE FROM web_sessions WHERE used<?", now - SESSION_SECONDS)
        db.run("INSERT INTO web_sessions VALUES(?,?,?)", digest(token), node, now)
        log.info("%s signed in to the web page", node)
        return token

    def sign_in_by_name(self, name, create):
        """(session token, None, False) or (None, what went wrong, whether they could create that name)"""
        db = self.srv.db
        if not HANDLE.fullmatch(name):
            return None, "Names are 2-8 letters or digits, no spaces", False
        who = db.find_user(name)
        if not who:
            if self.srv.cfg["server"]["join"] == "approval":
                return None, f"No one is called {name}. Ask the admin to add you.", False
            if not create:
                return None, f"No one is called {name} yet.", True
            who = db.add_user("web-" + secrets.token_hex(4), name, "user", "")
        if who["role"] in ("pending", "banned"):
            return None, f"{who['handle']} can't sign in", False
        return self.session(who["node"]), None, False

    def user(self, token):
        """The signed-in user, or None."""
        db, now = self.srv.db, time.time()
        row = token and db.one("SELECT * FROM web_sessions WHERE token=? AND used>?", digest(token), now - SESSION_SECONDS)
        if not row:
            return None
        if now - row["used"] > 3600:
            db.run("UPDATE web_sessions SET used=? WHERE token=?", now, row["token"])
        user = db.user(row["node"])
        if not user or user["role"] in ("banned", "pending"):
            return None
        # Admin commands stay on the encrypted radio link, since this page isn't encrypted.
        return {**dict(user), "role": "editor" if user["role"] == "admin" else user["role"]}

    def sign_out(self, token):
        self.srv.db.run("DELETE FROM web_sessions WHERE token=?", digest(token))

    # using it
    def push(self, node, kind, text):
        with self.news:
            opens = self.expected.pop(node, "") if kind == "reply" else ""
            self.last_id += 1
            self.feeds.setdefault(node, deque(maxlen=80)).append(
                {"id": self.last_id, "kind": kind, "text": text, "at": int(time.time()), "opens": opens})
            self.news.notify_all()

    def wait(self, node, after):
        """(everything newer than `after`, the newest ID). Waits a while if there's nothing yet."""
        end = time.monotonic() + WAIT
        with self.news:
            while not self.stopped:
                found = [e for e in self.feeds.get(node, ()) if e["id"] > after]
                left = end - time.monotonic()
                if found or left <= 0 or not after:      # a page that has just opened isn't kept waiting
                    return found, self.last_id
                self.news.wait(left)
        return [], after

    def allowed(self, node):
        with self.news:
            now, times = time.monotonic(), self.recent.setdefault(node, deque())
            while times and now - times[0] > 60:
                times.popleft()
            times.append(now)
            return len(times) <= PER_MINUTE

    def command(self, user, text):
        node = user["node"]
        self.push(node, "me", text)
        self.srv.db.run("UPDATE users SET seen=? WHERE node=?", time.time(), node)
        self.expected[node] = self.opens(text)
        self.srv.from_web(user, text)

    @staticmethod
    def opens(text):
        plain = " ".join(text.upper().split())
        return "B R #" if re.fullmatch(r"B ?\d+", plain) else OPENS.get(plain, "")

    def about(self, user):
        from .server import MENU
        return {"name": self.srv.cfg["server"]["name"], "handle": user["handle"], "unread": self.srv.unread(user),
                "menu": [{"title": title, "apps": [{"key": a, "name": name} for a, name, _ in apps
                                                   if a != "T" and self.srv.available(a, user)]} for title, apps in MENU]}


class Listener(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False      # on Windows, reuse would let two programs share the port

    def handle_error(self, request, client_address):
        log.debug("web request failed", exc_info=True)      # browsers often hang up early


class Handler(BaseHTTPRequestHandler):
    server_version, sys_version = "Meshboard", ""
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, *args):
        pass

    def answer(self, status, body, kind="application/json", cookie=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        for name, value in (("Content-Type", kind + "; charset=utf-8"), ("Content-Length", str(len(data))),
                            ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                            ("X-Frame-Options", "DENY"), ("Referrer-Policy", "no-referrer"),
                            ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                             "script-src 'unsafe-inline'; connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'")):
            self.send_header(name, value)
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def token(self):
        m = re.search(r"(?:^|;\s*)meshboard=([\w-]+)", self.headers.get("Cookie") or "")
        return m[1] if m else ""

    def welcome(self):
        if local(self.client_address[0]):
            return True
        self.close_connection = True
        self.answer(403, {"error": "Only for the local network"})
        return False

    def do_GET(self):
        if not self.welcome():
            return
        ui, url = self.server.ui, urlsplit(self.path)
        if url.path == "/":
            return self.answer(200, Path(__file__).with_name("webui.html").read_bytes(), "text/html")
        if url.path == "/api/start":
            return self.answer(200, {"name": ui.srv.cfg["server"]["name"], "code": ui.cfg["sign_in_code"]})
        if url.path not in ("/api/me", "/api/feed"):
            return self.answer(404, {"error": "Not found"})
        user = ui.user(self.token())
        if not user:
            return self.answer(401, {"error": "Sign in first"})
        if url.path == "/api/me":
            return self.answer(200, ui.about(user))
        after = (parse_qs(url.query).get("after") or ["0"])[0]
        events, last = ui.wait(user["node"], int(after) if after.isascii() and after.isdigit() else 0)
        if not ui.user(self.token()):            # signed out or banned while waiting
            return self.answer(401, {"error": "Sign in first"})
        self.answer(200, {"events": events, "last": last, "unread": ui.srv.unread(user)})

    def do_POST(self):
        if not self.welcome():
            return
        ui = self.server.ui
        length = self.headers.get("Content-Length") or ""
        if not length.isdigit() or int(length) > MAX_BODY:
            self.close_connection = True
            return self.answer(413, {"error": "That's too long"})
        raw = self.rfile.read(int(length))
        # Other websites open in the same browser must not be able to send commands.
        origin = self.headers.get("Origin")
        if origin and urlsplit(origin).netloc != self.headers.get("Host") \
                or not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self.answer(403, {"error": "Not allowed"})
        try:
            data = json.loads(raw)
            text = str(data.get("text", "")).strip()
        except (ValueError, AttributeError):
            return self.answer(400, {"error": "Not understood"})
        if self.path == "/api/login":
            new = False
            if ui.cfg["sign_in_code"]:
                token, problem = ui.sign_in(text, self.client_address[0])
            else:
                token, problem, new = ui.sign_in_by_name(text, data.get("create") is True)
            if problem:
                return self.answer(403, {"error": problem, "new": new})
            return self.answer(200, {}, cookie=f"meshboard={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_SECONDS}")
        user = ui.user(self.token())
        if not user:
            return self.answer(401, {"error": "Sign in first"})
        if self.path == "/api/logout":
            ui.sign_out(self.token())
            return self.answer(200, {}, cookie="meshboard=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")
        if self.path != "/api/send":
            return self.answer(404, {"error": "Not found"})
        if not text or len(text) > 2000:
            return self.answer(400, {"error": "Type up to 2000 characters"})
        if not ui.allowed(user["node"]):
            return self.answer(429, {"error": "Too many messages. Wait a minute."})
        try:
            ui.command(user, text)
        except Exception:
            log.exception("a web command failed")
            return self.answer(500, {"error": "Server error. Please try again."})
        self.answer(200, {})
