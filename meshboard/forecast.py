"""Weather data: Open-Meteo for places and forecasts, the US National Weather Service for alerts."""
from datetime import datetime

import httpx

HEADERS = {"User-Agent": "Meshboard"}
STATES = dict(p.split(":") for p in (
    "AL:Alabama,AK:Alaska,AZ:Arizona,AR:Arkansas,CA:California,CO:Colorado,CT:Connecticut,DE:Delaware,"
    "DC:District of Columbia,FL:Florida,GA:Georgia,HI:Hawaii,ID:Idaho,IL:Illinois,IN:Indiana,IA:Iowa,KS:Kansas,"
    "KY:Kentucky,LA:Louisiana,ME:Maine,MD:Maryland,MA:Massachusetts,MI:Michigan,MN:Minnesota,MS:Mississippi,"
    "MO:Missouri,MT:Montana,NE:Nebraska,NV:Nevada,NH:New Hampshire,NJ:New Jersey,NM:New Mexico,NY:New York,"
    "NC:North Carolina,ND:North Dakota,OH:Ohio,OK:Oklahoma,OR:Oregon,PA:Pennsylvania,RI:Rhode Island,"
    "SC:South Carolina,SD:South Dakota,TN:Tennessee,TX:Texas,UT:Utah,VT:Vermont,VA:Virginia,WA:Washington,"
    "WV:West Virginia,WI:Wisconsin,WY:Wyoming").split(","))
CODES = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "cloudy", 45: "fog", 48: "icy fog",
         51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "icy drizzle", 57: "icy drizzle",
         61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain",
         71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains", 80: "light showers", 81: "showers",
         82: "heavy showers", 85: "snow showers", 86: "heavy snow showers", 95: "t-storms",
         96: "t-storms, hail", 99: "t-storms, big hail"}


def _get(url, **params):
    r = httpx.get(url, params=params, headers=HEADERS, timeout=12, follow_redirects=True)
    r.raise_for_status()
    return r.json()


def split_place(text):
    """'Denver, CO' or 'Denver CO' -> ('Denver', 'Colorado'). The region is '' if none was given."""
    name, comma, region = (p.strip() for p in text.partition(","))
    if not comma:
        first, _, last = text.strip().rpartition(" ")
        if first and last.upper() in STATES:
            name, region = first, last
    return name, STATES.get(region.upper(), region)


def find_place(text):
    """(label, latitude, longitude), or None. Picks the most prominent match."""
    name, region = split_place(text)
    for p in _get("https://geocoding-api.open-meteo.com/v1/search", name=name, count=50).get("results", []):
        where = [p.get("admin1", ""), p.get("country", ""), p.get("country_code", "")]
        if not region or region.lower() in (w.lower() for w in where):
            return ", ".join(x for x in (p["name"], where[0] or where[1]) if x), p["latitude"], p["longitude"]
    return None


def compass(degrees):
    return ("N", "NE", "E", "SE", "S", "SW", "W", "NW")[round(degrees / 45) % 8]


def forecast(lat, lon, metric):
    """Current conditions and six days, one per line."""
    units = {} if metric else {"temperature_unit": "fahrenheit", "wind_speed_unit": "mph"}
    data = _get("https://api.open-meteo.com/v1/forecast", latitude=lat, longitude=lon, timezone="auto",
                forecast_days=6, **units,
                current="temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,"
                        "wind_speed_10m,wind_direction_10m,wind_gusts_10m",
                daily="weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max")
    c, d = data["current"], data["daily"]
    t, speed = ("C", "km/h") if metric else ("F", "mph")
    lines = [f"{c['temperature_2m']:.0f}{t} feels {c['apparent_temperature']:.0f}, "
             f"{CODES.get(c['weather_code'], '?')}, wind {compass(c['wind_direction_10m'])} "
             f"{c['wind_speed_10m']:.0f} gust {c['wind_gusts_10m']:.0f}{speed}, hum {c['relative_humidity_2m']}%"]
    for i, (day, code, high, low, rain) in enumerate(zip(
            d["time"], d["weather_code"], d["temperature_2m_max"], d["temperature_2m_min"],
            d["precipitation_probability_max"])):
        if None in (code, high, low):
            continue
        name = "Today" if i == 0 else datetime.fromisoformat(day).strftime("%a")
        lines.append(f"{name} {high:.0f}/{low:.0f} {CODES.get(code, '?')}" + (f" {rain}%" if rain else ""))
    return "\n".join(lines)


def alerts(lat, lon):
    """Active US alerts, worst first. None means the place is outside the service's area."""
    try:
        data = _get("https://api.weather.gov/alerts/active", point=f"{lat:.4f},{lon:.4f}")
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 400:
            return None
        raise
    rank = {"Extreme": 0, "Severe": 1, "Moderate": 2, "Minor": 3}
    found = [f["properties"] for f in data["features"] if f["properties"].get("status") == "Actual"]
    return sorted(found, key=lambda a: rank.get(a.get("severity"), 4))


def until(alert):
    end = alert.get("ends") or alert.get("expires")
    return datetime.fromisoformat(end).strftime(" til %a %H:%M") if end else ""
