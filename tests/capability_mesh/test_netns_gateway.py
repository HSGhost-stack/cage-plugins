"""Inject-mode CLIs on a node-bound credential run entirely inside the credential's
namespace: the gateway is a per-job Unix socket reached through a forwarder on the
namespace's own loopback; both run under the platform's exec prefix."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from helpers import FAKE_KEY, seed_models_dev

from fake_platform import FakePlatform
from mesh_kernel.kernel import MeshKernel
from mesh_kernel.transport import PlatformClient, PlatformTransport, ReplaySender

FAKE_CLAUDE = r'''
import json, os, sys, time, urllib.request
out = os.environ["HOME"] + "/cli.json"
json.dump(dict(os.environ), open(out, "w"))
while not os.path.exists(os.environ["HOME"] + "/go"):
    time.sleep(0.05)
base, key = os.environ["ANTHROPIC_BASE_URL"], os.environ["ANTHROPIC_API_KEY"]
req = urllib.request.Request(base + "/v1/messages", data=b'{"model":"claude-x","messages":[]}', headers={"x-api-key": key}, method="POST")
reply = json.load(urllib.request.urlopen(req))
print(json.dumps({"result": reply["content"][0]["text"]}))
'''


def make_exec(path: Path, log: Path) -> Path:
    path.write_text("#!/bin/sh\n" f'echo "$*" >> "{log}"\n' 'exec "$@"\n')
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


class NetnsGatewayTests(unittest.TestCase):
    def test_cli_and_forwarder_run_under_the_prefix_and_use_the_unix_socket(self) -> None:
        os.environ["PLUGIN_PLATFORM_TOKEN"] = "f" * 64
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-leak-test"
        self.addCleanup(os.environ.pop, "PLUGIN_PLATFORM_TOKEN", None)
        self.addCleanup(os.environ.pop, "ANTHROPIC_API_KEY", None)
        upstream = ReplaySender([{"method": "POST", "url": "https://api.anthropic.com/v1/messages",
                                  "json": {"content": [{"type": "text", "text": "via the node"}], "usage": {"input_tokens": 1, "output_tokens": 1}}}])
        plat = FakePlatform(upstream)
        self.addCleanup(plat.close)
        tmp = Path(tempfile.mkdtemp())
        log = tmp / "prefix.log"
        plat.netns_exec = [str(make_exec(tmp / "run-in-netns", log))]
        k = MeshKernel(tmp / "state", transport=PlatformTransport(PlatformClient.from_env(plat.env()), local_sender=upstream),
                       project_dir=tmp, real_home=tmp / "home", poll_scale=0.01)
        self.addCleanup(k.gateway.close)
        seed_models_dev(k)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "ak", "adapter": "anthropic", "kind": "api_key"})
        plat.pending_values["ak"] = FAKE_KEY
        k.request_secret("ak")
        fake = tmp / "bin/claude"
        fake.parent.mkdir()
        fake.write_text("#!/usr/bin/env python3\n" + FAKE_CLAUDE)
        fake.chmod(0o755)
        k.put_credential({"id": "cc", "adapter": "claude_cli", "kind": "subscription", "mode": "inject",
                          "egress": {"mode": "node", "node": "node-tokyo"}, "extra": {"bin": str(fake), "upstream": "ak"}})
        self.assertEqual(plat.vault["cc"]["node"], "node-tokyo")
        k.put_route({"id": "c", "capability": "code", "members": [{"credential": "cc", "model": "claude-x"}]})
        jid = k.submit_job("code", {"task": "hello"})["job_id"]
        home = k.state_dir / "homes/cc"
        deadline = time.time() + 15
        while not (home / "cli.json").exists() and time.time() < deadline:
            time.sleep(0.05)
        env = json.loads((home / "cli.json").read_text())

        # both the forwarder and the CLI were started under the namespace prefix
        runs = log.read_text().splitlines()
        self.assertTrue(any("mesh-tcp-unix" in r for r in runs), runs)
        self.assertTrue(any(str(fake) in r for r in runs), runs)

        # the CLI's base URL is the forwarder inside the namespace, not the plugin's TCP gateway
        base, key = env["ANTHROPIC_BASE_URL"], env["ANTHROPIC_API_KEY"]
        self.assertTrue(base.startswith("http://127.0.0.1:"))
        self.assertNotIn(f":{k.gateway.port}/", base)
        # even knowing the plugin's TCP gateway port, this job's key is refused there
        req = urllib.request.Request(f"http://127.0.0.1:{k.gateway.port}{base.split(str(base.split('/')[2]))[1]}/v1/messages",
                                     data=b'{"model":"claude-x"}', headers={"x-api-key": key}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 401)
        sock = next((k.state_dir / "gw").glob("*/gw.sock"))
        self.assertEqual(stat.S_IMODE(sock.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(sock.parent.stat().st_mode), 0o700)

        (home / "go").write_text("1")
        done = k.job_status(jid, wait_seconds=30)
        self.assertEqual(done["status"], "succeeded", done)
        self.assertEqual(done["text"], "via the node", "the request reached the gateway through the Unix socket")
        sent = next(c for c in upstream.calls if c.url.endswith("/v1/messages"))
        self.assertEqual(sent.headers["x-api-key"], FAKE_KEY, "the platform injected the real key")

        # no platform token or real keys reached either child
        self.assertFalse(any(k2.startswith("PLUGIN_PLATFORM") for k2 in env))
        self.assertTrue(env["ANTHROPIC_API_KEY"].startswith("mesh-"))
        self.assertNotIn(FAKE_KEY, json.dumps(env))
        fwd = [r for r in runs if "mesh-tcp-unix" in r][0]
        self.assertNotIn("PLUGIN_PLATFORM", fwd)
        self.assertFalse(list((k.state_dir / "gw").glob("*/gw.sock")), "the job's socket is removed with the session")
        self.assertEqual(list((k.state_dir / "agents").glob("*.json")), [], "forwarder and agent are gone")

    def test_environment_egress_keeps_the_tcp_path(self) -> None:
        plat = FakePlatform(ReplaySender([]))
        self.addCleanup(plat.close)
        tmp = Path(tempfile.mkdtemp())
        log = tmp / "prefix.log"
        plat.netns_exec = [str(make_exec(tmp / "run-in-netns", log))]
        k = MeshKernel(tmp / "state", transport=PlatformTransport(PlatformClient.from_env(plat.env())), project_dir=tmp, real_home=tmp / "home", poll_scale=0.01)
        self.addCleanup(k.gateway.close)
        seed_models_dev(k)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "ak", "adapter": "anthropic", "kind": "api_key"})
        plat.pending_values["ak"] = FAKE_KEY
        k.request_secret("ak")
        fake = tmp / "bin/claude"
        fake.parent.mkdir()
        fake.write_text("#!/usr/bin/env python3\nimport json, os\njson.dump(dict(os.environ), open(os.environ['HOME'] + '/cli.json', 'w'))\nprint(json.dumps({'result': 'ok'}))\n")
        fake.chmod(0o755)
        k.put_credential({"id": "cc", "adapter": "claude_cli", "kind": "subscription", "mode": "inject", "extra": {"bin": str(fake), "upstream": "ak"}})
        k.put_route({"id": "c", "capability": "code", "members": [{"credential": "cc", "model": "claude-x"}]})
        self.assertEqual(k.job_status(k.submit_job("code", {"task": "x"})["job_id"], wait_seconds=20)["status"], "succeeded")
        env = json.loads((k.state_dir / "homes/cc/cli.json").read_text())
        self.assertIn(f":{k.gateway.port}/", env["ANTHROPIC_BASE_URL"])
        self.assertFalse(log.exists(), "no prefix for environment egress")


if __name__ == "__main__":
    unittest.main()
