"""Encrypting what a notification says, so that only the device it is for can read it.

A notification goes through the publisher's relay and through Apple. Each device gives this server a
key of its own when it registers, over the gateway's authenticated connection; what the notification
says is encrypted with it here and decrypted on the device. The relay and Apple carry it without
being able to read it.

AES-256-GCM. The sealed form is the 12-byte nonce, the ciphertext, then the 16-byte tag, which is the
layout Apple's CryptoKit calls "combined".
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from typing import Any, Callable, Optional

from .apns import REPLY_CATEGORY, MAX_PAYLOAD_BYTES, Notification

KEY_BYTES = 32
NONCE_BYTES = 12
# Shown when the device cannot decrypt, for instance before its first unlock: the app's own words for
# "something happened", translated there.
PLACEHOLDER_KEY = "Open Postal to see what is new."

Seal = Callable[[bytes, bytes], bytes]


def decode_key(encoded: Any) -> bytes:
    """A device's key from the Base64 it was sent as. Raises ``ValueError`` when it is not a key."""
    if not isinstance(encoded, str):
        raise ValueError("key")
    try:
        key = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("key") from None
    if len(key) != KEY_BYTES:
        raise ValueError("key")
    return key


def seal(plaintext: bytes, key: bytes, *, nonce: Optional[bytes] = None) -> bytes:
    """Encrypts ``plaintext`` for the holder of ``key``. ``nonce`` is random unless a test fixes it."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # a Hermes dependency

    nonce = nonce or os.urandom(NONCE_BYTES)
    return nonce + AESGCM(key).encrypt(nonce, plaintext, None)


def sealed_payload(notification: Notification, server_ref: Optional[str], key: bytes, *,
                   seal_with: Seal = seal, limit: int = MAX_PAYLOAD_BYTES) -> bytes:
    """The notification as it travels when the device has a key: everything it says is in ``sealed``,
    and what stays readable says only that something is there, and for which of the app's servers."""
    body = notification.body
    while True:
        content = {"title": notification.title[:120], "body": body, "kind": notification.kind}
        for name, value in (("body_key", notification.body_key), ("session_id", notification.session_id),
                            ("job_id", notification.job_id)):
            if value:
                content[name] = value
        plaintext = json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        postal: dict[str, Any] = {"v": 1, "sealed": base64.b64encode(seal_with(plaintext, key)).decode("ascii")}
        if server_ref:
            postal["server"] = server_ref
        payload = {
            # mutable-content is what makes the device run the app's decrypting code before showing anything.
            "aps": {"alert": {"title": "Hermes", "loc-key": PLACEHOLDER_KEY}, "sound": "default", "mutable-content": 1,
                    "category": REPLY_CATEGORY},
            "postal": postal,
        }
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(data) <= limit or not body:
            return data
        # Too long once encrypted: say less. Base64 and UTF-8 make the size hard to predict, so halve.
        body = body[: len(body) // 2].rstrip() + "…" if len(body) > 1 else ""
