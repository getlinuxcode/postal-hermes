import asyncio
import tempfile
import unittest
from pathlib import Path

import hermes_stubs
from hermes_stubs import FakeApns, MemoryStore, device_params

from postal import plugin
from postal.apns import ApnsClient, Credentials


class FakeContext:
    """The parts of a plugin's ``ctx`` that ``register`` touches."""

    def __init__(self):
        self.state = MemoryStore()
        self.rpc, self.hooks, self.platforms, self.unload, self.tools = {}, {}, [], [], {}
        self.cron_execution = None

    def register_rpc(self, name, handler):
        self.rpc[name] = handler

    def register_hook(self, name, callback):
        self.hooks[name] = callback

    def register_tool(self, **tool):
        self.tools[tool["name"]] = tool

    def register_skill(self, name, path, description="", frontmatter=None):
        self.skills = {**getattr(self, "skills", {}), name: (path, description)}

    def register_system_prompt_section(self, id, content, **_):
        self.sections = {**getattr(self, "sections", {}), id: content}

    def register_platform(self, **entry):
        self.platforms.append(entry)

    def on_unload(self, callback):
        self.unload.append(callback)

    def current_cron_execution(self):
        return self.cron_execution


class ImmediateExecutor:
    def submit(self, function):
        function()


class PluginTests(unittest.TestCase):
    def setUp(self):
        hermes_stubs.SECRETS.clear()
        self.ctx = FakeContext()
        self.apns = FakeApns()
        self._executor, plugin._executor = plugin._executor, ImmediateExecutor()
        self.addCleanup(setattr, plugin, "_executor", self._executor)
        plugin.register(self.ctx)
        self.addCleanup(plugin._shutdown)

    def test_teaches_the_agent_the_apps_cards(self):
        path, description = self.ctx.skills["artifacts"]
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\nname: artifacts\n"))
        self.assertIn(description, text)
        section = self.ctx.sections["postal.cards"]
        self.assertIn("postal:artifacts", section({"platform": "tui"}))
        self.assertEqual(section({"platform": "telegram"}), "")
        self.assertTrue(self.ctx.rpc["status"]({})["skill"])
        self.assertIn("proactive", self.ctx.skills)

    def test_an_older_hermes_without_skills_still_gets_the_rest(self):
        plugin._shutdown()
        ctx = FakeContext()
        ctx.register_skill = None
        plugin.register(ctx)
        self.assertFalse(ctx.rpc["status"]({})["skill"])
        self.assertIn("device.register", ctx.rpc)

    def test_the_app_says_which_relay_to_use(self):
        setup = self.ctx.rpc["setup"]
        self.assertFalse(self.ctx.rpc["status"]({})["configured"])
        for bad in ("http://relay.example", "https://", "https://me:pw@relay.example", "https://relay.example?x=1", "a b", 3):
            self.assertEqual(setup({"relay": bad})["field"], "relay")
        answer = setup({"relay": "https://relay.example/postal"})
        self.assertTrue(answer["ok"] and answer["configured"])
        self.assertEqual(plugin._relay_url(), "https://relay.example/postal")
        # What the machine's owner set counts more.
        hermes_stubs.SECRETS["POSTAL_RELAY_URL"] = "https://own.example"
        self.assertEqual(plugin._relay_url(), "https://own.example")

    def test_the_version_is_the_manifests(self):
        manifest = (Path(plugin.__file__).parent / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIn(f"\nversion: {plugin.VERSION}\n", manifest)
        self.assertEqual(self.ctx.rpc["status"]({})["version"], plugin.VERSION)

    def configure(self):
        """Gives the plugin an APNs key, with Apple played by ``self.apns``."""
        plugin._notifier.use(ApnsClient(Credentials("K", "T", "pem"), post=self.apns.post, sign=lambda c, t: "token"))

    def bodies(self):
        import json
        return [json.loads(content) for _, _, content in self.apns.requests]

    def test_registers_its_methods_hooks_and_platform(self):
        self.assertEqual(set(self.ctx.rpc), {"setup", "categories.get", "categories.set", "proactive.get", "proactive.set", "device.register", "device.unregister", "presence", "turn.watch", "status", "test",
                                             "live.register", "live.unregister",
                                             "calls.get", "calls.set", "calls.test", "reactions.get", "reactions.set", "route", "route.suggestion", "memory.get", "memory.edit", "vault.edit",
                                         "passkeys.list", "passkeys.remove"})
        self.assertEqual(set(self.ctx.tools), {"postal_call", "postal_proactive", "postal_category", "postal_suggest_model", "postal_passkey"})
        # Offered before any phone takes calls, so that the agent can say what is missing.
        self.assertIsNone(self.ctx.tools["postal_call"].get("check_fn"))
        self.assertEqual(set(self.ctx.hooks), {"pre_llm_call", "post_llm_call", "on_session_end"})
        (platform,) = self.ctx.platforms
        self.assertEqual(platform["name"], "postal")
        self.assertEqual(platform["cron_deliver_env_var"], "POSTAL_HOME_CHANNEL")

    def test_a_device_can_register_before_the_key_is_configured(self):
        answer = self.ctx.rpc["device.register"](device_params(), session_id=None)
        self.assertEqual(answer, {"ok": True, "device_id": "dev-1", "configured": False, "encrypted": False})
        self.assertEqual(self.ctx.rpc["status"]({}, session_id=None), {
            "ok": True, "version": plugin.VERSION, "skill": True, "configured": False, "devices": 1, "live": 0, "calls": False})
        self.assertEqual(self.ctx.rpc["test"]({"device_id": "dev-1"}, session_id=None)["reason"], "no relay or APNs key is configured")

    def test_refuses_a_bad_registration_by_naming_the_field(self):
        answer = self.ctx.rpc["device.register"](device_params(token="zz"), session_id=None)
        self.assertEqual(answer, {"ok": False, "error": "invalid_params", "field": "token"})

    def test_reads_the_key_from_the_environment_when_it_appears(self):
        with tempfile.TemporaryDirectory() as folder:
            key = Path(folder) / "AuthKey.p8"
            key.write_text("-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n")
            hermes_stubs.SECRETS.update(POSTAL_APNS_KEY_ID="K", POSTAL_APNS_TEAM_ID="T", POSTAL_APNS_KEY_PATH=str(key))
            self.assertEqual(plugin._credentials().key_pem, "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----")
            self.assertTrue(self.ctx.rpc["status"]({}, session_id=None)["configured"])
            self.assertEqual(plugin._env_enablement(), {"home_channel": {"chat_id": "all", "name": "Home"}})
        hermes_stubs.SECRETS["POSTAL_APNS_KEY_PATH"] = "/nonexistent/AuthKey.p8"
        self.assertIsNone(plugin._credentials())

    def test_sends_through_the_relay_unless_it_has_a_key_of_its_own(self):
        from postal.apns import ApnsClient as Direct
        from postal.relay import RelayClient
        self.assertIsNone(plugin._sender())
        self.assertIsNone(plugin._env_enablement())
        hermes_stubs.SECRETS["POSTAL_RELAY_URL"] = "https://relay.example"
        self.assertIsInstance(plugin._sender(), RelayClient)
        self.assertTrue(self.ctx.rpc["status"]({}, session_id=None)["configured"])
        self.assertEqual(plugin._env_enablement(), {"home_channel": {"chat_id": "all", "name": "Home"}})
        hermes_stubs.SECRETS.update(POSTAL_APNS_KEY_ID="K", POSTAL_APNS_TEAM_ID="T", POSTAL_APNS_KEY="pem")
        self.assertIsInstance(plugin._sender(), Direct)
        # Not an address a notification should be sent to.
        hermes_stubs.SECRETS.clear()
        hermes_stubs.SECRETS["POSTAL_RELAY_URL"] = "relay.example"
        self.assertIsNone(plugin._sender())

    def test_the_test_method_reaches_the_asking_device_only(self):
        self.configure()
        self.ctx.rpc["device.register"](device_params("phone", token="aa" * 32), session_id=None)
        self.ctx.rpc["device.register"](device_params("mac", token="bb" * 32), session_id=None)
        answer = self.ctx.rpc["test"]({"device_id": "mac"}, session_id=None)
        self.assertEqual((answer["ok"], answer["sent"]), (True, 1))
        self.assertTrue(self.apns.requests[0][0].endswith("bb" * 32))

    def test_a_watched_turn_that_ends_notifies_once(self):
        self.configure()
        self.ctx.rpc["device.register"](device_params(), session_id=None)
        self.assertEqual(self.ctx.rpc["turn.watch"]({}, session_id="s1"), {"ok": True})
        self.ctx.hooks["post_llm_call"](session_id="s1", user_message="hi", assistant_response="**All done.**",
                                        conversation_history=[], model="m", platform="local")
        self.ctx.hooks["on_session_end"](session_id="s1", completed=True, interrupted=False, model="m", platform="local")
        (body,) = self.bodies()
        self.assertEqual(body["aps"]["alert"], {"title": "Hermes", "body": "All done."})
        self.assertEqual(body["postal"], {"kind": "turn", "session_id": "s1", "server": "srv-1"})

    def test_a_turn_nobody_asked_about_stays_silent(self):
        self.configure()
        self.ctx.rpc["device.register"](device_params(), session_id=None)
        self.ctx.hooks["post_llm_call"](session_id="other", assistant_response="Hello")
        self.ctx.hooks["on_session_end"](session_id="other", completed=True, interrupted=False)
        self.assertEqual(self.apns.requests, [])

    def test_a_turn_that_ends_without_an_answer_says_so_in_the_apps_words(self):
        self.configure()
        self.ctx.rpc["device.register"](device_params(), session_id=None)
        self.ctx.rpc["turn.watch"]({"session_id": "s1"}, session_id=None)
        self.ctx.hooks["on_session_end"](session_id="s1", completed=False, interrupted=False)
        (body,) = self.bodies()
        self.assertEqual(body["aps"]["alert"], {"title": "Hermes", "loc-key": "Hermes could not finish this turn."})

    def test_a_turn_the_user_stopped_or_is_watching_stays_silent(self):
        self.configure()
        self.ctx.rpc["device.register"](device_params(), session_id=None)
        self.ctx.rpc["turn.watch"]({}, session_id="s1")
        self.ctx.hooks["on_session_end"](session_id="s1", completed=False, interrupted=True)
        self.ctx.rpc["turn.watch"]({}, session_id="s2")
        self.ctx.rpc["presence"]({"device_id": "dev-1", "active": True}, session_id=None)
        self.ctx.hooks["post_llm_call"](session_id="s2", assistant_response="Hello")
        self.assertEqual(self.apns.requests, [])

    def test_a_scheduled_jobs_own_turn_is_left_to_delivery(self):
        self.configure()
        self.ctx.rpc["device.register"](device_params(), session_id=None)
        self.ctx.rpc["turn.watch"]({}, session_id="s1")
        self.ctx.cron_execution = object()
        self.ctx.hooks["post_llm_call"](session_id="s1", assistant_response="Hello")
        self.assertEqual(self.apns.requests, [])

    def test_the_platform_delivers_a_scheduled_jobs_answer(self):
        self.configure()
        self.ctx.rpc["device.register"](device_params(), session_id=None)
        adapter = self.ctx.platforms[0]["adapter_factory"]({})
        self.assertTrue(asyncio.run(adapter.connect()))
        text = "Cronjob Response: Brief\n(job_id: j1)\n-------------\n\nRain.\n\nTo stop or manage this job, send me a new message (e.g. x)."
        result = asyncio.run(adapter.send("all", text, metadata={"job_id": "j1", "notify": True}))
        self.assertEqual((result.success, result.message_id), (True, "id-1"))
        (body,) = self.bodies()
        self.assertEqual(body["aps"]["alert"], {"title": "Brief", "body": "Rain."})
        self.assertEqual(body["postal"], {"kind": "cron", "job_id": "j1", "server": "srv-1"})

    def test_a_delivery_that_reaches_nobody_fails_and_says_why(self):
        self.configure()
        adapter = self.ctx.platforms[0]["adapter_factory"]({})
        result = asyncio.run(adapter.send("all", "Hello"))
        self.assertEqual((result.success, result.error), (False, "no device is registered"))
        standalone = asyncio.run(self.ctx.platforms[0]["standalone_sender_fn"]({}, "all", "Hello"))
        self.assertEqual(standalone, {"success": False, "error": "postal: no device is registered", "retryable": True})

    def test_the_scheduler_can_deliver_without_a_gateway(self):
        self.configure()
        self.ctx.rpc["device.register"](device_params(), session_id=None)
        answer = asyncio.run(self.ctx.platforms[0]["standalone_sender_fn"]({}, "", "Hello"))
        self.assertEqual(answer, {"success": True, "platform": "postal", "chat_id": "all", "message_id": "id-1"})


if __name__ == "__main__":
    unittest.main()