"""What Hermes remembers, shown and corrected in Postal.

Hermes keeps two memory files: USER.md (who the user is) and MEMORY.md (its own notes), each a list of
entries. Postal reads them and lets the user correct or remove an entry, or add one, through Hermes's own
memory store, so its limits, locks and safety scan apply exactly as when the agent writes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

TARGETS = ("user", "memory")
_DELIMITER = "\n§\n"
_MAX_TEXT = 2000


def _hermes_store() -> Any:
    from tools.memory_tool import load_on_disk_store

    return load_on_disk_store()


def _memory_dir() -> Path:
    try:
        from hermes_constants import get_hermes_home
    except Exception:  # pragma: no cover - older layouts
        from hermes_cli.config import get_hermes_home
    return Path(get_hermes_home()) / "memories"


class MemoryView:
    def __init__(self, store_factory: Optional[Callable[[], Any]] = None, memory_dir: Optional[Callable[[], Path]] = None) -> None:
        self._store_factory = store_factory or _hermes_store
        self._memory_dir = memory_dir or _memory_dir

    def get(self) -> dict:
        try:
            store = self._store_factory()
        except Exception:
            return self._read_files()
        return self._describe(store)

    def edit(self, params: dict) -> dict:
        target = params.get("target")
        if target not in TARGETS:
            return {"ok": False, "error": "invalid_params", "field": "target"}
        entry, text = params.get("entry"), params.get("text")
        if entry is not None and (not isinstance(entry, str) or not entry.strip()):
            return {"ok": False, "error": "invalid_params", "field": "entry"}
        if text is not None and (not isinstance(text, str) or not text.strip() or len(text) > _MAX_TEXT):
            return {"ok": False, "error": "invalid_params", "field": "text"}
        if entry is None and text is None:
            return {"ok": False, "error": "invalid_params", "field": "text"}
        try:
            store = self._store_factory()
        except Exception:
            return {"ok": False, "error": "unavailable", "message": "This Hermes cannot change its memory from here."}
        if entry is None:
            result = store.add(target, text)
        elif text is None:
            result = store.remove(target, entry, matched_entry=entry)
        else:
            result = store.replace(target, entry, text, matched_entry=entry)
        if not result.get("success"):
            return {"ok": False, "error": "refused", "message": str(result.get("error") or "Hermes refused the change.")}
        # The store's own lists are the truth after the write.
        return {"ok": True, **self._describe(store)}

    @staticmethod
    def _describe(store: Any) -> dict:
        return {
            "user": list(getattr(store, "user_entries", [])),
            "memory": list(getattr(store, "memory_entries", [])),
            "user_limit": int(getattr(store, "user_char_limit", 1375)),
            "memory_limit": int(getattr(store, "memory_char_limit", 2200)),
            "editable": True,
        }

    def _read_files(self) -> dict:
        """A Hermes without a memory store Postal can use: the files as they are, read only."""
        def entries(name: str) -> list:
            try:
                text = (self._memory_dir() / name).read_text(encoding="utf-8")
            except Exception:
                return []
            return [part.strip() for part in text.split(_DELIMITER) if part.strip()]

        return {"user": entries("USER.md"), "memory": entries("MEMORY.md"), "user_limit": 1375,
                "memory_limit": 2200, "editable": False}
