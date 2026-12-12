from contextlib import closing
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parent))
import test_antigravity_app as ag
import test_codex_app as cx

PLUGINS = Path(__file__).resolve().parents[1] / "plugins"
SERVER = PLUGINS / "agent-link" / "server.py"
FAKE = """
import sys, json
turns = []
for line in sys.stdin:
    req = json.loads(line)
    if 'id' not in req:
        continue
    result = {}
    if req['method'] == 'tools/call':
        p = req['params']
        a = p['arguments']
        ident = a['account']['id']
        if p['name'] == 'conversations_list':
            rows = [dict(id=ident, source='desktop', workspace='/a' if ident=='b' else '/a/sub'),
                    dict(id=ident+'cli', source='cli', workspace='/a', updated_at=10),
                    dict(id='outside', source='desktop', workspace='/ab'),
                    dict(id='old', source='desktop', workspace='/a', archived=True)]
            data = dict(conversations=rows)
        elif p['name'] == 'conversation_send':
            turns.append(dict(prompt=a['text'], text=ident+a['id'], status='completed'))
            data = {}
        else:
            data = dict(turns=turns+[dict(prompt='other', text='unrelated')])
        result = dict(structuredContent=data)
    print(json.dumps(dict(jsonrpc='2.0', id=req['id'], result=result)), flush=True)
"""


