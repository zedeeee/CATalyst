"""
Doc & Sample Code Linkage Builder for CATalyst.
Extracts method and property invocation linkages from official samples and documentation pages,
using IDL return-type propagation across chained calls and prose-noise filtering,
building a fast reverse-index table `doc_api_links` inside `catalyst_docs.db`.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

# Common COM variable prefixes in Dassault sample scripts
_PREFIX_STRIP_RE = re.compile(r"^(?:o|my|the|curr|current|new|sub|target|active)", re.IGNORECASE)
_DIM_VAR_RE = re.compile(r"\bDim\s+([A-Za-z0-9_]+)\s+As\s+([A-Za-z0-9_]+)\b", re.IGNORECASE)
_ASSIGN_RE = re.compile(
    r"^\s*(?:Set\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$",
    re.IGNORECASE,
)
_CHAIN_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*(?:\s*(?:\([^()]*\))?\s*\.\s*[A-Za-z_][A-Za-z0-9_]*(?:\s*\([^()]*\))?)+)"
)
_SEGMENT_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?:\s*\(([^()]*)\))?")
_PROC_BOUNDARY_RE = re.compile(
    r"^\s*(?:(?:Public|Private)\s+)?(?:Sub|Function|Property\s+(?:Get|Let|Set))\b"
    r"|^\s*End\s+(?:Sub|Function|Property)\b",
    re.IGNORECASE,
)
_WITH_START_RE = re.compile(r"^\s*With\s+(.+?)\s*$", re.IGNORECASE)
_WITH_END_RE = re.compile(r"^\s*End\s+With\b", re.IGNORECASE)
_LEADING_DOT_RE = re.compile(r"(?<![A-Za-z0-9_)\]])\.(?=[A-Za-z_])")
_WITH_PLACEHOLDER = "__catalyst_with_target__"

# Common file extensions & non-code dots to avoid mistaking prose/filenames for COM calls
_NON_CODE_EXTENSIONS = {
    "htm", "html", "txt", "csv", "xml", "jpg", "jpeg", "gif", "png", "bmp", "svg",
    "catpart", "catproduct", "catmaterial", "catdrawing", "catscript", "catvbs", "catfct",
    "catnls", "catsettings", "catprocess", "catanalysis", "catalog", "xls", "xlsx",
    "doc", "docx", "pdf", "exe", "dll", "zip", "cgr", "igs", "iges", "stp", "step",
    "stl", "vrml", "wrl", "bas", "cls", "frm", "py", "json", "md", "com", "org",
}
_PROSE_ABBREV_RE = re.compile(r"\b(?:e\.g|i\.e|vs|etc|fig|no|vol)\b", re.IGNORECASE)
_CODE_LINE_HINT_RE = re.compile(
    r"(?:"
    r"^\s*(?:Dim|Sub|Function|Call|Const|Public|Private|Option\s+Explicit|End\s+(?:Sub|Function|If|With|Select))\b"
    r"|^\s*Set\s+[A-Za-z_][A-Za-z0-9_]*\s*="
    r"|^\s*For\s+(?:Each\s+)?[A-Za-z_][A-Za-z0-9_]*\s+(?:=|In\b)"
    r"|^\s*If\b.*\bThen\b"
    r"|^\s*With\s+[A-Za-z_.][A-Za-z0-9_.()]*\s*$"
    r"|^\s*(?:While|Do\s+(?:While|Until))\b"
    r"|(?:^|[\s;])[A-Za-z_.][A-Za-z0-9_.]*\s*=\s*\S"
    r"|[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*\s*(?:\(|\")"
    r"|\bCATIA\.[A-Za-z_]"
    r")",
    re.IGNORECASE,
)

_STREAM_FETCH_SIZE = 200
_INSERT_BATCH_SIZE = 2000

# High-collision generic COM member names that must not bind blindly via Rule C unique lookup
_AMBIGUOUS_MEMBERS = {
    "name", "count", "item", "parent", "application", "add", "remove",
    "get", "set", "value", "type", "open", "close", "save", "update",
    "clear", "write", "read", "copy", "paste", "delete", "refresh",
}

# Specialized document-type literal hints inside Documents.Add("...") or .Open("....CATPart")
_DOC_TYPE_LITERALS = {
    "part": "PartDocument",
    "product": "ProductDocument",
    "drawing": "DrawingDocument",
    "material": "MaterialDocument",
    "catalogdocument": "CatalogDocument",
    "analysis": "AnalysisDocument",
    "process": "ProcessDocument",
    "catpart": "PartDocument",
    "catproduct": "ProductDocument",
    "catdrawing": "DrawingDocument",
    "catmaterial": "MaterialDocument",
    "catalog": "CatalogDocument",
    "catanalysis": "AnalysisDocument",
}


def _strip_inline_comment(line: str) -> str:
    """Strip VBScript single-quote comment outside double quotes."""
    in_quotes = False
    for i, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "'" and not in_quotes:
            return line[:i]
    return line


class LinkageBuilder:
    """Builds reverse index mapping Interface.Member -> official docs and sample code."""

    def __init__(
        self,
        core_db_path: Optional[Path | str] = None,
        docs_db_path: Optional[Path | str] = None,
    ) -> None:
        self.core_db_path = Path(core_db_path) if core_db_path else (PROJECT_ROOT / "dist" / "catalyst.db")
        self.docs_db_path = Path(docs_db_path) if docs_db_path else (PROJECT_ROOT / "dist" / "local" / "catalyst_docs.db")

    def _load_core_catalogue(self, core_conn: sqlite3.Connection) -> Tuple[
        Dict[str, str],                           # iface_lower -> canonical
        Dict[str, Set[str]],                      # member_lower -> set of canonical ifaces
        Dict[str, Set[str]],                      # member_lower -> set of canonical declared_in ifaces
        Dict[Tuple[str, str], str],               # (iface_lower, member_lower) -> canonical member
        Dict[Tuple[str, str], str],               # (iface_lower, member_lower) -> return interface canonical
    ]:
        cur = core_conn.cursor()
        interfaces: Dict[str, str] = {}
        for (name,) in cur.execute("SELECT name FROM interfaces"):
            interfaces[name.lower()] = name

        member_to_ifaces: Dict[str, Set[str]] = {}
        member_declared_in: Dict[str, Set[str]] = {}
        canonical_members: Dict[Tuple[str, str], str] = {}
        member_return_types: Dict[Tuple[str, str], str] = {}

        prop_cols = {row[1] for row in cur.execute("PRAGMA table_info(properties)").fetchall()}
        prop_decl_expr = "declared_in" if "declared_in" in prop_cols else "interface_name"
        for iface, p_name, p_type, decl_in in cur.execute(
            f"SELECT interface_name, name, type, {prop_decl_expr} FROM properties"
        ):
            canon_iface = interfaces.get(iface.lower(), iface)
            canon_decl = interfaces.get((decl_in or iface).lower(), decl_in or canon_iface)
            p_low = p_name.lower()
            member_to_ifaces.setdefault(p_low, set()).add(canon_iface)
            member_declared_in.setdefault(p_low, set()).add(canon_decl)
            canonical_members[(iface.lower(), p_low)] = p_name

            # Refine Factory/Document properties whose property name matches concrete interface
            refined = interfaces.get(p_low)
            base_ret = interfaces.get((p_type or "").lower())
            if refined and base_ret and base_ret.lower() in ("factory", "document"):
                member_return_types[(iface.lower(), p_low)] = refined
            elif base_ret:
                member_return_types[(iface.lower(), p_low)] = base_ret

        meth_cols = {row[1] for row in cur.execute("PRAGMA table_info(methods)").fetchall()}
        meth_decl_expr = "declared_in" if "declared_in" in meth_cols else "interface_name"
        for iface, m_name, r_type, decl_in in cur.execute(
            f"SELECT interface_name, name, return_type, {meth_decl_expr} FROM methods"
        ):
            canon_iface = interfaces.get(iface.lower(), iface)
            canon_decl = interfaces.get((decl_in or iface).lower(), decl_in or canon_iface)
            m_low = m_name.lower()
            member_to_ifaces.setdefault(m_low, set()).add(canon_iface)
            member_declared_in.setdefault(m_low, set()).add(canon_decl)
            canonical_members[(iface.lower(), m_low)] = m_name
            ret_canon = interfaces.get((r_type or "").lower())
            if ret_canon:
                member_return_types[(iface.lower(), m_low)] = ret_canon

        return interfaces, member_to_ifaces, member_declared_in, canonical_members, member_return_types

    @staticmethod
    def _infer_doc_subtype_from_args(args_text: Optional[str]) -> Optional[str]:
        if not args_text:
            return None
        low = args_text.lower()
        for key, doc_iface in _DOC_TYPE_LITERALS.items():
            if key in low:
                return doc_iface
        return None

    def _resolve_root_iface(
        self,
        base_name: str,
        var_types: Dict[str, str],
        interfaces: Dict[str, str],
        with_iface: Optional[str] = None,
    ) -> Optional[str]:
        base_low = base_name.lower()
        if base_low == _WITH_PLACEHOLDER:
            return with_iface
        curr_iface = var_types.get(base_low)
        if not curr_iface:
            stripped = _PREFIX_STRIP_RE.sub("", base_low)
            if stripped in interfaces:
                curr_iface = interfaces[stripped]
        return curr_iface

    def _eval_chains_in_expr(
        self,
        expr: str,
        idx: int,
        clean_line: str,
        var_types: Dict[str, str],
        with_iface: Optional[str],
        interfaces: Dict[str, str],
        member_to_ifaces: Dict[str, Set[str]],
        member_declared_in: Dict[str, Set[str]],
        canonical_members: Dict[Tuple[str, str], str],
        member_return_types: Dict[Tuple[str, str], str],
        target_type: str,
        ref_id: str,
        rel_path: str,
        title: str,
        doc_note: Optional[str],
        seen_links: Set[Tuple[str, str, str, str, int]],
        links_out: List[Tuple[str, str, str, str, str, str, int, str, Optional[str]]],
    ) -> Optional[str]:
        eval_text = expr
        if with_iface:
            eval_text = _LEADING_DOT_RE.sub(f"{_WITH_PLACEHOLDER}.", eval_text)

        last_chain_type: Optional[str] = None
        for m_chain in _CHAIN_RE.finditer(eval_text):
            chain_str = m_chain.group(1)
            segments = _SEGMENT_RE.findall(chain_str)
            if len(segments) < 2:
                continue

            base_name, _ = segments[0]
            curr_iface = self._resolve_root_iface(base_name, var_types, interfaces, with_iface=with_iface)

            for seg_name, seg_args in segments[1:]:
                seg_low = seg_name.lower()
                if seg_low in _NON_CODE_EXTENSIONS:
                    curr_iface = None
                    break

                target_ifaces = member_to_ifaces.get(seg_low)
                if not target_ifaces:
                    curr_iface = None
                    continue

                matched_iface: Optional[str] = None
                if curr_iface and curr_iface in target_ifaces:
                    matched_iface = curr_iface
                elif not curr_iface and seg_low not in _AMBIGUOUS_MEMBERS:
                    if len(target_ifaces) == 1:
                        matched_iface = next(iter(target_ifaces))
                    else:
                        decl_set = member_declared_in.get(seg_low)
                        if decl_set and len(decl_set) == 1:
                            matched_iface = next(iter(decl_set))

                if matched_iface:
                    canon_member = canonical_members.get((matched_iface.lower(), seg_low), seg_name)
                    link_key = (matched_iface, canon_member, target_type, ref_id, idx)
                    if link_key not in seen_links:
                        seen_links.add(link_key)
                        links_out.append((
                            matched_iface,
                            canon_member,
                            target_type,
                            ref_id,
                            rel_path,
                            title,
                            idx,
                            clean_line[:400],
                            doc_note[:300] if doc_note else None,
                        ))

                    # Advance current type via return-type propagation
                    next_type = member_return_types.get((matched_iface.lower(), seg_low))
                    if next_type == "Document" and seg_low in ("add", "open", "newfrom", "item"):
                        sub_doc = self._infer_doc_subtype_from_args(seg_args)
                        if sub_doc and sub_doc.lower() in interfaces:
                            next_type = interfaces[sub_doc.lower()]
                    curr_iface = next_type
                else:
                    curr_iface = None

            if curr_iface:
                last_chain_type = curr_iface

        return last_chain_type

    def _scan_lines(
        self,
        lines: List[str],
        interfaces: Dict[str, str],
        member_to_ifaces: Dict[str, Set[str]],
        member_declared_in: Dict[str, Set[str]],
        canonical_members: Dict[Tuple[str, str], str],
        member_return_types: Dict[Tuple[str, str], str],
        target_type: str,
        ref_id: str,
        rel_path: str,
        title: str,
        doc_note: Optional[str],
        seen_links: Set[Tuple[str, str, str, str, int]],
        links_out: List[Tuple[str, str, str, str, str, str, int, str, Optional[str]]],
        require_code_hint: bool = False,
    ) -> None:
        def _initial_var_types() -> Dict[str, str]:
            return {"catia": "Application"} if "application" in interfaces else {}

        var_types: Dict[str, str] = _initial_var_types()
        with_stack: List[Optional[str]] = []

        for idx, raw_line in enumerate(lines, start=1):
            clean_line = raw_line.strip()
            if not clean_line or clean_line.startswith("'") or clean_line.startswith("//"):
                continue

            code_part = _strip_inline_comment(clean_line).strip()
            if not code_part:
                continue

            # Reset local variable & With scopes at VBScript Sub/Function/Property boundaries
            if _PROC_BOUNDARY_RE.match(code_part):
                var_types = _initial_var_types()
                with_stack.clear()
                continue

            # Collect explicit Dim declarations within current procedure scope
            dim_matched = False
            for m_dim in _DIM_VAR_RE.finditer(code_part):
                dim_matched = True
                v_name, type_name = m_dim.group(1).lower(), m_dim.group(2).lower()
                if type_name in interfaces:
                    var_types[v_name] = interfaces[type_name]
            if dim_matched and "=" not in code_part:
                continue

            # Track VBScript With ... End With scope stack
            if _WITH_END_RE.match(code_part):
                if with_stack:
                    with_stack.pop()
                continue

            m_with = _WITH_START_RE.match(code_part)
            if m_with:
                with_expr = m_with.group(1).strip()
                # Guard against English prose like "With this option..." in doc pages
                if not require_code_hint or _CODE_LINE_HINT_RE.search(code_part):
                    current_with = with_stack[-1] if with_stack else None
                    resolved_with = self._eval_chains_in_expr(
                        expr=with_expr,
                        idx=idx,
                        clean_line=clean_line,
                        var_types=var_types,
                        with_iface=current_with,
                        interfaces=interfaces,
                        member_to_ifaces=member_to_ifaces,
                        member_declared_in=member_declared_in,
                        canonical_members=canonical_members,
                        member_return_types=member_return_types,
                        target_type=target_type,
                        ref_id=ref_id,
                        rel_path=rel_path,
                        title=title,
                        doc_note=doc_note,
                        seen_links=seen_links,
                        links_out=links_out,
                    )
                    if not resolved_with and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", with_expr):
                        resolved_with = self._resolve_root_iface(
                            with_expr, var_types, interfaces, with_iface=current_with
                        )
                    with_stack.append(resolved_with)
                    continue

            if require_code_hint:
                if clean_line.startswith("#") or not _CODE_LINE_HINT_RE.search(clean_line):
                    continue
                if _PROSE_ABBREV_RE.search(clean_line):
                    continue

            current_with = with_stack[-1] if with_stack else None

            # Track assignment RHS type propagation first so sequential lines benefit
            assigned_lhs: Optional[str] = None
            eval_target = code_part
            m_assign = _ASSIGN_RE.match(code_part)
            if m_assign:
                assigned_lhs = m_assign.group(1).lower()
                eval_target = m_assign.group(2)

            last_chain_type = self._eval_chains_in_expr(
                expr=eval_target,
                idx=idx,
                clean_line=clean_line,
                var_types=var_types,
                with_iface=current_with,
                interfaces=interfaces,
                member_to_ifaces=member_to_ifaces,
                member_declared_in=member_declared_in,
                canonical_members=canonical_members,
                member_return_types=member_return_types,
                target_type=target_type,
                ref_id=ref_id,
                rel_path=rel_path,
                title=title,
                doc_note=doc_note,
                seen_links=seen_links,
                links_out=links_out,
            )

            # Propagate resolved RHS type to LHS variable if LHS wasn't strongly Dim'd to a concrete subtype
            if assigned_lhs and last_chain_type:
                existing = var_types.get(assigned_lhs)
                if not existing or existing in ("Document", "Factory", "AnyObject", "CATBaseDispatch"):
                    var_types[assigned_lhs] = last_chain_type

    def build_linkages(self) -> Dict[str, Any]:
        """
        Builds doc_api_links table inside docs_db using streaming cursor iteration and batched inserts.
        """
        start_time = time.time()
        if not self.core_db_path.exists():
            raise FileNotFoundError(f"Core DB not found at {self.core_db_path}")
        if not self.docs_db_path.exists():
            raise FileNotFoundError(f"Docs DB not found at {self.docs_db_path}")

        core_conn = sqlite3.connect(str(self.core_db_path))
        try:
            (
                interfaces,
                member_to_ifaces,
                member_declared_in,
                canonical_members,
                member_return_types,
            ) = self._load_core_catalogue(core_conn)
        finally:
            core_conn.close()

        docs_conn = sqlite3.connect(str(self.docs_db_path))
        try:
            write_cur = docs_conn.cursor()
            read_cur = docs_conn.cursor()

            write_cur.executescript("""
                DROP TABLE IF EXISTS doc_api_links;
                CREATE TABLE doc_api_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    interface_name TEXT NOT NULL,
                    member_name TEXT NOT NULL,
                    target_type TEXT NOT NULL,
                    ref_id TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    title TEXT,
                    line_no INTEGER DEFAULT 0,
                    code_snippet TEXT NOT NULL,
                    official_note TEXT
                );
                CREATE INDEX idx_api_links_lookup ON doc_api_links(interface_name, member_name);
                CREATE INDEX idx_api_links_ref ON doc_api_links(ref_id);
            """)

            insert_sql = (
                "INSERT INTO doc_api_links ("
                "  interface_name, member_name, target_type, ref_id, rel_path, title, line_no, code_snippet, official_note"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            )
            links_buffer: List[Tuple[str, str, str, str, str, str, int, str, Optional[str]]] = []
            seen_links: Set[Tuple[str, str, str, str, int]] = set()
            total_inserted = 0

            def _flush_buffer(force: bool = False) -> None:
                nonlocal total_inserted
                if links_buffer and (force or len(links_buffer) >= _INSERT_BATCH_SIZE):
                    write_cur.executemany(insert_sql, links_buffer)
                    total_inserted += len(links_buffer)
                    links_buffer.clear()

            # 1. Stream doc_samples (pure script files: CATScript, catvbs, bas, etc.)
            read_cur.execute(
                "SELECT sample_id, rel_path, filename, content FROM doc_samples "
                "WHERE is_binary = 0 AND content IS NOT NULL AND length(content) > 0"
            )
            while True:
                batch = read_cur.fetchmany(_STREAM_FETCH_SIZE)
                if not batch:
                    break
                for sample_id, rel_path, filename, content in batch:
                    self._scan_lines(
                        lines=content.splitlines(),
                        interfaces=interfaces,
                        member_to_ifaces=member_to_ifaces,
                        member_declared_in=member_declared_in,
                        canonical_members=canonical_members,
                        member_return_types=member_return_types,
                        target_type="sample",
                        ref_id=sample_id,
                        rel_path=rel_path,
                        title=filename,
                        doc_note=None,
                        seen_links=seen_links,
                        links_out=links_buffer,
                        require_code_hint=False,
                    )
                    _flush_buffer(force=False)

            # 2. Stream doc_pages (HTML documentation with prose-noise filter enabled)
            read_cur.execute(
                "SELECT doc_id, title, summary, warnings, body_text FROM doc_pages "
                "WHERE body_text IS NOT NULL AND length(body_text) > 0"
            )
            while True:
                batch = read_cur.fetchmany(_STREAM_FETCH_SIZE)
                if not batch:
                    break
                for doc_id, title, summary, warnings, body_text in batch:
                    doc_note = (warnings or "").strip() or (summary or "").strip() or None
                    self._scan_lines(
                        lines=body_text.splitlines(),
                        interfaces=interfaces,
                        member_to_ifaces=member_to_ifaces,
                        member_declared_in=member_declared_in,
                        canonical_members=canonical_members,
                        member_return_types=member_return_types,
                        target_type="doc",
                        ref_id=doc_id,
                        rel_path=doc_id,
                        title=title or doc_id,
                        doc_note=doc_note,
                        seen_links=seen_links,
                        links_out=links_buffer,
                        require_code_hint=True,
                    )
                    _flush_buffer(force=False)

            _flush_buffer(force=True)
            docs_conn.commit()

            write_cur.execute("SELECT COUNT(DISTINCT interface_name) FROM doc_api_links")
            linked_ifaces_count = write_cur.fetchone()[0]

            write_cur.execute("SELECT COUNT(DISTINCT member_name) FROM doc_api_links")
            linked_members_count = write_cur.fetchone()[0]

            write_cur.execute("SELECT COUNT(*) FROM doc_api_links WHERE target_type = 'sample'")
            sample_links_count = write_cur.fetchone()[0]

            write_cur.execute("SELECT COUNT(*) FROM doc_api_links WHERE target_type = 'doc'")
            doc_links_count = write_cur.fetchone()[0]
        finally:
            docs_conn.close()

        elapsed = round(time.time() - start_time, 2)

        return {
            "total_links": total_inserted,
            "linked_interfaces": linked_ifaces_count,
            "linked_members": linked_members_count,
            "sample_links": sample_links_count,
            "doc_links": doc_links_count,
            "elapsed_seconds": elapsed,
        }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    res = LinkageBuilder().build_linkages()
    print("Linkage rebuild complete:", res)
