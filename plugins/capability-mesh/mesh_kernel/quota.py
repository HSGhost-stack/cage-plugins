"""
Quota and spend tracking.

Two sources of truth:
  * the vendor's own balance / limit API, when an adapter has one
    (``Adapter.balance``) — cached here with the time it was read;
  * local accounting otherwise: every finished call is recorded with its cost
    (vendor-reported, else the catalog's ``price_usd``) and checked against the
    credential's optional caps.

Caps (``Credential.caps``): ``daily_usd``, ``monthly_usd``, ``daily_calls``,
``min_balance_usd``. Windows are rolling (24 h / 30 days) so ``reset_at`` is exact:
the moment the oldest event that pushes usage over the cap leaves the window.
A vendor 402/429 marks the credential exhausted until the vendor's reset time
(Retry-After) or a default back-off.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from .credentials import Credential
import math

from .errors import InvalidRequest, QuotaExceeded
from .util import JsonStore, finite_usd

DAY = 24 * 3600.0
MONTH = 30 * DAY
DEFAULT_EXHAUST = 15 * 60.0
DEFAULT_TZ = "Asia/Shanghai"
KEEP = 35 * DAY


class QuotaTracker:
    def __init__(self, state_dir: Path) -> None:
        self._store = JsonStore(Path(state_dir) / "usage.json", {"credentials": {}})

    def _rec(self, data: dict[str, Any], cid: str) -> dict[str, Any]:
        return data.setdefault("credentials", {}).setdefault(cid, {"events": [], "exhausted_until": 0, "balance": None})

    # ---- recording ----
    def record(
        self,
        cid: str,
        capability: str,
        cost_usd: float | None = None,
        units: dict[str, Any] | None = None,
        at: float | None = None,
        adapter: str = "",
        estimated: bool = False,
        unpriced: int = 0,
    ) -> None:
        """One finished call. ``cost_usd`` is the known part (None: nothing known); a call with
        ``unpriced`` requests books its known part toward caps and counts as without price."""
        ts = at if at is not None else time.time()

        def _upd(d: dict[str, Any]) -> None:
            r = self._rec(d, cid)
            c = float(cost_usd or 0.0)
            ev = [ts, c if finite_usd(c) else 0.0, capability, adapter, cost_usd is None or bool(unpriced), bool(estimated)]
            r["events"] = [e for e in r["events"] if ts - e[0] < KEEP] + [ev]
            r["last_used"] = ts

        self._store.update(_upd)

    def mark_exhausted(self, cid: str, until: float | None = None, reason: str = "") -> float:
        t = until if until and until > time.time() else time.time() + DEFAULT_EXHAUST

        def _upd(d: dict[str, Any]) -> None:
            r = self._rec(d, cid)
            r["exhausted_until"] = t
            r["exhausted_reason"] = reason[:200]

        self._store.update(_upd)
        return t

    def set_balance(self, cid: str, balance: dict[str, Any]) -> None:
        def _upd(d: dict[str, Any]) -> None:
            self._rec(d, cid)["balance"] = {**balance, "read_at": time.time()}

        self._store.update(_upd)

    # ---- reading ----
    # ---- reservations: an estimate is held from submit until the job settles ----
    def reserve(self, job_id: str, usd: float) -> None:
        if not finite_usd(usd or 0.0):
            raise InvalidRequest("a reservation must be a finite amount, not negative")
        self._store.update(lambda d: d.setdefault("pending", {}).__setitem__(job_id, {"usd": float(usd or 0.0), "at": time.time()}))

    def guarded_reserve(self, job_id: str, usd: float, per_day: float, tz: str | None) -> str | None:
        """Check the daily limit and reserve in one step under the usage file's cross-process
        lock, so concurrent submits (from any process) cannot all pass. Returns a hold reason,
        or None after reserving."""
        start = self.midnight(tz)

        if not finite_usd(usd or 0.0) or not finite_usd(per_day):
            return "the spend estimate is not a finite amount; refused"

        def _upd(d: dict[str, Any]) -> str | None:
            spent = sum(e[1] for r in (d.get("credentials") or {}).values() for e in r.get("events") or [] if e[0] >= start)
            pending = sum(float(v.get("usd") or 0) for k, v in (d.get("pending") or {}).items() if k != job_id)
            total = spent + pending + float(usd or 0)
            if not math.isfinite(total):  # a poisoned ledger entry: fail closed
                return "the spend ledger holds a value that is not a finite amount; refused until it is repaired on the spend page"
            if total > float(per_day):
                return (f"today's spend ${spent:.2f} plus ${pending:.2f} reserved by running jobs plus this job would pass "
                        f"the daily limit ${float(per_day):.2f}")
            d.setdefault("pending", {})[job_id] = {"usd": float(usd or 0.0), "at": time.time()}
            return None

        return self._store.update(_upd)

    @staticmethod
    def _bad(e: list[Any]) -> bool:
        """A ledger entry whose amount is not a finite number, not negative (older code could
        write NaN)."""
        return len(e) < 2 or not finite_usd(e[1])

    def repair(self) -> dict[str, int]:
        """Rewrite ledger entries whose amount is not a finite number to $0, marked as
        without price, and drop such reservations; the user starts this from the spend page."""
        fixed = {"events": 0, "pending": 0}

        def _upd(d: dict[str, Any]) -> None:
            for r in (d.get("credentials") or {}).values():
                for e in r.get("events") or []:
                    if self._bad(e):
                        while len(e) < 6:
                            e.append(False)
                        e[1], e[4] = 0.0, True
                        fixed["events"] += 1
            pend = d.get("pending") or {}
            for k in [k for k, v in pend.items() if not finite_usd((v or {}).get("usd") if isinstance(v, dict) else None)]:
                pend.pop(k)
                fixed["pending"] += 1

        self._store.update(_upd)
        return fixed

    def release(self, job_id: str) -> None:
        self._store.update(lambda d: d.setdefault("pending", {}).pop(job_id, None))

    def reserved(self, job_id: str) -> float:
        return float(((self._store.load().get("pending") or {}).get(job_id) or {}).get("usd") or 0.0)

    def pending(self) -> float:
        return sum(float(v.get("usd") or 0) for v in (self._store.load().get("pending") or {}).values())

    def spend_of(self, cid: str, since: float) -> float:
        """One credential's spend since a time (its finite ledger entries)."""
        r = (self._store.load().get("credentials") or {}).get(cid) or {}
        return sum(e[1] for e in r.get("events") or [] if e[0] >= since and not self._bad(e))

    def spend_since(self, since: float, include_pending: bool = False) -> float:
        data = self._store.load()
        total = 0.0
        for r in (data.get("credentials") or {}).values():
            total += sum(e[1] for e in r.get("events") or [] if e[0] >= since)
        if include_pending:
            total += sum(float(v.get("usd") or 0) for v in (data.get("pending") or {}).values())
        return total

    @staticmethod
    def midnight(tz: str | None) -> float:
        """Start of today in the user's timezone (default Asia/Shanghai)."""
        import datetime as _dt
        from zoneinfo import ZoneInfo

        try:
            zone = ZoneInfo(tz or DEFAULT_TZ)
        except Exception:
            zone = ZoneInfo(DEFAULT_TZ)
        now = _dt.datetime.now(zone)
        return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def spend_today(self, tz: str | None = None, include_pending: bool = False) -> float:
        """Spend since midnight in the user's timezone (the spend guard's daily window)."""
        return self.spend_since(self.midnight(tz), include_pending)

    def stats(self, days: int = 30, tz: str | None = None) -> dict[str, Any]:
        """Spend and calls by capability, by vendor and by credential."""
        since = time.time() - days * DAY
        by_cap: dict[str, dict[str, float]] = {}
        by_vendor: dict[str, dict[str, float]] = {}
        by_cred: dict[str, dict[str, float]] = {}
        unpriced = bad = 0
        for cid, r in (self._store.load().get("credentials") or {}).items():
            for e in r.get("events") or []:
                if self._bad(e):
                    bad += 1  # counted however old: it still blocks until repaired
                    continue
                if e[0] < since:
                    continue
                cap = e[2] if len(e) > 2 else ""
                ven = e[3] if len(e) > 3 else ""
                if len(e) > 4 and e[4]:
                    unpriced += 1
                for table, key in ((by_cap, cap), (by_vendor, ven or "?"), (by_cred, cid)):
                    row = table.setdefault(key, {"calls": 0, "usd": 0.0})
                    row["calls"] += 1
                    row["usd"] = round(row["usd"] + e[1], 6)
        return {
            "days": days,
            "today_usd": round(self.spend_today(tz), 6),
            "pending_usd": round(self.pending(), 6),
            "timezone": tz or DEFAULT_TZ,
            "by_capability": by_cap,
            "by_vendor": by_vendor,
            "by_credential": by_cred,
            "calls_without_price": unpriced,
            "ledger_bad": bad,
        }

    def usage(self, cid: str, now: float | None = None) -> dict[str, Any]:
        now = now if now is not None else time.time()
        r = (self._store.load().get("credentials") or {}).get(cid) or {"events": []}
        day = [e for e in r.get("events") or [] if now - e[0] < DAY]
        month = [e for e in r.get("events") or [] if now - e[0] < MONTH]
        return {
            "calls_24h": len(day),
            "usd_24h": round(sum(e[1] for e in day), 6),
            "calls_30d": len(month),
            "usd_30d": round(sum(e[1] for e in month), 6),
            "last_used": r.get("last_used"),
            "exhausted_until": r.get("exhausted_until") or 0,
            "balance": r.get("balance"),
        }

    def _window_reset(self, events: list[list[Any]], window: float, limit: float, field: int | None, now: float) -> float | None:
        """When will usage in the window drop below ``limit``?"""
        inside = sorted((e for e in events if now - e[0] < window), key=lambda e: e[0])
        val = (lambda e: e[field]) if field is not None else (lambda e: 1.0)  # noqa: E731
        total = sum(val(e) for e in inside)
        if total < limit:
            return None
        for e in inside:  # oldest leaves the window first
            total -= val(e)
            if total < limit:
                return e[0] + window
        return None

    def blocked_until(self, cred: Credential, now: float | None = None) -> tuple[float, str]:
        """(timestamp, reason) the credential is blocked until; (0, "") if usable now."""
        now = now if now is not None else time.time()
        r = (self._store.load().get("credentials") or {}).get(cred.id) or {}
        events = r.get("events") or []
        until, why = 0.0, ""
        if float(r.get("exhausted_until") or 0) > now:
            until, why = float(r["exhausted_until"]), r.get("exhausted_reason") or "vendor quota"
        caps = cred.caps or {}
        checks = (
            ("daily_usd", DAY, 1, "daily spend cap"),
            ("monthly_usd", MONTH, 1, "monthly spend cap"),
            ("daily_calls", DAY, None, "daily call cap"),
        )
        for key, window, field, label in checks:
            lim = caps.get(key)
            if lim is None:
                continue
            used = sum((e[field] if field is not None else 1.0) for e in events if now - e[0] < window)
            if not math.isfinite(used):  # a poisoned ledger entry: the cap counts as reached until repaired
                t = now + window
                if t > until:
                    until, why = t, f"{label}: the spend ledger holds an amount that is not a finite number (repair it on the spend page)"
                continue
            if used >= float(lim):
                t = self._window_reset(events, window, float(lim), field, now) or (now + window)
                if t > until:
                    until, why = t, label
        bal = r.get("balance") or {}
        mb = caps.get("min_balance_usd")
        if mb is not None and isinstance(bal.get("usd"), (int, float)) and bal["usd"] <= float(mb):
            t = float(bal.get("resets_at") or now + DEFAULT_EXHAUST)
            if t > until:
                until, why = t, "vendor balance below minimum"
        return until, why

    def check(self, cred: Credential) -> None:
        until, why = self.blocked_until(cred)
        if until:
            raise QuotaExceeded(f"credential {cred.id!r} is over its quota ({why})", reset_at=until, credential=cred.id)

    def reset_hint(self, cred: Credential) -> float | None:
        """When this credential's quota window next renews (for soonest_reset routing)."""
        r = (self._store.load().get("credentials") or {}).get(cred.id) or {}
        bal = r.get("balance") or {}
        if bal.get("resets_at"):
            return float(bal["resets_at"])
        events = r.get("events") or []
        if not events:
            return None
        now = time.time()
        inside = [e[0] for e in events if now - e[0] < DAY]
        return (min(inside) + DAY) if inside else None
