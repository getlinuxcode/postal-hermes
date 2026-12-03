"""Alerts raised by the scripts that keep cards current, delivered without a model in the loop.

A card's script already writes the card to a JSON file in ``~/postal``. It can add ``"alerts"``: things that just
happened (a goal) or crossed a line (memory at 90 %). Each alert has a stable ``id`` and goes either to the user
as a notification, or to Hermes, who looks into it and tells the user only if it is worth it. The plugin reads
the files itself, a few seconds apart, so nothing depends on the app being open and no model is asked for the
checks themselves.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

FOLDER = "postal"
MAX_BYTES = 512 * 1024
MAX_ALERTS = 20
MAX_TEXT = 300
_REMEMBERED = 100
# An alert dated this long ago or more was missed while the gateway was down: too late to matter.
FRESH_SECONDS = 15 * 60
_STATE_KEY = "card_alerts"
TARGETS = ("me", "hermes", "both")


@dataclass(frozen=True)
class Alert:
    card_id: str
    card_title: str
    alert_id: str
    title: str
    body: str
    to: str
    file: str
    # When the script says it happened, if it says.
    at: Optional[float] = None

    @property
    def for_user(self) -> bool:
        return self.to in ("me", "both")

    @property
    def for_hermes(self) -> bool:
        return self.to in ("hermes", "both")


def _text(value: Any, limit: int = MAX_TEXT) -> str:
    return " ".join(str(value or "").split())[:limit]


def _when(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value) / 1000 if value > 100_000_000_000 else float(value)
    if isinstance(value, str) and value.strip():
        from datetime import datetime
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def read_alerts(card: Any, file: str) -> list[Alert]:
    """The alerts a card's JSON carries, cleaned up. Anything malformed is left out."""
    if not isinstance(card, dict):
        return []
    raw = card.get("alerts")
    if not isinstance(raw, list):
        return []
    card_title = _text(card.get("title"), 80) or Path(file).stem
    card_id = _text(card.get("id"), 80) or card_title
    alerts = []
    for item in raw[:MAX_ALERTS]:
        if not isinstance(item, dict):
            continue
        alert_id, body = _text(item.get("id"), 120), _text(item.get("body") or item.get("text"))
        to = str(item.get("to") or "me").strip().lower()
        if not alert_id or not body or to not in TARGETS:
            continue
        alerts.append(Alert(card_id=card_id, card_title=card_title, alert_id=alert_id,
                            title=_text(item.get("title"), 80) or card_title, body=body, to=to, file=file,
                            at=_when(item.get("at"))))
    return alerts


class CardAlerts:
    """Finds the alerts that are new since the last look, once each, across restarts."""

    def __init__(self, store: Any, folder: Callable[[], Path], *, clock: Callable[[], float] = time.time) -> None:
        self._store = store
        self._folder = folder
        self._clock = clock

    def _seen(self) -> dict:
        value = self._store.get(_STATE_KEY, {})
        return value if isinstance(value, dict) else {}

    def files(self) -> Iterable[Path]:
        folder = self._folder()
        if not folder.is_dir():
            return []
        return sorted(path for path in folder.glob("*.json") if path.is_file())

    def scan(self) -> list[Alert]:
        """New alerts, oldest file first. A file seen for the first time only counts alerts dated in the last
        minutes: the rest were there before the plugin started looking."""
        seen = self._seen()
        fresh: list[Alert] = []
        changed = False
        now = self._clock()
        for path in self.files():
            try:
                if path.stat().st_size > MAX_BYTES:
                    continue
                card = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                # Half written, or not a card: the next look gets it.
                continue
            alerts = read_alerts(card, str(path))
            key = str(path)
            known = seen.get(key)
            first_sight = known is None
            known = list(known or [])
            for alert in alerts:
                if alert.alert_id in known:
                    continue
                known.append(alert.alert_id)
                changed = True
                if alert.at is not None and now - alert.at > FRESH_SECONDS:
                    continue
                if first_sight and alert.at is None:
                    continue
                fresh.append(alert)
            if first_sight and key not in seen:
                changed = True
            seen[key] = known[-_REMEMBERED:]
        if changed:
            # Files that are gone are forgotten.
            present = {str(path) for path in self.files()}
            self._store.set(_STATE_KEY, {key: ids for key, ids in seen.items() if key in present})
        return fresh


class Throttle:
    """Keeps one card from waking Hermes again and again over the same trouble."""

    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.time) -> None:
        self._seconds = seconds
        self._clock = clock
        self._last: dict[str, float] = {}

    def allow(self, key: str) -> bool:
        now = self._clock()
        if now - self._last.get(key, float("-inf")) < self._seconds:
            return False
        self._last[key] = now
        return True


ALERT_JOB = "Postal card alerts"
# Never due on its own: it only runs when an alert sets it off.
ALERT_SCHEDULE = "0 4 1 1 *"
ALERT_PROMPT = (
    "This job runs when a script that keeps one of the user's Postal cards current raises an alert for you. "
    "The alerts are given below. If there are none, answer only [SILENT].\n"
    "Look into each alert with your tools: what is going on, why, and what could be done. Do not change anything "
    "that matters without the user's approval. If the user should know or decide something, your answer is sent "
    "to them as a notification: lead with what you found in a few words, then what you can do for them, such as "
    "offering to stop a process; they can answer you in Postal. If it needs nothing from them, answer only [SILENT]."
)


def hermes_brief(alerts: list[Alert]) -> str:
    lines = [f"- Card “{a.card_title}” ({a.file}): {a.title}: {a.body}" for a in alerts]
    return "Alerts:\n" + "\n".join(lines)
