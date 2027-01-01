import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from meshboard import backup, config, forecast, web
from meshboard.apps import almanac, checkin
from meshboard.db import DB
from meshboard.outbox import Outbox
from meshboard.radio import Fix, MeshtasticRadio, Node, Signal, SimRadio
from meshboard.server import Server
from meshboard.text import paginate, size

ADMIN, ANN, BOB = "!000000ad", "!0000000a", "!0000000b"
NAMES = {ADMIN: "BOSS", ANN: "ANN", BOB: "BOB"}


def wait(check, seconds=5):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.005)


class Net:
    def __init__(self, folder=None, **server):
        cfg = config.load()
        cfg["server"].update(admins=[ADMIN], boards=["General", "Repairs"], **server)
        cfg["limits"].update(send_gap_seconds=0, commands_per_minute=1000)
        cfg["backup"]["enabled"] = False
        cfg["knowledge"]["folder"] = str(folder or "no-such-folder")
        self.cfg, self.radio = cfg, SimRadio()
        self.srv = Server(cfg, self.radio, DB(":memory:", cfg["server"]["boards"]))
        self.srv.start()

    def say(self, node, text, **kw):
        """Send a text; return what that node got back."""
        before = len(self.radio.sent)
        self.radio.receive(node, text, NAMES.get(node, ""), **kw)
        wait(self.srv.idle)
        return "\n---\n".join(t for n, t in self.radio.sent[before:] if n == node)


@pytest.fixture
def net():
    n = Net()
    yield n
    n.srv.stop()


@pytest.mark.parametrize("text", ["word " * 200, "x" * 900, "\u6f22\u5b57" * 200, "a\n" * 300, "\U0001f600" * 150])
def test_pages_fit_and_lose_nothing(text):
    pages = paginate(text, 200)
    assert all(0 < size(p) <= 200 for p in pages)
    body = "".join(p.rsplit("\n[send +", 1)[0] for p in pages)
    assert "".join(body.split()) == "".join(text.split())


def test_menu_fits_one_message(net):
    assert "[send" not in net.say(ADMIN, "?")
    assert "X-admin" not in net.say(ANN, "?")


def test_post_read_answer_delete(net):
    assert net.say(ANN, "B 1 P Bridge is out") == "Posted as 1"
    assert "General (1 new)" in net.say(BOB, "b")
    assert "1 Bridge is out -ANN" in net.say(BOB, "B1")
    assert "new" not in net.say(BOB, "B")
    assert net.say(BOB, "A 1 Thanks") == "Answered 1 as 2"
    assert net.say(ANN, "B A 2 Welcome") == "Answered 1 as 3"
    thread = net.say(ANN, "B R 1")
    assert "> 2 BOB" in thread and "> 3 ANN" in thread
    assert "only delete your own" in net.say(BOB, "D 1")
    assert net.say(ADMIN, "B D 1") == "Deleted 1"
    assert net.say(ANN, "R 3") == "No post 3"


def test_post_needs_an_open_board(net):
    assert "Open an app" in net.say(ANN, "P hello")
    net.say(ANN, "B")
    assert "Open a board" in net.say(ANN, "P hello")


def test_resent_message_is_not_posted_twice(net):
    net.say(ANN, "B 1 P hello")
    assert net.say(ANN, "B 1 P hello") == "Already posted as 1"
    assert net.say(ANN, "B 1", packet_id=77) and net.say(ANN, "B 1", packet_id=77) == ""


def test_long_reply_continues_and_repeats(net):
    net.say(ANN, "B 1 P " + "word " * 38)
    net.say(BOB, "B 1 A 1 x")
    net.say(BOB, "A 1 " + "answer " * 25)
    first = net.say(ANN, "R 1")
    assert "[send + for " in first
    assert net.say(ANN, "=") == first
    assert "answer" in net.say(ANN, "+") + net.say(ANN, "+")


def test_mail_is_private(net):
    net.say(BOB, "?")
    assert net.say(ANN, "M bob secret plan") == "Sent to BOB"
    assert net.radio.sent[-2:].count((BOB, "New mail from ANN. M = inbox")) == 1
    assert "*1 ANN" in net.say(BOB, "M")
    assert net.say(ADMIN, "M R 1") == net.say(ANN, "M R 1") == "No message 1 in your inbox"
    assert "secret plan" in net.say(BOB, "R 1")
    assert net.say(BOB, "A 1 agreed") == "Sent to ANN"
    assert net.say(BOB, "M D 1") == "Deleted 1"
    assert net.say(BOB, "M").startswith("Inbox empty")
    assert "No user" in net.say(ANN, "M ZED hi")


def test_only_editors_publish_news(net):
    assert "Only editors" in net.say(ANN, "N P fake")
    assert net.say(ADMIN, "X ROLE ANN editor") == "ANN is now editor"
    assert net.say(ANN, "N P Net at 7") == "Published as 1"
    assert "Net at 7" in net.say(BOB, "N 1")
    assert net.say(ANN, "D 1") == "Deleted 1"


def test_admin_commands_are_hidden_and_protected(net):
    net.say(ANN, "?")
    assert "didn't get" in net.say(ANN, "X U")
    net.say(ADMIN, "X ROLE ANN admin")
    assert "Can't change" in net.say(ANN, "X BAN BOSS")
    assert net.say(ADMIN, "X BAN ANN") == "ANN is now banned"
    assert net.say(ANN, "?") == ""
    assert "BOSS" in net.say(ADMIN, "X U") and "sent" in net.say(ADMIN, "X S")


def test_approval_mode():
    net = Net(join="approval")
    net.say(ADMIN, "?")
    assert "waiting" in net.say(ANN, "B")
    assert any(n == ADMIN and "X OK ANN" in t for n, t in net.radio.sent)
    assert net.say(ANN, "B") == ""
    assert net.say(ADMIN, "X OK ANN") == "ANN is now user"
    assert "BOARDS" in net.say(ANN, "B")
    net.srv.stop()


