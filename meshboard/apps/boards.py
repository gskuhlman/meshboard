"""Boards: public posts with replies."""
import time

from ..text import ago, clip

HELP = ("BOARDS\nB = list\nB 1 = open board 1\nB 1 P text = post\n"
        "R 14 = read post 14\nA 14 text = answer it\nD 14 = delete yours")
LIST = 8


def number(text):
    """'14 hello' -> (14, 'hello'). The number is None if there isn't one."""
    first, _, rest = text.partition(" ")
    first = first.lstrip("#")
    return (int(first), rest.strip()) if first.isascii() and first.isdigit() and len(first) < 10 else (None, text)


def handle(srv, user, s, args):
    db = srv.db
    if not args:
        s.board = None
        rows = db.all("""SELECT b.id, b.name, (SELECT COUNT(*) FROM posts p WHERE p.board=b.id AND p.deleted=0
            AND p.author<>? AND p.id > COALESCE((SELECT post FROM board_seen WHERE node=? AND board=b.id),0)) new
            FROM boards b WHERE closed=0 ORDER BY b.id""", user["node"], user["node"])
        lines = [f"{r['id']} {r['name']}" + (f" ({r['new']} new)" if r["new"] else "") for r in rows]
        return "\n".join(["BOARDS"] + (lines or ["None yet"]) + ["B # = open"])

    n, rest = number(args)
    if n is not None:
        board = db.one("SELECT * FROM boards WHERE id=? AND closed=0", n)
        if not board:
            return f"No board {n}. B = list"
        s.board = n
        verb, _, body = rest.partition(" ")
        if verb.upper() == "P":
            return post(db, user, n, body.strip())
        return "To post: P text" if rest else show_board(db, user, board)

    verb, _, rest = args.partition(" ")
    verb, rest = verb.upper(), rest.strip()
    if verb == "P":
        if s.board is None or not db.one("SELECT 1 FROM boards WHERE id=? AND closed=0", s.board):
            return "Open a board first, e.g. B 1"
        return post(db, user, s.board, rest)
    n, body = number(rest)
    if verb not in ("R", "A", "D"):
        return HELP
    if n is None:
        return f"Which post? e.g. {verb} 14"
    row = db.one("""SELECT p.*, u.handle, b.name FROM posts p JOIN users u ON u.node=p.author
        JOIN boards b ON b.id=p.board WHERE p.id=? AND p.deleted=0 AND b.closed=0""", n)
    if not row:
        return f"No post {n}"
    if verb == "R":
        return read(db, s, row)
    if verb == "A":
        # Replies to a reply join the same thread, so threads stay one level deep.
        return post(db, user, row["board"], body, row["parent"] or n)
    if row["author"] != user["node"] and user["role"] not in ("admin", "editor"):
        return "You can only delete your own posts"
    db.run("UPDATE posts SET deleted=1 WHERE id=? OR parent=?", n, n)
    return f"Deleted {n}"


def show_board(db, user, board):
    rows = db.all("""SELECT p.id, p.text, p.created, u.handle,
        (SELECT COUNT(*) FROM posts r WHERE r.parent=p.id AND r.deleted=0) replies,
        (SELECT MAX(id) FROM posts r WHERE r.deleted=0 AND (r.id=p.id OR r.parent=p.id)) latest
        FROM posts p JOIN users u ON u.node=p.author
        WHERE p.board=? AND p.parent IS NULL AND p.deleted=0 ORDER BY latest DESC LIMIT ?""", board["id"], LIST)
    db.run("""INSERT INTO board_seen SELECT ?, ?, COALESCE(MAX(id),0) FROM posts WHERE board=?
        ON CONFLICT(node, board) DO UPDATE SET post=excluded.post""", user["node"], board["id"], board["id"])
    if not rows:
        return f"{board['name']}: empty\nP text = post"
    lines = [f"{r['id']} {clip(r['text'], 32)} -{r['handle']} {ago(r['created'])}"
             + (f" +{r['replies']}re" if r["replies"] else "") for r in rows]
    return "\n".join([board["name"].upper()] + lines + ["R # read, P text = post"])


def read(db, s, row):
    s.board = row["board"]
    replies = db.all("""SELECT p.*, u.handle FROM posts p JOIN users u ON u.node=p.author
        WHERE p.parent=? AND p.deleted=0 ORDER BY p.id""", row["id"])
    out = [f"{row['id']} {row['handle']} {ago(row['created'])}: {row['text']}"]
    out += [f"> {r['id']} {r['handle']} {ago(r['created'])}: {r['text']}" for r in replies]
    return "\n".join(out + [f"A {row['id']} text = answer"])


def post(db, user, board, text, parent=None):
    if not text:
        return "Add your text, e.g. P Bridge is open" if parent is None else f"Add your text, e.g. A {parent} thanks"
    if old := db.recent_duplicate("posts", "author", user["node"], text, board=board, parent=parent):
        return f"Already posted as {old}"
    new = db.run("INSERT INTO posts(board,parent,author,text,created) VALUES(?,?,?,?,?)",
                 board, parent, user["node"], text, time.time()).lastrowid
    return f"Answered {parent} as {new}" if parent else f"Posted as {new}"
