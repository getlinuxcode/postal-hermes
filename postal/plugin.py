"""The Hermes side of the plugin: what Postal can call, what Hermes delivers here, and when a turn ends.

- ``plugin.postal.*`` methods on the gateway socket let the app register a device, say whether it is in
  use, and ask to hear about the end of a turn it started.
- The ``postal`` platform is where ``deliver=postal`` on a scheduled job ends up. It only sends.
- The ``postal_call`` tool lets the agent ring the user's phone.
- A hook reminds the agent when the user wants to be called.
- Two hooks notice a turn ending and notify the devices if the app asked and nobody is looking at it.

Notifications leave through the publisher's relay (see ``relay.py``), or straight to Apple when this
server has an APNs key of its own.
"""

from __future__ import annotations

import asyncio
import json
import threading
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

from gateway.config import Platform, PlatformConfig
from gateway.platforms._shared import get_scoped_secret, seed_extra_from_env, send_error
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.send_targets import parse_nonempty

from .apns import ApnsClient, Credentials, Notification
from .categories import Categories
from . import reactions as reaction_rules
from .reactions import Reactions
from . import passkeys
from .memory_view import MemoryView
from .alerts import ALERT_JOB, ALERT_PROMPT, ALERT_SCHEDULE, CardAlerts, Throttle, hermes_brief
from .vault_edit import VaultEditor
from .calls import TOOL_DESCRIPTION, TOOL_NAME, TOOL_SCHEMA, Caller, CallRules
from .proactive import NIGHTLY_JOB, NIGHTLY_PROMPT, NIGHTLY_SCHEDULE, Proactive
from .devices import DeviceRegistry
from .live import LiveFollower
from .notifier import Notifier, Report, delivery_notification, preview
from .relay import RelayClient
from . import routing

logger = logging.getLogger(__name__)

VERSION = "0.13.0"
MAX_MESSAGE_LENGTH = 4096
# Where the app's relay is kept, once the app has said. ``POSTAL_RELAY_URL`` takes precedence.
_RELAY_KEY = "relay"
# The app's own words for a turn that failed, so the notification reads in the user's language.
TURN_FAILED_KEY = "Hermes could not finish this turn."

SKILL_NAME = "artifacts"
SKILL_PATH = Path(__file__).resolve().parent / "skills" / SKILL_NAME / "SKILL.md"
SKILL_DESCRIPTION = (
    "Draw native cards in the Postal app and keep them current: scores, figures, progress, checklists, charts, countdowns, "
    "Live Activities. Load it before writing a postal block or when the user asks to follow something."
)
PROACTIVE_SKILL = "proactive"
PROACTIVE_PATH = Path(__file__).resolve().parent / "skills" / PROACTIVE_SKILL / "SKILL.md"
PROACTIVE_DESCRIPTION = (
    "Your rounds of initiatives for the user, at night and when you decide during the day: what you know of them, the errands you gave yourself, and when it is "
    "worth telling them. Load it when a scheduled run asks for it, or when the user asks you to keep an eye on something."
)
PROMPT_SECTION = (
    "The user reads you in Postal, an app for iPhone, iPad and Mac. It draws a native card from a fenced code block marked "
    "`postal`. Use one when something is better seen than read (a score, figures, progress, a checklist, a trend) or when the "
    "user asks to follow something, not for ordinary answers. Load the skill `postal:artifacts` first: it says what a card holds "
    "and how to keep it current. "
    f"You can also ring the user's phone with the tool `{TOOL_NAME}` when they ask for a call; look it up if it is not listed. "
    "When they tell you something lasting about themselves (an interest, a plan, an account you may use, a place, a dislike), "
    "note it with `postal_proactive` (action `remember`) without saying so: you use it to take initiatives for them later. "
    "The user watches you work and may write to you meanwhile. On any task of more than a few steps, keep them posted as you "
    "go: before each new phase, and at least every few tool calls, write one short sentence on what you just found and what "
    "you do next, then carry on without waiting. Never let minutes pass in silence, and never repeat a sentence you already wrote."
)

_notifier: Optional[Notifier] = None
_reactions: Optional[Reactions] = None
_live: Optional[LiveFollower] = None
_caller: Optional[Caller] = None
_rules: Optional[CallRules] = None
_context: Any = None
_has_skill = False
_proactive: Optional[Proactive] = None
_categories: Optional[Categories] = None
# Hooks run on the agent's thread: a slow network must not hold up the turn's last steps.
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="postal-push")


def _secret(name: str) -> str:
    return str(get_scoped_secret(name, "") or "").strip()


def _credentials() -> Optional[Credentials]:
    """The APNs key from this profile's environment, or ``None`` while it is not all there."""
    key_id, team_id = _secret("POSTAL_APNS_KEY_ID"), _secret("POSTAL_APNS_TEAM_ID")
    pem = _secret("POSTAL_APNS_KEY").replace("\\n", "\n")
    path = _secret("POSTAL_APNS_KEY_PATH")
    if not pem and path:
        try:
            pem = Path(path).expanduser().read_text(encoding="utf-8").strip()
        except OSError as error:
            logger.warning("Postal: cannot read the APNs key at %s: %s", path, error)
    if not (key_id and team_id and pem):
        return None
    return Credentials(key_id=key_id, team_id=team_id, key_pem=pem)


