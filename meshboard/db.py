import re
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  node TEXT PRIMARY KEY, handle TEXT NOT NULL COLLATE NOCASE UNIQUE, role TEXT NOT NULL,
  key TEXT NOT NULL DEFAULT '', created REAL NOT NULL, seen REAL NOT NULL);
CREATE TABLE IF NOT EXISTS boards(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, closed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS posts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, board INTEGER NOT NULL REFERENCES boards(id),
  parent INTEGER REFERENCES posts(id), author TEXT NOT NULL REFERENCES users(node),
  text TEXT NOT NULL, created REAL NOT NULL, deleted INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS posts_board ON posts(board, id);
CREATE INDEX IF NOT EXISTS posts_parent ON posts(parent);
CREATE TABLE IF NOT EXISTS board_seen(
  node TEXT NOT NULL, board INTEGER NOT NULL, post INTEGER NOT NULL, PRIMARY KEY(node, board));
CREATE TABLE IF NOT EXISTS mail(
  id INTEGER PRIMARY KEY AUTOINCREMENT, sender TEXT NOT NULL REFERENCES users(node),
  recipient TEXT NOT NULL REFERENCES users(node), text TEXT NOT NULL, created REAL NOT NULL,
  opened REAL);
CREATE INDEX IF NOT EXISTS mail_to ON mail(recipient, id);
CREATE TABLE IF NOT EXISTS news(
  id INTEGER PRIMARY KEY AUTOINCREMENT, author TEXT NOT NULL REFERENCES users(node),
  text TEXT NOT NULL, created REAL NOT NULL, deleted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS weather_place(node TEXT PRIMARY KEY, name TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL);
CREATE TABLE IF NOT EXISTS positions(
  node TEXT PRIMARY KEY REFERENCES users(node), lat REAL NOT NULL, lon REAL NOT NULL, error REAL NOT NULL,
  heard REAL NOT NULL, note TEXT NOT NULL DEFAULT '', auto INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS reports(
  id INTEGER PRIMARY KEY AUTOINCREMENT, author TEXT NOT NULL REFERENCES users(node),
  text TEXT NOT NULL, created REAL NOT NULL, deleted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sky_watch(
  node TEXT PRIMARY KEY, name TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL, gps INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sky_sent(node TEXT NOT NULL, alert TEXT NOT NULL, sent REAL NOT NULL, PRIMARY KEY(node, alert));
CREATE TABLE IF NOT EXISTS pages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL UNIQUE, title TEXT NOT NULL, body TEXT NOT NULL,
  present INTEGER NOT NULL DEFAULT 1);
CREATE VIRTUAL TABLE IF NOT EXISTS pages_text USING fts5(title, body, tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS rolls(
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, owner TEXT NOT NULL REFERENCES users(node),
  opened REAL NOT NULL, closed REAL, called REAL);
CREATE TABLE IF NOT EXISTS checkins(
  roll INTEGER NOT NULL, node TEXT NOT NULL REFERENCES users(node), text TEXT NOT NULL, need INTEGER NOT NULL,
  created REAL NOT NULL, PRIMARY KEY(roll, node));
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, author TEXT NOT NULL REFERENCES users(node), text TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'open', owner TEXT REFERENCES users(node), created REAL NOT NULL, updated REAL NOT NULL,
  deleted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS job_notes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, job INTEGER NOT NULL REFERENCES jobs(id),
  author TEXT NOT NULL REFERENCES users(node), text TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS polls(
  id INTEGER PRIMARY KEY AUTOINCREMENT, author TEXT NOT NULL REFERENCES users(node), question TEXT NOT NULL,
  options TEXT NOT NULL, created REAL NOT NULL, closed REAL, deleted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS votes(
  poll INTEGER NOT NULL REFERENCES polls(id), node TEXT NOT NULL REFERENCES users(node), choice INTEGER NOT NULL,
  PRIMARY KEY(poll, node));
CREATE TABLE IF NOT EXISTS web_codes(code TEXT PRIMARY KEY, node TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS web_sessions(token TEXT PRIMARY KEY, node TEXT NOT NULL, used REAL NOT NULL);
CREATE TABLE IF NOT EXISTS health_watch(
  owner TEXT NOT NULL REFERENCES users(node), target TEXT NOT NULL, name TEXT NOT NULL, battery INTEGER NOT NULL,
  low INTEGER NOT NULL, quiet INTEGER NOT NULL, PRIMARY KEY(owner, target));
CREATE TABLE IF NOT EXISTS sensors(
  node TEXT PRIMARY KEY, name TEXT NOT NULL, temp REAL, humidity REAL, pressure REAL, seen REAL NOT NULL);
"""

HANDLE = re.compile(r"[A-Za-z0-9_-]{2,8}")   # 2+ characters, so a handle can't be a command letter
DUPLICATE_WINDOW = 600


class DB:
    def __init__(self, path=":memory:", boards=()):
        self.lock = threading.RLock()
        self.con = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA foreign_keys=ON")
        self.con.executescript(SCHEMA)
        if not self.one("SELECT 1 FROM boards"):
            for name in boards:
                self.run("INSERT INTO boards(name) VALUES(?)", name)

    def all(self, sql, *args):
        with self.lock:
            return self.con.execute(sql, args).fetchall()

    def one(self, sql, *args):
        with self.lock:
            return self.con.execute(sql, args).fetchone()

    def run(self, sql, *args):
        with self.lock, self.con:
            return self.con.execute(sql, args)

    def close(self):
        with self.lock:
            self.con.close()

    # users
    def user(self, node):
        return self.one("SELECT * FROM users WHERE node=?", node)

    def find_user(self, who):
        return self.one("SELECT * FROM users WHERE handle=? OR node=?", who, who.lower())

    def add_user(self, node, wanted, role, key):
        """Handles are unique, so two radios with the same short name can't be mixed up."""
        base = wanted if HANDLE.fullmatch(wanted or "") else node[-4:]
        with self.lock:
            handle, n = base, 2
            while self.find_user(handle):
                handle, n = f"{base[:6]}{n}", n + 1
            now = time.time()
            self.run("INSERT INTO users VALUES(?,?,?,?,?,?)", node, handle, role, key, now, now)
        return self.user(node)

    def recent_duplicate(self, table, person_column, person, text, text_column="text", **match):
        """ID of the same text sent moments ago. People resend when a reply is lost."""
        sql = f"SELECT id FROM {table} WHERE {person_column}=? AND {text_column}=? AND created>?"
        args = [person, text, time.time() - DUPLICATE_WINDOW]
        for column, value in match.items():
            sql += f" AND {column} IS ?"
            args.append(value)
        if table != "mail":
            sql += " AND deleted=0"
        row = self.one(sql, *args)
        return row and row["id"]
