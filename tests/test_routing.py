import json
import types
import unittest

import hermes_stubs  # noqa: F401  (stands in for Hermes's modules)

from postal import plugin
from postal import routing


class FakeLlm:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def complete(self, messages, **options):
        self.calls.append((messages, options))
        if isinstance(self.reply, Exception):
            raise self.reply
        return types.SimpleNamespace(text=self.reply)


class ParseTests(unittest.TestCase):
    def test_json_is_read(self):
        self.assertEqual(routing.parse('{"tier": "MAX", "topic": "same", "reason": "gros refacto"}'),
                         {"tier": "max", "topic": "same", "reason": "gros refacto"})

    def test_json_inside_prose_is_read(self):
        self.assertEqual(routing.parse('Sure: {"tier":"light","topic":"new","reason":"simple question"} done')["tier"], "light")

    def test_a_bare_word_is_enough(self):
        self.assertEqual(routing.parse("standard"), {"tier": "standard", "topic": "new", "reason": ""})

    def test_nonsense_is_refused(self):
        self.assertIsNone(routing.parse(""))
        self.assertIsNone(routing.parse('{"tier": "huge"}  maybe'))

    def test_the_model_reads_the_recent_exchange_and_the_level(self):
        sent = routing.messages("Refais toute l'architecture", ["User: salut", "Hermes: bonjour", 3], "standard")
        self.assertEqual(sent[0]["role"], "system")
        self.assertIn("User: salut", sent[1]["content"])
        self.assertIn("Level in use so far: standard", sent[1]["content"])
        self.assertTrue(sent[1]["content"].endswith("Refais toute l'architecture"))


class SuggestionTests(unittest.TestCase):
    def test_a_suggestion_is_taken_once(self):
        now = [1000.0]
        suggestions = routing.Suggestions(clock=lambda: now[0])
        suggestions.put("s", "max", "debug difficile")
        self.assertEqual(suggestions.take("s"), {"tier": "max", "reason": "debug difficile"})
        self.assertIsNone(suggestions.take("s"))

    def test_an_old_suggestion_is_dropped(self):
        now = [1000.0]
        suggestions = routing.Suggestions(clock=lambda: now[0])
        suggestions.put("s", "standard", "")
        now[0] += routing.SUGGESTION_TTL + 1
        self.assertIsNone(suggestions.take("s"))

    def test_only_a_step_up_can_be_suggested(self):
        with self.assertRaises(ValueError):
            routing.Suggestions().put("s", "light", "")
        with self.assertRaises(ValueError):
            routing.Suggestions().put("", "max", "")


class RouteRpcTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, plugin, "_context", None)
        self.addCleanup(setattr, plugin, "_suggestions", routing.Suggestions())

    def test_the_route_comes_from_its_own_cheap_task(self):
        llm = FakeLlm('{"tier": "max", "topic": "new", "reason": "architecture"}')
        plugin._context = types.SimpleNamespace(llm=llm)
        answer = plugin.RPC_METHODS["route"]({"text": "Conçois l'architecture", "current": "standard"})
        self.assertEqual(answer, {"ok": True, "tier": "max", "topic": "new", "reason": "architecture"})
        self.assertEqual(llm.calls[0][1]["task"], plugin.ROUTING_TASK)
        self.assertEqual(llm.calls[0][1]["temperature"], 0)

    def test_without_models_the_app_falls_back(self):
        plugin._context = types.SimpleNamespace()
        self.assertEqual(plugin.RPC_METHODS["route"]({"text": "hi"})["error"], "unavailable")
        plugin._context = types.SimpleNamespace(llm=FakeLlm(RuntimeError("down")))
        self.assertEqual(plugin.RPC_METHODS["route"]({"text": "hi"})["error"], "unavailable")
        plugin._context = types.SimpleNamespace(llm=FakeLlm("no idea"))
        self.assertEqual(plugin.RPC_METHODS["route"]({"text": "hi"})["error"], "unreadable")
        self.assertEqual(plugin.RPC_METHODS["route"]({"text": " "})["field"], "text")

    def test_the_agents_suggestion_reaches_the_app(self):
        answer = json.loads(plugin._suggest_tool({"tier": "max", "reason": "trop dur"}, session_id="s1"))
        self.assertTrue(answer["ok"])
        self.assertEqual(plugin.RPC_METHODS["route.suggestion"]({"session_id": "s1"}),
                         {"ok": True, "suggestion": {"tier": "max", "reason": "trop dur"}})
        self.assertEqual(plugin.RPC_METHODS["route.suggestion"]({"session_id": "s1"}), {"ok": True, "suggestion": None})
        self.assertFalse(json.loads(plugin._suggest_tool({"tier": "light"}, session_id="s1"))["ok"])


if __name__ == "__main__":
    unittest.main()
