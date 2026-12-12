"""
Markdown/IDL card renderers for CATIA COM APIs, enums, usecases, recipes, and Selection.Search syntax.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .sanitize import _guess_code_lang, sanitize_doc_text


def _card_error_or_none(data: Dict[str, Any]) -> Optional[str]:
    """Return formatted error line if payload represents an error, else None."""
    if data.get("isError"):
        return f"ERROR: {data.get('error', 'Unknown error')}"
    return None


def _format_match_count(shown: int, total_available: Optional[int]) -> str:
    """Format displayed vs total available match count with truncation hint."""
    if total_available is not None and total_available > shown:
        return f"{shown}/{total_available} (has more; increase limit or refine query)"
    return str(shown)


def _append_kv_bar(lines: List[str], pairs: List[tuple[str, Any]]) -> None:
    """Append a pipe-delimited metadata line for non-empty key/value pairs."""
    parts = [f"{k}: {v}" for k, v in pairs if v not in (None, "", [])]
    if parts:
        lines.append(" | ".join(parts))


def _append_code_entries(lines: List[str], entries: List[Dict[str, Any]], *, toc_only: bool = False) -> None:
    """Append code example/recipe entries either as a compact directory TOC or full fenced blocks."""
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


def format_interface_card(data: Dict[str, Any]) -> str:
    """
    Render get_catia_interface payload as a dense IDL signature card.
    Supports overview TOC mode (folding long examples and hinting drill-down) and
    100% lossless single-member/full mode (no truncation, full returns/pywin32/pitfall notes).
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
    first_member = props[0] if props else (methods[0] if methods else None)
    inferred_detail = "full" if (first_member is not None and "sig" not in first_member) else "compact"
    detail_mode = (data.get("detail_mode") or inferred_detail).strip().lower()
    member_filtered = bool(data.get("member_filter_applied"))
    total_displayed = len(props) + len(methods)
    is_lossless = (detail_mode == "full") or (member_filtered and total_displayed <= 3)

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
            elif (
                m.get("returns_desc")
                or (
                    isinstance(m.get("python_mapping"), dict)
                    and (m["python_mapping"].get("out_parameters") or m["python_mapping"].get("safearray_note"))
                )
                or (isinstance(m.get("pitfall_warning"), dict) and m["pitfall_warning"].get("detail"))
            ):
                has_hidden_notes = True
            if m.get("pitfall_warning"):
                pw = m["pitfall_warning"]
                lines.append(f"    !CAVEAT[{pw.get('severity', 'WARN')}]: {pw.get('summary', '')}")
                if is_lossless and pw.get("detail"):
                    lines.append(f"    Detail: {sanitize_doc_text(pw['detail'])}")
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
                ctx = uc.get("context") or "Example"
                code_str = (uc.get("code") or "").strip()
                lines.append(f"  [{idx}] {ctx}")
                if code_str:
                    lang = _guess_code_lang(code_str) or "vbscript"
                    lines.append(f"```{lang}")
                    lines.append(code_str)
                    lines.append("```")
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


