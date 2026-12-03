import json
import sys
import types
import unittest

import hermes_stubs
from hermes_stubs import MemoryStore

from postal import plugin
from postal.proactive import MAX_NOTIFICATIONS_PER_DAY, NIGHTLY_JOB, Proactive


class ProactiveTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.proactive = Proactive(MemoryStore(), clock=lambda: self.now)

    def test_remembers_what_lasts_and_lets_the_oldest_go(self):
        first = self.proactive.remember("Plays badminton and wants to compete", "interest")
        self.proactive.remember("  Has a   Badnet account ", "account")
        newer = self.proactive.remember("Wants to compete in doubles", "interest", replaces=first["id"])
        facts = self.proactive.brief(can_call=False, is_quiet=False)["facts"]
        self.assertEqual([f["text"] for f in facts], ["Has a Badnet account", "Wants to compete in doubles"])
        self.assertTrue(self.proactive.forget(newer["id"]))
        with self.assertRaises(ValueError):
            self.proactive.remember("   ")

    def test_missions_come_due_at_their_pace(self):
        weekly = self.proactive.add_mission({"title": "Tournaments", "how": "Look on Badnet within 40 km", "cadence": "weekly"})
        self.assertEqual([m["id"] for m in self.proactive.due()], [weekly["id"]])
        self.proactive.report({"mission_id": weekly["id"], "value": "none"}, can_call=False, is_quiet=False)
        self.assertEqual(self.proactive.due(), [])
        self.now += 6 * 86400 + 82800
        self.assertEqual(len(self.proactive.due()), 1)
        for bad in ({"title": "", "how": "x"}, {"title": "x", "how": "y", "cadence": "hourly"}, {"title": "x", "how": "y", "autonomy": "spend"}):
            with self.assertRaises(ValueError):
                self.proactive.add_mission(bad)

    def test_a_find_reaches_the_user_only_as_far_as_it_deserves(self):
        def how(value, **kwargs):
            return self.proactive.report({"value": value, "summary": "x"}, **{"can_call": True, "is_quiet": False, **kwargs})["how"]
        self.assertEqual(how("low"), "silent")
        self.assertEqual(how("interesting"), "conversation")
        self.assertEqual(how("urgent", is_quiet=True), "conversation")
        self.assertEqual(how("urgent"), "call")
        # One call a week at most, then it writes.
        self.assertEqual(how("urgent"), "notify")
        for _ in range(MAX_NOTIFICATIONS_PER_DAY):
            how("important")
        self.assertEqual(how("important"), "conversation")
        self.now += 86400
        self.assertEqual(how("important"), "notify")

    def test_no_call_without_a_voice_to_call_with(self):
        self.proactive.set_voice(False)
        self.assertEqual(self.proactive.report({"value": "urgent"}, can_call=True, is_quiet=False)["how"], "notify")

    def test_a_one_time_mission_goes_once_done(self):
        once = self.proactive.add_mission({"title": "Match", "how": "Score tonight", "cadence": "once"})
        self.proactive.report({"mission_id": once["id"], "value": "interesting", "summary": "2-1"}, can_call=False, is_quiet=False)
        self.assertEqual(self.proactive.brief(can_call=False, is_quiet=False)["missions"], [])


class FakeContext:
    def __init__(self):
        self.state = MemoryStore()
        self.rpc, self.tools = {}, {}

    def register_rpc(self, name, handler): self.rpc[name] = handler
    def register_hook(self, *_): pass
    def register_tool(self, **tool): self.tools[tool["name"]] = tool
    def register_platform(self, **_): pass
    def register_skill(self, *_, **__): pass
    def register_system_prompt_section(self, *_, **__): pass
    def on_unload(self, _): pass


