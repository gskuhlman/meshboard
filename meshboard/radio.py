import itertools
import logging
import random
import threading
import time
from dataclasses import dataclass

log = logging.getLogger("meshboard.radio")


@dataclass
class Signal:
    """How a message arrived. SNR and RSSI are for the last radio that sent it to us, which may be a relay."""
    snr: float | None = None
    rssi: int | None = None
    hops: int | None = None      # relays it went through; None if unknown
    internet: bool = False       # came by MQTT at some point


@dataclass
class Node:
    node: str
    short: str
    long: str
    heard: float
    battery: int | None = None   # percent; above 100 means it has outside power
    voltage: float | None = None
    busy: float | None = None    # channel use it sees, percent
    snr: float | None = None
    hops: int | None = None
    internet: bool = False


# Weakest SNR each spreading factor can decode, and the factor each preset uses
SNR_FLOOR = {7: -7.5, 8: -10, 9: -12.5, 10: -15, 11: -17.5, 12: -20}
PRESETS = {"LONG_FAST": 11, "LONG_SLOW": 12, "VERY_LONG_SLOW": 12, "LONG_MODERATE": 11, "LONG_TURBO": 11,
           "MEDIUM_SLOW": 10, "MEDIUM_FAST": 9, "SHORT_SLOW": 8, "SHORT_FAST": 7, "SHORT_TURBO": 7}


@dataclass
class Message:
    node: str            # "!a1b2c3d4"
    text: str
    packet_id: int = 0
    short_name: str = ""
    key: str = ""        # sender's public key; empty if the DM was not encrypted to us
    signal: Signal | None = None


@dataclass
class Fix:
    lat: float
    lon: float
    heard: float         # when, in Unix time
    error: float = 0     # metres; radios can be set to share only a rough position