def test_faked_and_unencrypted_senders_are_refused(net):
    net.say(ANN, "?", key="real")
    assert "key has changed" in net.say(ANN, "B 1 P fake", key="other")
    assert "encrypted" in net.say(BOB, "?", key="")
    assert net.say(BOB, "?", key="") == ""
    assert net.srv.db.user(BOB) is None
    net.say(ADMIN, "X KEY ANN")
    assert "BOARDS" in net.say(ANN, "B", key="other")


def test_admin_always_needs_encryption():
    net = Net(require_encrypted=False)
    assert "ANN" in net.say(ANN, "?", key="")
    assert "encrypted" in net.say(ADMIN, "X U", key="")
    net.srv.stop()


def test_handles_are_unique(net):
    net.say(ANN, "?")
    net.radio.receive("!000000cc", "?", "ann")
    wait(net.srv.idle)
    assert net.srv.db.user("!000000cc")["handle"] == "ann2"
    assert net.say(BOB, "NAME ANN") == "ANN is taken"
    assert net.say(BOB, "NAME Robert") == "You are now Robert"


def test_rate_limit_and_bot_loop_stop(net):
    replies = [net.say(BOB, "automatic reply") for _ in range(5)]
    assert replies[2] and not replies[3] and not replies[4]
    net.cfg["limits"]["commands_per_minute"] = 3
    assert [bool(net.say(ANN, "B")) for _ in range(6)] == [True] * 4 + [False] * 2


RESULTS = [{"title": "Tides", "url": "https://www.noaa.gov/t", "body": "High tide 4:12pm"}]


def test_search_summary_and_source(net, monkeypatch):
    monkeypatch.setattr(web, "search", lambda *a: [dict(r) for r in RESULTS])
    monkeypatch.setattr(web, "read_pages", lambda *a: None)
    monkeypatch.setattr(web, "ollama", lambda cfg, m: "<think>hm</think>**High tide** is 4:12pm.")
    answer = net.say(ANN, "F high tide today")
    assert answer.startswith("High tide is 4:12pm.") and "1 noaa.gov" in answer
    assert "https://www.noaa.gov/t" in net.say(ANN, "F R 1")
    assert "try W Denver" not in net.say(ANN, "F economic forecast")
    assert "try W Denver" in net.say(ANN, "F weather in Denver")


def test_search_without_ollama_or_internet(net, monkeypatch):
    def broken(*a):
        raise OSError("down")
    monkeypatch.setattr(web, "search", lambda *a: [dict(r) for r in RESULTS])
    monkeypatch.setattr(web, "read_pages", lambda *a: None)
    monkeypatch.setattr(web, "ollama", broken)
    assert "noaa.gov: High tide 4:12pm" in net.say(ANN, "F tide")
    monkeypatch.setattr(web, "search", broken)
    assert "Search failed" in net.say(ANN, "F tide")
    net.cfg["limits"]["searches_per_hour"] = 2
    assert "Limit is 2" in net.say(ANN, "F tide")


@pytest.mark.parametrize("url", ["http://127.0.0.1:11434/", "http://localhost/", "http://192.168.1.1/",
                                 "http://[::1]/", "file:///c:/x", "http://169.254.169.254/"])
def test_private_addresses_are_not_fetched(url):
    assert not web.is_public(url)


def test_outbox_retries_then_gives_up():
    class Deaf:
        tries = 0

        def send(self, node, text, on_result):
            self.tries += 1
            on_result(False)
    radio = Deaf()
    box = Outbox(radio, 0, 5, 1)
    box.start()
    box.put(ANN, "hi")
    wait(lambda: box.failed == 1)
    assert radio.tries == 2 and box.idle()
    box.stop()


def test_outbox_times_out_without_an_answer():
    class Silent:
        def send(self, node, text, on_result):
            pass
    box = Outbox(Silent(), 0, 0.05, 0)
    box.start()
    box.put(ANN, "hi")
    wait(lambda: box.failed == 1)
    box.stop()


def test_real_radio_packets():
    """Checks our handling of the Meshtastic library's packets, using a stand-in for the radio."""
    pytest.importorskip("meshtastic")
    radio, got, results = MeshtasticRadio(), [], []
    radio.on_message = got.append
    radio.iface = iface = SimpleNamespace(
        myInfo=SimpleNamespace(my_node_num=1), nodes={ANN: {"user": {"shortName": "ANN"}}},
        sendData=lambda *a, **k: SimpleNamespace(id=99))
    dm = {"from": 10, "to": 1, "id": 5, "pkiEncrypted": True, "publicKey": "abc=", "decoded": {"text": "hi"}}
    radio._received(dm, iface)
    radio._received({**dm, "to": 0xFFFFFFFF}, iface)          # channel chatter is ignored
    assert [(m.node, m.text, m.short_name, m.key) for m in got] == [(ANN, "hi", "ANN", "abc=")]

    def report(sender, reason):
        radio._routing({"from": sender, "decoded": {"requestId": 99, "routing": {"errorReason": reason}}}, iface)
    radio.send(ANN, "yo", results.append)
    report(1, "NONE")                 # only a relay heard it
    assert results == []
    report(10, "NONE")                # the user's radio got it
    radio.send(ANN, "yo", results.append)
    report(1, "MAX_RETRANSMIT")
    assert results == [True, False]


DENVER = ("Denver, Colorado", 39.74, -104.98)
WARNING = {"event": "Winter Storm Warning", "ends": "2026-12-31T05:00:00-07:00", "instruction": "Stay home."}


@pytest.fixture
def sky(net, monkeypatch):
    """Weather with fake services. Set net.down to break the forecast, net.alerts to change the alerts."""
    net.down, net.alerts, net.asked = False, [], []

    def fake_forecast(lat, lon, metric):
        net.asked.append((lat, lon))
        if net.down:
            raise OSError
        return "36F cloudy"

    def fake_alerts(lat, lon):
        if net.alerts == "down":
            raise OSError
        return net.alerts
    monkeypatch.setattr(forecast, "find_place", lambda t: DENVER if "denver" in t.lower() else None)
    monkeypatch.setattr(forecast, "forecast", fake_forecast)
    monkeypatch.setattr(forecast, "alerts", fake_alerts)
    return net


