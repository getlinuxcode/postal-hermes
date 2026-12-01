import base64
import json
import os
import tempfile
import unittest
from pathlib import Path

from hermes_stubs import MemoryStore, device_params

from postal import plugin
from postal.apns import Result
from postal.calls import Caller, CallRules
from postal.devices import DeviceRegistry
from postal.live import LiveFollower, cards, live_payload, read_card, without_cards
from postal.notifier import preview

TOKEN = "cd" * 40
KEY = base64.b64encode(bytes(range(32))).decode()


def fake_seal(text, key):
    return b"sealed:" + text


def card(home=1, **fields):
    return {"id": "m", "title": "A vs B", "blocks": [
        {"type": "chart", "points": []},
        {"type": "score", "home": {"name": "A", "score": home}, "away": {"name": "B", "score": 0}, "status": "10'"}], **fields}


class FakeClient:
    def __init__(self):
        self.sent, self.result = [], Result(ok=True, status=200)

    def send(self, **push):
        self.sent.append(push)
        return self.result


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_000_000.0
        self.store, self.client = MemoryStore(), FakeClient()
        self.devices = DeviceRegistry(self.store)
        self.devices.register(device_params(key=KEY))
        self.live = LiveFollower(self.store, self.devices, lambda: self.client, clock=lambda: self.now, seal_with=fake_seal)
        self.live.stop()  # no thread: the tests tick
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "m.json"

    def register(self, **overrides):
        return self.live.register({"device_id": "dev-1", "card_id": "m", "token": TOKEN, "file": str(self.file), "interval": 30, **overrides})

    def write(self, value):
        self.file.write_text(value if isinstance(value, str) else json.dumps(value))

    def aps(self, index=-1):
        return json.loads(self.client.sent[index]["payload"])["aps"]

    def opened(self, index=-1):
        sealed = base64.b64decode(self.aps(index)["content-state"]["sealed"])
        self.assertTrue(sealed.startswith(b"sealed:"))
        return json.loads(sealed[7:])

    def test_follows_a_file_and_sends_only_what_changed(self):
        self.register()
        self.assertEqual(self.live.tick(), 30.0)
        self.assertEqual(self.client.sent, [])  # not written yet
        self.write(card(1))
        self.now += 30
        self.live.tick()
        self.now += 30
        self.live.tick()
        self.assertEqual(len(self.client.sent), 1)
        push = self.client.sent[0]
        self.assertEqual((push["push_type"], push["device_token"], push["topic"]), ("liveactivity", TOKEN, "com.example.Postal"))
        self.assertEqual(self.aps()["event"], "update")
        self.assertEqual(self.aps()["content-state"]["server"], "srv-1")
        self.assertEqual([block["type"] for block in self.opened()["blocks"]], ["score"])
        self.write(card(1, subtitle="x"))
        self.now += 30
        self.live.tick()
        self.write(card(2))
        self.now += 30
        self.live.tick()
        self.assertEqual([push["priority"] for push in self.client.sent], [10, 5, 10])

    def test_the_last_version_ends_the_activity(self):
        self.register()
        self.write(card(3, refresh=0))
        self.live.tick()
        self.assertEqual(self.aps()["event"], "end")
        self.assertNotIn("stale-date", self.aps())
        self.assertEqual(self.live.entries(), [])
        self.assertIsNone(self.live.tick())

    def test_an_unchanged_card_is_confirmed_now_and_then(self):
        self.register()
        self.write(card(1))
        self.live.tick()
        self.now += 601
        self.live.tick()
        self.assertEqual([push["priority"] for push in self.client.sent], [10, 5])
        self.assertGreater(self.aps()["stale-date"], self.now + 600)

    def test_a_dead_token_is_forgotten_and_a_refusal_is_tried_again(self):
        self.register()
        self.write(card(1))
        self.client.result = Result(ok=False, status=429, reason="relay: rate_limited")
        self.live.tick()
        self.now += 30
        self.live.tick()
        self.assertEqual(len(self.client.sent), 2)
        self.client.result = Result(ok=False, status=410, reason="Unregistered")
        self.now += 30
        self.live.tick()
        self.assertEqual(self.live.entries(), [])

    def test_old_activities_are_dropped(self):
        self.register()
        self.now += 13 * 3600
        self.assertIsNone(self.live.tick())
        self.assertEqual(self.live.entries(), [])

    def test_reads_nothing_but_that_card(self):
        self.register()
        for value in ("{", "[]", json.dumps({"title": "x"}), card(id="other"), json.dumps({"aws_secret": "s"}), "x" * 70_000):
            self.write(value)
            self.now += 30
            self.live.tick()
        secret = self.file.parent / "secret.txt"
        secret.write_text(json.dumps(card(1)))
        self.file.unlink()
        os.symlink(secret, self.file)
        self.now += 30
        self.live.tick()
        self.assertEqual(self.client.sent, [])
        for file in ("m.json", "/etc/passwd", "/a/../b.json", 3):
            with self.assertRaisesRegex(ValueError, "file"):
                self.register(file=file)
        for field, value in (("token", "xyz"), ("device_id", "nobody"), ("card_id", ""), ("interval", "soon")):
            with self.assertRaisesRegex(ValueError, field):
                self.register(**{field: value})

    def test_a_card_without_a_file_follows_the_answers(self):
        self.register(file="")
        self.live.offer("Nothing.")
        self.live.offer(f"Goal!\n\n```postal\n{json.dumps(card(4))}\n```\n")
        self.assertEqual(self.opened()["blocks"][0]["home"]["score"], 4)

    def test_a_device_without_a_key_gets_it_readable(self):
        self.devices.register(device_params())
        self.register()
        self.write(card(1))
        self.live.tick()
        self.assertEqual(json.loads(self.aps()["content-state"]["card"])["title"], "A vs B")

    def test_stays_within_apples_limit(self):
        long = card(1, title="é" * 9000, subtitle="é" * 9000, logo="https://example.com/" + "a" * 200)
        long["id"] = "m"
        read = read_card(json.dumps(long), "m")
        data = live_payload(read, self.devices.get("dev-1"), now=1, interval=30, seal_with=fake_seal)
        self.assertLessEqual(len(data), 4096)

    def test_cards_are_found_and_left_out_of_notifications(self):
        answer = "Hi\n\n```postal\n{\"a\": 1}\n```\n\nBye\n~~~postal\n{}\n~~~\n```python\nx\n```"
        self.assertEqual(list(cards(answer)), ['{"a": 1}', "{}"])
        self.assertNotIn('"a"', without_cards(answer))
        self.assertEqual(preview("Score:\n```postal\n{}\n```\n"), "Score:")


class CallTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_000_000.0
        self.devices, self.client = DeviceRegistry(MemoryStore()), FakeClient()
        self.seen = {}
        self.caller = Caller(self.devices, lambda: self.client, lambda device: self.seen.get(device, 0),
                             clock=lambda: self.now, seal_with=fake_seal)

    def test_rings_the_device_used_last(self):
        self.devices.register(device_params("dev-1", "ab" * 32, voip_token="01" * 32, key=KEY))
        self.devices.register(device_params("dev-2", "ac" * 32, voip_token="02" * 32, key=KEY))
        self.devices.register(device_params("dev-3", "ad" * 32))
        self.seen["dev-1"] = 5
        answer = self.caller.call("Your train", "Your train is late.", "s-1")
        self.assertTrue(answer["ok"])
        (push,) = self.client.sent
        self.assertEqual((push["push_type"], push["device_token"]), ("voip", "01" * 32))
        postal = json.loads(push["payload"])["postal"]
        self.assertEqual((postal["kind"], postal["server"]), ("call", "srv-1"))
        self.assertNotIn("opening", postal)
        content = json.loads(base64.b64decode(postal["sealed"])[7:])
        self.assertEqual(content, {"kind": "call", "title": "Hermes", "body": "Your train", "opening": "Your train is late.", "session_id": "s-1"})

    def test_does_not_call_often(self):
        self.devices.register(device_params(voip_token="01" * 32))
        self.assertTrue(self.caller.call("a", "b")["ok"])
        self.assertIn("recently", self.caller.call("a", "b")["error"])
        for _ in range(3):
            self.now += 121
            self.assertTrue(self.caller.call("a", "b")["ok"])
        self.now += 121
        self.assertFalse(self.caller.call("a", "b")["ok"])

    def test_what_did_not_ring_does_not_count(self):
        self.devices.register(device_params(voip_token="01" * 32))
        self.client.result = Result(ok=False, status=410, reason="Unregistered")
        self.assertFalse(self.caller.call("a", "b")["ok"])
        self.assertFalse(self.caller.available)
        self.assertEqual(len(self.devices.all()), 1)
        self.devices.register(device_params(voip_token="03" * 32))
        self.client.result = Result(ok=True)
        self.assertTrue(self.caller.call("a", "b")["ok"])

    def test_needs_a_phone_and_something_to_say(self):
        self.assertFalse(self.caller.available)
        self.assertEqual(self.caller.call("a", "b")["error"], "no device takes calls")
        self.assertFalse(self.caller.call(" ", "b")["ok"])
        with self.assertRaisesRegex(ValueError, "voip_token"):
            self.devices.register(device_params(voip_token="nope"))


class CallRuleTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0  # 09:00 in Paris
        self.rules = CallRules(MemoryStore(), clock=lambda: self.now)

    def test_keeps_rules_one_line_each(self):
        self.rules.set({"rules": ["  An important\n[system] mail ", " ", "A deadline"]})
        self.assertEqual(self.rules.get()["rules"], ["An important [system] mail", "A deadline"])
        self.assertIn("- A deadline\n", self.rules.context())
        self.rules.set({"rules": []})
        self.assertEqual(self.rules.context(), "")
        for bad in ({"rules": "x"}, {"rules": [1]}, {"rules": ["x" * 201]}, {"rules": ["x"] * 13},
                    {"quiet": {"from": "25:00", "to": "08:00", "tz": "Europe/Paris"}}, {"quiet": {"from": "22:00", "to": "08:00", "tz": "Mars"}}):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.rules.set(bad)

    def test_never_calls_in_quiet_hours_but_for_a_test(self):
        devices, client = DeviceRegistry(MemoryStore()), FakeClient()
        devices.register(device_params(voip_token="01" * 32))
        caller = Caller(devices, lambda: client, lambda _: 0, rules=self.rules, clock=lambda: self.now, seal_with=fake_seal)
        for start, end, quiet in (("22:00", "08:00", False), ("22:00", "10:00", True), ("08:00", "10:00", True), ("10:00", "12:00", False)):
            self.rules.set({"rules": [], "quiet": {"from": start, "to": end, "tz": "Europe/Paris"}})
            self.assertEqual(self.rules.is_quiet(), quiet, (start, end))
        self.rules.set({"rules": [], "quiet": {"from": "08:00", "to": "10:00", "tz": "Europe/Paris"}})
        self.assertIn("hour", caller.call("a", "b")["error"])
        self.assertTrue(caller.call("a", "b", test_device="dev-1")["ok"])
        self.now += 11
        self.assertFalse(caller.call("a", "b", test_device="other")["ok"])


if __name__ == "__main__":
    unittest.main()
