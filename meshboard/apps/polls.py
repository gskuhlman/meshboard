"""Polls: one vote each, which you can change until the poll closes."""
import json
import time

from ..text import ago, clip
from .boards import number

HELP = ("POLLS\nV = open polls\nV 2 = see poll 2\nV 2 1 = vote for choice 1\nV P Meet Sat? yes / no / maybe = new\n"
        "V CLOSE 2, D 2 = close or delete yours")
OPEN_DAYS = 14
EACH = 3
LIST = 8


def is_open(row):
    return row["closed"] is None and time.time() - row["created"] < OPEN_DAYS * 86400


def handle(srv, user, s, args):
    db, me = srv.db, user["node"]
    if not args:
        rows = db.all("""SELECT p.*, (SELECT COUNT(*) FROM votes v WHERE v.poll=p.id) n FROM polls p
            WHERE deleted=0 ORDER BY id DESC LIMIT 30""")
        rows = [r for r in rows if is_open(r)][:LIST]
        if not rows:
            return "No open polls\nV P Meet Sat? yes / no = new"
        return "\n".join(["POLLS"] + [f"{r['id']} {clip(r['question'], 50)} ({r['n']})" for r in rows] + ["V # = see it"])
    n, choice = number(args)
    word, _, rest = args.partition(" ")
    word, rest = word.upper(), rest.strip()
    if word == "P":
        return create(db, me, rest)
    if n is None:
        if word not in ("R", "D", "CLOSE"):
            return HELP
        n, choice = number(rest)[0], ""
        if n is None:
            return f"Which poll? e.g. V {word} 2"
    row = db.one("SELECT p.*, u.handle FROM polls p JOIN users u ON u.node=p.author WHERE p.id=? AND deleted=0", n)
    if not row:
        return f"No poll {n}. V = list"
    if word in ("D", "CLOSE"):
        if row["author"] != me and user["role"] not in ("admin", "editor"):
            return "Only the person who made it can do that"
        if word == "D":
            db.run("UPDATE polls SET deleted=1 WHERE id=?", n)
            return f"Deleted poll {n}"
        if is_open(row):
            db.run("UPDATE polls SET closed=? WHERE id=?", time.time(), n)
        return "Closed. Result:\n" + show(db, me, db.one(
            "SELECT p.*, u.handle FROM polls p JOIN users u ON u.node=p.author WHERE p.id=?", n))
    if choice:
        if not is_open(row):
            return f"Poll {n} is closed"
        options = json.loads(row["options"])
        pick = number(choice)[0]
        if pick is None:
            same = [i for i, o in enumerate(options, 1) if o.lower().startswith(choice.lower())]
            pick = same[0] if len(same) == 1 else None
        if pick is None or not 1 <= pick <= len(options):
            return f"Vote with a number, 1 to {len(options)}, e.g. V {n} 1"
        db.run("INSERT OR REPLACE INTO votes VALUES(?,?,?)", n, me, pick)
        return "Voted.\n" + show(db, me, row)
    return show(db, me, row)


def create(db, me, text):
    question, mark, rest = text.partition("?")
    parts = [p.strip() for p in (rest if mark else text).split("/")]
    options = parts if mark else parts[1:]
    question = (question + mark if mark else parts[0]).strip()
    options = [clip(o, 30) for o in options if o]
    if not question.rstrip("?") or not 2 <= len(options) <= 6:
        return "V P Meet Sat? yes / no / maybe\n2 to 6 choices, with / between them"
    if len({o.lower() for o in options}) < len(options):
        return "Two of those choices are the same"
    question = clip(question, 120)
    if old := db.recent_duplicate("polls", "author", me, question, text_column="question"):
        return f"Already added as {old}"
    if sum(is_open(r) for r in db.all("SELECT * FROM polls WHERE author=? AND deleted=0", me)) >= EACH:
        return f"You already have {EACH} open polls. V CLOSE # first"
    new = db.run("INSERT INTO polls(author,question,options,created) VALUES(?,?,?,?)",
                 me, question, json.dumps(options), time.time()).lastrowid
    return f"Poll {new} is open for {OPEN_DAYS} days\nV {new} 1 = vote for {options[0]}"


def show(db, me, row):
    votes = {r["choice"]: r["n"] for r in db.all("SELECT choice, COUNT(*) n FROM votes WHERE poll=? GROUP BY choice", row["id"])}
    mine = db.one("SELECT choice FROM votes WHERE poll=? AND node=?", row["id"], me)
    lines = [f"{row['question']} -{row['handle']} {ago(row['created'])}"]
    lines += [f"{i} {o}: {votes.get(i, 0)}{' (you)' if mine and mine['choice'] == i else ''}"
              for i, o in enumerate(json.loads(row["options"]), 1)]
    return "\n".join(lines + ([f"V {row['id']} # = vote"] if is_open(row) else ["CLOSED"]))