def test_weather_for_a_place_and_saved_place(sky):
    assert "didn't send a position" in sky.say(ANN, "W")
    assert sky.say(ANN, "W Denver CO") == "Denver, Colorado\n36F cloudy"
    assert "Can't find" in sky.say(ANN, "W Zzz")
    assert sky.say(ANN, "W SET denver") == "Saved Denver, Colorado. W = your weather"
    assert "36F" in sky.say(ANN, "W")
    assert "W now uses your GPS" in sky.say(ANN, "W SET GPS")
    assert "didn't send" in sky.say(ANN, "W")


def test_skywarn_alerts(sky):
    sky.alerts = [WARNING]
    assert "! Winter Storm Warning til Thu 05:00 (S)" in sky.say(ANN, "W Denver")
    answer = sky.say(ANN, "S")
    assert "ALERTS Denver" in answer and "Stay home." in answer
    sky.alerts = "down"
    assert "Couldn't check" in sky.say(ANN, "W Denver")
    assert "doesn't mean there are none" in sky.say(ANN, "S")
    sky.alerts = None
    assert "only cover the US" in sky.say(ANN, "S")
    sky.radio.move(BOB, 1.234, 2.345)
    sky.alerts = []
    assert sky.say(BOB, "S") == "No active alerts for Your position"


def test_spotter_reports(sky):
    assert "NOT sent to NWS" in sky.say(ANN, "S P hail 1in, Main St")
    assert "1 ANN now: hail" in sky.say(BOB, "S R")
    assert "1 spotter report: S R" in sky.say(BOB, "S Denver")
    assert "own reports" in sky.say(BOB, "D 1")
    assert sky.say(ANN, "S D 1") == "Deleted 1"
    assert "No reports" in sky.say(BOB, "S R")


def test_automatic_alerts(sky):
    def alert(event, number, severity="Severe", action="NEW"):
        return {"event": event, "severity": severity, "id": f"{number}{action}",
                "parameters": {"VTEC": [f"/O.{action}.KBOU.WS.W.{number}.000000T0000Z-261231T1200Z/"]}}

    def check():
        before = len(sky.radio.sent)
        sky.srv.skywarn.check()
        wait(sky.srv.idle)
        return sky.radio.sent[before:]
    sky.alerts = [alert("Old Warning", "0001")]
    answer = sky.say(ANN, "S ON Denver CO")
    assert "ON for Denver" in answer and "Active now: Old Warning" in answer
    assert check() == []
    sky.alerts = [alert("Tornado Warning", "0002"), alert("Wind Advisory", "0003", "Moderate")]
    assert check() == [(ANN, "! TORNADO WARNING\nfor Denver, Colorado. S = details")]
    sky.alerts = [alert("Tornado Warning", "0002", action="CON")]       # an update, not a new alert
    assert check() == []
    sky.alerts = "down"
    assert check() == []
    sky.srv.skywarn.last_good -= 3600
    assert "can't reach" in check()[0][1] and check() == []
    sky.alerts = [alert("Flood Warning", "0004")]
    assert "are off" in sky.say(ANN, "S OFF")
    assert check() == []


def test_old_forecast_is_labelled_when_offline(sky, monkeypatch):
    sky.say(ANN, "W Denver")
    sky.down = True
    assert "NO INTERNET" not in sky.say(ANN, "W Denver")      # still fresh
    for key, (then, value) in list(sky.srv.weather.cache.items()):
        sky.srv.weather.cache[key] = (then - 7200, value)
    assert "NO INTERNET, 2h old" in sky.say(ANN, "W Denver")
    sky.srv.weather.cache.clear()
    assert "Can't reach" in sky.say(ANN, "W Denver")


def test_position_is_rounded(sky):
    sky.radio.move(ANN, 39.73912, -104.99031)
    assert "Your position\n36F" in sky.say(ANN, "W")
    assert sky.asked == [(39.74, -104.99)]


def test_mesh_sensors(net):
    assert "No sensor" in net.say(ANN, "W L")
    radio = MeshtasticRadio()
    radio.on_sensor = net.srv.weather.record
    radio.iface = iface = SimpleNamespace(nodes={BOB: {"user": {"shortName": "BOB"}, "position": {"latitude": 1.5, "longitude": 2.5}}})
    for metrics in ({"temperature": 20.0, "relativeHumidity": 41.2}, {}):
        radio._telemetry({"from": 11, "decoded": {"telemetry": {"environmentMetrics": metrics}}}, iface)
    assert "BOB 68F 41% (now)" in net.say(ANN, "W L")
    assert (radio.position(BOB).lat, radio.position(BOB).lon) == (1.5, 2.5) and radio.position(ANN) is None


@pytest.mark.parametrize("text, expected", [
    ("Denver CO", ("Denver", "Colorado")), ("St Louis, mo", ("St Louis", "Missouri")),
    ("Paris, France", ("Paris", "France")), ("80202", ("80202", "")), ("New York", ("New York", ""))])
def test_split_place(text, expected):
    assert forecast.split_place(text) == expected


def test_post_and_find_positions(net):
    assert "didn't send a position" in net.say(ANN, "L P at camp")
    net.radio.move(ANN, 39.7392, -104.9903, error=2918)
    answer = net.say(ANN, "L P at camp")
    assert "Posted 39.73920,-104.99030" in answer and "within 1.8mi" in answer
    assert "Posted 40.01500,-105.27050" in net.say(BOB, "L P 40.0150, -105.2705 trailhead")
    listing = net.say(BOB, "L")
    assert "BOB now trailhead" in listing and "ANN now 24.2mi SE at camp" in listing
    details = net.say(BOB, "L ann")
    assert "39.73920,-104.99030" in details and "24.2mi SE of your position" in details and "at camp" in details
    assert "aren't valid" in net.say(BOB, "L P 99.5 -105.2")
    assert "deleted" in net.say(ANN, "L D")
    assert "No position posted by ann" in net.say(BOB, "L ann")


