"""Decides who gets a notification, sends it, and forgets devices that can no longer be reached."""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .apns import Notification, build_payload, encode_payload
from .devices import Device, DeviceRegistry
from .live import without_cards
from .sealed import Seal, decode_key, seal, sealed_payload

logger = logging.getLogger(__name__)

# An app that went away without saying so stops counting as in use after this long.
PRESENCE_SECONDS = 10 * 60
# A turn nobody heard the end of is not worth a notification the next day.
WATCH_SECONDS = 6 * 3600
BODY_CHARACTERS = 600

_CRON_HEADER = re.compile(r"\ACronjob Response: (?P<name>[^\n]*)\n\(job_id: (?P<job>[^)\n]*)\)\n-{3,}\n+")
_CRON_FOOTER = re.compile(r"\n+To stop or manage this job, send me a new message[^\n]*\Z")


@dataclass
class Report:
    """What became of one notification."""

    sent: int = 0
    failed: int = 0
    removed: int = 0
    skipped: str = ""
    apns_ids: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.sent > 0

    @property
    def retryable(self) -> bool:
        """Nothing reached anyone, and trying again later could."""
        return self.sent == 0 and self.failed > 0


def delivery_notification(text: str, job_id: Optional[str] = None) -> Notification:
    """Reads what Hermes hands a platform to deliver. From the scheduler it is a job's answer, usually
    wrapped in a header naming the job and a footer on how to stop it: the header becomes the title and
    the footer is dropped."""
    title, body = "Hermes", text.strip()
    match = _CRON_HEADER.match(body)
    if match:
        title = match["name"].strip() or title
        job_id = job_id or match["job"].strip() or None
        body = _CRON_FOOTER.sub("", body[match.end():]).strip()
    return Notification(title=title, body=preview(body), kind="cron" if job_id else "message", job_id=job_id)


def preview(text: str, limit: int = BODY_CHARACTERS) -> str:
    """The start of ``text`` as a notification shows it: one block, no Markdown noise at the edges."""
    flat = re.sub(r"\s*\n\s*", "\n", without_cards(text).strip())
    flat = re.sub(r"\n{2,}", "\n", flat).strip("#*`> \n")
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


class Notifier:
    """Sends notifications to registered devices.

    ``client`` is what carries a notification out: a ``RelayClient`` or an ``ApnsClient``. It is ``None``
    when neither is configured: everything else still works, so devices can register before then, and
    deliveries say why they went nowhere.
    """

    def __init__(self, registry: DeviceRegistry, client: Optional[Any], *,
                 clock: Callable[[], float] = time.time, seal_with: Seal = seal) -> None:
        self.registry = registry
        self._client = client
        self._clock = clock
        self._seal = seal_with
        self._lock = threading.Lock()
        self._active: dict[str, float] = {}
        self._watches: dict[str, float] = {}
        self._seen: dict[str, float] = {}

    @property
    def configured(self) -> bool:
        return self._client is not None

    def use(self, client: Any) -> None:
        """Starts sending through ``client``, once a relay or a key has been configured."""
        self._client = client

    # Presence: a turn that ends while the user is looking at the app needs no notification.

    def set_presence(self, device_id: str, active: bool) -> None:
        with self._lock:
            self._seen[device_id] = self._clock()
            if active:
                self._active[device_id] = self._clock()
            else:
                self._active.pop(device_id, None)

    def last_seen(self, device_id: str) -> float:
        with self._lock:
            return self._seen.get(device_id, 0.0)

    @property
    def client(self) -> Optional[Any]:
        return self._client

    def someone_is_present(self) -> bool:
        with self._lock:
            horizon = self._clock() - PRESENCE_SECONDS
            self._active = {device: seen for device, seen in self._active.items() if seen >= horizon}
            return bool(self._active)

    # Watches: only turns the app started ask for a notification when they end.

    def watch(self, session_id: str) -> None:
        with self._lock:
            self._watches[session_id] = self._clock()

    def take_watch(self, session_id: str) -> bool:
        """Whether the app asked to hear about this session's turn. Asking is good for one turn."""
        with self._lock:
            started = self._watches.pop(session_id, None)
            return started is not None and self._clock() - started <= WATCH_SECONDS

    # Delivery

    def _payload(self, notification: Notification, device: Device) -> bytes:
        if device.key:
            return sealed_payload(notification, device.server_ref, decode_key(device.key), seal_with=self._seal)
        return encode_payload(build_payload(notification, device.server_ref))

    def deliver(self, notification: Notification, *, target: str = "all", unless_present: bool = False) -> Report:
        """Sends to every device, or to the one whose id is ``target``."""
        if self._client is None:
            return Report(skipped="no relay or APNs key is configured")
        if unless_present and self.someone_is_present():
            return Report(skipped="the app is in use")
        devices = self.registry.all()
        if target not in ("", "all"):
            devices = [device for device in devices if device.id == target]
        if not devices:
            return Report(skipped="no device is registered")
        report = Report()
        for device in devices:
            try:
                payload = self._payload(notification, device)
            except Exception as error:
                # Never fall back to sending readable what the device asked to have encrypted.
                report.failed += 1
                report.errors.append(f"cannot encrypt: {type(error).__name__}: {error}")
                logger.warning("Postal: cannot encrypt a notification for %s: %s", device.id, error)
                continue
            result = self._client.send(
                device_token=device.token, topic=device.bundle_id, environment=device.environment, payload=payload,
            )
            if result.ok:
                report.sent += 1
                report.apns_ids.append(result.apns_id)
            elif result.gone:
                self.registry.forget_token(device.token)
                report.removed += 1
            else:
                report.failed += 1
                report.errors.append(result.reason or f"HTTP {result.status}")
                logger.warning("Postal: a notification for %s was refused: %s %s", device.id, result.status, result.reason)
        return report
