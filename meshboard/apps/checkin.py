"""Check-in: roll calls for nets and emergencies."""
import re
import time

from ..text import ago, clip

HELP = ("CHECK-IN\nC = who has checked in\nC ok = check in\nC need a ladder = say what you need\n"
        "C SOS text = emergency, alerts the admins\nC R ANN = ANN's message")
STAFF_HELP = "\nC OPEN name = start a roll call\nC CALL = text everyone who hasn't answered\nC CLOSE"
DAY = 86400
EXPECTED = 30 * DAY          # people seen this recently are expected to answer
CALL_GAP = 600
ALERT_GAP = 120
NEED = re.compile(r"\b(needs?|help|hurt|injur\w*|trapped|stranded|bleeding)\b", re.I)
NOT_NEED = re.compile(r"\b(no|not|don'?t|dont|without)\s+(\w+\s+){0,2}?(help|needs?|hurt|injur\w*)\b"
                      r"|\b(can|could|will|able to|here to|happy to|to)\s+help\b", re.I)
SOS = ("SOS", "MAYDAY", "EMERGENCY", "911")
OK, NEEDS, EMERGENCY = 0, 1, 2


def level(text):
    """An emergency only when they say so with the first word. Asking for a ladder isn't one."""
    first = re.split(r"\W+", text.strip(), maxsplit=1)[0].upper()
    return EMERGENCY if first in SOS else NEEDS if NEED.search(NOT_NEED.sub("", text)) else OK


def handle(srv, user, s, args):
    db, staff = srv.db, user["role"] in ("admin", "editor")
    roll = db.one("SELECT * FROM rolls WHERE closed IS NULL ORDER BY id DESC")
    if not args:
        return summary(db, roll, user)
    word, _, rest = args.partition(" ")
    word, rest = word.upper(), rest.strip()
    if word == "R" and rest:
        who = db.find_user(rest)
        row = who and entry(db, roll, who["node"])
        return (f"{who['handle']} {ago(row['created'])}{' SOS' if row['need'] == EMERGENCY else ''}:\n{row['text']}"
                if row else f"{clip(rest, 20)} hasn't checked in")
    if word in ("A", "D", "R", "P") or args.upper() == "HELP":
        return HELP
    if staff and word == "OPEN" and rest:
        if roll:
            return f"{roll['title']} is still open. C CLOSE first"
        db.run("INSERT INTO rolls(title,owner,opened) VALUES(?,?,?)", clip(rest, 40), user["node"], time.time())
        return f"Roll call open: {clip(rest, 40)}\nC CALL = text everyone to check in"
    if staff and args.upper() == "CLOSE":
        if not roll:
            return "No roll call is open"
        db.run("UPDATE rolls SET closed=? WHERE id=?", time.time(), roll["id"])
        return "Closed. Result:\n" + summary(db, roll, user, closed=True)
    if staff and args.upper() == "CALL":
        return call(srv, user, roll)
    if word in ("OPEN", "CLOSE", "CALL") and not staff and not (word == "OPEN" and rest):
        return "Only admins and editors can run a roll call"
    return check_in(srv, user, roll, args)


def entry(db, roll, node):
    return db.one("SELECT * FROM checkins WHERE roll=? AND node=? AND created>?",
                  roll["id"] if roll else 0, node, 0 if roll else time.time() - DAY)


def check_in(srv, user, roll, text):
    db, me, now = srv.db, user["node"], level(text)
    old = entry(db, roll, me)
    was = old["need"] if old else OK
    db.run("INSERT OR REPLACE INTO checkins VALUES(?,?,?,?,?)", roll["id"] if roll else 0, me, text, now, time.time())
    told = {r["node"] for r in db.all("SELECT node FROM users WHERE role='admin'")}
    told = (told | ({roll["owner"]} if roll else set())) - {me}
    # Repeats of the same thing aren't sent again, but a change always is.
    if (now or was) and (now != was or old["text"] != text and time.time() - old["created"] > ALERT_GAP):
        name = user["handle"]
        where = f"\nL {name} = where" if now and db.one("SELECT 1 FROM positions WHERE node=?", me) else ""
        note = {EMERGENCY: f"! SOS from {name}: {clip(text, 120)}", NEEDS: f"{name}: {clip(text, 120)}",
                OK: f"{name} is now OK: {clip(text, 100)}"}[now] + where
        for node in told:
            srv.notify(node, note, urgent=now == EMERGENCY)
    if now == EMERGENCY:
        return (f"SOS sent to {len(told)} admin{'s' if len(told) > 1 else ''}. " if told else
                "SOS noted, but there is no one else for me to alert. ") + \
            "Texts can get lost, so if anyone is in danger call 911 too.\nC ok = cancel"
    lines = ["Checked in" + (f": {roll['title']}" if roll else "")]
    if now == NEEDS:
        lines.append(f"Listed: {clip(text, 60)}" + (". The admins are told." if told else ""))
    return "\n".join(lines + ["C = who else has"])


def expected(db):
    return db.all("SELECT * FROM users WHERE role IN ('user','editor','admin') AND seen>? ORDER BY handle",
                  time.time() - EXPECTED)


def summary(db, roll, user, closed=False):
    rows = db.all("""SELECT c.*, u.handle FROM checkins c JOIN users u ON u.node=c.node
        WHERE roll=? AND c.created>? ORDER BY c.created DESC""", roll["id"] if roll else 0, 0 if roll else time.time() - DAY)
    here = {r["node"] for r in rows}
    lines = [f"{roll['title'].upper()}, {len(rows)} in" + ("" if closed else f", opened {ago(roll['opened'])}")
             if roll else "CHECK-INS, last 24h" if rows else "No check-ins in the last 24h"]
    lines += [f"{'! SOS ' if r['need'] == EMERGENCY else ''}{r['handle']} {ago(r['created'])}: {clip(r['text'], 60)}"
              for r in sorted(rows, key=lambda r: -r["need"]) if r["need"]]
    fine = [r["handle"] for r in rows if not r["need"]]
    if fine:
        lines.append("OK: " + ", ".join(fine))
    missing = [u["handle"] for u in expected(db) if u["node"] not in here] if roll else []
    if missing:
        lines.append("No answer: " + ", ".join(missing))
    if user["node"] not in here and not closed:
        lines.append("C ok = check in")
    return "\n".join(lines)


def call(srv, user, roll):
    if not roll:
        return "Open one first: C OPEN name"
    if time.time() - (roll["called"] or 0) < CALL_GAP:
        return "Already texted everyone in the last 10 minutes"
    missing = [u for u in expected(srv.db) if u["node"] != user["node"] and not entry(srv.db, roll, u["node"])]
    if not missing:
        return "Everyone has answered"
    srv.db.run("UPDATE rolls SET called=? WHERE id=?", time.time(), roll["id"])
    for u in missing:
        srv.notify(u["node"], f"{roll['title']}: please check in.\nC ok, or C need ...")
    return f"Texting {len(missing)}: " + ", ".join(u["handle"] for u in missing)