def test_positions_only_follow_people_who_agree(net):
    net.radio.move(ANN, 10.0, 20.0)
    assert "No positions" in net.say(BOB, "L")
    assert "first" in net.say(ANN, "L ON")
    net.say(ANN, "L P")
    net.radio.move(ANN, 11.0, 20.0)
    assert "10.00000" in net.say(BOB, "L ANN")
    net.say(ANN, "L ON")
    net.radio.move(ANN, 12.0, 20.0)
    assert "12.00000" in net.say(BOB, "L ANN")
    net.say(ANN, "L OFF")
    net.radio.move(ANN, 13.0, 20.0)
    assert "12.00000" in net.say(BOB, "L ANN")


def test_server_asks_the_radio_when_it_has_no_position(net, monkeypatch):
    asked = []

    def request(node):
        asked.append(node)
        net.radio.move(node, 5.5, 6.5)
        return True
    monkeypatch.setattr(net.radio, "request_position", request)
    assert "Posted 5.50000,6.50000" in net.say(ANN, "L P")
    net.say(ANN, "L P")
    assert asked == [ANN]


def test_real_position_packets():
    pytest.importorskip("meshtastic")
    radio, got, sent = MeshtasticRadio(), [], []
    radio.on_position = lambda node, fix: got.append((node, fix))
    config_ = SimpleNamespace(position=SimpleNamespace(fixed_position=False))
    radio.iface = iface = SimpleNamespace(
        myInfo=SimpleNamespace(my_node_num=1), localNode=SimpleNamespace(localConfig=config_),
        nodes={"!00000001": {}}, sendData=lambda *a, **k: sent.append(k["destinationId"]))
    radio._position({"from": 10, "decoded": {"position": {"latitude": 1.0, "longitude": 2.0, "precisionBits": 13}}}, iface)
    radio._position({"from": 10, "decoded": {"position": {}}}, iface)
    assert len(got) == 1 and got[0][0] == ANN and 2900 < radio.position(ANN).error < 2930
    assert radio.request_position(ANN) and sent == [ANN]
    iface.nodes["!00000001"]["position"] = {"latitude": 1.0, "longitude": 1.0}
    assert not radio.request_position(ANN)        # would overwrite our own radio's position
    config_.position.fixed_position = True
    assert radio.request_position(ANN)


@pytest.fixture
def library(tmp_path):
    (tmp_path / "Safe water.md").write_text("# Safe water\n\n**BOIL:** one minute\n\nBLEACH: 8 drops\n" + "filler words here\n" * 30, "utf-8")
    (tmp_path / "radio").mkdir()
    (tmp_path / "radio" / "Calling.txt").write_text("146.520 on [2m](http://x)", "utf-8")
    net = Net(folder=tmp_path)
    yield net, tmp_path
    net.srv.stop()


def test_knowledge_reading_and_search(library):
    net, folder = library
    contents = net.say(ANN, "K")
    assert "Calling" in contents and "Safe water" in contents
    n = net.srv.db.one("SELECT id FROM pages WHERE title='Safe water'")["id"]
    assert net.say(ANN, f"K {n}").startswith("SAFE WATER\nBOIL: one minute")
    assert net.say(ANN, f"K {n} bleach") == f"SAFE WATER\nBLEACH: 8 drops\nOnly part of it. K {n} = whole page"
    assert "Safe water" in net.say(ANN, "K boiling")            # finds "boil" too
    assert net.say(ANN, "K 2m") == "CALLING\n146.520 on 2m"
    assert "Nothing about" in net.say(ANN, "K how do I find the zebra")
    assert net.say(ANN, 'K "AND* (') and net.say(ANN, "K !!!")   # odd characters don't break search


def test_knowledge_follows_the_folder(library):
    net, folder = library
    net.say(ANN, "K")
    before = net.srv.db.one("SELECT id FROM pages WHERE title='Safe water'")["id"]
    (folder / "Safe water.md").write_text("# Safe water\nNew zebra text", "utf-8")
    assert "New zebra text" in net.say(ANN, "K zebra")
    assert net.srv.db.one("SELECT id FROM pages WHERE title='Safe water'")["id"] == before
    (folder / "Safe water.md").unlink()
    assert "Nothing about" in net.say(ANN, "K zebra")
    assert "No page" in net.say(ANN, f"K {before}")


def test_only_editors_change_knowledge(library):
    net, folder = library
    assert "Only editors" in net.say(ANN, "K P Fake: text")
    assert net.say(ADMIN, "K P ../../Evil: Shelter: at the school") == "Saved as page 3"
    assert (folder / "Evil.md").exists() and not list(folder.parent.glob("Evil*"))
    assert net.say(ADMIN, "A 3 Bring water") == "Added to page 3"
    assert net.say(ADMIN, "A 3 Bring water") == "Already added"
    assert "Shelter: at the school\nBring water" in net.say(ANN, "K 3")
    assert "exists" in net.say(ADMIN, "K P evil: again") or not (folder / "EVIL.md").exists()
    assert "Only editors" in net.say(ANN, "K D 3")
    assert "Removed" in net.say(ADMIN, "K D 3")
    assert (folder / ".removed" / "Evil.md").exists() and "No page 3" in net.say(ANN, "K 3")


def test_longest_menu_fits_one_message(net):
    net.say(ADMIN, "NAME LONGNAME")
    net.say(ANN, "M LONGNAME hi")
    assert "[send" not in net.say(ADMIN, "?")


def test_signal_check(net):
    assert net.say(ANN, "T") == "I hear you directly\nSNR 6.25 dB, RSSI -82 dBm: strong\n24 dB to spare"
    net.radio.positions["!00000001"] = Fix(39.74, -104.98, time.time())
    net.radio.positions[ANN] = Fix(40.09, -104.98, time.time())
    assert "You're 24.2mi N of me" in net.say(ANN, "ping")
    relayed = net.say(ANN, "T", signal=Signal(-16, -120, 2))
    assert "through 2 relays" in relayed and "Last relay to me: SNR -16 dB, RSSI -120 dBm: weak" in relayed
    assert "internet" in net.say(ANN, "T", signal=Signal(5, -80, 1, True))
    assert "Can't tell" in net.say(ANN, "T", signal=Signal(5, -80, None))
    net.say(ANN, "B 1")
    net.say(ANN, "T")
    assert net.say(ANN, "P hello") == "Posted as 1"          # still in the board they had open


