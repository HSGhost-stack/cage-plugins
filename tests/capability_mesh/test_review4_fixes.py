"""Round-4 review: spend estimates refuse NaN, infinity and negative numbers; the guard fails closed."""
import math
import tempfile
import unittest
from pathlib import Path

from test_review3_fixes import MSG_ROUTE, gateway  # noqa: F401
from helpers import standalone_kernel
from mesh_kernel.errors import InvalidRequest
from mesh_kernel.gateway import _BadBody, request_estimate
from mesh_kernel.kernel import effective_cost_options
from mesh_kernel.quota import QuotaTracker
from mesh_kernel.util import cost_number

TOK = lambda m, i, o: (i + o) * 10 / 1e6  # noqa: E731


class EstimateNumbers(unittest.TestCase):
    def test_cost_number(self):
        for bad in (float("nan"), float("inf"), -1, "-1e9", "NaN", True, "x"):
            with self.assertRaises(InvalidRequest):
                cost_number(bad, "max_tokens", 1000)
        self.assertEqual(cost_number(1e12, "max_tokens", 1000), 1000)

    def test_gateway_estimate_refuses_nan_and_negative(self):
        for body in (b'{"max_tokens":NaN}', b'{"max_tokens":Infinity}', b'{"max_tokens":-1e9}', b'{"max_tokens":1e400}',
                     b'{"generationConfig":{"maxOutputTokens":-5}}'):
            with self.assertRaises(_BadBody, msg=body):
                request_estimate(TOK, "m", body)
        self.assertTrue(math.isfinite(request_estimate(TOK, "m", b'{"max_tokens":1e15}')))

    def test_contract_options_refuse_nan(self):
        for opts, params in (({"max_tokens": float("nan")}, {}), ({}, {"max_tokens": -1}), ({}, {"duration": float("inf")}),
                             ({"count": -3}, {})):
            with self.assertRaises(InvalidRequest):
                effective_cost_options(opts, params)

    def test_guard_fails_closed(self):
        k, _ = standalone_kernel([])
        k.set_spend_guard(enabled=True, per_call_usd=100, per_day_usd=1.0)
        self.assertIsNotNone(k.job_cost_guard("j", float("nan")))
        self.assertIsNotNone(k.job_cost_guard("j", -1.0))
        q = QuotaTracker(Path(tempfile.mkdtemp()))
        self.assertIsNotNone(q.guarded_reserve("j", float("nan"), 1.0, None))
        with self.assertRaises(InvalidRequest):
            q.reserve("j", float("nan"))
        # a poisoned ledger entry refuses instead of letting every comparison pass
        q._store.update(lambda d: d.setdefault("pending", {}).__setitem__("old", {"usd": float("nan"), "at": 0}))
        self.assertIsNotNone(q.guarded_reserve("j2", 0.1, 1.0, None))


class GatewayNaNPoison(unittest.TestCase):
    def test_one_nan_request_cannot_open_the_cap(self):
        import http.client
        from mesh_kernel.transport import AuthSpec

        gw, cred, sender = gateway([MSG_ROUTE] * 40)
        url, key = gw.open(cred, "https://api.anthropic.com", AuthSpec("header", "x-api-key", "{secret}"), allowed_models={"claude-x"},
                           protocol="anthropic", pricer=TOK, guard=lambda total: "over $1" if total > 1.0 else None)
        path = "/" + url.split("127.0.0.1:")[1].split("/", 1)[1] + "/v1/messages"

        def post(body):
            c = http.client.HTTPConnection("127.0.0.1", gw.port, timeout=10)
            c.request("POST", path, body=body, headers={"x-api-key": key, "Content-Type": "application/json"})
            r = c.getresponse(); r.read(); c.close()
            return r.status

        self.assertEqual(post(b'{"model":"claude-x","max_tokens":NaN}'), 400)
        self.assertEqual(post(b'{"model":"claude-x","max_tokens":-1e9}'), 400)
        # the session's reservation stayed finite, so an estimate over the cap ($2) is still refused
        self.assertEqual(post(b'{"model":"claude-x","max_tokens":200000}'), 402)
        gw.close_session(key)
        gw.close()


if __name__ == "__main__":
    unittest.main()
