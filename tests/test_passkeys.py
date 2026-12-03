import json
import tempfile
import time
import unittest
from pathlib import Path

import hermes_stubs  # noqa: F401
from postal import passkeys
from postal.passkeys import Passkeys, PasskeyStore, host_of, pick_page, serves


class PlainCipher:
    """Stands in for Fernet: reversible, and visibly not the plain text."""

    def __init__(self, folder):
        pass

    def encrypt(self, data):
        return b"enc:" + data[::-1]

    def decrypt(self, data):
        assert data.startswith(b"enc:")
        return data[4:][::-1]


class FakeCDP:
    def __init__(self, targets, events=()):
        self.targets = targets
        self.sent = []
        self.events = list(events)
        self.closed = False

    def send(self, method, params=None, session_id=None):
        self.sent.append((method, params or {}, session_id))
        if method == "Target.getTargets":
            return {"targetInfos": self.targets}
        if method == "Target.attachToTarget":
            return {"sessionId": "S1"}
        if method == "WebAuthn.addVirtualAuthenticator":
            return {"authenticatorId": "A1"}
        return {}

    def next_event(self, timeout):
        if self.events:
            return self.events.pop(0)
        time.sleep(0.01)
        return None

    def close(self):
        self.closed = True


def credential(cred_id="c1", rp="github.com", count=0):
    return {"credentialId": cred_id, "rpId": rp, "privateKey": "PRIVATE-" + cred_id, "userHandle": "dXNlcg",
            "signCount": count, "isResidentCredential": True}


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.store = PasskeyStore(folder=lambda: self.dir, cipher=PlainCipher)

    def test_keeps_keys_encrypted_and_never_shows_them(self):
        shown = self.store.add(credential(), user="hermes@example.com")
        self.assertEqual(shown["site"], "github.com")
        self.assertNotIn("private_key", shown)
        raw = (self.dir / "passkeys.enc").read_bytes()
        self.assertTrue(raw.startswith(b"enc:"))
        self.assertNotIn(b"PRIVATE-c1", raw)
        self.assertEqual(self.store.for_host("github.com")[0]["private_key"], "PRIVATE-c1")
        self.assertNotIn("PRIVATE", json.dumps(self.store.listing()))

    def test_a_passkey_serves_its_site_and_subdomains_only(self):
        self.store.add(credential(rp="github.com"))
        self.assertEqual(len(self.store.for_host("www.github.com")), 1)
        self.assertEqual(self.store.for_host("notgithub.com"), [])
        self.assertEqual(self.store.for_host("github.com.evil.io"), [])

    def test_use_moves_the_counter_forward_only(self):
        self.store.add(credential(count=3))
        self.store.used({"credentialId": "c1", "signCount": 7})
        self.store.used({"credentialId": "c1", "signCount": 2})
        item = self.store.for_host("github.com")[0]
        self.assertEqual(item["sign_count"], 7)
        self.assertIsNotNone(item["last_used"])

    def test_remove(self):
        self.store.add(credential())
        self.assertTrue(self.store.remove("c1"))
        self.assertFalse(self.store.remove("c1"))
        self.assertEqual(self.store.listing(), [])

    def test_rejects_incomplete_credentials(self):
        self.assertIsNone(self.store.add({"credentialId": "x", "rpId": "a.com"}))


class HelpersTest(unittest.TestCase):
    def test_host_of(self):
        self.assertEqual(host_of("https://www.Amazon.fr/login?x=1"), "www.amazon.fr")
        self.assertEqual(host_of("github.com"), "github.com")
        self.assertEqual(host_of(""), "")

    def test_serves(self):
        self.assertTrue(serves("amazon.fr", "www.amazon.fr"))
        self.assertFalse(serves("www.amazon.fr", "amazon.fr"))

    def test_pick_page(self):
        pages = [{"type": "page", "url": "https://github.com/login", "targetId": "T1"},
                 {"type": "page", "url": "https://example.org/", "targetId": "T2"},
                 {"type": "service_worker", "url": "https://github.com/sw.js", "targetId": "T3"}]
        self.assertEqual(pick_page(pages, "github.com")["targetId"], "T1")
        self.assertEqual(pick_page(pages, "www.github.com")["targetId"], "T1")
        self.assertIsNone(pick_page(pages, "gitlab.com"))
        self.assertIsNone(pick_page(pages, ""))  # two tabs: say which
        self.assertEqual(pick_page(pages[:1], "")["targetId"], "T1")


class ToolTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.store = PasskeyStore(folder=lambda: self.dir, cipher=PlainCipher)
        self.targets = [{"type": "page", "url": "https://github.com/login", "targetId": "T1"}]

    def make(self, cdp, hold=0.3):
        return Passkeys(store=self.store, cdp_url=lambda task: "ws://127.0.0.1:9/devtools/browser/x",
                        connect=lambda url: cdp, hold=hold)

    def test_loads_known_passkeys_on_the_tab_and_saves_new_ones(self):
        self.store.add(credential("old"))
        new = credential("new")
        cdp = FakeCDP(self.targets, events=[
            {"method": "WebAuthn.credentialAdded", "params": {"authenticatorId": "A1", "credential": new}},
            {"method": "WebAuthn.credentialAsserted", "params": {"authenticatorId": "A1", "credential": {"credentialId": "old", "signCount": 5}}},
        ])
        answer = json.loads(self.make(cdp).tool({"action": "ready", "site": "github.com"}, task_id="t"))
        self.assertTrue(answer["ok"])
        self.assertEqual(answer["passkeys"], 1)
        self.assertNotIn("PRIVATE", json.dumps(answer))
        methods = [m for m, _, _ in cdp.sent]
        self.assertEqual(methods[:5], ["Target.getTargets", "Target.attachToTarget", "WebAuthn.enable",
                                       "WebAuthn.addVirtualAuthenticator", "WebAuthn.addCredential"])
        added = cdp.sent[4][1]["credential"]
        self.assertEqual(added["privateKey"], "PRIVATE-old")
        self.assertTrue(all(s == "S1" for m, _, s in cdp.sent[2:5]))
        deadline = time.time() + 2
        while not cdp.closed and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(cdp.closed)
        self.assertIn("WebAuthn.removeVirtualAuthenticator", [m for m, _, _ in cdp.sent])
        ids = {i["id"] for i in self.store.listing()}
        self.assertEqual(ids, {"old", "new"})
        self.assertEqual(next(i for i in self.store.for_host("github.com") if i["id"] == "old")["sign_count"], 5)

    def test_no_browser(self):
        tool = Passkeys(store=self.store, cdp_url=lambda task: "", connect=None)
        self.assertEqual(json.loads(tool.tool({"action": "ready", "site": "github.com"}))["error"], "no_browser")

    def test_no_tab_on_the_site(self):
        cdp = FakeCDP(self.targets)
        answer = json.loads(self.make(cdp).tool({"action": "ready", "site": "gitlab.com"}))
        self.assertEqual(answer["error"], "no_page")
        self.assertTrue(cdp.closed)

    def test_list_and_forget(self):
        self.store.add(credential("a", rp="github.com"))
        self.store.add(credential("b", rp="amazon.fr"))
        tool = self.make(FakeCDP(self.targets))
        listed = json.loads(tool.tool({"action": "list", "site": "www.amazon.fr"}))
        self.assertEqual([p["id"] for p in listed["passkeys"]], ["b"])
        self.assertTrue(json.loads(tool.tool({"action": "forget", "id": "b"}))["ok"])
        self.assertEqual([p["id"] for p in tool.rpc_list({})["passkeys"]], ["a"])
        self.assertEqual(tool.rpc_remove({})["error"], "invalid_params")

    def test_registers_tool_and_rpcs(self):
        calls = []

        class Ctx:
            def register_tool(self, **kw):
                calls.append(("tool", kw["name"]))

            def register_rpc(self, name, handler):
                calls.append(("rpc", name))

        passkeys.register(Ctx())
        self.assertEqual(calls, [("tool", "postal_passkey"), ("rpc", "passkeys.list"), ("rpc", "passkeys.remove")])


if __name__ == "__main__":
    unittest.main()