def test_signal_distance_hides_when_positions_are_rough(net):
    net.radio.positions["!00000001"] = Fix(39.74, -104.98, time.time(), 2900)
    net.radio.positions[ANN] = Fix(39.75, -104.98, time.time(), 2900)
    assert "of me" not in net.say(ANN, "T")


def test_mesh_health(net):
    net.say(ANN, "?")
    now = time.time()
    net.radio.known["!a1b2c3d4"] = Node("!a1b2c3d4", "SOLR", "W0ABC Solar Node", now - 180, 82, 4.0, 5.0, 3.0, 0)
    net.radio.known["!a1b2c3d5"] = Node("!a1b2c3d5", "T114", "T114 abc", now - 7200, 18, 3.5, None, 3.0, 2)
    top = net.say(ANN, "H")
    assert "3 nodes heard in 24h, 2 directly" in top and "Low: T114 18%" in top
    assert "SOLR 3m 82% direct" in net.say(ANN, "H L") and "T114 2h 18% 2 hops" in net.say(ANN, "H L")
    assert "Battery 82%, 4.00V" in net.say(ANN, "H w0abc-solar") and "W0ABC Solar" in net.say(ANN, "H c3d4")
    assert "Which one" in net.say(ANN, "H abc") and "No node" in net.say(ANN, "H zzz")
    assert "Only admins" in net.say(ANN, "H ON SOLR") and "H ON" not in net.say(ANN, "?H")
    assert "H ON" in net.say(ADMIN, "?H")


def test_health_warnings(net):
    now, sent = time.time(), net.radio.sent
    solar = net.radio.known["!a1b2c3d4"] = Node("!a1b2c3d4", "1234", "w0abc-solar", now, 82, 4.0)
    net.radio.connected_at = now - 5 * 86400
    assert "below 40%" in net.say(ADMIN, "H ON 1234 40") and "below 30%" in net.say(ADMIN, "H ON 1234")
    check = lambda: (sent.clear(), net.srv.health.check(), wait(net.srv.idle), [t for _, t in sent])[-1]
    assert check() == []
    solar.battery = 29
    assert check() == ["1234 battery LOW: 29%, 4.00V"] and check() == []
    solar.battery = 31
    assert check() == []                       # wobbling around the limit isn't news
    solar.battery = 45
    assert check() == ["1234 battery OK again: 45%"]
    solar.heard = now - 13 * 3600
    net.radio.connected_at = now - 3600        # we only just started listening
    assert check() == []
    net.radio.connected_at = None              # our own radio is unplugged
    assert check() == []
    net.radio.connected_at = now - 5 * 86400
    assert check() == ["1234 is QUIET: last heard 13h ago, battery 45%"] and check() == []
    assert "1234 QUIET 13h" in net.say(ADMIN, "H")
    solar.heard = now
    assert check() == ["1234 is back. 45%"]
    assert net.say(ADMIN, "H OFF 1234") == "No longer watching 1234"
    solar.battery = 5
    assert check() == []


def test_real_radio_nodes_and_signal():
    pytest.importorskip("meshtastic")
    from meshtastic.protobuf import localonly_pb2
    radio, now = MeshtasticRadio(), time.time()
    config_ = localonly_pb2.LocalConfig()
    config_.lora.use_preset = True
    channel = SimpleNamespace(settings=SimpleNamespace(module_settings=SimpleNamespace(position_precision=13)))
    radio.iface = iface = SimpleNamespace(
        myInfo=SimpleNamespace(my_node_num=1), localNode=SimpleNamespace(localConfig=config_, channels=[channel]),
        nodes={"!00000001": {"lastHeard": now, "position": {"latitude": 39.7391, "longitude": -104.9903}},
               ANN: {"user": {"shortName": "ANN"}, "lastHeard": now - 9000, "snr": 1.0, "deviceMetrics": {"batteryLevel": 101}},
               BOB: {"user": {"shortName": "BOB"}, "lastHeard": now - 50, "hopsAway": 1}, "!000000ff": {}})
    assert [n.short for n in radio.nodes()] == ["BOB", "ANN"]
    radio._any({"from": 10, "hopStart": 3, "hopLimit": 3, "rxSnr": 5.5, "rxRssi": -90}, iface)
    first = radio.nodes()[0]
    assert (first.short, first.hops, first.snr, first.battery) == ("ANN", 0, 5.5, 101)
    assert radio._signal({"hopStart": 3, "rxRssi": -90}) == Signal(0.0, -90, 3)      # zeros are left out of packets
    assert radio._signal({"hopLimit": 3}).hops is None
    assert radio.snr_floor() == -17.5
    config_.lora.modem_preset = config_.lora.MEDIUM_FAST
    assert radio.snr_floor() == -12.5
    shared = radio.shared_position()
    assert shared.error > 2900 and shared.lat != 39.7391
    channel.settings.module_settings.position_precision = 0
    assert radio.shared_position() is None


def disk_net(tmp_path):
    (tmp_path / "pages").mkdir(exist_ok=True)
    (tmp_path / "pages" / "Water.md").write_text("# Water\nBOIL it", "utf-8")
    n = Net(folder=tmp_path / "pages", database=str(tmp_path / "live.db"))
    n.cfg["backup"].update(enabled=True, folder=str(tmp_path / "backups"), keep=3)
    n.srv.stop()
    n.srv.db.close()
    n.srv = Server(n.cfg, n.radio)
    n.srv.outbox.start()
    return n


