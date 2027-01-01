import contextvars
import logging
import queue
import re
import threading
import time
from collections import OrderedDict, deque
from contextvars import ContextVar

from .apps import (admin, almanac, ask, boards, checkin, health, jobs, knowledge, locate, mail, news, polls, search,
                   signal, skywarn, weather)
from .backup import Backups
from .db import DB, HANDLE
from .outbox import Outbox
from .text import clip, paginate, size
from .webui import WebUI

log = logging.getLogger("meshboard")
SESSION_SECONDS = 1800
APPS = {"B": boards, "M": mail, "N": news, "V": polls, "C": checkin, "J": jobs, "L": locate, "W": weather, "S": skywarn,
        "U": almanac, "K": knowledge, "Q": ask, "F": search, "T": signal, "H": health, "X": admin}
NAMES = {"BOARD": "B", "BOARDS": "B", "MAIL": "M", "NEWS": "N", "POLL": "V", "POLLS": "V", "VOTE": "V", "CHECKIN": "C",
         "ROLL": "C", "JOB": "J", "JOBS": "J", "DISPATCH": "J", "LOCATE": "L", "WHERE": "L", "WEATHER": "W",
         "SKYWARN": "S", "SKY": "S", "SUN": "U", "MOON": "U", "ALMANAC": "U", "KNOWLEDGE": "K", "WIKI": "K",
         "ASK": "Q", "AI": "Q", "FIND": "F", "SEARCH": "F", "TEST": "T", "PING": "T", "SIGNAL": "T",
         "HEALTH": "H", "NODES": "H", "ADMIN": "X"}
# Each app's letter, its name on the web page, and its label in the radio menu
MENU = [("Messages", [("B", "boards", "B)oards"), ("M", "mail", "M)ail"), ("N", "news", "N)ews"), ("V", "polls", "V)ote in polls")]),
        ("Teams", [("C", "check-in", "C)heck-in"), ("J", "jobs (dispatch)", "J)obs, dispatch"), ("L", "last positions", "L)ast positions")]),
        ("Weather & sky", [("W", "weather", "W)eather"), ("S", "skywarn alerts", "S)kywarn alerts"), ("U", "sun & moon", "U-sun & moon")]),
        ("Look it up", [("K", "knowledge pages", "K)nowledge"), ("Q", "ask the AI", "Q-ask the AI"), ("F", "web search", "F)ind on the web")]),
        ("Radio & settings", [("T", "signal test", "T)est signal"), ("H", "mesh health", "H)ealth of mesh"), ("X", "admin", "X-admin")])]
BREAK = "\f"         # in a reply, starts a new message that is sent without waiting for "+"
VERBS = {"R", "A", "P", "D"}     # apply to whichever app the user opened last
ORIGIN = ContextVar("origin", default="radio")      # where the command being handled came from: "radio" or "web"


class Session:
    def __init__(self):
        self.app = None
        self.board = None
        self.pages = []          # rest of the last long reply
        self.last = ""           # last message sent, for "="
        self.results = []        # last web search
        self.chat = []           # recent questions to the AI, with its answers
        self.signal = None       # how their last message reached us
        self.place = None        # last weather place
        self.touched = time.monotonic()


