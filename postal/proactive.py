"""Hermes taking the initiative: what it knows of the user, the errands it gives itself, and when it may speak up.

Nothing here decides what is worth doing: the agent does, following the ``postal:proactive`` skill. This keeps
what the agent learns between runs, and holds it to how often it may interrupt the user, whatever it decides.
"""

from __future__ import annotations

import re
import time
import uuid
from datetime import datetime
from typing import Any, Callable, Mapping, Optional
from zoneinfo import ZoneInfo

from .devices import Store

_STATE_KEY = "proactive"
MAX_FACTS = 80
MAX_FACT = 240
MAX_MISSIONS = 12
MAX_TEXT = 600
MAX_FINDINGS = 8
# How often the user may be interrupted, whatever the agent thinks of what it found.
MAX_NOTIFICATIONS_PER_DAY = 2
MAX_CALLS_PER_WEEK = 1
# Rounds in any 24 hours, the nightly one included: the agent decides when the others are worth it.
MAX_ROUNDS_PER_DAY = 5

VALUES = ("none", "low", "interesting", "important", "urgent")
CADENCES = {"daily": 86400, "weekly": 7 * 86400, "monthly": 30 * 86400, "once": 0}
AUTONOMY = ("observe", "propose", "act")

NIGHTLY_JOB = "Postal · initiatives"
NIGHTLY_SCHEDULE = "30 4 * * *"
NIGHTLY_PROMPT = (
    "Load the skill postal:proactive and follow it: this is your nightly round of initiatives for the user. "
    "If it tells you there is nothing to say, answer exactly [SILENT]."
)


