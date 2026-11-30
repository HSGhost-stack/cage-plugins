"""
Capability contracts.

A contract is the fixed, vendor-free shape of one capability: what the main model
passes in (``inputs``), how it tunes the call (``options``) and what comes back
(``outputs``). Vendors never appear here. Anything the caller passes that the
contract does not name is kept and handed to the adapter as pass-through
``params`` so new vendor parameters work without a kernel release.

Contracts are data so a tool surface or UI can render them directly
(``Contract.to_dict()`` is JSON-schema flavoured).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .errors import InvalidRequest, NotFound


@dataclass(frozen=True)
class Field:
    type: str  # string | integer | number | boolean | array | object | file | files
    description: str = ""
    required: bool = False
    enum: tuple[Any, ...] | None = None
    default: Any = None

    def to_schema(self) -> dict[str, Any]:
        t = self.type
        if t == "file":
            s: dict[str, Any] = {"type": "string", "description": (self.description + " (project path or URL)").strip()}
        elif t == "files":
            s = {
                "type": "array",
                "items": {"type": "string"},
                "description": (self.description + " (project paths or URLs)").strip(),
            }
        else:
            s = {"type": t}
            if self.description:
                s["description"] = self.description
        if self.enum:
            s["enum"] = list(self.enum)
        if self.default is not None:
            s["default"] = self.default
        return s


@dataclass(frozen=True)
class Contract:
    name: str
    title: str
    description: str
    mode: str  # "sync" returns the result; "async" returns a job id
    inputs: dict[str, Field]
    options: dict[str, Field] = field(default_factory=dict)
    outputs: dict[str, Field] = field(default_factory=dict)
    status: str = "ready"  # ready | planned
    #: at least one of these inputs must be present (e.g. prompt or image)
    one_of: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        def obj(fields: dict[str, Field]) -> dict[str, Any]:
            return {
                "type": "object",
                "properties": {k: f.to_schema() for k, f in fields.items()},
                "required": [k for k, f in fields.items() if f.required],
            }

        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "mode": self.mode,
            "status": self.status,
            "inputs": obj(self.inputs),
            "options": obj(self.options),
            "outputs": obj(self.outputs),
            "one_of": list(self.one_of),
            "passthrough": "Keys not named here are passed to the vendor unchanged as params.",
        }

    # ---- validation ----
    def normalize(
        self,
        inputs: dict[str, Any] | None,
        options: dict[str, Any] | None,
        params: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[str]]:
        """
        Split a call into (inputs, options, passthrough params, notes).
        Unknown keys in ``inputs``/``options`` are moved into params, never dropped.
        """
        if self.status != "ready":
            raise NotFound(f"capability {self.name!r} is planned but not available yet")
        ins = dict(inputs or {})
        opts = dict(options or {})
        extra = dict(params or {})
        notes: list[str] = []

        for bag, spec, label in ((ins, self.inputs, "inputs"), (opts, self.options, "options")):
            for key in list(bag):
                if key not in spec:
                    extra.setdefault(key, bag.pop(key))
                    notes.append(f"{label}.{key} is not in the {self.name} contract; passed through to the vendor")

        for key, f in self.inputs.items():
            if f.required and _empty(ins.get(key)):
                raise InvalidRequest(f"{self.name}: input {key!r} is required")
        if self.one_of and all(_empty(ins.get(k)) for k in self.one_of):
            raise InvalidRequest(f"{self.name}: provide at least one of {list(self.one_of)}")

        for bag, spec in ((ins, self.inputs), (opts, self.options)):
            for key, f in spec.items():
                if key not in bag:
                    if f.default is not None:
                        bag[key] = f.default
                    continue
                bag[key] = _coerce(self.name, key, bag[key], f)
        return ins, opts, extra, notes


def _empty(v: Any) -> bool:
    return v is None or (isinstance(v, (str, list, dict)) and len(v) == 0)


def _coerce(cap: str, key: str, value: Any, f: Field) -> Any:
    t = f.type
    try:
        if t == "string" or t == "file":
            if not isinstance(value, str):
                raise TypeError
        elif t == "files":
            if isinstance(value, str):
                value = [value]
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise TypeError
        elif t == "integer":
            if isinstance(value, bool):
                raise TypeError
            value = int(value)
        elif t == "number":
            if isinstance(value, bool):
                raise TypeError
            value = float(value)
        elif t == "boolean":
            if isinstance(value, str) and value.lower() in ("true", "false"):
                value = value.lower() == "true"
            if not isinstance(value, bool):
                raise TypeError
        elif t == "array":
            if not isinstance(value, list):
                raise TypeError
        elif t == "object":
            if not isinstance(value, dict):
                raise TypeError
    except (TypeError, ValueError):
        raise InvalidRequest(f"{cap}: {key!r} must be of type {t}") from None
    if f.enum and value not in f.enum:
        raise InvalidRequest(f"{cap}: {key!r} must be one of {list(f.enum)}")
    return value


# ---------------------------------------------------------------------------
# Contract table
# ---------------------------------------------------------------------------
_FILES_OUT = {
    "files": Field("array", "Saved output files: path, kind, mime, bytes."),
    "summary": Field("string", "One-line description of what was produced."),
}
_OUT_OPTS = {
    "out_dir": Field("string", "Project-relative folder for output files. Default .mesh/outputs/<job id>."),
    "filename": Field("string", "Base file name (no extension) for the primary output."),
}

CONTRACTS: dict[str, Contract] = {}


def _add(c: Contract) -> None:
    CONTRACTS[c.name] = c


_add(Contract(
    name="chat",
    title="Chat and reasoning",
    description="Send messages to another language model and get its reply.",
    mode="sync",
    inputs={
        "messages": Field("array", "Chat messages [{role, content}]."),
        "prompt": Field("string", "Single user message, used when messages is empty."),
        "system": Field("string", "System instructions."),
    },
    options={
        "max_tokens": Field("integer", "Upper bound on reply length."),
        "temperature": Field("number"),
        "reasoning_effort": Field("string", "Thinking effort.", enum=("minimal", "low", "medium", "high", "xhigh")),
        "response_format": Field("object", "Vendor response_format, e.g. JSON mode."),
    },
    outputs={
        "text": Field("string"),
        "reasoning": Field("string"),
        "usage": Field("object"),
    },
    one_of=("messages", "prompt"),
))

_add(Contract(
    name="code",
    title="Code agent",
    description="Give a coding task to another agent that works in a project folder.",
    mode="async",
    inputs={
        "task": Field("string", "What the agent should do.", required=True),
        "workspace": Field("string", "Project folder the agent works in. Default: active project."),
        "session": Field("string", "Earlier session id to continue."),
    },
    options={
        "sandbox": Field("string", "File access.", enum=("read-only", "workspace-write"), default="read-only"),
        "reasoning_effort": Field("string", enum=("minimal", "low", "medium", "high", "xhigh", "max")),
    },
    outputs={"text": Field("string"), "session": Field("string")},
))

_add(Contract(
    name="image.generate",
    title="Image generation",
    description="Create images from a text prompt.",
    mode="async",
    inputs={
        "prompt": Field("string", required=True),
        "negative_prompt": Field("string"),
        "reference_images": Field("files", "Optional style or content references."),
    },
    options={
        "count": Field("integer", "Number of images.", default=1),
        "size": Field("string", "WIDTHxHEIGHT, e.g. 1024x1024."),
        "aspect_ratio": Field("string", "e.g. 1:1, 16:9."),
        "format": Field("string", enum=("png", "jpeg", "webp")),
        "seed": Field("integer"),
        **_OUT_OPTS,
    },
    outputs=_FILES_OUT,
))

_add(Contract(
    name="image.edit",
    title="Image editing",
    description="Change existing images following an instruction.",
    mode="async",
    inputs={
        "images": Field("files", "Images to edit.", required=True),
        "prompt": Field("string", "Edit instruction.", required=True),
        "mask": Field("file", "Optional mask; transparent areas are edited."),
    },
    options={
        "count": Field("integer", default=1),
        "size": Field("string"),
        "format": Field("string", enum=("png", "jpeg", "webp")),
        "seed": Field("integer"),
        **_OUT_OPTS,
    },
    outputs=_FILES_OUT,
))

_add(Contract(
    name="vision",
    title="Image understanding",
    description="Ask another model about the content of images.",
    mode="sync",
    inputs={
        "images": Field("files", required=True),
        "prompt": Field("string", "Question or instruction.", required=True),
        "system": Field("string"),
    },
    options={"max_tokens": Field("integer"), "detail": Field("string", enum=("low", "high", "auto"))},
    outputs={"text": Field("string"), "usage": Field("object")},
))

_add(Contract(
    name="audio.speech",
    title="Text to speech",
    description="Read text aloud into an audio file.",
    mode="async",
    inputs={"text": Field("string", required=True), "voice": Field("string"), "instructions": Field("string")},
    options={"format": Field("string", enum=("mp3", "wav", "opus", "flac", "aac", "pcm")), "speed": Field("number"), **_OUT_OPTS},
    outputs=_FILES_OUT,
))

_add(Contract(
    name="audio.transcribe",
    title="Speech to text",
    description="Transcribe an audio file.",
    mode="async",
    inputs={"audio": Field("file", required=True), "prompt": Field("string", "Spelling hints or context.")},
    options={"language": Field("string"), "timestamps": Field("boolean"), **_OUT_OPTS},
    outputs={"text": Field("string"), **_FILES_OUT},
))

_add(Contract(
    name="audio.music",
    title="Music and sound",
    description="Generate music or sound effects from a description.",
    mode="async",
    inputs={"prompt": Field("string", required=True), "lyrics": Field("string")},
    options={"duration_seconds": Field("number"), "format": Field("string", enum=("mp3", "wav")), "seed": Field("integer"), **_OUT_OPTS},
    outputs=_FILES_OUT,
))

_add(Contract(
    name="video.generate",
    title="Video generation",
    description="Create a video clip from text and optional start image.",
    mode="async",
    inputs={"prompt": Field("string"), "image": Field("file", "Optional first frame."), "negative_prompt": Field("string")},
    options={
        "duration_seconds": Field("number"),
        "aspect_ratio": Field("string"),
        "resolution": Field("string", "e.g. 720p, 1080p."),
        "seed": Field("integer"),
        **_OUT_OPTS,
    },
    outputs=_FILES_OUT,
    one_of=("prompt", "image"),
))

_add(Contract(
    name="3d.generate",
    title="3D model generation",
    description="Create a 3D model from text and/or reference images.",
    mode="async",
    inputs={
        "prompt": Field("string", "What to build."),
        "images": Field("files", "Reference or multi-view images."),
        "negative_prompt": Field("string"),
    },
    options={
        "format": Field("string", "Requested model file format.", enum=("glb", "gltf", "fbx", "obj", "usdz", "stl")),
        "texture": Field("boolean", "Produce textures.", default=True),
        "pbr": Field("boolean", "Produce PBR materials."),
        "quality": Field("string", enum=("low", "medium", "high")),
        "face_limit": Field("integer", "Target maximum face count."),
        "seed": Field("integer"),
        **_OUT_OPTS,
    },
    outputs={
        **_FILES_OUT,
        "model": Field("string", "Path of the primary model file."),
    },
    one_of=("prompt", "images"),
))

_add(Contract(
    name="office",
    title="Office documents",
    description="Documents, slides and team workspace integrations. Not designed yet.",
    mode="async",
    inputs={},
    status="planned",
))


def get_contract(name: str) -> Contract:
    c = CONTRACTS.get(name)
    if c is None:
        raise NotFound(f"unknown capability {name!r}; known: {sorted(CONTRACTS)}")
    return c


def list_contracts() -> list[dict[str, Any]]:
    return [c.to_dict() for c in CONTRACTS.values()]
