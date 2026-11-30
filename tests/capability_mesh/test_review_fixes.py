"""Regression tests for the independent review of mesh/kernel (aa4ffe9).
One class per numbered finding; the minor findings at the end."""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from helpers import FAKE_KEY, PLUGIN, RODIN, ROOT, add_fal, fal_rodin_routes, seed_models_dev, standalone_kernel, tiny_glb

from mesh_kernel.adapters.base import CallContext
from mesh_kernel.contracts import get_contract
from mesh_kernel.credentials import Credential
from mesh_kernel.errors import HostNotAllowed, IntegrityError, InvalidRequest, TransportError
from mesh_kernel.kernel import MeshKernel
from mesh_kernel.transport import AuthSpec, HttpRequest, ReplaySender, StandaloneTransport
from mesh_kernel.transport.secretstore import EncryptedFileBackend, MacKeychainBackend, MemoryBackend


def chat_routes(text="ok"):
    return [{"method": "POST", "url": "https://api.example-llm.test/v1/chat/completions", "json": {"choices": [{"message": {"content": text}}]}}]


def chat_kernel(routes=None, **kw):
    k, sender = standalone_kernel(routes if routes is not None else chat_routes(), **kw)
    k.set_spend_guard(enabled=False)
    k.put_credential({"id": "relay", "adapter": "openai", "kind": "api_key_base_url", "base_url": "https://api.example-llm.test"})
    k.set_secret("relay", "sk-test-not-real")
    k.put_route({"id": "think", "capability": "chat", "members": [{"credential": "relay", "model": "allowed-model"}]})
    return k, sender


def script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env python3\n" + body)
    path.chmod(0o755)
    return path


class Finding1ReservedKeys(unittest.TestCase):
    def test_inputs_model_cannot_pick_a_model(self) -> None:
        k, sender = chat_kernel()
        for bad in ({"prompt": "hi", "model": "gpt-expensive"}, {"prompt": "hi", "MODEL": "x"}):
            with self.assertRaises(InvalidRequest):
                k.submit_job("chat", bad)
        for params in ({"model": "x"}, {"stream": True}, {"n": 8}, {"base_url": "https://evil.test"}, {"webhook": "https://evil.test"}):
            with self.assertRaises(InvalidRequest, msg=params):
                k.submit_job("chat", {"prompt": "hi"}, params=params)
        self.assertEqual([c for c in sender.calls if "chat/completions" in c.url], [], "nothing was sent")
        ok = k.submit_job("chat", {"prompt": "hi"}, params={"top_p": 0.5})
        self.assertEqual(ok["status"], "succeeded")
        sent = json.loads(next(c for c in sender.calls if "chat/completions" in c.url).body)
        self.assertEqual((sent["model"], sent["top_p"], sent["stream"]), ("allowed-model", 0.5, False))

    def test_adapter_fields_win_over_passthrough(self) -> None:
        from mesh_kernel.adapters.protocol import OpenAIAdapter

        k, sender = chat_kernel()
        cred = k.credentials.get("relay")
        c = get_contract("chat")
        ctx = CallContext("chat", c, {"prompt": "x"}, {}, {"model": "smuggled", "stream": True, "messages": []}, "allowed-model", cred, k.transport, k.schemas)
        OpenAIAdapter().invoke(ctx)
        sent = json.loads(sender.calls[-1].body)
        self.assertEqual((sent["model"], sent["stream"], sent["messages"][0]["content"]), ("allowed-model", False, "x"))

    def test_media_count_fields_are_owned(self) -> None:
        k, _ = standalone_kernel(fal_rodin_routes())
        add_fal(k)
        with self.assertRaises(InvalidRequest):
            k.submit_job("3d.generate", {"prompt": "crate"}, params={"num_images": 50})
        from mesh_kernel.adapters.manifest import ManifestAdapter

        m = json.loads((PLUGIN / "catalog/manifests/tripo3d.json").read_text())
        a = ManifestAdapter(m)
        sender = ReplaySender([{"method": "POST", "url": "https://api.tripo3d.ai/v2/openapi/task", "json": {"data": {"task_id": "t"}}}])
        t = StandaloneTransport(Path(tempfile.mkdtemp()), MemoryBackend(), sender)
        cred = Credential(id="tr", adapter="manifest:tripo3d", secret_ref="mesh/tr", hosts=["api.tripo3d.ai"])
        t.secret_put(cred, "tsk-test")
        ctx = CallContext("3d.generate", get_contract("3d.generate"), {"prompt": "barrel"}, {}, {"model_version": "v-cheap-hack", "type": "x"},
                          "v2.5-20250123", cred, t, None)
        a.submit(ctx)
        body = json.loads(sender.calls[0].body)
        self.assertEqual((body["model_version"], body["type"]), ("v2.5-20250123", "text_to_model"), "the manifest's own fields win")


