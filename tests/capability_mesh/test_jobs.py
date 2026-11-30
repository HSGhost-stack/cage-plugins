"""Async job lifecycle: run, cancel, failover after submit, spend guard,
resume after restart, chat sessions."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from helpers import FAKE_KEY, RODIN, add_fal, fal_rodin_routes, standalone_kernel

from mesh_kernel.api import call_panel
from mesh_kernel.kernel import MeshKernel
from mesh_kernel.transport import ReplaySender, StandaloneTransport
from mesh_kernel.transport.secretstore import MemoryBackend


def slow_rodin(request_id="req-slow"):
    routes = fal_rodin_routes(request_id)
    routes[2] = {"method": "GET", "url": f"https://queue.fal.run/{RODIN}/requests/{request_id}/status*", "json": {"status": "IN_PROGRESS"}}
    routes.append({"method": "PUT", "url": f"https://queue.fal.run/{RODIN}/requests/{request_id}/cancel", "json": {"status": "CANCELLATION_REQUESTED"}})
    return routes


class JobTests(unittest.TestCase):
    def test_states_progress_and_listing(self) -> None:
        project = Path(tempfile.mkdtemp())
        k, _ = standalone_kernel(fal_rodin_routes(), project=project)
        add_fal(k)
        k.set_spend_guard(enabled=False)
        job = k.submit_job("3d.generate", {"prompt": "crate"})
        self.assertTrue(job["job_id"].startswith("j"))
        done = k.job_status(job["job_id"], wait_seconds=30, detail=True)
        self.assertEqual(done["status"], "succeeded")
        self.assertTrue(done["files"][0]["path"].startswith(f".mesh/outputs/{job['job_id']}/"))
        self.assertEqual(done["progress"], 1.0)
        listed = call_panel(k, "jobs.list", {})
        self.assertEqual(listed[0]["job_id"], job["job_id"])
        prev = call_panel(k, "jobs.preview", {"job_id": job["job_id"], "path": done["files"][0]["path"]})
        self.assertTrue(prev["data_url"].startswith("data:model/gltf-binary;base64,"))
        with self.assertRaises(Exception):
            call_panel(k, "jobs.preview", {"job_id": job["job_id"], "path": "../../etc/passwd"})

    def test_cancel_running_job(self) -> None:
        k, sender = standalone_kernel(slow_rodin())
        add_fal(k)
        k.set_spend_guard(enabled=False)
        job = k.submit_job("3d.generate", {"prompt": "crate"})
        deadline = time.time() + 10
        while k.job_status(job["job_id"])["status"] != "running" and time.time() < deadline:
            time.sleep(0.02)
        res = k.cancel_job(job["job_id"])
        self.assertEqual(res["status"], "cancelled")
        self.assertTrue(any(c.method == "PUT" and c.url.endswith("/cancel") for c in sender.calls), "vendor told to cancel")

    def test_failover_after_vendor_side_failure(self) -> None:
        bad = fal_rodin_routes("req-bad")
        bad[2] = {"method": "GET", "url": f"https://queue.fal.run/{RODIN}/requests/req-bad/status*", "json": {"status": "COMPLETED", "error": "GPU fell over"}}
        good = fal_rodin_routes("req-good")
        # first submit gets req-bad, the second gets req-good
        submit = {"method": "POST", "url": f"https://queue.fal.run/{RODIN}", "responses": [bad[1]["json"] and {"json": bad[1]["json"]}, {"json": good[1]["json"]}]}
        routes = [good[0], submit, bad[2], good[2], good[3], good[4], good[5]]
        k, _ = standalone_kernel(routes)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "fal-a", "adapter": "fal"})
        k.put_credential({"id": "fal-b", "adapter": "fal"})
        k.set_secret("fal-a", FAKE_KEY)
        k.set_secret("fal-b", FAKE_KEY + "b")
        k.put_route({"id": "g", "capability": "3d.generate", "members": [{"credential": "fal-a", "model": RODIN}, {"credential": "fal-b", "model": RODIN}]})
        done = k.job_status(k.submit_job("3d.generate", {"prompt": "crate"})["job_id"], wait_seconds=30, detail=True)
        self.assertEqual(done["status"], "succeeded", done)
        self.assertEqual(done["route"]["credential"], "fal-b")
        self.assertEqual(done["failovers"], 1)
        self.assertEqual(done["attempts"][0]["error"]["code"], "vendor_error")

    def test_failover_on_quota_and_missing_secret(self) -> None:
        routes = fal_rodin_routes()
        routes[1] = {"method": "POST", "url": f"https://queue.fal.run/{RODIN}", "responses": [
            {"status": 429, "headers": {"Retry-After": "120"}, "json": {"detail": "rate limited"}}, {"json": routes[1]["json"]}]}
        k, _ = standalone_kernel(routes)
        k.set_spend_guard(enabled=False)
        for cid in ("nokey", "limited", "ok"):
            k.put_credential({"id": cid, "adapter": "fal"})
        k.set_secret("limited", FAKE_KEY)
        k.set_secret("ok", FAKE_KEY)
        k.put_route({"id": "g", "capability": "3d.generate", "members": [{"credential": c, "model": RODIN} for c in ("nokey", "limited", "ok")]})
        done = k.job_status(k.submit_job("3d.generate", {"prompt": "crate"})["job_id"], wait_seconds=30, detail=True)
        self.assertEqual(done["status"], "succeeded", done)
        self.assertEqual([a["error"]["code"] for a in done["attempts"] if a.get("error")], ["secret_missing", "quota_exceeded"])
        creds = {c["id"]: c for c in k.list_credentials()}
        self.assertEqual(creds["limited"]["state"], "quota_exhausted")
        self.assertEqual(creds["nokey"]["state"], "secret_missing")

    def test_spend_guard_holds_until_confirmed(self) -> None:
        k, _ = standalone_kernel(fal_rodin_routes())
        add_fal(k)
        k.set_spend_guard(enabled=True, per_call_usd=0.1, per_day_usd=100)
        held = k.submit_job("3d.generate", {"prompt": "crate"})
        self.assertEqual(held["status"], "needs_confirmation")
        self.assertIn("per-call limit", held["hold_reason"])
        time.sleep(0.1)
        self.assertEqual(k.job_status(held["job_id"])["status"], "needs_confirmation")
        call_panel(k, "jobs.confirm", {"job_id": held["job_id"]})
        self.assertEqual(k.job_status(held["job_id"], wait_seconds=30)["status"], "succeeded")
        # daily limit: today's spend (0.4) + 0.4 > 0.5
        k.set_spend_guard(per_call_usd=10, per_day_usd=0.5)
        self.assertEqual(k.submit_job("3d.generate", {"prompt": "crate"})["status"], "needs_confirmation")
        # guard off: nothing is held, spend still recorded
        k.set_spend_guard(enabled=False)
        j = k.submit_job("3d.generate", {"prompt": "crate"})
        self.assertNotEqual(j["status"], "needs_confirmation")
        held2 = call_panel(k, "jobs.list", {"status": "needs_confirmation"})
        self.assertEqual(k.cancel_job(held2[0]["job_id"])["status"], "cancelled")

    def test_resume_after_restart(self) -> None:
        state = Path(tempfile.mkdtemp())
        project = Path(tempfile.mkdtemp())
        k1, _ = standalone_kernel(slow_rodin("req-r"), project=project, state=state)
        secrets = k1.transport.secrets
        add_fal(k1)
        k1.set_spend_guard(enabled=False)
        jid = k1.submit_job("3d.generate", {"prompt": "crate"})["job_id"]
        deadline = time.time() + 10
        while k1.job_status(jid)["status"] != "running" and time.time() < deadline:
            time.sleep(0.02)
        k1.jobs._load(jid).cancel.set()  # stop the old worker without touching the record
        k1.jobs._finish = lambda *a, **kw: None
        time.sleep(0.1)
        rec = json.loads((state / "jobs" / f"{jid}.json").read_text())
        rec["status"] = "running"
        rec["owner"]["heartbeat"] = 0  # the old process's lease has run out
        (state / "jobs" / f"{jid}.json").write_text(json.dumps(rec))
        # a new process: the vendor now reports completion
        k2 = MeshKernel(state, transport=StandaloneTransport(state, secrets, ReplaySender(fal_rodin_routes("req-r")[2:])), project_dir=project, poll_scale=0.01)
        k1.jobs._stop.set()
        done = k2.job_status(jid, wait_seconds=30)
        self.assertEqual(done["status"], "succeeded", done)
        self.assertIn("resumed after restart", done["notes"])


class ChatTests(unittest.TestCase):
    def test_chat_inline_and_session(self) -> None:
        routes = [{"method": "POST", "url": "https://api.example-llm.test/v1/chat/completions", "responses": [
            {"json": {"choices": [{"message": {"content": "Paris."}}], "usage": {"total_tokens": 9}}},
            {"json": {"choices": [{"message": {"content": "About 2.1 million."}}]}},
        ]}]
        k, sender = standalone_kernel(routes)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "relay", "adapter": "openai", "kind": "api_key_base_url", "base_url": "https://api.example-llm.test"})
        k.set_secret("relay", "sk-test-not-real")
        k.put_route({"id": "think", "capability": "chat", "members": [{"credential": "relay", "model": "some-model"}]})
        first = k.submit_job("chat", {"prompt": "Capital of France?", "reasoning_effort": "low"})
        self.assertEqual((first["status"], first["text"]), ("succeeded", "Paris."))
        second = k.submit_job("chat", {"prompt": "Population?"}, session_id=first["session_id"])
        self.assertEqual(second["text"], "About 2.1 million.")
        sent = json.loads(sender.calls[1].body)
        self.assertEqual([m["content"] for m in sent["messages"]], ["Capital of France?", "Paris.", "Population?"])
        self.assertEqual(json.loads(sender.calls[0].body)["reasoning_effort"], "low")

    def test_magpie_preset_static_key(self) -> None:
        routes = [
            {"method": "GET", "url": "http://127.0.0.1:3425/v1/models", "json": {"data": [{"id": "claude-x"}, {"id": "gpt-y"}]}},
            {"method": "POST", "url": "http://127.0.0.1:3425/v1/chat/completions", "json": {"choices": [{"message": {"content": "pong"}}]}},
        ]
        k, sender = standalone_kernel(routes)
        k.set_spend_guard(enabled=False)
        preset = next(p for p in k.presets() if p["id"] == "magpie")
        k.put_credential({"id": "magpie", "adapter": preset["adapter"], "kind": preset["kind"], "base_url": preset["base_url"], "extra": preset["extra"]})
        cred = next(c for c in k.list_credentials() if c["id"] == "magpie")
        self.assertEqual(cred["state"], "ok", "no secret needed for the local gateway's default key")
        self.assertEqual(k.vendor_models("magpie"), ["claude-x", "gpt-y"])
        k.put_route({"id": "gw", "capability": "chat", "members": [{"credential": "magpie", "model": "claude-x"}]})
        self.assertEqual(k.submit_job("chat", {"prompt": "ping"})["text"], "pong")
        self.assertEqual(sender.calls[-1].headers["Authorization"], "Bearer magpie")
        with self.assertRaises(Exception):
            k.put_credential({"id": "bad", "adapter": "openai", "kind": "api_key_base_url", "base_url": "https://remote.example", "extra": {"static_key": "x"}})


if __name__ == "__main__":
    unittest.main()