class Proactive:
    def __init__(self, store: Store, *, clock: Callable[[], float] = time.time) -> None:
        self._store = store
        self._clock = clock

    # -- State ---------------------------------------------------------------------

    def _state(self) -> dict:
        value = self._store.get(_STATE_KEY, {})
        value = value if isinstance(value, dict) else {}
        value.setdefault("enabled", True)
        value.setdefault("facts", [])
        value.setdefault("missions", [])
        value.setdefault("ledger", [])
        value.setdefault("one_shots", [])
        return value

    def _save(self, state: dict) -> None:
        self._store.set(_STATE_KEY, state)

    @property
    def enabled(self) -> bool:
        return bool(self._state()["enabled"])

    def set_enabled(self, enabled: bool) -> None:
        state = self._state()
        state["enabled"] = bool(enabled)
        self._save(state)

    def set_voice(self, has_voice: Optional[bool]) -> None:
        """What the app last saw of the server's voice: a call without one sounds like a robot."""
        if has_voice is None:
            return
        state = self._state()
        state["voice"] = bool(has_voice)
        self._save(state)

    # -- What the agent knows of the user ---------------------------------------------

    def remember(self, fact: Any, kind: Any = "interest", replaces: Any = None) -> dict:
        fact = _line(fact, MAX_FACT)
        if not fact:
            raise ValueError("fact")
        kind = kind if kind in ("interest", "account", "place", "habit", "dislike", "plan", "other") else "other"
        state = self._state()
        facts = [item for item in state["facts"] if item.get("id") != replaces and item.get("text") != fact]
        item = {"id": uuid.uuid4().hex[:8], "text": fact, "kind": kind, "at": int(self._clock())}
        facts.append(item)
        # The oldest give way: what is learned last is what is true now.
        state["facts"] = facts[-MAX_FACTS:]
        self._save(state)
        return item

    def forget(self, fact_id: Any) -> bool:
        state = self._state()
        before = len(state["facts"])
        state["facts"] = [item for item in state["facts"] if item.get("id") != fact_id]
        self._save(state)
        return len(state["facts"]) != before

    # -- The errands it gives itself ---------------------------------------------------

    def add_mission(self, params: Mapping[str, Any]) -> dict:
        title, how = _line(params.get("title"), 120), _line(params.get("how"), MAX_TEXT)
        why = _line(params.get("why"), 240)
        cadence = params.get("cadence", "weekly")
        autonomy = params.get("autonomy", "propose")
        if not title or not how:
            raise ValueError("title" if not title else "how")
        if cadence not in CADENCES:
            raise ValueError("cadence")
        if autonomy not in AUTONOMY:
            raise ValueError("autonomy")
        state = self._state()
        if len(state["missions"]) >= MAX_MISSIONS:
            raise ValueError("too_many: retire a mission that has not been worth it first")
        mission = {"id": uuid.uuid4().hex[:8], "title": title, "why": why, "how": how, "cadence": cadence,
                   "autonomy": autonomy, "created": int(self._clock()), "last_run": 0, "findings": [], "useful": 0, "runs": 0}
        state["missions"].append(mission)
        self._save(state)
        return mission

    def update_mission(self, mission_id: Any, params: Mapping[str, Any]) -> dict:
        state = self._state()
        mission = next((m for m in state["missions"] if m["id"] == mission_id), None)
        if mission is None:
            raise ValueError("mission_id")
        for key, limit in (("title", 120), ("how", MAX_TEXT), ("why", 240)):
            if key in params and (text := _line(params[key], limit)):
                mission[key] = text
        if params.get("cadence") in CADENCES:
            mission["cadence"] = params["cadence"]
        if params.get("autonomy") in AUTONOMY:
            mission["autonomy"] = params["autonomy"]
        self._save(state)
        return mission

    def retire(self, mission_id: Any) -> bool:
        state = self._state()
        before = len(state["missions"])
        state["missions"] = [m for m in state["missions"] if m["id"] != mission_id]
        self._save(state)
        return len(state["missions"]) != before

    def due(self) -> list[dict]:
        now = self._clock()
        return [m for m in self._state()["missions"]
                if m["last_run"] == 0 or (CADENCES[m["cadence"]] and now - m["last_run"] >= CADENCES[m["cadence"]] - 3600)]

    # -- Speaking up ------------------------------------------------------------------

    def report(self, params: Mapping[str, Any], *, can_call: bool, is_quiet: bool, has_inbox: bool = True) -> dict:
        """Notes what a mission found, and says how the user is to hear of it: not at all, in a conversation they
        will see, with a notification, or by phone. Without an inbox, a scheduled run's conversation is not shown
        in the app, so what is worth a conversation gets a notification instead while the day allows."""
        value = params.get("value", "none")
        if value not in VALUES:
            raise ValueError("value")
        summary = _line(params.get("summary"), MAX_TEXT)
        now = self._clock()
        state = self._state()
        mission = next((m for m in state["missions"] if m["id"] == params.get("mission_id")), None)
        if mission is not None:
            mission["last_run"] = int(now)
            mission["runs"] += 1
            if value not in ("none", "low"):
                mission["useful"] += 1
            if summary:
                mission["findings"] = (mission["findings"] + [{"at": int(now), "value": value, "summary": summary}])[-MAX_FINDINGS:]
            if mission["cadence"] == "once":
                state["missions"] = [m for m in state["missions"] if m is not mission]
        ledger = [entry for entry in state["ledger"] if now - entry["at"] < 7 * 86400]
        today = [entry for entry in ledger if now - entry["at"] < 86400]
        notifications = sum(entry["how"] in ("notify", "call") for entry in today)
        calls = sum(entry["how"] == "call" for entry in ledger)
        has_voice = state.get("voice", True)

        if value in ("none", "low"):
            how = "silent"
        elif value == "interesting":
            how = "conversation"
        elif value == "urgent" and can_call and has_voice and not is_quiet and calls < MAX_CALLS_PER_WEEK:
            how = "call"
        elif notifications < MAX_NOTIFICATIONS_PER_DAY and not is_quiet:
            how = "notify"
        else:
            how = "conversation"
        if how == "conversation" and not has_inbox and notifications < MAX_NOTIFICATIONS_PER_DAY and not is_quiet:
            how = "notify"
        if how != "silent":
            ledger.append({"at": int(now), "how": how, "value": value})
        state["ledger"] = ledger
        self._save(state)
        return {"how": how, "why": _WHY[how]}

    def can_schedule(self, when: str) -> Optional[str]:
        """Why another round at that time would be one too many, or ``None``."""
        due = due_time(when, self._clock())
        if due is None:
            return "when: an ISO date and time, or a delay such as 'in 3h'"
        if due - self._clock() > 7 * 86400:
            return "when: at most a week ahead"
        near = [entry for entry in self._state()["one_shots"] if abs(entry["due"] - due) < 86400]
        # The nightly round counts as one of them.
        if len(near) >= MAX_ROUNDS_PER_DAY - 1:
            return "enough rounds are scheduled around then; fold this into one of them"
        return None

    def note_one_shot(self, name: str, when: str) -> None:
        state = self._state()
        now = self._clock()
        entry = {"name": name, "at": int(now), "due": int(due_time(when, now) or now)}
        state["one_shots"] = [e for e in state["one_shots"] if "due" in e and now - e["due"] < 2 * 86400][-50:] + [entry]
        self._save(state)

    def rounds_ahead(self) -> list[str]:
        """The rounds already scheduled, so the agent does not schedule the same twice."""
        now = self._clock()
        return [datetime.fromtimestamp(e["due"]).isoformat(timespec="minutes") for e in self._state()["one_shots"]
                if "due" in e and e["due"] > now]

    # -- What a run starts from --------------------------------------------------------

    def brief(self, *, can_call: bool, is_quiet: bool, timezone: Optional[str] = None) -> dict:
        state = self._state()
        now = self._clock()
        try:
            local = datetime.fromtimestamp(now, ZoneInfo(timezone)) if timezone else datetime.fromtimestamp(now)
        except Exception:
            local = datetime.fromtimestamp(now)
        today = [entry for entry in state["ledger"] if now - entry["at"] < 86400]
        return {
            "enabled": state["enabled"],
            "now": local.isoformat(timespec="minutes"),
            "facts": [{"id": f["id"], "kind": f["kind"], "text": f["text"]} for f in state["facts"]],
            "missions": [{key: m[key] for key in ("id", "title", "why", "how", "cadence", "autonomy", "runs", "useful", "findings")}
                         | {"due": m in self.due()} for m in state["missions"]],
            "rounds_scheduled": self.rounds_ahead(),
            "budget": {"rounds_per_day": MAX_ROUNDS_PER_DAY, "notifications_left_today": max(0, MAX_NOTIFICATIONS_PER_DAY - sum(e["how"] in ("notify", "call") for e in today)),
                       "can_call": can_call and state.get("voice", True), "quiet_now": is_quiet},
        }


_WHY = {
    "silent": "Not worth the user's attention: keep it to yourself.",
    "conversation": "Tell the user in this conversation: it is filed where they will see it, without a notification.",
    "notify": "Tell the user in this conversation; they also get a notification. Lead with what matters.",
    "call": "Call the user with postal_call now, then end your turn: it is urgent and they can take a call.",
}


def due_time(when: str, now: float) -> Optional[float]:
    """When a round is due: "in 90m", "in 3h", "in 2d", or an ISO date and time."""
    text = str(when or "").strip().lower()
    if match := re.fullmatch(r"(?:in\s+)?(\d+(?:\.\d+)?)\s*(m|min|mins|minutes?|h|hours?|d|days?)", text):
        amount, unit = float(match.group(1)), match.group(2)[0]
        return now + amount * {"m": 60, "h": 3600, "d": 86400}[unit]
    try:
        return datetime.fromisoformat(str(when).strip()).timestamp()
    except ValueError:
        return None


def _line(value: Any, limit: int) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, str) else ""
