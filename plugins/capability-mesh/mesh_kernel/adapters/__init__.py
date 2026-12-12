"""Built-in adapters by tier. Manifest adapters come from the catalog."""

from __future__ import annotations

from .aggregators import FalAdapter, ReplicateAdapter
from .base import TIERS, Adapter, AdapterResult, CallContext, OutputFile, Poll
from .cli import ClaudeCliAdapter, CliAgentAdapter, CodexCliAdapter, GeminiCliAdapter
from .manifest import ManifestAdapter, validate_manifest
from .protocol import AnthropicAdapter, GeminiAdapter, OpenAIAdapter


def builtin_adapters() -> dict[str, Adapter]:
    items: list[Adapter] = [
        OpenAIAdapter(),
        AnthropicAdapter(),
        GeminiAdapter(),
        FalAdapter(),
        ReplicateAdapter(),
        CodexCliAdapter(),
        ClaudeCliAdapter(),
        GeminiCliAdapter(),
    ]
    return {a.id: a for a in items}


__all__ = [
    "Adapter",
    "AdapterResult",
    "CallContext",
    "CliAgentAdapter",
    "GeminiAdapter",
    "ManifestAdapter",
    "OutputFile",
    "Poll",
    "TIERS",
    "builtin_adapters",
    "validate_manifest",
]
