"""Changing a login in Hermes's vault from Postal.

Hermes's vault can add and remove items, not change one. Postal lets the user correct a login's site, name or
identifier, or set a new password, without typing the old password again: the item is written anew here, on the
server, with what did not change taken from the old one, and the old one is removed. No secret leaves the
server and none is returned. With ``keep``, the old item stays: the same login, copied to a second address.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

_MAX = 2000


def _hermes_vault() -> Any:
    from agent.vault_store import get_vault_store

    return get_vault_store()


def _scrub(text: str, secret: dict) -> str:
    try:
        from agent.vault_store import scrub_secret_from_text

        return scrub_secret_from_text(text, secret)
    except Exception:
        for value in secret.values():
            if isinstance(value, str) and value:
                text = text.replace(value, "[REDACTED]")
        return text


class VaultEditor:
    def __init__(self, vault: Optional[Callable[[], Any]] = None) -> None:
        self._vault = vault or _hermes_vault

    def edit(self, params: dict) -> dict:
        item_id = params.get("id")
        if not isinstance(item_id, str) or not item_id:
            return {"ok": False, "error": "invalid_params", "field": "id"}
        changes = {}
        for field in ("origin", "label", "identifier", "password", "otp_secret"):
            value = params.get(field)
            if value is None:
                continue
            if not isinstance(value, str) or len(value) > _MAX or (field != "otp_secret" and not value.strip()):
                return {"ok": False, "error": "invalid_params", "field": field}
            changes[field] = value if field in ("password", "otp_secret") else value.strip()
        if not changes:
            return {"ok": False, "error": "invalid_params", "field": "changes"}
        try:
            vault = self._vault()
            meta = vault.get_meta(item_id)
        except Exception as error:
            return {"ok": False, "error": "unavailable", "message": str(error)}
        if meta is None:
            return {"ok": False, "error": "not_found"}
        if getattr(meta, "kind", None) != "login":
            return {"ok": False, "error": "unsupported", "message": "Only logins can be changed."}

        old = vault.resolve_secret(item_id)
        identifier = changes.get("identifier", getattr(meta, "identifier", None) or old.get("identifier") or "")
        secret = {
            "identifier_type": self._identifier_type(identifier) if "identifier" in changes
            else (getattr(meta, "identifier_type", None) or old.get("identifier_type") or self._identifier_type(identifier)),
            "identifier": identifier,
            "password": changes.get("password", old.get("password", "")),
        }
        otp = changes.get("otp_secret", old.get("otp_secret"))
        if otp:
            secret["otp_secret"] = otp
        try:
            new = vault.add_item(kind="login", label=changes.get("label", meta.label),
                                 origin=changes.get("origin", meta.origin), secret=secret)
        except Exception as error:
            return {"ok": False, "error": "refused", "message": _scrub(str(error), {**old, **secret})}
        finally:
            old.clear()
        # Only once the new one is safely written; ``keep`` makes a copy, such as the same login for the www. address.
        if params.get("keep") is not True:
            vault.remove_item(item_id)
        return {"ok": True, "id": new.id}

    @staticmethod
    def _identifier_type(identifier: str) -> str:
        if "@" in identifier:
            return "email"
        if identifier and all(character in "+0123456789 " for character in identifier):
            return "phone"
        return "username"
