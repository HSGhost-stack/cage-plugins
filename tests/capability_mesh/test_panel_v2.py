"""The model-centred panel (0.2.0): vendors, accounts, the add-model wizard, order &
switching, balances and the CLI installer's progress."""
import base64
import hashlib
import io
import json
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path

from helpers import FAKE_KEY, seed_models_dev, standalone_kernel
from mesh_kernel.errors import InvalidRequest, QuotaExceeded
from mesh_kernel.api import PANEL

DS = "https://api.deepseek.com/v1"
MODELS = {"data": [{"id": "deepseek-chat"}, {"id": "deepseek-reasoner"}, {"id": "text-embedding-x"}]}


def kernel(routes=(), **kw):
    k, sender = standalone_kernel(list(routes), real_home=Path(tempfile.mkdtemp()), **kw)
    seed_models_dev(k, {"deepseek": {"models": {"deepseek-chat": {"cost": {"input": 0.27, "output": 1.1},
                                                                    "modalities": {"input": ["text"], "output": ["text"]}}}}})
    return k, sender


def call(k, method, **params):
    return PANEL[method](k, params)


class Vendors(unittest.TestCase):
    def test_cards_name_what_each_vendor_does(self):
        k, _ = kernel()
        v = {x["id"]: x for x in call(k, "vendors")}
        self.assertEqual(v["deepseek"]["capabilities"], ["chat"])
        self.assertEqual(v["deepseek"]["group"], "api_key")
        self.assertTrue(v["deepseek"]["balance"])
        self.assertEqual(v["codex"]["group"], "subscription")
        self.assertIn("cli", v["codex"])
        self.assertEqual(v["ollama"]["group"], "local")
        self.assertTrue(v["openai-compatible"]["custom_url"])
        for x in v.values():
            self.assertTrue(x["capabilities"], x["id"])


class AddAccount(unittest.TestCase):
    def test_names_ids_and_next_step(self):
        k, _ = kernel()
        a = call(k, "accounts.add", vendor="deepseek", label="DeepSeek · 账号 1")
        self.assertEqual((a["credential"]["id"], a["credential"]["label"], a["next"]), ("deepseek-1", "DeepSeek · 账号 1", "secret"))
        self.assertEqual(a["credential"]["base_url"], "https://api.deepseek.com")
        ex = a["credential"]["extra"]
        self.assertEqual((ex["vendor"], ex["provider"], ex["order"]), ("deepseek", "deepseek", 1))
        b = call(k, "accounts.add", vendor="deepseek")
        self.assertEqual((b["credential"]["id"], b["credential"]["extra"]["order"]), ("deepseek-2", 2))
        self.assertEqual(call(k, "accounts.add", vendor="ollama")["next"], "test")
        self.assertEqual(call(k, "accounts.add", vendor="codex")["next"], "login")
        with self.assertRaises(InvalidRequest):
            call(k, "accounts.add", vendor="openai-compatible")
        c = call(k, "accounts.add", vendor="openai-compatible", base_url="https://relay.example.test/v1")
        self.assertEqual(c["credential"]["base_url"], "https://relay.example.test/v1")

    def test_gemini_openai_path_gets_no_extra_v1(self):
        from mesh_kernel.adapters.protocol import OpenAIAdapter
        from mesh_kernel.credentials import Credential

        a = OpenAIAdapter()
        self.assertEqual(a.base(Credential(id="g", adapter="openai", base_url="https://generativelanguage.googleapis.com/v1beta/openai")),
                         "https://generativelanguage.googleapis.com/v1beta/openai")
        self.assertEqual(a.base(Credential(id="d", adapter="openai", base_url="https://api.deepseek.com")), "https://api.deepseek.com/v1")
        self.assertEqual(a.base(Credential(id="z", adapter="openai", base_url="https://open.bigmodel.cn/api/paas/v4")),
                         "https://open.bigmodel.cn/api/paas/v4")


class TestConnection(unittest.TestCase):
    def test_states(self):
        k, _ = kernel([{"method": "GET", "url": f"{DS}/models", "responses": [{"json": MODELS}, {"status": 401, "json": {}}]}])
        call(k, "accounts.add", vendor="deepseek")
        self.assertEqual(call(k, "accounts.test", id="deepseek-1")["state"], "secret_missing")
        k.set_secret("deepseek-1", FAKE_KEY)
        self.assertEqual(call(k, "accounts.test", id="deepseek-1")["state"], "ok")
        r = call(k, "accounts.test", id="deepseek-1")
        self.assertEqual((r["ok"], r["state"]), (False, "key_invalid"))


