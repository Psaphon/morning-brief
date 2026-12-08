"""HTTP-level Ollama stub for tests.

Serves canned responses on a local port and records every request, so the real
summarizer code (URL, payload, response parsing) runs unmodified.
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

BRIEFING_MARKER = "write a structured daily intelligence briefing"
EXTRACTION_MARKER = "extract the facts from the following news article"
FILING_MARKER = "extract the reported figures from the following earnings release"
STORY_CONFIRM_MARKER = "decide whether a news article is part of an ongoing story"
STORY_GROUP_MARKER = "check whether news articles belong to one developing story"
CANNED_SUMMARY = "A canned two-sentence summary. It exists only for tests."
CANNED_DETAIL = "A canned detail sentence."
MALFORMED_REPLY = '{"what_happened": "cut off mid-'


UNGROUNDED_SENTENCE = "It cost $987 million."


def canned_extraction(
    title: str = "", *, is_roundup: bool = False, ungrounded: bool = False
) -> dict[str, Any]:
    """A valid extraction; ``what_happened`` carries the title so each article is distinct.

    ``ungrounded`` appends a sentence whose figure is in no article text.
    """
    what = f"Canned fact about {title}." if title else CANNED_SUMMARY
    if ungrounded:
        what = f"{what} {UNGROUNDED_SENTENCE}"
    details = (
        [f"Canned detail about {title}.", f"Canned follow-up about {title}."]
        if title
        else [CANNED_DETAIL]
    )
    return {
        "what_happened": what,
        "details": details,
        "entities": ["Example Corp"],
        "numbers": ["$1.5 million"],
        "event_date": None,
        "status": "happened",
        "is_roundup": is_roundup,
    }


CANNED_BRIEFING = {
    "segments": [
        {"topic": "Lead", "text": "Canned lead segment.", "source_article_ids": [1]},
        {"topic": "Ahead", "text": "Canned look-ahead segment.", "source_article_ids": [2]},
    ]
}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:  # silence default stderr logging
        pass

    def _send(self, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self.server.requests.append({"method": "GET", "path": self.path, "body": None})  # type: ignore[attr-defined]
        if self.path == "/api/tags":
            self._send({"models": [{"name": self.server.model}]})  # type: ignore[attr-defined]
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        self.server.requests.append({"method": "POST", "path": self.path, "body": body})  # type: ignore[attr-defined]
        if self.path != "/api/generate":
            self.send_error(404)
            return
        section = re.match(r"Section: (.*)", body.get("prompt", ""))
        if section:  # a bakeoff section request: plain text, keyed by section
            text = self.server.section_replies.get(section.group(1), CANNED_SUMMARY)  # type: ignore[attr-defined]
        elif STORY_GROUP_MARKER in body.get("prompt", ""):
            text = json.dumps(self.server.story_group)  # type: ignore[attr-defined]
        elif STORY_CONFIRM_MARKER in body.get("prompt", ""):
            text = self.server.story_confirm_reply(body["prompt"])  # type: ignore[attr-defined]
        elif FILING_MARKER in body.get("prompt", ""):
            text = self.server.filing_reply_text(body["prompt"])  # type: ignore[attr-defined]
        elif BRIEFING_MARKER in body.get("prompt", ""):
            text = json.dumps(self.server.briefing or CANNED_BRIEFING)  # type: ignore[attr-defined]
        elif EXTRACTION_MARKER in body.get("prompt", ""):
            text = self.server.extraction_reply(body["prompt"])  # type: ignore[attr-defined]
        else:
            text = CANNED_SUMMARY
        self._send({"model": body.get("model"), "response": text, "done": True})


class _Server(ThreadingHTTPServer):
    """Server state: request log plus knobs for malformed and roundup extraction replies."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.requests: list[dict[str, Any]] = []
        self.model = ""
        self.malformed_titles: set[str] = set()
        self.roundup_titles: set[str] = set()
        self.ungrounded_titles: set[str] = set()
        self.briefing: dict[str, Any] | None = None
        self.section_replies: dict[str, str] = {}
        self.malformed_remaining = 0
        # Added to every extraction reply as ``ticker_sentiment``, verbatim (so tests can
        # send junk): a value, or ``callable(title) -> value``. None leaves the reply alone.
        self.ticker_sentiment: Any = None
        # Filing-facts replies: a dict/str, or a callable(prompt) -> dict/str.
        self.filing_reply: Any = {}
        # Story confirm replies: a bool, or callable(prompt) -> bool or raw str.
        self.story_confirm: Any = True
        # New-story check reply.
        self.story_group: Any = {"same_event": True, "more_coming": True}
        # Merged into every extraction reply: callable(title) -> dict (or None).
        self.extraction_extra: Any = None
        self._lock = threading.Lock()

    def filing_reply_text(self, prompt: str) -> str:
        reply = self.filing_reply(prompt) if callable(self.filing_reply) else self.filing_reply
        return reply if isinstance(reply, str) else json.dumps(reply)

    def story_confirm_reply(self, prompt: str) -> str:
        answer = self.story_confirm(prompt) if callable(self.story_confirm) else self.story_confirm
        return answer if isinstance(answer, str) else json.dumps({"same_story": bool(answer)})

    def extraction_reply(self, prompt: str) -> str:
        match = re.search(r"^Article title: (.*)$", prompt, re.MULTILINE)
        title = match.group(1) if match else ""
        with self._lock:
            if self.malformed_remaining > 0:
                self.malformed_remaining -= 1
                return MALFORMED_REPLY
        if title in self.malformed_titles:
            return MALFORMED_REPLY
        reply = canned_extraction(
            title,
            is_roundup=title in self.roundup_titles,
            ungrounded=title in self.ungrounded_titles,
        )
        if self.extraction_extra is not None:
            reply.update(self.extraction_extra(title) or {})
        if self.ticker_sentiment is not None:
            sentiment = self.ticker_sentiment
            reply["ticker_sentiment"] = sentiment(title) if callable(sentiment) else sentiment
        return json.dumps(reply)


