"""
Transport selection. All kernel network and secret access goes through one
``Transport``; this module picks the implementation:

  * ``platform``   – when the host platform API is offered (PLUGIN_PLATFORM_TOKEN)
                     and answers /v1/capabilities,
  * ``standalone`` – otherwise (and always when AGENT_MESH_TRANSPORT=standalone).
"""

from __future__ import annotations

import os
from pathlib import Path

from ..errors import MeshError
from .base import BEARER, AuthSpec, CliLaunch, EgressStatus, HttpRequest, HttpResponse, Transport
from .sender import Outgoing, ReplaySender, urllib_send
from .platform import PlatformClient, PlatformTransport
from .standalone import StandaloneTransport


def select_transport(state_dir: Path, env: dict[str, str] | None = None) -> Transport:
    e = os.environ if env is None else env
    choice = (e.get("AGENT_MESH_TRANSPORT") or "auto").strip().lower()
    if choice != "standalone":
        client = PlatformClient.from_env(e)
        if client is not None:
            t = PlatformTransport(client)
            try:
                t.capabilities()
                return t
            except MeshError:
                if choice == "platform":
                    raise
    return StandaloneTransport(state_dir)


__all__ = [
    "AuthSpec",
    "BEARER",
    "CliLaunch",
    "EgressStatus",
    "HttpRequest",
    "HttpResponse",
    "Outgoing",
    "PlatformClient",
    "PlatformTransport",
    "ReplaySender",
    "StandaloneTransport",
    "Transport",
    "select_transport",
    "urllib_send",
]
