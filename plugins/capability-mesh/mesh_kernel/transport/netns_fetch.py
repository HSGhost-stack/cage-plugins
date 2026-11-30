"""
Helper run under a platform namespace prefix: performs one key-less HTTP request
from inside the credential's network namespace and prints the result as JSON.

stdin:  {"method","url","headers","body_b64","timeout","stream_to","max_bytes"}
stdout: {"status","headers","body_b64"|"path"} or {"error": "..."}
"""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mesh_kernel.transport.sender import Outgoing, urllib_send  # noqa: E402


def main() -> None:
    job = json.loads(sys.stdin.read())
    out = Outgoing(
        method=job["method"],
        url=job["url"],
        headers=job.get("headers") or {},
        body=base64.b64decode(job["body_b64"]) if job.get("body_b64") else None,
        timeout=float(job.get("timeout") or 120),
        proxy=None,
        stream_to=Path(job["stream_to"]) if job.get("stream_to") else None,
        max_bytes=int(job.get("max_bytes") or 512 * 1024 * 1024),
    )
    try:
        r = urllib_send(out, None)
    except Exception as exc:  # reported to the parent, never raised
        print(json.dumps({"error": f"{exc.__class__.__name__}: {exc}"}))
        return
    res = {"status": r.status, "headers": r.headers}
    if r.path is not None:
        res["path"] = str(r.path)
    else:
        res["body_b64"] = base64.b64encode(r.body).decode("ascii")
    print(json.dumps(res))


if __name__ == "__main__":
    main()