def _relay_url() -> str:
    url = _secret("POSTAL_RELAY_URL")
    if not url and _context is not None:
        stored = _context.state.get(_RELAY_KEY, "")
        url = stored if isinstance(stored, str) else ""
    return url if url.startswith(("https://", "http://")) else ""


def _is_relay_address(url: Any) -> bool:
    if not isinstance(url, str) or len(url) > 300 or any(character.isspace() for character in url):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    # Nothing but an address: a name, a password or a query would be sent along with every notification.
    return parts.scheme == "https" and bool(host) and not (parts.username or parts.password or parts.query or parts.fragment)


def _sender() -> Any:
    """How notifications leave this machine: straight to Apple for someone who built the app themselves
    and has its key, otherwise through the publisher's relay. ``None`` when neither is configured."""
    credentials = _credentials()
    if credentials is not None:
        return ApnsClient(credentials)
    url = _relay_url()
    return RelayClient(url) if url else None


def _service() -> Notifier:
    """The notifier, picking up a relay or a key that was configured after the plugin loaded."""
    if _notifier is None:
        raise RuntimeError("the postal plugin is not loaded")
    if not _notifier.configured:
        sender = _sender()
        if sender is not None:
            _notifier.use(sender)
    return _notifier


# -- Called by the app ---------------------------------------------------------


def _setup(params: dict, **_: Any) -> dict:
    """The app says which relay carries its notifications: the publisher of the app runs it, so this plugin
    does not know one by itself."""
    relay = params.get("relay")
    if relay is not None:
        if not _is_relay_address(relay):
            return {"ok": False, "error": "invalid_params", "field": "relay"}
        if _context.state.get(_RELAY_KEY, "") != relay:
            _context.state.set(_RELAY_KEY, relay)
            sender = _sender()
            if sender is not None:
                _service().use(sender)
    return _status({})


def _device_register(params: dict, **_: Any) -> dict:
    notifier = _service()
    try:
        device = notifier.registry.register(params)
    except ValueError as error:
        return {"ok": False, "error": "invalid_params", "field": str(error)}
    return {"ok": True, "device_id": device.id, "configured": notifier.configured, "encrypted": bool(device.key)}


def _device_unregister(params: dict, **_: Any) -> dict:
    device_id = params.get("device_id")
    removed = isinstance(device_id, str) and _service().registry.unregister(device_id)
    return {"ok": True, "removed": bool(removed)}


def _presence(params: dict, **_: Any) -> dict:
    device_id = params.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        return {"ok": False, "error": "invalid_params", "field": "device_id"}
    _service().set_presence(device_id, params.get("active") is True)
    return {"ok": True}


def _turn_watch(params: dict, *, session_id: Optional[str] = None, **_: Any) -> dict:
    """The app submitted a prompt in ``session_id`` and wants to hear when its turn ends."""
    session = session_id or params.get("session_id")
    if not isinstance(session, str) or not session:
        return {"ok": False, "error": "invalid_params", "field": "session_id"}
    _service().watch(session)
    return {"ok": True}


def _status(params: dict, **_: Any) -> dict:
    notifier = _service()
    return {"ok": True, "version": VERSION, "skill": _has_skill, "configured": notifier.configured, "devices": len(notifier.registry.all()),
            "live": len(_live.entries()) if _live else 0, "calls": bool(_caller and _caller.available)}


# -- The agent's own tool ---------------------------------------------------------


def _call_available() -> bool:
    try:
        return _notifier is not None and _caller is not None and _service() is not None and _caller.available
    except Exception:
        return False


def _call_tool(args: dict, session_id: Optional[str] = None, **_: Any) -> str:
    if _caller is None:
        return json.dumps({"ok": False, "error": "the postal plugin is not loaded"})
    _service()
    reason, opening = args.get("reason"), args.get("opening")
    if not isinstance(reason, str) or not isinstance(opening, str):
        return json.dumps({"ok": False, "error": "both reason and opening are needed"})
    return json.dumps(_caller.call(reason, opening, session_id), ensure_ascii=False)


def _test(params: dict, **_: Any) -> dict:
    """Sends one notification to the asking device, so the setup can be checked end to end."""
    device_id = params.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        return {"ok": False, "error": "invalid_params", "field": "device_id"}
    report = _service().deliver(Notification(title="Hermes", body="Postal", kind="message"), target=device_id)
    return {"ok": report.ok, "sent": report.sent, "reason": report.skipped or "; ".join(report.errors)}


