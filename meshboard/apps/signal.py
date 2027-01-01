"""Signal check: how well the server hears you."""
from ..text import ago
from .locate import between, length

HELP = ("SIGNAL CHECK\nT = how well I hear you, right now\nMove or change antennas, then send T again.\n"
        "SNR: higher is better. RSSI: closer to 0 is better.")


def grade(spare):
    return "strong" if spare >= 15 else "good" if spare >= 8 else "fair" if spare >= 3 else "weak"


def handle(srv, user, s, args):
    if args:
        return HELP
    if srv.on_web():
        return "This measures radio signals, so send T from your radio"
    sig = s.signal
    if sig is None or sig.snr is None:
        return "I got your message, but my radio gave no signal reading for it"
    if sig.internet:
        return "Your message came through the internet (MQTT), so there's no radio signal to measure"
    spare = sig.snr - srv.radio.snr_floor()
    reading = f"SNR {sig.snr:g} dB" + (f", RSSI {sig.rssi} dBm" if sig.rssi else "") + f": {grade(spare)}"
    if sig.hops == 0:
        lines = ["I hear you directly", reading, f"{max(0, spare):.0f} dB to spare"]
    elif sig.hops:
        lines = [f"I hear you through {sig.hops} relay{'s' if sig.hops > 1 else ''}, not directly",
                 f"Last relay to me: {reading}"]
    else:
        lines = [reading, "Can't tell if that was direct or through a relay"]
    mine, theirs = srv.radio.shared_position(), srv.locate.best(user["node"])
    if mine and theirs:
        metres, way = between(mine.lat, mine.lon, theirs.lat, theirs.lon)
        # Radios often share only a rough position. Don't state a distance that's mostly guesswork.
        error = mine.error + theirs.error
        if metres > error:
            old = ago(theirs.heard)
            lines.append(f"You're {'about ' if error > 50 else ''}{length(srv, metres)} {way} of me"
                         + (f" (position {old} old)" if old != "now" else ""))
    return "\n".join(lines)
