"""Hermes's own passkeys.

Hermes signs in to sites in its browser. Where a site offers a passkey, Hermes can create one of its own and use it
later, with no phone and no password: before the page asks, the tool puts a virtual authenticator on the tab
through the browser's DevTools protocol (``WebAuthn`` domain), loaded with the passkeys Hermes already has for the
site. The page then creates or uses a passkey as it would with a security key, and a new one is saved here.

The private keys never leave the server and never reach the model: they are kept encrypted with a key of their own
(``passkeys.key``, 0600) beside the plugin's other files, and the tool and the app only ever see the site, the
account name and when each was made and used. Postal lists them and lets the user remove one.

An authenticator lasts as long as the DevTools connection that made it, so the connection is held open for a few
minutes after the tool is called, on a thread of its own, and closed after.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import socket
import ssl
import struct
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

TOOL_NAME = "postal_passkey"
#: How long the page has to create or use a passkey once the tool was called.
HOLD_SECONDS = 300
_MAX_PASSKEYS = 500


def _home() -> Path:
    try:
        from hermes_constants import get_hermes_home
    except ImportError:  # older Hermes
        from hermes_cli.config import get_hermes_home
    return Path(get_hermes_home()) / "postal"


def _now() -> float:
    return time.time()


def host_of(site: str) -> str:
    """``https://www.amazon.fr/login`` or ``amazon.fr`` → ``www.amazon.fr`` / ``amazon.fr``."""
    text = (site or "").strip().lower()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    return (urlsplit(text).hostname or "").rstrip(".")


def serves(rp_id: str, host: str) -> bool:
    """Whether a passkey made for ``rp_id`` can be used on a page of ``host``, as browsers allow."""
    return bool(rp_id) and (host == rp_id or host.endswith("." + rp_id))


# ── Store ────────────────────────────────────────────────────────────────────────────────────────────────────────


class _FernetCipher:
    """Encrypts the store with a key of its own, created 0600 on first use."""

    def __init__(self, folder: Path) -> None:
        self._path = folder / "passkeys.key"

    def _fernet(self):
        from cryptography.fernet import Fernet

        if not self._path.exists():
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(Fernet.generate_key())
        return Fernet(self._path.read_bytes().strip())

    def encrypt(self, data: bytes) -> bytes:
        return self._fernet().encrypt(data)

    def decrypt(self, data: bytes) -> bytes:
        return self._fernet().decrypt(data)


class PasskeyStore:
    """The passkeys Hermes made, encrypted at rest. Thread-safe: the authenticators save from their own threads."""

    def __init__(self, folder: Optional[Callable[[], Path]] = None, cipher: Optional[Callable[[Path], Any]] = None) -> None:
        self._folder = folder or _home
        self._cipher = cipher or _FernetCipher
        self._lock = threading.Lock()

    def _file(self) -> Path:
        return self._folder() / "passkeys.enc"

    def _load(self) -> list[dict]:
        path = self._file()
        if not path.exists():
            return []
        raw = self._cipher(self._folder()).decrypt(path.read_bytes())
        items = json.loads(raw.decode("utf-8"))
        return items if isinstance(items, list) else []

    def _save(self, items: list[dict]) -> None:
        folder = self._folder()
        folder.mkdir(parents=True, exist_ok=True)
        blob = self._cipher(folder).encrypt(json.dumps(items).encode("utf-8"))
        tmp = self._file().with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(blob)
        os.replace(tmp, self._file())

    def add(self, credential: dict, user: Optional[str] = None) -> Optional[dict]:
        """Keeps a credential the authenticator just made. Returns what may be shown of it."""
        cred_id, rp_id, key = credential.get("credentialId"), credential.get("rpId"), credential.get("privateKey")
        if not all(isinstance(v, str) and v for v in (cred_id, rp_id, key)):
            return None
        record = {
            "id": cred_id,
            "rp_id": rp_id,
            "private_key": key,
            "user_handle": credential.get("userHandle") if isinstance(credential.get("userHandle"), str) else None,
            "user": (user or credential.get("userName") or "")[:200] or None,
            "sign_count": int(credential.get("signCount") or 0),
            "created": _now(),
            "last_used": None,
        }
        with self._lock:
            items = [i for i in self._load() if i.get("id") != cred_id]
            items.append(record)
            self._save(items[-_MAX_PASSKEYS:])
        return _public(record)

    def used(self, credential: dict) -> None:
        """Notes that a passkey signed in, and its new counter, which the site checks next time."""
        cred_id = credential.get("credentialId")
        with self._lock:
            items = self._load()
            for item in items:
                if item.get("id") == cred_id:
                    item["sign_count"] = max(int(item.get("sign_count") or 0), int(credential.get("signCount") or 0))
                    item["last_used"] = _now()
                    self._save(items)
                    return

    def for_host(self, host: str) -> list[dict]:
        """The passkeys a page of ``host`` may use, secrets included: for the authenticator only."""
        with self._lock:
            return [i for i in self._load() if serves(i.get("rp_id") or "", host)]

    def listing(self) -> list[dict]:
        with self._lock:
            items = self._load()
        return sorted((_public(i) for i in items), key=lambda i: (i["site"], i["created"] or 0))

    def remove(self, cred_id: str) -> bool:
        with self._lock:
            items = self._load()
            kept = [i for i in items if i.get("id") != cred_id]
            if len(kept) == len(items):
                return False
            self._save(kept)
            return True


