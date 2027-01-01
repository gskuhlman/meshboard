"""Fitting text into LoRa messages."""
import math
import time

_ASCII = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-",
                        "\u2014": "-", "\u2011": "-", "\u2026": "...", "\u2022": "-", "\u00a0": " ", "\u202f": " "})


def size(text):
    return len(text.encode("utf-8"))


def slim(text):
    """Swap fancy punctuation (3 bytes each) for plain characters (1 byte)."""
    return text.translate(_ASCII)


def clip(text, limit):
    """Shorten to one line of at most `limit` bytes."""
    text = " ".join(text.split())
    if size(text) <= limit:
        return text
    return text.encode("utf-8")[:max(0, limit - 2)].decode("utf-8", "ignore").rstrip() + ".."


def paginate(text, limit=200):
    """Split into messages of at most `limit` bytes, marking each one that has more after it."""
    text = slim(text).strip()
    if size(text) <= limit:
        return [text]
    room, chunks = limit - 21, []          # 21 bytes: "\n[send + for 99 more]" at most
    while size(text) > room:
        head = text.encode("utf-8")[:room].decode("utf-8", "ignore")
        cut = max(head.rfind("\n"), head.rfind(" "))
        if cut < len(head) // 2:
            cut = len(head)
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        chunks.append(text)
    last = len(chunks) - 1
    return [c if i == last else f"{c}\n[send + for {last - i} more]" for i, c in enumerate(chunks)]


def ago(then, now=None):
    s = max(0, int((now or time.time()) - then))
    if s < 60:
        return "now"
    for unit, length in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= length:
            return f"{s // length}{unit}"


def airtime(text, sf=11, bw=250_000):
    """Estimated seconds on air for one hop (LongFast by default, encrypted DM)."""
    symbol = 2 ** sf / bw
    payload = size(text) + 16 + 6 + 12     # header, protobuf wrapper, encryption
    blocks = math.ceil((8 * payload - 4 * sf + 44) / (4 * sf))
    return (16 + 4.25 + 8 + max(blocks, 0) * 5) * symbol
