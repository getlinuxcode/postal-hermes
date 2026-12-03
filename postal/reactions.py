"""Reactions in Postal conversations: the user's on the agent's answers, the agent's on the user's messages.

A message is named by a key both sides compute from its text (see ``key``), so the app and the plugin agree
on it without sharing ids. The agent reacts through a cheap model of the user's choosing: an auxiliary task
of its own, set in Hermes like the others.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Optional

EMOJIS = ("👍", "❤️", "😂", "😮", "😢", "👎", "🔥", "🎉", "🙏", "👀")
MAX_PER_SESSION = 200
MAX_SESSIONS = 100
_STATE_KEY = "reactions"

REACT_PROMPT = (
    "You are Hermes, the user's assistant, glancing at the message they just sent you in a chat app. "
    "Like a friend in a messaging app, you may react to it with one emoji, but only when it is natural: "
    "thanks, good news, a joke, something touching, an achievement, a sad event. Most messages, such as plain "
    "questions and requests, get no reaction. Answer with exactly one of " + " ".join(EMOJIS) + " or NONE, nothing else."
)


def key(text: str) -> str:
    """The name of a message: FNV-1a (64 bits) of its trimmed text in UTF-8, in hex. The app computes the same."""
    value = 0xCBF29CE484222325
    for byte in str(text or "").strip().encode("utf-8"):
        value ^= byte
        value = (value * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return f"{value:016x}"


def pick(reply: str) -> Optional[str]:
    """The emoji a model answered with, or ``None``."""
    text = str(reply or "").strip()
    if not text or text.upper().startswith("NONE"):
        return None
    for emoji in EMOJIS:
        if text.startswith(emoji) or text.startswith(emoji.replace("️", "")):
            return emoji
    return None


class Reactions:
    def __init__(self, store: Any, *, clock: Callable[[], float] = time.time) -> None:
        self._store = store
        self._clock = clock

    def _state(self) -> dict:
        value = self._store.get(_STATE_KEY, {})
        return value if isinstance(value, dict) else {}

    def _save(self, state: dict) -> None:
        if len(state) > MAX_SESSIONS:
            newest = sorted(state, key=lambda sid: max((r.get("at", 0) for r in state[sid].values()), default=0))
            for sid in newest[: len(state) - MAX_SESSIONS]:
                state.pop(sid, None)
        self._store.set(_STATE_KEY, state)

    def get(self, session_id: str) -> dict:
        return {k: {"emoji": r["emoji"], "by": r["by"]} for k, r in self._state().get(str(session_id), {}).items()}

    def set(self, session_id: str, message_key: str, emoji: Optional[str], *, by: str, excerpt: str = "") -> None:
        if not session_id or not message_key or len(message_key) > 64:
            raise ValueError("key")
        if emoji is not None and emoji not in EMOJIS:
            raise ValueError("emoji")
        state = self._state()
        session = state.setdefault(str(session_id), {})
        if emoji is None:
            session.pop(message_key, None)
        else:
            session[message_key] = {"emoji": emoji, "by": by, "at": int(self._clock()),
                                    "excerpt": " ".join(str(excerpt or "").split())[:120], "told": by != "user"}
            if len(session) > MAX_PER_SESSION:
                for old in sorted(session, key=lambda k: session[k].get("at", 0))[: len(session) - MAX_PER_SESSION]:
                    session.pop(old, None)
        if not session:
            state.pop(str(session_id), None)
        self._save(state)

    def feedback(self, session_id: str) -> str:
        """What the user reacted to since the agent last heard, said once."""
        state = self._state()
        session = state.get(str(session_id), {})
        fresh = [r for r in session.values() if r.get("by") == "user" and not r.get("told")]
        if not fresh:
            return ""
        for reaction in fresh:
            reaction["told"] = True
        self._save(state)
        said = "; ".join(f"{r['emoji']} to your answer beginning “{r.get('excerpt', '')}”" for r in fresh[-3:])
        return f"In Postal, the user reacted {said}. Take it as feedback; do not mention it unless it helps."
