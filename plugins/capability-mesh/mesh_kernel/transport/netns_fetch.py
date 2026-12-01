"""
Helper run under a platform namespace prefix: performs one key-less HTTP request
from inside the credential's network namespace and prints the result as JSON.

stdin:  {"method","url","headers","body_b64","timeout","stream_stdout","max_bytes"}
stdout: {"status","headers","body_b64"} or {"error": "..."}; with ``stream_stdout`` a
        2xx answer is one head line {"status","headers","stream":true} and then the raw
        body. This helper never writes files (it may run as another user).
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
        max_bytes=int(job.get("max_bytes") or 512 * 1024 * 1024),
        follow_redirects=True,  # key-less only; auth headers are dropped on redirect
        sink=_StdoutSink() if job.get("stream_stdout") else None,
    )
    try:
        r = urllib_send(out, None)
    except Exception as exc:  # reported to the parent, never raised
        if out.sink is not None and out.sink.started:
            sys.stdout.flush()
            os._exit(3)  # cut off mid-body: the exit code tells the parent, not the stream
        print(json.dumps({"error": f"{exc.__class__.__name__}: {exc}"}))
        return
    if r.streamed:
        return  # head and body already written
    print(json.dumps({"status": r.status, "headers": r.headers, "body_b64": base64.b64encode(r.body).decode("ascii")}), flush=True)


class _StdoutSink:
    keep_copy = False
    started = False

    def head(self, status, headers):
        self.started = True
        sys.stdout.write(json.dumps({"status": status, "headers": headers, "stream": True}) + "\n")
        sys.stdout.flush()

    def write(self, data):
        sys.stdout.buffer.write(data)

    def end(self):
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