class MeshtasticRadio:
    """A real radio over USB or TCP. Reports only text DMs addressed to this node."""

    def __init__(self, serial_port="", tcp_host=""):
        self.serial_port, self.tcp_host = serial_port, tcp_host
        self.iface = self.on_message = self.on_sensor = self.on_position = None
        self.fixes, self.heard = {}, {}      # heard: node -> (when, Signal)
        self.connected_at = None
        self.results, self.results_lock = {}, threading.Lock()   # packet id -> (node, callback)
        self.lost, self.stopped = threading.Event(), threading.Event()

    def start(self, on_message):
        from pubsub import pub
        self.on_message = on_message
        pub.subscribe(self._any, "meshtastic.receive")          # every kind of packet
        pub.subscribe(self._received, "meshtastic.receive.text")
        pub.subscribe(self._position, "meshtastic.receive.position")
        pub.subscribe(self._telemetry, "meshtastic.receive.telemetry")
        pub.subscribe(self._routing, "meshtastic.receive.routing")
        pub.subscribe(self._connection_lost, "meshtastic.connection.lost")
        self._connect()
        threading.Thread(target=self._reconnect_loop, daemon=True, name="reconnect").start()

    def _connect(self):
        if self.tcp_host:
            from meshtastic.tcp_interface import TCPInterface
            iface = TCPInterface(self.tcp_host)
        else:
            from meshtastic.serial_interface import SerialInterface
            iface = SerialInterface(self.serial_port or None)
        if getattr(iface, "myInfo", None) is None:
            raise ConnectionError("No Meshtastic radio found. Check the cable or [radio] in config.toml")
        self.iface, self.connected_at = iface, time.time()
        log.info("connected to radio !%08x", iface.myInfo.my_node_num)

    def _connection_lost(self, interface):
        if interface is self.iface and not self.stopped.is_set():
            self.lost.set()

    def _reconnect_loop(self):
        while not self.stopped.is_set():
            if not self.lost.wait(1):
                continue
            log.warning("radio connection lost, reconnecting")
            old, self.iface, self.connected_at = self.iface, None, None
            try:
                if old:
                    old.close()
            except Exception:
                log.debug("closing old connection", exc_info=True)
            while not self.stopped.is_set():
                try:
                    self.lost.clear()
                    self._connect()
                    break
                except (Exception, SystemExit) as e:
                    log.warning("reconnect failed: %s", e)
                    self.stopped.wait(10)

    @staticmethod
    def _signal(packet):
        start = packet.get("hopStart")       # absent from old firmware. A hopLimit of 0 is left out of the packet
        hops = max(0, start - packet.get("hopLimit", 0)) if start else None
        # Zeros are left out too, so with an RSSI but no SNR, the SNR was 0.
        snr = packet.get("rxSnr", 0.0 if packet.get("rxRssi") else None)
        return Signal(snr, packet.get("rxRssi"), hops, bool(packet.get("viaMqtt")))

    def _any(self, packet, interface):
        try:
            if interface is self.iface and packet.get("from") and packet["from"] != interface.myInfo.my_node_num:
                self.heard[f"!{packet['from']:08x}"] = (time.time(), self._signal(packet))
        except Exception:
            log.exception("could not note a packet")

    def me(self):
        return f"!{self.iface.myInfo.my_node_num:08x}" if self.iface else ""

    def shared_position(self):
        """Our own position, only as exactly as the radio already broadcasts it. None if it doesn't.
        Anything finer would let a user work out where the server is from the distances it reports."""
        fix = self.position(self.me())
        try:
            bits = self.iface.localNode.channels[0].settings.module_settings.position_precision
        except (AttributeError, IndexError, TypeError):
            return None
        if not fix or not bits:
            return None
        if bits >= 32:
            return fix
        cell = 2 ** (32 - bits)
        lat, lon = ((int(v * 1e7) // cell * cell + cell // 2) / 1e7 for v in (fix.lat, fix.lon))
        return Fix(lat, lon, fix.heard, max(fix.error, 23905788 / 2 ** bits))

    def since(self):
        """When we last connected to our radio, or None if it isn't connected."""
        return self.connected_at

    def snr_floor(self):
        """The weakest SNR our radio's current settings can receive."""
        try:
            lora = self.iface.localNode.localConfig.lora
            factor = lora.spread_factor
            if lora.use_preset:
                factor = PRESETS[lora.DESCRIPTOR.fields_by_name["modem_preset"].enum_type
                                 .values_by_number[lora.modem_preset].name]
            return SNR_FLOOR[factor]
        except (AttributeError, KeyError):
            return SNR_FLOOR[11]

    def nodes(self):
        """Every other node our radio knows about, newest first."""
        iface = self.iface
        if iface is None:
            return []
        own, now, found = self.me(), time.time(), []
        for node, info in list((iface.nodes or {}).items()):
            when, sig = self.heard.get(node, (0, None))
            # Without a packet of our own to go by, use what the radio remembers.
            when = max(when, min(info.get("lastHeard") or 0, now))
            if node == own or not when:
                continue
            user, m = info.get("user", {}), info.get("deviceMetrics", {})
            sig = sig or Signal(info.get("snr"), None, info.get("hopsAway"), bool(info.get("viaMqtt")))
            level, volts = m.get("batteryLevel"), m.get("voltage")
            found.append(Node(node, user.get("shortName") or node[-4:], user.get("longName") or "", when,
                              level if level or volts else None, volts, m.get("channelUtilization"),
                              sig.snr, sig.hops, sig.internet))
        return sorted(found, key=lambda n: -n.heard)

    def _received(self, packet, interface):
        try:
            if interface is not self.iface or packet.get("to") != interface.myInfo.my_node_num:
                return
            node = f"!{packet['from']:08x}"
            info = (interface.nodes or {}).get(node, {}).get("user", {})
            key = packet.get("publicKey", "") if packet.get("pkiEncrypted") else ""
            if isinstance(key, bytes):
                key = key.hex()
            self.on_message(Message(node, packet["decoded"].get("text", ""), packet.get("id", 0),
                                    info.get("shortName", ""), key, self._signal(packet)))
        except Exception:
            log.exception("could not read a packet")

    def _telemetry(self, packet, interface):
        try:
            metrics = packet["decoded"].get("telemetry", {}).get("environmentMetrics")
            if metrics and self.on_sensor and interface is self.iface:
                node = f"!{packet['from']:08x}"
                name = (interface.nodes or {}).get(node, {}).get("user", {}).get("shortName", "")
                self.on_sensor(node, name, metrics)
        except Exception:
            log.exception("could not read a sensor packet")

    @staticmethod
    def _fix(position, heard):
        lat, lon = position.get("latitude"), position.get("longitude")
        if lat is None or lon is None or (lat == 0 and lon == 0):
            return None
        bits = position.get("precisionBits", 32) or 32
        return Fix(lat, lon, heard, 23905788 / 2 ** bits)

    def _position(self, packet, interface):
        try:
            if interface is self.iface and (fix := self._fix(packet["decoded"].get("position", {}), time.time())):
                node = f"!{packet['from']:08x}"
                self.fixes[node] = fix
                if self.on_position:
                    self.on_position(node, fix)
        except Exception:
            log.exception("could not read a position packet")

    def position(self, node):
        """The Fix this node last shared, or None. Before we hear one, uses what the radio remembers."""
        if node in self.fixes:
            return self.fixes[node]
        info = ((self.iface and self.iface.nodes) or {}).get(node, {})
        found = info.get("position", {})
        return self._fix(found, min(found.get("time") or info.get("lastHeard") or 0, time.time()))

    def request_position(self, node):
        """Ask a node where it is. Returns False if we can't ask."""
        iface = self.iface
        if iface is None or not node.startswith("!"):      # web-only users have no radio
            return False
        own = (iface.nodes or {}).get(f"!{iface.myInfo.my_node_num:08x}", {}).get("position", {})
        if own.get("latitude") is not None and not iface.localNode.localConfig.position.fixed_position:
            return False     # our radio would take the blank request as its own new position
        from meshtastic.protobuf import mesh_pb2, portnums_pb2
        try:
            iface.sendData(mesh_pb2.Position(), destinationId=node, wantResponse=True,
                           portNum=portnums_pb2.PortNum.POSITION_APP)
        except Exception as e:
            log.warning("could not ask %s for its position: %s", node, e)
            return False
        return True

    def _routing(self, packet, interface):
        """Delivery reports. The library's own callback fires once only, and a relay merely
        hearing our message uses it up, so reports are matched by packet id here instead."""
        decoded = packet.get("decoded", {})
        request = decoded.get("requestId")
        failed = decoded.get("routing", {}).get("errorReason", "NONE") != "NONE"
        with self.results_lock:
            node, on_result = self.results.get(request, (None, None))
            if node is None or not (failed or packet.get("from") == int(node[1:], 16)):
                return
            del self.results[request]
        on_result(not failed)

    def send(self, node, text, on_result):
        iface = self.iface
        if iface is None:
            raise ConnectionError("radio is not connected")
        from meshtastic.protobuf import portnums_pb2
        with self.results_lock:      # held so a report can't arrive before its id is stored
            packet = iface.sendData(text.encode("utf-8"), destinationId=node,
                                    portNum=portnums_pb2.PortNum.TEXT_MESSAGE_APP, wantAck=True)
            self.results[packet.id] = (node, on_result)
            while len(self.results) > 200:
                del self.results[next(iter(self.results))]

    def stop(self):
        self.stopped.set()
        if self.iface:
            self.iface.close()


class SimRadio:
    """A pretend radio for testing. `loss` is the chance that a message goes missing."""

    def __init__(self, show=None, loss=0.0):
        self.show, self.loss = show or (lambda node, text, lost: None), loss
        self.on_message = self.on_sensor = self.on_position = None
        self.ids, self.sent, self.positions = itertools.count(1), [], {}
        self.known, self.connected_at = {}, time.time()

    def start(self, on_message):
        self.on_message = on_message

    def receive(self, node, text, short_name="", key="simkey", packet_id=None, signal=None):
        signal = signal or Signal(6.25, -82, 0)
        self.known[node] = Node(node, short_name or node[-4:], "", time.time(), 88, 4.05, 6.0, signal.snr, signal.hops)
        self.on_message(Message(node, text, packet_id or next(self.ids), short_name, key, signal))

    def shared_position(self):
        return self.positions.get("!00000001")

    def since(self):
        return self.connected_at

    def snr_floor(self):
        return SNR_FLOOR[11]

    def nodes(self):
        return sorted(self.known.values(), key=lambda n: -n.heard)

    def send(self, node, text, on_result):
        lost = random.random() < self.loss
        if not lost:
            self.sent.append((node, text))
        self.show(node, text, lost)
        on_result(not lost)

    def position(self, node):
        return self.positions.get(node)

    def request_position(self, node):
        return False

    def move(self, node, lat, lon, error=0):
        self.positions[node] = Fix(lat, lon, time.time(), error)
        self.on_position(node, self.positions[node])

    def stop(self):
        pass
