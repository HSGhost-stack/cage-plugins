"""
Error taxonomy for the capability kernel.

The router decides what to do with a failure purely from its class:

  * ``FailoverError`` subclasses mean "this credential/vendor cannot serve the
    call right now, try the next member of the routing group".
  * Everything else (``InvalidRequest``, ``NotSupported`` from the contract
    layer, programming errors) is returned to the caller unchanged, because a
    different vendor would fail the same way.
"""

from __future__ import annotations

from typing import Any


class MeshError(Exception):
    code = "mesh_error"

    def __init__(self, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        out = {"code": self.code, "message": str(self)}
        if self.detail:
            out["detail"] = {k: v for k, v in self.detail.items() if k not in ("secret",)}
        return out


class InvalidRequest(MeshError):
    """The caller's inputs do not satisfy the capability contract."""

    code = "invalid_request"


class NotSupported(MeshError):
    """No adapter/route can do what was asked (capability, format, option)."""

    code = "not_supported"


class OutputError(MeshError):
    """A result could not be saved into the output folder."""

    code = "output_error"


class NotFound(MeshError):
    code = "not_found"


class ApprovalRequired(MeshError):
    """A manifest names a host the user has not approved yet."""

    code = "approval_required"


class IntegrityError(MeshError):
    """Catalog checksum or signature mismatch."""

    code = "integrity_error"


class Cancelled(MeshError):
    code = "cancelled"


class AgentFailed(MeshError):
    """A code agent started and then failed or was lost. Never retried on another
    member: it may already have changed files or spent quota."""

    code = "agent_failed"


class Interrupted(MeshError):
    """The process stopped while a job may already have reached the vendor."""

    code = "interrupted"


# ---- failover class ----
class FailoverError(MeshError):
    """Base for failures that make the router try the next route member."""

    code = "failover"
    #: seconds the failing member should be skipped by later calls (None = default)
    cooldown: float | None = None


class QuotaExceeded(FailoverError):
    code = "quota_exceeded"

    def __init__(self, message: str, reset_at: float | None = None, **detail: Any) -> None:
        super().__init__(message, **detail)
        self.reset_at = reset_at


class EgressUnavailable(FailoverError):
    """The credential's egress node is down or not approved. No fallback to another egress."""

    code = "egress_unavailable"


class AuthFailed(FailoverError):
    code = "auth_failed"
    cooldown = 600.0


class HostNotAllowed(FailoverError):
    """The credential's secret may not be sent to this host (platform host list)."""

    code = "host_not_allowed"
    cooldown = 3600.0


class SecretMissing(FailoverError):
    code = "secret_missing"
    cooldown = 60.0


class VendorError(FailoverError):
    """Vendor-side failure (5xx, timeouts, job failed on vendor side)."""

    code = "vendor_error"
    cooldown = 30.0

    def __init__(self, message: str, status: int | None = None, retryable: bool = True, **detail: Any) -> None:
        super().__init__(message, status=status, **detail)
        self.status = status
        self.retryable = retryable


class TransportError(VendorError):
    """Network-level failure between the kernel and the vendor."""

    code = "transport_error"


def classify_http_status(status: int, body_text: str = "", *, reset_at: float | None = None) -> MeshError:
    """Map an HTTP error status from a vendor into the kernel taxonomy."""
    snippet = (body_text or "")[:400]
    if status in (401, 403):
        return AuthFailed(f"vendor rejected credentials (HTTP {status})", status=status, body=snippet)
    if status == 402:
        return QuotaExceeded(f"vendor reports insufficient balance (HTTP {status})", reset_at=reset_at, body=snippet)
    if status == 429:
        return QuotaExceeded(f"vendor rate limit or quota hit (HTTP {status})", reset_at=reset_at, body=snippet)
    if status in (400, 404, 413, 415, 422):
        return InvalidRequest(f"vendor rejected the request (HTTP {status}): {snippet}", status=status)
    return VendorError(f"vendor error (HTTP {status})", status=status, body=snippet)