class ProactiveToolTests(unittest.TestCase):
    def setUp(self):
        hermes_stubs.SECRETS.clear()
        self.jobs = []
        api = types.ModuleType("cron.plugin_api")
        api.ensure_named_job = lambda name, **job: self.jobs.append((name, job)) or {"id": f"job-{len(self.jobs)}", "name": name}
        sys.modules["cron"] = types.ModuleType("cron")
        sys.modules["cron.plugin_api"] = api
        self.addCleanup(sys.modules.pop, "cron.plugin_api")
        self.addCleanup(sys.modules.pop, "cron")
        # A Hermes with an inbox, unless a test takes it away.
        sys.modules["cron.inbox"] = types.ModuleType("cron.inbox")
        self.addCleanup(sys.modules.pop, "cron.inbox", None)
        self.ctx = FakeContext()
        plugin.register(self.ctx)
        self.addCleanup(plugin._shutdown)
        self.tool = self.ctx.tools["postal_proactive"]["handler"]

    def call(self, **args):
        return json.loads(self.tool(args, session_id="run-1"))

    def test_the_app_turns_the_nightly_round_on(self):
        answer = self.ctx.rpc["proactive.set"]({"enabled": True, "voice": True})
        self.assertEqual(answer, {"ok": True, "enabled": True, "scheduled": True})
        self.assertEqual(self.jobs[0][0], NIGHTLY_JOB)
        self.assertEqual(self.jobs[0][1]["deliver"], "inbox")
        self.ctx.rpc["proactive.set"]({"enabled": False})
        self.assertFalse(self.call(action="brief")["enabled"])
        self.assertEqual(self.ctx.rpc["proactive.set"]({"enabled": "yes"})["field"], "enabled")

    def test_an_older_hermes_without_an_inbox_gets_jobs_it_accepts(self):
        sys.modules.pop("cron.inbox")
        updates = []
        jobs = types.ModuleType("cron.jobs")
        jobs.update_job = lambda job_id, changes: updates.append((job_id, changes))
        sys.modules["cron.jobs"] = jobs
        self.addCleanup(sys.modules.pop, "cron.jobs")
        # A job an earlier version made for the inbox is set right.
        sys.modules["cron.plugin_api"].ensure_named_job = lambda name, **job: self.jobs.append((name, job)) or {
            "id": "old", "name": name, "deliver": "inbox"}
        self.assertTrue(self.ctx.rpc["proactive.set"]({"enabled": True})["scheduled"])
        self.assertEqual(self.jobs[-1][1]["deliver"], "local")
        self.assertEqual(updates, [("old", {"deliver": "local"})])
        # Its runs are not shown as conversations, so what is worth one is worth a notification.
        self.assertEqual(self.call(action="report", value="interesting", summary="A tournament nearby")["how"], "notify")

    def test_a_run_learns_works_and_follows_up(self):
        self.assertTrue(self.call(action="remember", fact="Follows PSG", kind="interest")["ok"])
        mission = self.call(action="mission_add", title="PSG matches", how="Check the fixtures", cadence="daily")["mission"]
        self.assertTrue(self.call(action="brief")["missions"][0]["due"])
        self.assertEqual(self.call(action="report", mission_id=mission["id"], value="interesting", summary="Match tonight")["how"], "conversation")
        scheduled = self.call(action="schedule", when="in 3h", note="Follow the PSG score", mission_id=mission["id"])
        self.assertTrue(scheduled["ok"])
        name, job = self.jobs[-1]
        self.assertEqual((job["schedule"], job["repeat"], job["deliver"]), ("3h", 1, "inbox"))
        self.assertIn("Follow the PSG score", job["prompt"])
        # Five rounds in 24 hours at most, the nightly one included.
        for hours in ("in 4h", "in 5h", "in 6h"):
            self.assertTrue(self.call(action="schedule", when=hours, note="Again")["ok"])
        self.assertIn("enough rounds", self.call(action="schedule", when="in 7h", note="Again")["error"])
        self.assertTrue(self.call(action="schedule", when="in 2d", note="Later")["ok"])
        self.assertIn("when", self.call(action="schedule", when="someday", note="x")["error"])
        self.assertEqual(len(self.call(action="brief")["rounds_scheduled"]), 5)
        self.assertEqual(self.call(action="mission_add", title="", how="x")["error"], "invalid title")
        self.assertEqual(self.call(action="dance")["error"], "unknown action")


if __name__ == "__main__":
    unittest.main()
