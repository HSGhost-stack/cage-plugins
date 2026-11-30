"""Hosts outside the manifest ceiling and recipes outside the manifest, with and
without the platform's extra_hosts feature."""

from __future__ import annotations

import copy
import json
import tempfile
import time
import unittest
from pathlib import Path

from helpers import FAKE_KEY, PLUGIN, seed_models_dev

from fake_platform import FakePlatform
from mesh_kernel.errors import NotSupported
from mesh_kernel.kernel import MeshKernel
from mesh_kernel.transport import PlatformClient, PlatformTransport, ReplaySender
from mesh_kernel.transport.platform import INLINE_RECIPE_FIELD

BASE_FEATURES = ("secrets", "inject", "release", "nodes", "egress", "netns", "events")
CEILING = json.loads((PLUGIN / "plugin.json").read_text())["contributes"]["platform"]["secrets"]["hosts"]


def wait_done(k, flow):
    deadline = time.time() + 10
    while time.time() < deadline:
        s = k.oauth_status(flow)
        if s["state"] != "waiting":
            return s
        time.sleep(0.05)
    return k.oauth_status(flow)


class ExtraHostsTests(unittest.TestCase):
    def kernel(self, extra: bool):
        plat = FakePlatform(ReplaySender([]), features=BASE_FEATURES + (("extra_hosts",) if extra else ()), ceiling=CEILING)
        self.addCleanup(plat.close)
        k = MeshKernel(Path(tempfile.mkdtemp()), transport=PlatformTransport(PlatformClient.from_env(plat.env())), real_home=Path(tempfile.mkdtemp()))
        seed_models_dev(k)
        return k, plat

    def test_custom_base_url_without_extra_hosts_is_refused_clearly(self) -> None:
        k, plat = self.kernel(extra=False)
        k.put_credential({"id": "relay", "adapter": "openai", "kind": "api_key_base_url", "base_url": "https://relay.example-llm.test"})
        spec = k.secret_hosts("relay")
        self.assertEqual((spec["outside_ceiling"], spec["allowed"]), (["relay.example-llm.test"], False))
        with self.assertRaises(NotSupported) as cm:
            k.request_secret("relay")
        self.assertIn("standalone", str(cm.exception))
        st = next(c for c in k.list_credentials() if c["id"] == "relay")
        self.assertEqual(st["state"], "hosts_not_supported")
        self.assertNotIn("relay", plat.vault)
        # a host inside the ceiling is unaffected
        k.put_credential({"id": "oa", "adapter": "openai", "kind": "api_key"})
        self.assertTrue(k.secret_hosts("oa")["allowed"])

    def test_custom_base_url_with_extra_hosts_goes_to_the_host_window(self) -> None:
        k, plat = self.kernel(extra=True)
        k.put_credential({"id": "relay", "adapter": "openai", "kind": "api_key_base_url", "base_url": "https://relay.example-llm.test"})
        spec = k.secret_hosts("relay")
        self.assertEqual((spec["outside_ceiling"], spec["extra_hosts"], spec["allowed"]), (["relay.example-llm.test"], True, True))
        plat.pending_values["relay"] = FAKE_KEY
        k.request_secret("relay")
        self.assertEqual(plat.vault["relay"]["hosts"], ["relay.example-llm.test"])
        self.assertEqual(plat.outside_approved, ["relay.example-llm.test"])

    def test_shipped_recipe_goes_by_id_and_catalog_only_recipe_inline(self) -> None:
        k, plat = self.kernel(extra=True)
        k.put_credential({"id": "sub-a", "adapter": "codex_cli", "kind": "subscription", "mode": "inject"})
        plat.pending_values["sub-a"] = "at-1"
        self.assertEqual(wait_done(k, k.oauth_start("sub-a")["flow"])["state"], "done")
        self.assertFalse(any(e["op"] == "inline_recipe" for e in plat.log), "the manifest's own recipe is sent by id")

        new = {"id": "vendor-x", "title": "X", "cli": "codex", "authorizeUrl": "https://auth.vendor-x.test/authorize",
               "tokenUrl": "https://auth.vendor-x.test/token", "clientId": "cid", "scopes": ["openid"],
               "redirect": {"host": "localhost", "port": 0, "path": "/cb"}, "api_base": "https://api.vendor-x.test/v1", "api_hosts": ["api.vendor-x.test"]}
        k.oauth.recipes = {"vendor-x": new}
        k.catalog.approve_hosts(["auth.vendor-x.test", "api.vendor-x.test"])  # Mesh's own host approval
        k.put_credential({"id": "sub-b", "adapter": "codex_cli", "kind": "subscription", "mode": "inject"})
        plat.pending_values["sub-b"] = "at-2"
        r = k.oauth_start("sub-b")
        self.assertEqual(wait_done(k, r["flow"])["state"], "done")
        inline = [e for e in plat.log if e["op"] == "inline_recipe"]
        self.assertEqual(inline[-1]["recipe"]["id"], "vendor-x")
        self.assertNotIn("api_base", inline[-1]["recipe"], "only the contract's recipe fields are sent")
        self.assertIn("api.vendor-x.test", plat.outside_approved)

    def test_changed_catalog_recipe_goes_inline(self) -> None:
        k, plat = self.kernel(extra=True)
        changed = copy.deepcopy(k.oauth.recipes["openai-codex"])
        changed["scopes"] = changed["scopes"] + ["extra.scope"]
        k.oauth.recipes = {"openai-codex": changed}
        k.put_credential({"id": "sub-c", "adapter": "codex_cli", "kind": "subscription", "mode": "inject"})
        plat.pending_values["sub-c"] = "at-3"
        self.assertEqual(wait_done(k, k.oauth_start("sub-c")["flow"])["state"], "done")
        inline = [e for e in plat.log if e["op"] == "inline_recipe"]
        self.assertEqual(inline[-1]["recipe"]["scopes"][-1], "extra.scope")
        self.assertTrue(inline[-1]["recipe"]["id"].startswith("openai-codex-"), "a declared id cannot be reused inline (conflict)")

    def test_inline_recipe_needs_extra_hosts(self) -> None:
        k, plat = self.kernel(extra=False)
        changed = copy.deepcopy(k.oauth.recipes["openai-codex"])
        changed["clientId"] = "other"
        k.oauth.recipes = {"openai-codex": changed}
        k.put_credential({"id": "sub-d", "adapter": "codex_cli", "kind": "subscription", "mode": "inject"})
        with self.assertRaises(NotSupported):
            k.oauth_start("sub-d")
        self.assertEqual([e for e in plat.log if e["op"] in ("oauth_login", "inline_recipe")], [])

    def test_wildcards_cover_one_label(self) -> None:
        from mesh_kernel.kernel import host_covered
        from mesh_kernel.transport.standalone import host_matches

        self.assertTrue(host_matches("queue.fal.run", ["*.fal.run"]))
        self.assertFalse(host_matches("a.b.fal.run", ["*.fal.run"]))
        self.assertFalse(host_matches("fal.run", ["*.fal.run"]))
        self.assertTrue(host_covered("*.fal.run", ["*.fal.run"]))
        self.assertFalse(host_covered("x.y.fal.run", ["*.fal.run"]))

    def test_standalone_ignores_the_ceiling(self) -> None:
        from helpers import standalone_kernel

        k, _ = standalone_kernel([])
        k.put_credential({"id": "relay", "adapter": "openai", "kind": "api_key_base_url", "base_url": "https://relay.example-llm.test"})
        self.assertTrue(k.secret_hosts("relay")["allowed"])
        self.assertEqual(k.set_secret("relay", FAKE_KEY)["ok"], True)


_ = INLINE_RECIPE_FIELD

if __name__ == "__main__":
    unittest.main()
