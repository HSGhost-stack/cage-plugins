"""
Async job store.

Long work (images, audio, video, 3D, code agents) never blocks the caller:

  submit ─▶ job id ─▶ status / wait ─▶ outputs saved as files in the project,
                                        a short summary returned

so the main model's context only ever holds a summary and file paths.

A job record (``<state>/jobs/<id>.json``) keeps the full request, so a job can
fail over to the next route member after a vendor-side failure, and jobs that
were in flight when the process stopped resume polling on the next start.
"""

from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .adapters.base import AdapterResult, OutputFile, Poll
from .errors import AgentFailed, Cancelled, Interrupted, InvalidRequest, MeshError, NotFound, OutputError, VendorError
from .routing import AllRoutesFailed, RouteMember, failover_kind
from .transport.base import HttpRequest
from .util import JsonStore, ext_for_mime, iso, new_id, open_dir_chain, read_json, write_bytes_atomic

if TYPE_CHECKING:
    from .kernel import MeshKernel

TERMINAL = ("succeeded", "failed", "cancelled")
POLL_MIN, POLL_MAX = 1.0, 10.0
LEASE_SECONDS = 60.0
HEARTBEAT_SECONDS = 15.0


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return "unknown"
TEXT_LIMIT = 4000


def _safe_name(name: str, fallback: str) -> str:
    n = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name or "").name).strip("._")
    return n[:96] or fallback


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


class Job:
    def __init__(self, rec: dict[str, Any]) -> None:
        self.rec = rec
        self.cancel = threading.Event()
        self.thread: threading.Thread | None = None

    @property
    def id(self) -> str:
        return self.rec["id"]