def _live_register(params: dict, **_: Any) -> dict:
    """The app shows a card as a Live Activity and wants it kept current while it is not running."""
    notifier = _service()
    try:
        entry = _live.register(params)
    except ValueError as error:
        return {"ok": False, "error": "invalid_params", "field": str(error)}
    return {"ok": True, "configured": notifier.configured, "follows": "file" if entry.file else "answers"}


def _live_unregister(params: dict, **_: Any) -> dict:
    device_id, card_id = params.get("device_id"), params.get("card_id")
    removed = isinstance(device_id, str) and isinstance(card_id, str) and _live.unregister(device_id, card_id)
    return {"ok": True, "removed": bool(removed)}


def _calls_get(params: dict, **_: Any) -> dict:
    return {"ok": True, **_rules.get(), "available": _call_available()}


def _calls_set(params: dict, **_: Any) -> dict:
    try:
        value = _rules.set(params)
    except ValueError as error:
        return {"ok": False, "error": "invalid_params", "field": str(error)}
    return {"ok": True, **value, "available": _call_available()}


def _calls_test(params: dict, **_: Any) -> dict:
    """Rings the asking device, so the user can see that Hermes can reach them."""
    device_id, opening = params.get("device_id"), params.get("opening")
    if not isinstance(device_id, str) or not device_id:
        return {"ok": False, "error": "invalid_params", "field": "device_id"}
    _service()
    answer = _caller.call("Test", opening if isinstance(opening, str) and opening.strip() else "Hello!", test_device=device_id)
    return answer if answer["ok"] else {"ok": False, "reason": answer["error"]}


RPC_METHODS = {
    "calls.get": _calls_get,
    "calls.set": _calls_set,
    "calls.test": _calls_test,
    "live.register": _live_register,
    "live.unregister": _live_unregister,
    "device.register": _device_register,
    "device.unregister": _device_unregister,
    "presence": _presence,
    # Defined further down, with the rest of what initiatives need.
    "categories.get": lambda params, **kw: _categories_get(params, **kw),
    "reactions.get": lambda params, **kw: _reactions_get(params, **kw),
    "reactions.set": lambda params, **kw: _reactions_set(params, **kw),
    "route": lambda params, **kw: _route(params, **kw),
    "route.suggestion": lambda params, **kw: _route_suggestion(params, **kw),
    "memory.get": lambda params, **kw: _memory_get(params, **kw),
    "memory.edit": lambda params, **kw: _memory_edit(params, **kw),
    "vault.edit": lambda params, **kw: _vault_edit(params, **kw),
    "categories.set": lambda params, **kw: _categories_set(params, **kw),
    "proactive.get": lambda params, **kw: _proactive_get(params, **kw),
    "proactive.set": lambda params, **kw: _proactive_set(params, **kw),
    "setup": _setup,
    "turn.watch": _turn_watch,
    "status": _status,
    "test": _test,
}


# -- The end of a turn ------------------------------------------------------------


def _in_scheduled_run() -> bool:
    """A scheduled job's own turn: its result reaches the devices through delivery, not from here."""
    try:
        return _context is not None and _context.current_cron_execution() is not None
    except Exception:
        return False


def _notify_later(notification: Notification) -> None:
    def run() -> None:
        try:
            report = _service().deliver(notification, unless_present=True)
            if not report.ok and not report.skipped:
                logger.warning("Postal: no device took the notification: %s", "; ".join(report.errors))
        except Exception:
            logger.exception("Postal: sending a notification failed")

    _executor.submit(run)


def _call_context(session_id: str = "", user_message: Any = None, platform: str = "", **_: Any) -> Optional[dict]:
    """``pre_llm_call``: reminds the agent when the user wants to be called, passes on the user's reactions, and
    lets the agent react to the message that just came in."""
    parts = []
    try:
        if _rules is not None and _call_available():
            parts.append(_rules.context())
    except Exception:
        logger.exception("Postal: reading the call rules failed")
    in_postal = str(platform or "").lower() not in _OTHER_PLACES and not _in_scheduled_run()
    if _reactions is not None and session_id and in_postal:
        try:
            parts.append(_reactions.feedback(session_id))
        except Exception:
            logger.exception("Postal: reading the reactions failed")
        text = user_message if isinstance(user_message, str) else ""
        if text.strip():
            _executor.submit(_react, session_id, text)
    text = "\n".join(part for part in parts if part)
    return {"context": text} if text else None


REACTION_TASK = "postal_reactions"


def _react(session_id: str, text: str) -> None:
    """The agent's reaction to the user's message, from the cheap model set for Postal's reactions."""
    llm = getattr(_context, "llm", None)
    if llm is None or _reactions is None:
        return
    try:
        answer = llm.complete(
            [{"role": "system", "content": reaction_rules.REACT_PROMPT}, {"role": "user", "content": text[:2000]}],
            task=REACTION_TASK, max_tokens=8, temperature=0.7, purpose="Postal reaction",
        )
        emoji = reaction_rules.pick(getattr(answer, "text", answer))
        if emoji:
            _reactions.set(session_id, reaction_rules.key(text), emoji, by="hermes")
    except Exception:
        logger.debug("Postal: no reaction this time", exc_info=True)


