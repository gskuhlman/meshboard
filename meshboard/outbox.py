import heapq
import itertools
import logging
import threading
import time

log = logging.getLogger("meshboard.outbox")


class Outbox:
    """Sends one message at a time with a gap between them, and retries the ones that fail."""

    def __init__(self, radio, gap, ack_timeout, retries):
        self.radio, self.gap, self.ack_timeout, self.retries = radio, gap, ack_timeout, retries
        self.cond = threading.Condition()
        self.queue, self.waiting = [], {}
        self.ids = itertools.count()
        self.sending = self.stopped = False
        self.sent = self.failed = 0
        self.thread = threading.Thread(target=self._loop, daemon=True, name="outbox")

    def start(self):
        self.thread.start()

    def stop(self):
        with self.cond:
            self.stopped = True
            self.cond.notify_all()

    def put(self, node, text, tries=0, delay=0):
        with self.cond:
            heapq.heappush(self.queue, (time.monotonic() + delay, next(self.ids), node, text, tries))
            self.cond.notify_all()

    def idle(self):
        with self.cond:
            return not (self.queue or self.waiting or self.sending)

    def _result(self, token, ok):
        with self.cond:
            item = self.waiting.pop(token, None)
            self.cond.notify_all()
        if not item:
            return
        _, node, text, tries = item
        if ok:
            return
        if tries < self.retries:
            log.info("no delivery to %s, retrying", node)
            self.put(node, text, tries + 1, delay=self.gap * 2)
        else:
            self.failed += 1
            log.warning("gave up sending to %s", node)

    def _loop(self):
        while True:
            with self.cond:
                if self.stopped:
                    return
                now = time.monotonic()
                expired = [t for t, item in self.waiting.items() if item[0] <= now]
                item = None
                if not expired:
                    if self.queue and self.queue[0][0] <= now:
                        item = heapq.heappop(self.queue)
                        self.sending = True
                    else:
                        times = [i[0] for i in self.waiting.values()] + [q[0] for q in self.queue[:1]]
                        self.cond.wait(max(0.01, min(times) - now) if times else None)
                        continue
            for token in expired:
                self._result(token, False)
            if item is None:
                continue
            _, token, node, text, tries = item
            with self.cond:
                self.waiting[token] = (time.monotonic() + self.ack_timeout, node, text, tries)
            try:
                self.radio.send(node, text, lambda ok, t=token: self._result(t, ok))
                self.sent += 1
            except Exception:
                log.exception("radio send failed")
                self._result(token, False)
            time.sleep(self.gap)
            with self.cond:
                self.sending = False