class JobStore:
    def __init__(self, kernel: "MeshKernel", state_dir: Path, max_parallel: int = 8, poll_scale: float = 1.0) -> None:
        self.k = kernel
        self.dir = Path(state_dir) / "jobs"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._jobs: dict[str, Job] = {}
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._slots = threading.Semaphore(max_parallel)
        self.poll_scale = poll_scale  # tests shrink poll intervals
        self.owner = {"pid": os.getpid(), "boot": boot_id(), "instance": new_id("p")}
        self.lease_seconds = LEASE_SECONDS
        self._stop = threading.Event()
        threading.Thread(target=self._heartbeat, name="mesh-job-lease", daemon=True).start()

    def _heartbeat(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS * self.poll_scale if self.poll_scale < 1 else HEARTBEAT_SECONDS):
            with self._lock:
                mine = [j for j in self._jobs.values() if j.rec.get("status") not in TERMINAL and j.thread is not None and j.thread.is_alive()]
            for j in mine:
                try:
                    self._save(j)
                except (OSError, MeshError):
                    pass

    def _lease_fresh(self, rec: dict[str, Any]) -> bool:
        """Another live process holds this job."""
        own = rec.get("owner") or {}
        if not own or own.get("instance") == self.owner["instance"]:
            return False
        if own.get("boot") != self.owner["boot"]:
            return False  # the machine restarted since
        return time.time() - float(own.get("heartbeat") or 0) < self.lease_seconds

    # ---- persistence ----
    def _path(self, jid: str) -> Path:
        if not re.fullmatch(r"j[0-9a-f]{16}", jid or ""):
            raise NotFound(f"job {jid!r} not found")
        return self.dir / f"{jid}.json"

    def _save(self, job: Job) -> None:
        job.rec["updated_at"] = iso()
        store = JsonStore(self._path(job.id), {})
        with store.lock, store.xlock:
            disk = read_json(store.path, None)
            if disk and self._lease_fresh(disk) and disk.get("status") not in TERMINAL:
                # another process claimed this job after our lease ran out: stop writing it
                job.cancel.set()
                raise Interrupted("this job was taken over by another plugin process")
            if job.rec.get("status") not in TERMINAL:
                job.rec["owner"] = {**self.owner, "heartbeat": time.time()}
            store.save(job.rec)
        with self._cond:
            self._cond.notify_all()

    def _load(self, jid: str) -> Job:
        with self._lock:
            j = self._jobs.get(jid)
            if j is not None:
                return j
            rec = read_json(self._path(jid), None)
            if not rec:
                raise NotFound(f"job {jid!r} not found")
            j = Job(rec)
            self._jobs[jid] = j
            return j

    # ---- public ----
    def create(self, capability: str, request: dict[str, Any], group: Any, hold: str | None = None, jid: str | None = None) -> Job:
        """``jid``: the id the spend guard reserved under (the kernel reserves before creating)."""
        rec = {
            "id": jid or new_id("j"),
            "capability": capability,
            "status": "needs_confirmation" if hold else "queued",
            "hold_reason": hold or "",
            "created_at": iso(),
            "updated_at": iso(),
            "request": request,
            "group": group.to_dict(),
            "current": None,
            "attempts": [],
            "progress": None,
            "message": "",
            "result": None,
            "error": None,
            "notes": list(request.get("notes") or []),
        }
        job = Job(rec)
        with self._lock:
            self._jobs[job.id] = job
        if hold:
            rec["message"] = f"waiting for the user to confirm in the Mesh panel: {hold}"
        self._save(job)
        if not hold:
            self._start(job)
        return job

    def confirm(self, jid: str) -> dict[str, Any]:
        """User action from the panel: release a job the spend guard held."""
        job = self._load(jid)
        with self._lock:
            if job.rec["status"] != "needs_confirmation":
                raise InvalidRequest(f"job {jid} is {job.rec['status']}, not waiting for confirmation")
            job.rec["status"] = "queued"
            job.rec["message"] = "confirmed by the user"
            job.rec["confirmed_at"] = iso()
        self.k.quota.reserve(job.id, float(job.rec["request"].get("estimate_usd") or 0.0))
        self._save(job)
        self._start(job)
        return self.view(job.rec)

    def confirm_all(self) -> dict[str, Any]:
        """User action from the panel: release every job currently waiting for confirmation."""
        confirmed: list[str] = []
        for p in sorted(self.dir.glob("j*.json"), key=lambda x: x.stat().st_mtime):
            rec = read_json(p, None)
            if not rec or rec.get("status") != "needs_confirmation":
                continue
            try:
                self.confirm(rec["id"])
                confirmed.append(rec["id"])
            except MeshError:
                continue
        return {"confirmed": confirmed, "count": len(confirmed)}

    def _start(self, job: Job, resume: bool = False) -> None:
        t = threading.Thread(target=self._run, args=(job, resume), name=f"mesh-job-{job.id}", daemon=True)
        job.thread = t
        t.start()

    def claim(self, path: Path) -> dict[str, Any] | None:
        """Take over a stale job atomically: read, check the lease and write our owner token
        in one critical section under the job file's cross-process lock, then re-read to make
        sure the token is ours. Only the claimer may submit or poll it."""
        store = JsonStore(path, {})
        token = new_id("t")
        with store.lock, store.xlock:
            rec = read_json(path, None)
            if not rec or rec.get("status") in TERMINAL or self._lease_fresh(rec):
                return None
            rec["owner"] = {**self.owner, "heartbeat": time.time(), "token": token}
            store.save(rec)
        again = read_json(path, None) or {}
        if (again.get("owner") or {}).get("token") != token:
            return None
        return again

    def resume_incomplete(self) -> list[str]:
        """Take over jobs whose owner process is gone.

        * needs_confirmation stays held until the user confirms it;
        * queued (never sent) goes through the spend guard again;
        * with a vendor handle: keep polling (code agents: fail, their process is gone);
        * sent or being sent without a handle: fail, never resubmit (it may have been charged).
        """
        resumed = []
        for p in sorted(self.dir.glob("j*.json")):
            with self._lock:
                if p.stem in self._jobs:
                    continue
            rec = self.claim(p)
            if rec is None:
                continue
            job = Job(rec)
            with self._lock:
                if rec["id"] in self._jobs:
                    continue
                self._jobs[rec["id"]] = job
            status = rec.get("status")
            cur = rec.get("current") or {}
            if status == "needs_confirmation":
                self._save(job)  # take the lease; still held
                continue
            if status == "queued" and not cur and not rec.get("attempts"):
                from .routing import RoutingGroup

                self.k.quota.release(job.id)  # the dead process's reservation for this job
                if rec.get("confirmed_at"):
                    # the user already confirmed it: never hold it again
                    self.k.quota.reserve(job.id, float(rec["request"].get("estimate_usd") or 0.0))
                else:
                    hold, _ = self.k.hold_or_reserve(job.id, rec["capability"], RoutingGroup.from_dict(rec["group"]), rec["request"])
                    if hold:
                        job.rec.update(status="needs_confirmation", hold_reason=hold, message=f"waiting for the user to confirm in the Mesh panel: {hold}")
                        self._save(job)
                        continue
                job.rec["notes"].append("started after a restart")
                self._start(job)
                resumed.append(rec["id"])
                continue
            if cur.get("handle"):
                if cur.get("adapter") and getattr(self.k.adapter(cur["adapter"]), "tier", "") == "code":
                    self._finish(job, "failed", error=AgentFailed("the agent's process was lost when the plugin stopped; not re-run, check the workspace before retrying").to_dict())
                    self.k.quota.release(job.id)
                    continue
                job.rec["notes"].append("resumed after restart")
                self._start(job, resume=True)
                resumed.append(rec["id"])
                continue
            self._finish(job, "failed", error=Interrupted("进程中断，未重试以免重复扣费 (the process stopped while the job was being sent; not retried to avoid paying twice)").to_dict())
            self.k.quota.release(job.id)
        return resumed

    def get(self, jid: str, detail: bool = False) -> dict[str, Any]:
        return self.view(self._load(jid).rec, detail)

    def list(self, limit: int = 20, status: str | None = None) -> list[dict[str, Any]]:
        recs = []
        for p in sorted(self.dir.glob("j*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            rec = read_json(p, None)
            if rec and (status is None or rec.get("status") == status):
                recs.append(self.view(rec))
            if len(recs) >= limit:
                break
        return recs

    def wait(self, jid: str, timeout: float = 25.0, detail: bool = False) -> dict[str, Any]:
        job = self._load(jid)
        deadline = time.monotonic() + max(0.0, min(float(timeout), 120.0))
        with self._cond:
            while job.rec["status"] not in TERMINAL:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cond.wait(min(left, 0.5))
        return self.view(job.rec, detail)

    def cancel(self, jid: str) -> dict[str, Any]:
        job = self._load(jid)
        if job.rec["status"] in TERMINAL:
            return self.view(job.rec)
        job.cancel.set()
        cur = job.rec.get("current") or {}
        if cur.get("handle"):
            try:
                ctx = self.k._context_for_job(job.rec, RouteMember(**cur["member"]), job.cancel)
                ctx.cancel = threading.Event()  # the vendor cancel call itself must go out
                self.k.adapter(cur["adapter"]).cancel(ctx, cur["handle"])
            except Exception:
                pass
        if job.thread is None or not job.thread.is_alive():
            self._finish(job, "cancelled", error={"code": "cancelled", "message": "cancelled by caller"})
        else:
            # the worker notices the event and finalises
            deadline = time.monotonic() + 5
            with self._cond:
                while job.rec["status"] not in TERMINAL and time.monotonic() < deadline:
                    self._cond.wait(0.2)
        return self.view(job.rec)

    @staticmethod
    def view(rec: dict[str, Any], detail: bool = False) -> dict[str, Any]:
        res = rec.get("result") or {}
        cur = rec.get("current") or {}
        out: dict[str, Any] = {
            "job_id": rec["id"],
            "capability": rec["capability"],
            "status": rec["status"],
            "done": rec["status"] in TERMINAL,
            "progress": rec.get("progress"),
            "message": rec.get("message") or "",
            "hold_reason": rec.get("hold_reason") or None,
            "estimate_usd": (rec.get("request") or {}).get("estimate_usd"),
            "created_at": rec.get("created_at"),
            "cost_usd": res.get("cost_usd") if res else None,
            "cost_unknown": True if res and (res.get("cost_usd") is None or res.get("cost_unpriced")) else None,
            "cost_unpriced": res.get("cost_unpriced") or None if res else None,
            "route": {"credential": cur.get("member", {}).get("credential"), "adapter": cur.get("adapter"), "model": cur.get("member", {}).get("model")}
            if cur
            else None,
        }
        if res:
            out["summary"] = res.get("summary")
            out["files"] = res.get("files") or []
            if res.get("text"):
                t = res["text"]
                out["text"] = t if detail or len(t) <= TEXT_LIMIT else t[:TEXT_LIMIT] + f"… [{len(t) - TEXT_LIMIT} more chars; ask with detail]"
            if res.get("session"):
                out["session_id"] = res["session"]
        if rec.get("error"):
            out["error"] = rec["error"]
        if rec.get("notes"):
            out["notes"] = rec["notes"][-10:]
        if rec.get("attempts"):
            out["failovers"] = len([a for a in rec["attempts"] if a.get("error")])
        if detail:
            out["attempts"] = rec.get("attempts") or []
            out["data"] = res.get("data") if res else None
            out["updated_at"] = rec.get("updated_at")
        if "session_id" not in out and (rec.get("request") or {}).get("session_id"):
            out["session_id"] = rec["request"]["session_id"]
        return {k: v for k, v in out.items() if v is not None}

    # ---- worker ----
    def _set(self, job: Job, **kw: Any) -> None:
        with self._lock:
            job.rec.update(kw)
        self._save(job)

    def _finish(self, job: Job, status: str, result: dict[str, Any] | None = None, error: dict[str, Any] | None = None) -> None:
        with self._lock:
            if job.rec["status"] in TERMINAL:
                return
            job.rec["status"] = status
            if result is not None:
                job.rec["result"] = result
            if error is not None:
                job.rec["error"] = error
            if status == "succeeded":
                job.rec["progress"] = 1.0
        try:
            self.k.quota.release(job.id)  # the reservation settles first: actual spend is recorded separately
        except OSError:
            pass
        try:
            self._save(job)
        except Interrupted:
            pass  # another process owns the job now; it writes the outcome

    def _run(self, job: Job, resume: bool) -> None:
        with self._slots:
            try:
                self._run_inner(job, resume)
            except Cancelled:
                self._finish(job, "cancelled", error={"code": "cancelled", "message": "cancelled by caller"})
            except MeshError as exc:
                self._finish(job, "failed", error=exc.to_dict())
            except Exception as exc:  # never let a worker die silently
                self._finish(job, "failed", error={"code": "internal", "message": f"{exc.__class__.__name__}: {exc}"})

    def _run_inner(self, job: Job, resume: bool) -> None:
        from .routing import RoutingGroup

        group = RoutingGroup.from_dict(job.rec["group"])
        cur = job.rec.get("current") or {}
        if resume and cur.get("handle"):
            member = RouteMember(**cur["member"])
            try:
                res = self._poll_until_done(job, member, cur["handle"])
                self._complete(job, member, res)
                return
            except MeshError as exc:
                if failover_kind(exc) is None or not group.failover_after_submit:
                    raise
                job.rec["attempts"].append({**cur["member"], "error": exc.to_dict(), "at": time.time()})
                self.k.router.cool_down(member, exc)
                skip = {member.key}
                group.members = [m for m in group.members if m.key not in skip]
                if not group.members:
                    raise
        attempts: list[dict[str, Any]] = job.rec["attempts"]

        def attempt(member: RouteMember) -> tuple[RouteMember, AdapterResult]:
            if job.cancel.is_set():
                raise Cancelled("cancelled")
            ctx = self.k._context_for_job(job.rec, member, job.cancel, preflight=True)
            adapter = self.k.adapter(member.adapter or ctx.credential.adapter)
            self._set(job, status="submitted", message=f"submitting to {adapter.id}", current={"member": member.__dict__ | {"adapter": adapter.id}, "adapter": adapter.id, "handle": None})
            try:
                handle = adapter.submit(ctx)
            except MeshError as exc:
                self.k._note_failure(ctx.credential, exc)
                raise
            job.rec["notes"].extend(n for n in ctx.notes if n not in job.rec["notes"])
            self._set(job, status="running", message="accepted by vendor", current={"member": member.__dict__ | {"adapter": adapter.id}, "adapter": adapter.id, "handle": handle})
            try:
                return member, self._poll_until_done(job, member, handle)
            except MeshError as exc:
                self.k._note_failure(ctx.credential, exc)
                if not isinstance(exc, Cancelled):
                    # accepted by the vendor, then failed: it may have been charged; book the estimate
                    est = self.k.member_estimate(job.rec["capability"], member, job.rec["request"])
                    self.k.quota.record(ctx.credential.id, job.rec["capability"], est, {"failed_after_submit": True}, adapter=adapter.id, estimated=True)
                if not group.failover_after_submit:
                    raise _NoFailover(exc) from exc
                raise

        try:
            (member, res), _ = self.k.router.run(group, attempt, attempts)
        except _NoFailover as wrapped:
            raise wrapped.inner from None
        except AllRoutesFailed:
            raise
        self._complete(job, member, res)

    def _poll_until_done(self, job: Job, member: RouteMember, handle: dict[str, Any]) -> AdapterResult:
        ctx = self.k._context_for_job(job.rec, member, job.cancel)
        adapter = self.k.adapter(member.adapter or ctx.credential.adapter)
        interval = POLL_MIN
        deadline = time.monotonic() + float(job.rec["request"].get("max_seconds") or 3600)
        while True:
            if job.cancel.is_set():
                raise Cancelled("cancelled")
            p: Poll = adapter.poll(ctx, handle)
            self._set(job, progress=p.progress, message=p.message or p.state)
            if p.state == "succeeded":
                res = adapter.fetch(ctx, handle, p)
                res.notes = ctx.notes + [n for n in res.notes if n not in ctx.notes]
                res.data.setdefault("_handle", {k: v for k, v in handle.items() if k in ("format_requested", "format_sent")})
                return res
            if p.state == "cancelled":
                raise Cancelled(p.message or "cancelled at vendor")
            if p.state == "failed":
                raise p.error if isinstance(p.error, MeshError) else VendorError(p.message or "vendor job failed")
            if time.monotonic() > deadline:
                raise VendorError("job timed out waiting for the vendor")
            job.cancel.wait(interval * self.poll_scale)
            interval = min(POLL_MAX, interval * 1.5)

    # ---- outputs ----
    def _complete(self, job: Job, member: RouteMember, res: AdapterResult) -> None:
        req = job.rec["request"]
        ctx = self.k._context_for_job(job.rec, member, job.cancel)
        adapter_id = (job.rec.get("current") or {}).get("adapter") or ctx.credential.adapter
        files = self._save_outputs(job, ctx, res)
        cost = res.cost_usd
        if cost is None:
            hint = self.k.catalog.model_hints(adapter_id, member.model, job.rec["capability"])
            cost = hint.get("price_usd")
        if cost is None and isinstance(res.usage.get("cost_usd"), (int, float)):
            cost = float(res.usage["cost_usd"])
        gw = res.usage.get("gateway") if isinstance(res.usage, dict) else None
        if gw and gw.get("credential"):
            # traffic through the local gateway is billed to the upstream credential
            up = self.k.credentials.find(gw["credential"])
            if cost is None and isinstance(gw.get("cost_usd"), (int, float)):
                cost = float(gw["cost_usd"])  # priced per request, by each request's own model
            if cost is None and not gw.get("unpriced") and up is not None and up.kind not in ("subscription", "local"):
                cost = self.k.token_cost(up.adapter, gw.get("model") or member.model, gw.get("input_tokens") or 0, gw.get("output_tokens") or 0)
            unpriced = int(gw.get("unpriced") or 0)
            if gw.get("estimated"):
                job.rec["notes"].append(f"{int(gw['estimated'])} request(s) reported no usage; booked at their estimate")
            self.k.quota.record(gw["credential"], job.rec["capability"], cost, gw, adapter=up.adapter if up else adapter_id,
                                estimated=bool(gw.get("estimated")), unpriced=unpriced)
        else:
            self.k.quota.record(ctx.credential.id, job.rec["capability"], cost, res.usage, adapter=adapter_id)
        res.session = self.k._after_complete(job.rec, self.k.adapter(adapter_id), res) or res.session
        prim = next((f for f in files if f["role"] == "primary"), files[0] if files else None)
        if prim:
            extra = len(files) - 1
            summary = f"{job.rec['capability']} via {adapter_id}:{member.model} → {prim['path']} ({human_size(prim['bytes'])}, {prim.get('format') or prim['kind']})"
            if extra:
                summary += f" + {extra} more file{'s' if extra > 1 else ''}"
        else:
            summary = f"{job.rec['capability']} via {adapter_id}:{member.model} finished" + (f": {res.text[:160]}" if res.text else "")
        notes = job.rec["notes"] + [n for n in res.notes if n not in job.rec["notes"]]
        job.rec["notes"] = notes
        result = {
            "summary": summary,
            "files": files,
            "text": res.text,
            "session": res.session,
            "usage": res.usage,
            "cost_usd": cost,
            "cost_known": cost is not None and not (gw or {}).get("unpriced"),
            "cost_unpriced": int((gw or {}).get("unpriced") or 0),
            "vendor_ref": res.vendor_ref,
            "data": {k: v for k, v in res.data.items() if k != "_handle"},
        }
        if job.rec["capability"] == "3d.generate" and prim:
            result["model"] = prim["path"]
        self._finish(job, "succeeded", result=result)

    def _out_dir(self, job: Job) -> tuple[Path, Path | None]:
        req = job.rec["request"]
        project = Path(req["project_dir"]).resolve() if req.get("project_dir") else None
        want = (req.get("options") or {}).get("out_dir")
        if project is None:
            return self.k.state_dir / "outputs" / job.id, None
        if not want:
            return project / ".mesh" / "outputs" / job.id, project
        p = Path(want).expanduser()
        p = (p if p.is_absolute() else project / p).resolve()
        if not p.is_relative_to(project):
            raise InvalidRequest("out_dir must be inside the project folder")
        hidden = [part for part in p.relative_to(project).parts if part.startswith(".") and part != ".mesh"]
        if hidden:
            raise InvalidRequest(f"out_dir may not be inside {hidden[0]!r} (tool and version-control folders are off limits; .mesh is allowed)")
        return p, project

    def _save_outputs(self, job: Job, ctx: Any, res: AdapterResult) -> list[dict[str, Any]]:
        out_dir, project = self._out_dir(job)
        root = project if project is not None else self.k.state_dir
        try:
            # every component below the project is opened without following links; all
            # files are then created under this descriptor, so a symlink an agent plants
            # (a folder or a file name) can never send a write outside the folder
            dfd = open_dir_chain(root, out_dir.relative_to(root))
        except OSError as exc:
            raise InvalidRequest(f"the output folder {out_dir} cannot be used (a link or not a folder?): {exc.strerror or exc}") from None
        try:
            return self._save_into(job, ctx, res, out_dir, project, dfd)
        except OSError as exc:
            raise OutputError(f"saving the output failed: {exc.strerror or exc}") from None
        finally:
            os.close(dfd)

    def _save_into(self, job: Job, ctx: Any, res: AdapterResult, out_dir: Path, project: Path | None, dfd: int) -> list[dict[str, Any]]:
        opts = job.rec["request"].get("options") or {}
        stem_base = _safe_name(opts.get("filename") or "", "")
        primaries = [f for f in res.files if f.role == "primary"]
        saved: list[dict[str, Any]] = []
        taken: set[str] = set()

        def unique(name: str) -> Path:
            """Reserve a free name with O_EXCL (name, name-1, ...): never overwrite, and no race."""
            stem, suf = Path(name).stem, Path(name).suffix
            n = 0
            while True:
                p = out_dir / (name if n == 0 else f"{stem}-{n}{suf}")
                try:
                    os.close(os.open(p.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o644, dir_fd=dfd))
                    break
                except FileExistsError:
                    n += 1
            if p.name != name:
                job.rec["notes"].append(f"{name} already existed; saved as {p.name}")
            taken.add(p.name)
            return p

        for i, f in enumerate(res.files):
            ext = Path(_safe_name(f.name, "")).suffix.lower() if f.name else ""
            if not re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
                ext = f".{f.format}" if f.format and re.fullmatch(r"[a-z0-9]{1,8}", f.format) else ext_for_mime(f.mime)
            if f.role == "primary":
                stem = stem_base or f.kind
                if len(primaries) > 1:
                    stem = f"{stem}_{primaries.index(f) + 1}"
                name = f"{stem}{ext}"
            else:
                name = _safe_name(f.name, f"{f.kind}_{i}{ext}")
                if stem_base:
                    name = f"{stem_base}_{name}"
            target = unique(name)
            st = None
            if f.data is not None:
                st = write_bytes_atomic(target, f.data, dir_fd=dfd)
            elif f.url.startswith("data:"):
                import base64

                st = write_bytes_atomic(target, base64.b64decode(f.url.split(",", 1)[1]), dir_fd=dfd)
            elif f.url:
                r = self.k.transport.request(HttpRequest("GET", f.url, {"Accept": "*/*"}, None, 600.0, stream_to=target, stream_dir_fd=dfd),
                                             ctx.credential, job.cancel)
                if not r.ok:
                    raise VendorError(f"downloading {f.name or f.url} failed: HTTP {r.status}")
                st = r.stat
            else:
                continue
            saved.append(self._file_entry(target, project, f, st))

        # conversion to the requested format
        requested = str(opts.get("format") or "").lower()
        prim = next((s for s in saved if s["role"] == "primary"), None)
        if requested and prim and prim.get("format") and prim["format"] != requested:
            src = self._abs(prim["path"], project)
            try:
                outs = self.k.converters.convert(src, requested, out_dir, src.stem if src.stem != requested else f"{src.stem}_{requested}")
                prim["role"] = "source"
                for n, p in enumerate(outs):
                    saved.append(self._file_entry(p, project, OutputFile(kind=prim["kind"] if n == 0 else "file", role="primary" if n == 0 else "extra", format=p.suffix.lstrip("."))))
                job.rec["notes"].append(f"converted {prim['format']} → {requested}")
            except MeshError as exc:
                job.rec["notes"].append(f"could not convert {prim['format']} → {requested}: {exc}; delivered {prim['format']}")
        saved.sort(key=lambda s: {"primary": 0, "extra": 1, "source": 2}.get(s["role"], 3))
        return saved

    @staticmethod
    def _abs(path: str, project: Path | None) -> Path:
        p = Path(path)
        return p if p.is_absolute() or project is None else project / p

    @staticmethod
    def _file_entry(p: Path, project: Path | None, f: OutputFile, st: Any = None) -> dict[str, Any]:
        rel = p.relative_to(project).as_posix() if project and p.is_relative_to(project) else str(p)
        fmt = (f.format or p.suffix.lstrip(".")).lower()
        if st is None:
            # written elsewhere (a download, a conversion): the identity of the file opened
            # once, without following links, and fstat'ed through that descriptor
            fd = os.open(str(p), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                st = os.fstat(fd)
            finally:
                os.close(fd)
        # identity at write time: a preview only ever reads this exact file (api._job_file)
        return {"path": rel, "kind": f.kind, "role": f.role, "format": fmt, "bytes": st.st_size, "mime": f.mime or "",
                "ino": st.st_ino, "dev": st.st_dev, "mtime_ns": st.st_mtime_ns}


class _NoFailover(MeshError):
    """Wraps an error raised after submit when the group forbids post-submit failover."""

    def __init__(self, inner: MeshError) -> None:
        super().__init__(str(inner))
        self.inner = inner
