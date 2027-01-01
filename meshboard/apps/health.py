"""Mesh health: which nodes are up, their batteries, and warnings about the ones an admin watches."""
import logging
import re
import threading
import time

from ..text import ago, clip

log = logging.getLogger("meshboard.health")
HELP = "MESH HEALTH\nH = summary\nH L = nodes heard lately\nH NAME = one node"
ADMIN_HELP = "\nH ON NAME = warn me if it's quiet or low\nH ON NAME 40 = low means 40%\nH OFF NAME"
DAY = 86400
WATCH_LIMIT = 20
RECOVER = 10          # a battery must rise this far above the limit before "low" can be sent again


def handle(srv, user, s, args):
    word, _, rest = args.partition(" ")
    word, rest = word.upper(), rest.strip()
    nodes = srv.radio.nodes()
    if not args:
        return summary(srv, user, nodes)
    if word == "L" and not rest:
        recent = [n for n in nodes if time.time() - n.heard < DAY][:12]
        return "\n".join(["HEARD LAST 24h"] + [line(n) for n in recent]) if recent else "Nothing heard in 24h"
    if word in ("ON", "OFF"):
        if user["role"] != "admin":
            return "Only admins can set warnings"
        return watch(srv, user["node"], nodes, rest) if word == "ON" else unwatch(srv, user["node"], nodes, rest)
    found = find(nodes, args)
    return details(found[0]) if len(found) == 1 else which(found, args)


def battery(n):
    if n.battery is None:
        return ""
    return "plugged in" if n.battery > 100 else f"{n.battery}%"


def route(n):
    if n.internet:
        return "internet"
    return "" if n.hops is None else "direct" if n.hops == 0 else f"{n.hops} hop{'s' if n.hops > 1 else ''}"


def line(n):
    return " ".join(filter(None, (n.short, ago(n.heard), battery(n), route(n))))


def find(nodes, text):
    """Nodes with this short name, ID, last 4 of the ID, or long name; else long names containing it."""
    want = text.strip().lower()
    if not want:
        return []
    exact = [n for n in nodes if want in (n.short.lower(), n.node, n.node[1:], n.node[-4:], n.long.lower())]
    plain = lambda t: re.sub(r"[\W_]", "", t.lower())         # "w0abc-solar" finds "W0ABC Solar Node"
    return exact or [n for n in nodes if len(plain(want)) >= 3 and plain(want) in plain(n.long)]


def which(found, text):
    if not found:
        return f"No node called {clip(text, 20) or '...'}. H L = list"
    return "\n".join(["Which one? Use its ID:"] + [f"{n.node} {clip(n.long or n.short, 30)}" for n in found[:5]])


def details(n):
    lines = [f"{n.short} {clip(n.long, 40)}".strip(), n.node,
             f"Heard {ago(n.heard)} ago" if time.time() - n.heard >= 60 else "Heard just now"]
    if path := route(n):
        lines[-1] += f", {path}"
    if n.snr is not None and n.hops == 0 and not n.internet:
        lines[-1] += f", SNR {n.snr:g} dB"
    if n.battery is not None:
        lines.append(f"Battery {battery(n)}" + (f", {n.voltage:.2f}V" if n.voltage else ""))
    if n.busy is not None:
        lines.append(f"Channel {n.busy:.0f}% busy there")
    return "\n".join(lines)


def summary(srv, user, nodes):
    recent = [n for n in nodes if time.time() - n.heard < DAY]
    if not recent:
        return "Nothing heard in 24h"
    direct = sum(n.hops == 0 and not n.internet for n in recent)
    lines = [f"MESH: {len(recent)} node{'s' if len(recent) > 1 else ''} heard in 24h, {direct} directly"]
    low = [n for n in recent if n.battery is not None and n.battery < srv.cfg["health"]["low_battery"]]
    if low:
        lines.append("Low: " + ", ".join(f"{n.short} {n.battery}%" for n in sorted(low, key=lambda n: n.battery)[:6]))
    by_id = {n.node: n for n in nodes}
    for w in srv.db.all("SELECT * FROM health_watch WHERE owner=? ORDER BY name", user["node"]):
        n = by_id.get(w["target"])
        state = "QUIET " if w["quiet"] else "LOW " if w["low"] else "ok "
        lines.append(f"{w['name']} {state}" + (f"{ago(n.heard)} {battery(n)}" if n else "not heard").strip())
    return "\n".join(lines + ["H L = list, H NAME = details"])


