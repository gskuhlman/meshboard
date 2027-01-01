"""Weather: forecasts, and readings from sensors on the mesh."""
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .. import forecast
from ..text import ago, clip
from . import almanac

log = logging.getLogger("meshboard.weather")
HELP = ("WEATHER\nW = where you are, by GPS\nW Denver CO = there\nW SET Denver CO = always use it for W\n"
        "W SET GPS = undo that\nW L = mesh sensors, no internet needed\nS = severe weather alerts")
NO_GPS = "Your radio didn't send a position. Turn on location sharing in the app, or try W Denver CO"
FRESH = 600                  # reuse a forecast this young
STALE = 24 * 3600            # if the internet is down, show one up to this old
SENSOR_AGE = 3 * 3600
POSITION_AGE = 3 * 3600     # ask the radio again if its position is older than this


def handle(srv, user, s, args):
    word, _, rest = args.partition(" ")
    word, rest = word.upper(), rest.strip()
    if word == "L" and not rest:
        return sensors(srv)
    if word in ("R", "A", "P", "D"):          # other apps' commands, not places
        return HELP
    if not srv.cfg["weather"]["enabled"]:
        return "Forecasts are off. W L = mesh sensors"
    job = "save" if word == "SET" else "forecast"
    where = args if job == "forecast" else rest
    if job == "save" and not where:
        return "e.g. W SET Denver CO, or W SET GPS"
    if job == "save" and where.upper() in ("GPS", "HERE"):
        srv.db.run("DELETE FROM weather_place WHERE node=?", user["node"])
        return "OK. W now uses your GPS position"
    place = None
    if not where:
        place = saved(srv, user["node"])
        where = "" if place else "HERE"
    return srv.weather.submit(user["node"], job, where, place)


def saved(srv, node):
    row = srv.db.one("SELECT name, lat, lon FROM weather_place WHERE node=?", node)
    return tuple(row) if row else None


def sensors(srv):
    rows = srv.db.all("SELECT * FROM sensors WHERE seen>? ORDER BY seen DESC LIMIT 8", time.time() - SENSOR_AGE)
    metric, lines = srv.cfg["weather"]["units"] == "metric", []
    for r in rows:
        parts = []
        if r["temp"] is not None:
            parts.append(f"{r['temp']:.0f}C" if metric else f"{r['temp'] * 9 / 5 + 32:.0f}F")
        if r["humidity"] is not None:
            parts.append(f"{r['humidity']:.0f}%")
        if r["pressure"] is not None:
            parts.append(f"{r['pressure']:.0f}hPa")
        lines.append(f"{r['name']} {' '.join(parts)} ({ago(r['seen'])})")
    return "\n".join(["MESH SENSORS"] + lines) if lines else "No sensor readings in the last 3 hours"


class Weather:
    """Does the lookups in the background, and remembers recent forecasts."""

    def __init__(self, srv):
        self.srv = srv
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="weather")
        self.lock = threading.Lock()
        self.active, self.cache = set(), {}

    def busy(self):
        with self.lock:
            return bool(self.active)

    def stop(self):
        self.pool.shutdown(wait=False, cancel_futures=True)

    def record(self, node, name, metrics):
        """Store a sensor reading heard on the mesh."""
        temp, humidity, pressure = (metrics.get(k) for k in ("temperature", "relativeHumidity", "barometricPressure"))
        if temp is humidity is pressure is None:
            return
        self.srv.db.run("INSERT OR REPLACE INTO sensors VALUES(?,?,?,?,?,?)", node, clip(name or node[-4:], 12),
                        temp, humidity, pressure, time.time())

    def submit(self, node, job, where, place):
        with self.lock:
            if node in self.active:
                return "Still getting your last forecast"
            if len(self.active) >= 10:
                return "Weather is busy. Try again in a minute."
            self.active.add(node)
        self.srv.background(self.pool, self._run, node, job, where, place)
        return None

    def _run(self, node, job, where, place):
        try:
            answer = self.answer(node, job, where, place)
        except Exception as e:
            log.warning("weather lookup failed: %s", type(e).__name__)
            answer = "Can't look up places without internet. Try U 39.74 -104.99" if job == "almanac" \
                else "Can't reach the weather service. W L = mesh sensors"
        try:
            self.srv.reply(node, answer)
        finally:
            with self.lock:
                self.active.discard(node)

    def answer(self, node, job, where, place):
        gps = False
        if not place and where.upper() in ("HERE", "GPS"):
            fix = self.srv.locate.current(node, POSITION_AGE)
            if not fix:
                return NO_GPS
            gps = True
            age = f" ({ago(fix.heard)} ago)" if time.time() - fix.heard > POSITION_AGE else ""
            # Rounded to about 1 km: enough for weather, and it keeps the exact spot private.
            place = ("Your position" + age, round(fix.lat, 2), round(fix.lon, 2))
        place = place or self._find(where)
        if not place:
            return f"Can't find {clip(where, 40)}. Try a town and state, or a ZIP code."
        with self.srv.session_lock:
            # Not kept for GPS: people move, so "S" should look again.
            self.srv.session(node).place = None if gps else place
        if job == "save":
            self.srv.db.run("INSERT OR REPLACE INTO weather_place VALUES(?,?,?,?)", node, *place)
            return f"Saved {place[0]}. W = your weather"
        if job == "almanac":
            return almanac.report(place)
        if job == "alerts":
            return self.srv.skywarn.show(place)
        if job == "watch":
            return self.srv.skywarn.watch(node, place, gps)
        return self._forecast(place)

    def _find(self, where):
        key = ("place", where.lower())
        if key not in self.cache:
            place = forecast.find_place(where)
            if not place:
                return None
            self._remember(key, place)
        return self.cache[key][1]

    def _remember(self, key, value):
        with self.lock:
            self.cache.pop(key, None)
            self.cache[key] = (time.time(), value)
            while len(self.cache) > 300:
                del self.cache[next(iter(self.cache))]

    def _forecast(self, place):
        name, lat, lon = place
        key = ("forecast", lat, lon)
        then, body = self.cache.get(key, (0, None))
        age, note = time.time() - then, ""
        if age > FRESH:
            try:
                body = forecast.forecast(lat, lon, self.srv.cfg["weather"]["units"] == "metric")
                self._remember(key, body)
            except Exception:
                if age > STALE:
                    raise
                note = f" (NO INTERNET, {ago(then)} old)"
        # Alerts are always checked anew, and a failed check is never shown as "no alerts".
        try:
            active = forecast.alerts(lat, lon)
        except Exception as e:
            log.warning("alert check failed: %s", type(e).__name__)
            warning = "Couldn't check for alerts\n"
        else:
            more = f" +{len(active) - 1} more" if active and len(active) > 1 else ""
            warning = f"! {active[0]['event']}{forecast.until(active[0])}{more} (S)\n" if active else ""
        return f"{clip(name, 40)}{note}\n{warning}{body}"
