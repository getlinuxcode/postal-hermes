"""The push relay: the service, run by whoever publishes the app, that holds the key Apple asks for.

A published app's notifications must be signed with its publisher's key, which cannot be handed to
every Hermes server. So the plugin gives each notification to the relay, which signs it and passes it
to Apple. The relay sees the device's token and what the notification says; it stores neither.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Callable, Mapping, Optional

from .apns import Result

Post = Callable[[str, Mapping[str, str], bytes], "tuple[int, str]"]


class RelayClient:
    """Sends notifications through a relay. Has the same ``send`` as ``ApnsClient``."""

    def __init__(self, url: str, *, post: Optional[Post] = None, timeout: float = 15.0) -> None:
        self._url = url.rstrip("/") + "/v1/push"
        self._post = post or self._http_post
        self._timeout = timeout

    def send(self, *, device_token: str, topic: str, environment: str, payload: bytes,
             collapse_id: Optional[str] = None, push_type: str = "alert", priority: int = 10) -> Result:
        request = {"device_token": device_token, "bundle_id": topic, "environment": environment,
                   "payload": json.loads(payload)}
        if collapse_id:
            request["collapse_id"] = collapse_id[:64]
        if push_type != "alert":
            request.update(push_type=push_type, priority=priority)
        body = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            status, text = self._post(self._url, {"content-type": "application/json"}, body)
        except Exception as error:  # the relay could not be reached
            return Result(ok=False, reason=f"{type(error).__name__}: {error}")
        try:
            answer = json.loads(text)
        except ValueError:
            answer = {}
        if not isinstance(answer, dict):
            answer = {}
        if status == 200 and answer.get("ok") is True:
            return Result(ok=True, status=200, apns_id=str(answer.get("apns_id", "")))
        if status == 200 and answer.get("error") == "apple_refused":
            # Apple's own verdict, passed on: a dead token shows as gone, exactly as when asking Apple directly.
            return Result(ok=False, status=int(answer.get("status") or 0), reason=str(answer.get("reason", "")))
        reason = str(answer.get("error") or f"HTTP {status}")
        if answer.get("field"):
            reason += f": {answer['field']}"
        # The relay's own refusal. 502 is Apple being unreachable from there; the caller may try again.
        return Result(ok=False, status=status, reason=f"relay: {reason}")

    def _http_post(self, url: str, headers: Mapping[str, str], content: bytes) -> "tuple[int, str]":
        request = urllib.request.Request(url, data=content, headers=dict(headers), method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                return response.status, response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as error:
            # A refusal with a body that says why.
            with error:
                return error.code, error.read().decode("utf-8", "replace")

    def close(self) -> None:
        pass