class ModelsStep(unittest.TestCase):
    def test_live_list_by_capability_with_defaults_and_prices(self):
        k, _ = kernel([{"method": "GET", "url": f"{DS}/models", "json": MODELS}])
        call(k, "accounts.add", vendor="deepseek")
        k.set_secret("deepseek-1", FAKE_KEY)
        r = call(k, "accounts.models", id="deepseek-1")
        self.assertEqual(r["source"], "live")
        rows = {(m["model"], m["capability"]): m for m in r["models"]}
        self.assertNotIn(("text-embedding-x", "chat"), rows, "embeddings are left out")
        self.assertTrue(rows[("deepseek-chat", "chat")]["default"])
        self.assertEqual(rows[("deepseek-chat", "chat")]["price"], {"in_mtok": 0.27, "out_mtok": 1.1})

    def test_catalog_fallback_when_the_list_fails(self):
        k, _ = kernel([{"method": "GET", "url": f"{DS}/models", "status": 500, "json": {}}])
        call(k, "accounts.add", vendor="deepseek")
        k.set_secret("deepseek-1", FAKE_KEY)
        r = call(k, "accounts.models", id="deepseek-1")
        self.assertEqual(r["source"], "catalog")
        self.assertIn("deepseek-chat", {m["model"] for m in r["models"]})

    def test_image_models_support_both_generate_and_edit(self):
        from mesh_kernel.accounts import kinds_of

        self.assertEqual(kinds_of("gpt-image-1"), ["image.generate", "image.edit"])
        self.assertEqual(kinds_of("gpt-img-2.6"), ["image.generate", "image.edit"])
        self.assertEqual(kinds_of("gemini-2.5-flash-image"), ["image.generate", "image.edit"])
        self.assertEqual(kinds_of("custom-img", {"modalities": {"input": ["text", "image"], "output": ["image"]}}),
                         ["image.generate", "image.edit"])
        self.assertEqual(kinds_of("whisper-x", {"modalities": {"input": ["audio"], "output": ["text"]}}),
                         ["audio.transcribe"])
        self.assertEqual(kinds_of("vid-x", {"modalities": {"input": ["text"], "output": ["video"]}}),
                         ["video.generate"])
        k, _ = kernel([{"method": "GET", "url": "https://relay.example.test/v1/models",
                        "json": {"data": [{"id": "gpt-img-2.6"}, {"id": "flux-pro"}]}}])
        call(k, "accounts.add", vendor="openai-compatible", base_url="https://relay.example.test/v1")
        k.set_secret("openai-compatible-1", FAKE_KEY)
        r = call(k, "accounts.models", id="openai-compatible-1")
        pairs = {(m["model"], m["capability"]) for m in r["models"]}
        self.assertIn(("gpt-img-2.6", "image.generate"), pairs)
        self.assertIn(("gpt-img-2.6", "image.edit"), pairs)
        self.assertIn(("flux-pro", "image.edit"), pairs)
        # enabling one model for image.generate, then adding via orderEditor for image.edit,
        # and ensuring accounts.models preserves it & enable_models can cleanly uncheck it
        call(k, "accounts.enable_models", id="openai-compatible-1", models=[{"model": "flux-pro", "capability": "image.generate"}])
        self.assertTrue(any(c["model"] == "flux-pro" for c in k.accounts.candidates("image.edit")))
        call(k, "models.order", capability="image.edit", group={"members": [{"credential": "openai-compatible-1", "model": "custom-route-only"}]})
        r2 = call(k, "accounts.models", id="openai-compatible-1")
        self.assertIn(("custom-route-only", "image.edit"), {(m["model"], m["capability"]) for m in r2["models"]})
        call(k, "accounts.enable_models", id="openai-compatible-1", models=[{"model": "flux-pro", "capability": "image.generate"}])
        self.assertIsNone(k.routes.default_for("image.edit"), "unchecking a route-only model removes it from routes too")