def format_script_verification_card(data: Dict[str, Any]) -> str:
    """Render verify_catia_script payload as a concise Markdown verification report card."""
    err = _card_error_or_none(data)
    if err:
        return err

    issues = list(data.get("issues") or data.get("findings") or data.get("diagnostics") or [])
    if not issues and (data.get("errors") or data.get("warnings")):
        for e in data.get("errors") or []:
            item = dict(e) if isinstance(e, dict) else {"message": str(e)}
            item.setdefault("severity", "ERROR")
            issues.append(item)
        for w in data.get("warnings") or []:
            item = dict(w) if isinstance(w, dict) else {"message": str(w)}
            item.setdefault("severity", "WARNING")
            issues.append(item)

    error_count = data.get("error_count")
    if error_count is None:
        error_count = sum(
            1 for it in issues if str(it.get("severity", "")).upper() in ("ERROR", "CRITICAL")
        )
    warning_count = data.get("warning_count")
    if warning_count is None:
        warning_count = sum(
            1 for it in issues if str(it.get("severity", "")).upper() in ("WARNING", "WARN", "HIGH", "MEDIUM", "INFO")
        )

    passed = data.get("valid")
    if passed is None:
        passed = data.get("passed")
    if passed is None:
        passed = error_count == 0

    status_label = str(data.get("status") or ("PASS" if passed else "FAIL")).upper()
    lines: List[str] = [f"# Script Verification: {status_label}"]
    _append_kv_bar(
        lines,
        [
            ("Language", data.get("language")),
            ("File", data.get("file_path") or data.get("filename")),
            ("Errors", error_count),
            ("Warnings", warning_count),
            ("Checked Calls", data.get("checked_calls") if data.get("checked_calls") is not None else data.get("calls_checked")),
        ],
    )

    if not issues:
        lines.append("No issues found.")
    else:
        lines.append(f"Issues({len(issues)}):")
        for idx, it in enumerate(issues, 1):
            sev = str(it.get("severity") or "WARN").upper()
            line_no = it.get("line") or it.get("line_no")
            loc = f" L{line_no}" if line_no is not None else ""
            rule = it.get("rule_id") or it.get("code") or it.get("category") or ""
            rule_tag = f" ({rule})" if rule else ""
            iface = it.get("interface") or ""
            member = it.get("member") or ""
            target = ".".join(p for p in (iface, member) if p)
            target_tag = f" `{target}`" if target else ""
            msg = sanitize_doc_text(str(it.get("message") or it.get("summary") or ""))
            lines.append(f"{idx}. [{sev}]{loc}{rule_tag}{target_tag}: {msg}")
            fix = it.get("safe_pattern") or it.get("suggestion") or it.get("fix")
            if fix:
                lines.append(f"   Fix: {fix}")

    if data.get("summary"):
        lines.append(f"\n> Summary: {data['summary']}")
    if data.get("hint"):
        lines.append(f"> Hint: {data['hint']}")
    return "\n".join(lines)


def format_session_info_card(data: Dict[str, Any]) -> str:
    """Render get_catia_session_info / CatiaClient.get_session_info payload as a concise Markdown card."""
    err = _card_error_or_none(data)
    if err:
        return err

    available = bool(data.get("available"))
    status = str(data.get("status") or ("connected" if available else "unavailable"))
    err_code = data.get("error_code")
    header_suffix = "Connected" if available else (f"Unavailable ({err_code})" if err_code else status.title())
    lines: List[str] = [f"# CATIA Session: {header_suffix}"]

    _append_kv_bar(
        lines,
        [
            ("Platform", data.get("platform")),
            ("Status", status),
            ("Release", data.get("release")),
            ("SP", data.get("service_pack")),
            ("Workbench", data.get("workbench_id")),
            ("Open Docs", data.get("open_documents_count") if available else None),
            ("Selection", data.get("selection_count")),
        ],
    )

    if available:
        active_doc = data.get("active_document")
        if isinstance(active_doc, dict) and active_doc:
            doc_name = active_doc.get("name") or "Unknown"
            doc_type = active_doc.get("type") or "Document"
            full_name = active_doc.get("full_name") or ""
            doc_line = f"ActiveDoc: `{doc_name}` ({doc_type})"
            if full_name:
                doc_line += f" | Path: `{full_name}`"
            lines.append(doc_line)
        else:
            lines.append("ActiveDoc: None")
    else:
        if err_code:
            lines.append(f"ErrorCode: `{err_code}`")
        if data.get("hint"):
            lines.append(f"> Hint: {data['hint']}")

    catenv = data.get("catenv_info")
    if isinstance(catenv, dict) and any(catenv.get(k) for k in ("detected_release", "install_root", "doc_root")):
        _append_kv_bar(
            lines,
            [
                ("CATEnv Release", catenv.get("detected_release")),
                ("InstallRoot", catenv.get("install_root")),
                ("DocRoot", catenv.get("doc_root")),
            ],
        )

    align = data.get("docs_db_alignment")
    if isinstance(align, dict) and align:
        align_status = align.get("status") or ("aligned" if align.get("aligned") else "unknown")
        bits = [f"status={align_status}"]
        if align.get("session_release"):
            bits.append(f"session={align['session_release']}")
        if align.get("docs_db_release"):
            bits.append(f"docs_db={align['docs_db_release']}")
        lines.append(f"DocsDB Alignment: {', '.join(bits)}")

    for warn in data.get("warnings") or []:
        lines.append(f"> Warn: {warn}")

    return "\n".join(lines)


