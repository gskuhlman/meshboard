"""python -m meshboard run|sim|admin|backup|restore"""
import argparse
import logging
import shutil
import signal
import sqlite3
import sys
import tempfile
import time
import zipfile
from pathlib import Path

from . import backup, config
from .apps import admin
from .db import DB
from .radio import MeshtasticRadio, SimRadio
from .server import Server
from .text import airtime, size

SIM_HELP = """Type what a user would text to the server. ? shows its menu.
  /as bob     become another user (made up as you go; 'admin' runs the server)
  /loss 30    lose 30% of the server's messages
  /pos 39.7 -105   share a position
  /sensor 21 40    broadcast a sensor reading (degrees C, humidity %)
  /quit       leave"""


def run(cfg):
    radio = MeshtasticRadio(cfg["radio"]["serial_port"], cfg["radio"]["tcp_host"])
    server = Server(cfg, radio)
    signal.signal(signal.SIGTERM, signal.default_int_handler)     # "docker stop" ends it like Ctrl+C
    try:
        server.start()
        server.search.warm_up()
        print("Meshboard is running. Press Ctrl+C to stop.")
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    except (OSError, ImportError) as e:
        sys.exit(f"Could not start: {e}")
    finally:
        server.stop()


def numbers(text):
    """'39.7 -105' -> (39.7, -105.0), or None."""
    try:
        first, second = map(float, text.split())
        return first, second
    except ValueError:
        return None


def simulate(cfg, database):
    node_of = lambda name: "!" + name.encode().hex()[:8].rjust(8, "0")
    names = {}
    cfg["server"].update(database=database, admins=[node_of("admin")])
    cfg["limits"]["send_gap_seconds"] = 0.2
    temp = tempfile.TemporaryDirectory(prefix="meshboard-", ignore_cleanup_errors=True)
    pages = Path(temp.name, "knowledge")       # a copy, so trying things out can't change your real pages
    if Path(cfg["knowledge"]["folder"]).is_dir():
        shutil.copytree(cfg["knowledge"]["folder"], pages)
    cfg["knowledge"]["folder"] = str(pages)
    cfg["backup"].update(enabled=False, folder=str(Path(temp.name, "backups")))

    def show(node, text, lost):
        note = "LOST" if lost else f"{size(text)} bytes, ~{airtime(text):.1f}s on air per hop"
        print(f"  -> {names.get(node, node)} [{note}]")
        for line in text.split("\n"):
            print("     " + line)

    radio = SimRadio(show)
    server = Server(cfg, radio)
    server.start()
    server.search.warm_up()
    print(SIM_HELP)
    me = "ann"
    try:
        while True:
            try:
                line = input(f"{me}> ").strip()
            except EOFError:
                break
            if not sys.stdin.isatty():
                print(line)
            if line.startswith("/"):
                command, _, value = line.partition(" ")
                if command == "/quit":
                    break
                if command == "/as" and (value == "admin" or value.isascii() and value.isalnum() and len(value) <= 4):
                    me = value.lower()
                elif command == "/loss" and value.isdigit() and int(value) <= 100:
                    radio.loss = int(value) / 100
                elif command in ("/pos", "/sensor") and (pair := numbers(value)):
                    if command == "/pos":
                        radio.move(node_of(me), *pair)
                    else:
                        radio.on_sensor(node_of(me), me, {"temperature": pair[0], "relativeHumidity": pair[1]})
                else:
                    print(SIM_HELP + "\n(names are up to 4 letters)")
            elif line:
                names[node_of(me)] = me
                radio.receive(node_of(me), line, short_name=me)
                while not server.idle():
                    time.sleep(0.05)
    except KeyboardInterrupt:
        pass
    server.stop()
    temp.cleanup()


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")   # Windows consoles default to cp1252
    parser = argparse.ArgumentParser(prog="meshboard", description="Text-only app server for Meshtastic")
    parser.add_argument("--config", default="config.toml")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="serve a real radio")
    sim = sub.add_parser("sim", help="try it with a pretend radio")
    sim.add_argument("--db", default="sim.db", help="simulator database, separate from the real one")
    adm = sub.add_parser("admin", help='run an admin command here, e.g. admin ROLE ANN editor')
    adm.add_argument("words", nargs="*")
    sub.add_parser("backup", help="make a backup now, even while the server runs")
    res = sub.add_parser("restore", help="put a backup back (stop the server first)")
    res.add_argument("file", help="a zip from the backups folder")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose or args.command == "run" else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for name in ("httpx", "primp", "ddgs"):     # these would log what people search for
        logging.getLogger(name).setLevel(logging.WARNING)
    cfg = config.load(args.config)
    if args.command == "run":
        if not Path(args.config).exists():      # defaults would start it with no admin
            sys.exit(f"Could not start: {Path(args.config).resolve()} is missing")
        run(cfg)
    elif args.command == "sim":
        simulate(cfg, args.db)
    elif args.command in ("backup", "restore"):
        try:
            if args.command == "restore":
                aside = backup.restore(cfg, args.file)
                print(f"Restored {args.file}. What it replaced is in {aside}")
            elif not Path(cfg["server"]["database"]).exists():
                sys.exit("There is no database here to back up")
            else:
                db = DB(cfg["server"]["database"], cfg["server"]["boards"])
                try:
                    print(f"Saved {backup.create(db, cfg)}")
                finally:
                    db.close()
        except (OSError, sqlite3.Error, zipfile.BadZipFile) as e:
            sys.exit(f"The {args.command} failed: {e}")
    else:
        print(admin.console(cfg, " ".join(args.words)))


if __name__ == "__main__":
    main()