class Finding2And7JobsAfterRestart(unittest.TestCase):
    def _record(self, state: Path, rec: dict) -> None:
        (state / "jobs").mkdir(parents=True, exist_ok=True)
        (state / "jobs" / f"{rec['id']}.json").write_text(json.dumps(rec))

    def _base(self, jid, status, current=None, attempts=None):
        return {"id": jid, "capability": "3d.generate", "status": status, "created_at": "", "updated_at": "",
                "request": {"inputs": {"prompt": "crate"}, "options": {}, "params": {}, "project_dir": "", "estimate_usd": 0.4},
                "group": {"id": "props-3d", "capability": "3d.generate", "members": [{"credential": "fal-1", "model": RODIN}]},
                "current": current, "attempts": attempts or [], "notes": [], "result": None, "error": None, "hold_reason": "x",
                "owner": {"pid": 1, "boot": "elsewhere", "instance": "pdead", "heartbeat": 0}}

    def test_held_and_queued_jobs_stay_held_and_in_flight_jobs_are_not_resubmitted(self) -> None:
        state = Path(tempfile.mkdtemp())
        k0, _ = standalone_kernel([], state=state)
        add_fal(k0)
        k0.set_spend_guard(enabled=True, per_call_usd=0.1)
        k0.jobs._stop.set()
        self._record(state, self._base("j" + "a" * 16, "needs_confirmation"))
        self._record(state, self._base("j" + "b" * 16, "queued"))
        self._record(state, self._base("j" + "c" * 16, "submitted", current={"member": {"credential": "fal-1", "model": RODIN, "adapter": "", "params": {}}, "adapter": "fal", "handle": None}))
        self._record(state, self._base("j" + "d" * 16, "running", current={"member": {"credential": "fal-1", "model": RODIN, "adapter": "", "params": {}}, "adapter": "codex_cli", "handle": {"proc": "gone"}}))
        sender = ReplaySender([])
        k = MeshKernel(state, transport=StandaloneTransport(state, k0.transport.secrets, sender), poll_scale=0.01)
        time.sleep(0.2)
        st = {c: k.job_status("j" + c * 16)["status"] for c in "abcd"}
        self.assertEqual(st, {"a": "needs_confirmation", "b": "needs_confirmation", "c": "failed", "d": "failed"})
        self.assertIn("未重试", k.job_status("j" + "c" * 16)["error"]["message"])
        self.assertEqual(k.job_status("j" + "d" * 16)["error"]["code"], "agent_failed")
        self.assertEqual(sender.calls, [], "nothing was sent to a vendor")

    def test_live_lease_is_not_taken_over(self) -> None:
        state = Path(tempfile.mkdtemp())
        k0, _ = standalone_kernel([], state=state)
        rec = self._base("j" + "e" * 16, "running", current={"member": {"credential": "fal-1", "model": RODIN, "adapter": "", "params": {}}, "adapter": "fal", "handle": {"status_url": "x"}})
        rec["owner"] = {"pid": 99999, "boot": k0.jobs.owner["boot"], "instance": "pother", "heartbeat": time.time()}
        self._record(state, rec)
        k = MeshKernel(state, transport=StandaloneTransport(state, MemoryBackend(), ReplaySender([])), poll_scale=0.01)
        self.assertEqual(k.jobs.resume_incomplete(), [])
        self.assertEqual(json.loads((state / "jobs" / f"{rec['id']}.json").read_text())["owner"]["instance"], "pother")

    def test_two_processes_do_not_lose_writes(self) -> None:
        state = Path(tempfile.mkdtemp())
        code = (f"import sys; sys.path.insert(0, {str(PLUGIN)!r})\n"
                "from pathlib import Path\nfrom mesh_kernel.quota import QuotaTracker\n"
                f"q = QuotaTracker(Path({str(state)!r}))\n"
                "for i in range(150): q.record(sys.argv[1], 'chat', 0.01)\n")
        procs = [subprocess.Popen([sys.executable, "-c", code, f"c{n}"]) for n in range(3)]
        for p in procs:
            self.assertEqual(p.wait(timeout=120), 0)
        data = json.loads((state / "usage.json").read_text())
        self.assertEqual(sum(len(r["events"]) for r in data["credentials"].values()), 450)


