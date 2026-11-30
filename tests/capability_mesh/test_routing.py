"""Routing groups: ordering per mode, failover, cool-downs, preference rules."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

import helpers  # noqa: F401  (puts the plugin on sys.path)

from mesh_kernel.credentials import Credential
from mesh_kernel.errors import AuthFailed, EgressUnavailable, InvalidRequest, QuotaExceeded, VendorError
from mesh_kernel.quota import QuotaTracker
from mesh_kernel.routing import AllRoutesFailed, RouteMember, Router, RouteStore, RoutingGroup


def group(mode="order", n=3, **kw) -> RoutingGroup:
    return RoutingGroup(id="g", capability="image.generate", mode=mode, members=[RouteMember(f"c{i}", f"m{i}") for i in range(n)], **kw)


class RoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.store = RouteStore(self.dir)
        self.quota = QuotaTracker(self.dir)
        self.resets: dict[str, float] = {}
        self.router = Router(self.store, self.quota.usage, lambda c: self.resets.get(c))

    def run_group(self, g, fail: dict[str, Exception]):
        seen = []

        def attempt(m):
            seen.append(m.credential)
            if m.credential in fail:
                raise fail[m.credential]
            return m.credential

        res, member = self.router.run(g, attempt)
        return res, seen

    def test_order_failover_on_quota_egress_error(self) -> None:
        for exc in (QuotaExceeded("q"), EgressUnavailable("node down"), VendorError("500"), AuthFailed("401")):
            self.store = RouteStore(Path(tempfile.mkdtemp()))
            self.router.routes = self.store
            res, seen = self.run_group(group(), {"c0": exc})
            self.assertEqual((res, seen), ("c1", ["c0", "c1"]), exc)

    def test_no_failover_for_bad_request(self) -> None:
        with self.assertRaises(InvalidRequest):
            self.run_group(group(), {"c0": InvalidRequest("bad prompt")})

    def test_failover_on_filter(self) -> None:
        g = group(failover_on=["quota"])
        with self.assertRaises(EgressUnavailable):
            self.run_group(g, {"c0": EgressUnavailable("x")})
        res, _ = self.run_group(group(failover_on=["quota"]), {"c0": QuotaExceeded("x")})
        self.assertEqual(res, "c1")

    def test_all_failed(self) -> None:
        with self.assertRaises(AllRoutesFailed) as cm:
            self.run_group(group(n=2), {"c0": VendorError("a"), "c1": QuotaExceeded("b")})
        self.assertEqual(len(cm.exception.detail["attempts"]), 2)

    def test_cooldown_moves_member_last(self) -> None:
        self.run_group(group(), {"c0": QuotaExceeded("q", reset_at=time.time() + 600)})
        _, seen = self.run_group(group(), {})
        self.assertEqual(seen, ["c1"], "c0 is cooling down and is tried last")
        self.assertEqual([m.credential for m in self.router.order(group())], ["c1", "c2", "c0"])

    def test_rotate(self) -> None:
        firsts = [self.router.order(group("rotate"))[0].credential for _ in range(4)]
        self.assertEqual(firsts, ["c0", "c1", "c2", "c0"])

    def test_least_used(self) -> None:
        for _ in range(3):
            self.quota.record("c0", "image.generate", 0.1)
        self.quota.record("c1", "image.generate", 0.1)
        self.assertEqual([m.credential for m in self.router.order(group("least_used"))], ["c2", "c1", "c0"])

    def test_soonest_reset(self) -> None:
        now = time.time()
        self.resets = {"c1": now + 100, "c2": now + 50}
        self.assertEqual([m.credential for m in self.router.order(group("soonest_reset"))], ["c2", "c1", "c0"])

    def test_group_validation(self) -> None:
        with self.assertRaises(InvalidRequest):
            RoutingGroup(id="g", capability="chat", mode="random", members=[RouteMember("a", "b")]).validate()
        with self.assertRaises(InvalidRequest):
            RoutingGroup(id="g", capability="chat").validate()


class QuotaTests(unittest.TestCase):
    def test_caps_and_reset(self) -> None:
        q = QuotaTracker(Path(tempfile.mkdtemp()))
        c = Credential(id="k1", adapter="fal", caps={"daily_usd": 1.0, "daily_calls": 5})
        now = time.time()
        q.record("k1", "3d.generate", 0.4, at=now - 3600)
        q.record("k1", "3d.generate", 0.4, at=now - 1800)
        q.check(c)
        q.record("k1", "3d.generate", 0.4, at=now - 60)
        with self.assertRaises(QuotaExceeded) as cm:
            q.check(c)
        # usage drops under $1 once the oldest call leaves the 24 h window
        self.assertAlmostEqual(cm.exception.reset_at, now - 3600 + 24 * 3600, delta=2)

    def test_vendor_exhaustion(self) -> None:
        q = QuotaTracker(Path(tempfile.mkdtemp()))
        c = Credential(id="k2", adapter="fal")
        q.mark_exhausted("k2", time.time() + 30, "429")
        with self.assertRaises(QuotaExceeded):
            q.check(c)


class PreferenceTests(unittest.TestCase):
    def test_preferences_and_refusal(self) -> None:
        from helpers import standalone_kernel

        k, _ = standalone_kernel([])
        for cid in ("a", "b"):
            k.put_credential({"id": cid, "adapter": "fal", "kind": "api_key"})
        k.put_route({"id": "cheap", "capability": "image.generate", "tags": ["cost"], "members": [{"credential": "a", "model": "fal-ai/flux/schnell"}]})
        k.put_route({"id": "best", "capability": "image.generate", "members": [{"credential": "b", "model": "fal-ai/flux/schnell"}, {"credential": "a", "model": "fal-ai/flux/dev"}]}, make_default=True)
        self.assertEqual(k.resolve_group("image.generate", None).id, "best")
        self.assertEqual(k.resolve_group("image.generate", "cheap").id, "cheap")
        self.assertEqual(k.resolve_group("image.generate", "cost").id, "cheap", "tagged group wins")
        speed = k.resolve_group("image.generate", "speed")
        self.assertEqual([m.model for m in speed.members], ["fal-ai/flux/schnell", "fal-ai/flux/dev"])
        q = k.resolve_group("image.generate", "quality")
        self.assertEqual([m.model for m in q.members], ["fal-ai/flux/dev", "fal-ai/flux/schnell"])
        with self.assertRaises(InvalidRequest):
            k.resolve_group("image.generate", "gpt-image-1")
        with self.assertRaises(InvalidRequest):
            k.submit_job("image.generate", {"prompt": "x"}, params={"model": "anything"})
        with self.assertRaises(Exception):
            k.submit_job("video.generate", {"prompt": "x"})  # no group for video


if __name__ == "__main__":
    unittest.main()
