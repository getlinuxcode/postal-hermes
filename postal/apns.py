"""Apple Push Notification service: what one notification looks like on the wire, and a client that sends it.

Nothing here knows about Hermes. The provider token needs ``PyJWT`` with ``cryptography`` and the
connection needs ``httpx`` with ``h2`` (APNs only speaks HTTP/2); both are imported when first used,
so the rest of the plugin loads, and says what is missing, without them.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

HOSTS = {"development": "https://api.sandbox.push.apple.com", "production": "https://api.push.apple.com"}
MAX_PAYLOAD_BYTES = 4096
# What Apple adds to an app's bundle id for each kind of push.
TOPIC_SUFFIXES = {"liveactivity": ".push-type.liveactivity", "voip": ".voip"}
# Apple refuses a provider token older than an hour, and one refreshed more than once in 20 minutes.
TOKEN_LIFETIME_SECONDS = 50 * 60
# Reasons that mean the token will never work again for this app: the device should be forgotten.
GONE_REASONS = frozenset({"Unregistered", "ExpiredToken", "BadDeviceToken", "DeviceTokenNotForTopic"})

Post = Callable[[str, Mapping[str, str], bytes], "tuple[int, Mapping[str, str], str]"]


@dataclass(frozen=True)
class Notification:
    """One thing to tell the user. ``kind`` says what it is about: ``"cron"``, ``"turn"`` or ``"message"``."""

    title: str
    body: str
    kind: str
    session_id: Optional[str] = None
    job_id: Optional[str] = None
    # Set instead of ``body`` for a fixed sentence: the app shows its own translation of this key.
    body_key: Optional[str] = None


@dataclass(frozen=True)
class Credentials:
    """An APNs auth key from the Apple developer account: its id, the team's id, and the ``.p8`` contents."""

    key_id: str
    team_id: str
    key_pem: str


@dataclass(frozen=True)
class Result:
    ok: bool
    status: int = 0
    reason: str = ""
    apns_id: str = ""

    @property
    def gone(self) -> bool:
        """The device token is dead; keeping it would fail the same way every time."""
        return self.status == 410 or self.reason in GONE_REASONS

    @property
    def retryable(self) -> bool:
        return not self.ok and not self.gone and (self.status == 0 or self.status == 429 or self.status >= 500)


# The app shows a Reply field on notifications of this category, and sends what is typed to Hermes.
REPLY_CATEGORY = "POSTAL_REPLY"


def build_payload(notification: Notification, server_ref: Optional[str] = None) -> dict[str, Any]:
    """The JSON body for ``notification``. ``postal`` is the app's own part: enough to open the right place."""
    extra = {"kind": notification.kind}
    for key, value in (("session_id", notification.session_id), ("job_id", notification.job_id), ("server", server_ref)):
        if value:
            extra[key] = value
    alert: dict[str, Any] = {"title": notification.title, "body": notification.body}
    if notification.body_key:
        alert = {"title": notification.title, "loc-key": notification.body_key}
    aps: dict[str, Any] = {"alert": alert, "sound": "default", "category": REPLY_CATEGORY}
    if notification.session_id:
        # Notifications about one conversation stack together.
        aps["thread-id"] = notification.session_id
    return {"aps": aps, "postal": extra}


def encode_payload(payload: dict[str, Any], limit: int = MAX_PAYLOAD_BYTES) -> bytes:
    """``payload`` as JSON within APNs's size limit: the body is shortened, never the rest."""
    def encode() -> bytes:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    alert = payload["aps"]["alert"]
    body = alert.get("body") or ""
    if len(encode()) <= limit or not body:
        return encode()
    # Characters take one to four bytes each, so look for the longest beginning that fits.
    low, high = 0, len(body)
    while low < high:
        middle = (low + high + 1) // 2
        alert["body"] = body[:middle].rstrip() + "…"
        if len(encode()) <= limit:
            low = middle
        else:
            high = middle - 1
    alert["body"] = body[:low].rstrip() + "…" if low else ""
    return encode()


class ProviderToken:
    """The signed token that tells APNs which developer is sending. Reused until it is nearly an hour old."""

    def __init__(self, credentials: Credentials, *, clock: Callable[[], float] = time.time,
                 sign: Optional[Callable[[Credentials, int], str]] = None) -> None:
        self._credentials = credentials
        self._clock = clock
        self._sign = sign or _sign_es256
        self._lock = threading.Lock()
        self._value = ""
        self._issued_at = 0.0

    def value(self) -> str:
        with self._lock:
            now = self._clock()
            if not self._value or now - self._issued_at >= TOKEN_LIFETIME_SECONDS:
                self._value = self._sign(self._credentials, int(now))
                self._issued_at = now
            return self._value

    def expire(self) -> None:
        """Forget the token, after APNs said it had expired."""
        with self._lock:
            self._value = ""


def _sign_es256(credentials: Credentials, issued_at: int) -> str:
    import jwt  # PyJWT, with cryptography for ES256

    return jwt.encode({"iss": credentials.team_id, "iat": issued_at}, credentials.key_pem,
                      algorithm="ES256", headers={"kid": credentials.key_id})


class ApnsClient:
    """Sends notifications to device tokens. One instance keeps one HTTP/2 connection and one provider token."""

    def __init__(self, credentials: Credentials, *, post: Optional[Post] = None,
                 clock: Callable[[], float] = time.time, sign: Optional[Callable[[Credentials, int], str]] = None) -> None:
        self._token = ProviderToken(credentials, clock=clock, sign=sign)
        self._post = post
        self._http: Any = None
        self._lock = threading.Lock()

    def send(self, *, device_token: str, topic: str, environment: str, payload: bytes,
             collapse_id: Optional[str] = None, push_type: str = "alert", priority: int = 10) -> Result:
        headers = {
            "apns-topic": topic + TOPIC_SUFFIXES.get(push_type, ""),
            "apns-push-type": push_type,
            "apns-priority": str(priority),
        }
        if collapse_id:
            headers["apns-collapse-id"] = collapse_id[:64]
        if push_type == "voip":
            # A call that cannot ring now must not ring later.
            headers["apns-expiration"] = "0"
        url = f"{HOSTS.get(environment, HOSTS['production'])}/3/device/{device_token}"
        result = self._attempt(url, headers, payload)
        if result.status == 403 and result.reason == "ExpiredProviderToken":
            self._token.expire()
            result = self._attempt(url, headers, payload)
        return result

    def _attempt(self, url: str, headers: Mapping[str, str], payload: bytes) -> Result:
        headers = {"authorization": f"bearer {self._token.value()}", **headers}
        try:
            status, response_headers, body = (self._post or self._http_post)(url, headers, payload)
        except Exception as error:  # a network failure, or a dependency that is not installed
            return Result(ok=False, reason=f"{type(error).__name__}: {error}")
        reason = ""
        if status != 200:
            try:
                reason = str(json.loads(body).get("reason", ""))
            except (ValueError, AttributeError):
                reason = body[:120]
        return Result(ok=status == 200, status=status, reason=reason, apns_id=str(response_headers.get("apns-id", "")))

    def _http_post(self, url: str, headers: Mapping[str, str], content: bytes) -> "tuple[int, Mapping[str, str], str]":
        import httpx

        with self._lock:
            if self._http is None:
                # http2=True raises ImportError when the h2 package is missing, which send() reports.
                self._http = httpx.Client(http2=True, timeout=10.0)
            client = self._http
        response = client.post(url, headers=dict(headers), content=content)
        return response.status_code, response.headers, response.text

    def close(self) -> None:
        with self._lock:
            client, self._http = self._http, None
        if client is not None:
            client.close()
