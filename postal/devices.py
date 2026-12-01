"""The devices that asked to be notified: who they are and how to reach them."""

from __future__ import annotations

import re
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Mapping, Optional, Protocol

MAX_DEVICES = 32
_STATE_KEY = "devices"
_TOKEN = re.compile(r"[0-9a-f]{64,512}")
_IDENTIFIER = re.compile(r"[A-Za-z0-9._-]{1,128}")
_ENVIRONMENTS = ("development", "production")


class Store(Protocol):
    """Durable JSON key/value state, such as a Hermes plugin's ``ctx.state``."""

    def get(self, key: str, default: Any = None) -> Any: ...
    def set(self, key: str, value: Any) -> None: ...


@dataclass(frozen=True)
class Device:
    id: str
    token: str
    bundle_id: str
    environment: str
    platform: str = ""
    name: str = ""
    # What the app calls this server, sent back in every notification so it opens the right one.
    server_ref: str = ""
    registered_at: float = 0.0
    # The device's own key, in Base64, for encrypting what its notifications say. Empty for a
    # device that sent none: its notifications then travel readable.
    key: str = ""
    # The token PushKit gave the device, when the user lets Hermes call it.
    voip_token: str = ""


class DeviceRegistry:
    """Registered devices, kept in ``store``. A device that registers again replaces its earlier entry."""

    def __init__(self, store: Store, *, clock: Callable[[], float] = time.time) -> None:
        self._store = store
        self._clock = clock
        self._lock = threading.Lock()

    def register(self, params: Mapping[str, Any]) -> Device:
        """Adds or updates a device from what the app sent. Raises ``ValueError`` naming the bad field."""
        device = Device(
            id=_field(params, "device_id", _IDENTIFIER),
            token=_field(params, "token", _TOKEN, transform=str.lower),
            bundle_id=_field(params, "bundle_id", _IDENTIFIER),
            environment=_choice(params, "environment", _ENVIRONMENTS),
            platform=_text(params, "platform", 32),
            name=_text(params, "name", 80),
            server_ref=_text(params, "server_ref", 128),
            registered_at=self._clock(),
            key=_key(params),
            voip_token=_field(params, "voip_token", _TOKEN, transform=str.lower) if params.get("voip_token") else "",
        )
        with self._lock:
            devices = self._read()
            # The same token under another id is the same device after a reinstall.
            devices = {key: value for key, value in devices.items() if value.get("token") != device.token}
            devices[device.id] = asdict(device)
            if len(devices) > MAX_DEVICES:
                oldest = sorted(devices, key=lambda key: devices[key].get("registered_at", 0))
                for key in oldest[: len(devices) - MAX_DEVICES]:
                    del devices[key]
            self._store.set(_STATE_KEY, devices)
        return device

    def unregister(self, device_id: str) -> bool:
        with self._lock:
            devices = self._read()
            if devices.pop(device_id, None) is None:
                return False
            self._store.set(_STATE_KEY, devices)
            return True

    def forget_token(self, token: str) -> None:
        """Drops the device that owns ``token``, after APNs said the token is dead."""
        with self._lock:
            devices = self._read()
            kept = {key: value for key, value in devices.items() if value.get("token") != token}
            if len(kept) != len(devices):
                self._store.set(_STATE_KEY, kept)

    def forget_voip_token(self, token: str) -> None:
        """Stops calling the device that owns ``token``. It may still be notified."""
        with self._lock:
            devices = self._read()
            for value in devices.values():
                if value.get("voip_token") == token:
                    value["voip_token"] = ""
            self._store.set(_STATE_KEY, devices)

    def all(self) -> list[Device]:
        with self._lock:
            return [device for device in map(_device, self._read().values()) if device]

    def get(self, device_id: str) -> Optional[Device]:
        with self._lock:
            return _device(self._read().get(device_id))

    def _read(self) -> dict[str, dict]:
        value = self._store.get(_STATE_KEY, {})
        return dict(value) if isinstance(value, dict) else {}


def _device(raw: Any) -> Optional[Device]:
    if not isinstance(raw, dict):
        return None
    known = {name: raw[name] for name in Device.__dataclass_fields__ if name in raw}
    try:
        return Device(**known)
    except TypeError:
        return None


def _field(params: Mapping[str, Any], name: str, pattern: "re.Pattern[str]",
           transform: Callable[[str], str] = lambda value: value) -> str:
    value = params.get(name)
    if not isinstance(value, str) or not pattern.fullmatch(transform(value.strip())):
        raise ValueError(name)
    return transform(value.strip())


def _choice(params: Mapping[str, Any], name: str, choices: tuple[str, ...]) -> str:
    value = params.get(name)
    if value not in choices:
        raise ValueError(name)
    return value


def _key(params: Mapping[str, Any]) -> str:
    from .sealed import decode_key

    encoded = params.get("key")
    if encoded in (None, ""):
        return ""
    decode_key(encoded)
    return encoded


def _text(params: Mapping[str, Any], name: str, limit: int) -> str:
    value = params.get(name, "")
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(name)
    return value.strip()