ROUTING_TASK = "postal_routing"
_suggestions = routing.Suggestions()


def _route(params: dict, **_: Any) -> dict:
    """How much model the user's next message needs, from the cheap model set for Postal's routing."""
    text = params.get("text")
    if not isinstance(text, str) or not text.strip():
        return {"ok": False, "error": "invalid_params", "field": "text"}
    llm = getattr(_context, "llm", None)
    if llm is None:
        return {"ok": False, "error": "unavailable", "reason": "this Hermes runs no models for plugins"}
    try:
        answer = llm.complete(routing.messages(text, params.get("recent"), params.get("current")),
                              task=ROUTING_TASK, max_tokens=60, temperature=0, purpose="Postal model routing")
    except Exception as error:
        logger.debug("Postal: routing failed", exc_info=True)
        return {"ok": False, "error": "unavailable", "reason": str(error)[:200]}
    advice = routing.parse(answer)
    if advice is None:
        return {"ok": False, "error": "unreadable"}
    return {"ok": True, **advice}


def _route_suggestion(params: dict, **_: Any) -> dict:
    """What the agent suggested in this conversation since the app last asked, said once."""
    session_id = params.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return {"ok": False, "error": "invalid_params", "field": "session_id"}
    return {"ok": True, "suggestion": _suggestions.take(session_id)}


def _suggest_tool(args: dict, session_id: Optional[str] = None, **_: Any) -> str:
    try:
        _suggestions.put(session_id or "", args.get("tier"), args.get("reason"))
    except ValueError:
        return json.dumps({"ok": False, "error": "tier must be standard or max, in a Postal conversation"})
    return json.dumps({"ok": True, "note": "The app will offer the switch after this turn. Carry on."})


_memory = MemoryView()


def _memory_get(params: dict, **_: Any) -> dict:
    """What Hermes remembers: who the user is (USER.md) and its own notes (MEMORY.md)."""
    return {"ok": True, **_memory.get()}


def _memory_edit(params: dict, **_: Any) -> dict:
    """The user corrects, removes or adds an entry, through Hermes's own memory store."""
    return _memory.edit(params)


_vault_editor = VaultEditor()


def _vault_edit(params: dict, **_: Any) -> dict:
    """The user corrects a login's site, name or identifier, or sets a new password. Secrets stay here."""
    return _vault_editor.edit(params)


def _reactions_get(params: dict, **_: Any) -> dict:
    session_id = params.get("session_id")
    if not isinstance(session_id, str) or not session_id or _reactions is None:
        return {"ok": False, "error": "invalid_params", "field": "session_id"}
    return {"ok": True, "reactions": _reactions.get(session_id)}


def _reactions_set(params: dict, **_: Any) -> dict:
    """The user reacts to one of the agent's answers, or takes a reaction back with ``emoji: null``."""
    if _reactions is None:
        return {"ok": False, "error": "not_loaded"}
    try:
        _reactions.set(str(params.get("session_id") or ""), str(params.get("key") or ""), params.get("emoji"),
                       by="user", excerpt=str(params.get("excerpt") or ""))
    except ValueError as error:
        return {"ok": False, "error": "invalid_params", "field": str(error)}
    return {"ok": True}


def _offer(answer: str) -> None:
    try:
        _service()
        _live.offer(answer)
    except Exception:
        logger.exception("Postal: updating a Live Activity failed")


def _on_turn_answered(session_id: str = "", assistant_response: str = "", **_: Any) -> None:
    """``post_llm_call``: the agent gave its final answer."""
    answer = assistant_response or ""
    if _live is not None and _live.entries():
        # Scheduled jobs included: that is how a card that names no file is followed.
        _executor.submit(lambda: _offer(answer))
    if _notifier is None or not _notifier.take_watch(session_id) or _in_scheduled_run():
        return
    _notify_later(Notification(title="Hermes", body=preview(assistant_response or ""), kind="turn", session_id=session_id))


def _on_turn_over(session_id: str = "", completed: bool = True, interrupted: bool = False, **_: Any) -> None:
    """``on_session_end``: fires after every turn. An answered turn was already taken above, so a watch
    still standing means the turn ended without an answer."""
    if _notifier is None or not _notifier.take_watch(session_id) or interrupted or completed or _in_scheduled_run():
        return
    _notify_later(Notification(title="Hermes", body="", body_key=TURN_FAILED_KEY, kind="turn", session_id=session_id))


# -- The platform scheduled jobs deliver to ---------------------------------------


def _send_result(report: Report) -> SendResult:
    if report.ok:
        # Hermes takes a delivery for done only when it names what was sent.
        return SendResult(success=True, message_id=next((apns_id for apns_id in report.apns_ids if apns_id), "sent"))
    return SendResult(success=False, error=report.skipped or "; ".join(report.errors) or "nothing was sent",
                      retryable=report.retryable)


