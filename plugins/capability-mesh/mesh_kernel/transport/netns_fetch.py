"""
Helper run under a platform namespace prefix: performs one key-less HTTP request
from inside the credential's network namespace and prints the result as JSON.

stdin:  {"method","url","headers","body_b64","timeout","stream_to","max_bytes"}
stdout: {"status","headers","body_b64"|"path"} or {"error": "..."}
"""

from __future__ import annotations

import os
import sys

# Run as a script, this folder would come first on sys.path and its modules
# (platform.py, ...) would shadow the standard library. Drop it first.
_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:] = [p for p in sys.path if os.path.abspath(p or os.curdir) != _HERE]
sys.path.insert(0, os.path.dirname(os.path.dirname(_HERE)))

import base64  # noqa: E402
import json  # noqa: E402
from pathlib import Path  # noqa: E402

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
        follow_redirects=True,  # key-less only; auth headers are dropped on redirect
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
