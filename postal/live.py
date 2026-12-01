"""Cards on the Lock Screen: keeping a Live Activity current while the app is not running.

The app says which card it shows live and the token Apple gave that activity. A card that names a file is
read here at its own pace; any other is taken from the agent's answers. Each new version goes to Apple as
a Live Activity update, encrypted like every notification, and the last one ends the activity.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import stat
import threading
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional

from .apns import MAX_PAYLOAD_BYTES
from .devices import Device, DeviceRegistry, Store
from .sealed import Seal, decode_key, seal

logger = logging.getLogger(__name__)

MAX_ENTRIES = 32
MAX_FILE_BYTES = 64 * 1024
# Apple ends a Live Activity after eight hours, and takes it off the Lock Screen four hours later.
LIFETIME_SECONDS = 12 * 3600
INTERVALS = (10, 3600)
DEFAULT_INTERVAL = 30
# An unchanged card is confirmed this often, so the Lock Screen does not call it out of date.
CONFIRM_SECONDS = 600
_STATE_KEY = "live"
_TOKEN = re.compile(r"[0-9a-f]{64,512}")
_FENCE = re.compile(r"^[ \t]*(?P<mark>`{3,}|~{3,})[ \t]*postal\b[^\n]*\n(?P<json>.*?)\n[ \t]*(?P=mark)[`~]*[ \t]*$",
                    re.MULTILINE | re.DOTALL)
# What a Live Activity can show, in the app's own order of preference: the first block of these kinds.
_BLOCKS = ("text", "score", "metrics", "progress", "list", "countdown")


def cards(markdown: str) -> Iterator[str]:
    """The JSON of every card in an answer."""
    for match in _FENCE.finditer(markdown):
        yield match["json"]


def without_cards(markdown: str) -> str:
    return _FENCE.sub("", markdown)


def read_card(text: str, card_id: str) -> Optional[dict]:
    """The part of a card a Live Activity shows, or ``None`` when ``text`` is not that card."""
    try:
        card = json.loads(text)
    except ValueError:
        return None
    if not isinstance(card, dict) or not isinstance(card.get("title"), str) or not isinstance(card.get("blocks"), list):
        return None
    if str(card.get("id") or card["title"]) != card_id:
        return None
    block = next((block for block in card["blocks"] if isinstance(block, dict) and block.get("type") in _BLOCKS), None)
    if block is None:
        return None
    kept = {name: card[name] for name in ("title", "subtitle", "symbol", "tint", "logo", "updated") if isinstance(card.get(name), str)}
    kept["id"] = card_id
    kept["blocks"] = [block]
    if _is_over(card):
        kept["refresh"] = 0
    return kept


def _is_over(card: Mapping[str, Any]) -> bool:
    refresh = card.get("refresh")
    return isinstance(refresh, (int, float)) and not isinstance(refresh, bool) and refresh <= 0


def _shortened(value: Any, limit: int) -> Any:
    """``value`` with every text cut to ``limit`` characters and every list to a few items."""
    if isinstance(value, str):
        # An address cut short leads nowhere, and may lead elsewhere.
        if value.startswith("https://"):
            return value if len(value) <= 256 else ""
        return value if len(value) <= limit else value[: limit - 1] + "…"
    if isinstance(value, list):
        return [_shortened(item, limit) for item in value[:6]]
    if isinstance(value, dict):
        return {key: _shortened(item, limit) for key, item in value.items()}
    return value


def live_payload(card: dict, device: Device, *, now: float, interval: float, seal_with: Seal = seal,
                 limit: int = MAX_PAYLOAD_BYTES) -> bytes:
    """One Live Activity push. What the card says is encrypted when the device has a key."""
    over = _is_over(card)
    for length in (200, 120, 60, 30, 15):
        text = json.dumps(_shortened(card, length), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        state: dict[str, Any] = {"at": int(now)}
        if device.server_ref:
            state["server"] = device.server_ref
        if device.key:
            state["sealed"] = base64.b64encode(seal_with(text, decode_key(device.key))).decode("ascii")
        else:
            state["card"] = text.decode("utf-8")
        aps: dict[str, Any] = {"timestamp": int(now), "event": "end" if over else "update", "content-state": state}
        if not over:
            aps["stale-date"] = int(now + max(CONFIRM_SECONDS * 1.5, interval * 3))
        data = json.dumps({"aps": aps}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(data) <= limit:
            return data
    raise ValueError("the card is too large for a Live Activity")


@dataclass(frozen=True)
class LiveEntry:
    """One Live Activity on one device."""

    device_id: str
    card_id: str
    token: str
    file: str = ""
    interval: float = DEFAULT_INTERVAL
    registered_at: float = 0.0
    # What was last sent, to send only what changed.
    digest: str = ""
    score: str = ""
    sent_at: float = 0.0

    @property
    def key(self) -> str:
        return f"{self.device_id}/{self.card_id}"


def _entry(raw: Any) -> Optional[LiveEntry]:
    if not isinstance(raw, dict):
        return None
    try:
        return LiveEntry(**{name: raw[name] for name in LiveEntry.__dataclass_fields__ if name in raw})
    except TypeError:
        return None


def _text(params: Mapping[str, Any], name: str, limit: int) -> str:
    value = params.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(name)
    return value


def _file(params: Mapping[str, Any]) -> str:
    """A JSON file named in full. The app reads the same file through the dashboard."""
    value = params.get("file")
    if value in (None, ""):
        return ""
    path = Path(value) if isinstance(value, str) and len(value) <= 1024 else None
    if path is None or path.suffix.lower() != ".json" or ".." in path.parts or not (path.is_absolute() or value.startswith("~/")):
        raise ValueError("file")
    return value


def _interval(params: Mapping[str, Any]) -> float:
    value = params.get("interval", DEFAULT_INTERVAL)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("interval")
    return float(min(max(value, INTERVALS[0]), INTERVALS[1]))


class LiveFollower:
    """Follows the cards shown live and pushes each new version."""

    def __init__(self, store: Store, devices: DeviceRegistry, client: Callable[[], Any], *,
                 clock: Callable[[], float] = time.time, seal_with: Seal = seal) -> None:
        self._store = store
        self._devices = devices
        self._client = client
        self._clock = clock
        self._seal = seal_with
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._stopped = False
        # When each file was last read. Not worth keeping across a restart.
        self._read_at: dict[str, float] = {}

    # What the app asks for

    def register(self, params: Mapping[str, Any]) -> LiveEntry:
        """Raises ``ValueError`` naming the bad field."""
        device_id = _text(params, "device_id", 128)
        if self._devices.get(device_id) is None:
            raise ValueError("device_id")
        token = _text(params, "token", 512).lower()
        if not _TOKEN.fullmatch(token):
            raise ValueError("token")
        entry = LiveEntry(device_id=device_id, card_id=_text(params, "card_id", 256), token=token, file=_file(params),
                          interval=_interval(params), registered_at=self._clock())
        with self._lock:
            entries = self._entries()
            known = entries.get(entry.key)
            if known is not None and known.token == token:
                entry = replace(entry, digest=known.digest, score=known.score, sent_at=known.sent_at)
            entries[entry.key] = entry
            for key in sorted(entries, key=lambda key: entries[key].registered_at)[: max(0, len(entries) - MAX_ENTRIES)]:
                del entries[key]
            self._write(entries)
        self.start()
        return entry

    def unregister(self, device_id: str, card_id: str) -> bool:
        with self._lock:
            entries = self._entries()
            removed = entries.pop(f"{device_id}/{card_id}", None) is not None
            if removed:
                self._write(entries)
        return removed

    def entries(self) -> list[LiveEntry]:
        with self._lock:
            return list(self._entries().values())

    # What the agent says

    def offer(self, answer: str) -> None:
        """Looks for newer versions of cards that name no file in what the agent just wrote."""
        if "postal" not in answer:
            return
        texts = list(cards(answer))
        for entry in self.entries() if texts else ():
            if entry.file:
                continue
            found = [card for card in (read_card(text, entry.card_id) for text in texts) if card]
            if found:
                self._push(entry, found[-1])

    # Following files

    def start(self) -> None:
        """Begins following, in the process that serves the app. Does nothing when there is nothing to follow."""
        with self._lock:
            self._wake.set()
            if self._thread is not None and self._thread.is_alive() or self._stopped or not self._entries():
                return
            self._thread = threading.Thread(target=self._run, name="postal-live", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stopped = True
        self._wake.set()

    def _run(self) -> None:
        while not self._stopped:
            try:
                wait = self.tick()
            except Exception:
                logger.exception("Postal: following a card failed")
                wait = 60.0
            if wait is None:
                return
            self._wake.wait(wait)
            self._wake.clear()

    def tick(self) -> Optional[float]:
        """Reads what is due. Returns how long until the next, or ``None`` when nothing is left to follow."""
        now = self._clock()
        with self._lock:
            entries = self._entries()
            kept = {key: entry for key, entry in entries.items() if now - entry.registered_at < LIFETIME_SECONDS}
            if len(kept) != len(entries):
                self._write(kept)
            if not kept:
                self._thread = None
                return None
        wait = 60.0
        for entry in kept.values():
            due = self._read_at.get(entry.key, 0.0) + entry.interval
            if entry.file and due <= now:
                self._read_at[entry.key] = now
                due = now + entry.interval
                card = self._read(entry)
                if card:
                    self._push(entry, card)
            if entry.file:
                wait = min(wait, max(due - now, 1.0))
        return wait

    def _read(self, entry: LiveEntry) -> Optional[dict]:
        try:
            path = Path(entry.file).expanduser()
            info = path.stat()
            # A link may not lead to something that is no card file.
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES or path.resolve().suffix.lower() != ".json":
                return None
            return read_card(path.read_text(encoding="utf-8"), entry.card_id)
        except (OSError, UnicodeDecodeError, RuntimeError):
            return None

    # Sending

    def _push(self, entry: LiveEntry, card: dict) -> None:
        now = self._clock()
        digest = hashlib.sha256(json.dumps(card, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        over = _is_over(card)
        if digest == entry.digest and now - entry.sent_at < CONFIRM_SECONDS and not over:
            return
        device, client = self._devices.get(entry.device_id), self._client()
        if device is None:
            self.unregister(entry.device_id, entry.card_id)
            return
        if client is None:
            return
        score = _score(card)
        try:
            payload = live_payload(card, device, now=now, interval=entry.interval, seal_with=self._seal)
        except Exception as error:
            logger.warning("Postal: cannot send a Live Activity update: %s", error)
            return
        # Apple counts urgent updates against a budget: only what matters is urgent.
        priority = 10 if over or score != entry.score else 5
        result = client.send(device_token=entry.token, topic=device.bundle_id, environment=device.environment,
                             payload=payload, push_type="liveactivity", priority=priority)
        if result.gone or (over and result.ok):
            self.unregister(entry.device_id, entry.card_id)
        elif result.ok:
            with self._lock:
                entries = self._entries()
                if entries.get(entry.key, entry).token == entry.token and entry.key in entries:
                    entries[entry.key] = replace(entries[entry.key], digest=digest, score=score, sent_at=now)
                    self._write(entries)
        else:
            logger.warning("Postal: a Live Activity update was refused: %s %s", result.status, result.reason)

    def _entries(self) -> dict[str, LiveEntry]:
        value = self._store.get(_STATE_KEY, {})
        found = map(_entry, value.values()) if isinstance(value, dict) else ()
        return {entry.key: entry for entry in found if entry}

    def _write(self, entries: Mapping[str, LiveEntry]) -> None:
        self._store.set(_STATE_KEY, {key: asdict(entry) for key, entry in entries.items()})


def _score(card: Mapping[str, Any]) -> str:
    block = card["blocks"][0]
    sides = (block.get("home"), block.get("away")) if block.get("type") == "score" else ()
    return "-".join(str(side.get("score", "")) for side in sides if isinstance(side, dict))
