import unittest
from types import SimpleNamespace

from postal.vault_edit import VaultEditor


class FakeVault:
    def __init__(self):
        self.items = {"a": (SimpleNamespace(id="a", kind="login", label="amazon.fr", origin="https://amazon.fr",
                                            identifier="me@example.com", identifier_type="email"),
                            {"password": "old-secret", "otp_secret": "SEED"})}
        self.counter = 0
        self.refuse = False

    def get_meta(self, item_id):
        return self.items.get(item_id, (None,))[0]

    def resolve_secret(self, item_id):
        return dict(self.items[item_id][1])

    def add_item(self, kind, label, origin, secret):
        if self.refuse:
            raise ValueError("bad origin for " + secret["password"])
        self.counter += 1
        new_id = f"n{self.counter}"
        meta = SimpleNamespace(id=new_id, kind=kind, label=label, origin=origin, identifier=secret["identifier"],
                               identifier_type=secret["identifier_type"])
        self.items[new_id] = (meta, {k: v for k, v in secret.items() if k not in ("identifier", "identifier_type")})
        return meta

    def remove_item(self, item_id):
        return self.items.pop(item_id, None) is not None


class VaultEditTest(unittest.TestCase):
    def setUp(self):
        self.vault = FakeVault()
        self.editor = VaultEditor(vault=lambda: self.vault)

    def test_moves_a_login_to_another_site_keeping_its_secrets(self):
        answer = self.editor.edit({"id": "a", "origin": "https://www.amazon.fr"})
        self.assertEqual(answer, {"ok": True, "id": "n1"})
        self.assertNotIn("a", self.vault.items)
        meta, secret = self.vault.items["n1"]
        self.assertEqual(meta.origin, "https://www.amazon.fr")
        self.assertEqual(meta.identifier, "me@example.com")
        self.assertEqual(secret, {"password": "old-secret", "otp_secret": "SEED"})

    def test_keep_copies_to_a_second_address(self):
        self.editor.edit({"id": "a", "origin": "https://www.amazon.fr", "keep": True})
        self.assertIn("a", self.vault.items)
        self.assertEqual(self.vault.items["n1"][1]["password"], "old-secret")

    def test_new_password_and_identifier(self):
        self.editor.edit({"id": "a", "password": "new-secret", "identifier": "+33 6 00 00 00 00"})
        meta, secret = self.vault.items["n1"]
        self.assertEqual(secret["password"], "new-secret")
        self.assertEqual(meta.identifier_type, "phone")

    def test_refusals_keep_the_old_item_and_hide_secrets(self):
        self.assertEqual(self.editor.edit({"id": "a"})["field"], "changes")
        self.assertEqual(self.editor.edit({"id": "a", "label": "  "})["field"], "label")
        self.assertEqual(self.editor.edit({"id": "zz", "label": "x"})["error"], "not_found")
        self.vault.refuse = True
        answer = self.editor.edit({"id": "a", "label": "Amazon"})
        self.assertFalse(answer["ok"])
        self.assertNotIn("old-secret", answer["message"])
        self.assertIn("a", self.vault.items)


if __name__ == "__main__":
    unittest.main()
