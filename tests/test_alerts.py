import json
import hermes_stubs  # noqa: F401  (the package imports Hermes modules)
import tempfile
import unittest
from pathlib import Path

from postal.alerts import CardAlerts, Throttle, hermes_brief, read_alerts


class Store(dict):
    def set(self, key, value):
        self[key] = json.loads(json.dumps(value))


class AlertsTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name)
        self.now = 1_800_000_000.0
        self.store = Store()
        self.alerts = CardAlerts(self.store, lambda: self.path, clock=lambda: self.now)

    def tearDown(self):
        self.folder.cleanup()

    def write(self, name, alerts, title="Lisbon vs Porto"):
        (self.path / name).write_text(json.dumps({"id": name[:-5], "title": title, "blocks": [], "alerts": alerts}))

    def test_new_alerts_once_each(self):
        self.write("match.json", [])
        self.assertEqual(self.alerts.scan(), [])
        self.write("match.json", [{"id": "goal-1", "body": "Goal for Lisbon, 1-0"}])
        fresh = self.alerts.scan()
        self.assertEqual([(a.alert_id, a.to, a.title) for a in fresh], [("goal-1", "me", "Lisbon vs Porto")])
        self.assertEqual(self.alerts.scan(), [])
        self.write("match.json", [{"id": "goal-1", "body": "Goal"}, {"id": "goal-2", "body": "Goal for Porto", "to": "both"}])
        fresh = self.alerts.scan()
        self.assertEqual([a.alert_id for a in fresh], ["goal-2"])
        self.assertTrue(fresh[0].for_user and fresh[0].for_hermes)

    def test_old_alerts_are_not_replayed(self):
        # Already there when the plugin first looks, or dated too long ago.
        self.write("ram.json", [{"id": "old", "body": "RAM 91 %", "to": "hermes"},
                                {"id": "recent", "body": "RAM 93 %", "to": "hermes", "at": self.now - 60},
                                {"id": "stale", "body": "RAM 95 %", "at": "2020-01-01T00:00:00Z"}], title="Server")
        self.assertEqual([a.alert_id for a in self.alerts.scan()], ["recent"])

    def test_bad_files_and_alerts_are_skipped(self):
        (self.path / "half.json").write_text('{"id": "x", "alerts": [')
        self.write("odd.json", [{"id": "", "body": "x"}, {"id": "a", "body": ""}, {"id": "b", "body": "x", "to": "boss"}, "text"])
        self.assertEqual(self.alerts.scan(), [])
        self.assertEqual(read_alerts([], "x.json"), [])

    def test_throttle_and_brief(self):
        clock = [0.0]
        throttle = Throttle(600, clock=lambda: clock[0])
        self.assertTrue(throttle.allow("server"))
        self.assertFalse(throttle.allow("server"))
        self.assertTrue(throttle.allow("match"))
        clock[0] = 601
        self.assertTrue(throttle.allow("server"))
        self.write("ram.json", [{"id": "r", "body": "RAM at 92 %", "to": "hermes", "at": self.now}], title="Server")
        brief = hermes_brief(self.alerts.scan())
        self.assertIn("RAM at 92 %", brief)
        self.assertIn("ram.json", brief)


if __name__ == "__main__":
    unittest.main()
