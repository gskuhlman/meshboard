"""Find: real web searches, summarized by a local Ollama model."""
import logging
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from .. import web
from ..text import clip
from .boards import number

log = logging.getLogger("meshboard.search")
HELP = ("WEB SEARCH\nF question = search and summarize\nF R 1 = more on source 1\n"
        "Your question goes to internet search engines.")


def handle(srv, user, s, args):
    if not srv.cfg["search"]["enabled"]:
        return "Web search is turned off"
    if not args:
        return HELP
    verb, _, rest = args.partition(" ")
    if verb.upper() == "R" and (n := number(rest.strip())[0]) is not None:
        if not 1 <= n <= len(s.results):
            return "No such source. F question = search"
        r = s.results[n - 1]
        return f"{clip(r['title'], 80)}\n{clip(r['body'], 300)}\n{clip(r['url'], 180)}"
    return srv.search.submit(user["node"], args)


class Searcher:
    """Runs searches one at a time in the background, so other commands stay quick."""

    def __init__(self, srv):
        self.srv = srv
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="search")
        self.lock = threading.Lock()
        self.active, self.history = set(), {}

    def busy(self):
        with self.lock:
            return bool(self.active)

    def stop(self):
        self.pool.shutdown(wait=False, cancel_futures=True)

    def warm_up(self):
        """Load the model now, so the first search isn't slow."""
        if self.srv.cfg["search"]["enabled"] and self.srv.cfg["ollama"]["enabled"]:
            threading.Thread(target=self._warm_up, daemon=True).start()

    def _warm_up(self):
        try:
            web.ollama(self.srv.cfg["ollama"], [{"role": "user", "content": "Say ok"}])
            log.info("Ollama model %s is ready", self.srv.cfg["ollama"]["model"])
        except Exception as e:
            log.warning("Ollama isn't available, searches will show raw results: %s", e)

    def submit(self, node, query):
        """Returns a refusal, or None when the search has been queued."""
        with self.lock:
            if node in self.active:
                return "Still working on your last search"
            if len(self.active) >= 5:
                return "Search is busy. Try again in a minute."
            past, now = self.history.setdefault(node, deque()), time.monotonic()
            while past and now - past[0] > 3600:
                past.popleft()
            limit = self.srv.cfg["limits"]["searches_per_hour"]
            if len(past) >= limit:
                return f"Limit is {limit} searches an hour. Try again later."
            past.append(now)
            self.active.add(node)
        timer = self.srv.say_later(self.srv.cfg["search"]["slow_notice_seconds"], node, "Still searching...")
        self.srv.background(self.pool, self._run, node, query, timer)
        return None

    def _run(self, node, query, timer):
        try:
            answer, results = self.answer(query)
            with self.srv.session_lock:
                self.srv.session(node).results = results
            if re.search(r"\bweather\b", query, re.I) and self.srv.cfg["weather"]["enabled"]:
                answer += "\nFor weather, try W Denver CO"
        except Exception:
            log.exception("search failed")
            answer = "Search failed. The server may have lost its internet."
        try:
            timer.cancel()
            self.srv.reply(node, answer)
        finally:
            with self.lock:
                self.active.discard(node)

    def answer(self, query):
        cfg = self.srv.cfg
        results = web.search(query, cfg["search"]["results"], cfg["search"]["engines"], cfg["search"]["region"])
        if not results:
            return "Nothing found. Try other words.", []
        if cfg["ollama"]["enabled"]:
            try:
                web.read_pages(results, query, cfg["search"]["read_pages"])
                if summary := web.summarize(cfg["ollama"], query, results):
                    sources = " ".join(f"{i} {web.domain(r['url'])}" for i, r in enumerate(results[:3], 1))
                    return f"{summary}\nFrom: {sources}\nF R 1 = source 1", results
            except Exception as e:
                log.warning("no summary, sending raw results: %s", e)
        lines = [f"{i} {web.domain(r['url'])}: {clip(r['body'] or r['title'], 110)}"
                 for i, r in enumerate(results[:4], 1)]
        return "\n".join(lines + ["F R 1 = source 1"]), results