def test_backup_and_restore(tmp_path):
    n = disk_net(tmp_path)
    n.srv.db.add_user(ANN, "ANN", "user", "k")
    n.srv.db.run("INSERT INTO posts(board,author,text,created) VALUES(1,?,'precious',1)", ANN)
    saved = backup.create(n.srv.db, n.cfg)               # with the database open and in use
    n.srv.db.run("DELETE FROM posts")
    (tmp_path / "pages" / "Water.md").write_text("spoiled", "utf-8")
    (tmp_path / "pages" / "New.md").write_text("new", "utf-8")
    with pytest.raises(OSError, match="still running"):
        backup.restore(n.cfg, saved)
    n.srv.db.close()
    aside = backup.restore(n.cfg, saved)
    db = DB(n.cfg["server"]["database"])
    assert db.one("SELECT text FROM posts")["text"] == "precious"
    db.close()
    assert "BOIL" in (tmp_path / "pages" / "Water.md").read_text("utf-8") and not (tmp_path / "pages" / "New.md").exists()
    assert (aside / "live.db").exists() and (aside / "knowledge" / "New.md").exists()
    # a wrecked live database can still be replaced, and a wrecked backup changes nothing
    (tmp_path / "live.db").write_bytes(b"garbage" * 500)
    time.sleep(1.1)                                       # the folder it moves things to is named by the second
    backup.restore(n.cfg, saved)
    backup.check(tmp_path / "live.db")
    saved.write_bytes(saved.read_bytes()[:-400])
    before = (tmp_path / "live.db").read_bytes()
    with pytest.raises(Exception):
        backup.restore(n.cfg, saved)
    assert (tmp_path / "live.db").read_bytes() == before


def test_backup_schedule_and_cleanup(tmp_path, monkeypatch):
    n = disk_net(tmp_path)
    folder = tmp_path / "backups"
    count = lambda: len(backup.existing(folder))
    day = lambda d, h: datetime(2026, 12, d, h, 5)
    n.srv.backups.tick(day(1, 14))
    assert count() == 1                                   # none yet, so straight away
    (folder / "my notes.zip").write_text("keep me")
    n.srv.backups.tick(day(1, 23)), n.srv.backups.tick(day(2, 2))
    assert count() == 1
    n.srv.backups.tick(day(2, 3)), n.srv.backups.tick(day(2, 4))
    assert count() == 2
    n.srv.backups.tick(day(5, 1))                         # was switched off for days
    assert count() == 3
    n.srv.backups.tick(day(5, 3))
    assert count() == 3 and backup.existing(folder)[0][0] == day(5, 3) and (folder / "my notes.zip").exists()

    n.srv.db.add_user(ADMIN, "BOSS", "admin", "k")
    n.radio.sent.clear()
    n.cfg["backup"]["folder"] = str(folder / "my notes.zip")     # a folder that can't be written to
    n.srv.backups.tick(day(6, 3)), n.srv.backups.tick(day(6, 4))
    n.srv.backups.failed_at -= 4000
    n.srv.backups.tick(day(6, 5))
    wait(n.srv.idle)
    assert len(n.radio.sent) == 1 and "Backup FAILED" in n.radio.sent[0][1]      # told once
    n.srv.stop()
    n.srv.db.close()


def test_backup_by_admin(tmp_path):
    n = disk_net(tmp_path)
    admin_ = {"node": ADMIN, "role": "admin", "handle": "BOSS"}
    assert "No backups yet" in n.srv.command(admin_, "X S")
    assert n.srv.command(admin_, "X BK").startswith("Backed up") and "Last backup just now" in n.srv.command(admin_, "X S")
    n.srv.stop()
    n.srv.db.close()


def test_menu_lists_everything_in_two_messages(net):
    net.cfg["web"]["enabled"] = True
    net.cfg["server"]["name"] = "A very long name for a server"
    net.say(ADMIN, "NAME LONGNAME")
    for i in range(12):
        net.say(ANN, f"M LONGNAME hi {i}")
    top = net.say(ADMIN, "?")
    parts = top.split("\n---\n")
    assert len(parts) == 2 and max(map(size, parts)) <= 200 and "[send" not in top
    assert "M)ail (12 new)" in parts[0] and "WEB-page" in parts[1] and net.say(ADMIN, "=") == top
    for letter in "BMNVCJLWSUKQFTHX":
        assert letter + ")" in top or letter + "-" in top
    assert "X-admin" not in net.say(ANN, "?")
    assert net.say(ANN, "B)") == net.say(ANN, "B") and "GENERAL" in net.say(ANN, "b) 1").upper()
    for letter in "BMNVCJLWSUKQFTHX":
        assert net.say(ADMIN, "?" + letter)


@pytest.mark.parametrize("text,expected", [
    ("ok", 0), ("need A mower", 1), ("need water", 1), ("all fine, no help needed", 0), ("don't need anything", 0),
    ("ok, can help with a chainsaw", 0), ("ok but Bob is injured", 1), ("no power, need water", 1),
    ("SOS trapped in car", 2), ("sos", 2), ("Emergency! fire", 2)])
def test_need_or_emergency(text, expected):
    assert checkin.level(text) == expected


def test_roll_call(net):
    for node in (ADMIN, ANN, BOB):
        net.say(node, "?")
    assert "No check-ins" in net.say(ANN, "C") and net.say(ANN, "C ok") == "Checked in\nC = who else has"
    assert "OK: ANN" in net.say(BOB, "C")
    assert "Only admins" in net.say(ANN, "C CALL")
    assert "Roll call open: Storm check" in net.say(ADMIN, "C OPEN Storm check")
    assert "No answer: ANN, BOB, BOSS" in net.say(ANN, "C")              # earlier check-ins don't count
    net.radio.sent.clear()
    assert "Texting 2: ANN, BOB" in net.say(ADMIN, "C CALL")
    assert {n for n, t in net.radio.sent if "Storm check: please check in" in t} == {ANN, BOB}
    assert "Already texted" in net.say(ADMIN, "C CALL")
    assert "Checked in: Storm check" in net.say(ANN, "C ok")
    net.radio.sent.clear()
    asked = net.say(BOB, "C need A mower")
    assert "Listed: need A mower" in asked and "911" not in asked and dict(net.radio.sent)[ADMIN] == "BOB: need A mower"
    assert "BOB now: need A mower" in net.say(ANN, "C") and "need A mower" in net.say(ANN, "C R BOB")
    assert "SOS sent to 1 admin." in net.say(BOB, "C SOS trapped") and "! SOS from BOB" in dict(net.radio.sent)[ADMIN]
    assert "! SOS BOB now" in net.say(ANN, "C")
    assert "no one else for me to alert" in net.say(ADMIN, "C SOS test") and "C SOS" in net.say(BOB, "C help")
    net.srv.db.run("DELETE FROM checkins WHERE node=?", ADMIN)
    net.say(BOB, "C ok")
    assert "BOB is now OK" in dict(net.radio.sent)[ADMIN]
    assert "OK: BOB, ANN\nNo answer: BOSS" in net.say(ADMIN, "C CLOSE")