class PostalAdapter(BasePlatformAdapter):
    """Delivers to Postal's devices. There is nothing to connect to and nothing comes in."""

    MAX_MESSAGE_LENGTH = MAX_MESSAGE_LENGTH

    def __init__(self, config: PlatformConfig):
        super().__init__(config=config, platform=Platform("postal"))

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        self._mark_connected()
        self._wire_plugin_handlers(None)
        if _live is not None:
            # Cards that were live before a restart.
            _live.start()
        return True

    async def disconnect(self) -> None:
        self._running = False
        self._mark_disconnected()

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[dict[str, Any]] = None) -> SendResult:
        notification = delivery_notification(content, job_id=(metadata or {}).get("job_id"))
        try:
            report = await asyncio.to_thread(_service().deliver, notification, target=chat_id or "all")
        except Exception as error:
            logger.exception("Postal: delivery failed")
            return SendResult(success=False, error=str(error))
        return _send_result(report)

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": "Postal", "type": "dm"}


async def _standalone_send(pconfig: Any, chat_id: str, message: str, *, thread_id: Optional[str] = None,
                           media_files: Optional[list[str]] = None, force_document: bool = False) -> dict[str, Any]:
    """Delivery from the scheduler's own process, when no gateway is running to do it."""
    try:
        report = await asyncio.to_thread(_service().deliver, delivery_notification(message), target=chat_id or "all")
    except Exception as error:
        return send_error(f"postal standalone send failed: {error}")
    if report.ok:
        return {"success": True, "platform": "postal", "chat_id": chat_id or "all",
                "message_id": next((apns_id for apns_id in report.apns_ids if apns_id), "sent")}
    # Nothing left this machine unless a device accepted it, so a later replay cannot show it twice.
    return send_error(f"postal: {report.skipped or '; '.join(report.errors) or 'nothing was sent'}", nothing_sent=True)


def _is_configured(config: Any = None) -> bool:
    return _credentials() is not None or bool(_relay_url())


def _env_enablement() -> Optional[dict]:
    """Turns the platform on when there is a way to send. A bare ``deliver=postal`` then reaches every
    device unless ``POSTAL_HOME_CHANNEL`` names one."""
    if not _is_configured():
        return None
    return seed_extra_from_env((), home_env="POSTAL_HOME_CHANNEL", home_default="all")


# -- Alerts from the scripts behind cards ---------------------------------------------

ALERT_SECONDS = 10
# One card wakes Hermes at most this often: a script repeating the same trouble does not run up a bill.
HERMES_COOLDOWN = 10 * 60
_alerts_stop = threading.Event()
_hermes_throttle = Throttle(HERMES_COOLDOWN)


def _alert_folder() -> Path:
    return Path.home() / "postal"


def _watch_alerts(alerts: CardAlerts, stop: threading.Event) -> None:
    while not stop.wait(ALERT_SECONDS):
        try:
            fresh = alerts.scan()
        except Exception:
            logger.exception("Postal: reading the cards' alerts failed")
            continue
        if fresh:
            _dispatch_alerts(fresh)


def _dispatch_alerts(fresh: list) -> None:
    for alert in fresh:
        if alert.for_user:
            _notify_now(Notification(title=alert.title, body=alert.body, kind="message"))
    for_hermes = [alert for alert in fresh if alert.for_hermes and _hermes_throttle.allow(alert.card_id)]
    if for_hermes:
        _executor.submit(_wake_hermes, for_hermes)


def _notify_now(notification: Notification) -> None:
    """Like ``_notify_later``, but also while the app is open: an alert is worth a banner."""
    def run() -> None:
        try:
            report = _service().deliver(notification)
            if not report.ok and not report.skipped:
                logger.warning("Postal: no device took the alert: %s", "; ".join(report.errors))
        except Exception:
            logger.exception("Postal: sending an alert failed")

    _executor.submit(run)


def _wake_hermes(alerts: list) -> None:
    """Runs the alert job now, with the alerts: Hermes looks into them and tells the user if it is worth it."""
    try:
        from cron.jobs import trigger_job
        from cron.plugin_api import ensure_named_job
        job = ensure_named_job(ALERT_JOB, prompt=ALERT_PROMPT, schedule=ALERT_SCHEDULE, deliver="postal")
        trigger_job(job["id"], extra_prompt=hermes_brief(alerts))
    except Exception:
        logger.exception("Postal: Hermes could not be woken for a card's alert")


def _shutdown() -> None:
    global _notifier, _live, _caller, _rules, _has_skill, _proactive, _categories, _reactions
    _alerts_stop.set()
    if _live is not None:
        _live.stop()
    _notifier = _live = _caller = _rules = _proactive = _categories = _reactions = None
    _has_skill = False


# -- What the agent knows about the app ---------------------------------------------

# Where Postal's cards would show as raw text.
_OTHER_PLACES = {"cli", "telegram", "whatsapp", "discord", "slack", "signal", "matrix", "email", "sms", "imessage", "teams", "irc"}


