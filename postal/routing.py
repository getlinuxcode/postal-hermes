"""Automatic model choice for Postal conversations.

When a conversation is on Auto, the app asks, before each message goes, how much model the message needs:
``light`` (a quick answer, a lookup, a summary), ``standard`` (everyday work: a widget, some code, a letter) or
``max`` (long, hard, many-step work). A cheap model of the user's choosing decides, through an auxiliary task of
its own. The app maps each level to a model and a reasoning effort, and asks the user before moving up to ``max``.

The agent can also say, while it works, that the task turned out harder than its model is good for
(``postal_suggest_model``). The app hears of it after the turn and offers the switch.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Optional

TIERS = ("light", "standard", "max")
MAX_TEXT = 4000
MAX_RECENT = 4
MAX_RECENT_CHARS = 600
SUGGESTION_TTL = 3600
MAX_SUGGESTIONS = 200

ROUTE_PROMPT = (
    "You route a user's message to the right size of AI model. The assistant behind it is an agent that can browse, "
    "run code and build small apps and widgets. Pick the smallest level that will do the job well:\n"
    "- light: greetings, thanks, small talk, a quick fact, a lookup or web search, a summary, a translation, "
    "a short rewrite, a simple question.\n"
    "- standard: everyday work that must be right: writing code or a widget, a card or an artefact, a plan, a careful "
    "letter, an analysis of a document, a multi-step errand.\n"
    "- max: long or hard work: an architecture, a big refactor, hard debugging, research across many sources with "
    "a report, a task with many steps where mistakes are costly, deep reasoning.\n"
    "Also say whether the message starts a new topic or goes on with the recent exchange. "
    "Answer with JSON only: {\"tier\": \"light|standard|max\", \"topic\": \"new|same\", "
    "\"reason\": \"<at most 8 words, in the user's language>\"}"
)

SUGGEST_TOOL = "postal_suggest_model"
SUGGEST_SCHEMA = {
    "name": SUGGEST_TOOL,
    "description": (
        "Postal only. Tell the user's app that the task in hand needs a more capable model than the one you run on: "
        "it turned out long, hard or costly to get wrong (architecture, hard debugging, deep research). The app asks "
        "the user whether to switch for what follows; keep working meanwhile. Use it at most once per task, never for "
        "easy work, and do not mention it in your answer."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "tier": {"type": "string", "enum": ["standard", "max"],
                     "description": "standard for everyday work, max for the hardest."},
            "reason": {"type": "string", "description": "Why, in a few words, in the user's language."},
        },
        "required": ["tier", "reason"],
    },
}


def _clip(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def messages(text: str, recent: Any = None, current: Optional[str] = None) -> list:
    """What the routing model reads: the rules, then the recent exchange and the new message."""
    lines = []
    if isinstance(recent, list):
        for line in recent[-MAX_RECENT:]:
            if isinstance(line, str) and line.strip():
                lines.append(_clip(line, MAX_RECENT_CHARS))
    parts = []
    if lines:
        parts.append("Recent exchange:\n" + "\n".join(lines))
    if current in TIERS:
        parts.append(f"Level in use so far: {current}")
    parts.append("New message:\n" + str(text)[:MAX_TEXT])
    return [{"role": "system", "content": ROUTE_PROMPT}, {"role": "user", "content": "\n\n".join(parts)}]


def parse(reply: Any) -> Optional[dict]:
    """The routing model's answer, read leniently: JSON first, else the first level named."""
    text = str(getattr(reply, "text", reply) or "").strip()
    if not text:
        return None
    found = None
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            found = json.loads(text[start:end + 1])
        except ValueError:
            found = None
    if isinstance(found, dict) and str(found.get("tier", "")).lower() in TIERS:
        topic = str(found.get("topic", "")).lower()
        return {"tier": str(found["tier"]).lower(), "topic": "same" if topic == "same" else "new",
                "reason": _clip(found.get("reason"), 80)}
    match = re.search(r"\b(light|standard|max)\b", text, re.IGNORECASE)
    if match is None:
        return None
    return {"tier": match.group(1).lower(), "topic": "same" if re.search(r"\bsame\b", text, re.I) else "new", "reason": ""}


class Suggestions:
    """What the agent suggested, by conversation, until the app takes it. Kept in memory: a suggestion only
    matters right after the turn that made it."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._items: dict = {}

    def put(self, session_id: str, tier: Any, reason: Any) -> None:
        if not session_id or tier not in ("standard", "max"):
            raise ValueError("tier")
        self._items[str(session_id)] = {"tier": tier, "reason": _clip(reason, 120), "at": self._clock()}
        if len(self._items) > MAX_SUGGESTIONS:
            for old in sorted(self._items, key=lambda k: self._items[k]["at"])[: len(self._items) - MAX_SUGGESTIONS]:
                self._items.pop(old, None)

    def take(self, session_id: str) -> Optional[dict]:
        item = self._items.pop(str(session_id), None)
        if item is None or self._clock() - item["at"] > SUGGESTION_TTL:
            return None
        return {"tier": item["tier"], "reason": item["reason"]}