class StubOllama:
    """Context manager running the stub on an ephemeral localhost port.

    Article extraction calls get a valid canned extraction. To exercise failures:
    ``malformed_titles`` makes every call for those article titles return truncated
    JSON, ``malformed_next(n)`` does so for the next *n* extraction calls, and
    ``roundup_titles`` flags those articles ``is_roundup``, and ``ungrounded_titles``
    appends a sentence with a figure absent from the article. ``briefing`` replaces the
    canned briefing reply.
    """

    def __init__(
        self,
        model: str = "gemma4:e4b",
        *,
        malformed_titles: set[str] | None = None,
        roundup_titles: set[str] | None = None,
        ungrounded_titles: set[str] | None = None,
        briefing: dict[str, Any] | None = None,
    ) -> None:
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.model = model
        self._server.malformed_titles = set(malformed_titles or ())
        self._server.roundup_titles = set(roundup_titles or ())
        self._server.ungrounded_titles = set(ungrounded_titles or ())
        self._server.briefing = briefing
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def section_reply(self, section: str, text: str) -> None:
        """Plain-text reply for a bakeoff request whose prompt starts ``Section: <section>``."""
        self._server.section_replies[section] = text

    def set_filing_reply(self, reply: Any) -> None:
        """Reply for filing-facts calls: a dict, a raw string, or ``callable(prompt)``."""
        self._server.filing_reply = reply

    def set_ticker_sentiment(self, value: Any) -> None:
        """Add ``ticker_sentiment`` to every extraction reply: a value or ``callable(title)``."""
        self._server.ticker_sentiment = value

    def set_story_group(self, reply: Any) -> None:
        """Answer new-story checks with *reply* (sent as JSON)."""
        self._server.story_group = reply

    def set_story_confirm(self, answer: Any) -> None:
        """Answer story-confirm calls: a bool, or ``callable(prompt)`` -> bool or raw str."""
        self._server.story_confirm = answer

    def set_extraction_extra(self, fields: Any) -> None:
        """Merge ``fields(title)`` (a dict or None) into every extraction reply."""
        self._server.extraction_extra = fields

    def malformed_next(self, n: int) -> None:
        """Return malformed JSON for the next *n* extraction calls."""
        with self._server._lock:
            self._server.malformed_remaining = n

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    @property
    def requests(self) -> list[dict[str, Any]]:
        return list(self._server.requests)  # type: ignore[attr-defined]

    @property
    def generate_calls(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["method"] == "POST" and r["path"] == "/api/generate"]

    def __enter__(self) -> StubOllama:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
