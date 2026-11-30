"""console_url: where the user revokes a key at the vendor, sent with secret and
sign-in requests; in standalone mode the panel reminds the user itself."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from helpers import FAKE_KEY, seed_models_dev, standalone_kernel

from fake_platform import FakePlatform
from mesh_kernel.errors import InvalidRequest
from mesh_kernel.kernel import MeshKernel
from mesh_kernel.transport import PlatformClient, PlatformTransport, ReplaySender
from mesh_kernel.util import console_url_ok


class ConsoleUrlTests(unittest.TestCase):
    def test_validation(self) -> None:
        self.assertEqual(console_url_ok("https://fal.ai/dashboard/keys"), "https://fal.ai/dashboard/keys")
        self.assertEqual(console_url_ok("https://chatgpt.com/#settings/Security"), "https://chatgpt.com/#settings/Security")
        for bad in ("http://fal.ai/keys", "https://127.0.0.1/keys", "https://localhost/keys", "https://intranet/keys",
                    "https://u@fal.ai/keys", "https://fal.ai:8443/keys", "https://evil.com\\@fal.ai/", "https://x.local/keys"):
            with self.assertRaises(InvalidRequest, msg=bad):
                console_url_ok(bad)

    def test_sent_with_secret_and_signin_requests(self) -> None:
        plat = FakePlatform(ReplaySender([]))
        self.addCleanup(plat.close)
        k = MeshKernel(Path(tempfile.mkdtemp()), transport=PlatformTransport(PlatformClient.from_env(plat.env())), real_home=Path(tempfile.mkdtemp()))
        seed_models_dev(k)
        k.put_credential({"id": "fal-1", "adapter": "fal", "kind": "api_key"})
        plat.pending_values["fal-1"] = FAKE_KEY
        k.request_secret("fal-1")
        self.assertEqual([e["console_url"] for e in plat.log if e["op"] == "secrets_request"], ["https://fal.ai/dashboard/keys"])
        k.put_credential({"id": "sub", "adapter": "codex_cli", "kind": "subscription", "mode": "inject"})
        plat.pending_values["sub"] = "at"
        flow = k.oauth_start("sub")["flow"]
        deadline = time.time() + 10
        while k.oauth_status(flow)["state"] == "waiting" and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual([e["console_url"] for e in plat.log if e["op"] == "oauth_login"], ["https://chatgpt.com/#settings/Security"])

    def test_override_is_validated_and_used(self) -> None:
        k, _ = standalone_kernel([])
        with self.assertRaises(InvalidRequest):
            k.put_credential({"id": "r", "adapter": "openai", "kind": "api_key_base_url", "base_url": "https://relay.example",
                              "extra": {"console_url": "http://relay.example/keys"}})
        k.put_credential({"id": "r", "adapter": "openai", "kind": "api_key_base_url", "base_url": "https://relay.example",
                          "extra": {"console_url": "https://relay.example/keys"}})
        self.assertEqual(k.console_url_for(k.credentials.get("r")), "https://relay.example/keys")
        k.put_credential({"id": "o", "adapter": "openai", "kind": "api_key"})
        self.assertEqual(k.console_url_for(k.credentials.get("o")), "https://platform.openai.com/api-keys")

    def test_standalone_reminder_and_delete_removes_the_login_home(self) -> None:
        k, _ = standalone_kernel([], real_home=Path(tempfile.mkdtemp()))
        k.put_credential({"id": "cx", "adapter": "codex_cli", "kind": "subscription", "mode": "official_client"})
        k.put_credential({"id": "f", "adapter": "fal", "kind": "api_key"})
        rows = {c["id"]: c for c in k.list_credentials()}
        self.assertTrue(rows["cx"]["revoke_reminder"])
        self.assertFalse(rows["f"]["revoke_reminder"])
        self.assertEqual(rows["f"]["console_url"], "https://fal.ai/dashboard/keys")
        home = k.clis.home_of(k.credentials.get("cx"))
        k.clis.prepare_home("codex", k.credentials.get("cx"), False)
        (home / ".codex/auth.json").write_text("{}")
        res = k.delete_credential("cx")
        self.assertTrue(res["revoke_reminder"])
        self.assertFalse(home.exists(), "the official client's login is removed with the credential")

    def test_recipe_with_bad_console_url_is_invalid(self) -> None:
        from mesh_kernel.oauth import check_recipes

        r = {"id": "r", "authorizeUrl": "https://a.test/a", "tokenUrl": "https://a.test/t", "clientId": "c", "console_url": "http://a.test/keys"}
        self.assertTrue(check_recipes([r]))


if __name__ == "__main__":
    unittest.main()