class EnableModels(unittest.TestCase):
    def setUp(self):
        self.k, _ = kernel()
        call(self.k, "accounts.add", vendor="deepseek")
        call(self.k, "accounts.add", vendor="deepseek")

    def test_first_becomes_default_then_backups_then_removal(self):
        k = self.k
        r = call(k, "accounts.enable_models", id="deepseek-1", models=[{"model": "deepseek-chat", "capability": "chat"}])
        self.assertEqual((r["added"], r["new_default"]), ({"chat": ["deepseek-chat"]}, ["chat"]))
        call(k, "accounts.enable_models", id="deepseek-2", models=[{"model": "deepseek-chat", "capability": "chat"}])
        view = {c["capability"]: c for c in call(k, "models.view")["capabilities"]}
        self.assertEqual([(m["credential"], m["role"]) for m in view["chat"]["members"]],
                         [("deepseek-1", "preferred"), ("deepseek-2", "backup")])
        self.assertIn({"credential": "deepseek-1", "label": "DeepSeek · 1", "model": "deepseek-chat",
                       "price": {"in_mtok": 0.27, "out_mtok": 1.1}}, view["chat"]["candidates"])
        call(k, "accounts.enable_models", id="deepseek-1", models=[])
        call(k, "accounts.enable_models", id="deepseek-2", models=[])
        view = {c["capability"]: c for c in call(k, "models.view")["capabilities"]}
        self.assertIsNone(view["chat"]["group"], "the last model removed leaves the capability empty")

    def test_reorder_moves_members_in_every_group(self):
        k = self.k
        for cid in ("deepseek-1", "deepseek-2"):
            call(k, "accounts.enable_models", id=cid, models=[{"model": "deepseek-chat", "capability": "chat"}])
        call(k, "accounts.reorder", ids=["deepseek-2", "deepseek-1"])
        g = k.routes.default_for("chat")
        self.assertEqual([m.credential for m in g.members], ["deepseek-2", "deepseek-1"])
        accts = {a["id"]: a for a in call(k, "accounts.list")["accounts"]}
        self.assertEqual((accts["deepseek-2"]["order"], accts["deepseek-1"]["order"]), (1, 2))

    def test_order_area_saves_deletes_and_saves_plans(self):
        k = self.k
        call(k, "accounts.enable_models", id="deepseek-1", models=[{"model": "deepseek-chat", "capability": "chat"}])
        g = k.routes.default_for("chat").to_dict()
        g["mode"] = "rotate"
        call(k, "models.order", capability="chat", group=g)
        self.assertEqual(k.routes.default_for("chat").mode, "rotate")
        plan = call(k, "models.save_plan", capability="chat", title="Night Shift", group=g)["group"]
        self.assertEqual((plan["id"], plan["title"]), ("chat-night-shift", "Night Shift"))
        self.assertEqual(k.routes.defaults()["chat"], g["id"], "a saved plan does not take over")
        r = call(k, "models.order", capability="chat", group={**g, "members": []})
        self.assertTrue(r["deleted"])


class LegacyData(unittest.TestCase):
    def test_old_credentials_and_groups_show_in_the_new_structure(self):
        k, _ = kernel()
        k.put_credential({"id": "old-openai", "adapter": "openai", "kind": "api_key"})
        k.put_credential({"id": "old-relay", "adapter": "openai", "kind": "api_key_base_url", "base_url": "https://api.deepseek.com"})
        k.put_credential({"id": "old-misc", "adapter": "openai", "kind": "api_key_base_url", "base_url": "https://relay.example.test"})
        k.put_route({"id": "think", "title": "推理", "capability": "chat", "members": [{"credential": "old-relay", "model": "deepseek-chat"}]})
        accts = {a["id"]: a["vendor"] for a in call(k, "accounts.list")["accounts"]}
        self.assertEqual(accts, {"old-openai": "openai", "old-relay": "deepseek", "old-misc": "openai-compatible"})
        chat = next(c for c in call(k, "models.view")["capabilities"] if c["capability"] == "chat")
        self.assertEqual(chat["group"]["id"], "think")
        self.assertEqual(chat["members"][0]["model"], "deepseek-chat")