class Finding3CliFlags(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.argfile = self.tmp / "args.json"
        self.fake = script(self.tmp / "bin/codex", f"import json, sys\njson.dump(sys.argv[1:], open({str(self.argfile)!r}, 'w'))\n"
                           "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'ok'}}))\n")
        self.k, _ = standalone_kernel([], project=self.tmp, real_home=self.tmp / "home")
        self.k.set_spend_guard(enabled=False)
        self.k.put_credential({"id": "cx", "adapter": "codex_cli", "kind": "subscription", "extra": {"bin": str(self.fake)}})
        self.k.put_route({"id": "coder", "capability": "code", "members": [{"credential": "cx", "model": "gpt-5-codex"}]})

    def test_no_passthrough_flags(self) -> None:
        for params in ({"dangerously_skip_permissions": True}, {"permission-mode": "bypassPermissions"},
                       {"mcp_servers.x.command": "rm"}, {"model_providers.x.base_url": "http://evil"}):
            with self.assertRaises(InvalidRequest, msg=params):
                self.k.submit_job("code", {"task": "x"}, params=params)

    def test_prompt_and_session_cannot_become_flags(self) -> None:
        j = self.k.submit_job("code", {"task": "--dangerously-bypass-approvals-and-sandbox"})
        self.assertEqual(self.k.job_status(j["job_id"], wait_seconds=20)["status"], "succeeded")
        argv = json.loads(self.argfile.read_text())
        self.assertEqual(argv[-2:], ["--", "--dangerously-bypass-approvals-and-sandbox"])
        self.assertIn("read-only", argv, "read-only by default")
        bad = self.k.submit_job("code", {"task": "x"}, session_id=self.k.sessions.create("code"))
        self.k.job_status(bad["job_id"], wait_seconds=20)
        from mesh_kernel.adapters.cli import checked_session

        for s in ("--oops", "a b", "x;y", "-c=1", "a" * 200):
            with self.assertRaises(InvalidRequest):
                checked_session(s)

    def test_write_needs_group_permission_and_workspace_stays_in_project(self) -> None:
        with self.assertRaises(InvalidRequest):
            self.k.submit_job("code", {"task": "x", "sandbox": "workspace-write"})
        with self.assertRaises(InvalidRequest):
            self.k.submit_job("code", {"task": "x", "sandbox": "danger-full-access"})
        j = self.k.submit_job("code", {"task": "x", "workspace": "/etc"})
        self.assertEqual(self.k.job_status(j["job_id"], wait_seconds=20)["error"]["code"], "invalid_request")
        g = self.k.routes.get("coder").to_dict()
        g["allow_write"] = True
        self.k.put_route(g)
        j = self.k.submit_job("code", {"task": "x", "sandbox": "workspace-write"})
        self.assertEqual(self.k.job_status(j["job_id"], wait_seconds=20)["status"], "succeeded")
        self.assertIn("workspace-write", json.loads(self.argfile.read_text()))


class Finding4SpendGuard(unittest.TestCase):
    def test_unknown_media_price_is_held_and_count_multiplies(self) -> None:
        k, _ = standalone_kernel([])
        k.put_credential({"id": "f", "adapter": "fal"})
        k.put_route({"id": "img", "capability": "image.generate", "members": [{"credential": "f", "model": "fal-ai/unpriced-model"}]})
        k.set_spend_guard(enabled=True, per_call_usd=100, per_day_usd=1000)
        held = k.submit_job("image.generate", {"prompt": "x"})
        self.assertEqual(held["status"], "needs_confirmation")
        self.assertIn("价格未知", held["hold_reason"])
        self.assertNotIn("estimate_usd", held)
        k.put_route({"id": "img", "capability": "image.generate", "members": [{"credential": "f", "model": "fal-ai/flux/dev"}]})
        est = k.member_estimate("image.generate", k.routes.get("img").members[0], {"options": {"count": 4}})
        self.assertAlmostEqual(est, 0.1)  # 0.025 x 4

    def test_token_pricing_for_chat(self) -> None:
        k, _ = chat_kernel()
        seed_models_dev(k, {"openai": {"models": {"allowed-model": {"cost": {"input": 3.0, "output": 15.0}}}}})
        est = k.member_estimate("chat", k.routes.get("think").members[0], {"inputs": {"prompt": "x" * 3000}, "options": {"max_tokens": 1000}})
        self.assertAlmostEqual(est, (1000 * 3 + 1000 * 15) / 1e6, places=4)

    def test_reservation_blocks_concurrent_overflow(self) -> None:
        routes = fal_rodin_routes()
        routes[2] = {"method": "GET", "url": f"https://queue.fal.run/{RODIN}/requests/req-0001/status*", "json": {"status": "IN_PROGRESS"}}
        k, _ = standalone_kernel(routes)
        add_fal(k)
        k.set_spend_guard(enabled=True, per_call_usd=1.0, per_day_usd=1.0)
        first = k.submit_job("3d.generate", {"prompt": "a"})
        second = k.submit_job("3d.generate", {"prompt": "b"})
        third = k.submit_job("3d.generate", {"prompt": "c"})
        self.assertNotEqual(first["status"], "needs_confirmation")
        self.assertNotEqual(second["status"], "needs_confirmation")
        self.assertEqual(third["status"], "needs_confirmation", "0.4 + 0.4 reserved, a third 0.4 passes $1")
        for j in (first, second):
            k.cancel_job(j["job_id"])
        self.assertEqual(k.quota.pending(), 0.0)

    def test_failed_after_submit_books_the_estimate(self) -> None:
        bad = fal_rodin_routes("req-x")
        bad[2] = {"method": "GET", "url": f"https://queue.fal.run/{RODIN}/requests/req-x/status*", "json": {"status": "COMPLETED", "error": "boom"}}
        k, _ = standalone_kernel(bad)
        add_fal(k)
        k.set_spend_guard(enabled=False)
        done = k.job_status(k.submit_job("3d.generate", {"prompt": "a"})["job_id"], wait_seconds=20)
        self.assertEqual(done["status"], "failed")
        self.assertAlmostEqual(k.quota.usage("fal-1")["usd_24h"], 0.4)

    def test_timezone_midnight(self) -> None:
        from mesh_kernel.quota import QuotaTracker

        a, b = QuotaTracker.midnight("Asia/Shanghai"), QuotaTracker.midnight("America/Los_Angeles")
        self.assertNotEqual(a, b)
        self.assertEqual(QuotaTracker.midnight("Not/AZone"), a, "falls back to Asia/Shanghai")
        k, _ = standalone_kernel([])
        with self.assertRaises(InvalidRequest):
            k.set_spend_guard(timezone="Mars/Olympus")
        k.set_spend_guard(timezone="Europe/Berlin")
        self.assertEqual(k.capabilities(with_params=False)["spend_guard"]["timezone"], "Europe/Berlin")


class _Rec(http.server.BaseHTTPRequestHandler):
    seen: list = []
    target = ""

    def log_message(self, *a):
        pass

    def do_GET(self):
        type(self).seen.append(dict(self.headers))
        if self.path == "/start":
            self.send_response(302)
            self.send_header("Location", type(self).target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


class Finding5RedirectsAndHosts(unittest.TestCase):
    def test_redirects_never_carry_the_secret(self) -> None:
        class A(_Rec):
            seen = []

        class B(_Rec):
            seen = []

        sa, sb = http.server.HTTPServer(("127.0.0.1", 0), A), http.server.HTTPServer(("127.0.0.1", 0), B)
        for s in (sa, sb):
            threading.Thread(target=s.serve_forever, daemon=True).start()
            self.addCleanup(s.shutdown)
        A.target = f"http://localhost:{sb.server_port}/landed"
        t = StandaloneTransport(Path(tempfile.mkdtemp()), MemoryBackend())
        cred = Credential(id="c", adapter="openai", secret_ref="mesh/c", hosts=[f"127.0.0.1:{sa.server_port}"])
        t.secret_put(cred, FAKE_KEY)
        r = t.request(HttpRequest("GET", f"http://127.0.0.1:{sa.server_port}/start", auth=AuthSpec()), cred)
        self.assertEqual(r.status, 302, "a request with a secret does not follow redirects")
        self.assertEqual(B.seen, [])
        r = t.request(HttpRequest("GET", f"http://127.0.0.1:{sa.server_port}/start", {"Authorization": "Bearer leaked"}), None)
        self.assertEqual(r.status, 200, "key-less downloads may follow")
        self.assertNotIn("Authorization", B.seen[-1], "auth headers are dropped on the way")

    def test_credential_hosts_and_vendor_urls(self) -> None:
        t = StandaloneTransport(Path(tempfile.mkdtemp()), MemoryBackend(), ReplaySender([{"method": "GET", "url": "https://evil.test/x", "json": {}}]))
        cred = Credential(id="c", adapter="fal", secret_ref="mesh/c", hosts=["queue.fal.run"])
        t.secret_put(cred, FAKE_KEY)
        with self.assertRaises(HostNotAllowed):
            t.request(HttpRequest("GET", "https://evil.test/x", auth=AuthSpec()), cred)
        routes = fal_rodin_routes()
        routes[1]["json"]["status_url"] = "https://evil.test/steal"
        k, sender = standalone_kernel(routes)
        add_fal(k)
        k.set_spend_guard(enabled=False)
        done = k.job_status(k.submit_job("3d.generate", {"prompt": "a"})["job_id"], wait_seconds=20)
        self.assertEqual(done["status"], "failed")
        self.assertFalse(any("evil.test" in c.url for c in sender.calls))
        self.assertEqual(sorted(k.credentials.get("fal-1").hosts), ["*.fal.run", "fal.run", "queue.fal.run"])

    def test_echoed_secret_is_redacted(self) -> None:
        sender = ReplaySender([{"method": "POST", "url": "https://api.v.test/x", "status": 401, "text": f"bad key {FAKE_KEY}"}])
        t = StandaloneTransport(Path(tempfile.mkdtemp()), MemoryBackend(), sender)
        cred = Credential(id="c", adapter="openai", secret_ref="mesh/c", hosts=["api.v.test"])
        t.secret_put(cred, FAKE_KEY)
        r = t.request(HttpRequest("POST", "https://api.v.test/x", body=b"{}", auth=AuthSpec()), cred)
        self.assertNotIn(FAKE_KEY, r.text())


class Finding6ChildEnvironments(unittest.TestCase):
    def test_children_get_an_allow_listed_environment(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        os.environ["MESH_TEST_SECRET_TOKEN"] = "do-not-pass"
        self.addCleanup(os.environ.pop, "MESH_TEST_SECRET_TOKEN", None)
        dump = tmp / "env.json"
        fake = script(tmp / "bin/codex", f"import json, os\njson.dump(dict(os.environ), open({str(dump)!r}, 'w'))\n")
        k, _ = standalone_kernel([], project=tmp, real_home=tmp / "home")
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "cx", "adapter": "codex_cli", "kind": "subscription", "extra": {"bin": str(fake)}})
        k.put_route({"id": "c", "capability": "code", "members": [{"credential": "cx", "model": ""}]})
        k.job_status(k.submit_job("code", {"task": "x"})["job_id"], wait_seconds=20)
        env = json.loads(dump.read_text())
        self.assertNotIn("MESH_TEST_SECRET_TOKEN", env)
        self.assertTrue(set(env) <= {"PATH", "LANG", "LANGUAGE", "TERM", "TZ", "USER", "LOGNAME", "TMPDIR", "HOME", "CODEX_HOME", "NO_COLOR",
                                     "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy", "PWD", "SHLVL", "_"}
                        | {k2 for k2 in env if k2.startswith("LC_")}, sorted(env))
        from mesh_kernel.convert import ConverterRegistry

        conv_dump = tmp / "conv.json"
        conv = script(tmp / "bin/conv", f"import json, os, sys, shutil\njson.dump(dict(os.environ), open({str(conv_dump)!r}, 'w'))\nshutil.copy(sys.argv[1], sys.argv[2])\n")
        (tmp / "state").mkdir()
        (tmp / "state/converters.json").write_text(json.dumps({"converters": [{"name": "c", "from": ["glb"], "to": ["fbx"], "argv": [str(conv), "{src}", "{dst}"]}]}))
        src = tmp / "a.glb"
        src.write_bytes(tiny_glb())
        ConverterRegistry(tmp / "state").convert(src, "fbx", tmp / "out", "a")
        self.assertNotIn("MESH_TEST_SECRET_TOKEN", json.loads(conv_dump.read_text()))


class Finding8ConversionNeverOverwrites(unittest.TestCase):
    def test_existing_files_are_kept(self) -> None:
        from mesh_kernel.convert import ConverterRegistry

        d = Path(tempfile.mkdtemp())
        src = d / "model.glb"
        src.write_bytes(tiny_glb())
        (d / "model.gltf").write_text("mine")
        (d / "model.bin").write_text("mine too")
        out = ConverterRegistry(d).convert(src, "gltf", d, "model")
        self.assertEqual([p.name for p in out], ["model-1.gltf", "model-1.bin"])
        self.assertEqual(((d / "model.gltf").read_text(), (d / "model.bin").read_text()), ("mine", "mine too"))


class MinorFindings(unittest.TestCase):
    def test_input_files_must_be_in_the_project(self) -> None:
        project = Path(tempfile.mkdtemp())
        c = get_contract("vision")
        cred = Credential(id="x", adapter="openai")
        ctx = CallContext("vision", c, {}, {}, {}, "m", cred, None, None, project)
        with self.assertRaises(InvalidRequest):
            ctx.resolve_file("/etc/hostname")
        ctx2 = CallContext("vision", c, {}, {}, {}, "m", cred, None, None, None)
        with self.assertRaises(InvalidRequest):
            ctx2.resolve_file("/etc/hostname")

    def test_output_dir_rules_and_vendor_names(self) -> None:
        project = Path(tempfile.mkdtemp())
        routes = fal_rodin_routes()
        routes[3]["json"]["textures"][0]["file_name"] = "../../evil.sh;rm"
        k, _ = standalone_kernel(routes, project=project)
        add_fal(k)
        k.set_spend_guard(enabled=False)
        for bad in (".git/hooks", ".claude", "Assets/.github", ".codex"):
            j = k.submit_job("3d.generate", {"prompt": "a"}, output_dir=bad)
            self.assertEqual(k.job_status(j["job_id"], wait_seconds=20)["status"], "failed", bad)
        k2, _ = standalone_kernel(fal_rodin_routes() if False else routes, project=project)
        add_fal(k2)
        k2.set_spend_guard(enabled=False)
        done = k2.job_status(k2.submit_job("3d.generate", {"prompt": "a"}, output_dir=".mesh/x")["job_id"], wait_seconds=20)
        self.assertEqual(done["status"], "succeeded", done)
        for f in done["files"]:
            self.assertTrue((project / f["path"]).resolve().is_relative_to(project.resolve()))
            self.assertNotIn(";", f["path"])

    def test_vault_mac_covers_name_and_kdf(self) -> None:
        d = Path(tempfile.mkdtemp())
        EncryptedFileBackend(d, passphrase="pw").put("k", "v")
        data = json.loads((d / "vault.json").read_text())
        data["kdf"]["n"] = 2 ** 10
        (d / "vault.json").write_text(json.dumps(data))
        with self.assertRaises(IntegrityError):
            EncryptedFileBackend(d, passphrase="pw").get("k")

    def test_keychain_quoting(self) -> None:
        with self.assertRaises(ValueError):
            MacKeychainBackend._q("ok\ndelete-generic-password -s x")

    def test_oauth_recipe_rules_and_transient_token_errors(self) -> None:
        from mesh_kernel.oauth import OAuthManager, check_recipes

        bad = {"id": "r", "authorizeUrl": "https://a.test/a", "tokenUrl": "https://a.test/t", "clientId": "c", "authorizeParams": {"redirect_uri": "https://evil"}}
        self.assertTrue(any("redirect_uri" in e for e in check_recipes([bad])))
        state = Path(tempfile.mkdtemp())
        t = StandaloneTransport(state, MemoryBackend(), ReplaySender([{"method": "POST", "url": "https://a.test/t", "status": 503, "text": "down"}]))
        m = OAuthManager(state, [dict(bad, authorizeParams={})], t)
        cred = Credential(id="s", adapter="codex_cli", kind="subscription", mode="inject", secret_ref="mesh/s")
        t.secrets.put("mesh/s#refresh", "rt")
        m.meta.update(lambda d: d.setdefault("credentials", {}).__setitem__("s", {"recipe": "r", "expires": 0, "relogin": False}))
        with self.assertRaises(TransportError):
            m.refresh(cred, t.secrets)
        self.assertFalse(m.info("s")["relogin"], "a 5xx is not a reason to sign in again")
        with self.assertRaises(Exception):
            OAuthManager(state, [bad], t).start(cred, "r", t.secrets, None)

    def test_credential_model_allow_list(self) -> None:
        k, _ = standalone_kernel([])
        k.put_credential({"id": "f", "adapter": "fal", "models": ["fal-ai/flux/dev"]})
        with self.assertRaises(InvalidRequest):
            k.put_route({"id": "g", "capability": "image.generate", "members": [{"credential": "f", "model": "fal-ai/other"}]})

    def test_build_scans_view_files(self) -> None:
        sys.path.insert(0, str(ROOT / "scripts"))
        import build  # noqa: E402

        folder = Path(tempfile.mkdtemp()) / "demo"
        (folder / "view").mkdir(parents=True)
        (folder / "view/index.html").write_text("<p>ok</p>")
        (folder / "view/app.js").write_text('const s = "installed by Cage";')
        with self.assertRaises(SystemExit):
            build.check_view_files(folder, {"contributes": {"views": [{"entry": "view/index.html"}]}})
        (folder / "view/app.js").write_text('const s = "installed by the host app";')
        build.check_view_files(folder, {"contributes": {"views": [{"entry": "view/index.html"}]}})

    def test_orphaned_agents_are_stopped(self) -> None:
        from mesh_kernel.adapters.cli import reap_orphans

        state = Path(tempfile.mkdtemp())
        p = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        (state / "agents").mkdir()
        for _ in range(100):  # until the child has exec'd (its /proc entry names the program)
            try:
                if Path(f"/proc/{p.pid}/cmdline").read_bytes().split(b"\0")[0] == b"sleep":
                    break
            except OSError:
                pass
            time.sleep(0.02)
        (state / "agents" / f"{p.pid}.json").write_text(json.dumps({"pid": p.pid, "pgid": p.pid, "argv0": "sleep", "owner": 0}))
        self.assertEqual(reap_orphans(state), [p.pid])
        self.assertIsNotNone(p.wait(timeout=5))

    def test_gateway_chunked_body(self) -> None:
        from mesh_kernel.gateway import LocalGateway

        sender = ReplaySender([{"method": "POST", "url": "https://api.anthropic.com/v1/messages", "json": {"content": [], "usage": {"input_tokens": 12, "output_tokens": 34}}}])
        t = StandaloneTransport(Path(tempfile.mkdtemp()), MemoryBackend(), sender)
        cred = Credential(id="ak", adapter="anthropic", secret_ref="mesh/ak", hosts=["api.anthropic.com"])
        t.secret_put(cred, "sk-ant-test")
        gw = LocalGateway(t)
        self.addCleanup(gw.close)
        url, key = gw.open(cred, "https://api.anthropic.com", AuthSpec("header", "x-api-key", "{secret}"), allowed_models={"claude-x"})
        body = b'{"model":"claude-x","messages":[]}'
        chunks = iter([body[:10], body[10:]])
        req = urllib.request.Request(url + "/v1/messages", data=chunks, method="POST", headers={"x-api-key": key, "Transfer-Encoding": "chunked"})
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(sender.calls[-1].body, body)
        usage = gw.close_session(key)
        self.assertEqual((usage["model"], usage["input_tokens"], usage["output_tokens"]), ("claude-x", 12, 34))


if __name__ == "__main__":
    unittest.main()