def format_interface_chain_card(data: Dict[str, Any]) -> str:
    """Render get_catia_interface_chain payload as a compact multi-hop path & signature card."""
    err = _card_error_or_none(data)
    if err:
        return err

    source = data.get("source") or data.get("from_interface") or "Application"
    target = data.get("target") or data.get("target_interface") or ""
    lines: List[str] = [f"# Interface Chain: {source} -> {target}"]

    _append_kv_bar(
        lines,
        [
            ("Hops", data.get("hops")),
            ("Route", data.get("route")),
        ],
    )

    if data.get("python_chain"):
        lines.append(f"Python: `{data['python_chain']}`")

    steps = data.get("steps") or data.get("chain") or []
    if steps:
        lines.append(f"Steps({len(steps)}):")
        hop_idx = 0
        for st in steps:
            if not isinstance(st, dict):
                lines.append(f"  - {st}")
                continue
            kind = str(st.get("kind") or "")
            frm = st.get("from") or ""
            via = st.get("via") or ""
            to = st.get("to") or ""
            if kind == "subtype_cast":
                lines.append(f"  - [cast] {frm} {via} -> {to}".replace("  ->", " ->"))
                continue
            hop_idx += 1
            kind_tag = f" ({kind})" if kind else ""
            step_line = f"  {hop_idx}. `{frm}.{via}` -> `{to}`{kind_tag}"
            sig = st.get("sig") or st.get("signature")
            if sig:
                step_line += f" | {sig}"
            py_call = st.get("py") or st.get("pywin32_call")
            if not py_call and isinstance(st.get("python_mapping"), dict):
                py_call = st["python_mapping"].get("pywin32_call")
            if py_call:
                step_line += f" | py: {py_call}"
            if st.get("description"):
                step_line += f" — {sanitize_doc_text(st['description'], max_chars=120)}"
            lines.append(step_line)
            pw = st.get("pitfall_warning")
            if isinstance(pw, dict):
                lines.append(f"     !CAVEAT[{pw.get('severity', 'WARN')}]: {pw.get('summary', '')}")
                if pw.get("safe_pattern"):
                    lines.append(f"     Safe: {pw['safe_pattern']}")
    elif data.get("hops") == 0:
        lines.append("Source and target refer to the same interface (0 hops).")

    tp = data.get("terminal_pitfall")
    if isinstance(tp, dict):
        lines.append(f"!TerminalCaveat[{tp.get('severity', 'WARN')}]: {tp.get('summary', '')}")
        if tp.get("safe_pattern"):
            lines.append(f"Safe: {tp['safe_pattern']}")

    if data.get("hint"):
        lines.append(f"\n> Hint: {data['hint']}")
    return "\n".join(lines)


__all__ = [
    "format_member_signature",
    "_format_match_count",
    "format_interface_card",
    "_card_error_or_none",
    "_append_kv_bar",
    "_append_code_entries",
    "format_usecases_card",
    "format_recipes_card",
    "format_enum_card",
    "format_search_syntax_card",
    "format_search_api_card",
    "format_script_verification_card",
    "format_session_info_card",
    "format_interface_chain_card",
]