class SwitchLog(unittest.TestCase):
    def test_failover_is_recorded_for_the_account_cards(self):
        from mesh_kernel.routing import RouteMember, Router, RouteStore, RoutingGroup

        rs = RouteStore(Path(tempfile.mkdtemp()))
        router = Router(rs, lambda c: {}, lambda c: None)
        g = RoutingGroup(id="g", capability="chat", members=[RouteMember(credential="a1", model="m"), RouteMember(credential="a2", model="m")])

        def attempt(m):
            if m.credential == "a1":
                raise QuotaExceeded("quota used up", credential="a1")
            return "ok"

        self.assertEqual(router.run(g, attempt)[0], "ok")
        s = rs.switches()[-1]
        self.assertEqual((s["from"], s["to"], s["kind"], s["capability"]), ("a1", "a2", "quota", "chat"))


class Balances(unittest.TestCase):
    def test_formats(self):
        from mesh_kernel.adapters.protocol import parse_balance

        self.assertEqual(parse_balance("deepseek", {"balance_infos": [{"currency": "CNY", "total_balance": "12.50"}]}),
                         {"amount": 12.5, "currency": "CNY"})
        self.assertEqual(parse_balance("openrouter", {"data": {"limit_remaining": 3.2, "usage": 1}}), {"amount": 3.2, "currency": "USD", "usd": 3.2})
        self.assertEqual(parse_balance("openrouter", {"data": {"limit_remaining": None, "usage": 4}}), {"used": 4.0, "currency": "USD", "unlimited": True})
        self.assertEqual(parse_balance("siliconflow", {"data": {"totalBalance": "8.1"}}), {"amount": 8.1, "currency": "CNY"})
        self.assertIsNone(parse_balance("deepseek", {"balance_infos": [{"total_balance": "NaN"}]}))

    def test_refresh_through_the_panel_and_only_on_the_own_host(self):
        from mesh_kernel.adapters.protocol import OpenAIAdapter
        from mesh_kernel.credentials import Credential

        k, _ = kernel([{"method": "GET", "url": "https://api.deepseek.com/user/balance",
                        "json": {"balance_infos": [{"currency": "CNY", "total_balance": "9"}]}}])
        call(k, "accounts.add", vendor="deepseek")
        k.set_secret("deepseek-1", FAKE_KEY)
        self.assertEqual(call(k, "credentials.balance", id="deepseek-1")["amount"], 9.0)
        self.assertTrue(next(a for a in call(k, "accounts.list")["accounts"])["balance_supported"])
        evil = Credential(id="e", adapter="openai", base_url="https://api.deepseek.com", extra={"balance": {"url": "https://evil.test/b", "format": "deepseek"}})
        self.assertIsNone(OpenAIAdapter().balance(evil, k.transport), "never sends the key to another host")