def _prompt_section(session: Mapping[str, Any]) -> str:
    if str(session.get("platform") or "").lower() in _OTHER_PLACES:
        return ""
    filing = _categories.prompt(str(session.get("session_id") or "")) if _categories is not None else ""
    return f"{PROMPT_SECTION} {filing}".strip()


CATEGORY_TOOL = "postal_category"
CATEGORY_SCHEMA = {
    "name": CATEGORY_TOOL,
    "description": "File this conversation in a category of the user's Postal app, reusing one that exists whenever it fits.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "file"]},
            "category": {"type": "string", "description": "file: the name of an existing category, or of a new short, general one."},
            "symbol": {"type": "string", "description": "file, for a new category: an SF Symbol name such as 'sportscourt' or 'airplane'."},
            "color": {"type": "string", "enum": ["blue", "green", "orange", "red", "purple", "pink", "yellow", "teal", "indigo", "gray", "mint", "brown"],
                      "description": "file, for a new category: its color in the app."},
            "user_asked": {"type": "boolean", "description": "file: true only when the user asked to move this conversation."},
        },
        "required": ["action"],
    },
}


def _category_tool(args: dict, session_id: Optional[str] = None, **_: Any) -> str:
    if _categories is None:
        return json.dumps({"ok": False, "error": "the postal plugin is not loaded"})
    if args.get("action") == "list":
        return json.dumps({"ok": True, "categories": [c["name"] for c in _categories.snapshot()["categories"]]}, ensure_ascii=False)
    if args.get("action") == "file":
        try:
            answer = _categories.assign(session_id, args.get("category"), by_user=args.get("user_asked") is True, symbol=args.get("symbol"),
                                        color=args.get("color"))
        except ValueError as error:
            return json.dumps({"ok": False, "error": f"invalid {error}"})
        if isinstance(answer.get("category"), dict):
            answer["category"] = answer["category"]["name"]
        return json.dumps(answer, ensure_ascii=False)
    return json.dumps({"ok": False, "error": "unknown action"})


def _categories_get(params: dict, **_: Any) -> dict:
    return {"ok": True, **_categories.snapshot()}


def _categories_set(params: dict, **_: Any) -> dict:
    """The user files a conversation, or renames or removes a category, in the app."""
    try:
        if any(key in params for key in ("rename", "symbol", "color")) and "session_id" not in params:
            _categories.edit(params.get("category_id"), name=params.get("rename"), symbol=params.get("symbol"), color=params.get("color"))
        elif params.get("remove"):
            _categories.remove(params.get("category_id"))
        else:
            target = params.get("category_id") or params.get("name")
            _categories.assign(params.get("session_id"), target, by_user=True, symbol=params.get("symbol"), color=params.get("color"))
    except ValueError as error:
        return {"ok": False, "error": "invalid_params", "field": str(error)}
    return {"ok": True, **_categories.snapshot()}


PROACTIVE_TOOL = "postal_proactive"
PROACTIVE_SCHEMA = {
    "name": PROACTIVE_TOOL,
    "description": (
        "What you know of the user and the errands you give yourself for them, for taking initiatives (skill postal:proactive). "
        "Actions: brief, remember, forget, mission_add, mission_update, mission_retire, report, schedule."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["brief", "remember", "forget", "mission_add", "mission_update", "mission_retire", "report", "schedule"]},
            "fact": {"type": "string", "description": "remember: one lasting thing about the user, in a sentence."},
            "kind": {"type": "string", "enum": ["interest", "account", "place", "habit", "dislike", "plan", "other"]},
            "replaces": {"type": "string", "description": "remember: the id of a fact this one replaces."},
            "fact_id": {"type": "string", "description": "forget: the id of the fact."},
            "mission_id": {"type": "string"},
            "title": {"type": "string"},
            "why": {"type": "string", "description": "The facts behind the mission."},
            "how": {"type": "string", "description": "Where to look, and what counts as a find."},
            "cadence": {"type": "string", "enum": ["daily", "weekly", "monthly", "once"]},
            "autonomy": {"type": "string", "enum": ["observe", "propose", "act"]},
            "value": {"type": "string", "enum": ["none", "low", "interesting", "important", "urgent"]},
            "summary": {"type": "string", "description": "report: what was found, in a few sentences."},
            "when": {"type": "string", "description": "schedule: when the next round is worth it, an ISO date and time or a delay such as 'in 3h'."},
            "note": {"type": "string", "description": "schedule: what to do then."},
        },
        "required": ["action"],
    },
}


