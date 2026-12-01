"""
Routing groups and failover.

A routing group serves one capability with an ordered set of members. A member
is (credential, model[, adapter override, default params]). Groups may mix
vendors and credential kinds freely.

Modes (in the spirit of magpie):
  order          first healthy member wins
  rotate         round-robin start position, persisted across calls
  least_used     fewest calls / least spend in the last 24 h first
  soonest_reset  the member whose quota window renews soonest first (use quota
                 that is about to refresh anyway); unknown windows last

Failover: a member that raises a ``FailoverError`` whose class is enabled in the
group's ``failover_on`` (quota | error | egress) is put on cool-down and the next
member is tried. Anything else (bad request, unsupported option) stops the call
— another vendor would reject it the same way.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, TypeVar

from .errors import (
    EgressUnavailable,
    FailoverError,
    InvalidRequest,
    MeshError,
    NotFound,
    NotSupported,
    QuotaExceeded,
)
from .util import JsonStore

MODES = ("order", "rotate", "least_used", "soonest_reset")
FAILOVER_KINDS = ("quota", "error", "egress")
PREFERENCES = ("quality", "cost", "speed")
T = TypeVar("T")


@dataclass
class RouteMember:
    credential: str
    model: str = ""
    adapter: str = ""  # default: the credential's adapter
    params: dict[str, Any] = field(default_factory=dict)
    #: models a code agent may also call through the gateway (its background/small model),
    #: limited to the same credential's models
    aux_models: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.credential}|{self.adapter}|{self.model}"


@dataclass
class RoutingGroup:
    id: str
    capability: str
    mode: str = "order"
    members: list[RouteMember] = field(default_factory=list)
    failover_on: list[str] = field(default_factory=lambda: list(FAILOVER_KINDS))
    #: retry the next member when an async job fails after it was accepted
    failover_after_submit: bool = True
    title: str = ""
    #: optional preference tags this group answers to: quality | cost | speed
    tags: list[str] = field(default_factory=list)
    #: code agents in this group may write to the workspace (sandbox=workspace-write); off by default
    allow_write: bool = False
    #: code agents may use the vendor's own search / fetch / code execution (on by default;
    #: each such call is counted with an unpriced part unless the catalog prices the tool)
    vendor_tools: bool = True
    #: code agents may have the vendor connect to remote MCP servers (off by default)
    remote_mcp: bool = False

    def validate(self) -> "RoutingGroup":
        if self.mode not in MODES:
            raise InvalidRequest(f"mode must be one of {MODES}")
        bad = [k for k in self.failover_on if k not in FAILOVER_KINDS]
        if bad:
            raise InvalidRequest(f"failover_on accepts {FAILOVER_KINDS}")
        if not self.members:
            raise InvalidRequest("a routing group needs at least one member")
        return self

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "RoutingGroup":
        members = [RouteMember(**{k: v for k, v in m.items() if k in RouteMember.__dataclass_fields__}) for m in d.get("members") or []]
        return RoutingGroup(
            id=str(d["id"]),
            capability=str(d["capability"]),
            mode=str(d.get("mode") or "order"),
            members=members,
            failover_on=list(d.get("failover_on") or FAILOVER_KINDS),
            failover_after_submit=bool(d.get("failover_after_submit", True)),
            title=str(d.get("title") or ""),
            tags=[str(t) for t in d.get("tags") or [] if str(t) in PREFERENCES],
            allow_write=bool(d.get("allow_write", False)),
            vendor_tools=bool(d.get("vendor_tools", True)),
            remote_mcp=bool(d.get("remote_mcp", False)),
        )


def failover_kind(exc: BaseException) -> str | None:
    if isinstance(exc, QuotaExceeded):
        return "quota"
    if isinstance(exc, EgressUnavailable):
        return "egress"
    if isinstance(exc, FailoverError):
        return "error"
    return None


class AllRoutesFailed(MeshError):
    code = "all_routes_failed"


class RouteStore:
    def __init__(self, state_dir: Path) -> None:
        self._store = JsonStore(Path(state_dir) / "routes.json", {"groups": {}, "defaults": {}, "rotate": {}, "health": {}})

    # ---- groups ----
    def list(self) -> list[RoutingGroup]:
        return [RoutingGroup.from_dict(g) for g in (self._store.load().get("groups") or {}).values()]

    def get(self, gid: str) -> RoutingGroup:
        g = (self._store.load().get("groups") or {}).get(gid)
        if not g:
            raise NotFound(f"routing group {gid!r} not found")
        return RoutingGroup.from_dict(g)

    def put(self, group: RoutingGroup, make_default: bool = False) -> RoutingGroup:
        group.validate()

        def _upd(d: dict[str, Any]) -> None:
            d.setdefault("groups", {})[group.id] = group.to_dict()
            if make_default or group.capability not in d.setdefault("defaults", {}):
                d["defaults"][group.capability] = group.id

        self._store.update(_upd)
        return group

    def delete(self, gid: str) -> bool:
        def _upd(d: dict[str, Any]) -> bool:
            removed = d.setdefault("groups", {}).pop(gid, None) is not None
            for cap, g in list((d.get("defaults") or {}).items()):
                if g == gid:
                    d["defaults"].pop(cap)
            return removed

        return bool(self._store.update(_upd))

    def default_for(self, capability: str) -> RoutingGroup | None:
        d = self._store.load()
        gid = (d.get("defaults") or {}).get(capability)
        if gid and gid in (d.get("groups") or {}):
            return RoutingGroup.from_dict(d["groups"][gid])
        return None

    def defaults(self) -> dict[str, str]:
        return dict(self._store.load().get("defaults") or {})

    # ---- rotation & health ----
    def next_rotation(self, gid: str, n: int) -> int:
        def _upd(d: dict[str, Any]) -> int:
            cur = int((d.setdefault("rotate", {})).get(gid, 0))
            d["rotate"][gid] = (cur + 1) % max(n, 1)
            return cur % max(n, 1)

        return int(self._store.update(_upd))

    def cool_down(self, member_key: str, until: float, reason: str) -> None:
        def _upd(d: dict[str, Any]) -> None:
            d.setdefault("health", {})[member_key] = {"until": until, "reason": reason[:200]}

        self._store.update(_upd)

    def clear_health(self, member_key: str) -> None:
        def _upd(d: dict[str, Any]) -> None:
            d.setdefault("health", {}).pop(member_key, None)

        self._store.update(_upd)

    def log_switch(self, entry: dict[str, Any]) -> None:
        """A call moved on from one member to the next (kept: the last 100)."""
        def _upd(d: dict[str, Any]) -> None:
            d["switches"] = (list(d.get("switches") or []) + [entry])[-100:]

        self._store.update(_upd)

    def switches(self) -> list[dict[str, Any]]:
        return list(self._store.load().get("switches") or [])

    def health(self) -> dict[str, Any]:
        now = time.time()
        return {k: v for k, v in (self._store.load().get("health") or {}).items() if float(v.get("until", 0)) > now}


class Router:
    """Orders members per mode and runs a call with failover."""

    def __init__(self, routes: RouteStore, usage_of: Callable[[str], dict[str, Any]], reset_of: Callable[[str], float | None]) -> None:
        self.routes = routes
        self.usage_of = usage_of
        self.reset_of = reset_of

    def order(self, group: RoutingGroup) -> list[RouteMember]:
        members = list(group.members)
        if group.mode == "rotate" and members:
            start = self.routes.next_rotation(group.id, len(members))
            members = members[start:] + members[:start]
        elif group.mode == "least_used":
            def k(m: RouteMember) -> tuple[float, float]:
                u = self.usage_of(m.credential) or {}
                return (float(u.get("calls_24h") or 0), float(u.get("usd_24h") or 0))

            members.sort(key=k)
        elif group.mode == "soonest_reset":
            def r(m: RouteMember) -> tuple[int, float]:
                t = self.reset_of(m.credential)
                return (0, t) if t else (1, 0.0)

            members.sort(key=r)
        health = self.routes.health()
        healthy = [m for m in members if m.key not in health]
        cooling = [m for m in members if m.key in health]
        # cooling members are still tried last: a cool-down is a hint, not a ban
        return healthy + cooling

    def run(self, group: RoutingGroup, attempt: Callable[[RouteMember], T], attempts: list[dict[str, Any]] | None = None) -> tuple[T, RouteMember]:
        log = attempts if attempts is not None else []
        last: BaseException | None = None
        failed: tuple[RouteMember, str, dict[str, Any]] | None = None
        tried = 0
        for member in self.order(group):
            tried += 1
            if failed is not None:
                from .accounts import note_switch

                note_switch(self.routes, group, failed[0], failed[1], failed[2], member)
            try:
                result = attempt(member)
                self.routes.clear_health(member.key)
                return result, member
            except MeshError as exc:
                kind = failover_kind(exc)
                log.append({"credential": member.credential, "model": member.model, "adapter": member.adapter, "error": exc.to_dict(), "at": time.time()})
                if kind is None or kind not in group.failover_on:
                    raise
                last = exc
                failed = (member, kind, exc.to_dict())
                self.cool_down(member, exc)
                continue
        if last is None:
            raise NotSupported(f"routing group {group.id!r} has no usable member")
        raise AllRoutesFailed(f"every member of {group.id!r} failed; last: {last}", attempts=log[-8:])

    def cool_down(self, member: RouteMember, exc: BaseException) -> None:
        now = time.time()
        if isinstance(exc, QuotaExceeded) and exc.reset_at:
            until = float(exc.reset_at)
        else:
            until = now + float(getattr(exc, "cooldown", None) or 60.0)
        self.routes.cool_down(member.key, until, f"{getattr(exc, 'code', 'error')}: {exc}")
