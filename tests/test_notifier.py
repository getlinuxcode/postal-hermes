import unittest

from hermes_stubs import FakeApns, MemoryStore, device_params

from postal.apns import ApnsClient, Credentials, Notification
from postal.devices import DeviceRegistry
from postal.notifier import PRESENCE_SECONDS, WATCH_SECONDS, Notifier, delivery_notification, preview

TURN = Notification(title="Hermes", body="Done", kind="turn", session_id="s1")


class NotifierTests(unittest.TestCase):
    def setUp(self):
        self.now = [1000.0]
        self.apns = FakeApns()
        self.registry = DeviceRegistry(MemoryStore(), clock=lambda: self.now[0])
        client = ApnsClient(Credentials("K", "T", "pem"), post=self.apns.post, sign=lambda c, t: "token")
        self.notifier = Notifier(self.registry, client, clock=lambda: self.now[0])
        self.registry.register(device_params("phone", token="aa" * 32))
        self.registry.register(device_params("mac", token="bb" * 32, bundle_id="com.example.Postal.mac", environment="production"))

    def test_reaches_every_device_on_its_own_terms(self):
        report = self.notifier.deliver(TURN)
        self.assertEqual((report.sent, report.failed, report.removed), (2, 0, 0))
        self.assertEqual(report.apns_ids, ["id-1", "id-2"])
        by_url = {url: headers["apns-topic"] for url, headers, _ in self.apns.requests}
        self.assertEqual(by_url, {
            "https://api.sandbox.push.apple.com/3/device/" + "aa" * 32: "com.example.Postal",
            "https://api.push.apple.com/3/device/" + "bb" * 32: "com.example.Postal.mac",
        })

    def test_can_reach_one_device(self):
        self.assertEqual(self.notifier.deliver(TURN, target="mac").sent, 1)
        self.assertEqual(self.notifier.deliver(TURN, target="nobody").skipped, "no device is registered")

    def test_a_dead_device_is_forgotten_and_the_others_still_served(self):
        self.apns.answers["aa" * 32] = (410, "Unregistered")
        report = self.notifier.deliver(TURN)
        self.assertEqual((report.sent, report.removed), (1, 1))
        self.assertTrue(report.ok)
        self.assertEqual([d.id for d in self.registry.all()], ["mac"])

    def test_a_refusal_is_reported_and_the_device_kept(self):
        self.apns.answers["aa" * 32] = (503, "ServiceUnavailable")
        self.apns.answers["bb" * 32] = (503, "ServiceUnavailable")
        report = self.notifier.deliver(TURN)
        self.assertFalse(report.ok)
        self.assertTrue(report.retryable)
        self.assertEqual(report.errors, ["ServiceUnavailable", "ServiceUnavailable"])
        self.assertEqual(len(self.registry.all()), 2)

    def test_says_why_nothing_was_sent(self):
        self.assertEqual(Notifier(self.registry, None).deliver(TURN).skipped, "no relay or APNs key is configured")
        self.assertEqual(Notifier(DeviceRegistry(MemoryStore()), self.notifier._client).deliver(TURN).skipped,
                         "no device is registered")

    def test_stays_quiet_while_the_app_is_in_use(self):
        self.notifier.set_presence("phone", True)
        self.assertEqual(self.notifier.deliver(TURN, unless_present=True).skipped, "the app is in use")
        # A scheduled job's result is news even then; the app decides how to show it.
        self.assertEqual(self.notifier.deliver(TURN).sent, 2)
        self.notifier.set_presence("phone", False)
        self.assertEqual(self.notifier.deliver(TURN, unless_present=True).sent, 2)

    def test_an_app_that_vanished_stops_counting_as_in_use(self):
        self.notifier.set_presence("phone", True)
        self.now[0] += PRESENCE_SECONDS + 1
        self.assertFalse(self.notifier.someone_is_present())

    def test_a_watch_is_good_for_one_turn_and_not_forever(self):
        self.notifier.watch("s1")
        self.assertTrue(self.notifier.take_watch("s1"))
        self.assertFalse(self.notifier.take_watch("s1"))
        self.notifier.watch("s2")
        self.now[0] += WATCH_SECONDS + 1
        self.assertFalse(self.notifier.take_watch("s2"))


class DeliveryTextTests(unittest.TestCase):
    def test_a_scheduled_jobs_wrapper_becomes_the_title(self):
        text = ("Cronjob Response: Morning brief\n(job_id: job_42)\n-------------\n\nRain until noon.\n\n"
                'To stop or manage this job, send me a new message (e.g. "stop reminder Morning brief").')
        notification = delivery_notification(text)
        self.assertEqual((notification.title, notification.body, notification.kind, notification.job_id),
                         ("Morning brief", "Rain until noon.", "cron", "job_42"))

    def test_unwrapped_text_is_shown_as_it_is(self):
        notification = delivery_notification("Rain until noon.", job_id="job_42")
        self.assertEqual((notification.title, notification.body, notification.kind), ("Hermes", "Rain until noon.", "cron"))
        self.assertEqual(delivery_notification("Hello").kind, "message")

    def test_a_preview_is_short_and_plain(self):
        self.assertEqual(preview("## Title\n\n\nFirst line.\n   \nSecond line.\n"), "Title\nFirst line.\nSecond line.")
        long = preview("word " * 500)
        self.assertEqual(len(long), 600)
        self.assertTrue(long.endswith("…"))


if __name__ == "__main__":
    unittest.main()
