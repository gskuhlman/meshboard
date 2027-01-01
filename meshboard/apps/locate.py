"""Locate: last known positions that users choose to share."""
import logging
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from ..forecast import compass
from ..radio import Fix
from ..text import ago, clip

log = logging.getLogger("meshboard.locate")
HELP = ("LAST KNOWN POSITIONS\nL = list\nL P note = post yours from GPS\nL P 39.739 -104.990 note = post by hand\n"
        "L ANN = where ANN was\nL ON / L OFF = keep mine updated\nL D = delete mine\nAll users can see these.")
LIST = 8
FRESH = 600          # a position heard this recently is posted without asking the radio again
COORDS = re.compile(r"(-?\d{1,2}\.\d+)[,\s]\s*(-?\d{1,3}\.\d+)(?:\s+(.*))?$", re.S)


def handle(srv, user, s, args):
    db, me = srv.db, user["node"]
    if not args:
        return listing(srv, me)
    verb, _, rest = args.partition(" ")
    word, rest = verb.upper(), rest.strip()
    if word == "P":
        if m := COORDS.match(rest):
            lat, lon = float(m[1]), float(m[2])
            if abs(lat) > 90 or abs(lon) > 180:
                return "Those coordinates aren't valid. Latitude comes first."
            store(db, me, Fix(lat, lon, time.time(), 0), clip(m[3] or "", 100))
            return posted(db, me)
        return srv.locate.submit(me, rest)
    if word == "D" and not rest:
        gone = db.run("DELETE FROM positions WHERE node=?", me).rowcount
        return "Your position is deleted and won't be updated" if gone else "You have no position posted"
    if word in ("ON", "OFF") and not rest:
        if not db.run("UPDATE positions SET auto=? WHERE node=?", word == "ON", me).rowcount:
            return "Post your position first: L P"
        return ("On. Everyone here can see your latest position. L OFF = stop" if word == "ON"
                else "Off. Your last position stays posted. L D = delete it")
    if word == "R" and rest:
        verb = rest
    elif word in ("A", "D", "R"):
        return HELP
    who = db.find_user(verb.strip())
    row = who and db.one("SELECT * FROM positions WHERE node=?", who["node"])
    if not row:
        return f"No position posted by {clip(verb, 20)}. L = list"
    return details(srv, me, who["handle"], row)


def store(db, node, fix, note):
    db.run("""INSERT INTO positions(node,lat,lon,error,heard,note) VALUES(?,?,?,?,?,?) ON CONFLICT(node) DO UPDATE
        SET lat=excluded.lat, lon=excluded.lon, error=excluded.error, heard=excluded.heard, note=excluded.note""",
           node, fix.lat, fix.lon, fix.error, fix.heard, note)


def posted(db, node):
    row = db.one("SELECT * FROM positions WHERE node=?", node)
    return f"Posted {spot(row)}\nL ON = keep updating, L D = delete"


def spot(row):
    return f"{row['lat']:.5f},{row['lon']:.5f}"


def length(srv, metres):
    if srv.cfg["weather"]["units"] == "metric":
        return f"{metres:.0f}m" if metres < 1000 else f"{metres / 1000:.1f}km"
    return f"{metres * 3.28084:.0f}ft" if metres < 300 else f"{metres / 1609.344:.1f}mi"


def between(lat1, lon1, lat2, lon2):
    """(metres, compass direction) from the first point to the second."""
    a, b, d = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    h = math.sin((b - a) / 2) ** 2 + math.cos(a) * math.cos(b) * math.sin(d / 2) ** 2
    bearing = math.degrees(math.atan2(math.sin(d) * math.cos(b),
                                      math.cos(a) * math.sin(b) - math.sin(a) * math.cos(b) * math.cos(d)))
    return 2 * 6371000 * math.asin(min(1, math.sqrt(h))), compass(bearing % 360)


