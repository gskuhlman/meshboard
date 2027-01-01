"""Skywarn: US severe weather alerts, spotter reports, and automatic warnings for those who want them."""
import logging
import threading
import time

from .. import forecast
from ..text import ago, clip
from .boards import number
from .weather import saved

log = logging.getLogger("meshboard.skywarn")
HELP = ("SKYWARN\nS = alerts where you are\nS Denver CO = alerts there\nS P hail 1in, Main St = report\n"
        "S R = reports\nS ON / S OFF = text me severe alerts\nReports stay here, not sent to NWS")
REPORT_AGE = 24 * 3600
SERIOUS = ("Extreme", "Severe")


def handle(srv, user, s, args):
    db, me = srv.db, user["node"]
    word, _, rest = args.partition(" ")
    word, rest = word.upper(), rest.strip()
    if word == "P":
        if not rest:
            return "Say what and where, e.g. S P hail 1in, Main St"
        if old := db.recent_duplicate("reports", "author", me, rest):
            return f"Already reported as {old}"
        new = db.run("INSERT INTO reports(author,text,created) VALUES(?,?,?)", me, rest, time.time()).lastrowid
        return f"Report {new} saved for users here. It is NOT sent to NWS or 911."
    if word == "R" and not rest:
        rows = recent_reports(db)
        lines = [f"{r['id']} {r['handle']} {ago(r['created'])}: {clip(r['text'], 40)}" for r in rows]
        return "\n".join(["REPORTS, last 24h"] + lines + ["R # = read"]) if rows else "No reports in the last 24h"
    if word in ("R", "D"):
        n, _ = number(rest)
        row = n is not None and db.one("""SELECT r.*, u.handle FROM reports r JOIN users u ON u.node=r.author
            WHERE r.id=? AND r.deleted=0""", n)
        if not row:
            return f"Which report? e.g. {word} 3" if n is None else f"No report {n}"
        if word == "R":
            return f"{n} {row['handle']} {ago(row['created'])}:\n{row['text']}"
        if row["author"] != me and user["role"] not in ("admin", "editor"):
            return "You can only delete your own reports"
        db.run("UPDATE reports SET deleted=1 WHERE id=?", n)
        return f"Deleted {n}"
    if word == "A":
        return HELP
    if word == "OFF" and not rest:
        gone = db.run("DELETE FROM sky_watch WHERE node=?", me).rowcount
        return "Automatic alerts are off" if gone else "Automatic alerts were already off"

    if not srv.cfg["weather"]["enabled"]:
        return "Alerts are off. S R = reports"
    job, where = ("watch", rest) if word == "ON" else ("alerts", args)
    place = None
    if not where:
        place = (s.place if job == "alerts" else None) or saved(srv, me) or watched_place(db, me)
        where = "" if place else "HERE"
    return srv.weather.submit(me, job, where, place)


def recent_reports(db):
    return db.all("""SELECT r.*, u.handle FROM reports r JOIN users u ON u.node=r.author
        WHERE r.deleted=0 AND r.created>? ORDER BY r.id DESC LIMIT 6""", time.time() - REPORT_AGE)


def watched_place(db, node):
    row = db.one("SELECT name, lat, lon FROM sky_watch WHERE node=? AND gps=0", node)
    return tuple(row) if row else None


def identity(alert):
    """The same value for every update to one alert, so an update isn't announced as a new alert."""
    codes = (alert.get("parameters") or {}).get("VTEC") or []
    parts = codes[0].strip("/").split(".") if codes else []
    return ".".join(parts[2:6]) if len(parts) >= 6 else alert.get("id", alert["event"])


class Skywarn:
    def __init__(self, srv):
        self.srv, self.stopped = srv, threading.Event()
        self.last_good, self.told_offline = time.time(), False

    def start(self):
        if self.srv.cfg["weather"]["enabled"]:
            threading.Thread(target=self._loop, daemon=True, name="skywarn").start()

    def stop(self):
        self.stopped.set()

    def _loop(self):
        while not self.stopped.is_set():
            try:
                self.check()
            except Exception:
                log.exception("alert check failed")
            self.stopped.wait(self.srv.cfg["weather"]["alert_check_minutes"] * 60)

    # called from the weather worker
    def show(self, place):
        try:
            active = forecast.alerts(place[1], place[2])
        except Exception as e:
            log.warning("alert check failed: %s", type(e).__name__)
            text = "Couldn't check for alerts. That doesn't mean there are none."
        else:
            text = self._describe(place, active)
        count = len(recent_reports(self.srv.db))
        return text + (f"\n{count} spotter report{'s' if count > 1 else ''}: S R" if count else "")

    @staticmethod
    def _describe(place, active):
        name = clip(place[0], 40)
        if active is None:
            return f"{name}: alerts only cover the US"
        if not active:
            return f"No active alerts for {name}"
        return "\n".join([f"ALERTS {name}"] + [
            f"! {a['event']}{forecast.until(a)}: "
            + clip(a.get("instruction") or a.get("headline") or a.get("description") or "", 350)
            for a in active[:4]])

    def watch(self, node, place, gps):
        try:
            active = forecast.alerts(place[1], place[2])
        except Exception:
            return "Can't reach the alert service, so this isn't on yet. Try again later."
        if active is None:
            return f"{clip(place[0], 40)}: alerts only cover the US"
        self.srv.db.run("INSERT OR REPLACE INTO sky_watch VALUES(?,?,?,?,?)", node, *place, gps)
        for a in active:            # these are listed in the answer, so don't text them again
            self._first_time(node, a)
        follow = "Your position, as your radio shares it" if gps else clip(place[0], 40)
        now = f"\nActive now: {', '.join(dict.fromkeys(a['event'] for a in active))} (S)" if active else ""
        return f"Severe alerts ON for {follow}. Texts can get lost, so keep another warning source.{now}"

    def _first_time(self, node, alert):
        return self.srv.db.run("INSERT OR IGNORE INTO sky_sent VALUES(?,?,?)",
                               node, identity(alert), time.time()).rowcount == 1

    def check(self):
        """Text each watcher about serious alerts they haven't been told about."""
        db = self.srv.db
        db.run("DELETE FROM sky_sent WHERE sent<?", time.time() - 30 * 86400)
        watchers = db.all("""SELECT w.* FROM sky_watch w JOIN users u ON u.node=w.node
            WHERE u.role NOT IN ('banned','pending')""")
        found, failed = {}, False
        for w in watchers:
            spot = (w["lat"], w["lon"])
            if w["gps"] and (fix := self.srv.locate.best(w["node"])):
                spot = (round(fix.lat, 2), round(fix.lon, 2))
            if spot not in found:
                try:
                    found[spot] = forecast.alerts(*spot) or []
                except Exception as e:
                    log.warning("alert check failed: %s", type(e).__name__)
                    found[spot], failed = [], True
            for a in found[spot]:
                if a.get("severity") in SERIOUS and self._first_time(w["node"], a):
                    where = "your position" if w["gps"] else clip(w["name"], 40)
                    self.srv.notify(w["node"], f"! {a['event'].upper()}{forecast.until(a)}\nfor {where}. S = details",
                                    urgent=True)
        if not failed:
            self.last_good, self.told_offline = time.time(), False
        elif time.time() - self.last_good > 1800 and not self.told_offline:
            self.told_offline = True
            for w in watchers:
                self.srv.notify(w["node"], "Skywarn can't reach the alert service. "
                                           "You won't get alerts from here until it's back.")
