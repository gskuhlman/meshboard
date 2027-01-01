"""Admin: who may use the server, and which boards exist."""

from ..text import ago, clip
from .boards import number

HELP = ("ADMIN\nX U users, X W waiting\nX OK/BAN/UNBAN NAME\nX ROLE NAME user|editor|admin\n"
        "X KEY NAME = accept new radio key\nX B+ name, X B- # boards\nX S = status, X BK = back up now\n"
        "X WEB NAME = web page account for someone without a radio")


def handle(srv, user, s, args):
    db = srv.db
    verb, _, rest = args.partition(" ")
    verb, rest = verb.upper(), rest.strip()
    if verb in ("U", "W"):
        rows = db.all("SELECT * FROM users WHERE ?='U' OR role='pending' ORDER BY seen DESC", verb)
        return "\n".join(f"{r['handle']} {r['node']} {r['role']} {ago(r['seen'])}" for r in rows) or "Nobody"
    if verb == "S":
        c = {t: db.one(f"SELECT COUNT(*) n FROM {t}")["n"] for t in ("users", "posts", "mail", "news")}
        return (f"Up {ago(srv.started)}, sent {srv.outbox.sent}, failed {srv.outbox.failed}\n"
                + ", ".join(f"{n} {t}" for t, n in c.items()) + "\n" + srv.backups.status())
    if verb == "WEB":
        return srv.web.account(rest, any_user=user["node"] == "console") if rest else "X WEB NAME"
    if verb == "BK":
        return srv.backups.now()
    if verb == "B+":
        if not rest:
            return "X B+ name"
        new = db.run("INSERT INTO boards(name) VALUES(?)", clip(rest, 24)).lastrowid
        return f"Board {new} created"
    if verb == "B-":
        n, _ = number(rest)
        if n is None or not db.run("UPDATE boards SET closed=1 WHERE id=? AND closed=0", n).rowcount:
            return "X B- #, using a number from B"
        return f"Board {n} closed. Its posts are kept in the database."
    if verb not in ("OK", "BAN", "UNBAN", "ROLE", "KEY"):
        return HELP

    name, _, extra = rest.partition(" ")
    who = db.find_user(name) if name else None
    if not who:
        return f"No user {clip(name, 20)}" if name else f"X {verb} NAME"
    if verb == "OK":
        if who["role"] != "pending":
            return f"{who['handle']} is already {who['role']}"
        role = "user"
        srv.refused.pop(who["node"], None)
        srv.notify(who["node"], "You're approved. Welcome! ? = menu")
    elif verb == "KEY":
        # The next encrypted message from this node sets the new key.
        db.run("UPDATE users SET key='' WHERE node=?", who["node"])
        srv.refused.pop(who["node"], None)
        return f"Key cleared. {who['handle']} should message now."
    else:
        if who["node"] == user["node"] or who["node"] in srv.cfg["server"]["admins"]:
            return "Can't change yourself or an owner in config.toml"
        if verb == "UNBAN" and who["role"] != "banned":
            return f"{who['handle']} isn't banned"
        role = {"BAN": "banned", "UNBAN": "user"}.get(verb, extra.strip().lower())
        if role not in (("banned",) if verb == "BAN" else ("user", "editor", "admin")):
            return "X ROLE NAME user|editor|admin"
    db.run("UPDATE users SET role=? WHERE node=?", role, who["node"])
    return f"{who['handle']} is now {role}"


class _Console:
    """Just enough of a server to run admin commands from the PC's own command line."""

    def __init__(self, cfg):
        from ..db import DB
        self.cfg, self.db, self.refused = cfg, DB(cfg["server"]["database"], cfg["server"]["boards"]), {}
        from ..webui import WebUI
        self.web = WebUI(self)

    def notify(self, node, text):
        print(f"(Not sent from here: tell {node} \"{text}\")")


def console(cfg, words):
    if words.upper() == "S":
        return "Status is only available by radio (X S)"
    if words.upper() == "BK":
        return "Use: python -m meshboard backup"
    srv = _Console(cfg)
    try:
        return handle(srv, {"node": "console", "handle": "console", "role": "admin"}, None, words)
    finally:
        srv.db.close()
