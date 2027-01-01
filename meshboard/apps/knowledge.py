"""Knowledge: an offline library. Each page is a .md or .txt file in a folder on the PC."""
import logging
import re
import threading
from pathlib import Path

from ..text import clip, size
from .boards import number

log = logging.getLogger("meshboard.knowledge")
HELP = ("KNOWLEDGE\nK = all pages\nK 3 = read page 3\nK bleach = search\nK 3 bleach = search in page 3\n"
        "Editors: K P Title: text = new page, A 3 text = add to it, D 3 = remove")
MAX_FILE = 500_000
SHOWN = 40
RESULTS = 6
FILLER = set("a an and are can do does for from how i in is it me my of on or the to what when where which who why "
             "with you your".split())


def handle(srv, user, s, args):
    lib = srv.library
    lib.refresh()
    if not args:
        return lib.contents()
    n, rest = number(args)
    verb = "R"
    if n is None:
        word, _, after = args.partition(" ")
        word = word.upper()
        if word == "P":
            return change(user, lambda: lib.create(after.strip()))
        if word in ("R", "A", "D") and (found := number(after.strip()))[0] is not None:
            verb, (n, rest) = word, found
        else:
            return lib.search(args)
    page = lib.page(n)
    if not page:
        return f"No page {n}. K = all pages"
    if verb == "A":
        return change(user, lambda: lib.append(page, rest))
    if verb == "D":
        return change(user, lambda: lib.remove(page))
    return lib.within(page, rest) if rest else f"{page['title'].upper()}\n{page['body']}"


def change(user, action):
    if user["role"] not in ("admin", "editor"):
        return "Only editors can change pages"
    try:
        return action()
    except (OSError, UnicodeError) as e:
        log.error("could not change a page: %s", e)
        return "The server couldn't save that"


def words(text):
    return re.findall(r"\w+", text.lower())