def listing(srv, me):
    rows = srv.db.all("""SELECT p.*, u.handle FROM positions p JOIN users u ON u.node=p.node
        WHERE u.role<>'banned' ORDER BY heard DESC LIMIT ?""", LIST)
    if not rows:
        return "No positions posted yet\nL P note = post yours"
    here, lines = srv.locate.best(me), []
    for r in rows:
        away = ""
        if here and r["node"] != me:
            metres, way = between(here.lat, here.lon, r["lat"], r["lon"])
            away = f" {length(srv, metres)} {way}"
        lines.append(f"{r['handle']} {ago(r['heard'])}{away} {clip(r['note'], 24)}".rstrip())
    return "\n".join(["LAST KNOWN POSITIONS"] + lines + ["L NAME = details"])


def details(srv, me, handle, row):
    age = ago(row["heard"])
    lines = [f"{handle}, {'just now' if age == 'now' else age + ' ago'}:", spot(row)]
    if row["error"] > 50:
        lines.append(f"Approximate, within {length(srv, row['error'])}")
    here = srv.locate.best(me)
    if here and row["node"] != me:
        metres, way = between(here.lat, here.lon, row["lat"], row["lon"])
        lines.append(f"{length(srv, metres)} {way} of your position")
    return "\n".join(lines + ([row["note"]] if row["note"] else []))


class Locator:
    """Finds where a user is, asking their radio if the server hasn't heard lately."""

    def __init__(self, srv):
        self.srv = srv
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="locate")
        self.lock = threading.Lock()
        self.active, self.asked = set(), {}

    def busy(self):
        with self.lock:
            return bool(self.active)

    def stop(self):
        self.pool.shutdown(wait=False, cancel_futures=True)

    def best(self, node):
        """The newest position known without asking: heard by radio, or posted by hand."""
        row = self.srv.db.one("SELECT lat, lon, heard, error FROM positions WHERE node=?", node)
        known = [f for f in (self.srv.radio.position(node), row and Fix(*row)) if f]
        return max(known, key=lambda f: f.heard, default=None)

    def heard(self, node, fix):
        """A position arrived over the air. Kept only for people who turned updates on."""
        self.srv.db.run("UPDATE positions SET lat=?, lon=?, error=?, heard=? WHERE node=? AND auto=1",
                        fix.lat, fix.lon, fix.error, fix.heard, node)

    def current(self, node, max_age, manual=True):
        """Newest position, asking the radio first if ours is older than max_age. Blocks while waiting."""
        look = self.best if manual else self.srv.radio.position
        known = look(node)
        if known and time.time() - known.heard <= max_age:
            return known
        # Radios answer a position request only every few minutes, so don't ask more often than that.
        if time.monotonic() - self.asked.get(node, -1e9) > 180 and self.srv.radio.request_position(node):
            self.asked[node] = time.monotonic()
            end = time.monotonic() + self.srv.cfg["location"]["wait_seconds"]
            while time.monotonic() < end:
                time.sleep(0.25)
                newer = self.srv.radio.position(node)
                if newer and (not known or newer.heard > known.heard):
                    return newer
        return known

    def submit(self, node, note):
        with self.lock:
            if node in self.active:
                return "Still waiting for your radio's position"
            self.active.add(node)
        self.srv.background(self.pool, self._run, node, note)
        return None

    def _run(self, node, note):
        try:
            answer = self._post(node, note)
        except Exception:
            log.exception("posting a position failed")
            answer = "Server error. Please try again later."
        try:
            self.srv.reply(node, answer)
        finally:
            with self.lock:
                self.active.discard(node)

    def _post(self, node, note):
        fix = self.current(node, FRESH, manual=False)
        if not fix:
            return ("Your radio didn't send a position. Turn on location sharing in the app, "
                    "or post it by hand: L P 39.739 -104.990 note")
        store(self.srv.db, node, fix, clip(note, 100))
        answer = posted(self.srv.db, node)
        if time.time() - fix.heard > FRESH:
            answer = f"No fresh GPS, used your position from {ago(fix.heard)} ago.\n" + answer
        if fix.error > 50:
            answer += f"\nYour radio only shares it to within {length(self.srv, fix.error)}"
        return answer