class LinkTest(unittest.TestCase):
    def start(self, real=False, fixture=None, desktop=False, panel=False, actions=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        routes = []
        for client, alias in [('codex', 'a'), ('codex', 'b'), ('antigravity', 'c')]:
            command = [sys.executable, '-u', str(PLUGINS / (client+'-app') / 'server.py')] if real else [sys.executable, '-c', FAKE]
            routes.append(dict(client=client, account=dict(id=alias, home=tmp.name),
                               workspaces=['/a'], command=command))
        if fixture:
            routes = [routes[-1]]
            routes[0]['account']['home'] = str(fixture)
            routes[0]['workspaces'] = [getattr(self, 'project', ag.PROJECT)]
        if desktop:
            home = Path(tmp.name)
            (home / ".codex").mkdir()
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(home / ".codex/mobile.sock"))
            (home / "server.py").write_bytes((PLUGINS / "codex-app/server.py").read_bytes())
            fake = cx.FAKE_APP_SERVER.replace('originator": "cage_mobile"', 'originator": "Codex Desktop"')
            fake = fake.replace('"userAgent": "fake"', '"userAgent": "fake", "codexHome": home')
            fake = fake.replace('    elif method == "thread/resume":', """
    elif method == "thread/read":
        out({"id": ident, "result": {"thread": {"id": params["threadId"], "status": {"type": "idle"}}}})
    elif method == "thread/resume":""")
            (home / "desktop-cli.py").write_text(fake)
            routes = [routes[0]]
            routes[0].update(command=[sys.executable, "-u", str(home / "server.py")], workspaces=[tmp.name])
            self.project = tmp.name
        if actions is not None:
            for route in routes:
                route["actions"] = actions
        Path(tmp.name, 'routes.json').write_text(json.dumps(routes))
        self.p = subprocess.Popen([sys.executable, SERVER, '--project-dir', '/a', '--home', tmp.name] + (['--panel'] if panel else []),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.finish)

    def finish(self):
        self.p.stdin.close()
        self.assertEqual(self.p.wait(timeout=10), 0)
        self.p.stdout.close()

    def call(self, tool, **args):
        req = dict(jsonrpc='2.0', id=1, method='tools/call',
                   params=dict(name='link_'+tool, arguments=args))
        self.p.stdin.write(json.dumps(req)+'\n')
        self.p.stdin.flush()
        result = json.loads(self.p.stdout.readline())['result']
        if result.get('isError'):
            raise ValueError(result['content'][0]['text'])
        return json.loads(result['content'][0]['text'])

    def test_routing(self):
        self.start()
        peers = self.call('peers', client='codex', exclude_id='acli')['peers']
        self.assertEqual([r['id'] for r in peers], ['b', 'bcli', 'a'])
        for client, account, expected in [('codex', 'b', 'bb'), ('antigravity', 'c', 'cc')]:
            sent = self.call('send', client=client, account=account, text='你好')
            self.assertEqual(self.call('reply', ticket=sent['ticket'])['text'], expected)
        sent = self.call('send', target=peers[-1]['target'], text='follow up')
        self.assertEqual(sent['peer']['id'], 'a')
        with self.assertRaises(ValueError):
            self.call('send', target='unknown', text='do not reroute')
        with self.assertRaises(ValueError):
            self.call('send', client='codex', text='x', home='/tmp')

    def test_antigravity_roundtrip(self):
        fixture = ag.LiveBase()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.start(real=True, fixture=fixture.home)
        ag.FakeLanguageServer.routes[ag.LS + "SendUserCascadeMessage"] = (200, {})
        fixture.trajectory([ag.live_user("previous")])
        sent = self.call("send", client="antigravity", text="你好")
        body = ag.FakeLanguageServer.calls[0][2]
        self.assertEqual(body["clientMessageId"], sent["ticket"])
        prompt = body["items"][0]["text"]
        self.assertTrue(prompt.endswith("你好"))
        fixture.trajectory([ag.live_user(prompt), ag.live_answer("收到")])
        self.assertEqual(self.call("reply", ticket=sent["ticket"])["text"], "收到")

    def test_new_antigravity(self):
        fixture = ag.LiveBase()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.project = str(fixture.home)
        with closing(sqlite3.connect(fixture.home / ag.server.SUMMARIES)) as db, db:
            db.execute("UPDATE conversation_summaries SET workspace_uris=?", (json.dumps([fixture.home.as_uri()]),))
        self.start(real=True, fixture=fixture.home)
        path = "/product.v1.ConversationService/CreateConversation"
        new = "88888888-7777-4666-8555-444444444444"
        ag.FakeLanguageServer.routes[path] = (200, {"conversation": {"id": new}})
        fixture.trajectory([ag.live_user("pending")])
        sent = self.call("send", client="antigravity", account="c", new_session=True,
                         text="新会话", project=self.project)
        self.assertTrue(sent["created"])
        self.assertEqual(sent["peer"]["id"], new)
        self.assertEqual(sent["peer"]["source"], "desktop")
        self.assertEqual(ag.FakeLanguageServer.calls[0][0], path)
        body = ag.FakeLanguageServer.calls[0][2]
        self.assertEqual(body["projectId"], "proj-1")
        prompt = body["prompt"][0]["text"]
        fixture.trajectory([ag.live_user(prompt), ag.live_answer("收到")])
        self.assertEqual(self.call("reply", ticket=sent["ticket"])["text"], "收到")
        with self.assertRaises(ValueError):
            self.call("stop", ticket=sent["ticket"])

    def test_codex_approval(self):
        self.start(desktop=True, panel=True)
        sent = self.call("send", client="codex", account="a", new_session=True,
                         project=self.project, text="check")
        ticket = sent["ticket"]
        self.assertEqual(sent["peer"]["id"], cx.NEW)
        self.assertEqual(self.call("activity")[0]["ticket"], ticket)
        approval = cx.wait_for(lambda: self.call("review", ticket=ticket).get("approval"))
        self.assertEqual(approval["tool"], "shell")
        reply = self.call("reply", ticket=ticket)
        self.assertTrue(reply["needs_approval"])
        self.assertNotIn("approval", reply)
        for bad in [dict(approval="stale", allow=True), dict(approval=approval["id"], allow="false")]:
            with self.assertRaises(ValueError):
                self.call("decide", ticket=ticket, **bad)
        self.assertTrue(self.call("decide", ticket=ticket, approval=approval["id"], allow=False)["submitted"])
        cx.wait_for(lambda: self.call("reply", ticket=ticket).get("status") == "completed")
        with self.assertRaises(ValueError):
            self.call("decide", ticket=ticket, approval=approval["id"], allow=True)
        with self.assertRaises(ValueError):
            self.call("stop", ticket=ticket)
        again = self.call("send", target=sent["peer"]["target"], text="another")
        cx.wait_for(lambda: self.call("reply", ticket=again["ticket"]).get("can_stop"))
        self.assertTrue(self.call("stop", ticket=again["ticket"])["stop_requested"])

    def test_no_panel_and_limited_route(self):
        self.start(desktop=True, actions=["reply"])
        self.assertEqual(self.call("accounts", project=self.project)[0]["actions"], ["reply"])
        with self.assertRaisesRegex(ValueError, "allow create"):
            self.call("send", client="codex", project=self.project, text="x", new_session=True)
        with self.assertRaisesRegex(ValueError, "Unknown tool"):
            self.call("decide", ticket="unknown", approval="x", allow=True)

    def test_new_session_restrictions(self):
        self.start()
        self.assertEqual(len(self.call("accounts", client="codex")), 2)
        for flags in [{"project":"/a"}, {"target":"x"}, {"account":"a", "project":"/ab"},
                      {"new_session": "yes"}, {"account":"missing"}]:
            with self.assertRaises(ValueError):
                self.call("send", **dict({"client":"codex", "new_session":True, "text":"x"}, **flags))
        with self.assertRaises(ValueError):
            self.call("send", client="antigravity", account="c", new_session=True, surface="cli", text="x")

    def test_real_adapters_empty_home(self):
        self.start(real=True)
        self.assertEqual(self.call('peers'), {'peers': [], 'errors': []})


if __name__ == '__main__':
    unittest.main()