def test_jobs(net):
    for node in (ADMIN, ANN, BOB):
        net.say(node, "?")
    net.radio.sent.clear()
    assert "Job 1 added" in net.say(ANN, "J P Tree down on Main St")
    net.say(ANN, "J P ! Gas smell at school")
    assert net.say(BOB, "J").index("2 !") < net.say(BOB, "J").index("1 Tree")          # urgent first
    assert "Job 1 is yours" in net.say(BOB, "J TAKE 1") and "BOB took job 1" in dict(net.radio.sent)[ANN]
    assert net.say(ADMIN, "J TAKE 1") == "BOB already has job 1"
    net.say(ANN, "J TAKE 2")
    assert net.say(BOB, "J DROP 2") == "Job 2 belongs to ANN"
    assert "Only admins" in net.say(BOB, "J GIVE 2 BOB")
    assert net.say(ADMIN, "J GIVE 2 BOB") == "Job 2 given to BOB" and "Job 2 is yours" in dict(net.radio.sent)[BOB]
    assert net.say(BOB, "A 1 need a saw") == "Note added to job 1"
    assert net.say(BOB, "J DONE 1 cleared") == "Job 1 finished"
    detail = net.say(ANN, "J1")
    assert "1 DONE by BOB" in detail and "BOB now: need a saw" in detail and "BOB now: cleared" in detail
    assert "Tree" not in net.say(ANN, "J") and "Tree" in net.say(ANN, "J OLD")
    assert "was finished" in net.say(ANN, "J TAKE 1") and "only delete" in net.say(BOB, "J D 2")


def test_polls(net):
    assert "V P" in net.say(ANN, "V P Meet?") and "Poll 1 is open" in net.say(ANN, "V P Meet Sat? yes / no / may be")
    assert "Already" in net.say(ANN, "V P Meet Sat? yes / no / may be")
    assert "1 yes: 1 (you)" in net.say(BOB, "V 1 1")
    changed = net.say(BOB, "V 1 may")
    assert "1 yes: 0" in changed and "3 may be: 1 (you)" in changed
    assert "1 to 3" in net.say(BOB, "V 1 9") and "Only the person" in net.say(BOB, "V CLOSE 1")
    assert "1 Meet Sat? (1)" in net.say(BOB, "V")
    assert "CLOSED" in net.say(ANN, "V CLOSE 1") and net.say(BOB, "V 1 1") == "Poll 1 is closed"
    assert "No open polls" in net.say(BOB, "V")


def test_almanac_against_published_times():
    utc = lambda *a: datetime(*a, tzinfo=timezone.utc).timestamp()
    noon = lambda *a: utc(*a, 12)
    near = lambda a, b, minutes: abs(a - b) < minutes * 60
    # Greenwich, 20 March 2024 (NOAA): sunrise 06:03, sunset 18:13 UTC
    assert near(almanac.crossing(noon(2024, 3, 20), 51.48, 0, -0.833, -1), utc(2024, 3, 20, 6, 3), 3)
    assert near(almanac.crossing(noon(2024, 3, 20), 51.48, 0, -0.833, 1), utc(2024, 3, 20, 18, 14), 3)
    assert almanac.crossing(noon(2024, 6, 20), 75, 0, -0.833, 1) is None
    # Total solar eclipse 8 April 2024 18:21 UTC, lunar eclipse 14 March 2025 06:55 UTC
    assert near(almanac.next_phase(utc(2024, 4, 1), 0), utc(2024, 4, 8, 18, 21), 25)
    assert near(almanac.next_phase(utc(2025, 3, 1), 180), utc(2025, 3, 14, 6, 55), 25)
    assert "stays down" in almanac.report(("Pole", 85, 0), utc(2024, 12, 20, 12))
    assert "stays up" in almanac.report(("South", -85, 0), utc(2024, 12, 20, 12))


def test_almanac_command(sky):
    assert "39.7,-105, " in sky.say(ANN, "U 39.7 -105") and "lit" in sky.say(ANN, "moon Denver")
    assert "send a position" in sky.say(ANN, "U") and "valid" in sky.say(ANN, "U 95 10")


def test_ask_ai(library, monkeypatch):
    net, _ = library
    asked = []

    def fake(cfg, messages, most=300):
        asked.append(messages)
        return "**Eight** drops. (K 1) Also see (K 99)"
    monkeypatch.setattr(web, "ollama", fake)
    page = net.srv.library.related("how much bleach for water?")[0]["id"]
    reply = net.say(ANN, "Q how much bleach for water?")
    assert reply == f"Eight drops. (K {page}) Also see" if page == 1 else "Eight drops" in reply
    assert "BLEACH: 8 drops" in asked[0][0]["content"]
    net.say(ANN, "Q and for ice?")
    assert [m["role"] for m in asked[1]] == ["system", "user", "assistant", "user"]
    net.say(ANN, "Q NEW")
    net.say(ANN, "Q hello there")
    assert len(asked[2]) == 2
    monkeypatch.setattr(web, "ollama", lambda *a: 1 / 0)
    assert "isn't answering" in net.say(ANN, "ai why")


class Browser:
    def __init__(self, net):
        self.base, self.cookie = f"http://127.0.0.1:{net.srv.web.http.server_address[1]}", ""

    def __call__(self, path, body=None, **headers):
        """(status, answer)"""
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data, {"Content-Type": "application/json", "Cookie": self.cookie, **headers})
        try:
            with urllib.request.urlopen(request, timeout=5) as r:
                if r.headers["Set-Cookie"]:
                    self.cookie = r.headers["Set-Cookie"].split(";")[0]
                raw = r.read()
                return r.status, json.loads(raw) if "json" in r.headers["Content-Type"] else raw.decode()
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def say(self, text):
        last = self("/api/feed?after=0")[1]["last"]
        assert self("/api/send", {"text": text})[0] == 200
        return self("/api/feed?after=" + str(last))[1]["events"][-1]


