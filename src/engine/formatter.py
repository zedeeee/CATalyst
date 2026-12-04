"""
Output Formatting, Sanitization & Token-Efficiency Utilities for CATalyst.
Provides:
1. CHM HTML truncation sanitizer (strips broken trailing '(see' clauses and search Example bloat).
2. Configurable output format routing ('card' default, 'json' multiline, 'compact_json' single-line).
3. Human-readable, token-efficient Markdown/Text Card renderers for all MCP tools.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Dict, List, Optional, Set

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

_TRUNCATED_TAIL_RE = re.compile(
    r"(?:\s*\(\s*see(?:\s+also)?|\s+The\s+created\s+[a-z]+|\s+For\s+more\s+information,?\s*see)\s*$",
    re.IGNORECASE,
)
_INLINE_EXAMPLE_RE = re.compile(r"\s+\bExample\b\s+.*$", re.IGNORECASE | re.DOTALL)
_WS_RE = re.compile(r"\s+")


def sanitize_doc_text(
    text: str,
    *,
    strip_example: bool = False,
    max_chars: int = 0,
) -> str:
    """
    Clean broken CHM HTML text artifacts (e.g. dangling '(see' from malformed <a> tags)
    and optionally strip verbose inline VB examples or cap length cleanly.
    """
    if not text:
        return ""
    s = _WS_RE.sub(" ", text).strip()
    if strip_example:
        s = _INLINE_EXAMPLE_RE.sub("", s).strip()
    s = _TRUNCATED_TAIL_RE.sub("", s).strip()
    # Close dangling unmatched '(' created by truncated CHM link blocks
    if s.endswith("("):
        s = s[:-1].rstrip()
    if max_chars > 0 and len(s) > max_chars:
        cut = s[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:")
        s = f"{cut}..." if cut else s[:max_chars]
    return s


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
    keep = preserve_keys or {"properties", "methods", "results", "recipes", "values"}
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


def format_member_signature(member: Dict[str, Any], host_iface: str, *, is_property: bool = False) -> str:
    """Render a property or method dict as a single-line typed IDL signature."""
    decl = member.get("declared_in", "")
    decl_tag = f", {decl}" if decl and decl.lower() != host_iface.lower() else ""
    if is_property:
        ro = "ro" if member.get("readonly") else "rw"
        return f"{member['type']} [{ro}{decl_tag}]"

    params = member.get("params") or []
    p_str = ", ".join(f"{p.get('name', '')}: {p.get('type', 'Variant')}" for p in params)
    ret = member.get("return_type") or "void"
    decl_bracket = f" [{decl}]" if decl and decl.lower() != host_iface.lower() else ""
    return f"({p_str}) -> {ret}{decl_bracket}"


def _format_match_count(shown: int, total_available: Optional[int]) -> str:
    if total_available is not None and total_available > shown:
        return f"{shown}/{total_available} (has more; increase limit or refine query)"
    return str(shown)


def format_interface_card(data: Dict[str, Any]) -> str:
    """
    Render get_catia_interface payload as a dense IDL signature card.
    Supports overview TOC mode (folding long examples and hinting drill-down) and
    100% lossless single-member/full mode (no truncation, full returns/pywin32 notes).
    """
    if data.get("isError"):
        return f"ERROR: {data.get('error', 'Unknown error')}"
    if "member_not_found" in data:
        return f"# {data['name']}\nNotFound: {data.get('message', '')}"

    name = data.get("name", "")
    fw = f" ({data['framework']})" if data.get("framework") else ""
    chain = data.get("inheritance_chain") or []
    chain_str = " < ".join(chain[1:]) if len(chain) > 1 else ""
    header = f"# {name}{fw}" + (f" < {chain_str}" if chain_str else "")
    lines: List[str] = [header]

    props = data.get("properties") or []
    methods = data.get("methods") or []
    detail_mode = data.get("detail_mode", "full" if (props and "sig" not in props[0]) else "compact")
    member_filtered = bool(data.get("member_filter_applied"))
    total_displayed = len(props) + len(methods)
    is_lossless = (detail_mode == "full" and not member_filtered) or (member_filtered and total_displayed <= 3)

    if data.get("description"):
        if is_lossless:
            lines.append(f"Desc: {sanitize_doc_text(data['description'])}")
        else:
            lines.append(f"Desc: {sanitize_doc_text(data['description'], max_chars=240)}")

    nav = data.get("navigation_path")
    if nav:
        lines.append(f"Nav({nav.get('hops', 0)}): {nav.get('python_chain', '')}")
        if nav.get("terminal_pitfall"):
            tp = nav["terminal_pitfall"]
            lines.append(f"  !CreatorCaveat[{tp.get('severity','WARN')}]: {tp.get('summary','')}")

    omitted = data.get("omitted_base_members") or []
    omitted_note = f", omitted base[{','.join(omitted)}]" if omitted else ""
    has_hidden_notes = bool(data.get("has_hidden_details"))

    if props:
        lines.append(f"Props({len(props)}/{data.get('total_properties', len(props))}{omitted_note}):")
        for p in props:
            if "sig" in p:
                sig_line = f"  {p['name']}: {p['sig']}"
            else:
                sig_line = f"  {p['name']}: {format_member_signature(p, name, is_property=True)}"
            if p.get("description"):
                if is_lossless:
                    sig_line += f" — {sanitize_doc_text(p['description'])}"
                else:
                    raw_d = sanitize_doc_text(p["description"])
                    short_d = sanitize_doc_text(p["description"], max_chars=120)
                    if len(short_d) < len(raw_d):
                        has_hidden_notes = True
                    sig_line += f" — {short_d}"
            lines.append(sig_line)
    elif omitted:
        lines.append(f"Props(0 displayed/{data.get('total_properties', 0)}{omitted_note})")

    if methods:
        lines.append(f"Methods({len(methods)}/{data.get('total_methods', len(methods))}):")
        for m in methods:
            if "sig" in m:
                sig_line = f"  {m['name']}{m['sig']}"
            else:
                sig_line = f"  {m['name']}{format_member_signature(m, name, is_property=False)}"
            if m.get("py"):
                sig_line += f" | py: {m['py']}"
            elif isinstance(m.get("python_mapping"), dict) and m["python_mapping"].get("pywin32_call"):
                sig_line += f" | py: {m['python_mapping']['pywin32_call']}"
            if m.get("description"):
                if is_lossless:
                    sig_line += f" — {sanitize_doc_text(m['description'])}"
                else:
                    raw_d = sanitize_doc_text(m["description"])
                    short_d = sanitize_doc_text(m["description"], max_chars=120)
                    if len(short_d) < len(raw_d):
                        has_hidden_notes = True
                    sig_line += f" — {short_d}"
            lines.append(sig_line)
            if is_lossless:
                for prm in m.get("params") or []:
                    if prm.get("description"):
                        lines.append(f"    Param `{prm.get('name', '')}` ({prm.get('type', '')}): {prm['description']}")
                if m.get("returns_desc"):
                    lines.append(f"    Returns: {m['returns_desc']}")
                pmap = m.get("python_mapping")
                if isinstance(pmap, dict):
                    if pmap.get("out_parameters"):
                        lines.append(f"    OutParams: {pmap['out_parameters']}")
                    if pmap.get("safearray_note"):
                        lines.append(f"    SafeArray: {pmap['safearray_note']}")
            elif m.get("returns_desc") or (
                isinstance(m.get("python_mapping"), dict)
                and (m["python_mapping"].get("out_parameters") or m["python_mapping"].get("safearray_note"))
            ):
                has_hidden_notes = True
            if m.get("pitfall_warning"):
                pw = m["pitfall_warning"]
                lines.append(f"    !CAVEAT[{pw.get('severity', 'WARN')}]: {pw.get('summary', '')}")
                if pw.get("safe_pattern"):
                    lines.append(f"    Safe: {pw['safe_pattern']}")

    enums = data.get("referenced_enums")
    omitted_enums = data.get("omitted_enums") or []
    total_enums = data.get("total_referenced_enums", len(enums or {}))
    if enums:
        lines.append(f"Enums({len(enums)}/{total_enums}):")
        for ename, evals in enums.items():
            lines.append(f"  {ename}: {evals}")
    if omitted_enums:
        lines.append(f"Omitted Enums({len(omitted_enums)}): {', '.join(omitted_enums)} -> call get_catia_enum(\"<Name>\")")

    ucs = data.get("usecases") or []
    total_ucs = data.get("total_usecases", len(ucs))
    if ucs:
        if is_lossless:
            lines.append(f"Examples({len(ucs)}/{total_ucs}):")
            for idx, uc in enumerate(ucs, 1):
                lines.append(f"  [{idx}] [{uc.get('context', '')}] {uc.get('code', '').strip()}")
        else:
            lines.append(f"Examples({len(ucs)}/{total_ucs}) — pass get_catia_usecases(interface=\"{name}\", index=\"N\") for full code:")
            for idx, uc in enumerate(ucs, 1):
                code_str = (uc.get("code") or "").strip()
                c_lines = len(code_str.splitlines()) if code_str else 0
                lines.append(f"  [{idx}] {uc.get('context', '') or 'Example'} ({c_lines} lines)")
    elif total_ucs:
        lines.append(f"Examples(0/{total_ucs}) -> pass get_catia_usecases(interface=\"{name}\")")

    docs = data.get("linked_official_docs") or []
    total_docs = data.get("total_linked_docs", len(docs))
    if docs:
        if is_lossless:
            lines.append(f"Docs({len(docs)}/{total_docs}):")
            for d in docs:
                note = f" — {d['official_note']}" if d.get("official_note") else ""
                lines.append(f"  - `{d.get('doc_id', '')}`#{d.get('line_no', 0)} ({d.get('code_context', '')}){note}")
        else:
            doc_strs = [f"{d.get('doc_id', '')}#{d.get('line_no', 0)} ({d.get('code_context', '')})" for d in docs]
            lines.append(f"Docs({len(docs)}/{total_docs}): " + " | ".join(doc_strs))

    samples = data.get("linked_sample_scripts") or []
    total_samples = data.get("total_linked_samples", len(samples))
    if samples:
        smp_strs = [f"{s.get('file', '')}#{s.get('line_no', 0)} ({s.get('code_context', '')})" for s in samples]
        lines.append(f"Samples({len(samples)}/{total_samples}): " + " | ".join(smp_strs))

    if has_hidden_notes or (member_filtered and not is_lossless):
        lines.append("> Drill-down: pass exact member_name=\"<Member>\" for 100% description, returns, and pywin32/SafeArray specs.")

    return "\n".join(lines)


def _card_error_or_none(data: Dict[str, Any]) -> Optional[str]:
    if data.get("isError"):
        return f"ERROR: {data.get('error', 'Unknown error')}"
    return None


def _guess_code_lang(code: str) -> str:
    low = (code or "").lower()
    if any(tok in low for tok in ("sub catmain", "dim ", "set ", "end sub", "msgbox ")):
        return "vb"
    if any(tok in low for tok in ("import ", "def ", "win32com", "catia.", "print(")):
        return "python"
    return ""


def _append_kv_bar(lines: List[str], pairs: List[tuple[str, Any]]) -> None:
    parts = [f"{k}: {v}" for k, v in pairs if v not in (None, "", [])]
    if parts:
        lines.append(" | ".join(parts))


def _append_code_entries(lines: List[str], entries: List[Dict[str, Any]], *, toc_only: bool = False) -> None:
    if toc_only:
        lines.append("\n## Directory (pass `index=\"N\"` or `detail=\"full\"` for 100% code)")
        for pos, item in enumerate(entries, 1):
            idx = item.get("index", pos)
            title = item.get("title") or item.get("context") or f"Entry #{idx}"
            meta_bits = []
            if item.get("interface"):
                meta_bits.append(item["interface"])
            if item.get("workbench"):
                meta_bits.append(item["workbench"])
            if item.get("source"):
                meta_bits.append(item["source"])
            c_lines = item.get("code_lines")
            if c_lines is None:
                c_lines = len((item.get("code") or "").splitlines()) if item.get("code") else 0
            meta_bits.append(f"{c_lines} lines")
            p_cnt = item.get("pitfall_count", len(item.get("pitfalls") or []))
            if p_cnt:
                meta_bits.append(f"{p_cnt} pitfalls")
            lines.append(f"{idx}. **{title}** ({', '.join(meta_bits)})")
        return

    for pos, item in enumerate(entries, 1):
        idx = item.get("index", pos)
        title = item.get("title") or item.get("context") or f"Entry #{idx}"
        lines.append(f"\n## {idx}. {title}")
        _append_kv_bar(
            lines,
            [
                ("Interface", item.get("interface")),
                ("Context", item.get("context")),
                ("Source", item.get("source")),
                ("Workbench", item.get("workbench")),
                ("Tags", item.get("tags")),
            ],
        )
        pitfalls = item.get("pitfalls") or []
        for pf in pitfalls:
            lines.append(f"> !Pitfall: {pf}")
        code = (item.get("code") or "").rstrip()
        if code:
            lang = _guess_code_lang(code)
            lines.append(f"```{lang}")
            lines.append(code)
            lines.append("```")


def _append_compact_list(
    lines: List[str],
    label: str,
    items: List[str],
    *,
    inline_threshold: int = 3,
    sep: str = ", ",
) -> None:
    cleaned = [i for i in items if i]
    if not cleaned:
        return
    if len(cleaned) <= inline_threshold:
        lines.append(f"{label} ({len(cleaned)}): " + sep.join(cleaned))
    else:
        lines.append(f"{label} ({len(cleaned)}):")
        for item in cleaned:
            lines.append(f"  - {item}")


def _normalize_warning_lines(warnings_raw: str) -> List[str]:
    """Merge soft-wrapped lines from legacy DB builds into clean sentence-level warning items."""
    merged: List[str] = []
    for raw_ln in warnings_raw.splitlines():
        s = re.sub(r"\s+", " ", raw_ln).strip()
        if not s:
            continue
        if merged and not re.search(r"[.!?:;)]$", merged[-1]) and not s.startswith(("-", "*", "•")):
            merged[-1] = f"{merged[-1]} {s}"
        else:
            merged.append(s.lstrip("-• ").strip() if s.startswith(("-", "•")) else s)
    return merged


def _strip_duplicate_leading_h1(body: str, title: str) -> str:
    if not body or not title:
        return body
    body_lines = body.splitlines()
    first = body_lines[0].strip()
    m = re.match(r"^#\s+(.+)$", first)
    if m:
        h1_norm = re.sub(r"\s+", " ", m.group(1)).strip().lower()
        title_norm = re.sub(r"\s+", " ", title).strip().lower()
        if h1_norm == title_norm:
            rest = "\n".join(body_lines[1:]).lstrip("\n")
            return rest
    return body


def _append_doc_assets(lines: List[str], data: Dict[str, Any]) -> None:
    linked_docs = data.get("linked_docs") or []
    linked_files = data.get("linked_files") or []
    images = data.get("images") or []
    if linked_docs or linked_files or images:
        lines.append("")
    if linked_docs:
        _append_compact_list(lines, "Linked Docs", linked_docs, inline_threshold=3)
    if linked_files:
        file_items = []
        for lf in linked_files:
            tag = "binary" if lf.get("is_binary") else "text"
            ext = lf.get("ext") or ""
            meta_s = ", ".join(p for p in (ext, tag) if p)
            file_items.append(f"{lf.get('rel_path', '')} ({meta_s})")
        _append_compact_list(lines, "Linked Files", file_items, inline_threshold=3)
    if images:
        rel_imgs = [img.get("rel_path") or img.get("abs_path") or img.get("url") or "" for img in images]
        _append_compact_list(lines, "Images", rel_imgs, inline_threshold=3)


def _format_nonzero_assets_line(img_cnt: int, ldoc_cnt: int, lfile_cnt: int) -> Optional[str]:
    nonzero = [
        f"{lbl}({cnt})"
        for lbl, cnt in (("Images", img_cnt), ("Linked Docs", ldoc_cnt), ("Linked Files", lfile_cnt))
        if cnt > 0
    ]
    if not nonzero:
        return None
    return f"> Assets: {', '.join(nonzero)} -> pass `view=\"assets\"`"


def format_doc_page_card(data: Dict[str, Any]) -> str:
    """
    Render get_catia_doc_page payload as structured Markdown.
    Supports 'toc' (distilled outline + drill-down hints), 'warnings', 'assets', 'section'/'lines', and 'full'.
    """
    err = _card_error_or_none(data)
    if err:
        return err

    title = data.get("title") or data.get("doc_id", "")
    view_mode = data.get("view_mode") or ("section" if data.get("section_filter") else "full")
    b_chars = data.get("body_chars")
    b_lines = data.get("body_lines")
    len_str = f"{b_chars} chars ({b_lines} lines)" if b_chars is not None and b_lines is not None else None

    if view_mode == "warnings":
        warn_items = _normalize_warning_lines((data.get("warnings") or "").strip())
        lines: List[str] = [f"# {title} — Warnings ({len(warn_items)})"]
        _append_kv_bar(lines, [("DocID", data.get("doc_id")), ("Release", data.get("catia_release"))])
        if warn_items:
            lines.append("")
            for w in warn_items:
                lines.append(f"> - {w}")
        else:
            lines.append("No official warnings recorded on this page.")
        return "\n".join(lines)

    if view_mode == "assets":
        lines = [f"# {title} — Assets"]
        _append_kv_bar(lines, [("DocID", data.get("doc_id")), ("Release", data.get("catia_release"))])
        if data.get("doc_root_resolved"):
            lines.append(f"DocRoot ({data.get('doc_root_scheme', 'local')}): {data['doc_root_resolved']}")
        elif data.get("url"):
            lines.append(f"URL: {data['url']}")
        _append_doc_assets(lines, data)
        if not (data.get("linked_docs") or data.get("linked_files") or data.get("images")):
            lines.append("No images, linked docs, or linked files on this page.")
        return "\n".join(lines)

    lines = [f"# {title}"]
    _append_kv_bar(
        lines,
        [
            ("DocID", data.get("doc_id")),
            ("Release", data.get("catia_release")),
            ("Category", data.get("category")),
            ("Module", data.get("module")),
            ("Solution", data.get("solution")),
            ("Length", len_str if view_mode == "toc" else None),
        ],
    )
    if data.get("doc_root_resolved"):
        lines.append(f"DocRoot ({data.get('doc_root_scheme', 'local')}): {data['doc_root_resolved']}")
    elif data.get("url"):
        lines.append(f"URL: {data['url']}")
    if data.get("path_setup_hint"):
        lines.append(f"> Hint: {data['path_setup_hint']}")
    if data.get("path_unreachable_hint"):
        lines.append(f"> Warning: {data['path_unreachable_hint']}")
    if data.get("options_anchors"):
        lines.append(f"Options: {data['options_anchors']}")

    warnings = (data.get("warnings") or "").strip()
    warn_items = _normalize_warning_lines(warnings) if warnings else []

    if view_mode == "toc":
        if data.get("ix_keywords"):
            lines.append(f"Keywords: {data['ix_keywords']}")
        lead = (data.get("lead_summary") or data.get("summary") or "").strip()
        if lead:
            lines.append("\n## Summary")
            lines.append(lead)
        sections_toc = data.get("sections_toc") or []
        if sections_toc:
            lines.append("\n## Contents (pass `section=\"#N\"` or `section=\"Title\"` for 100% section text)")
            for sec in sections_toc:
                lvl = max(1, int(sec.get("level", 1)))
                indent = "  " * (lvl - 1)
                lines.append(
                    f"{indent}{sec.get('index')}. {sec.get('title')} "
                    f"(~{sec.get('char_count', 0)} chars, L{sec.get('line_start')}-L{sec.get('line_end')})"
                )
        lines.append("")
        if warn_items:
            if len(warn_items) <= 2:
                lines.append("> **Warnings:**")
                for w in warn_items:
                    lines.append(f"> - {w}")
            else:
                lines.append(f"> Warnings: {len(warn_items)} items -> pass `view=\"warnings\"`")
        asset_hint = _format_nonzero_assets_line(
            data.get("images_count", 0),
            data.get("linked_docs_count", 0),
            data.get("linked_files_count", 0),
        )
        if asset_hint:
            lines.append(asset_hint)
        lines.append("> Full Page: pass `view=\"full\"`")
        return "\n".join(lines)

    # Full or section/lines view
    if data.get("section_filter"):
        sel = data.get("selected_section")
        if sel:
            lines.append(
                f"Section: #{sel['index']} {sel['title']} (L{sel['line_start']}-L{sel['line_end']}, {sel['char_count']} chars)"
            )
        else:
            lines.append(f"SectionFilter: {data['section_filter']} (matched={data.get('section_matched')})")
    elif data.get("headings"):
        heading_items = [h.strip() for h in str(data["headings"]).split("|") if h.strip()]
        _append_compact_list(lines, "Headings", heading_items, inline_threshold=4, sep=" | ")

    ambiguous = data.get("section_ambiguous_matches") or []
    if len(ambiguous) > 1:
        cand_str = ", ".join(f"#{a['index']} {a['title']} (L{a['line_start']}-L{a['line_end']})" for a in ambiguous)
        lines.append(f"> Ambiguous section match ({len(ambiguous)}): {cand_str} — pass `section=\"#N\"` for exact section.")

    if view_mode == "full" and warn_items:
        lines.append("\n> **Warnings:**")
        for w in warn_items:
            lines.append(f"> - {w}")
    elif view_mode in ("section", "lines") and warn_items:
        lines.append(f"> Page Warnings ({len(warn_items)}) -> pass `view=\"warnings\"`")

    body = _strip_duplicate_leading_h1((data.get("body_text") or "").strip(), title)
    if body:
        lines.append("\n---\n")
        lines.append(body)

    show_assets = view_mode in ("full", "assets") or bool(data.get("card_include_assets"))
    if show_assets:
        _append_doc_assets(lines, data)
    else:
        asset_hint = _format_nonzero_assets_line(
            data.get("images_count", len(data.get("images") or [])),
            data.get("linked_docs_count", len(data.get("linked_docs") or [])),
            data.get("linked_files_count", len(data.get("linked_files") or [])),
        )
        if asset_hint:
            lines.append(f"\n{asset_hint}")
    return "\n".join(lines)


def format_usecases_card(data: Dict[str, Any]) -> str:
    """Render get_catia_usecases payload as directory TOC or 100% fenced code blocks."""
    err = _card_error_or_none(data)
    if err:
        return err

    target = ".".join(p for p in (data.get("interface"), data.get("member")) if p)
    if not target:
        target = f'"{data["query"]}"' if data.get("query") else "Query"
    lines: List[str] = [f"# Usecases: {target}"]
    entries = data.get("usecases") or []
    _append_kv_bar(
        lines,
        [
            ("Source", data.get("source_filter")),
            ("Total", _format_match_count(data.get("total_examples", len(entries)), data.get("total_available"))),
        ],
    )
    if data.get("message"):
        lines.append(data["message"])
    dmode = (data.get("detail_mode") or "auto").lower()
    idx_filter = (data.get("index_filter") or "").strip()
    toc_only = (dmode == "toc") or (dmode == "auto" and not idx_filter and len(entries) >= 2)
    _append_code_entries(lines, entries, toc_only=toc_only)
    return "\n".join(lines)


def format_recipes_card(data: Dict[str, Any]) -> str:
    """Render search_catia_recipes payload as directory TOC or 100% fenced code blocks."""
    err = _card_error_or_none(data)
    if err:
        return err

    lines: List[str] = [f'# Recipes: "{data.get("query", "")}"']
    recipes = data.get("recipes") or []
    _append_kv_bar(
        lines,
        [
            ("Workbench", data.get("workbench_filter") or "all"),
            ("Source", data.get("source_filter")),
            ("Matches", _format_match_count(data.get("total_matches", len(recipes)), data.get("total_available"))),
        ],
    )
    if not recipes:
        lines.append("No matching recipes found.")
    else:
        dmode = (data.get("detail_mode") or "auto").lower()
        idx_filter = (data.get("index_filter") or "").strip()
        toc_only = (dmode == "toc") or (dmode == "auto" and not idx_filter and len(recipes) >= 2)
        _append_code_entries(lines, recipes, toc_only=toc_only)
    return "\n".join(lines)


def format_enum_card(data: Dict[str, Any]) -> str:
    """Render get_catia_enum payload as a compact text/Markdown card with lossless single/full mode."""
    err = _card_error_or_none(data)
    if err:
        return err

    is_full = (data.get("detail_mode") or "auto").lower() == "full"
    lines: List[str] = [f"# Enum: {data.get('name', '')}"]
    if data.get("description"):
        desc = sanitize_doc_text(data["description"]) if is_full else sanitize_doc_text(data["description"], max_chars=240)
        lines.append(f"Desc: {desc}")
    mv = data.get("matched_value")
    if isinstance(mv, dict):
        desc = f" — {sanitize_doc_text(mv['description'])}" if mv.get("description") else ""
        lines.append(f"Matched: {mv.get('name', '')} = {mv.get('value')}{desc}")
    vals = data.get("values") or []
    lines.append(f"Values({len(vals)}):")
    has_truncated = False
    for v in vals:
        raw_vdesc = v.get("description") or ""
        if raw_vdesc:
            if is_full:
                desc = f" — {sanitize_doc_text(raw_vdesc)}"
            else:
                full_d = sanitize_doc_text(raw_vdesc)
                short_d = sanitize_doc_text(raw_vdesc, max_chars=140)
                if len(short_d) < len(full_d):
                    has_truncated = True
                desc = f" — {short_d}"
        else:
            desc = ""
        lines.append(f"  {v.get('value')}: {v.get('name', '')}{desc}")
    if has_truncated and not is_full:
        lines.append('> Some enum descriptions truncated; pass `member_name="<Name>"` or `detail="full"` for 100% text.')
    return "\n".join(lines)


def format_search_syntax_card(data: Dict[str, Any]) -> str:
    """Render get_catia_search_syntax payload as readable Markdown."""
    err = _card_error_or_none(data)
    if err:
        return err

    lines: List[str] = []
    if data.get("workbench"):
        lines.append(f"# Search Syntax: {data['workbench']} ({data.get('prefix', '')})")
        if data.get("description"):
            lines.append(f"Desc: {data['description']}")
    elif data.get("matched_types"):
        lines.append("# Search Syntax: Matched Types")
    else:
        lines.append("# CATIA Selection.Search Syntax")
        if data.get("syntax_format"):
            lines.append(f"Format: `{data['syntax_format']}`")

    if data.get("suggested_query"):
        lines.append(f"Suggested: `{data['suggested_query']}`")

    matched_types = data.get("matched_types") or []
    if matched_types:
        lines.append("Matched Types:")
        for mt in matched_types:
            lines.append(f"  - `{mt.get('query_example', '')}` ({mt.get('workbench', '')}): {mt.get('description', '')}")

    wbs = data.get("workbenches")
    if isinstance(wbs, dict):
        lines.append("Workbenches:")
        for wb_name, info in wbs.items():
            lines.append(f"  - {wb_name} (`{info.get('prefix', '')}`): {info.get('description', '')} | e.g. `{info.get('sample_query', '')}`")

    types = data.get("types") or []
    if types:
        lines.append(f"Types({len(types)}):")
        for t in types:
            lines.append(f"  - `{t.get('type', '')}`: {t.get('description', '')}")

    for label, key in (("Scopes", "scopes"), ("Attributes", "attributes"), ("Operators", "operators")):
        mapping = data.get(key)
        if isinstance(mapping, dict) and mapping:
            lines.append(f"{label}:")
            for k, v in mapping.items():
                lines.append(f"  - `{k}`: {v}")

    examples = data.get("examples") or data.get("general_examples") or []
    if examples:
        lines.append("Examples:")
        for ex in examples:
            lines.append(f"  - `{ex}`")

    py_ex = (data.get("python_usage_example") or "").strip()
    if py_ex:
        lines.append("```python")
        lines.append(py_ex)
        lines.append("```")

    return "\n".join(lines)


def format_search_docs_card(data: Dict[str, Any]) -> str:
    """Render search_catia_docs payload as a readable Markdown list."""
    err = _card_error_or_none(data)
    if err:
        return err

    lines: List[str] = [f'# Docs Search: "{data.get("query", "")}"']
    _append_kv_bar(
        lines,
        [
            ("Release", data.get("catia_release")),
            ("Matches", _format_match_count(data.get("total_matches", 0), data.get("total_available"))),
        ],
    )
    results = data.get("results") or []
    if not results:
        lines.append("No matching documentation pages found.")
        return "\n".join(lines)

    for idx, item in enumerate(results, 1):
        lines.append(f"\n{idx}. [{item.get('category', '')}] **{item.get('title', '')}** (`{item.get('doc_id', '')}`)")
        _append_kv_bar(
            lines,
            [
                ("Module", item.get("module")),
                ("Product", item.get("product_name")),
                ("Solution", item.get("solution")),
                ("Options", item.get("options_anchors")),
                ("Images", item.get("image_count")),
                ("Files", item.get("linked_file_count")),
            ],
        )
        if item.get("snippet"):
            lines.append(f"   Snippet: {item['snippet']}")
        if item.get("summary") and not item.get("snippet"):
            lines.append(f"   Summary: {sanitize_doc_text(item['summary'], max_chars=200)}")
        if item.get("warnings_preview"):
            lines.append(f"   > Warning: {sanitize_doc_text(item['warnings_preview'], max_chars=220)}")
    return "\n".join(lines)


def format_search_api_card(data: Dict[str, Any]) -> str:
    """Render search_catia_api payload as a readable Markdown list."""
    err = _card_error_or_none(data)
    if err:
        return err

    lines: List[str] = [f'# API Search: "{data.get("query", "")}"']
    _append_kv_bar(
        lines,
        [
            ("Type", data.get("filter_type", "all")),
            ("Matches", _format_match_count(data.get("total_matches", 0), data.get("total_available"))),
        ],
    )
    for idx, item in enumerate(data.get("results") or [], 1):
        meta_bits = []
        if item.get("framework"):
            meta_bits.append(item["framework"])
        if item.get("data_type"):
            meta_bits.append(item["data_type"])
        if item.get("readonly"):
            meta_bits.append("ro")
        if item.get("declared_in") and item["declared_in"] != item.get("name"):
            meta_bits.append(f"in {item['declared_in']}")
        meta_str = f" ({', '.join(meta_bits)})" if meta_bits else ""
        desc = f" — {item['description']}" if item.get("description") else ""
        lines.append(f"{idx}. [{item.get('type', '')}] `{item.get('name', '')}`{meta_str}{desc}")

    hosts = data.get("host_interfaces_summary")
    if isinstance(hosts, dict) and hosts.get("total_host_interfaces"):
        host_list = ", ".join(hosts.get("host_interfaces") or [])
        lines.append(f"\nHost Interfaces({hosts['total_host_interfaces']}): {host_list}")

    rel_recipes = data.get("related_recipes") or []
    if rel_recipes:
        r_strs = [f"{r.get('interface', '')}: {r.get('title', '')}" for r in rel_recipes]
        lines.append("Related Recipes: " + " | ".join(r_strs))

    rel_docs = data.get("related_docs") or []
    if rel_docs:
        d_strs = [f"`{d.get('doc_id', '')}` ({d.get('title', '')})" for d in rel_docs]
        lines.append("Related Docs: " + " | ".join(d_strs))

    nls = data.get("related_catnls_headers") or []
    if nls:
        lines.append("Related CATNls Headers:")
        for e in nls:
            lines.append(f"  - [{e.get('entry_kind', '')}] {e.get('file_stem', '')} :: {e.get('nls_key', '')} = {e.get('text', '')}")

    if data.get("hint"):
        lines.append(f"\n> Hint: {data['hint']}")
    return "\n".join(lines)


def format_search_settings_card(data: Dict[str, Any]) -> str:
    """Render search_catia_settings payload as readable Markdown."""
    err = _card_error_or_none(data)
    if err:
        return err

    title_target = data.get("query") or data.get("nls_file_filter") or ""
    lines: List[str] = [f'# Settings Search: "{title_target}"']
    _append_kv_bar(
        lines,
        [
            ("Release", data.get("catia_release")),
            ("Scope", data.get("scope")),
            ("NLSFile", data.get("nls_file_filter")),
            ("Matches", _format_match_count(data.get("total_nls_matches", 0), data.get("total_nls_available"))),
        ],
    )
    entries = data.get("nls_entries") or []
    if entries:
        lines.append("Entries:")
        for idx, e in enumerate(entries, 1):
            lines.append(f"  {idx}. [{e.get('entry_kind', '')}] `{e.get('file_stem', '')}` :: `{e.get('nls_key', '')}` = {e.get('text', '')}")
    else:
        lines.append("No matching CATNls/CATRsc entries found.")

    rel_docs = data.get("related_option_docs") or []
    if rel_docs:
        lines.append("\nRelated Option Docs:")
        for d in rel_docs:
            anchors = f" ({d['options_anchors']})" if d.get("options_anchors") else ""
            lines.append(f"  - `{d.get('doc_id', '')}`: {d.get('title', '')}{anchors}")

    if data.get("xml_roundtrip_hint"):
        lines.append(f"\n> XML Roundtrip: {data['xml_roundtrip_hint']}")
    return "\n".join(lines)


def format_search_samples_card(data: Dict[str, Any]) -> str:
    """Render search_catia_samples payload as readable Markdown without repeating Root paths."""
    err = _card_error_or_none(data)
    if err:
        return err

    lines: List[str] = [f'# Samples Search: "{data.get("query", "")}"']
    _append_kv_bar(
        lines,
        [
            ("Release", data.get("catia_release")),
            ("Matches", _format_match_count(data.get("total_matches", 0), data.get("total_available"))),
        ],
    )
    if data.get("doc_root_resolved"):
        lines.append(f"DocRoot ({data.get('doc_root_scheme', 'local')}): {data['doc_root_resolved']}")
    if data.get("install_root_resolved"):
        lines.append(f"InstallRoot ({data.get('install_root_scheme', 'local')}): {data['install_root_resolved']}")
    if data.get("path_setup_hint"):
        lines.append(f"> Hint: {data['path_setup_hint']}")
    if data.get("path_unreachable_hint"):
        lines.append(f"> Warning: {data['path_unreachable_hint']}")

    results = data.get("results") or []
    if not results:
        lines.append("No matching sample files found.")
        return "\n".join(lines)

    has_preview_only = False
    for idx, item in enumerate(results, 1):
        kind = "binary" if item.get("is_binary") else "text"
        size_b = item.get("size_bytes")
        size_s = f", {size_b}B" if size_b is not None else ""
        t_lines = item.get("total_lines")
        t_chars = item.get("total_chars")
        span_s = f", {t_lines} lines / {t_chars} chars" if (t_lines is not None and not item.get("is_binary")) else ""
        lines.append(f"\n{idx}. [{item.get('source', '')}] `{item.get('rel_path', '')}` ({item.get('ext', '')}{size_s}{span_s}, {kind})")
        if item.get("url"):
            lines.append(f"   URL: {item['url']}")
        if item.get("content"):
            lang = _guess_code_lang(item["content"])
            lines.append(f"```{lang}")
            lines.append(item["content"].rstrip())
            lines.append("```")
        elif item.get("preview"):
            has_preview_only = True
            lines.append("```")
            lines.append(item["preview"].rstrip())
            lines.append("```")
    if has_preview_only:
        lines.append('\n> Preview only; pass `sample_id="<rel_path>"` (with optional `start_line`/`end_line`) for 100% content.')
    return "\n".join(lines)
