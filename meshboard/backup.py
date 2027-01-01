"""Nightly backups: one zip with the database, the knowledge pages and the settings."""
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from .text import ago

log = logging.getLogger("meshboard.backup")
NAME = re.compile(r"meshboard-(\d{8}-\d{6})\.zip")
STAMP = "%Y%m%d-%H%M%S"
RETRY = 3600
DATABASE, SETTINGS, PAGES = "meshboard.db", "config.toml", "knowledge/"     # names inside the zip


def existing(folder):
    """[(when, path)], newest first. Files with any other name are never touched."""
    folder, found = Path(folder), []
    for path in folder.iterdir() if folder.is_dir() else ():
        if m := NAME.fullmatch(path.name):
            try:
                found.append((datetime.strptime(m[1], STAMP), path))
            except ValueError:
                pass
    return sorted(found, reverse=True)


def check(path):
    """Raise if a database file is damaged."""
    con = sqlite3.connect(path)
    try:
        result = con.execute("PRAGMA integrity_check").fetchone()[0]
        con.execute("SELECT COUNT(*) FROM users")
    finally:
        con.close()
    if result != "ok":
        raise sqlite3.DatabaseError(f"damaged database: {result}")


def create(db, cfg, now=None):
    """Write a backup and delete old ones. Returns its path. Safe while the server is in use."""
    folder = Path(cfg["backup"]["folder"])
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"meshboard-{(now or datetime.now()).strftime(STAMP)}.zip"
    part = target.with_suffix(".part")
    pages = Path(cfg["knowledge"]["folder"])
    try:
        with tempfile.TemporaryDirectory(prefix="meshboard-") as temp:
            # Copying the file itself would miss recent changes, which SQLite keeps in a second file.
            copy = Path(temp, DATABASE)
            out = sqlite3.connect(copy)
            try:
                with db.lock:
                    db.con.backup(out)
                out.execute("PRAGMA journal_mode=DELETE")
            finally:
                out.close()
            check(copy)
            with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as z:
                z.write(copy, DATABASE)
                if cfg["config_file"]:
                    z.write(cfg["config_file"], SETTINGS)
                for page in sorted(pages.rglob("*")) if pages.is_dir() else ():
                    if page.is_file():
                        z.write(page, PAGES + page.relative_to(pages).as_posix())
        with zipfile.ZipFile(part) as z:
            if bad := z.testzip():
                raise OSError(f"{bad} was not written correctly")
        try:
            part.chmod(0o600)            # it holds people's mail
        except OSError:
            pass                         # some USB sticks and network drives don't have permissions
        os.replace(part, target)
    finally:
        part.unlink(missing_ok=True)
    for _, old in existing(folder)[max(1, cfg["backup"]["keep"]):]:
        try:
            old.unlink()
        except OSError as e:
            log.warning("could not delete old backup %s: %s", old.name, e)
    log.info("backup saved: %s", target)
    return target


def restore(cfg, archive):
    """Put a backup back. The current data is moved aside, not deleted. Returns the folder it went to."""
    database, pages = Path(cfg["server"]["database"]), Path(cfg["knowledge"]["folder"])
    with tempfile.TemporaryDirectory(prefix="meshboard-") as temp:
        with zipfile.ZipFile(archive) as z:         # a bad file must fail here, before anything is moved
            if bad := z.testzip():
                raise OSError(f"{bad} in this backup is damaged")
            z.extractall(temp)
        new = Path(temp, DATABASE)
        if not new.is_file():
            raise OSError("this zip has no Meshboard database in it")
        check(new)
        if database.exists():
            con = sqlite3.connect(database, timeout=1)
            try:
                con.execute("PRAGMA journal_mode=DELETE")       # refused while another program has it open
            except sqlite3.OperationalError as e:
                if "locked" in str(e):
                    raise OSError("the server is still running. Stop it first") from e
            except sqlite3.DatabaseError:
                pass                                            # damaged: a good reason to restore
            finally:
                con.close()
        aside = database.parent / f"before-restore-{datetime.now().strftime(STAMP)}"
        aside.mkdir()
        for path in (database, Path(f"{database}-wal"), Path(f"{database}-shm")):
            if path.exists():
                shutil.move(path, aside / path.name)
        shutil.copyfile(new, database)
        saved = Path(temp, PAGES)
        if saved.is_dir():
            if pages.is_dir():
                shutil.copytree(pages, aside / "knowledge")
                for old in list(pages.iterdir()):               # the folder itself may be a mount
                    shutil.rmtree(old) if old.is_dir() else old.unlink()
            shutil.copytree(saved, pages, dirs_exist_ok=True)
        if Path(temp, SETTINGS).is_file():
            shutil.copyfile(Path(temp, SETTINGS), aside / "config-from-backup.toml")
    return aside


class Backups:
    """Makes a backup each night, and as soon as the server starts if one was missed."""

    def __init__(self, srv):
        self.srv, self.cfg = srv, srv.cfg["backup"]
        self.stopped = threading.Event()
        self.failed_at, self.told = None, False

    def start(self):
        if self.cfg["enabled"]:
            threading.Thread(target=self._loop, daemon=True, name="backup").start()

    def stop(self):
        self.stopped.set()

    def _loop(self):
        while not self.stopped.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("backup check failed")
            self.stopped.wait(60)

    def due(self, now):
        last_slot = now.replace(hour=self.cfg["hour"], minute=0, second=0, microsecond=0)
        if last_slot > now:
            last_slot -= timedelta(days=1)
        found = existing(self.cfg["folder"])
        return not found or found[0][0] < last_slot

    def tick(self, now=None):
        if self.failed_at is not None and time.monotonic() - self.failed_at < RETRY:
            return
        now = now or datetime.now()
        try:
            if not self.due(now):
                return
            create(self.srv.db, self.srv.cfg, now)
            self.failed_at, self.told = None, False
        except (OSError, sqlite3.Error, zipfile.BadZipFile) as e:
            self.failed_at = time.monotonic()
            log.error("backup failed: %s", e)
            if not self.told:            # once, until backups work again
                self.told = True
                for a in self.srv.db.all("SELECT node FROM users WHERE role='admin'"):
                    self.srv.notify(a["node"], f"Backup FAILED: {type(e).__name__}. Trying again hourly. "
                                               "The server's log says why.")

    def now(self):
        """For the admin command."""
        try:
            path = create(self.srv.db, self.srv.cfg)
        except (OSError, sqlite3.Error, zipfile.BadZipFile) as e:
            log.error("backup failed: %s", e)
            return f"Backup FAILED: {type(e).__name__}. The server's log says why."
        self.failed_at, self.told = None, False
        return f"Backed up, {path.stat().st_size / 1024:.0f} KB. {len(existing(self.cfg['folder']))} kept."

    def status(self):
        if not self.cfg["enabled"]:
            return "Nightly backups are off"
        found = existing(self.cfg["folder"])
        if not found:
            return "No backups yet"
        age = ago(found[0][0].timestamp())
        return f"Last backup {'just now' if age == 'now' else age + ' ago'}" + (", then FAILED" if self.told else "")
