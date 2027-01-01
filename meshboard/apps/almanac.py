"""Almanac: sun and moon, worked out here without internet."""
import math
import re
import time
from datetime import datetime, timedelta, timezone

from ..text import clip

HELP = ("SUN & MOON\nU = where you are (same place as W)\nU 39.74 -104.99 = there\nU Denver CO = there (needs internet)\n"
        "Times are in the server's time zone")
COORDS = re.compile(r"(-?\d{1,2}(?:\.\d+)?)[,\s]\s*(-?\d{1,3}(?:\.\d+)?)$")
PHASES = ("New moon", "Waxing crescent", "First quarter", "Waxing gibbous",
          "Full moon", "Waning gibbous", "Last quarter", "Waning crescent")
sin, cos = (lambda d: math.sin(math.radians(d))), (lambda d: math.cos(math.radians(d)))


def handle(srv, user, s, args):
    if m := COORDS.match(args):
        lat, lon = float(m[1]), float(m[2])
        if abs(lat) > 90 or abs(lon) > 180:
            return "Those coordinates aren't valid. Latitude comes first."
        return report((f"{lat:g},{lon:g}", lat, lon))
    if args.partition(" ")[0].upper() in ("R", "A", "P", "D"):
        return HELP
    from .weather import saved
    place = None if args else saved(srv, user["node"])
    return srv.weather.submit(user["node"], "almanac", args or ("" if place else "HERE"), place)


def days(moment):
    """Days since noon UTC on 1 January 2000."""
    return moment / 86400 - 10957.5


def sun(d):
    """(ecliptic longitude, declination, equation of time in minutes)"""
    g, q = 357.529 + 0.98560028 * d, 280.459 + 0.98564736 * d
    lon = q + 1.915 * sin(g) + 0.020 * sin(2 * g)
    tilt = 23.439 - 0.00000036 * d
    ra = math.degrees(math.atan2(cos(tilt) * sin(lon), cos(lon)))
    return lon % 360, math.degrees(math.asin(sin(tilt) * sin(lon))), 4 * ((q - ra + 180) % 360 - 180)


def crossing(noon, lat, lon, altitude, side):
    """When the sun passes this altitude. side is -1 for morning, 1 for evening. None if it doesn't that day."""
    t = noon
    for _ in range(4):
        _, dec, eot = sun(days(t))
        h = (sin(altitude) - sin(lat) * sin(dec)) / (cos(lat) * cos(dec)) if abs(lat) < 89.99 else 2
        if abs(h) > 1:
            return None
        t = noon - (4 * lon + eot) * 60 + side * math.degrees(math.acos(h)) * 240
    return t


def elongation(d):
    """How far the moon is ahead of the sun, 0 to 360. 180 is full."""
    m, f = 134.963 + 13.064993 * d, 93.272 + 13.229350 * d
    e, g = 297.850 + 12.190749 * d, 357.529 + 0.985600 * d
    lon = (218.316 + 13.176396 * d + 6.289 * sin(m) + 1.274 * sin(2 * e - m) + 0.658 * sin(2 * e)
           + 0.214 * sin(2 * m) - 0.186 * sin(g) - 0.114 * sin(2 * f) + 0.059 * sin(2 * e - 2 * m)
           + 0.057 * sin(2 * e - g - m) + 0.053 * sin(2 * e + m) + 0.046 * sin(2 * e - g) - 0.041 * sin(g - m))
    return (lon - sun(d)[0]) % 360


def next_phase(moment, target):
    """When the moon next reaches this elongation."""
    gap = lambda t: (elongation(days(t)) - target + 180) % 360 - 180
    t = moment
    while not (gap(t) < 0 <= gap(t + 21600)):
        t += 21600
    low, high = t, t + 21600
    while high - low > 30:
        mid = (low + high) / 2
        low, high = (mid, high) if gap(mid) < 0 else (low, mid)
    return high


def clock(moment):
    t = datetime.fromtimestamp(moment + 30)
    return f"{t.hour % 12 or 12}:{t.minute:02}{'am' if t.hour < 12 else 'pm'}"


def report(place, now=None):
    name, lat, lon = place
    now = now or time.time()
    local = datetime.fromtimestamp(now)
    noon = datetime(local.year, local.month, local.day, 12, tzinfo=timezone.utc).timestamp()
    rise, sets = (crossing(noon, lat, lon, -0.833, side) for side in (-1, 1))
    lines = [f"{clip(name, 40)}, {local:%b} {local.day}"]
    if rise is None:
        lines.append("Sun stays " + ("up" if (lat > 0) == (sun(days(noon))[1] > 0) else "down") + " all day")
    else:
        length = int((sets - rise) // 60)
        lines.append(f"Sun {clock(rise)} to {clock(sets)} ({length // 60}h {length % 60}m)")
        dawn, dusk = (crossing(noon, lat, lon, -6, side) for side in (-1, 1))
        if dawn:
            lines.append(f"First light {clock(dawn)}, dark {clock(dusk)}")
        tomorrow = crossing(noon + 86400, lat, lon, -0.833, -1)
        if tomorrow and now > sets:
            lines.append(f"Sunrise tomorrow {clock(tomorrow)}")
    angle = elongation(days(now))
    lines.append(f"{PHASES[int((angle + 22.5) // 45) % 8]}, {(1 - cos(angle)) * 50:.0f}% lit")
    dates = []
    for word, target in (("Full", 180), ("New", 0)):
        t = datetime.fromtimestamp(next_phase(now, target))
        dates.append((t, f"{word} {t:%b} {t.day}"))
    return "\n".join(lines + [", ".join(text for _, text in sorted(dates))])
