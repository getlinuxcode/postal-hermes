"""Stand-ins for the parts of Hermes the plugin imports, so its tests run without Hermes installed.

Import this module before ``postal``. The shapes follow hermes-agent's ``gateway`` package as read on
2026-11-30; they check the plugin's own logic, not that Hermes still looks like this.
"""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

SECRETS: dict[str, str] = {}


@dataclass
class SendResult:
    success: bool
    message_id: Optional[str] = None
    error: Optional[str] = None
    raw_response: Any = None
    retryable: bool = False


class BasePlatformAdapter:
    def __init__(self, config: Any, platform: Any) -> None:
        self.config, self.platform = config, platform
        self._running = False

    def _mark_connected(self, **_: Any) -> None:
        self._running = True

    def _mark_disconnected(self) -> None:
        self._running = False

    def _wire_plugin_handlers(self, native: Any = None) -> None:
        pass


def get_scoped_secret(name: str, default: Any = None, **_: Any) -> Any:
    return SECRETS.get(name, default)


def seed_extra_from_env(spec: Any, *, home_env: Optional[str] = None, home_default: str = "") -> dict:
    home = SECRETS.get(home_env or "", "") or home_default
    return {"home_channel": {"chat_id": home, "name": "Home"}} if home else {}


def send_error(message: Any, *, nothing_sent: bool = False) -> dict:
    return {"success": False, "error": str(message), **({"retryable": True} if nothing_sent else {})}


def _module(name: str, **members: Any) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__dict__.update(members)
    sys.modules[name] = module
    return module


_module("gateway")
_module("gateway.config", Platform=lambda name: name, PlatformConfig=dict)
_module("gateway.platforms")
_module("gateway.platforms.base", BasePlatformAdapter=BasePlatformAdapter, SendResult=SendResult)
_module("gateway.platforms._shared", get_scoped_secret=get_scoped_secret,
        seed_extra_from_env=seed_extra_from_env, send_error=send_error)
_module("gateway.platforms.send_targets", parse_nonempty=lambda value: value or None)

# Make ``import postal`` find the plugin next to this folder.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class MemoryStore:
    """What ``ctx.state`` is to a plugin: durable JSON values by key."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.values[key] = value


class FakeApns:
    """Answers APNs requests from a table of device token to (status, reason), and records them."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict, bytes]] = []
        self.answers: dict[str, tuple[int, str]] = {}

    def post(self, url: str, headers: Any, content: bytes) -> tuple[int, dict, str]:
        self.requests.append((url, dict(headers), content))
        status, reason = self.answers.get(url.rsplit("/", 1)[-1], (200, ""))
        body = "" if status == 200 else '{"reason": "%s"}' % reason
        return status, {"apns-id": f"id-{len(self.requests)}"}, body


def device_params(device_id: str = "dev-1", token: str = "ab" * 32, **overrides: Any) -> dict:
    return {"device_id": device_id, "token": token, "bundle_id": "com.example.Postal",
            "environment": "development", "platform": "ios", "name": "iPhone", "server_ref": "srv-1", **overrides}