def _public(record: dict) -> dict:
    """What the model and the app may see: never the key."""
    return {"id": record.get("id"), "site": record.get("rp_id"), "user": record.get("user"),
            "created": record.get("created"), "last_used": record.get("last_used")}


# ── DevTools connection ──────────────────────────────────────────────────────────────────────────────────────────


class CDPError(RuntimeError):
    pass


class CDPConnection:
    """A plain WebSocket client for the browser's DevTools endpoint, from the standard library alone."""

    def __init__(self, url: str, timeout: float = 10.0) -> None:
        parts = urlsplit(url)
        if parts.scheme not in ("ws", "wss") or not parts.hostname:
            raise CDPError("not a DevTools WebSocket address")
        port = parts.port or (443 if parts.scheme == "wss" else 80)
        raw = socket.create_connection((parts.hostname, port), timeout=timeout)
        self._sock = ssl.create_default_context().wrap_socket(raw, server_hostname=parts.hostname) if parts.scheme == "wss" else raw
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        key = base64.b64encode(os.urandom(16)).decode()
        host = parts.hostname + (f":{parts.port}" if parts.port else "")
        self._sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise CDPError("the browser closed the connection")
            head += chunk
        status, _, self._buffer = head.partition(b"\r\n\r\n")
        if b" 101 " not in status.split(b"\r\n", 1)[0]:
            raise CDPError("the browser refused the DevTools connection")
        self._next_id = 0
        self._events: list[dict] = []
        self._send_lock = threading.Lock()

    # Frames

    def _read_exact(self, size: int) -> bytes:
        while len(self._buffer) < size:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise CDPError("the browser closed the connection")
            self._buffer += chunk
        data, self._buffer = self._buffer[:size], self._buffer[size:]
        return data

    def _write_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        size = len(payload)
        head = bytes([0x80 | opcode])
        if size < 126:
            head += bytes([0x80 | size])
        elif size < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", size)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", size)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._send_lock:
            self._sock.sendall(head + mask + masked)

    def _read_message(self) -> Optional[dict]:
        parts: list[bytes] = []
        while True:
            first, second = self._read_exact(2)
            opcode, size = first & 0x0F, second & 0x7F
            if size == 126:
                size = struct.unpack(">H", self._read_exact(2))[0]
            elif size == 127:
                size = struct.unpack(">Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if second & 0x80 else None
            payload = self._read_exact(size)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise CDPError("the browser closed the connection")
            if opcode == 0x9:
                self._write_frame(0xA, payload)
                continue
            if opcode in (0x1, 0x0):
                parts.append(payload)
                if first & 0x80:
                    return json.loads(b"".join(parts).decode("utf-8"))
            # Pongs and binary frames carry nothing here.

    # Protocol

    def send(self, method: str, params: Optional[dict] = None, session_id: Optional[str] = None) -> dict:
        self._next_id += 1
        message: dict[str, Any] = {"id": self._next_id, "method": method, "params": params or {}}
        if session_id:
            message["sessionId"] = session_id
        self._write_frame(0x1, json.dumps(message).encode("utf-8"))
        while True:
            reply = self._read_message()
            if reply is None:
                continue
            if reply.get("id") == self._next_id:
                if "error" in reply:
                    raise CDPError(f"{method}: {reply['error'].get('message', 'failed')}")
                return reply.get("result") or {}
            if "method" in reply:
                self._events.append(reply)

    def next_event(self, timeout: float) -> Optional[dict]:
        if self._events:
            return self._events.pop(0)
        self._sock.settimeout(timeout)
        try:
            return self._read_message()
        except (socket.timeout, TimeoutError):
            return None

    def close(self) -> None:
        with _suppressed():
            self._write_frame(0x8, b"")
        with _suppressed():
            self._sock.close()


class _suppressed:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return True


# ── Authenticator ────────────────────────────────────────────────────────────────────────────────────────────────


AUTHENTICATOR = {
    "protocol": "ctap2",
    "transport": "internal",
    "hasResidentKey": True,
    "hasUserVerification": True,
    "isUserVerified": True,
    "automaticPresenceSimulation": True,
}


def pick_page(targets: Iterable[dict], host: str) -> Optional[dict]:
    """The tab to put the authenticator on: one on the site, else the only web page open."""
    pages = [t for t in targets if t.get("type") == "page" and str(t.get("url") or "").startswith(("http://", "https://"))]
    if host:
        on_site = [t for t in pages if serves(host, host_of(t["url"])) or serves(host_of(t["url"]), host)]
        return on_site[0] if on_site else None
    return pages[0] if len(pages) == 1 else None


class Authenticator:
    """A virtual authenticator on one tab, held open on a thread until ``deadline``."""

    def __init__(self, connection: CDPConnection, store: PasskeyStore, page: dict, hold: float) -> None:
        self._cdp = connection
        self._store = store
        self.page_url = str(page.get("url") or "")
        self.deadline = _now() + hold
        self._stop = threading.Event()
        attached = self._cdp.send("Target.attachToTarget", {"targetId": page["targetId"], "flatten": True})
        self._session = attached["sessionId"]
        self._cdp.send("WebAuthn.enable", {"enableUI": False}, self._session)
        made = self._cdp.send("WebAuthn.addVirtualAuthenticator", {"options": AUTHENTICATOR}, self._session)
        self._authenticator = made["authenticatorId"]
        self.loaded = 0
        for item in store.for_host(host_of(self.page_url)):
            credential = {"credentialId": item["id"], "isResidentCredential": True, "rpId": item["rp_id"],
                          "privateKey": item["private_key"], "signCount": int(item.get("sign_count") or 0)}
            if item.get("user_handle"):
                credential["userHandle"] = item["user_handle"]
            try:
                self._cdp.send("WebAuthn.addCredential", {"authenticatorId": self._authenticator, "credential": credential},
                               self._session)
                self.loaded += 1
            except CDPError:
                logger.warning("Postal: a passkey for %s could not be loaded", item.get("rp_id"))
        self.thread = threading.Thread(target=self._watch, name="postal-passkeys", daemon=True)
        self.thread.start()

    def extend(self, hold: float) -> None:
        self.deadline = max(self.deadline, _now() + hold)

    def stop(self) -> None:
        self._stop.set()

    def _watch(self) -> None:
        try:
            while not self._stop.is_set() and _now() < self.deadline:
                event = self._cdp.next_event(timeout=1.0)
                if not event:
                    continue
                method, params = event.get("method"), event.get("params") or {}
                if params.get("authenticatorId") not in (None, self._authenticator):
                    continue
                if method == "WebAuthn.credentialAdded":
                    saved = self._store.add(params.get("credential") or {})
                    if saved:
                        logger.info("Postal: Hermes made a passkey for %s", saved["site"])
                elif method == "WebAuthn.credentialAsserted":
                    self._store.used(params.get("credential") or {})
                elif method == "Target.detachedFromTarget" and params.get("sessionId") == self._session:
                    return
        except CDPError:
            pass
        except Exception:  # never into the agent's turn
            logger.warning("Postal: the passkey authenticator stopped", exc_info=True)
        finally:
            with _suppressed():
                self._cdp.send("WebAuthn.removeVirtualAuthenticator", {"authenticatorId": self._authenticator}, self._session)
            self._cdp.close()


def _cdp_url_for(task_id: Optional[str]) -> str:
    from browser.session import session_for_task

    return str((session_for_task(task_id) or {}).get("cdp_url") or "")


class Passkeys:
    """The tool and the app's view of Hermes's passkeys."""

    def __init__(self, store: Optional[PasskeyStore] = None, cdp_url: Callable[[Optional[str]], str] = _cdp_url_for,
                 connect: Callable[[str], CDPConnection] = CDPConnection, hold: float = HOLD_SECONDS) -> None:
        self.store = store or PasskeyStore()
        self._cdp_url = cdp_url
        self._connect = connect
        self._hold = hold
        self._held: dict[str, Authenticator] = {}
        self._lock = threading.Lock()

    def ready(self, site: str, task_id: Optional[str]) -> dict:
        host = host_of(site)
        try:
            url = self._cdp_url(task_id)
        except Exception:
            url = ""
        if not url:
            return {"ok": False, "error": "no_browser", "message": "Open the site in the browser first, then call this again."}
        key = task_id or "default"
        with self._lock:
            held = self._held.get(key)
            if held and held.thread.is_alive() and (not host or serves(host, host_of(held.page_url)) or serves(host_of(held.page_url), host)):
                held.extend(self._hold)
                return self._answer(held, host)
            if held:
                held.stop()
        connection = None
        try:
            connection = self._connect(url)
            targets = connection.send("Target.getTargets").get("targetInfos") or []
            page = pick_page(targets, host)
            if page is None:
                connection.close()
                return {"ok": False, "error": "no_page",
                        "message": f"No tab is open on {host}." if host else "Say which site: several tabs are open."}
            held = Authenticator(connection, self.store, page, self._hold)
        except Exception as error:
            if connection is not None:
                connection.close()
            logger.warning("Postal: could not put a passkey authenticator on the page", exc_info=True)
            return {"ok": False, "error": "unavailable", "message": str(error)[:300]}
        with self._lock:
            self._held[key] = held
        return self._answer(held, host)

    def _answer(self, held: Authenticator, host: str) -> dict:
        site = host or host_of(held.page_url)
        return {
            "ok": True,
            "site": site,
            "passkeys": held.loaded,
            "ready_for_seconds": max(0, int(held.deadline - _now())),
            "next": ("Use the site's passkey sign-in now; it completes without any prompt." if held.loaded
                     else "Hermes has no passkey here yet. Choose the site's option to create a passkey now; it is saved for Hermes."),
        }

    def tool(self, args: dict, task_id: Optional[str] = None, **_: Any) -> str:
        action = args.get("action")
        if action == "ready":
            answer = self.ready(str(args.get("site") or ""), task_id)
        elif action == "list":
            host = host_of(str(args.get("site") or ""))
            items = self.store.listing()
            answer = {"ok": True, "passkeys": [i for i in items if not host or serves(i["site"] or "", host)]}
        elif action == "forget":
            answer = {"ok": self.store.remove(str(args.get("id") or ""))}
        else:
            answer = {"ok": False, "error": "invalid_params", "field": "action"}
        return json.dumps(answer, ensure_ascii=False)

    # RPC for the app

    def rpc_list(self, params: dict, **_: Any) -> dict:
        try:
            return {"passkeys": self.store.listing()}
        except Exception as error:
            return {"ok": False, "error": "unavailable", "message": str(error)[:300]}

    def rpc_remove(self, params: dict, **_: Any) -> dict:
        item = params.get("id")
        if not isinstance(item, str) or not item:
            return {"ok": False, "error": "invalid_params", "field": "id"}
        return {"ok": self.store.remove(item)}


SCHEMA = {
    "name": TOOL_NAME,
    "description": (
        "Hermes's own passkeys, for signing in to sites in the browser without a password. Call with action "
        "'ready' and the site just before choosing a site's passkey option, to create one or to sign in with one: "
        "the next passkey request on that tab completes on its own, and a new passkey is saved for you. Prefer a "
        "passkey to a password whenever a site offers one. 'list' shows the passkeys you have; 'forget' removes one."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["ready", "list", "forget"]},
            "site": {"type": "string", "description": "ready, list: the site, such as 'github.com' or the page's address."},
            "id": {"type": "string", "description": "forget: the passkey's id, from list."},
        },
        "required": ["action"],
    },
}

_passkeys: Optional[Passkeys] = None


def register(ctx: Any) -> None:
    """Offers the tool to the agent and the list to the app."""
    global _passkeys
    _passkeys = Passkeys()
    ctx.register_tool(name=TOOL_NAME, toolset="postal", schema=SCHEMA, handler=_passkeys.tool,
                      description=SCHEMA["description"], emoji="🔑")
    ctx.register_rpc("passkeys.list", _passkeys.rpc_list)
    ctx.register_rpc("passkeys.remove", _passkeys.rpc_remove)
