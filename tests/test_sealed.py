import base64
import importlib.util
import json
import unittest

from hermes_stubs import FakeApns, MemoryStore, device_params

from postal.apns import ApnsClient, Credentials, Notification
from postal.devices import DeviceRegistry
from postal.notifier import Notifier
from postal.sealed import PLACEHOLDER_KEY, decode_key, seal, sealed_payload

KEY = bytes(range(32))
NONCE = bytes(range(0xA0, 0xAC))
# The same bytes Node's AES-256-GCM gives for this key, nonce and text, and that the app's tests decrypt.
PLAINTEXT = '{"title":"Météo","body":"Pluie jusqu’à midi 🙂","kind":"cron","job_id":"job_42"}'.encode("utf-8")
SEALED = ("oKGio6SlpqeoqaqrnToIRDGnZ51YR8oQrg4Ddx+OdTLw2CYVvjQE1hPeHGTyHDKM3lexvcZfpOhkE+eQZ+vZ0eDyNlwqN2U6hkqn08bT"
          "600ch46Plr2WfK307tCiafSQ9+PkNdifBrtjO77DqHmBlntNNg==")


def marked(plaintext: bytes, key: bytes) -> bytes:
    """A stand-in for encryption that leaves the text findable, to test everything around it."""
    return b"sealed:" + plaintext


class SealedPayloadTests(unittest.TestCase):
    def test_nothing_the_notification_says_stays_readable(self):
        notification = Notification(title="Brief", body="Rain until noon.", kind="cron", session_id="s1", job_id="j1")
        payload = json.loads(sealed_payload(notification, "srv-1", KEY, seal_with=marked))
        self.assertEqual(payload["aps"], {"alert": {"title": "Hermes", "loc-key": PLACEHOLDER_KEY},
                                          "sound": "default", "mutable-content": 1, "category": "POSTAL_REPLY"})
        self.assertEqual(set(payload["postal"]), {"v", "sealed", "server"})
        self.assertEqual((payload["postal"]["v"], payload["postal"]["server"]), (1, "srv-1"))
        inside = json.loads(base64.b64decode(payload["postal"]["sealed"])[len(b"sealed:"):])
        self.assertEqual(inside, {"title": "Brief", "body": "Rain until noon.", "kind": "cron", "session_id": "s1", "job_id": "j1"})

    def test_says_less_rather_than_exceed_apples_limit(self):
        notification = Notification(title="T" * 500, body="é🙂" * 3000, kind="turn")
        data = sealed_payload(notification, "srv-1", KEY, seal_with=marked)
        self.assertLessEqual(len(data), 4096)
        inside = json.loads(base64.b64decode(json.loads(data)["postal"]["sealed"])[len(b"sealed:"):])
        self.assertEqual(len(inside["title"]), 120)
        self.assertTrue(inside["body"].endswith("…"))
        self.assertGreater(len(inside["body"]), 100)

    def test_a_key_is_32_bytes_of_base64(self):
        self.assertEqual(decode_key(base64.b64encode(KEY).decode()), KEY)
        for bad in (None, 7, "", "not base64!", base64.b64encode(b"short").decode()):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                decode_key(bad)

    @unittest.skipUnless(importlib.util.find_spec("cryptography"), "needs the cryptography package, which Hermes has")
    def test_encrypts_to_the_bytes_the_app_decrypts(self):
        self.assertEqual(base64.b64encode(seal(PLAINTEXT, KEY, nonce=NONCE)).decode(), SEALED)
        self.assertNotEqual(seal(PLAINTEXT, KEY), seal(PLAINTEXT, KEY))  # a fresh nonce each time


class EncryptedDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.apns = FakeApns()
        self.registry = DeviceRegistry(MemoryStore())
        self.client = ApnsClient(Credentials("K", "T", "pem"), post=self.apns.post, sign=lambda c, t: "token")

    def test_a_device_with_a_key_gets_encrypted_notifications_and_the_others_do_not(self):
        self.registry.register(device_params("new", token="aa" * 32, key=base64.b64encode(KEY).decode()))
        self.registry.register(device_params("old", token="bb" * 32))
        report = Notifier(self.registry, self.client, seal_with=marked).deliver(
            Notification(title="Hermes", body="Secret plans", kind="turn", session_id="s1"))
        self.assertEqual(report.sent, 2)
        by_token = {url.rsplit("/", 1)[-1]: json.loads(content) for url, _, content in self.apns.requests}
        sealed = by_token["aa" * 32]
        self.assertNotIn("Secret plans", json.dumps(sealed["aps"]))
        self.assertNotIn("thread-id", sealed["aps"])
        self.assertIn("sealed", sealed["postal"])
        self.assertEqual(by_token["bb" * 32]["aps"]["alert"], {"title": "Hermes", "body": "Secret plans"})

    def test_what_cannot_be_encrypted_is_not_sent_readable(self):
        def broken(plaintext, key):
            raise RuntimeError("no cipher")

        self.registry.register(device_params("new", token="aa" * 32, key=base64.b64encode(KEY).decode()))
        report = Notifier(self.registry, self.client, seal_with=broken).deliver(
            Notification(title="Hermes", body="Secret plans", kind="turn"))
        self.assertEqual((report.sent, report.failed), (0, 1))
        self.assertEqual(report.errors, ["cannot encrypt: RuntimeError: no cipher"])
        self.assertEqual(self.apns.requests, [])

    def test_a_registration_with_a_bad_key_is_refused(self):
        with self.assertRaises(ValueError) as raised:
            self.registry.register(device_params(key="tooshort"))
        self.assertEqual(str(raised.exception), "key")
        self.assertEqual(self.registry.all(), [])


if __name__ == "__main__":
    unittest.main()
