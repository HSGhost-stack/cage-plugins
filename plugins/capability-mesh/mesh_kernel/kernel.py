"""
The capability kernel.

Everything the main model or the panel can do goes through ``MeshKernel``:

  capabilities() / model_detail()        what can be called, with which models
  submit_job() / job_status() / cancel_job()
  propose_adapter()                      a manifest draft for the user to approve

plus configuration used only by the panel (credentials, routing groups, spend
guard, catalog approvals) — see api.py for the dispatch table.

Rules enforced here:
  * model choice is limited to the routing groups the user configured for the
    capability; a preference naming anything else is refused;
  * the spend guard can hold a job as ``needs_confirmation`` until the user
    confirms it in the panel;
  * every vendor call goes through one Transport (secrets, egress).
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from .adapters import Adapter, CallContext, CliAgentAdapter, builtin_adapters
from .catalog import Catalog
from .clis import CliManager
from .contracts import CONTRACTS, get_contract, list_contracts
from .convert import ConverterRegistry
from .gateway import LocalGateway
from .oauth import OAuthManager
from .credentials import Credential, CredentialStore
from .errors import (
    AuthFailed,
    EgressUnavailable,
    FailoverError,
    InvalidRequest,
    MeshError,
    NotFound,
    NotSupported,
    QuotaExceeded,
)
from .jobs import JobStore
from .quota import QuotaTracker
from .routing import PREFERENCES, RouteMember, Router, RouteStore, RoutingGroup
from .schema import SchemaCache
from .transport import Transport, select_transport
from .util import JsonStore, iso, new_id

PLUGIN_NAME = "capability-mesh"
VERSION = "0.2.4"
FAST_CAPABILITIES = ("chat", "vision")
FAST_WAIT_SECONDS = 20.0

DEFAULT_SETTINGS = {
    "spend_guard": {"enabled": True, "per_call_usd": 1.0, "per_day_usd": 10.0, "timezone": None},
}
#: capabilities whose price cannot be bounded from tokens: unknown price → hold when the guard is on
MEDIA_CAPABILITIES = ("image.generate", "image.edit", "video.generate", "3d.generate", "audio.music", "audio.speech")
TEXT_CAPABILITIES = ("chat", "vision", "code", "audio.transcribe")


def host_covered(host: str, ceiling: list[str]) -> bool:
    """Whether a host or host pattern lies inside the manifest's host ceiling, with the
    platform's rules: ports must match (default 443); ``*.x`` covers one-label names under
    x; ``**.x`` covers any depth and also ``*.y.x`` / ``**.y.x`` patterns; nothing covers a
    pattern broader than itself."""
    from .transport.standalone import split_hostport, wildcard_match

    hh, hp = split_hostport(host)
    for pat in ceiling:
        ph, pp = split_hostport(str(pat))
        if hp != pp:
            continue
        if hh == ph:
            return True
        if hh.startswith("**."):
            if ph.startswith("**.") and hh.endswith("." + ph[3:]):
                return True
            continue
        if hh.startswith("*."):
            if ph.startswith("**.") and hh[2:].endswith("." + ph[3:]) or ph.startswith("**.") and hh[2:] == ph[3:]:
                return True
            continue
        if wildcard_match(hh, ph):
            return True
    return False


COST_OUT_TOKENS = ("max_tokens", "max_completion_tokens", "max_output_tokens", "maxoutputtokens")
COST_SECONDS = ("duration", "duration_seconds", "seconds", "seconds_total", "length")


def effective_cost_options(options: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    """The values that drive cost after pass-through: the highest of the contract option and
    any vendor param that sets the same thing, so a param cannot slip under the estimate."""
    from .util import MAX_COUNT, MAX_OUT_TOKENS, MAX_SECONDS, cost_number, norm_key

    eff = dict(options)
    p = {norm_key(k): v for k, v in (params or {}).items()}
    limits = {"max_tokens": MAX_OUT_TOKENS, "count": MAX_COUNT, "num_frames": MAX_SECONDS * 120, "fps": 1000.0,
              "frames_per_second": 1000.0, **{k: MAX_OUT_TOKENS for k in COST_OUT_TOKENS}, **{k: MAX_SECONDS for k in COST_SECONDS}}

    def num(v: Any, name: str = "") -> float | None:
        # NaN, infinity and negative values are refused (they would poison the guard's sums)
        if v is None:
            return None
        return cost_number(v, name or "value", limits.get(name, MAX_OUT_TOKENS))

    if eff.get("count") is not None:
        eff["count"] = int(num(eff["count"], "count") or 0)

    outs = [num(eff.get("max_tokens"), "max_tokens")] + [num(p.get(k), k) for k in COST_OUT_TOKENS]
    outs = [x for x in outs if x is not None]
    if outs:
        eff["max_tokens"] = max(outs)
    secs = [num(eff.get("duration_seconds"), "duration_seconds")] + [num(p.get(k), k) for k in COST_SECONDS]
    frames = num(p.get("num_frames"), "num_frames")
    fps = num(p.get("fps"), "fps") or num(p.get("frames_per_second"), "frames_per_second") or 24.0
    if frames:
        secs.append(frames / max(fps, 1.0))
    secs = [x for x in secs if x is not None]
    if secs:
        eff["duration_seconds"] = max(secs)
    return eff


def safe_callback_path(path: str) -> bool:
    """A callback path that means the same to every parser: no dot segments, no doubled or
    encoded separators, no backslashes."""
    low = (path or "").lower()
    return (bool(path) and path.startswith("/") and "//" not in path and "\\" not in path and "%2f" not in low
            and "%5c" not in low and "%2e" not in low and not any(seg in (".", "..") for seg in path.split("/")))


def load_manifest_platform(plugin_root: Path) -> dict[str, Any]:
    try:
        return (json.loads((plugin_root / "plugin.json").read_text(encoding="utf-8")).get("contributes") or {}).get("platform") or {}
    except (OSError, ValueError):
        return {}


class RouteUnsuitable(FailoverError):
    """This member cannot serve the call (disabled, wrong capability, unapproved host)."""

    code = "route_unsuitable"
    cooldown = 0.0


class SessionStore:
    """Conversation memory for chat/code jobs, so session_id can continue them."""

    def __init__(self, state_dir: Path) -> None:
        self._store = JsonStore(Path(state_dir) / "sessions.json", {"sessions": {}})

    def get(self, sid: str) -> dict[str, Any]:
        s = (self._store.load().get("sessions") or {}).get(sid)
        if not s:
            raise NotFound(f"session {sid!r} not found")
        return s

    def create(self, capability: str) -> str:
        sid = new_id("s")
        self._store.update(lambda d: d.setdefault("sessions", {}).__setitem__(sid, {"capability": capability, "history": [], "vendor": {}, "created_at": iso()}))
        return sid

    def append(self, sid: str, messages: list[dict[str, Any]], vendor: dict[str, str] | None = None) -> None:
        def _upd(d: dict[str, Any]) -> None:
            s = d.setdefault("sessions", {}).setdefault(sid, {"history": [], "vendor": {}})
            s["history"] = (s.get("history") or []) + messages
            s["history"] = s["history"][-200:]
            if vendor:
                s.setdefault("vendor", {}).update(vendor)
            s["updated_at"] = iso()

        self._store.update(_upd)


class MeshKernel:
    def __init__(
        self,
        state_dir: Path,
        *,
        transport: Transport | None = None,
        catalog_dir: Path | None = None,
        project_dir: str | Path | None = None,
        poll_scale: float = 1.0,
        resume: bool = True,
        real_home: Path | None = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.project_dir = Path(project_dir).resolve() if project_dir else None
        self.transport = transport or select_transport(self.state_dir)
        self.credentials = CredentialStore(self.state_dir / "credentials.json")
        self.schemas = SchemaCache(self.state_dir, self.transport)
        self.catalog = Catalog(self.state_dir, catalog_dir or Path(__file__).resolve().parent.parent / "catalog", self.transport)
        self.quota = QuotaTracker(self.state_dir)
        self.routes = RouteStore(self.state_dir)
        self.router = Router(self.routes, self.quota.usage, self._reset_of)
        from .accounts import Accounts

        self.accounts = Accounts(self)
        self.converters = ConverterRegistry(self.state_dir)
        self.sessions = SessionStore(self.state_dir)
        self.settings_store = JsonStore(self.state_dir / "settings.json", DEFAULT_SETTINGS)
        self._builtin = builtin_adapters()
        self.clis = CliManager(self.state_dir, self.catalog.clis, self.transport, real_home=real_home)
        self.gateway = LocalGateway(self.transport)
        self.oauth = OAuthManager(self.state_dir, self.catalog.oauth, self.transport)
        if self.transport.name == "standalone":
            self.transport.oauth = self.oauth  # type: ignore[attr-defined]
        for a in self._builtin.values():
            if isinstance(a, CliAgentAdapter):
                a.clis, a.gateway, a.kernel = self.clis, self.gateway, self
        self._signins: dict[str, dict[str, Any]] = {}
        platform_decl = load_manifest_platform(Path(__file__).resolve().parent.parent)
        #: hosts the manifest declares for secrets (the platform's ceiling without extra_hosts)
        self.host_ceiling: list[str] = list((platform_decl.get("secrets") or {}).get("hosts") or [])
        #: OAuth recipes that ship in the manifest (by id); anything else goes inline
        self.manifest_recipes: dict[str, dict[str, Any]] = {r["id"]: r for r in platform_decl.get("oauth") or [] if isinstance(r, dict) and r.get("id")}
        self.jobs = JobStore(self, self.state_dir, poll_scale=poll_scale)
        self._lock = threading.RLock()
        for c in self.credentials.list():  # fill host lists of credentials saved before they existed
            if not c.hosts:
                try:
                    hs = self.hosts_for(c)
                except MeshError:
                    hs = []
                if hs:
                    c.hosts = hs
                    self.credentials.put(c)
        if resume:
            from .adapters.cli import reap_orphans

            reap_orphans(self.state_dir)
            self.jobs.resume_incomplete()

    # ------------------------------------------------------------------
    # adapters
    # ------------------------------------------------------------------
    def adapter(self, adapter_id: str) -> Adapter:
        a = self._builtin.get(adapter_id) or self.catalog.manifests.get(adapter_id)
        if a is None:
            raise NotFound(f"adapter {adapter_id!r} is not known (built-in or catalog)")
        return a

    def adapters(self) -> list[dict[str, Any]]:
        return [a.describe() for a in list(self._builtin.values()) + list(self.catalog.manifests.values())]

    def _reset_of(self, cred_id: str) -> float | None:
        c = self.credentials.find(cred_id)
        return self.quota.reset_hint(c) if c else None

    # ------------------------------------------------------------------
    # settings / spend guard
    # ------------------------------------------------------------------
    def settings(self) -> dict[str, Any]:
        s = self.settings_store.load()
        for k, v in DEFAULT_SETTINGS.items():
            s.setdefault(k, dict(v))
        return s

    def set_spend_guard(self, enabled: bool | None = None, per_call_usd: float | None = None, per_day_usd: float | None = None,
                        timezone: str | None = None) -> dict[str, Any]:
        def _upd(d: dict[str, Any]) -> dict[str, Any]:
            g = d.setdefault("spend_guard", dict(DEFAULT_SETTINGS["spend_guard"]))
            if enabled is not None:
                g["enabled"] = bool(enabled)
            if timezone is not None:
                from zoneinfo import ZoneInfo

                try:
                    ZoneInfo(timezone)
                except Exception:
                    raise InvalidRequest(f"unknown timezone {timezone!r}") from None
                g["timezone"] = timezone
            for key, val in (("per_call_usd", per_call_usd), ("per_day_usd", per_day_usd)):
                if val is not None:
                    if float(val) < 0:
                        raise InvalidRequest(f"{key} must be >= 0")
                    g[key] = float(val)
            return dict(g)

        return self.settings_store.update(_upd)

    def token_price(self, adapter_id: str, model: str) -> tuple[float, float] | None:
        """USD per 1M (input, output) tokens: catalog hint, else models.dev (the credential's
        own provider first). A price that is not a finite amount, not negative, is ignored."""
        from .util import finite_usd

        for m in self.catalog.models:
            if m.get("adapter") == adapter_id and m.get("model") == model and m.get("price_in_mtok") is not None:
                pin, pout = m["price_in_mtok"], m.get("price_out_mtok") or m["price_in_mtok"]
                if finite_usd(pin) and finite_usd(pout):
                    return float(pin), float(pout)
        cost = self._models_dev_cost(adapter_id, model)
        if cost is None:
            return None
        return float(cost["input"]), float(cost["output"] if finite_usd(cost.get("output")) and cost.get("output") else cost["input"])

    def _models_dev_cost(self, adapter_id: str, model: str) -> dict[str, Any] | None:
        """models.dev's cost entry for a model: from the credential's own provider, else the
        first other provider listing it; only entries with a valid input price."""
        from .util import finite_usd

        info = self._models_dev_info(adapter_id, model, need=lambda i: isinstance(i.get("cost"), dict) and finite_usd(i["cost"].get("input")))
        return info["cost"] if info else None

    def _models_dev_info(self, adapter_id: str, model: str, need: Any) -> dict[str, Any] | None:
        try:
            doc = self.schemas.models_dev()
        except MeshError:
            return None
        if not isinstance(doc, dict):
            return None
        provider = {"openai": "openai", "anthropic": "anthropic", "claude_cli": "anthropic", "codex_cli": "openai", "gemini_cli": "google",
                    "gemini": "google"}.get(adapter_id)
        providers = [provider] if provider in doc else []
        providers += [p for p in doc if p not in providers]
        for p in providers:
            info = ((doc.get(p) or {}).get("models") or {}).get(model)
            if isinstance(info, dict) and need(info):
                return info
        return None

    def cache_price(self, adapter_id: str, model: str, price_in: float) -> tuple[float, float]:
        """USD per 1M (cache read, cache write) tokens from models.dev (the same provider entry
        as the input price); without valid data, the input price and 1.25 times it (never
        cheaper than the vendor bills)."""
        from .util import finite_usd

        cost = self._models_dev_cost(adapter_id, model) or {}
        r, w = cost.get("cache_read"), cost.get("cache_write")
        return (float(r) if finite_usd(r) else price_in, float(w) if finite_usd(w) else price_in * 1.25)

    def token_cost(self, adapter_id: str, model: str, tokens_in: float, tokens_out: float,
                   cache_read: float = 0, cache_write: float = 0) -> float | None:
        price = self.token_price(adapter_id, model)
        if price is None:
            return None
        cost = tokens_in * price[0] + tokens_out * price[1]
        if cache_read or cache_write:
            r, w = self.cache_price(adapter_id, model, price[0])
            cost += cache_read * r + cache_write * w
        return cost / 1e6

    def member_estimate(self, capability: str, member: RouteMember, request: dict[str, Any] | None) -> float | None:
        """Best estimate of one member's cost for this request (None = unknown)."""
        c = self.credentials.find(member.credential)
        if c is None:
            return None
        if c.kind in ("subscription", "local") and not (c.extra or {}).get("upstream"):
            return 0.0  # paid by a subscription or free: no money per call
        aid = member.adapter or c.adapter
        hint = self.catalog.model_hints(aid, member.model, capability)
        opts = effective_cost_options((request or {}).get("options") or {}, (request or {}).get("params") or {})
        p = (member.params or {}).get("_price_usd", hint.get("price_usd"))
        if p is not None:
            from .util import cost_number

            p = cost_number(p, "the member's price (_price_usd)", 1e6)  # NaN, negative or absurd: refused
            unit = hint.get("price_unit") or "call"
            if unit == "image":
                return float(p) * max(1, int(opts.get("count") or 1))
            if unit == "second":
                return float(p) * max(1.0, float(opts.get("duration_seconds") or hint.get("default_seconds") or 5))
            return float(p) * (max(1, int(opts.get("count") or 1)) if capability in ("image.generate", "image.edit") else 1)
        if capability in TEXT_CAPABILITIES:
            up_aid, up_model = aid, member.model
            if (c.extra or {}).get("upstream"):
                up = self.credentials.find(str(c.extra["upstream"]))
                up_aid = up.adapter if up else aid
            size = len(json.dumps((request or {}).get("inputs") or {}, ensure_ascii=False))
            out = float(opts.get("max_tokens") or (16000 if capability == "code" else 4096))
            return self.token_cost(up_aid, up_model, size / 3.0, out)
        return None

    def _estimate(self, capability: str, group: RoutingGroup, request: dict[str, Any] | None = None) -> tuple[float | None, bool]:
        """(highest known member estimate, whether any member's price is unknown)."""
        from .util import finite_usd

        known, unknown = [], False
        for m in group.members:
            e = self.member_estimate(capability, m, request)
            if e is None:
                unknown = True
            elif not finite_usd(e):  # max() would hide a NaN; never compare what is not a number
                raise InvalidRequest(f"the cost estimate for member {m.credential}/{m.model} is not a finite amount")
            else:
                known.append(float(e))
        return (max(known) if known else None), unknown

    def _guard(self, capability: str, group: RoutingGroup, request: dict[str, Any] | None = None) -> tuple[str | None, float | None]:
        """Checks that need no shared state: unknown media price, per-call limit.
        The daily limit is checked atomically with the reservation (``hold_or_reserve``)."""
        g = self.settings()["spend_guard"]
        est, unknown = self._estimate(capability, group, request)
        if not g.get("enabled"):
            return None, est
        if unknown and capability in MEDIA_CAPABILITIES:
            return "price unknown (价格未知): a model in this group has no price, so the job waits for your confirmation", est
        if est is not None and est > float(g.get("per_call_usd") or 0):
            return f"estimated ${est:.2f} for this job is above the per-call limit ${float(g['per_call_usd']):.2f}", est
        return None, est

    def job_cost_guard(self, job_id: str, total: float) -> str | None:
        """Per-request spend check for gateway traffic of a running job. ``total`` is what the
        job has settled plus what is reserved for requests in flight (this one included).
        The job's reservation grows to ``total`` through the cross-process day check, so
        other jobs and processes see it; nothing is reserved when the check refuses."""
        from .util import finite_usd

        g = self.settings()["spend_guard"]
        if not finite_usd(total):
            return "the spend estimate is not a finite amount; refused"
        cur = self.quota.reserved(job_id)
        if not g.get("enabled"):
            if total > cur:
                self.quota.reserve(job_id, total)
            return None
        if total > float(g.get("per_call_usd") or 0):
            return f"this job would reach ${total:.2f} (spent plus requests in flight), above the per-call limit ${float(g['per_call_usd']):.2f}"
        if total > cur:
            reason = self.quota.guarded_reserve(job_id, total, float(g.get("per_day_usd") or 0), g.get("timezone"))
            if reason:
                return reason
        return None

    def hold_or_reserve(self, job_id: str, capability: str, group: RoutingGroup, request: dict[str, Any]) -> tuple[str | None, float | None]:
        """Spend guard for one job: a hold reason, or None after its estimate was reserved
        (cross-process, under the usage file's lock)."""
        from .util import finite_usd

        hold, est = self._guard(capability, group, request)
        if hold:
            return hold, est
        if est is not None and not finite_usd(est):
            return "the spend estimate is not a finite amount; refused", None
        g = self.settings()["spend_guard"]
        if g.get("enabled"):
            return self.quota.guarded_reserve(job_id, est or 0.0, float(g.get("per_day_usd") or 0), g.get("timezone")), est
        self.quota.reserve(job_id, est or 0.0)
        return None, est

    # ------------------------------------------------------------------
    # routing
    # ------------------------------------------------------------------
    def groups_for(self, capability: str) -> list[RoutingGroup]:
        return [g for g in self.routes.list() if g.capability == capability]

    def resolve_group(self, capability: str, preference: str | None) -> RoutingGroup:
        groups = self.groups_for(capability)
        if not groups:
            raise NotSupported(f"no routing group is set up for {capability}; add one in the Mesh panel")
        pref = (preference or "").strip()
        names = [g.id for g in groups]
        if not pref:
            return self.routes.default_for(capability) or groups[0]
        for g in groups:
            if pref in (g.id, g.title):
                return g
        if pref in PREFERENCES:
            tagged = [g for g in groups if pref in g.tags]
            if tagged:
                return tagged[0]
            base = self.routes.default_for(capability) or groups[0]
            return self._reorder(capability, base, pref)
        raise InvalidRequest(
            f"preference {pref!r} is not one of your routing groups for {capability} ({names}) "
            f"nor one of {list(PREFERENCES)}; models outside your groups cannot be used"
        )

    def _reorder(self, capability: str, group: RoutingGroup, pref: str) -> RoutingGroup:
        def key(m: RouteMember) -> tuple[int, float]:
            c = self.credentials.find(m.credential)
            hint = self.catalog.model_hints((m.adapter or (c.adapter if c else "")), m.model, capability)
            v = {"cost": hint.get("price_usd"), "quality": hint.get("quality_rank"), "speed": hint.get("speed_rank")}[pref]
            return (0, float(v)) if isinstance(v, (int, float)) else (1, 0.0)

        g = RoutingGroup.from_dict(group.to_dict())
        g.members.sort(key=key)
        g.mode = "order"
        return g

    # ------------------------------------------------------------------
    # model-facing API
    # ------------------------------------------------------------------
    def capabilities(self, with_params: bool = True) -> dict[str, Any]:
        out = []
        defaults = self.routes.defaults()
        for c in list_contracts():
            groups = []
            for g in self.groups_for(c["name"]):
                models = []
                for m in g.members:
                    cred = self.credentials.find(m.credential)
                    if cred is None:
                        continue
                    aid = m.adapter or cred.adapter
                    hint = self.catalog.model_hints(aid, m.model, c["name"])
                    entry: dict[str, Any] = {"model": m.model, "vendor": aid, "credential": cred.id, "available": True}
                    if hint.get("price_usd") is not None:
                        entry["price_usd"] = hint["price_usd"]
                    blocked, why = self.quota.blocked_until(cred)
                    if blocked:
                        entry.update(available=False, reason=why, until=iso(blocked))
                    elif not cred.enabled:
                        entry.update(available=False, reason="disabled")
                    if with_params:
                        try:
                            d = self.adapter(aid).describe_model(m.model, cred, self.schemas)
                            if d.get("params"):
                                entry["params"] = sorted(d["params"])
                        except MeshError:
                            pass
                    models.append(entry)
                groups.append({"group": g.id, "title": g.title, "mode": g.mode, "tags": g.tags, "default": defaults.get(c["name"]) == g.id, "models": models})
            item = {k: c[k] for k in ("name", "title", "description", "mode")}
            item["inputs"] = {k: v.get("type") for k, v in c["inputs"]["properties"].items()}
            item["options"] = {k: ({"type": v.get("type"), "enum": v["enum"]} if v.get("enum") else v.get("type")) for k, v in c["options"]["properties"].items()}
            item["required"] = c["inputs"]["required"]
            if c["one_of"]:
                item["one_of"] = c["one_of"]
            item["groups"] = groups
            out.append(item)
        g = self.settings()["spend_guard"]
        return {
            "capabilities": out,
            "preferences": list(PREFERENCES) + ["<routing group name>"],
            "spend_guard": {**g, "timezone": g.get("timezone") or "Asia/Shanghai", "spent_today_usd": round(self.quota.spend_today(g.get("timezone")), 4),
                            "running_jobs_usd": round(self.quota.pending(), 4)},
            "conversions": self.converters.targets(),
        }

    def _member_in_groups(self, model: str, capability: str | None) -> tuple[RouteMember, Credential, str]:
        caps = [capability] if capability else list(CONTRACTS)
        for cap in caps:
            for g in self.groups_for(cap):
                for m in g.members:
                    if m.model == model:
                        c = self.credentials.find(m.credential)
                        if c:
                            return m, c, cap
        raise InvalidRequest(f"model {model!r} is not in any of your routing groups; only those models can be used")

    def model_detail(self, model: str, capability: str | None = None) -> dict[str, Any]:
        member, cred, cap = self._member_in_groups(model, capability)
        aid = member.adapter or cred.adapter
        a = self.adapter(aid)
        detail = a.describe_model(model, cred, self.schemas)
        if aid == "fal":
            try:
                detail = self.schemas.fal(model).to_dict(brief=False)
            except MeshError as exc:
                detail = {"model": model, "schema": "unavailable", "error": str(exc)}
        hint = self.catalog.model_hints(aid, model, cap)
        return {"capability": cap, "vendor": aid, "model": model, "schema": detail, "catalog": {k: v for k, v in hint.items() if k not in ("adapter", "model")}}

    def submit_job(
        self,
        capability: str,
        inputs: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        preference: str | None = None,
        output_dir: str | None = None,
        session_id: str | None = None,
        project_dir: str | None = None,
        wait_seconds: float | None = None,
    ) -> dict[str, Any]:
        contract = get_contract(capability)
        raw_in = dict(inputs or {})
        raw_params = dict(params or {})
        options = {k: raw_in.pop(k) for k in list(raw_in) if k in contract.options}
        options.update({k: raw_params.pop(k) for k in list(raw_params) if k in contract.options})
        if output_dir:
            options["out_dir"] = output_dir
        if session_id:
            self.sessions.get(session_id)  # must exist
        ins, opts, extra, notes = contract.normalize(raw_in, options, raw_params)
        group = self.resolve_group(capability, preference)
        self._check_reserved(extra, group)
        if capability == "code" and opts.get("sandbox") == "workspace-write" and not group.allow_write:
            raise InvalidRequest("this routing group does not allow code agents to write; enable it for the group in the panel")
        jid = new_id("j")
        hold, estimate = self.hold_or_reserve(jid, capability, group, {"inputs": ins, "options": opts, "params": extra})
        if capability in ("chat", "code") and not session_id:
            session_id = self.sessions.create(capability)
        pdir = project_dir or (str(self.project_dir) if self.project_dir else "")
        request = {
            "inputs": ins,
            "options": opts,
            "params": extra,
            "preference": preference or "",
            "session_id": session_id or "",
            "project_dir": pdir,
            "estimate_usd": estimate,
            "notes": notes,
        }
        job = self.jobs.create(capability, request, group, hold=hold, jid=jid)
        if hold:
            return self.jobs.get(job.id)
        wait = FAST_WAIT_SECONDS if wait_seconds is None and capability in FAST_CAPABILITIES else float(wait_seconds or 0)
        if wait > 0:
            return self.jobs.wait(job.id, wait)
        return self.jobs.get(job.id)

    def _check_reserved(self, extra: dict[str, Any], group: RoutingGroup) -> None:
        """Refuse pass-through keys any member's adapter owns (model, stream, count, auth, flags ...)."""
        from .adapters.base import reserved_violations

        bad = set(reserved_violations(extra.keys()))
        for m in group.members:
            c = self.credentials.find(m.credential)
            if c is None:
                continue
            try:
                bad |= set(reserved_violations(extra.keys(), self.adapter(m.adapter or c.adapter)))
            except NotFound:
                continue
        if bad:
            raise InvalidRequest(
                f"{sorted(bad)} cannot be set by a call: models come from your routing groups, and vendor fields that "
                "set the model, cost, endpoint, auth or agent flags are chosen by Mesh"
            )

    def job_status(self, job_id: str, wait_seconds: float = 0, detail: bool = False) -> dict[str, Any]:
        if wait_seconds and wait_seconds > 0:
            return self.jobs.wait(job_id, wait_seconds, detail)
        return self.jobs.get(job_id, detail)

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        return self.jobs.cancel(job_id)

    def propose_adapter(self, manifest: dict[str, Any], note: str = "") -> dict[str, Any]:
        res = self.catalog.propose(manifest, note)
        res["message"] = "Saved as a draft. It has no effect until the user approves it in the Mesh panel."
        return res

    # ------------------------------------------------------------------
    # hooks used by the job runner
    # ------------------------------------------------------------------
    def _context_for_job(self, rec: dict[str, Any], member: RouteMember, cancel: threading.Event, preflight: bool = False) -> CallContext:
        cap = rec["capability"]
        cred = self.credentials.find(member.credential)
        if cred is None:
            raise RouteUnsuitable(f"credential {member.credential!r} no longer exists")
        adapter = self.adapter(member.adapter or cred.adapter)
        req = rec["request"]
        hints = self.catalog.model_hints(adapter.id, member.model, cap)
        params = dict(hints.get("defaults") or {})
        params.update({k: v for k, v in (member.params or {}).items() if not k.startswith("_")})
        params.update(req.get("params") or {})
        inputs = dict(req.get("inputs") or {})
        notes: list[str] = []
        sid = req.get("session_id") or ""
        if sid:
            try:
                sess = self.sessions.get(sid)
            except NotFound:
                sess = {"history": [], "vendor": {}}
            if adapter.tier == "code":
                vendor_sid = (sess.get("vendor") or {}).get(adapter.id)
                if vendor_sid:
                    inputs["session"] = vendor_sid
                elif sess.get("history"):
                    notes.append(f"{adapter.id} has not seen this session before; it starts without the earlier turns")
            elif cap == "chat" and sess.get("history"):
                new = list(inputs.get("messages") or [])
                if inputs.get("prompt") and not new:
                    new = [{"role": "user", "content": inputs.pop("prompt")}]
                inputs["messages"] = list(sess["history"]) + new
        ctx = CallContext(
            capability=cap,
            contract=get_contract(cap),
            inputs=inputs,
            options=dict(req.get("options") or {}),
            params=params,
            model=member.model,
            credential=cred,
            transport=self.transport,
            schemas=self.schemas,
            project_dir=Path(req["project_dir"]) if req.get("project_dir") else None,
            cancel=cancel,
            notes=notes,
            route_hints=hints,
            job_id=str(rec.get("id") or ""),
            aux_models=list(member.aux_models or []),
            group=dict(rec.get("group") or {}),
        )
        if preflight:
            from .adapters.base import reserved_violations

            bad = reserved_violations((req.get("params") or {}).keys(), adapter)
            if bad:
                raise InvalidRequest(f"{bad} cannot be set by a call for {adapter.id}")
            if ctx.options.get("sandbox") == "workspace-write" and not (rec.get("group") or {}).get("allow_write"):
                raise InvalidRequest("this routing group does not allow code agents to write; enable it for the group in the panel")
            if not cred.enabled:
                raise RouteUnsuitable(f"credential {cred.id!r} is disabled")
            if cred.models and member.model not in cred.models:
                raise RouteUnsuitable(f"credential {cred.id!r} does not serve {member.model!r}")
            sup = adapter.supports(cap, member.model, ctx.options, cred, self.schemas)
            if not sup.get("ok"):
                raise RouteUnsuitable(f"{adapter.id}:{member.model} cannot serve {cap}: {sup.get('reason')}")
            self.quota.check(cred)
            eg = self.transport.egress_status(cred)
            if not eg.available:
                raise EgressUnavailable(f"egress for {cred.id!r} is unavailable: {eg.detail}", credential=cred.id)
        return ctx

    def _note_failure(self, cred: Credential, exc: MeshError) -> None:
        if isinstance(exc, QuotaExceeded):
            self.quota.mark_exhausted(cred.id, exc.reset_at, str(exc))
        elif isinstance(exc, AuthFailed):
            self.accounts.remember(cred.id, {"ok": False, "state": "key_invalid", "message": str(exc)})

    def _after_complete(self, rec: dict[str, Any], adapter: Adapter, res: Any) -> str:
        sid = rec["request"].get("session_id") or ""
        if not sid:
            return ""
        ins = rec["request"].get("inputs") or {}
        turn: list[dict[str, Any]] = []
        if rec["capability"] == "chat":
            turn = list(ins.get("messages") or [])
            if ins.get("prompt") and not turn:
                turn = [{"role": "user", "content": ins["prompt"]}]
        elif ins.get("task"):
            turn = [{"role": "user", "content": ins["task"]}]
        if res.text:
            turn.append({"role": "assistant", "content": res.text})
        self.sessions.append(sid, turn, {adapter.id: res.session} if res.session else None)
        return sid

    # ------------------------------------------------------------------
    # configuration (panel only)
    # ------------------------------------------------------------------
    def put_credential(self, data: dict[str, Any]) -> dict[str, Any]:
        existing = self.credentials.find(str(data.get("id") or ""))
        merged = existing.public() if existing else {}
        merged.update({k: v for k, v in data.items() if k not in ("secret", "secret_set", "secret_ref")})
        if (merged.get("extra") or {}).get("console_url"):
            from .util import console_url_ok

            merged["extra"]["console_url"] = console_url_ok(merged["extra"]["console_url"])
        if existing:
            merged["secret_ref"] = existing.secret_ref
            merged["secret_set"] = existing.secret_set
            if (existing.egress or {}).get("mode") == "proxy" and "egress" not in data:
                merged["egress"] = existing.egress  # keep the unmasked proxy url
        cred = Credential.from_dict(merged)
        a = self.adapter(cred.adapter)
        if cred.kind == "subscription" and isinstance(a, CliAgentAdapter):
            spec = self.clis.spec(a.cli_name)
            if not cred.mode:
                cred.mode = spec.get("default_mode") or "official_client"
            if cred.mode not in (spec.get("modes") or []) + ["release"]:
                raise InvalidRequest(f"{spec.get('title')} supports {spec.get('modes')} modes")
            if self.clis.shares_login(cred) and cred.mode != "official_client":
                raise InvalidRequest("an account using the tool's own sign-in runs the official client")
            if cred.mode == "release" and not (cred.cli or {}).get("env") and not (cred.cli or {}).get("file"):
                raise InvalidRequest("release mode needs cli.env or cli.file (where the token goes)")
        cred.hosts = self.hosts_for(cred, a)
        self.credentials.put(cred)
        sync = self.transport.sync_credential(cred)
        return {"credential": cred.public(), "egress": sync}

    def hosts_for(self, cred: Credential, adapter: Adapter | None = None) -> list[str]:
        """Where this credential's secret may go: its adapter's hosts, plus a sign-in recipe's API hosts."""
        a = adapter or self.adapter(cred.adapter)
        hosts = [h for h in a.hosts(cred) if h]
        if cred.kind == "subscription" and isinstance(a, CliAgentAdapter):
            recipe = self.oauth_recipe_for(a.cli_name) or {}
            hosts += list(recipe.get("api_hosts") or [])
        return sorted(set(hosts))

    # ---- the platform's host ceiling ----
    def platform_extra_hosts(self) -> bool:
        has = getattr(self.transport, "has", None)
        return bool(has and has("extra_hosts"))

    def host_plan(self, hosts: list[str]) -> dict[str, Any]:
        """Which hosts lie outside the manifest ceiling, and whether the platform can still take them
        (user-approved in the host's window when it offers extra_hosts)."""
        if self.transport.name != "platform":
            return {"outside": [], "extra_hosts": False, "allowed": True}
        outside = [h for h in hosts if not host_covered(h, self.host_ceiling)]
        extra = self.platform_extra_hosts() if outside else False
        return {"outside": outside, "extra_hosts": extra, "allowed": not outside or extra}

    @staticmethod
    def _ceiling_refusal(outside: list[str]) -> NotSupported:
        return NotSupported(
            f"hosts {outside} are outside the hosts this plugin version declares, and the host app cannot approve extra hosts "
            "(no extra_hosts). Use this vendor in standalone mode, or update the host app or the plugin."
        )

    def console_url_for(self, cred: Credential) -> str:
        """Where the user manages (rotates, revokes) this credential's key at the vendor:
        the credential's own setting, else the vendor preset's, else the sign-in recipe's."""
        from .util import console_url_ok

        cands = [(cred.extra or {}).get("console_url")]
        a = self._builtin.get(cred.adapter)
        if cred.kind == "subscription" and isinstance(a, CliAgentAdapter):
            cands.append((self.oauth_recipe_for(a.cli_name) or {}).get("console_url"))
        cands += [p.get("console_url") for p in self.catalog.presets if p.get("adapter") == cred.adapter and p.get("kind") == cred.kind]
        cands += [p.get("console_url") for p in self.catalog.presets if p.get("adapter") == cred.adapter]
        for c in cands:
            if c:
                try:
                    return console_url_ok(c)
                except MeshError:
                    continue
        return ""

    def set_secret(self, cred_id: str, value: str) -> dict[str, Any]:
        cred = self.credentials.get(cred_id)
        res = self.transport.secret_put(cred, value)
        if res.get("ok"):
            self.credentials.mark_secret(cred_id, True)
        return res

    def request_secret(self, cred_id: str, hint: str = "") -> dict[str, Any]:
        cred = self.credentials.get(cred_id)
        a = self.adapter(cred.adapter)
        hosts = cred.hosts or a.hosts(cred)
        plan = self.host_plan(hosts)
        if not plan["allowed"]:
            raise self._ceiling_refusal(plan["outside"])
        res = self.transport.secret_request(cred, a.auth(cred), hosts, hint, console_url=self.console_url_for(cred))
        if res.get("ok") and res.get("handle"):
            self.credentials.mark_secret(cred_id, True)
        return res

    def secret_hosts(self, cred_id: str) -> dict[str, Any]:
        """What the panel passes to the host's add-secret dialog."""
        from .transport.platform import auth_to_inject

        cred = self.credentials.get(cred_id)
        a = self.adapter(cred.adapter)
        hosts = cred.hosts or a.hosts(cred)
        plan = self.host_plan(hosts)
        return {"id": cred.id, "label": cred.label or cred.id, "hosts": hosts, "inject": auth_to_inject(a.auth(cred)),
                "outside_ceiling": plan["outside"], "extra_hosts": plan["extra_hosts"], "allowed": plan["allowed"]}

    def delete_credential(self, cred_id: str) -> dict[str, Any]:
        """Forget a credential: the platform's record or the local secret, and its own HOME
        (where an official client kept its login). Returns where to revoke it at the vendor."""
        import shutil

        cred = self.credentials.get(cred_id)
        console = self.console_url_for(cred)
        try:
            self.transport.forget_credential(cred)
        except MeshError:
            pass
        home = self.clis.home_of(cred)
        if not self.clis.shares_login(cred) and home.is_dir() and home.resolve().is_relative_to(self.clis.homes_root.resolve()):
            shutil.rmtree(home, ignore_errors=True)
        self.credentials.delete(cred_id)
        return {"ok": True, "console_url": console,
                # a shared sign-in stays the tool's own: nothing of Mesh's to revoke
                "revoke_reminder": cred.kind == "subscription" and cred.mode in ("release", "official_client") and not self.clis.shares_login(cred)}

    def list_credentials(self, with_secret_status: bool = True) -> list[dict[str, Any]]:
        out = []
        for c in self.credentials.list():
            d = c.public()
            if with_secret_status and c.needs_secret:
                try:
                    st = self.transport.secret_status(c)
                    d["secret"] = st
                    d["secret_set"] = bool(st.get("set"))
                except MeshError as exc:
                    d["secret"] = {"error": str(exc)}
            d["usage"] = self.quota.usage(c.id)
            d["token_visible"] = c.token_visible
            d["console_url"] = self.console_url_for(c)
            # standalone: the platform cannot remind the user, so the panel does when this is deleted or replaced
            d["revoke_reminder"] = self.transport.name == "standalone" and c.kind == "subscription" and c.mode in ("release", "official_client") \
                and not self.clis.shares_login(c)
            d["shared_login"] = self.clis.shares_login(c)
            a = self._builtin.get(c.adapter)
            if isinstance(a, CliAgentAdapter):
                d["cli"] = a.cli_name
                # no login command (Gemini CLI signs in on its first interactive start): the panel explains instead
                d["login_cmd"] = bool((self.clis.specs.get(a.cli_name, {}).get("login") or {}).get("argv"))
                d["oauth_recipe"] = (self.oauth_recipe_for(a.cli_name) or {}).get("id") if c.kind == "subscription" else None
            om = self.oauth.info(c.id)
            if om:
                d["oauth"] = {"recipe": om.get("recipe"), "expires": om.get("expires"), "relogin": om.get("relogin")}
            blocked, why = self.quota.blocked_until(c)
            eg = self.transport.egress_status(c)
            if not c.enabled:
                d["state"] = "disabled"
            elif blocked:
                d["state"], d["state_detail"] = "quota_exhausted", why
            elif not eg.available:
                d["state"], d["state_detail"] = ("node_pending" if "approv" in eg.detail else "egress_unavailable"), eg.detail
            elif c.needs_secret and not d.get("secret_set") and not self.host_plan(c.hosts)["allowed"]:
                d["state"] = "hosts_not_supported"
                d["state_detail"] = "hosts outside this plugin version's declared hosts; the host app cannot approve extra hosts: " + ", ".join(self.host_plan(c.hosts)["outside"])
            elif c.needs_secret and not d.get("secret_set"):
                d["state"] = "secret_missing"
            else:
                d["state"] = "ok"
            out.append(d)
        return out

    # ---- subscriptions: CLIs, sign-in ----
    def oauth_recipe_for(self, cli: str) -> dict[str, Any] | None:
        return self.oauth.recipe_for_cli(cli)

    def _cli_of(self, cred: Credential) -> str:
        a = self._builtin.get(cred.adapter)
        if not isinstance(a, CliAgentAdapter):
            raise InvalidRequest(f"credential {cred.id!r} is not a CLI credential")
        return a.cli_name

    def cli_login(self, cred_id: str, device: bool = False) -> dict[str, Any]:
        """Start the CLI's own login. With the environment browser the CLI's browser flow is
        used; ``device`` (or no environment browser) runs the CLI's device-code login instead,
        whose page the user opens in a browser of their own: the fallback when the
        environment browser cannot open the sign-in page."""
        cred = self.credentials.get(cred_id)
        if cred.kind != "subscription" or cred.mode != "official_client":
            raise InvalidRequest("the CLI's own login is for official-client credentials")
        name = self._cli_of(cred)
        login = self.clis.spec(name).get("login") or {}
        has_device = bool(login.get("argv") and login.get("argv_browser") and login["argv"] != login["argv_browser"])
        if device and not has_device:
            raise NotSupported("this CLI has no device-code sign-in")
        env_browser = self.env_browser() and not device
        warning = ""
        if self.transport.name == "platform" and not env_browser and (cred.egress or {}).get("mode") == "node":
            warning = ("the sign-in page opens in your own browser and will not go through this credential's node; "
                       "the CLI itself still does")

        def on_open(url: str, sess: Any) -> dict[str, Any]:
            if device:  # the user's own browser: checked, never opened in the environment
                return {"url": self.check_signin_url(cred.id, url, sess), "opened": False, "where": "panel"}
            return self.open_signin_url(cred.id, url, sess)

        on_open.check = lambda url, sess: self.check_signin_url(cred.id, url, sess)  # type: ignore[attr-defined]
        v = self.clis.login_start(name, cred, self.transport.name == "platform",
                                  on_open=on_open, env_browser=env_browser, warning=warning)
        sess = self.clis.session_of(v["session"])
        sess.device = device or not env_browser
        sess.can_device = has_device and env_browser
        return sess.view()

    def env_browser(self) -> bool:
        has = getattr(self.transport, "has", None)
        return bool(self.transport.name == "platform" and has and has("browser"))

    def check_signin_url(self, cred_id: str, url: str, session: Any = None) -> str:
        """The one check for every URL a sign-in may open (environment browser, ui/openUrl,
        panel button): https to the vendor's approved sign-in hosts on port 443, or this
        login's own local callback (port and path it really listens on). Returns the URL
        rebuilt from its parsed parts; only that string is ever forwarded."""
        from urllib.parse import parse_qsl, urlsplit

        from .util import checked_url

        cred = self.credentials.get(cred_id)
        spec = self.clis.spec(self._cli_of(cred))
        hosts = [h for h in (spec.get("login") or {}).get("open_hosts") or [] if self.catalog.host_approved(h)]
        callbacks: dict[int, str] = dict(getattr(session, "callbacks", {}) or {})
        ok = checked_url(url, hosts, set(callbacks))
        p = urlsplit(ok)
        if p.scheme == "http":
            # exactly this login's callback: same port, same normalised path (a query may follow)
            if not safe_callback_path(p.path) or p.path != callbacks.get(p.port or 0):
                raise InvalidRequest("this local address is not the sign-in's callback")
            listening = session.listening(p.port) if hasattr(session, "listening") else None
            if listening is not True:  # unknown is refused too, never taken as a pass
                raise InvalidRequest("nothing of this sign-in listens on that local port" if listening is False
                                     else "cannot confirm that this sign-in listens on that local port (its processes cannot be "
                                          "inspected); cancel and start the sign-in again, or use the sign-in's code instead")
        elif session is not None and not getattr(session, "callback_learned", True):
            # only this login's own authorize URL (the CLI's known endpoint or its recipe's) may
            # name the callback; any other page leaves the one-time learning unused
            red = dict(parse_qsl(p.query)).get("redirect_uri", "")
            if red and f"https://{p.hostname}{p.path}" in self.authorize_urls(self._cli_of(cred)):
                session.callback_learned = True
                r = urlsplit(red)
                if r.scheme == "http" and r.hostname in ("localhost", "127.0.0.1") and r.port and safe_callback_path(r.path or "/"):
                    session.callbacks[r.port] = r.path or "/"
        return ok

    def authorize_urls(self, cli: str) -> set[str]:
        """https://host/path of the authorize endpoints a CLI's sign-in starts at (catalog
        ``login.authorize_urls`` and the CLI's sign-in recipe), without query."""
        from urllib.parse import urlsplit

        out = set()
        recipe = self.oauth_recipe_for(cli) or {}
        for u in list((self.clis.spec(cli).get("login") or {}).get("authorize_urls") or []) + [recipe.get("authorizeUrl") or ""]:
            q = urlsplit(str(u))
            if q.scheme == "https" and q.hostname:
                out.add(f"https://{q.hostname}{q.path}")
        return out

    def open_signin_url(self, cred_id: str, url: str, session: Any = None) -> dict[str, Any]:
        """A sign-in URL from a CLI login (its BROWSER helper, or the panel's button), checked
        by ``check_signin_url``; opened in the environment browser inside the credential's
        namespace when the platform has one, else returned for the panel to open."""
        ok = self.check_signin_url(cred_id, url, session)
        if not self.env_browser():
            return {"url": ok, "opened": False, "where": "panel"}
        res = self.transport.open_browser(self.credentials.get(cred_id), ok)
        return {"url": ok, "opened": bool(res.get("opened", True)), "where": "environment browser"}

    def open_signin_url_async(self, cred_id: str, url: str, session: str = "") -> dict[str, Any]:
        """The panel's button: the host may first ask the user to allow the host, which can
        take longer than a page's tool call may wait. The outcome shows in the login session."""
        sess = self.clis.session_of(session) if session else None
        self.check_signin_url(cred_id, url, sess)  # refuse at once, before any thread

        def run() -> None:
            try:
                res = self.open_signin_url(cred_id, url, sess)
            except MeshError as exc:
                res = {"url": "", "opened": False, "where": "refused", "error": str(exc)}
            if sess is not None:
                with sess._lock:
                    sess.opened.append(res)

        threading.Thread(target=run, daemon=True).start()
        return {"ok": True, "pending": True}

    def cli_login_status(self, cred_id: str) -> dict[str, Any]:
        cred = self.credentials.get(cred_id)
        return self.clis.login_status(self._cli_of(cred), cred)

    def oauth_start(self, cred_id: str) -> dict[str, Any]:
        """Sign a subscription in for inject mode. Runs in the background; poll oauth_status."""
        cred = self.credentials.get(cred_id)
        if cred.kind != "subscription" or cred.mode != "inject":
            raise InvalidRequest("sign-in is for subscription credentials in inject mode")
        recipe = self.oauth_recipe_for(self._cli_of(cred))
        if not recipe:
            raise NotSupported("this vendor has no sign-in recipe; use official-client mode")
        from urllib.parse import urlsplit

        rhosts = [urlsplit(recipe[k]).hostname or "" for k in ("authorizeUrl", "tokenUrl")] + list(recipe.get("api_hosts") or [])
        pending = [h for h in rhosts if h and not self.catalog.host_approved(h)]
        if pending:
            from .errors import ApprovalRequired

            raise ApprovalRequired(f"sign-in recipe {recipe['id']!r} uses hosts waiting for your approval on the review page: {pending}", hosts=pending)
        if self.transport.name == "platform":
            from .oauth import manifest_recipes

            api_hosts = list(recipe.get("api_hosts") or [])
            plan = self.host_plan(api_hosts)
            wanted = manifest_recipes([recipe])[0]
            inline = None if self.manifest_recipes.get(recipe["id"]) == wanted else dict(wanted)
            if inline is not None and recipe["id"] in self.manifest_recipes:
                # a changed catalog version of a shipped recipe: the manifest's id is taken (conflict),
                # so it goes inline under an id derived from its content
                import hashlib

                digest = hashlib.sha256(json.dumps(wanted, sort_keys=True).encode()).hexdigest()[:8]
                inline["id"] = f"{recipe['id']}-{digest}"
            if inline is not None and not self.platform_extra_hosts():
                raise NotSupported(
                    f"sign-in recipe {recipe['id']!r} is not the one this plugin version ships, and the host app cannot take "
                    "recipes inline (no extra_hosts). Update the host app or the plugin, or sign in in standalone mode."
                )
            if not plan["allowed"]:
                raise self._ceiling_refusal(plan["outside"])
            sid = new_id("o")
            rec: dict[str, Any] = {"state": "waiting", "credential": cred_id, "recipe": recipe["id"], "inline": inline is not None,
                                   "outside_ceiling": plan["outside"]}
            self._signins[sid] = rec

            def run() -> None:
                try:
                    self.transport.oauth_login(cred, recipe["id"], api_hosts, inline_recipe=inline,  # type: ignore[attr-defined]
                                               console_url=self.console_url_for(cred))
                    self.credentials.mark_secret(cred_id, True)
                    rec["state"] = "done"
                except MeshError as exc:
                    rec["state"], rec["error"] = "failed", str(exc)

            threading.Thread(target=run, daemon=True).start()
            return {"flow": sid, "where": "host"}
        def store_extra(cid: str, extra: dict[str, Any]) -> None:
            if extra:
                c = self.credentials.get(cid)
                c.extra = {**(c.extra or {}), **extra}
                self.credentials.put(c)
            self.credentials.mark_secret(cid, True)

        res = self.oauth.start(cred, recipe["id"], self.transport.secrets, store_extra)  # type: ignore[attr-defined]
        from .util import checked_url

        res["authorize_url"] = checked_url(res["authorize_url"], [urlsplit(recipe["authorizeUrl"]).hostname or ""])
        self._signins[res["flow"]] = {"oauth_flow": res["flow"]}
        return {**res, "where": "browser"}

    def oauth_status(self, flow: str) -> dict[str, Any]:
        rec = self._signins.get(flow)
        if rec is None:
            raise NotFound("sign-in not found")
        if "oauth_flow" in rec:
            return self.oauth.flow(rec["oauth_flow"])
        return dict(rec)

    def refresh_balance(self, cred_id: str) -> dict[str, Any] | None:
        cred = self.credentials.get(cred_id)
        bal = self.adapter(cred.adapter).balance(cred, self.transport)
        if bal:
            self.quota.set_balance(cred_id, bal)
        return bal

    def put_route(self, data: dict[str, Any], make_default: bool = False) -> dict[str, Any]:
        g = RoutingGroup.from_dict(data)
        if g.capability not in CONTRACTS:
            raise InvalidRequest(f"unknown capability {g.capability!r}")
        for m in g.members:
            c = self.credentials.get(m.credential)
            a = self.adapter(m.adapter or c.adapter)
            if g.capability not in a.capabilities:
                raise InvalidRequest(f"{a.id} does not offer {g.capability}")
            if not m.model and a.tier != "code":
                raise InvalidRequest("each member needs a model")
            # a CLI in inject mode is billed to its upstream credential: that one's models apply
            served = c
            if (c.extra or {}).get("upstream"):
                served = self.credentials.get(str(c.extra["upstream"]))
            for who in {c.id: c, served.id: served}.values():
                if who.models and m.model and m.model not in who.models:
                    raise InvalidRequest(f"credential {who.id!r} only serves {who.models}")
            for aux in m.aux_models or []:
                if not isinstance(aux, str) or not aux.strip() or len(aux) > 128:
                    raise InvalidRequest("auxiliary models must be model names")
                if served.models and aux not in served.models:
                    raise InvalidRequest(f"auxiliary model {aux!r} is not one of credential {served.id!r}'s models {served.models}")
                if not served.models and aux != m.model and aux not in self.known_models(served):
                    raise InvalidRequest(f"auxiliary model {aux!r} is not a known model of credential {served.id!r} "
                                         f"({served.adapter}); add it to that credential's model list first")
            if m.aux_models and a.tier != "code":
                raise InvalidRequest("auxiliary models are for code agents that call a second model through the gateway")
        self.routes.put(g, make_default)
        return g.to_dict()

    def presets(self) -> list[dict[str, Any]]:
        return list(self.catalog.presets)

    def known_models(self, cred: Credential) -> set[str]:
        """Models a credential's vendor is known to offer: the catalog's entries for its
        adapter and models.dev's list for that provider (no guessing across vendors)."""
        out = {m["model"] for m in self.catalog.models if m.get("adapter") == cred.adapter and m.get("model")}
        provider = {"openai": "openai", "anthropic": "anthropic", "claude_cli": "anthropic", "codex_cli": "openai",
                    "gemini_cli": "google", "gemini": "google"}.get(cred.adapter)
        if provider:
            try:
                out |= set(((self.schemas.models_dev().get(provider) or {}).get("models") or {}).keys())
            except MeshError:
                pass
        return out

    def vendor_models(self, cred_id: str) -> list[str]:
        cred = self.credentials.get(cred_id)
        a = self.adapter(cred.adapter)
        listed = [m["model"] for m in self.catalog.models if m.get("adapter") == a.id]
        fn = getattr(a, "list_models", None)
        if fn is None:
            return listed
        try:
            return fn(cred, self.transport) or listed
        except MeshError:
            return listed  # a gateway without /models (or offline) just offers no suggestions

    def status(self) -> dict[str, Any]:
        return {
            "plugin": PLUGIN_NAME,
            "version": VERSION,
            "transport": self.transport.describe(),
            "env_browser": self.env_browser(),
            "catalog": {k: v for k, v in self.catalog.active.items()},
            "credentials": len(self.credentials.list()),
            "groups": len(self.routes.list()),
            "time": time.time(),
        }
