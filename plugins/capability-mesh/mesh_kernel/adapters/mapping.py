"""
Map contract inputs/options onto a vendor model's own parameter names using its
live schema. Order of precedence (later wins):

  1. alias heuristics against the schema's properties,
  2. the catalog's per-model ``field_map`` (``{"prompt": "text_prompt",
     "options.format": "geometry_file_format"}``),
  3. caller ``params`` passed straight through (unknown keys included).

When the schema is unknown the canonical names are used and the caller is told.
"""

from __future__ import annotations

from typing import Any, Callable

from .base import CallContext

INPUT_ALIASES: dict[str, tuple[str, ...]] = {
    "prompt": ("prompt", "text_prompt", "text", "input_text", "caption"),
    "negative_prompt": ("negative_prompt", "negative"),
    "images": ("input_image_urls", "image_urls", "images", "input_images", "image_url", "input_image_url", "image"),
    "image": ("image_url", "input_image_url", "start_image_url", "first_frame_url", "image"),
    "reference_images": ("reference_image_urls", "image_urls", "reference_images"),
    "mask": ("mask_url", "mask_image_url", "mask"),
    "audio": ("audio_url", "audio", "file_url"),
    "text": ("text", "input", "prompt"),
    "voice": ("voice", "voice_id", "speaker"),
    "instructions": ("instructions", "style_prompt"),
    "lyrics": ("lyrics", "lyrics_prompt"),
}

OPTION_ALIASES: dict[str, tuple[str, ...]] = {
    "format": ("geometry_file_format", "output_format", "format", "file_format", "mesh_format"),
    "seed": ("seed",),
    "count": ("num_images", "num_outputs", "n", "batch_size"),
    "size": ("image_size", "size"),
    "aspect_ratio": ("aspect_ratio",),
    "texture": ("texture", "enable_texture", "with_texture", "generate_texture", "textured_mesh"),
    "pbr": ("pbr", "enable_pbr", "material"),
    "quality": ("quality", "texture_quality"),
    "face_limit": ("face_limit", "target_face_count", "max_faces", "target_polycount", "face_count"),
    "duration_seconds": ("duration", "duration_seconds", "seconds_total", "length"),
    "resolution": ("resolution",),
    "language": ("language",),
    "speed": ("speed",),
    "timestamps": ("timestamps", "word_timestamps"),
}

FILE_INPUTS = {"images", "image", "reference_images", "mask", "audio"}


def _schema_type(prop: dict[str, Any]) -> str:
    if "type" in prop:
        return str(prop["type"])
    for alt in prop.get("anyOf") or []:
        if isinstance(alt, dict) and alt.get("type") not in (None, "null"):
            return str(alt["type"])
    return ""


def _fit_enum(value: Any, enum: list[Any]) -> tuple[bool, Any]:
    if not enum or value in enum:
        return True, value
    if isinstance(value, str):
        for e in enum:
            if isinstance(e, str) and e.lower() == value.lower():
                return True, e
    return False, value


def _fit_bool_option(key: str, value: Any, prop: dict[str, Any], enum: list[Any]) -> Any:
    """Booleans meet vendors that model them as enums (texture: no|standard|HD,
    material: PBR|Shaded)."""
    if not isinstance(value, bool) or _schema_type(prop) == "boolean" or not enum:
        return value
    lowered = {str(e).lower(): e for e in enum}
    if key == "pbr":
        return lowered.get("pbr" if value else "shaded", value)
    if value:
        for cand in ("standard", "yes", "true", "on", "enabled"):
            if cand in lowered:
                return lowered[cand]
        return enum[0]
    for cand in ("no", "none", "false", "off", "disabled"):
        if cand in lowered:
            return lowered[cand]
    return value


def build_vendor_input(
    ctx: CallContext,
    schema: Any | None,
    file_to_value: Callable[[str], str] | None = None,
    defaults: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Return (body, info). ``info`` carries ``format_requested`` / ``format_sent``
    so the kernel knows when to convert, and ``unmapped`` contract keys.
    """
    file_to_value = file_to_value or ctx.file_as_url
    field_map: dict[str, str] = dict((ctx.route_hints or {}).get("field_map") or {})
    props: dict[str, Any] = dict(getattr(schema, "properties", {}) or {})
    body: dict[str, Any] = dict(defaults or {})
    info: dict[str, Any] = {"unmapped": []}
    # pass-through first: the fields mapped from the contract below always win
    for k, v in (ctx.params or {}).items():
        body[k] = v
        if props and k not in props:
            ctx.notes.append(f"param {k!r} is not in the vendor schema; sent anyway")

    def target_for(key: str, aliases: tuple[str, ...], is_option: bool) -> str | None:
        explicit = field_map.get(f"options.{key}" if is_option else key) or (field_map.get(key) if is_option else None)
        if explicit:
            return explicit
        if props:
            for a in aliases:
                if a in props:
                    return a
            return None
        return aliases[0] if aliases else key

    for key, value in ctx.inputs.items():
        if value is None or value == "" or value == []:
            continue
        tgt = target_for(key, INPUT_ALIASES.get(key, (key,)), False)
        if tgt is None:
            info["unmapped"].append(key)
            continue
        if key in FILE_INPUTS:
            values = value if isinstance(value, list) else [value]
            urls = [file_to_value(v) for v in values]
            prop = props.get(tgt) or {}
            wants_array = _schema_type(prop) == "array" or (not prop and tgt.endswith(("urls", "images")))
            if wants_array:
                body[tgt] = urls
            else:
                body[tgt] = urls[0]
                if len(urls) > 1:
                    ctx.notes.append(f"{tgt} takes one file; used the first of {len(urls)}")
        else:
            body[tgt] = value

    for key, value in ctx.options.items():
        if key in ("out_dir", "filename") or value is None:
            continue
        tgt = target_for(key, OPTION_ALIASES.get(key, (key,)), True)
        if tgt is None:
            info["unmapped"].append(f"options.{key}")
            continue
        prop = props.get(tgt) or {}
        enum = list(prop.get("enum") or [])
        if not enum:
            for alt in prop.get("anyOf") or []:
                if isinstance(alt, dict) and alt.get("enum"):
                    enum = list(alt["enum"])
        value = _fit_bool_option(key, value, prop, enum)
        ok, fitted = _fit_enum(value, enum)
        if key == "format":
            info["format_requested"] = value
            if not ok:
                # the vendor cannot produce it: ask for something it can, convert later
                preferred = next((e for e in ("glb", "gltf", "png", "mp3", "wav", "mp4") if e in enum), enum[0])
                body[tgt] = preferred
                info["format_sent"] = preferred
                ctx.notes.append(f"vendor cannot output {value}; requested {preferred} and will convert")
                continue
            info["format_sent"] = fitted
        body[tgt] = fitted

    if "format_sent" not in info and props:
        fmt_key = target_for("format", OPTION_ALIASES["format"], True)
        if fmt_key and fmt_key in props:
            info["format_sent"] = (props[fmt_key] or {}).get("default") or ""

    if info["unmapped"]:
        ctx.notes.append("not supported by this model and left out: " + ", ".join(info["unmapped"]))
    if schema is None:
        ctx.notes.append("vendor schema unavailable; used canonical parameter names")
    return body, info
