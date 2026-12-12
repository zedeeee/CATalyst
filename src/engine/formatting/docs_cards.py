"""
Markdown card renderers for CATIA V5 offline docs, doc pages, CATNls settings, and sample files.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from .api_cards import _append_kv_bar, _card_error_or_none, _format_match_count
from .sanitize import _guess_code_lang, sanitize_doc_text


def _append_compact_list(
    lines: List[str],
    label: str,
    items: List[str],
    *,
    inline_threshold: int = 3,
    sep: str = ", ",
) -> None:
    """Append a list inline when short, or as bullet lines when above inline_threshold."""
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
    """Remove a leading H1 from body_text when it duplicates the card title."""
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
    """Append linked docs, linked files, and image relative paths to a doc page card."""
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
    """Render a compact drill-down hint only for asset categories with non-zero counts."""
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


__all__ = [
    "_append_compact_list",
    "_normalize_warning_lines",
    "_strip_duplicate_leading_h1",
    "_append_doc_assets",
    "_format_nonzero_assets_line",
    "format_doc_page_card",
    "format_search_docs_card",
    "format_search_settings_card",
    "format_search_samples_card",
]