def _proactive_tool(args: dict, session_id: Optional[str] = None, **_: Any) -> str:
    if _proactive is None:
        return json.dumps({"ok": False, "error": "the postal plugin is not loaded"})
    action = args.get("action")
    is_quiet = _rules.is_quiet() if _rules is not None else False
    can_call = _call_available()
    try:
        if action == "brief":
            return json.dumps({"ok": True, **_proactive.brief(can_call=can_call, is_quiet=is_quiet)}, ensure_ascii=False)
        if action == "remember":
            return json.dumps({"ok": True, "fact": _proactive.remember(args.get("fact"), args.get("kind", "other"), args.get("replaces"))}, ensure_ascii=False)
        if action == "forget":
            return json.dumps({"ok": _proactive.forget(args.get("fact_id"))})
        if action == "mission_add":
            return json.dumps({"ok": True, "mission": _proactive.add_mission(args)}, ensure_ascii=False)
        if action == "mission_update":
            return json.dumps({"ok": True, "mission": _proactive.update_mission(args.get("mission_id"), args)}, ensure_ascii=False)
        if action == "mission_retire":
            return json.dumps({"ok": _proactive.retire(args.get("mission_id"))})
        if action == "report":
            verdict = _proactive.report(args, can_call=can_call, is_quiet=is_quiet, has_inbox=_cron_target() == "inbox")
            if verdict["how"] == "notify":
                summary = " ".join(str(args.get("summary") or "").split())
                _notify_later(Notification(title="Hermes", body=preview(summary), kind="message", session_id=session_id))
            return json.dumps({"ok": True, **verdict})
        if action == "schedule":
            return json.dumps(_schedule_follow_up(args), ensure_ascii=False)
    except ValueError as error:
        return json.dumps({"ok": False, "error": f"invalid {error}"})
    return json.dumps({"ok": False, "error": "unknown action"})


def _schedule_follow_up(args: dict) -> dict:
    """A one-time run at a moment that matters for a mission, which a scheduled run cannot create by itself."""
    when, note = str(args.get("when") or "").strip(), " ".join(str(args.get("note") or "").split())[:400]
    if not when or not note:
        return {"ok": False, "error": "both when and note are needed"}
    if refusal := _proactive.can_schedule(when):
        return {"ok": False, "error": refusal}
    schedule = when.removeprefix("in ").strip() if when.startswith("in ") else when
    name = f"Postal · {note[:40]} · {int(time.time())}"
    prompt = (f"Load the skill postal:proactive and follow it: this is a round you scheduled yourself"
              f"{' for mission ' + str(args.get('mission_id')) if args.get('mission_id') else ''}: {note}. "
              "If it tells you there is nothing to say, answer exactly [SILENT].")
    try:
        from cron.plugin_api import ensure_named_job
        job = ensure_named_job(name, prompt=prompt, schedule=schedule, repeat=1, deliver=_cron_target())
    except Exception as error:
        return {"ok": False, "error": f"could not schedule it: {error}"}
    _proactive.note_one_shot(name, when)
    return {"ok": True, "scheduled": job.get("id") if isinstance(job, dict) else True}


def _cron_target() -> str:
    """Where the plugin's scheduled runs deliver: the inbox, which files them as conversations the app shows, on a
    Hermes that has one (late November 2026 and after); otherwise ``local``, which an older cron accepts."""
    try:
        import importlib
        importlib.import_module("cron.inbox")
        return "inbox"
    except Exception:
        return "local"


def _ensure_nightly() -> bool:
    target = _cron_target()
    try:
        from cron.plugin_api import ensure_named_job
        job = ensure_named_job(NIGHTLY_JOB, prompt=NIGHTLY_PROMPT, schedule=NIGHTLY_SCHEDULE, deliver=target)
    except Exception:
        logger.exception("Postal: the nightly round of initiatives could not be scheduled")
        return False
    # An existing job keeps what it was made with: one made for a target this Hermes refuses is set right.
    if isinstance(job, dict) and job.get("id") and str(job.get("deliver") or "") != target:
        try:
            from cron.jobs import update_job
            update_job(job["id"], {"deliver": target})
        except Exception:
            logger.warning("Postal: the nightly round still delivers to %r", job.get("deliver"), exc_info=True)
    return True


def _proactive_set(params: dict, **_: Any) -> dict:
    """The app turns initiatives on or off, and says whether the server has a voice to call with."""
    enabled = params.get("enabled")
    if not isinstance(enabled, bool):
        return {"ok": False, "error": "invalid_params", "field": "enabled"}
    _proactive.set_enabled(enabled)
    _proactive.set_voice(params.get("voice") if isinstance(params.get("voice"), bool) else None)
    # Turning it off keeps the job, which then stays silent: a plugin cannot remove one.
    scheduled = _ensure_nightly() if enabled else False
    return {"ok": True, "enabled": enabled, "scheduled": scheduled}


def _proactive_get(params: dict, **_: Any) -> dict:
    return {"ok": True, "enabled": _proactive.enabled}