@pytest.fixture
def webnet(net):
    net.srv.web.cfg.update(enabled=True, port=0)
    net.srv.web.start()
    return net


def sign_in(net, node):
    b = Browser(net)
    code = net.say(node, "WEB").split("\n")[0].removeprefix("Web code: ")
    assert b("/api/login", {"text": code})[0] == 200
    return b, code


def test_web_sign_in(webnet):
    stranger = Browser(webnet)
    assert "<title>Meshboard" in stranger("/")[1]
    assert stranger("/api/me")[0] == stranger("/api/feed")[0] == stranger("/api/send", {"text": "B"})[0] == 401
    ann, code = sign_in(webnet, ANN)
    assert ann("/api/me")[1]["handle"] == "ANN"
    assert stranger("/api/login", {"text": code})[0] == 403                     # each code works once
    assert ann("/api/send", {"text": "B"}, Origin="http://evil.example")[0] == 403
    assert ann("/api/send", {"text": "B"}, **{"Content-Type": "text/plain"})[0] == 403
    webnet.srv.db.run("UPDATE users SET role='banned' WHERE node=?", ANN)
    assert ann("/api/me")[0] == 401
    webnet.srv.db.run("UPDATE users SET role='user' WHERE node=?", ANN)
    ann("/api/logout", {})
    assert ann("/api/me")[0] == 401
    for _ in range(8):
        status, answer = stranger("/api/login", {"text": "00000000"})
    assert status == 403 and "Too many" in answer["error"]


def test_web_and_radio_are_kept_apart(webnet):
    ann, _ = sign_in(webnet, ANN)
    webnet.say(ANN, "B 1")
    webnet.radio.sent.clear()
    boards = ann.say("B")
    assert "General" in boards["text"] and boards["opens"] == "B #" and webnet.radio.sent == []
    ann.say("B 2")
    ann.say("P from the web")
    assert webnet.say(ANN, "P from the radio") == "Posted as 2"                  # still in board 1 by radio
    assert webnet.srv.db.one("SELECT board FROM posts WHERE id=1")["board"] == 2
    webnet.say(BOB, "M ANN hello")                                                # news reaches both places
    assert any("New mail from BOB" in t for n, t in webnet.radio.sent if n == ANN)
    assert ann("/api/feed?after=0")[1]["events"][-1]["kind"] == "note"
    long = ann.say("B 1 P " + "x" * 600), ann.say("B R 3")
    assert "x" * 600 in long[1]["text"]                                           # not cut into radio-sized parts


def test_background_answers_go_where_they_were_asked(webnet, monkeypatch):
    monkeypatch.setattr(web, "ollama", lambda *a: "Forty-two")
    ann, _ = sign_in(webnet, ANN)
    webnet.radio.sent.clear()
    ann("/api/send", {"text": "Q why"})
    wait(webnet.srv.idle)
    assert ann("/api/feed?after=0")[1]["events"][-1]["text"] == "Forty-two" and webnet.radio.sent == []
    assert webnet.say(ANN, "Q why") == "Forty-two"


def test_web_admin_and_people_without_a_radio(webnet):
    boss, _ = sign_in(webnet, ADMIN)
    assert "didn't get that" in boss.say("X U")["text"] and "Published" in boss.say("N P hello all")["text"]
    webnet.say(ANN, "?")
    assert "has a radio" in webnet.say(ADMIN, "X WEB ANN")                       # can't be used to read ANN's mail
    code = webnet.say(ADMIN, "X WEB Carl").split("\n")[0].split(": ")[1]
    carl = Browser(webnet)
    assert carl("/api/login", {"text": code})[0] == 200
    webnet.radio.sent.clear()
    assert webnet.say(ANN, "M Carl hi") == "Sent to Carl"
    assert [n for n, _ in webnet.radio.sent] == [ANN]                             # nothing is transmitted to Carl
    assert "New mail" in carl("/api/feed?after=0")[1]["events"][-1]["text"] and "hi" in carl.say("M R 1")["text"]
    assert "position" in carl.say("L P")["text"]


def test_web_is_only_for_the_local_network():
    from meshboard.webui import local
    assert all(map(local, ("127.0.0.1", "192.168.1.5", "10.0.0.2", "::1", "::ffff:192.168.1.5", "fe80::1%eth0")))
    assert not any(map(local, ("8.8.8.8", "::ffff:8.8.8.8", "2600::1", "")))


def test_web_port_taken_does_not_stop_the_radio(webnet):
    other = Net()
    other.srv.web.cfg.update(enabled=True, port=webnet.srv.web.http.server_address[1])
    other.srv.web.start()
    assert other.srv.web.http is None and "Meshboard" in other.say(ANN, "?")
    other.srv.stop()


def test_web_sign_in_by_name(webnet):
    webnet.srv.web.cfg["sign_in_code"] = False
    webnet.say(ANN, "M ANN hi")
    assert "type your name: ANN" in webnet.say(ANN, "WEB")
    b = Browser(webnet)
    assert b("/api/start")[1]["code"] is False and b("/api/me")[0] == 401
    assert b("/api/login", {"text": "ann"})[0] == 200 and b("/api/me")[1]["handle"] == "ANN"
    status, answer = b("/api/login", {"text": "Dora"})
    assert status == 403 and answer["new"] and not webnet.srv.db.find_user("Dora")         # a typo doesn't make an account
    assert b("/api/login", {"text": "Dora", "create": True})[0] == 200 and b("/api/me")[1]["handle"] == "Dora"
    assert b("/api/login", {"text": "no good"})[0] == 403
    webnet.srv.db.run("UPDATE users SET role='banned' WHERE node=?", ANN)
    assert b("/api/login", {"text": "ANN"})[0] == 403
    webnet.cfg["server"]["join"] = "approval"
    assert b("/api/login", {"text": "Eve", "create": True})[0] == 403