def plain(markdown):
    """Drop markdown that only wastes airtime. Blank lines go too."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", markdown)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^#{1,6}\s+", "", text, flags=re.M)
    text = re.sub(r"\*\*|__|`", "", text)
    return "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())


def parse(text, name):
    """(title, body). A leading '# Heading' is the title; otherwise the file name is."""
    text = text.lstrip("\ufeff \r\n")
    first, _, rest = text.partition("\n")
    if first.startswith("# "):
        return " ".join(plain(first).split()) or name, plain(rest)
    return name, plain(text)


class Library:
    """Page numbers live in the database, so they stay the same when files are edited."""

    def __init__(self, db, folder):
        self.db, self.folder, self.lock = db, Path(folder), threading.RLock()
        self.known = {}          # path -> (modified, size), to notice edits

    def refresh(self):
        """Pick up files added, edited or removed since the last look."""
        with self.lock:
            now = {}
            if self.folder.is_dir():
                for path in self.folder.rglob("*"):
                    rel = path.relative_to(self.folder)
                    if path.suffix.lower() in (".md", ".txt") and not any(p.startswith(".") for p in rel.parts):
                        try:
                            info = path.stat()
                        except OSError:
                            continue
                        if path.is_file() and info.st_size <= MAX_FILE:
                            now[rel.as_posix()] = (info.st_mtime_ns, info.st_size)
            if now == self.known:
                return
            stored = {r["path"] for r in self.db.all("SELECT path FROM pages WHERE present=1")}
            for path, stamp in list(now.items()):
                if self.known.get(path) == stamp:
                    continue
                try:
                    text = (self.folder / path).read_text(encoding="utf-8", errors="replace")
                except OSError as e:           # perhaps still open in an editor: try again next time
                    log.warning("could not read %s: %s", path, e)
                    del now[path]
                    stored.discard(path)
                    continue
                self._save(path, *parse(text, Path(path).stem))
            for path in stored - set(now):
                self._forget(path)
            self.known = now

    def _save(self, path, title, body):
        self.db.run("""INSERT INTO pages(path,title,body) VALUES(?,?,?)
            ON CONFLICT(path) DO UPDATE SET title=excluded.title, body=excluded.body, present=1""", path, title, body)
        n = self.db.one("SELECT id FROM pages WHERE path=?", path)["id"]
        self.db.run("DELETE FROM pages_text WHERE rowid=?", n)
        self.db.run("INSERT INTO pages_text(rowid,title,body) VALUES(?,?,?)", n, title, body)

    def _forget(self, path):
        row = self.db.one("SELECT id FROM pages WHERE path=?", path)
        self.db.run("DELETE FROM pages_text WHERE rowid=?", row["id"])
        self.db.run("UPDATE pages SET present=0, body='' WHERE id=?", row["id"])

    # reading
    def page(self, n):
        return self.db.one("SELECT * FROM pages WHERE id=? AND present=1", n)

    def contents(self):
        rows = self.db.all("SELECT id, title FROM pages WHERE present=1 ORDER BY title COLLATE NOCASE LIMIT ?", SHOWN)
        if not rows:
            return "No pages yet"
        total = self.db.one("SELECT COUNT(*) n FROM pages WHERE present=1")["n"]
        extra = [f"{total - SHOWN} more: use search"] if total > SHOWN else []
        return "\n".join(["KNOWLEDGE", "K # = read, K word = search"]
                         + [f"{r['id']} {clip(r['title'], 40)}" for r in rows] + extra)

    def search(self, query):
        found = [w for w in words(query) if w not in FILLER][:10] or words(query)[:10]
        if not found:
            return HELP
        rows = []
        for joiner in (" ", " OR "):          # every word first, then any of them
            rows = self.db.all("""SELECT rowid id, title, snippet(pages_text, 1, '', '', '..', 8) bit FROM pages_text
                WHERE pages_text MATCH ? ORDER BY bm25(pages_text, 5.0, 1.0) LIMIT ?""",
                               joiner.join(f'"{w}"*' for w in found), RESULTS)
            if rows:
                break
        if not rows:
            return f"Nothing about {clip(query, 40)}. K = all pages, F = web search"
        if len(rows) == 1:
            page = self.page(rows[0]["id"])
            if size(page["body"]) <= 400:
                return f"{page['title'].upper()}\n{page['body']}"
        return "\n".join([f"{r['id']} {clip(r['title'], 30)}: {clip(r['bit'], 60)}" for r in rows] + ["K # = read"])

    def related(self, question, limit=2):
        """The pages that best match a question, for the AI to read."""
        self.refresh()
        found = [w for w in words(question) if w not in FILLER and len(w) > 2][:12]
        if not found:
            return []
        return self.db.all("""SELECT p.id, p.title, p.body FROM pages_text t JOIN pages p ON p.id=t.rowid
            WHERE pages_text MATCH ? ORDER BY bm25(pages_text, 5.0, 1.0) LIMIT ?""",
                           " OR ".join(f'"{w}"' for w in found), limit)

    def within(self, page, query):
        """Only the lines of one page that mention the words."""
        found = words(query)
        lines = [line for line in page["body"].split("\n")
                 if any(w.startswith(q) for q in found for w in words(line))]
        if not lines:
            return f"{clip(page['title'], 40)} doesn't mention {clip(query, 40)}"
        return "\n".join([page["title"].upper()] + lines + [f"Only part of it. K {page['id']} = whole page"])

    # changing
    def create(self, text):
        title, colon, body = (p.strip() for p in text.partition(":"))
        if not colon or not title or not body or size(title) > 60:
            return "K P Title: text"
        name = " ".join(re.sub(r"[^\w -]", " ", title).split()).strip("_- ")
        if not name:
            return "The title needs some letters"
        if re.fullmatch(r"(?i)con|prn|aux|nul|com\d|lpt\d", name):
            name += " page"                   # Windows reserves these names
        path = self.folder / f"{name}.md"
        with self.lock:
            if path.exists():
                row = self.db.one("SELECT id FROM pages WHERE path=? COLLATE NOCASE AND present=1", path.name)
                return f"That page exists. A {row['id']} text = add to it" if row else "That page exists"
            self.folder.mkdir(parents=True, exist_ok=True)
            path.write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
            self.refresh()
            return f"Saved as page {self.db.one('SELECT id FROM pages WHERE path=?', path.name)['id']}"

    def append(self, page, text):
        if not text:
            return f"Add your text, e.g. A {page['id']} more details"
        with self.lock:
            if page["body"].split("\n")[-1] == plain(text):
                return "Already added"
            path = self.folder / page["path"]
            old = path.read_text(encoding="utf-8", errors="strict")
            path.write_text(f"{old.rstrip()}\n\n{text}\n", encoding="utf-8")
            self.refresh()
        return f"Added to page {page['id']}"

    def remove(self, page):
        """Moves the file aside rather than erasing it."""
        with self.lock:
            trash = self.folder / ".removed"
            trash.mkdir(exist_ok=True)
            source = self.folder / page["path"]
            target, n = trash / source.name, 2
            while target.exists():
                target, n = trash / f"{source.stem} {n}{source.suffix}", n + 1
            source.rename(target)
            self.refresh()
        return f"Removed page {page['id']}. The file is kept in .removed on the server."