def watch(srv, owner, nodes, text):
    limit, found = srv.cfg["health"]["low_battery"], find(nodes, text)
    if not found and (m := re.fullmatch(r"(.+?)\s+(\d{1,2})%?", text)):     # tried second: names can end in a number
        limit, found = int(m[2]), find(nodes, m[1])
        text = m[1]
    if len(found) != 1:
        return which(found, text)
    if not 5 <= limit <= 90:
        return "The battery limit must be 5 to 90"
    n, db = found[0], srv.db
    if db.one("SELECT COUNT(*) n FROM health_watch WHERE owner=? AND target<>?", owner, n.node)["n"] >= WATCH_LIMIT:
        return f"You already watch {WATCH_LIMIT} nodes"
    # Already low or quiet? The answer says so, so don't text it again.
    low = n.battery is not None and n.battery < limit
    quiet = time.time() - n.heard > srv.cfg["health"]["quiet_hours"] * 3600
    db.run("INSERT OR REPLACE INTO health_watch VALUES(?,?,?,?,?,?)", owner, n.node, n.short, limit, low, quiet)
    has = "" if n.battery is not None else "\nIt hasn't sent a battery level yet"
    now = f"\nNow: {line(n)}" + (" LOW" if low else "") + (" QUIET" if quiet else "")
    return (f"Watching {n.short}. I'll text you below {limit}% or after "
            f"{srv.cfg['health']['quiet_hours']}h of silence.{now}{has}")


def unwatch(srv, owner, nodes, text):
    ids = [n.node for n in find(nodes, text)]
    rows = [w for w in srv.db.all("SELECT * FROM health_watch WHERE owner=?", owner)
            if w["target"] in ids or text.lower() in (w["name"].lower(), w["target"])]
    if len(rows) != 1:
        return "H OFF NAME, using a name from H" if not rows else "More than one matches. Use its ID: H OFF !..."
    srv.db.run("DELETE FROM health_watch WHERE owner=? AND target=?", owner, rows[0]["target"])
    return f"No longer watching {rows[0]['name']}"


class Health:
    def __init__(self, srv):
        self.srv, self.stopped = srv, threading.Event()

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="health").start()

    def stop(self):
        self.stopped.set()

    def _loop(self):
        while not self.stopped.wait(60):
            try:
                self.check()
            except Exception:
                log.exception("health check failed")

    def check(self):
        db, cfg = self.srv.db, self.srv.cfg["health"]
        rows = db.all("""SELECT w.* FROM health_watch w JOIN users u ON u.node=w.owner WHERE u.role='admin'""")
        since = self.srv.radio.since()
        if not rows or since is None:        # our own radio is off, so silence says nothing about theirs
            return
        nodes = {n.node: n for n in self.srv.radio.nodes()}
        for w in rows:
            n = nodes.get(w["target"])
            name, low, quiet, news = w["name"], w["low"], w["quiet"], []
            heard = n.heard if n else 0
            # Time when we weren't listening doesn't count as silence.
            silent = time.time() - max(heard, since)
            if not quiet and silent > cfg["quiet_hours"] * 3600:
                quiet = 1
                news.append(f"{name} is QUIET: " + (f"last heard {ago(heard)} ago" if heard else "not heard")
                            + (f", battery {battery(n)}" if n and n.battery is not None else ""))
            elif quiet and time.time() - heard < cfg["quiet_hours"] * 3600:
                quiet = 0
                news.append(f"{name} is back. " + battery(n))
            if n and n.battery is not None:
                if not low and n.battery < w["battery"]:
                    low = 1
                    news.append(f"{name} battery LOW: {n.battery}%" + (f", {n.voltage:.2f}V" if n.voltage else ""))
                elif low and n.battery >= min(100, w["battery"] + RECOVER):
                    low = 0
                    news.append(f"{name} battery OK again: {battery(n)}")
            if news:
                db.run("UPDATE health_watch SET low=?, quiet=? WHERE owner=? AND target=?",
                       low, quiet, w["owner"], w["target"])
                self.srv.notify(w["owner"], "\n".join(t.strip() for t in news))
