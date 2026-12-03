import json
import shutil
import subprocess
import unittest
from pathlib import Path

from hermes_stubs import MemoryStore, device_params

from postal.apns import Notification
from postal.devices import DeviceRegistry
from postal.notifier import Notifier
from postal.relay import RelayClient

RELAY_SCRIPT = Path(__file__).resolve().parents[2] / "PushRelay" / "tests" / "local_relay.mjs"


class RelayClientTests(unittest.TestCase):
    def client(self, status, body):
        self.posted = []

        def post(url, headers, content):
            self.posted.append((url, dict(headers), json.loads(content)))
            return status, json.dumps(body) if not isinstance(body, str) else body

        return RelayClient("https://relay.example/", post=post)

    def send(self, client, **overrides):
        arguments = {"device_token": "aa", "topic": "com.example.Postal", "environment": "development",
                     "payload": b'{"aps":{"alert":{"title":"Hermes","body":"Done"}}}', **overrides}
        return client.send(**arguments)

    def test_asks_the_relay_to_send_for_it(self):
        result = self.send(self.client(200, {"ok": True, "apns_id": "id-9"}), collapse_id="s1")
        self.assertTrue(result.ok)
        self.assertEqual(result.apns_id, "id-9")
        self.assertEqual(self.posted, [("https://relay.example/v1/push", {"content-type": "application/json"}, {
            "device_token": "aa", "bundle_id": "com.example.Postal", "environment": "development",
            "payload": {"aps": {"alert": {"title": "Hermes", "body": "Done"}}}, "collapse_id": "s1",
        })])

    def test_apples_verdict_comes_through_the_relay(self):
        result = self.send(self.client(200, {"ok": False, "error": "apple_refused", "status": 410, "reason": "Unregistered"}))
        self.assertTrue(result.gone)
        self.assertFalse(result.retryable)

    def test_a_relay_that_is_busy_or_cut_off_from_apple_can_be_tried_again(self):
        for status, body in ((429, {"ok": False, "error": "rate_limited", "retry_after": 60}),
                             (502, {"ok": False, "error": "apple_unreachable"}), (503, "<html>down</html>")):
            with self.subTest(status=status):
                result = self.send(self.client(status, body))
                self.assertTrue(result.retryable)
                self.assertTrue(result.reason.startswith("relay: "))

    def test_a_refusal_by_the_relay_names_the_field_and_is_final(self):
        result = self.send(self.client(403, {"ok": False, "error": "unknown_app", "field": "bundle_id"}))
        self.assertEqual(result.reason, "relay: unknown_app: bundle_id")
        self.assertFalse(result.retryable or result.gone)

    def test_an_unreachable_relay_can_be_tried_again(self):
        def post(url, headers, content):
            raise OSError("no route")

        result = self.send(RelayClient("https://relay.example", post=post))
        self.assertTrue(result.retryable)
        self.assertIn("no route", result.reason)


@unittest.skipUnless(shutil.which("node") and RELAY_SCRIPT.exists(), "needs Node and the relay's sources")
class RelayRoundTripTests(unittest.TestCase):
    """The plugin's own code, over a real connection, through the real relay, to a stand-in for Apple."""

    def test_a_notification_travels_from_the_plugin_to_apple(self):
        relay = subprocess.Popen(["node", str(RELAY_SCRIPT)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(relay.stdout.close)
        self.addCleanup(relay.kill)
        url = json.loads(relay.stdout.readline())["relay"]

        registry = DeviceRegistry(MemoryStore())
        registry.register(device_params("phone", token="ab" * 32))
        registry.register(device_params("old-phone", token="dd" * 32))
        registry.register(device_params("other-app", token="cc" * 32, bundle_id="com.someone.else"))
        notifier = Notifier(registry, RelayClient(url))
        report = notifier.deliver(Notification(title="Brief", body="Rain until noon.", kind="cron", job_id="j1"))

        # One delivered, one that Apple reports gone and is forgotten, one the relay refuses outright.
        self.assertEqual((report.sent, report.removed, report.failed), (1, 1, 1))
        self.assertEqual(report.errors, ["relay: unknown_app: bundle_id"])
        self.assertEqual(sorted(device.id for device in registry.all()), ["other-app", "phone"])

        relay.stdin.close()
        received = json.loads(relay.stdout.readline())["requests"]
        relay.wait(timeout=5)
        self.assertEqual([request["path"] for request in received], ["/3/device/" + "ab" * 32, "/3/device/" + "dd" * 32])
        self.assertTrue(all(request["signed"] and request["topic"] == "com.example.Postal" for request in received))
        self.assertEqual(received[0]["payload"], {
            "aps": {"alert": {"title": "Brief", "body": "Rain until noon."}, "sound": "default", "category": "POSTAL_REPLY"},
            "postal": {"kind": "cron", "job_id": "j1", "server": "srv-1"},
        })


if __name__ == "__main__":
    unittest.main()