class Server:
    def __init__(self, cfg, radio, db=None):
        self.cfg, self.radio = cfg, radio
        self.db = db or DB(cfg["server"]["database"], cfg["server"]["boards"])
        lim = cfg["limits"]
        self.outbox = Outbox(radio, lim["send_gap_seconds"], lim["ack_timeout_seconds"], lim["retries"])
        self.search = search.Searcher(self)
        self.asker, self.web = ask.Asker(self), WebUI(self)
        self.library = knowledge.Library(self.db, cfg["knowledge"]["folder"])
        self.weather = weather.Weather(self)
        self.locate = locate.Locator(self)
        self.skywarn = skywarn.Skywarn(self)
        radio.on_sensor, radio.on_position = self.weather.record, self.locate.heard
        self.health, self.backups = health.Health(self), Backups(self)
        self.sessions, self.session_lock = {}, threading.RLock()
        self.seen_packets = OrderedDict()
        self.recent, self.confused, self.refused = {}, {}, {}
        self.inbox = queue.Queue()
        self.started = time.time()

    def start(self):
        self.outbox.start()
        threading.Thread(target=self._loop, daemon=True, name="inbox").start()
        self.radio.start(self.inbox.put)
        self.skywarn.start()
        self.health.start()
        self.backups.start()
        self.web.start()

    def stop(self):
        self.radio.stop()
        self.inbox.put(None)
        self.outbox.stop()
        self.search.stop()
        self.asker.stop()
        self.web.stop()
        self.skywarn.stop()
        self.health.stop()
        self.backups.stop()
        self.weather.stop()
        self.locate.stop()

    def idle(self):
        return not (self.inbox.unfinished_tasks or self.search.busy() or self.weather.busy()
                    or self.locate.busy() or self.asker.busy()) and self.outbox.idle()

    def _loop(self):
        while (msg := self.inbox.get()) is not None:
            try:
                self.receive(msg)
            except Exception:
                log.exception("error handling a message from %s", msg.node)
                self.outbox.put(msg.node, "Server error. Please try again later.")
            finally:
                self.inbox.task_done()

    # incoming
    def receive(self, msg):
        text = msg.text.strip()
        if not text or self._repeated_packet(msg):
            return
        user = self._identify(msg)
        if user is None or not self._within_rate(msg.node):
            return
        with self.session_lock:
            self.session(user["node"]).signal = msg.signal
            answer = self.command(user, text)
        if answer:
            self.reply(user["node"], answer)

    def _repeated_packet(self, msg):
        if not msg.packet_id:
            return False
        key = (msg.node, msg.packet_id)
        if key in self.seen_packets:
            return True
        self.seen_packets[key] = True
        if len(self.seen_packets) > 1000:
            self.seen_packets.popitem(last=False)
        return False

    def _refuse(self, node, why):
        """Say why, but at most hourly per node, so strangers can't make us transmit."""
        if time.monotonic() - self.refused.get(node, -1e9) > 3600:
            self.refused[node] = time.monotonic()
            log.info("refused %s: %s", node, why)
            self.outbox.put(node, why)

    def _identify(self, msg):
        """Returns the user row, or None if this message must not be acted on."""
        user, srv = self.db.user(msg.node), self.cfg["server"]
        if user and user["role"] == "banned":
            return None
        is_owner = msg.node in srv["admins"]
        if not msg.key and (srv["require_encrypted"] or is_owner or (user and user["role"] == "admin")):
            return self._refuse(msg.node, "Please send an encrypted DM. Update to firmware 2.5+, "
                                          "or wait until our radios have swapped keys.")
        if user and user["key"] and user["key"] != msg.key:
            log.warning("key mismatch for %s (%s)", user["handle"], msg.node)
            return self._refuse(msg.node, "Your radio's key has changed. Ask the admin to reset it.")
        if not user:
            role = "admin" if is_owner else "pending" if srv["join"] == "approval" else "user"
            user = self.db.add_user(msg.node, msg.short_name, role, msg.key)
            log.info("new user %s (%s), role %s", user["handle"], msg.node, role)
            if role == "pending":
                for a in self.db.all("SELECT node FROM users WHERE role='admin'"):
                    self.notify(a["node"], f"{user['handle']} {msg.node} wants to join.\nX OK {user['handle']}")
        self.db.run("UPDATE users SET seen=?, key=?, role=? WHERE node=?", time.time(),
                    user["key"] or msg.key, "admin" if is_owner else user["role"], msg.node)
        user = self.db.user(msg.node)
        if user["role"] == "pending":
            return self._refuse(msg.node, f"Hi {user['handle']}, you're waiting for an admin to approve you.")
        return user

    def _within_rate(self, node):
        now, times = time.monotonic(), self.recent.setdefault(node, deque())
        while times and now - times[0] > 60:
            times.popleft()
        limit = self.cfg["limits"]["commands_per_minute"]
        if len(times) > limit:
            return False
        times.append(now)
        if len(times) > limit:
            self.outbox.put(node, "Too many messages. Wait a minute.")
            return False
        return True

    # commands
    def session(self, node):
        key = (node, ORIGIN.get())       # so using the web page doesn't disturb what they were doing by radio
        s = self.sessions.get(key)
        if s is None or time.monotonic() - s.touched > SESSION_SECONDS:
            s = self.sessions[key] = Session()
        s.touched = time.monotonic()
        return s

    def command(self, user, text):
        """Run one command. Returns the reply, or None if there is nothing to say yet."""
        node, s = user["node"], self.session(user["node"])
        low = text.lower()
        if low in ("+", "more", "next"):
            if s.pages:
                s.last = s.pages.pop(0)
                self.send(node, s.last)
                return None
            return "No more. ? = menu"
        if low == "=":
            if not s.last:
                return "Nothing to repeat. ? = menu"
            self.send(node, s.last)
            return None

        if m := re.match(r"([A-Za-z])(\d+)\b(.*)", text, re.S):      # "B1" means "B 1"
            if m[1].upper() in APPS or m[1].upper() in VERBS:
                text = f"{m[1]} {m[2]}{m[3]}"
        text = re.sub(r"^([A-Za-z])\)\s*", r"\1 ", text).strip()     # "B)" as the menu shows it means "B"
        word, _, rest = text.partition(" ")
        word, rest = word.upper(), rest.strip()
        word = NAMES.get(word, word)

        answer = None
        if word in ("?", "HELP", "MENU", "HI", "HELLO"):
            answer = self.help(rest.upper(), user) if rest else self.menu(user)
        elif len(word) == 2 and word[0] == "?":
            answer = self.help(word[1], user)
        elif word == "WEB" and not rest:
            answer = self.web.invite(user)
        elif word == "NAME":
            answer = self.rename(user, rest)
        elif word in APPS and (word != "X" or user["role"] == "admin"):
            if word not in ("T", "H"):      # a quick check shouldn't lose their place in another app
                s.app = word
            answer = APPS[word].handle(self, user, s, rest)
        elif word in VERBS:
            if s.app is None:
                return "Open an app first. ? = menu"
            answer = APPS[s.app].handle(self, user, s, f"{word} {rest}".strip())
        else:
            # Stop after three, so two automatic responders can't talk to each other forever.
            self.confused[node] = self.confused.get(node, 0) + 1
            return "I didn't get that. ? = menu" if self.confused[node] <= 3 else None
        self.confused.pop(node, None)
        return answer

    def available(self, letter, user):
        return not (letter == "X" and user["role"] != "admin"
                    or letter == "F" and not self.cfg["search"]["enabled"]
                    or letter == "Q" and not (self.cfg["ai"]["enabled"] and self.cfg["ollama"]["enabled"]))

    def unread(self, user):
        return self.db.one("SELECT COUNT(*) n FROM mail WHERE recipient=? AND opened IS NULL", user["node"])["n"]

    def menu(self, user):
        """Everything, in two messages: talking to people first, then looking things up."""
        unread = self.unread(user)
        rows = [[label + (f" ({min(unread, 99)} new)" if a == "M" and unread else "")
                 for a, _, label in apps if self.available(a, user)] for _, apps in MENU]
        (boards, mail_, *others), teams, sky, look, radio = rows
        first = [f"{clip(self.cfg['server']['name'], 30)}: hi {user['handle']}", f"{boards}  {mail_}", "  ".join(others),
                 "  ".join(teams[:2]), "  ".join(teams[2:]), "  ".join(sky[:2]), "  ".join(sky[2:])]
        second = ["  ".join(look[:2]), "  ".join(look[2:]), "  ".join(radio[:2]), "  ".join(radio[2:]),
                  "WEB-page sign-in" if self.cfg["web"]["enabled"] else "", "NAME-change yours", "?B = help on B"]
        return BREAK.join("\n".join(line for line in part if line) for part in (first, second))

    def help(self, letter, user):
        letter = NAMES.get(letter, letter)
        if letter not in APPS or (letter == "X" and user["role"] != "admin"):
            return self.menu(user)
        extra = health.ADMIN_HELP if letter == "H" and user["role"] == "admin" else \
            APPS[letter].STAFF_HELP if letter in "CJ" and user["role"] in ("admin", "editor") else ""
        return APPS[letter].HELP + extra

    def rename(self, user, name):
        if not HANDLE.fullmatch(name):
            return "NAME ANN: 2-8 letters or digits, no spaces"
        other = self.db.find_user(name)
        if other and other["node"] != user["node"]:
            return f"{name} is taken"
        self.db.run("UPDATE users SET handle=? WHERE node=?", name, user["node"])
        return f"You are now {name}"

    @staticmethod
    def on_web():
        return ORIGIN.get() == "web"

    def from_web(self, user, text):
        """Run a command typed on the web page."""
        def work():
            ORIGIN.set("web")
            with self.session_lock:
                if answer := self.command(user, text):
                    self.reply(user["node"], answer)
        contextvars.copy_context().run(work)

    @staticmethod
    def background(pool, work, *args):
        """Run work in a pool, still knowing where the command came from."""
        pool.submit(contextvars.copy_context().run, work, *args)

    def say_later(self, seconds, node, text):
        """Send a short extra line unless the timer it returns is cancelled first."""
        where = contextvars.copy_context()
        say = lambda: self.web.push(node, "reply", text) if self.on_web() else self.outbox.put(node, text)
        timer = threading.Timer(seconds, lambda: where.run(say))
        timer.daemon = True
        timer.start()
        return timer

    # outgoing
    def reply(self, node, text):
        """Answer a user, by radio or on the web page, whichever they asked from.
        By radio, sends the first page and keeps the rest for '+'."""
        if self.on_web():
            return self.web.push(node, "reply", text.replace(BREAK, "\n"))
        with self.session_lock:
            s = self.session(node)
            *whole, rest = text.split(BREAK)
            first, *s.pages = paginate(rest, self.cfg["limits"]["message_bytes"])
            s.last = BREAK.join(whole + [first])
        self.send(node, s.last)

    def send(self, node, text):
        for part in text.split(BREAK):
            self.outbox.put(node, part)

    def notify(self, node, text, urgent=False):
        """A message the user did not ask for. Always a single one.
        Urgent ones go to the front of the queue and get two extra tries."""
        self.web.push(node, "note", text)
        if not node.startswith("!"):         # someone who only uses the web page
            return
        page = paginate(text, self.cfg["limits"]["message_bytes"])[0]
        if urgent:
            self.outbox.put(node, page, tries=-2, delay=-1e6)
        else:
            self.outbox.put(node, page)
