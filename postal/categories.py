"""The categories conversations are filed in: few, reused, and the user's word over the agent's.

The agent files a conversation when it starts, choosing among the categories that exist before it makes
one; the user can move a conversation in the app, and the agent then leaves it where they put it.
"""

from __future__ import annotations

import re
import time
import unicodedata
import uuid
from typing import Any, Callable, Optional

from .devices import Store

_STATE_KEY = "categories"
MAX_CATEGORIES = 24
MAX_NAME = 32
MAX_ASSIGNMENTS = 2000
_SYMBOL = re.compile(r"[a-z0-9]+(\.[a-z0-9]+)*")
COLORS = ("blue", "green", "orange", "red", "purple", "pink", "yellow", "teal", "indigo", "gray", "mint", "brown")


class Categories:
    def __init__(self, store: Store, *, clock: Callable[[], float] = time.time) -> None:
        self._store = store
        self._clock = clock

    def _state(self) -> dict:
        value = self._store.get(_STATE_KEY, {})
        value = value if isinstance(value, dict) else {}
        value.setdefault("list", [])
        value.setdefault("of", {})
        return value

    def _save(self, state: dict) -> None:
        self._store.set(_STATE_KEY, state)

    def snapshot(self) -> dict:
        state = self._state()
        counts: dict[str, int] = {}
        for entry in state["of"].values():
            counts[entry["id"]] = counts.get(entry["id"], 0) + 1
        return {"categories": [{"color": "blue", **category, "count": counts.get(category["id"], 0)} for category in state["list"]],
                "assignments": {sid: entry["id"] for sid, entry in state["of"].items()}}

    def find(self, name: str) -> Optional[dict]:
        key = _key(name)
        return next((category for category in self._state()["list"] if _key(category["name"]) == key), None)

    def create(self, name: Any, symbol: Any = None, color: Any = None) -> dict:
        name = " ".join(str(name).split())[:MAX_NAME] if isinstance(name, str) else ""
        if not name:
            raise ValueError("name")
        if existing := self.find(name):
            return existing
        state = self._state()
        if len(state["list"]) >= MAX_CATEGORIES:
            raise ValueError("too_many: use one of the categories that exist")
        used = {c.get("color") for c in state["list"]}
        category = {"id": uuid.uuid4().hex[:8], "name": name,
                    "symbol": symbol if isinstance(symbol, str) and _SYMBOL.fullmatch(symbol) else "folder",
                    # A color of its own unless one is asked for.
                    "color": color if color in COLORS else next((c for c in COLORS if c not in used), "blue")}
        state["list"].append(category)
        self._save(state)
        return category

    def assign(self, session_id: Any, category: Any, *, by_user: bool, symbol: Any = None, color: Any = None) -> dict:
        """Files a conversation. The agent cannot move one the user filed, nor one it filed before, unless the user
        asked it to (``by_user``)."""
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id")
        state = self._state()
        current = state["of"].get(session_id)
        if current is not None and not by_user:
            name = next((c["name"] for c in state["list"] if c["id"] == current["id"]), "")
            return {"ok": False, "kept": name, "error": f"already in '{name}'; move it only if the user asks"}
        if category is None or category == "":
            state["of"].pop(session_id, None)
            self._save(state)
            return {"ok": True, "category": None}
        chosen = next((c for c in state["list"] if c["id"] == category), None) or self.create(category, symbol, color)
        state = self._state()
        state["of"][session_id] = {"id": chosen["id"], "by": "user" if by_user else "agent", "at": int(self._clock())}
        if len(state["of"]) > MAX_ASSIGNMENTS:
            oldest = sorted(state["of"], key=lambda sid: state["of"][sid]["at"])[: len(state["of"]) - MAX_ASSIGNMENTS]
            for sid in oldest:
                state["of"].pop(sid)
        self._save(state)
        return {"ok": True, "category": chosen}

    def edit(self, category_id: Any, *, name: Any = None, symbol: Any = None, color: Any = None) -> dict:
        state = self._state()
        category = next((c for c in state["list"] if c["id"] == category_id), None)
        if category is None:
            raise ValueError("category_id")
        if name is not None:
            name = " ".join(str(name).split())[:MAX_NAME] if isinstance(name, str) else ""
            if not name:
                raise ValueError("name")
            category["name"] = name
        if symbol is not None:
            if not (isinstance(symbol, str) and _SYMBOL.fullmatch(symbol)):
                raise ValueError("symbol")
            category["symbol"] = symbol
        if color is not None:
            if color not in COLORS:
                raise ValueError("color")
            category["color"] = color
        self._save(state)
        return category

    def rename(self, category_id: Any, name: Any) -> dict:
        return self.edit(category_id, name=name)

    def remove(self, category_id: Any) -> bool:
        state = self._state()
        before = len(state["list"])
        state["list"] = [c for c in state["list"] if c["id"] != category_id]
        state["of"] = {sid: entry for sid, entry in state["of"].items() if entry["id"] != category_id}
        self._save(state)
        return len(state["list"]) != before

    def of(self, session_id: str) -> Optional[str]:
        entry = self._state()["of"].get(session_id)
        if entry is None:
            return None
        return next((c["name"] for c in self._state()["list"] if c["id"] == entry["id"]), None)

    def prompt(self, session_id: str = "") -> str:
        """What the agent is told when a conversation starts."""
        names = [c["name"] for c in self._state()["list"]]
        current = self.of(session_id) if session_id else None
        if current:
            return (f"This conversation is filed in the category '{current}'. Move it with `postal_category` only if the "
                    "user asks.")
        listed = ", ".join(f"'{name}'" for name in names) if names else "none yet"
        return ("Once you know what this conversation is about, file it with `postal_category` (action `file`), "
                f"without mentioning it. Categories that exist: {listed}. Use one of them whenever it fits, even "
                "loosely (a conversation about badminton goes in 'Sport' if there is one); make a new, short, general "
                "one only when none fits, with an SF Symbol and a color that suit it.")


def _key(name: str) -> str:
    folded = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "", folded)