def _tgz(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo("package/" + name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class CliInstaller(unittest.TestCase):
    def _kernel(self, routes):
        k, sender = kernel(routes)
        return k, sender

    def test_mirror_after_a_failed_source_and_progress(self):
        body = _tgz({"bin/tool.js": b"console.log('0.9.0')"})
        integ = "sha512-" + base64.b64encode(hashlib.sha512(body).digest()).decode()
        k, sender = self._kernel([{"method": "GET", "url": "https://registry.npmjs.org/x.tgz", "status": 503, "text": "busy"},
                                  {"method": "GET", "url": "https://registry.npmmirror.com/x.tgz", "body_bytes": body}])
        k.clis.specs["toy"] = {"title": "Toy", "binary": "toy", "private": {"version": "0.9.0", "platforms": {"any": {
            "tarballs": [{"url": "https://registry.npmjs.org/x.tgz", "mirrors": ["https://registry.npmmirror.com/x.tgz"], "integrity": integ, "dir": "pkg"}],
            "entry": "pkg/bin/tool.js"}}}}
        res = k.clis.install_private("toy")
        self.assertTrue(Path(res["path"]).is_file())
        self.assertEqual([c.url for c in sender.calls], ["https://registry.npmjs.org/x.tgz", "https://registry.npmmirror.com/x.tgz"])
        prog = k.clis._installs["toy"]
        self.assertEqual((prog["host"], prog["downloaded"]), ("registry.npmmirror.com", len(body)))

    def test_bad_checksum_everywhere_fails_with_the_reasons(self):
        k, _ = self._kernel([{"method": "GET", "url": "https://registry.npmjs.org/y.tgz", "body_bytes": b"x"},
                             {"method": "GET", "url": "https://registry.npmmirror.com/y.tgz", "status": 404, "text": ""}])
        k.clis.specs["toy"] = {"title": "Toy", "binary": "toy", "private": {"version": "1", "platforms": {"any": {
            "tarballs": [{"url": "https://registry.npmjs.org/y.tgz", "mirrors": ["https://registry.npmmirror.com/y.tgz"],
                          "integrity": "sha512-AAAA", "dir": "pkg"}], "entry": "pkg/a"}}}}
        k.clis.install_async("toy")
        for _ in range(100):
            if k.clis._installs["toy"]["state"] != "running":
                break
            time.sleep(0.05)
        st = k.clis._installs["toy"]
        self.assertEqual(st["state"], "failed")
        self.assertIn("registry.npmjs.org", st["error"])
        self.assertIn("registry.npmmirror.com", st["error"])

    def test_cancel(self):
        from mesh_kernel.errors import Cancelled

        gate = threading.Event()
        k, sender = self._kernel([])

        def slow(out, cancel=None):
            gate.set()
            while not (cancel and cancel.is_set()):
                time.sleep(0.02)
            raise Cancelled("request cancelled")

        k.transport.sender = slow
        k.clis.specs["toy"] = {"title": "Toy", "binary": "toy", "private": {"version": "1", "platforms": {"any": {
            "tarballs": [{"url": "https://registry.npmjs.org/z.tgz", "integrity": "sha512-AAAA", "dir": "pkg"}], "entry": "pkg/a"}}}}
        k.clis.install_async("toy")
        self.assertTrue(gate.wait(5))
        call(k, "clis.install_cancel", name="toy")
        for _ in range(100):
            if k.clis._installs["toy"]["state"] != "running":
                break
            time.sleep(0.05)
        self.assertEqual(k.clis._installs["toy"]["state"], "cancelled")

    def test_catalog_tarballs_have_a_mirror(self):
        from helpers import PLUGIN

        specs = json.loads((PLUGIN / "catalog/clis.json").read_text())
        specs = specs.get("clis", specs)
        for name, s in specs.items():
            for pl in ((s.get("private") or {}).get("platforms") or {}).values() if isinstance(s, dict) else []:
                for tb in pl["tarballs"]:
                    self.assertTrue(tb.get("mirrors"), name)


FAKE_CODEX = """#!/bin/sh
if [ "$1" = "--version" ]; then echo "codex-cli 0.172.0"; exit 0; fi
if [ "$1" = "login" ] && [ "$2" = "status" ]; then
  if [ -f "$HOME/.codex/auth.json" ]; then echo "Logged in using ChatGPT"; exit 0; fi
  echo "Not logged in"; exit 1
fi
echo "HOME=$HOME CODEX_HOME=${CODEX_HOME:-}"
"""


class SharedSignIn(unittest.TestCase):
    """Subscription accounts that use the command-line tool's own sign-in (0.2.1)."""

    def setUp(self):
        import os
        import stat

        self.home = Path(tempfile.mkdtemp())
        self.k, _ = standalone_kernel([], real_home=self.home)
        tool = self.home / "bin/codex"
        tool.parent.mkdir(parents=True)
        tool.write_text(FAKE_CODEX)
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
        spec = dict(self.k.clis.specs["codex"])
        spec["sources"] = [{"kind": "file", "path": "~/bin/codex"}]
        self.k.clis.specs["codex"] = spec
        self.before = sorted(str(x.relative_to(self.home)) for x in self.home.rglob("*"))
        os.environ.pop("CODEX_HOME", None)

    def _sign_in(self):
        (self.home / ".codex").mkdir(exist_ok=True)
        (self.home / ".codex/auth.json").write_text("{}")
        self.k.clis._shared_cache.clear()
        self.before = sorted(str(x.relative_to(self.home)) for x in self.home.rglob("*"))

    def test_offered_only_when_the_tool_is_signed_in(self):
        v = {x["id"]: x for x in call(self.k, "vendors")}["codex"]["cli"]
        self.assertTrue(v["installed"])
        self.assertFalse(v["existing_login"])
        with self.assertRaises(InvalidRequest):
            call(self.k, "accounts.add", vendor="codex", shared_login=True)
        self._sign_in()
        v = {x["id"]: x for x in call(self.k, "vendors")}["codex"]["cli"]
        self.assertTrue(v["existing_login"])
        a = call(self.k, "accounts.add", vendor="codex", label="Codex · 命令行登录", shared_login=True)
        self.assertEqual((a["next"], a["credential"]["mode"], a["credential"]["extra"]["shared_login"]), ("test", "official_client", True))
        with self.assertRaises(InvalidRequest):  # one account per tool sign-in
            call(self.k, "accounts.add", vendor="codex", shared_login=True)
        v = {x["id"]: x for x in call(self.k, "vendors")}["codex"]["cli"]
        self.assertEqual(v["shared_account"], a["credential"]["id"])

    def test_runs_with_the_users_home_and_writes_nothing(self):
        self._sign_in()
        cid = call(self.k, "accounts.add", vendor="codex", shared_login=True)["credential"]["id"]
        cred = self.k.credentials.get(cid)
        env = self.k.clis.prepare_home("codex", cred, True)
        self.assertEqual(env, {"HOME": str(self.home)}, "no CODEX_HOME of Mesh's, no per-account HOME")
        self.assertFalse((self.k.clis.homes_root / cid).exists())
        self.assertEqual(call(self.k, "accounts.test", id=cid)["state"], "ok")
        after = sorted(str(x.relative_to(self.home)) for x in self.home.rglob("*"))
        self.assertEqual(after, self.before, "nothing created, linked or written in the user's HOME")
        with self.assertRaises(InvalidRequest):
            self.k.clis.login_start("codex", cred, False)
        acct = next(x for x in call(self.k, "accounts.list")["accounts"] if x["id"] == cid)
        self.assertTrue(acct["shared_login"])
        r = call(self.k, "accounts.delete", id=cid)
        self.assertFalse(r["revoke_reminder"])
        self.assertTrue((self.home / ".codex/auth.json").is_file(), "deleting the account leaves the tool's sign-in alone")

    def test_users_own_config_variable_is_kept(self):
        import os

        self._sign_in()
        cid = call(self.k, "accounts.add", vendor="codex", shared_login=True)["credential"]["id"]
        os.environ["CODEX_HOME"] = str(self.home / ".codex")
        self.addCleanup(os.environ.pop, "CODEX_HOME", None)
        self.assertEqual(self.k.clis.prepare_home("codex", self.k.credentials.get(cid), False)["CODEX_HOME"], str(self.home / ".codex"))

    def test_sign_in_file_check_without_a_status_command(self):
        spec = dict(self.k.clis.specs["codex"])
        spec["login"] = {**spec["login"], "status": None, "shared_files": ["~/.codex/auth.json"]}
        self.k.clis.specs["codex"] = spec
        self.assertFalse(self.k.clis.existing_login("codex")["logged_in"])
        self._sign_in()
        self.assertTrue(self.k.clis.existing_login("codex")["logged_in"])

    def test_gemini_add_metadata_and_login_status_file_check(self):
        added = call(self.k, "accounts.add", vendor="gemini-cli")
        self.assertEqual((added["credential"]["cli"], added["credential"]["login_cmd"]), ("gemini", False))
        cx = call(self.k, "accounts.add", vendor="codex")
        self.assertEqual((cx["credential"]["cli"], cx["credential"]["login_cmd"]), ("codex", True))
        v = {x["id"]: x for x in call(self.k, "vendors")}
        self.assertFalse(v["gemini-cli"]["cli"]["login_cmd"])
        self.assertTrue(v["codex"]["cli"]["login_cmd"])
        cid = added["credential"]["id"]
        self.assertEqual(call(self.k, "accounts.test", id=cid)["state"], "login_expired")
        home = self.k.clis.home_of(self.k.credentials.get(cid))
        (home / ".gemini").mkdir(parents=True, exist_ok=True)
        (home / ".gemini/oauth_creds.json").write_text("{}")
        self.assertEqual(call(self.k, "accounts.test", id=cid)["state"], "ok")

    def test_vendors_refresh_bypasses_shared_login_cache(self):
        v1 = {x["id"]: x for x in call(self.k, "vendors")}["codex"]["cli"]
        self.assertFalse(v1["existing_login"])
        (self.home / ".codex").mkdir(exist_ok=True)
        (self.home / ".codex/auth.json").write_text("{}")
        # without refresh, cached for 60s
        v2 = {x["id"]: x for x in call(self.k, "vendors")}["codex"]["cli"]
        self.assertFalse(v2["existing_login"])
        # with refresh=True, detected immediately
        v3 = {x["id"]: x for x in call(self.k, "vendors", refresh=True)}["codex"]["cli"]
        self.assertTrue(v3["existing_login"])


    def test_the_node_runner_keeps_home(self):
        from mesh_kernel.credentials import Credential
        from mesh_kernel.transport.platform import PlatformTransport

        t = PlatformTransport.__new__(PlatformTransport)
        t._node_of = lambda c: "node-1"
        t._netns_prefix = lambda c: ["/usr/local/lib/plugin-routes/run", "a" * 24, "--"]
        cred = Credential(id="c", adapter="codex_cli", kind="subscription", mode="official_client", extra={"shared_login": True})
        launch = t.prepare_cli(cred, ["codex", "exec"], {"HOME": str(self.home)}, None)
        self.assertEqual(launch.argv[:3], ["/usr/local/lib/plugin-routes/run", "a" * 24, "--"])
        self.assertEqual(launch.env["HOME"], str(self.home), "the tool's own sign-in is found inside the node's network")


class AlwaysAllowJobs(unittest.TestCase):
    def test_confirm_all_releases_held_jobs_and_spend_guard_off_allows_future(self):
        k, _ = kernel([{"method": "POST", "url": "https://api.openai.com/v1/images/generations",
                        "json": {"data": [{"b64_json": base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()}]}}])
        k.put_credential({"id": "oa", "adapter": "openai", "kind": "api_key"})
        k.set_secret("oa", FAKE_KEY)
        k.put_route({"id": "img", "capability": "image.generate", "members": [{"credential": "oa", "model": "unpriced-img"}]}, make_default=True)
        j1 = k.submit_job("image.generate", {"prompt": "a"})
        j2 = k.submit_job("image.generate", {"prompt": "b"})
        self.assertEqual((j1["status"], j2["status"]), ("needs_confirmation", "needs_confirmation"))
        call(k, "spend.set", enabled=False)
        rel = call(k, "jobs.confirm_all")
        self.assertEqual(rel["count"], 2)
        self.assertEqual(set(rel["confirmed"]), {j1["job_id"], j2["job_id"]})
        j3 = k.submit_job("image.generate", {"prompt": "c"})
        self.assertNotEqual(j3["status"], "needs_confirmation")


class PanelScripts(unittest.TestCase):
    """The page's scripts parse, and every string key they use exists in zh-CN and en."""

    def setUp(self):
        import shutil

        self.node = shutil.which("node")
        if not self.node:
            self.skipTest("node is not installed")

    def test_scripts_parse(self):
        import shutil
        import subprocess

        from helpers import PLUGIN

        tmp = Path(tempfile.mkdtemp())
        for f in (PLUGIN / "view/js").glob("*.js"):
            shutil.copy(f, tmp / (f.stem + ".mjs"))
            r = subprocess.run([self.node, "--check", str(tmp / (f.stem + ".mjs"))], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f"{f.name}: {r.stderr}")

    def test_every_key_in_both_languages(self):
        import subprocess

        from helpers import PLUGIN

        script = Path(__file__).parent / "dev_view/i18n_keys.mjs"
        r = subprocess.run([self.node, str(script), str(PLUGIN / "view/js")], capture_output=True, text=True)
        self.assertTrue(r.stdout.strip().endswith("defined") and r.stdout.startswith("ok"), r.stdout + r.stderr)

    def test_no_reserved_words_and_no_external_resources(self):
        from helpers import PLUGIN

        for f in list((PLUGIN / "view").rglob("*.js")) + list((PLUGIN / "view").rglob("*.css")) + [PLUGIN / "view/index.html"]:
            text = f.read_text(encoding="utf-8")
            self.assertNotRegex(text.lower(), r"\bcage\b", f.name)
            self.assertNotRegex(text, r"https?://(?!127\.0\.0\.1)[a-z0-9.-]+/[^\s\"']*\.(js|css|woff2?)", f"{f.name} loads an external resource")


if __name__ == "__main__":
    unittest.main()
