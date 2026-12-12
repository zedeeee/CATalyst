"""
Output format routing, JSON serialization, and redundant-field stripping utilities.
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable, Dict, Optional, Set

OUTPUT_FORMAT_ALIASES: Dict[str, str] = {
    "card": "card",
    "markdown": "card",
    "md": "card",
    "json": "json",
    "pretty_json": "json",
    "json_pretty": "json",
    "pretty": "json",
    "compact_json": "compact_json",
    "json_compact": "compact_json",
    "compact": "compact_json",
}
VALID_OUTPUT_FORMATS = ("card", "json", "compact_json")


def strip_redundant_fields(
    obj: Any,
    *,
    preserve_keys: Optional[Set[str]] = None,
    _is_root: bool = True,
) -> Any:
    """
    Recursively remove empty strings, empty lists (except protected root keys like
    'properties'/'methods'/'results'), and None values to eliminate token waste.
    """
    default_keep = {"properties", "methods", "results", "recipes", "values", "nls_entries"}
    if preserve_keys is not None:
        keep = preserve_keys
    elif _is_root and isinstance(obj, dict) and "properties" not in obj and "methods" not in obj:
        keep = default_keep | {"usecases"}
    else:
        keep = default_keep
    if isinstance(obj, dict):
        cleaned: Dict[str, Any] = {}
        for k, v in obj.items():
            if v is None:
                continue
            if _is_root and k in keep:
                cleaned[k] = strip_redundant_fields(v, preserve_keys=keep, _is_root=False)
                continue
            if v == "" or v == []:
                continue
            # Omit redundant false boolean flags on search items (e.g. readonly=False on interfaces)
            if not _is_root and k == "readonly" and v is False:
                continue
            cleaned_val = strip_redundant_fields(v, preserve_keys=keep, _is_root=False)
            if cleaned_val == "" or cleaned_val == [] or cleaned_val == {}:
                continue
            cleaned[k] = cleaned_val
        return cleaned
    if isinstance(obj, list):
        return [strip_redundant_fields(item, preserve_keys=keep, _is_root=False) for item in obj]
    return obj


def resolve_output_format(output_format: str = "") -> str:
    """
    Resolve normalized output format from explicit argument -> CATALYST_OUTPUT_FORMAT -> 'card'.
    Supported canonical formats: 'card' (default), 'json' (multiline), 'compact_json' (single-line).
    """
    explicit = (output_format or "").strip().lower()
    if explicit:
        if explicit not in OUTPUT_FORMAT_ALIASES:
            supported = ", ".join(VALID_OUTPUT_FORMATS)
            raise ValueError(f"Unsupported output_format '{output_format}'. Expected one of: {supported}.")
        return OUTPUT_FORMAT_ALIASES[explicit]

    env_fmt = (os.environ.get("CATALYST_OUTPUT_FORMAT") or "").strip().lower()
    if env_fmt:
        if env_fmt not in OUTPUT_FORMAT_ALIASES:
            supported = ", ".join(VALID_OUTPUT_FORMATS)
            raise ValueError(f"Unsupported CATALYST_OUTPUT_FORMAT '{env_fmt}'. Expected one of: {supported}.")
        resolved = OUTPUT_FORMAT_ALIASES[env_fmt]
        if resolved == "compact_json" and os.environ.get("CATALYST_PRETTY_JSON") == "1":
            return "json"
        return resolved

    return "card"


def dump_compact_json(payload: Any, *, strip_empty: bool = True) -> str:
    """
    Serialize JSON without whitespace bloat by default (saves ~20% tokens).
    Set CATALYST_PRETTY_JSON=1 for human-indented debugging output.
    """
    data = strip_redundant_fields(payload) if strip_empty else payload
    if os.environ.get("CATALYST_PRETTY_JSON") == "1":
        return json.dumps(data, indent=2, ensure_ascii=False)
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


def dump_pretty_json(payload: Any, *, strip_empty: bool = True) -> str:
    """Serialize JSON with 2-space indentation for readable multi-line inspection."""
    data = strip_redundant_fields(payload) if strip_empty else payload
    return json.dumps(data, indent=2, ensure_ascii=False)


def format_mcp_output(
    payload: Dict[str, Any],
    output_format: str = "",
    card_renderer: Optional[Callable[[Dict[str, Any]], str]] = None,
) -> str:
    """
    Route an MCP tool payload to 'card' (Markdown/text), 'json' (multiline),
    or 'compact_json' (single-line) based on output_format and env config.
    """
    try:
        fmt = resolve_output_format(output_format)
    except ValueError as err:
        return json.dumps({"isError": True, "error": str(err)}, ensure_ascii=False)

    is_error = bool(payload.get("isError"))
    if fmt == "json":
        return dump_pretty_json(payload, strip_empty=not is_error)
    if fmt == "compact_json":
        data = payload if is_error else strip_redundant_fields(payload)
        return json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    if card_renderer is not None:
        return card_renderer(payload)
    if is_error:
        return f"ERROR: {payload.get('error', 'Unknown error')}"
    return dump_pretty_json(payload)


__all__ = [
    "OUTPUT_FORMAT_ALIASES",
    "VALID_OUTPUT_FORMATS",
    "strip_redundant_fields",
    "resolve_output_format",
    "dump_compact_json",
    "dump_pretty_json",
    "format_mcp_output",
]
