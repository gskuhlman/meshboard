"""News: bulletins that admins and editors write and everyone can read."""
import time

from ..text import ago, clip
from .boards import number

HELP = "NEWS\nN = latest\nR 3 = read item 3\nEditors: N P text = publish, D 3 = delete"
LIST = 6


def handle(srv, user, s, args):
    db, editor = srv.db, user["role"] in ("admin", "editor")
    if not args:
        rows = db.all("SELECT * FROM news WHERE deleted=0 ORDER BY id DESC LIMIT ?", LIST)
        if not rows:
            return "No news yet" + ("\nN P text = publish" if editor else "")
        return "\n".join(["NEWS"] + [f"{r['id']} {ago(r['created'])}: {clip(r['text'], 44)}" for r in rows]
                         + ["R # = read"])
    verb, _, rest = args.partition(" ")
    n, _ = number(args)
    if n is not None:                       # "N 3" reads item 3
        verb, rest = "R", args
    verb, rest = verb.upper(), rest.strip()
    if verb in ("P", "D") and not editor:
        return "Only editors can change the news"
    if verb == "P":
        if not rest:
            return "Add your text, e.g. N P Net tonight 7pm"
        if old := db.recent_duplicate("news", "author", user["node"], rest):
            return f"Already published as {old}"
        new = db.run("INSERT INTO news(author,text,created) VALUES(?,?,?)", user["node"], rest, time.time()).lastrowid
        return f"Published as {new}"
    if verb not in ("R", "D"):
        return HELP
    n, _ = number(rest)
    row = n is not None and db.one("""SELECT n.*, u.handle FROM news n JOIN users u ON u.node=n.author
        WHERE n.id=? AND deleted=0""", n)
    if not row:
        return f"Which item? e.g. {verb} 3" if n is None else f"No news item {n}"
    if verb == "D":
        db.run("UPDATE news SET deleted=1 WHERE id=?", n)
        return f"Deleted {n}"
    return f"{n} {row['handle']} {ago(row['created'])}:\n{row['text']}"
