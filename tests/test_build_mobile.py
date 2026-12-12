"""scripts/build.py: the conversations role, contributes.conversations and
contributes.mobileViews, checked as Cage checks them
(internal/hostbridge/mobile_manifest.go)."""

import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


BUILD = Path(__file__).resolve().parents[1] / "scripts" / "build.py"
spec = importlib.util.spec_from_file_location("build", BUILD)
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)

BASE = {
    "name": "demo-agent",
    "displayName": "Demo",
    "version": "0.1.0",
    "description": "Reads a demo agent's conversations.",
    "engines": {"cage": ">=0.2.13"},
    "kind": "guest",
    "permissions": [],
    "categories": ["developer"],
    "roles": ["conversations"],
    "contributes": {
        "mcpServers": [{"id": "adapter", "command": ["python3", "server.py"]}],
        "conversations": [{"app": "demo", "sources": [
            {"id": "cli", "kind": "cli", "title": "CLI", "continue": {"send": True, "terminal": ["resume", "{id}"]}},
            {"id": "desktop", "kind": "desktop", "title": "桌面版", "continue": {"desktop": True}},
        ]}],
        "mobileViews": [
            {"id": "board", "title": "Board", "entry": "mobile/board.html", "server": "adapter", "agent": "demo"},
            {"id": "usage", "title": "Usage", "kind": "card", "entry": "mobile/card.html", "height": 120},
            {"id": "sync", "title": "Sync", "kind": "action", "server": "adapter", "tool": "sync_now",
             "arguments": {"full": True}, "confirm": "Sync now?", "workspace": True},
        ],
    },
}


class MobileManifestTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name) / "demo-agent"
        (self.folder / "mobile").mkdir(parents=True)
        (self.folder / "mobile" / "board.html").write_text("<p>board</p>")
        (self.folder / "mobile" / "card.html").write_text("<p>card</p>")
        (self.folder / "server.py").write_text("")

    def check(self, change=None):
        data = copy.deepcopy(BASE)
        if change:
            change(data)
        (self.folder / "plugin.json").write_text(json.dumps(data, ensure_ascii=False))
        return build.manifest(self.folder)

    def refused(self, change):
        with self.assertRaises(SystemExit) as caught:
            self.check(change)
        return str(caught.exception)

    def test_a_valid_manifest_passes(self):
        self.assertEqual(self.check()["roles"], ["conversations"])

    def test_the_market_plugins_pass(self):
        for name in ("codex-app",):
            build.manifest(build.ROOT / "plugins" / name)

    def test_engine_floor(self):
        def old(data):
            data["engines"]["cage"] = ">=0.2.12"
        self.assertIn("0.2.13", self.refused(old))

        def views_only(data):
            data["engines"]["cage"] = ">=0.2.12"
            data["roles"] = []
            del data["contributes"]["conversations"]
        self.assertIn("0.2.13", self.refused(views_only))

    def test_role_and_conversations_go_together(self):
        def no_role(data):
            data["roles"] = []
        self.assertIn("go together", self.refused(no_role))

        def no_conversations(data):
            del data["contributes"]["conversations"]
        self.assertIn("go together", self.refused(no_conversations))

        def host(data):
            data["kind"] = "host"
        self.assertIn("guest", self.refused(host))

        def no_server(data):
            data["contributes"]["mcpServers"] = []
            data["contributes"]["mobileViews"] = []
        self.assertIn("mcpServers", self.refused(no_server))

    def test_sources(self):
        cases = {
            "kind must be cli or desktop": lambda d: d["contributes"]["conversations"][0]["sources"][0].update(kind="web"),
            "not valid or is repeated": lambda d: d["contributes"]["conversations"][0]["sources"][1].update(id="cli"),
            "title is too long": lambda d: d["contributes"]["conversations"][0]["sources"][0].update(title="长" * 14),
            "one to four sources": lambda d: d["contributes"]["conversations"][0].update(sources=[]),
            "eight terminal arguments": lambda d: d["contributes"]["conversations"][0]["sources"][0]["continue"].update(
                terminal=["a"] * 9),
            "terminal argument": lambda d: d["contributes"]["conversations"][0]["sources"][0]["continue"].update(
                terminal=["--x=${HOME}"]),
            "continue": lambda d: d["contributes"]["conversations"][0]["sources"][0]["continue"].update(window=True),
            "at most four applications": lambda d: d["contributes"].update(
                conversations=[{"app": "a%d" % i, "sources": [{"id": "cli", "kind": "cli"}]} for i in range(5)]),
            "app 'Bad App'": lambda d: d["contributes"]["conversations"][0].update(app="Bad App"),
        }
        for expected, change in cases.items():
            with self.subTest(expected):
                self.assertIn(expected, self.refused(change))

    def test_mobile_views(self):
        views = lambda d: d["contributes"]["mobileViews"]
        cases = {
            "kind must be page, card or action": lambda d: views(d)[0].update(kind="panel"),
            "entry must be an HTML file": lambda d: views(d)[0].update(entry="mobile/missing.html"),
            "is not one of mcpServers": lambda d: views(d)[0].update(server="other"),
            "an action names a server and a tool": lambda d: views(d)[2].pop("tool"),
            "tool, arguments, confirm and workspace are for actions": lambda d: views(d)[0].update(tool="x"),
            "between 60 and 400": lambda d: views(d)[1].update(height=500),
            "height is for cards": lambda d: views(d)[0].update(height=100),
            "agent is for pages": lambda d: views(d)[1].update(agent="demo"),
            "arguments must be a JSON object": lambda d: views(d)[2].update(arguments=[1]),
            "confirm is too long": lambda d: views(d)[2].update(confirm="x" * 201),
            "openUrls pattern": lambda d: views(d)[0].update(openUrls=["ftp://example.com/x"]),
            "not valid or is repeated": lambda d: views(d)[1].update(id="board"),
            "at most sixteen": lambda d: d["contributes"].update(mobileViews=[
                {"id": "v%d" % i, "title": "V", "entry": "mobile/board.html"} for i in range(17)]),
        }
        for expected, change in cases.items():
            with self.subTest(expected):
                self.assertIn(expected, self.refused(change))

    def test_exact_terminal_and_actions(self):
        def source(data):
            return data["contributes"]["conversations"][0]["sources"][0]

        for args in (["resume", "--last"], ["--id={id}"], ["{id}", "{id}"]):
            self.assertIn("standalone", self.refused(lambda d: source(d)["continue"].update(terminal=args)))
        action = {"id": "fork", "title": "Fork", "confirm": "Fork this chat?", "input": "Branch"}

        def add(data, actions):
            data["engines"]["cage"] = ">=0.2.15"
            source(data).update(actions=actions)

        self.check(lambda d: add(d, [action]))
        self.assertIn("0.2.15", self.refused(lambda d: source(d).update(actions=[action])))
        for actions in ([action, action], [dict(action, confirm="")], [dict(action, tool="other")], [dict(action, input=2)]):
            self.assertIn("action", self.refused(lambda d: add(d, actions)))

    def test_mobile_pages_are_checked_for_reserved_words(self):
        (self.folder / "mobile" / "board.html").write_text("<p>runs in the guest</p>")
        self.assertIn("guest", self.refused(None))


if __name__ == "__main__":
    unittest.main()
