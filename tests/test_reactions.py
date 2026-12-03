import types
import unittest

import hermes_stubs
from hermes_stubs import MemoryStore

from postal import plugin
from postal import reactions as rules
from postal.reactions import Reactions


class ReactionTests(unittest.TestCase):
    def setUp(self):
        self.reactions = Reactions(MemoryStore(), clock=lambda: 1000.0)

    def test_keys_match_the_apps(self):
        # The app computes the same FNV-1a of the trimmed text (see ReactionKey in PostalKit).
        self.assertEqual(rules.key(""), "cbf29ce484222325")
        self.assertEqual(rules.key("  Merci !  "), rules.key("Merci !"))
        self.assertEqual(rules.key("a"), "af63dc4c8601ec8c")

    def test_the_model_answer_is_read_strictly(self):
        self.assertEqual(rules.pick("❤️"), "❤️")
        self.assertEqual(rules.pick("❤"), "❤️")
        self.assertEqual(rules.pick("👍 nice"), "👍")
        self.assertIsNone(rules.pick("NONE"))
        self.assertIsNone(rules.pick("🦄"))

    def test_the_agent_hears_of_a_reaction_once(self):
        self.reactions.set("s", rules.key("Answer"), "❤️", by="user", excerpt="Here is the plan")
        self.assertEqual(self.reactions.get("s"), {rules.key("Answer"): {"emoji": "❤️", "by": "user"}})
        self.assertIn("❤️ to your answer beginning “Here is the plan”", self.reactions.feedback("s"))
        self.assertEqual(self.reactions.feedback("s"), "")
        self.reactions.set("s", rules.key("Answer"), None, by="user")
        self.assertEqual(self.reactions.get("s"), {})
        with self.assertRaises(ValueError):
            self.reactions.set("s", "k", "🦄", by="user")


class FakeLlm:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def complete(self, messages, **options):
        self.calls.append(options)
        return types.SimpleNamespace(text=self.reply)


class AgentReactionTests(unittest.TestCase):
    def setUp(self):
        plugin._reactions = Reactions(MemoryStore())
        self.llm = FakeLlm("🎉")
        plugin._context = types.SimpleNamespace(llm=self.llm, current_cron_execution=lambda: None)
        self.addCleanup(setattr, plugin, "_reactions", None)
        self.addCleanup(setattr, plugin, "_context", None)

    def test_the_agent_reacts_through_its_own_cheap_task(self):
        plugin._react("s", "J'ai gagné mon match !")
        self.assertEqual(self.llm.calls[0]["task"], plugin.REACTION_TASK)
        self.assertEqual(plugin._reactions.get("s")[rules.key("J'ai gagné mon match !")], {"emoji": "🎉", "by": "hermes"})

    def test_the_user_reacts_through_the_app(self):
        self.assertTrue(plugin._reactions_set({"session_id": "s", "key": "abc", "emoji": "👍", "excerpt": "Done."})["ok"])
        self.assertEqual(plugin._reactions_get({"session_id": "s"})["reactions"], {"abc": {"emoji": "👍", "by": "user"}})
        self.assertEqual(plugin._reactions_set({"session_id": "s", "key": "abc", "emoji": "🦄"})["field"], "emoji")


if __name__ == "__main__":
    unittest.main()
