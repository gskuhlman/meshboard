"""Jobs: a dispatch board. Things that need doing, and who is doing them."""
import time

from ..text import ago, clip
from .boards import number

HELP = ("JOBS\nJ = open jobs\nJ P text = new job (! first = urgent)\nJ 3 = details\nJ TAKE 3, J DROP 3\n"
        "J DONE 3 note\nA 3 text = add a note\nJ OLD = finished\nD 3 = delete yours")
STAFF_HELP = "\nJ GIVE 3 ANN = assign it"
LIST = 10


def handle(srv, user, s, args):
    db, me, staff = srv.db, user["node"], user["role"] in ("admin", "editor")
    if not args:
        return listing(db, "state<>'done'", "text LIKE '!%' DESC, id", "JOBS", "No open jobs\nJ P text = new job")
    word, _, rest = args.partition(" ")
    word, rest = word.upper(), rest.strip()
    if number(args)[0] is not None:
        word, rest = "R", args
    if word == "OLD" and not rest:
        return listing(db, "state='done'", "updated DESC", "FINISHED", "No finished jobs")
    if word == "P":
        if not rest.lstrip("! "):
            return "Add the job, e.g. J P Tree down on Main St"
        if old := db.recent_duplicate("jobs", "author", me, rest):
            return f"Already added as {old}"
        now = time.time()
        new = db.run("INSERT INTO jobs(author,text,created,updated) VALUES(?,?,?,?)", me, rest, now, now).lastrowid
        return f"Job {new} added\nJ TAKE {new} = do it yourself"
    if word not in ("R", "A", "D", "TAKE", "DROP", "DONE", "GIVE"):
        return HELP
    n, extra = number(rest)
    if n is None:
        return f"Which job? e.g. J {word} 3"
    job = db.one("""SELECT j.*, a.handle author_name, o.handle owner_name FROM jobs j JOIN users a ON a.node=j.author
        LEFT JOIN users o ON o.node=j.owner WHERE j.id=? AND j.deleted=0""", n)
    if not job:
        return f"No job {n}. J = list"
    mine = job["owner"] == me

    def change(state, owner, note=""):
        db.run("UPDATE jobs SET state=?, owner=?, updated=? WHERE id=?", state, owner, time.time(), n)
        if note:
            add_note(db, n, me, note)

    def tell(text, *nodes):
        for node in {x for x in nodes if x and x != me}:
            srv.notify(node, text)
    title = clip(job["text"], 50)

    if word == "R":
        return details(db, job)
    if word == "D":
        if job["author"] != me and not staff:
            return "You can only delete jobs you added"
        db.run("UPDATE jobs SET deleted=1 WHERE id=?", n)
        tell(f"Job {n} was deleted: {title}", job["owner"] if job["state"] == "taken" else None)
        return f"Deleted job {n}"
    if word == "A":
        if not extra:
            return f"Add your text, e.g. A {n} on my way"
        add_note(db, n, me, extra)
        tell(f"Job {n} {title}\n{user['handle']}: {clip(extra, 90)}", job["author"], job["owner"])
        return f"Note added to job {n}"
    if word == "GIVE":
        if not staff:
            return "Only admins and editors can assign jobs"
        who = db.find_user(extra) if extra else None
        if not who or who["role"] in ("pending", "banned"):
            return f"J GIVE {n} NAME"
        if job["state"] == "done":
            return f"Job {n} is finished"
        change("taken", who["node"])
        if who["node"] != job["owner"]:
            tell(f"Job {n} is yours: {clip(job['text'], 100)}\nJ {n} = details", who["node"])
            tell(f"Job {n} went to {who['handle']} instead: {title}", job["owner"])
        return f"Job {n} given to {who['handle']}"
    if job["state"] == "done":
        return f"Job {n} was finished {ago(job['updated'])} ago"
    if word == "TAKE":
        if job["state"] == "taken":
            return f"Job {n} is already yours" if mine else f"{job['owner_name']} already has job {n}"
        change("taken", me)
        tell(f"{user['handle']} took job {n}: {title}", job["author"])
        return f"Job {n} is yours: {title}\nJ DONE {n} when finished"
    if job["state"] == "taken" and not (mine or staff or (word == "DONE" and job["author"] == me)):
        return f"Job {n} belongs to {job['owner_name']}"
    if word == "DROP":
        if job["state"] == "open":
            return f"Nobody has job {n}"
        change("open", None, extra)
        tell(f"Job {n} is open again: {title}", job["author"], job["owner"])
        return f"Job {n} is open again"
    change("done", job["owner"] or me, extra)
    tell(f"Job {n} is done: {title}" + (f"\n{user['handle']}: {clip(extra, 80)}" if extra else ""),
         job["author"], job["owner"])
    return f"Job {n} finished"


def add_note(db, job, node, text):
    db.run("INSERT INTO job_notes(job,author,text,created) VALUES(?,?,?,?)", job, node, text, time.time())


def listing(db, where, order, title, empty):
    rows = db.all(f"""SELECT j.*, o.handle owner_name FROM jobs j LEFT JOIN users o ON o.node=j.owner
        WHERE deleted=0 AND {where} ORDER BY {order} LIMIT ?""", LIST)
    if not rows:
        return empty
    return "\n".join([title] + [f"{r['id']} {clip(r['text'], 44)} "
                                + (f"({r['owner_name']})" if r["owner_name"] else ago(r["created"])) for r in rows]
                     + ["J # = details" + (", J TAKE # = do it" if title == "JOBS" else "")])


def details(db, job):
    state = {"open": "OPEN", "taken": f"TAKEN by {job['owner_name']}", "done": f"DONE by {job['owner_name']}"}[job["state"]]
    notes = db.all("""SELECT n.*, u.handle FROM job_notes n JOIN users u ON u.node=n.author WHERE job=? ORDER BY id""", job["id"])
    lines = [f"{job['id']} {state}", job["text"], f"from {job['author_name']} {ago(job['created'])}"]
    lines += [f"> {r['handle']} {ago(r['created'])}: {r['text']}" for r in notes]
    if job["state"] != "done":
        lines.append(f"J {'TAKE' if job['state'] == 'open' else 'DONE'} {job['id']}, A {job['id']} note")
    return "\n".join(lines)
