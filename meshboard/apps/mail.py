"""Mail: private messages, stored until deleted. The person running the server can read them."""
import time

from ..text import ago, clip
from .boards import number

HELP = ("MAIL\nM = inbox\nM ANN text = send to ANN\nR 5 = read\nA 5 text = answer\nD 5 = delete\n"
        "Note: whoever runs this server can read mail.")
LIST = 8


def handle(srv, user, s, args):
    db, me = srv.db, user["node"]
    if not args:
        rows = db.all("""SELECT m.*, u.handle FROM mail m JOIN users u ON u.node=m.sender
            WHERE recipient=? ORDER BY m.id DESC LIMIT ?""", me, LIST)
        if not rows:
            return "Inbox empty\nM NAME text = send"
        lines = [f"{'' if r['opened'] else '*'}{r['id']} {r['handle']} {ago(r['created'])}: {clip(r['text'], 24)}"
                 for r in rows]
        return "\n".join(["INBOX (*=new)"] + lines + ["R # = read"])

    verb, _, rest = args.partition(" ")
    rest = rest.strip()
    if verb.upper() in ("R", "A", "D"):
        verb = verb.upper()
        n, body = number(rest)
        if n is None:
            return f"Which message? e.g. {verb} 5"
        row = db.one("""SELECT m.*, u.handle FROM mail m JOIN users u ON u.node=m.sender
            WHERE m.id=? AND recipient=?""", n, me)
        if not row:
            return f"No message {n} in your inbox"
        if verb == "D":
            db.run("DELETE FROM mail WHERE id=?", n)
            return f"Deleted {n}"
        if verb == "A":
            return send(srv, user, db.user(row["sender"]), body)
        if not row["opened"]:
            db.run("UPDATE mail SET opened=? WHERE id=?", time.time(), n)
        return f"{n} from {row['handle']} {ago(row['created'])}:\n{row['text']}\nA {n} text = answer"
    if verb.upper() == "P":
        return "M NAME text = send"
    to = db.find_user(verb)
    if not to or to["role"] in ("pending", "banned"):
        return f"No user {clip(verb, 20)}. They must message this server once first."
    return send(srv, user, to, rest)


def send(srv, user, to, text):
    if not text:
        return f"Add your text, e.g. M {to['handle']} hello"
    if to["role"] in ("pending", "banned"):
        return f"{to['handle']} can't receive mail"
    if srv.db.recent_duplicate("mail", "sender", user["node"], text, recipient=to["node"]):
        return f"Already sent to {to['handle']}"
    new = srv.db.run("INSERT INTO mail(sender,recipient,text,created) VALUES(?,?,?,?)",
                     user["node"], to["node"], text, time.time()).lastrowid
    # One alert per batch: skip it if they already have older unread mail.
    if to["node"] != user["node"] and not srv.db.one(
            "SELECT 1 FROM mail WHERE recipient=? AND opened IS NULL AND id<>?", to["node"], new):
        srv.notify(to["node"], f"New mail from {user['handle']}. M = inbox")
    return f"Sent to {to['handle']}"