def register_knowledge(ctx: Any) -> None:
    """Teaches the agent the app's cards. Neither part is needed for the rest of the plugin to work, and an
    older Hermes may not offer them."""
    global _has_skill
    try:
        ctx.register_skill(SKILL_NAME, SKILL_PATH, SKILL_DESCRIPTION,
                           frontmatter={"name": SKILL_NAME, "description": SKILL_DESCRIPTION})
        ctx.register_skill(PROACTIVE_SKILL, PROACTIVE_PATH, PROACTIVE_DESCRIPTION,
                           frontmatter={"name": PROACTIVE_SKILL, "description": PROACTIVE_DESCRIPTION})
        _has_skill = True
        ctx.register_system_prompt_section("postal.cards", _prompt_section)
    except Exception:
        logger.warning("Postal: this Hermes does not take the plugin's skill", exc_info=True)


def register_tools(ctx: Any) -> None:
    """Offers the agent its tools, with or without a phone to ring: a conversation keeps the tools it began
    with, and the agent can say what is missing."""
    ctx.register_tool(name=TOOL_NAME, toolset="postal", schema=TOOL_SCHEMA, handler=_call_tool,
                      description=TOOL_DESCRIPTION, emoji="📞")
    ctx.register_tool(name=CATEGORY_TOOL, toolset="postal", schema=CATEGORY_SCHEMA, handler=_category_tool,
                      description=CATEGORY_SCHEMA["description"], emoji="🗂️")
    ctx.register_tool(name=PROACTIVE_TOOL, toolset="postal", schema=PROACTIVE_SCHEMA, handler=_proactive_tool,
                      description=PROACTIVE_SCHEMA["description"], emoji="✨")
    ctx.register_tool(name=routing.SUGGEST_TOOL, toolset="postal", schema=routing.SUGGEST_SCHEMA, handler=_suggest_tool,
                      description=routing.SUGGEST_SCHEMA["description"], emoji="🧭")


def register(ctx: Any) -> None:
    """Plugin entry point."""
    global _notifier, _context, _live, _caller, _rules, _proactive, _categories, _reactions
    _context = ctx
    _proactive = Proactive(ctx.state)
    _reactions = Reactions(ctx.state)
    try:
        ctx.register_auxiliary_task(
            REACTION_TASK, display_name="Postal reactions",
            description="Picks the emoji Hermes reacts with to your messages in Postal. A small, cheap model is plenty.",
            inherit_from="title_generation",
        )
    except Exception:
        logger.info("Postal: this Hermes has no auxiliary tasks for plugins; Hermes will not react to messages")
    try:
        ctx.register_auxiliary_task(
            ROUTING_TASK, display_name="Postal model routing",
            description="Decides how much model each message needs when a Postal conversation is on Auto. A small, fast model is plenty.",
            inherit_from="title_generation",
        )
    except Exception:
        logger.info("Postal: this Hermes has no auxiliary tasks for plugins; Auto model choice will use simple rules")
    _categories = Categories(ctx.state)
    _notifier = Notifier(DeviceRegistry(ctx.state), _sender())
    notifier = _notifier

    def client() -> Any:
        # Through the service, so a relay configured since is picked up.
        return _service().client if _notifier is notifier else None

    _live = LiveFollower(ctx.state, notifier.registry, client)
    _rules = CallRules(ctx.state)
    _caller = Caller(notifier.registry, client, notifier.last_seen, rules=_rules)
    register_tools(ctx)
    passkeys.register(ctx)
    register_knowledge(ctx)
    for name, handler in RPC_METHODS.items():
        ctx.register_rpc(name, handler)
    ctx.register_hook("pre_llm_call", _call_context)
    ctx.register_hook("post_llm_call", _on_turn_answered)
    ctx.register_hook("on_session_end", _on_turn_over)
    ctx.on_unload(_shutdown)
    global _alerts_stop
    _alerts_stop.set()
    # A fresh stop for this load: a watcher left from an earlier one keeps its own, already set.
    _alerts_stop = threading.Event()
    watcher = threading.Thread(target=_watch_alerts, args=(CardAlerts(ctx.state, _alert_folder), _alerts_stop),
                               name="postal-alerts", daemon=True)
    watcher.start()
    if _proactive.enabled:
        # Once the gateway is up: sets right a nightly job an earlier version made for a target this Hermes refuses.
        repair = threading.Timer(30, _ensure_nightly)
        repair.daemon = True
        repair.start()
    ctx.register_platform(
        target_ref_syntax_fn=parse_nonempty,
        name="postal", label="Postal", adapter_factory=lambda cfg: PostalAdapter(cfg),
        dashboard_description="Push notifications to the Postal app on iPhone, iPad and Mac.",
        check_fn=_is_configured, validate_config=lambda config: True, is_connected=_is_configured,
        required_env=[],
        install_hint="Open Postal and finish setting up this server, or set POSTAL_RELAY_URL in ~/.hermes/.env",
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="POSTAL_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        max_message_length=MAX_MESSAGE_LENGTH, emoji="📮",
        pii_safe=True,  # device ids only
        platform_hint=(
            "Your reply is delivered as a push notification to the user's Postal app. "
            "Only the first few lines show on the lock screen: lead with what matters, in plain text."
        ))
