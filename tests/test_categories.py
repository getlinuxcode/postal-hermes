import json
import unittest

import hermes_stubs
from hermes_stubs import MemoryStore

from postal import plugin
from postal.categories import MAX_CATEGORIES, Categories


class CategoryTests(unittest.TestCase):
    def setUp(self):
        self.categories = Categories(MemoryStore(), clock=lambda: 1000.0)

    def test_the_same_category_is_reused_however_it_is_written(self):
        sport = self.categories.assign("a", "Sport", by_user=False, symbol="sportscourt")["category"]
        again = self.categories.assign("b", " sport ", by_user=False)["category"]
        self.assertEqual(again["id"], sport["id"])
        self.assertEqual(sport["symbol"], "sportscourt")
        self.assertEqual(self.categories.find("Spórt")["id"], sport["id"])
        self.assertEqual(self.categories.snapshot()["categories"][0]["count"], 2)

    def test_the_agent_leaves_a_filed_conversation_where_it_is(self):
        self.categories.assign("a", "Sport", by_user=True)
        answer = self.categories.assign("a", "Badminton", by_user=False)
        self.assertFalse(answer["ok"])
        self.assertEqual(self.categories.of("a"), "Sport")
        self.assertIn("'Sport'", self.categories.prompt("a"))
        # Unless the user asks.
        self.assertTrue(self.categories.assign("a", "Badminton", by_user=True)["ok"])
        self.assertEqual(self.categories.of("a"), "Badminton")

    def test_tells_the_agent_what_exists(self):
        self.categories.create("Sport")
        self.categories.create("Travel", "airplane")
        prompt = self.categories.prompt("new")
        self.assertIn("'Sport', 'Travel'", prompt)
        self.assertIn("make a new", prompt)

    def test_there_are_not_too_many_and_a_removed_one_frees_its_conversations(self):
        for index in range(MAX_CATEGORIES):
            self.categories.create(f"Category {index}")
        with self.assertRaises(ValueError):
            self.categories.create("One more")
        first = self.categories.snapshot()["categories"][0]
        self.categories.assign("a", first["id"], by_user=True)
        self.assertTrue(self.categories.remove(first["id"]))
        self.assertIsNone(self.categories.of("a"))
        self.assertEqual(self.categories.create("x", "../../etc")["symbol"], "folder")

    def test_each_has_a_color_which_the_user_can_change(self):
        first = self.categories.create("Sport")
        second = self.categories.create("Travel", color="teal")
        self.assertNotEqual(first["color"], second["color"])
        self.assertEqual(second["color"], "teal")
        self.assertEqual(self.categories.edit(first["id"], color="red", symbol="figure.badminton")["color"], "red")
        with self.assertRaises(ValueError):
            self.categories.edit(first["id"], color="chartreuse")


class FakeContext:
    def __init__(self):
        self.state = MemoryStore()
        self.rpc, self.tools, self.sections = {}, {}, {}

    def register_rpc(self, name, handler): self.rpc[name] = handler
    def register_hook(self, *_): pass
    def register_tool(self, **tool): self.tools[tool["name"]] = tool
    def register_platform(self, **_): pass
    def register_skill(self, *_, **__): pass
    def register_system_prompt_section(self, id, content, **_): self.sections[id] = content
    def on_unload(self, _): pass


class CategoryToolTests(unittest.TestCase):
    def setUp(self):
        hermes_stubs.SECRETS.clear()
        self.ctx = FakeContext()
        plugin.register(self.ctx)
        self.addCleanup(plugin._shutdown)

    def test_the_agent_and_the_app_share_them(self):
        tool = self.ctx.tools["postal_category"]["handler"]
        self.assertEqual(json.loads(tool({"action": "file", "category": "Sport"}, session_id="s1"))["category"], "Sport")
        snapshot = self.ctx.rpc["categories.get"]({})
        sport = snapshot["categories"][0]
        self.assertEqual(snapshot["assignments"], {"s1": sport["id"]})
        # The user moves it in the app; the agent hears of it in that conversation.
        self.ctx.rpc["categories.set"]({"session_id": "s1", "name": "Badminton"})
        self.assertIn("'Badminton'", self.ctx.sections["postal.cards"]({"platform": "tui", "session_id": "s1"}))
        self.assertFalse(json.loads(tool({"action": "file", "category": "Sport"}, session_id="s1"))["ok"])
        self.ctx.rpc["categories.set"]({"category_id": sport["id"], "rename": "Sports"})
        self.assertEqual(json.loads(tool({"action": "list"}))["categories"], ["Sports", "Badminton"])
        self.assertEqual(self.ctx.rpc["categories.set"]({"session_id": "s2", "name": ""})["ok"], True)


if __name__ == "__main__":
    unittest.main()
