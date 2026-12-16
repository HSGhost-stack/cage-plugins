from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tarfile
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
    def start(self, real=False, fixture=None, desktop=False, panel=False, actions=None, project_dir='/a', shared_roots=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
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
            app = home / "codex-app"
            app.mkdir()
            (app / "server.py").write_bytes((PLUGINS / "codex-app/server.py").read_bytes())
            fake = cx.FAKE_APP_SERVER.replace('originator": "cage_mobile"', 'originator": "Codex Desktop"')
            fake = fake.replace('"userAgent": "fake"', '"userAgent": "fake", "codexHome": home')
            fake = fake.replace('    elif method == "thread/resume":', """
    elif method == "thread/read":
        out({"id": ident, "result": {"thread": {"id": params["threadId"], "status": {"type": "idle"}}}})
    elif method == "thread/resume":""")
            (app / "desktop-cli.py").write_text(fake)
            routes = [routes[0]]
            routes[0].update(command=[sys.executable, "-u", str(app / "server.py")], workspaces=[tmp.name])
            self.project = tmp.name
        if actions is not None:
            for route in routes:
                route["actions"] = actions
        Path(tmp.name, 'routes.json').write_text(json.dumps(routes))
        cmd = [sys.executable, SERVER, '--project-dir', project_dir, '--home', tmp.name]
        if panel:
            cmd.append('--panel')
        if shared_roots is not None:
            cmd.extend(['--shared-roots', str(shared_roots)])
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.finish)

    def tools_list(self):
        req = dict(jsonrpc='2.0', id=2, method='tools/list', params={})
        self.p.stdin.write(json.dumps(req) + '\n')
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())['result']['tools']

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
                         text="新会话", project=self.project, model="pro")
        self.assertTrue(sent["created"])
        self.assertEqual(sent["peer"]["id"], new)
        self.assertEqual(sent["peer"]["source"], "desktop")
        self.assertEqual(ag.FakeLanguageServer.calls[0][0], path)
        body = ag.FakeLanguageServer.calls[0][2]
        self.assertEqual(body["projectId"], "proj-1")
        self.assertEqual(body["model"], "pro")
        prompt = body["prompt"][0]["text"]
        fixture.trajectory([ag.live_user(prompt), ag.live_answer("收到")])
        self.assertEqual(self.call("reply", ticket=sent["ticket"])["text"], "收到")
        with self.assertRaises(ValueError):
            self.call("stop", ticket=sent["ticket"])

    def test_antigravity_model_fallback_and_limits(self):
        fixture = ag.LiveBase()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.project = str(fixture.home)
        self.start(real=True, fixture=fixture.home)
        sent = self.call("send", client="antigravity", project=self.project,
                         new_session=True, text="fallback", model="pro")
        args = (fixture.home / "agentapi-call.txt").read_text().splitlines()
        self.assertEqual(args[2:4], ["new-conversation", "--model=pro"])
        self.assertEqual(sent["peer"]["id"], "99999999-8888-4777-8666-555555555555")
        with self.assertRaises(ValueError):
            self.call("send", client="antigravity", project=self.project,
                      new_session=True, text="bad", model="--inject")

    def test_app_schema_is_independent_of_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            for client, versions, options in [
                ("codex", ["0.2.2", "0.2.3"], {"model", "effort", "sandbox", "approval_policy"}),
                ("antigravity", ["0.2.4", "0.2.6", "0.2.5"], {"model"}),
            ]:
                name = client + "-app"
                for version in [None, *versions]:
                    with self.subTest(client=client, version=version):
                        script = PLUGINS / name / "server.py"
                        if version:
                            script = Path(tmp) / name / "server.py"
                            script.parent.mkdir(exist_ok=True)
                            archive = PLUGINS.parent / "dist" / f"{name}-{version}.tar.gz"
                            with tarfile.open(archive) as tar:
                                script.write_bytes(tar.extractfile(name + "/server.py").read())
                        for bridged in (False, True):
                            cmd = [sys.executable, "-u"]
                            if bridged:
                                cmd.extend([SERVER.with_name("app_bridge.py"), client])
                            req = dict(jsonrpc="2.0", id=1, method="tools/list")
                            result = subprocess.run([*cmd, script], text=True, input=json.dumps(req) + "\n",
                                                    capture_output=True, check=True, timeout=10)
                            tools = json.loads(result.stdout)["result"]["tools"]
                            schema = next(t["inputSchema"] for t in tools if t["name"] == "conversation_send")
                            expected = options if bridged or version == versions[-1] else set()
                            self.assertEqual(options.intersection(schema["properties"]), expected)

    def test_codex_link_options(self):
        self.start(desktop=True, panel=True)
        sent = self.call("send", client="codex", account="a", new_session=True,
                         project=self.project, text="check", model="test-model", effort="high",
                         approval_policy="on-request", sandbox="read-only")
        messages = self.home / ".codex" / "fake-server.jsonl"
        def requests(method):
            return [m["params"] for m in map(json.loads, messages.read_text().splitlines())
                    if m.get("method") == method]
        thread, turn = requests("thread/start")[0], requests("turn/start")[0]
        for params in (thread, turn):
            self.assertEqual(params["model"], "test-model")
            self.assertEqual(params["approvalPolicy"], "on-request")
        self.assertEqual(thread["sandbox"], "read-only")
        self.assertEqual(turn["effort"], "high")
        self.assertEqual(turn["sandboxPolicy"], {"type": "readOnly"})
        ticket = sent["ticket"]
        approval = cx.wait_for(lambda: self.call("review", ticket=ticket).get("approval"))
        self.call("decide", ticket=ticket, approval=approval["id"], allow=False)
        cx.wait_for(lambda: self.call("reply", ticket=ticket).get("status") == "completed")
        self.call("send", target=sent["peer"]["target"], text="next")
        self.assertTrue({"model", "effort", "approvalPolicy", "sandboxPolicy"}.isdisjoint(
            requests("turn/start")[-1]))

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

    def test_config_hot_reload_by_mtime(self):
        self.start(panel=True)
        routes_path = self.home / "routes.json"
        routes = json.loads(routes_path.read_text(encoding="utf8"))
        # Initially only /a is authorized.
        accts_b = self.call("accounts", project="/b")
        self.assertTrue(all(not a["project_allowed"] for a in accts_b))
        self.assertEqual(accts_b[0]["workspaces"], ["/a"])

        # Add /b only for codex/a; server must reload on mtime/size change without restart.
        routes[0]["workspaces"].append("/b")
        routes_path.write_text(json.dumps(routes), encoding="utf8")
        st = routes_path.stat()
        os.utime(routes_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

        accts_b = self.call("accounts", project="/b")
        by_key = {(a["client"], a["account"]): a for a in accts_b}
        self.assertTrue(by_key[("codex", "a")]["project_allowed"])
        self.assertEqual(by_key[("codex", "a")]["workspaces"], ["/a", "/b"])
        self.assertFalse(by_key[("codex", "b")]["project_allowed"])

        # Send a message in /a, then revoke /a and confirm existing ticket respects revocation.
        sent = self.call("send", client="codex", account="b", text="hello")
        self.assertEqual(self.call("reply", ticket=sent["ticket"])["text"], "bb")

        # Broken JSON raises an error while leaving prior routes intact and reporting config_error in panel state.
        routes_path.write_text("{broken", encoding="utf8")
        st = routes_path.stat()
        os.utime(routes_path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000))
        with self.assertRaises(ValueError):
            self.call("accounts", project="/b")
        state = self.call("state")
        self.assertTrue(state["config_error"])

        # Restore valid JSON with codex/b workspaces emptied; ticket for codex/b is now refused.
        routes[1]["workspaces"] = []
        routes_path.write_text(json.dumps(routes), encoding="utf8")
        st = routes_path.stat()
        os.utime(routes_path, ns=(st.st_atime_ns, st.st_mtime_ns + 3_000_000))
        self.assertEqual(self.call("state")["config_error"], "")
        with self.assertRaisesRegex(ValueError, "no longer active"):
            self.call("reply", ticket=sent["ticket"])

    def test_panel_state_and_authorize_explicit_boundary(self):
        # Non-panel server must never expose link_state or link_authorize.
        self.start(panel=False)
        names = {t["name"] for t in self.tools_list()}
        self.assertNotIn("link_state", names)
        self.assertNotIn("link_authorize", names)
        with self.assertRaisesRegex(ValueError, "Unknown tool"):
            self.call("state")
        with self.assertRaisesRegex(ValueError, "Unknown tool"):
            self.call("authorize", action="add", workspace="/a", targets=[{"client": "codex", "account": "a"}])
        self.finish()

        # Panel mode with shared roots: default project dir_a is NOT initially authorized.
        with tempfile.TemporaryDirectory() as proj_root:
            root = Path(proj_root).resolve()
            dir_a = root / "GraphTest"
            dir_b = root / "Cage"
            dir_c = root / "GameAutoDev"
            for d in (dir_a, dir_b, dir_c):
                d.mkdir()
            search_status = root / "search.status.json"
            search_status.write_text(json.dumps({"roots": [str(dir_a), str(dir_b), str(dir_c)]}), encoding="utf8")

            self.start(desktop=True, panel=True, project_dir=str(dir_a), shared_roots=search_status)
            # Re-point routes to authorize only dir_b (leaving dir_a and dir_c unauthorized).
            routes_path = self.home / "routes.json"
            routes = json.loads(routes_path.read_text(encoding="utf8"))
            routes[0]["workspaces"] = [str(dir_b)]
            routes.append(dict(routes[0], account={"id": "extra", "home": routes[0]["account"]["home"]}, workspaces=[str(dir_b)]))
            routes_path.write_text(json.dumps(routes), encoding="utf8")
            st = routes_path.stat()
            os.utime(routes_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

            state = self.call("state")
            self.assertEqual(state["default_project"], str(dir_a))
            self.assertEqual(state["shared_projects"], [str(dir_a), str(dir_b), str(dir_c)])
            by_path = {p["path"]: p for p in state["projects"]}
            self.assertEqual(by_path[str(dir_a)]["desktop_authorized_count"], 0)
            self.assertEqual(by_path[str(dir_b)]["desktop_authorized_count"], 2)

            # New session in unauthorized dir_c must still fail.
            with self.assertRaises(ValueError):
                self.call("send", client="codex", account="a", new_session=True, project=str(dir_c), text="hi")

            # Missing directory cannot be authorized.
            with self.assertRaisesRegex(ValueError, "does not exist"):
                self.call("authorize", action="add", workspace=str(root / "Missing"),
                          targets=[{"client": "codex", "account": "a"}])

            # Authorize dir_c explicitly ONLY for codex/a; codex/extra must remain unauthorized for dir_c.
            res = self.call("authorize", action="add", workspace=str(dir_c),
                            targets=[{"client": "codex", "account": "a"}])
            self.assertTrue(res["updated"])
            accts_c = {a["account"]: a for a in self.call("accounts", project=str(dir_c))}
            self.assertTrue(accts_c["a"]["project_allowed"])
            self.assertFalse(accts_c["extra"]["project_allowed"])

            sent = self.call("send", client="codex", account="a", new_session=True, project=str(dir_c), text="check")
            self.assertEqual(sent["peer"]["workspace"], str(dir_c))

            # Revoke dir_c explicitly and verify creation is refused again.
            self.call("authorize", action="remove", workspace=str(dir_c),
                      targets=[{"client": "codex", "account": "a"}])
            with self.assertRaises(ValueError):
                self.call("send", client="codex", account="a", new_session=True, project=str(dir_c), text="blocked")

    def test_fallback_local_routes_and_configure_add_workspace(self):
        sys.path.insert(0, str(PLUGINS / "agent-link"))
        import server as link_server

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir).resolve()
            dir_a = tmp / "proj-a"
            dir_b = tmp / "proj-b"
            acc_home = tmp / "acc-home"
            for d in (dir_a, dir_b, acc_home):
                d.mkdir()
            fallback = tmp / "local-routes.json"
            primary = tmp / "home" / "routes.json"
            fallback.write_text(json.dumps([
                {
                    "client": "codex",
                    "account": {"id": "default", "home": str(acc_home)},
                    "workspaces": [str(dir_a)],
                    "command": [sys.executable, "-c", FAKE],
                }
            ]), encoding="utf8")

            relay = link_server.Relay(primary, str(dir_b), panel=True, fallback=fallback, writable=primary)
            self.addCleanup(relay.close)
            st0 = relay.call("link_state", {})
            self.assertTrue(st0["using_fallback"])
            self.assertEqual(st0["config_path"], str(fallback))
            self.assertFalse(relay.call("link_accounts", {})[0]["project_allowed"])

            # Authorizing via panel writes primary routes.json without modifying local-routes.json.
            relay.call("link_authorize", {"action": "add", "workspace": str(dir_b),
                                          "targets": [{"client": "codex", "account": "default"}]})
            self.assertTrue(primary.is_file())
            self.assertEqual(json.loads(fallback.read_text(encoding="utf8"))[0]["workspaces"], [str(dir_a)])
            st1 = relay.call("link_state", {})
            self.assertFalse(st1["using_fallback"])
            self.assertEqual(st1["config_path"], str(primary))
            self.assertTrue(relay.call("link_accounts", {})[0]["project_allowed"])

            # configure.py --add-workspace appends cleanly while duplicate without flag errors.
            cfg_script = PLUGINS / "agent-link" / "configure.py"
            cfg_home = tmp / "cfg-home"
            adapter = PLUGINS / "codex-app" / "server.py"
            subprocess.run([sys.executable, str(cfg_script), "codex", "work", str(dir_a),
                            "--account-home", str(acc_home), "--adapter", str(adapter), "--home", str(cfg_home)],
                           check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            dup = subprocess.run([sys.executable, str(cfg_script), "codex", "work", str(dir_b),
                                  "--home", str(cfg_home)],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.assertNotEqual(dup.returncode, 0)
            subprocess.run([sys.executable, str(cfg_script), "codex", "work", str(dir_b),
                            "--add-workspace", "--home", str(cfg_home)],
                           check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            saved = json.loads((cfg_home / "routes.json").read_text(encoding="utf8"))
            self.assertEqual(saved[0]["workspaces"], [str(dir_a), str(dir_b)])

    def test_generic_passthrough_precedence_and_security_ceiling(self):
        rich_adapter = r"""
import sys, json
supported = sys.argv[1].split(",") if len(sys.argv) > 1 and sys.argv[1] else []
log_path = sys.argv[2]
turns = []
for line in sys.stdin:
    req = json.loads(line)
    if "id" not in req:
        continue
    m = req["method"]
    result = {}
    if m == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}
    elif m == "tools/list":
        props = {"account": {"type": "object"}, "id": {"type": "string"}, "workspace": {"type": "string"},
                 "source": {"type": "string"}, "text": {"type": "string"}, "request_id": {"type": "string"}}
        for k in supported:
            props[k] = {"type": "string"}
        result = {"tools": [{"name": "conversation_send", "inputSchema": {"type": "object", "properties": props}}]}
    elif m == "tools/call":
        p = req["params"]
        a = p["arguments"]
        if p["name"] == "conversations_list":
            data = {"conversations": [{"id": "existing-1", "source": "desktop", "workspace": a["workspaces"][0], "updated_at": 100}]}
        elif p["name"] == "conversation_send":
            with open(log_path, "a", encoding="utf8") as out:
                out.write(json.dumps({k: v for k, v in a.items() if k in ("id", "model", "effort", "approval_policy", "sandbox")}) + "\n")
            cid = a["id"] or "new-1"
            turns.append({"prompt": a["text"], "text": "ok", "status": "completed"})
            data = {"id": cid, "source": a["source"], "workspace": a["workspace"]}
        else:
            data = {"turns": turns}
        result = {"structuredContent": data}
    print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}), flush=True)
"""
        sys.path.insert(0, str(PLUGINS / "agent-link"))
        import server as link_server

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir).resolve()
            proj = tmp / "proj"
            acc_home = tmp / "acc"
            proj.mkdir()
            acc_home.mkdir()
            log_full = tmp / "full.jsonl"
            log_partial = tmp / "partial.jsonl"
            routes_path = tmp / "routes.json"
            routes_path.write_text(json.dumps([
                {
                    "client": "codex",
                    "account": {"id": "default", "home": str(acc_home)},
                    "workspaces": [str(proj)],
                    "command": [sys.executable, "-c", rich_adapter, "model,effort,approval_policy,sandbox", str(log_full)],
                },
                {
                    "client": "custom-agent",
                    "account": {"id": "only-model", "home": str(acc_home)},
                    "workspaces": [str(proj)],
                    "command": [sys.executable, "-c", rich_adapter, "model", str(log_partial)],
                },
            ]), encoding="utf8")

            # Panel off hides link_defaults.
            relay_non_panel = link_server.Relay(routes_path, str(proj), panel=False)
            self.addCleanup(relay_non_panel.close)
            self.assertNotIn("link_defaults", {t["name"] for t in relay_non_panel.tools})

            relay = link_server.Relay(routes_path, str(proj), panel=True)
            self.addCleanup(relay.close)
            self.assertIn("link_defaults", {t["name"] for t in relay.tools})

            # Tier 3: no defaults and no explicit args -> empty applied_options (follow agent defaults).
            r0 = relay.call("link_send", {"client": "codex", "account": "default", "new_session": True, "text": "t0"})
            self.assertEqual(r0["applied_options"], {})

            # Security ceiling: without panel default allowing never/danger-full-access, AI cannot escalate.
            with self.assertRaisesRegex(ValueError, "Cannot loosen approval_policy"):
                relay.call("link_send", {"client": "codex", "account": "default", "new_session": True,
                                         "approval_policy": "never", "text": "escalate"})
            with self.assertRaisesRegex(ValueError, "Cannot loosen sandbox"):
                relay.call("link_send", {"client": "codex", "account": "default", "new_session": True,
                                         "sandbox": "danger-full-access", "text": "escalate"})

            # Tightening (explicit approval / read-only) is allowed even when Agent Link defaults are unset.
            r1 = relay.call("link_send", {"client": "codex", "account": "default", "new_session": True,
                                          "effort": "high", "approval_policy": "on-request", "sandbox": "read-only", "text": "t1"})
            self.assertEqual(r1["applied_options"], {"effort": "high", "approval_policy": "on-request", "sandbox": "read-only"})

            # Tier 2: set global defaults in panel -> saved atomically as object wrapper and hot-reloaded.
            relay.call("link_defaults", {
                "scope": "global",
                "defaults": {"model": "base-model", "effort": "medium", "approval_policy": "never", "sandbox": "danger-full-access"},
            })
            # Set route-specific model override for codex/default.
            relay.call("link_defaults", {
                "scope": "route", "client": "codex", "account": "default",
                "defaults": {"model": "gpt-6.3-astra"},
            })
            r2 = relay.call("link_send", {"client": "codex", "account": "default", "new_session": True, "text": "t2"})
            self.assertEqual(r2["applied_options"], {
                "model": "gpt-6.3-astra", "effort": "medium", "approval_policy": "never", "sandbox": "danger-full-access",
            })

            # Tier 1: explicit override beats defaults, and tightening below configured default is allowed.
            r3 = relay.call("link_send", {"client": "codex", "account": "default", "new_session": True,
                                          "model": "gpt-6.2-sol", "effort": "high", "approval_policy": "on-request", "text": "t3"})
            self.assertEqual(r3["applied_options"], {
                "model": "gpt-6.2-sol", "effort": "high", "approval_policy": "on-request", "sandbox": "danger-full-access",
            })

            # Continuing existing conversation does NOT clobber model with default, but keeps effort/policy defaults.
            r4 = relay.call("link_send", {"client": "codex", "account": "default", "text": "t4-follow"})
            self.assertEqual(r4["applied_options"], {
                "effort": "medium", "approval_policy": "never", "sandbox": "danger-full-access",
            })

            # Partial/future generic adapter: unsupported global defaults are gracefully skipped; supported model applied.
            r5 = relay.call("link_send", {"client": "custom-agent", "account": "only-model", "new_session": True, "text": "t5"})
            self.assertEqual(r5["applied_options"], {"model": "base-model"})
            self.assertEqual(r5["skipped_options"], {"effort": "medium", "approval_policy": "never", "sandbox": "danger-full-access"})

            # Fail closed when caller EXPLICITLY asks partial adapter for an unsupported policy/effort.
            with self.assertRaisesRegex(ValueError, "does not support overriding approval_policy"):
                relay.call("link_send", {"client": "custom-agent", "account": "only-model", "new_session": True,
                                         "approval_policy": "on-request", "text": "must-fail"})
            with self.assertRaisesRegex(ValueError, "does not support overriding effort"):
                relay.call("link_send", {"client": "custom-agent", "account": "only-model", "new_session": True,
                                         "effort": "high", "text": "must-fail"})

            # Clear global defaults back to follow target agent defaults.
            relay.call("link_defaults", {
                "scope": "global",
                "defaults": {"model": "", "effort": "", "approval_policy": "", "sandbox": ""},
            })
            relay.call("link_defaults", {
                "scope": "route", "client": "codex", "account": "default",
                "defaults": {"model": ""},
            })
            r6 = relay.call("link_send", {"client": "codex", "account": "default", "new_session": True, "text": "t6"})
            self.assertEqual(r6["applied_options"], {})

            # Verify logged adapter arguments match.
            full_calls = [json.loads(x) for x in log_full.read_text(encoding="utf8").splitlines()]
            self.assertEqual(full_calls[0], {"id": ""})
            self.assertEqual(full_calls[2], {"id": "", "model": "gpt-6.3-astra", "effort": "medium",
                                             "approval_policy": "never", "sandbox": "danger-full-access"})
            self.assertEqual(full_calls[4], {"id": "existing-1", "effort": "medium",
                                             "approval_policy": "never", "sandbox": "danger-full-access"})
            partial_calls = [json.loads(x) for x in log_partial.read_text(encoding="utf8").splitlines()]
            self.assertEqual(partial_calls[0], {"id": "", "model": "base-model"})

            # configure.py preserves object wrapper {"defaults": ..., "routes": [...]}.
            proj2 = tmp / "proj2"
            proj2.mkdir()
            relay.call("link_defaults", {"scope": "global", "defaults": {"effort": "high"}})
            cfg_script = PLUGINS / "agent-link" / "configure.py"
            subprocess.run([sys.executable, str(cfg_script), "codex", "default", str(proj2),
                            "--add-workspace", "--home", str(tmp)],
                           check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            doc_after = json.loads(routes_path.read_text(encoding="utf8"))
            self.assertEqual(doc_after["defaults"], {"effort": "high"})
            self.assertIn(str(proj2), doc_after["routes"][0]["workspaces"])

    def test_panel_ui_script_behavior(self):
        app_js = PLUGINS / "agent-link" / "view" / "app.js"
        harness = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

class FakeOption {
  constructor(text, value) { this.text = text; this.value = value === undefined ? text : value; }
}
class FakeElement {
  constructor(id = '', tag = 'div') {
    this.id = id;
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.dataset = {};
    this.style = { setProperty() {} };
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.indeterminate = false;
    this.open = false;
    this.textContent = '';
    this._value = '';
    this._selectedIndex = 0;
  }
  get value() {
    if (this.tagName === 'SELECT' && this.children.length) {
      const opt = this.children[this._selectedIndex];
      return opt ? opt.value : this._value;
    }
    return this._value;
  }
  set value(v) {
    this._value = String(v);
    if (this.tagName === 'SELECT') {
      const idx = this.children.findIndex(c => c.value === this._value);
      this._selectedIndex = idx >= 0 ? idx : 0;
    }
  }
  get selectedIndex() { return this._selectedIndex; }
  set selectedIndex(i) { this._selectedIndex = i; }
  get childElementCount() { return this.children.length; }
  replaceChildren(...nodes) {
    this.children = nodes.map(n => typeof n === 'string' ? {textContent: n} : n);
    if (this.tagName === 'SELECT') {
      this._selectedIndex = this.children.length ? 0 : -1;
      this._value = this.children[0]?.value ?? '';
    }
  }
  append(...nodes) { this.children.push(...nodes); }
  setAttribute() {}
  focus() {}
  querySelectorAll(sel) {
    const out = [];
    const walk = node => {
      if (!node || !node.children) return;
      for (const c of node.children) {
        if (sel === 'input[type=checkbox]' && c.tagName === 'INPUT' && c.type === 'checkbox') out.push(c);
        else if (sel === 'input[type=checkbox]:checked' && c.tagName === 'INPUT' && c.type === 'checkbox' && c.checked) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
}

const ids = [
  'refresh','error','project','custom-project-row','custom-project','apply-custom','project-meta',
  'account','scope','account-defaults','send-override-details','send-model','send-effort','send-approval','send-sandbox',
  'auth-helper','auth-helper-text','jump-wrap','jump-authorized','quick-auth-wrap',
  'quick-all','quick-targets','quick-authorize','text','powers','send',
  'defaults-details','defaults-summary','defaults-hint','defaults-scope','defaults-support',
  'def-model','def-effort','def-approval','def-sandbox','defaults-clear','defaults-save',
  'auth-details','auth-summary',
  'config-source','no-routes','routes-list','status','empty','tickets','detail','where','prompt',
  'progress','answer','request','tool','warning','input','deny','allow','stop'
];
const selectIds = new Set(['project','account','tickets','defaults-scope','def-effort','def-approval','def-sandbox','send-effort','send-approval','send-sandbox']);
const elements = new Map(ids.map(id => [id, new FakeElement(id, selectIds.has(id) ? 'select' : 'div')]));
let messageHandler = null;
let routesAuth = { '/p/cage': true, '/p/graph': false };
let globalDefaults = {};
let routeDefaults = {};
const rpcCalls = [];

const parentWin = {
  postMessage(msg) {
    rpcCalls.push(msg);
    let result = {};
    if (msg.method === 'ui/initialize') {
      result = { theme: { scheme: 'light', tokens: {} }, state: null };
    } else if (msg.method === 'ui/confirm') {
      result = { confirmed: true };
    } else if (msg.method === 'tools/call') {
      const { name, arguments: args } = msg.params;
      if (name === 'link_state') {
        const cur = args.project || '/p/graph';
        const cnt = p => (routesAuth[p] ? 1 : 0);
        const eff = Object.assign({}, globalDefaults, routeDefaults);
        result = { content: [{ type: 'text', text: JSON.stringify({
          default_project: '/p/graph',
          selected_project: cur,
          config_path: '/tmp/routes.json',
          primary_config: '/tmp/routes.json',
          using_fallback: false,
          config_error: '',
          defaults: globalDefaults,
          shared_projects: ['/p/graph', '/p/cage'],
          projects: [
            { path: '/p/graph', active: true, shared: true, exists: true, authorized_count: cnt('/p/graph'), desktop_authorized_count: cnt('/p/graph') },
            { path: '/p/cage', active: false, shared: true, exists: true, authorized_count: cnt('/p/cage'), desktop_authorized_count: cnt('/p/cage') },
          ],
          routes: [{
            client: 'codex', account: 'default', surfaces: ['desktop'], actions: ['create','send','reply'],
            workspaces: Object.keys(routesAuth).filter(k => routesAuth[k]), can_create_desktop: true,
            defaults: routeDefaults, effective_defaults: eff,
            supported_options: ['model','effort','approval_policy','sandbox'],
          }],
        }) }] };
      } else if (name === 'link_accounts') {
        const proj = args.project || '/p/graph';
        const eff = Object.assign({}, globalDefaults, routeDefaults);
        result = { content: [{ type: 'text', text: JSON.stringify([
          { client: 'codex', account: 'default', surfaces: ['desktop'], actions: ['create','send','reply'], project: proj,
            project_allowed: !!routesAuth[proj], workspaces: Object.keys(routesAuth).filter(k => routesAuth[k]),
            defaults: eff, supported_options: ['model','effort','approval_policy','sandbox'] }
        ]) }] };
      } else if (name === 'link_activity') {
        result = { content: [{ type: 'text', text: '[]' }] };
      } else if (name === 'link_authorize') {
        routesAuth[args.workspace] = (args.action === 'add');
        result = { content: [{ type: 'text', text: JSON.stringify({ updated: true }) }] };
      } else if (name === 'link_defaults') {
        const target = args.scope === 'global' ? globalDefaults : routeDefaults;
        for (const [k, v] of Object.entries(args.defaults || {})) {
          if (v === '') delete target[k];
          else target[k] = v;
        }
        result = { content: [{ type: 'text', text: JSON.stringify({ updated: true }) }] };
      } else if (name === 'link_send') {
        result = { content: [{ type: 'text', text: JSON.stringify({ sent: true, created: true, ticket: 't-1', peer: { client: 'codex', account: 'default', id: 'id-1', workspace: args.project } }) }] };
      } else if (name === 'link_review') {
        result = { content: [{ type: 'text', text: JSON.stringify({ status: 'completed', prompt: 'hi', text: 'ok' }) }] };
      }
    }
    queueMicrotask(() => messageHandler({ source: parentWin, data: { jsonrpc: '2.0', id: msg.id, result } }));
  }
};

const document = {
  documentElement: new FakeElement('html', 'html'),
  getElementById: id => elements.get(id),
  createElement: tag => new FakeElement('', tag),
  createTextNode: text => ({ textContent: text }),
  querySelectorAll: () => [...elements.values()],
};
const sandbox = {
  document,
  window: { addEventListener: (ev, fn) => { if (ev === 'message') messageHandler = fn; } },
  parent: parentWin,
  Option: FakeOption,
  Map,
  Set,
  Promise,
  JSON,
  Date,
  Error,
  setTimeout,
  clearTimeout,
};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), sandbox);

const flush = () => new Promise(r => setTimeout(r, 30));
(async () => {
  await flush();
  assert.strictEqual(elements.get('auth-helper').hidden, false, 'helper must show when /p/graph has 0 authorized accounts');
  assert.strictEqual(elements.get('account').disabled, true, 'account dropdown disabled when unauthorized');
  assert.strictEqual(elements.get('jump-authorized').children.length, 1, 'jump pill for /p/cage shown');

  // Click jump pill to switch to already-authorized /p/cage.
  elements.get('jump-authorized').children[0].onclick();
  await flush();
  assert.strictEqual(elements.get('project').value, '/p/cage');
  assert.strictEqual(elements.get('auth-helper').hidden, true);
  assert.strictEqual(elements.get('account').disabled, false);

  // Switch back to /p/graph, check account checkbox, authorize via ui/confirm -> link_authorize.
  elements.get('project').value = '/p/graph';
  elements.get('project').onchange();
  await flush();
  const cbs = elements.get('quick-targets').querySelectorAll('input[type=checkbox]');
  assert.strictEqual(cbs.length, 1);
  cbs[0].checked = true;
  elements.get('quick-authorize').onclick();
  await flush();
  assert.ok(rpcCalls.some(c => c.method === 'ui/confirm'), 'explicit ui/confirm required');
  assert.ok(rpcCalls.some(c => c.method === 'tools/call' && c.params.name === 'link_authorize' && c.params.arguments.workspace === '/p/graph'));
  assert.strictEqual(elements.get('account').disabled, false);

  // Save global defaults via panel UI (requires ui/confirm -> link_defaults).
  elements.get('def-effort').value = 'medium';
  elements.get('def-approval').value = 'never';
  elements.get('def-sandbox').value = 'danger-full-access';
  elements.get('defaults-save').onclick();
  await flush();
  const defCall = rpcCalls.find(c => c.method === 'tools/call' && c.params.name === 'link_defaults');
  assert.ok(defCall && defCall.params.arguments.scope === 'global' && defCall.params.arguments.defaults.effort === 'medium', 'link_defaults saved');

  // Send message with per-send override and verify forwarded in link_send.
  elements.get('send-effort').value = 'high';
  elements.get('send-approval').value = 'on-request';
  elements.get('text').value = 'hello world';
  elements.get('send').onclick();
  await flush();
  const sendCall = rpcCalls.find(c => c.method === 'tools/call' && c.params.name === 'link_send');
  assert.ok(sendCall && sendCall.params.arguments.project === '/p/graph', 'link_send includes selected project');
  assert.strictEqual(sendCall.params.arguments.effort, 'high', 'link_send forwards explicit effort override');
  assert.strictEqual(sendCall.params.arguments.approval_policy, 'on-request', 'link_send forwards explicit approval override');
  console.log('ui-ok');
})().catch(err => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(["node", "-e", harness, str(app_js)], capture_output=True, text=True, check=True)
        self.assertEqual(proc.stdout.strip(), "ui-ok")


if __name__ == '__main__':
    unittest.main()
