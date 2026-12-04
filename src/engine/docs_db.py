"""
Offline Documentation Extension Engine for CATalyst (catalyst_docs.db).
Reads portable relative paths from catalyst_docs.db and resolves machine-local absolute paths
dynamically at runtime via CATALYST_DOC_ROOT / CATALYST_INSTALL_ROOT (configured in MCP env).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import quote

from src.engine.local_config import (
    classify_location_scheme,
    is_http_url,
    resolve_doc_root_location as _resolve_doc_root_5tier,
    resolve_install_root_location as _resolve_install_root_5tier,
)
from src.parser.docs_parser import BINARY_SAMPLE_EXTS, parse_catrsc_file

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def resolve_docs_db_path(db_path: Optional[Union[str, Path]] = None) -> Optional[Path]:
    """
    Resolve optional local catalyst_docs.db path:
    1. CATALYST_DOCS_DB_PATH environment variable
    2. Explicit db_path argument
    3. PROJECT_ROOT / dist / local / catalyst_docs.db
    4. CWD / dist / local / catalyst_docs.db
    5. PROJECT_ROOT / dist / catalyst_docs.db
    """
    candidates: List[Path] = []
    env_path = os.environ.get("CATALYST_DOCS_DB_PATH", "").strip()
    if env_path:
        candidates.append(Path(env_path))
    if db_path is not None:
        candidates.append(Path(db_path))

    cwd = Path.cwd()
    candidates.extend(
        [
            PROJECT_ROOT / "dist" / "local" / "catalyst_docs.db",
            cwd / "dist" / "local" / "catalyst_docs.db",
            PROJECT_ROOT / "dist" / "catalyst_docs.db",
        ]
    )

    seen = set()
    for cand in candidates:
        try:
            key = cand.resolve()
        except Exception:
            key = cand
        if key in seen:
            continue
        seen.add(key)
        if cand.exists() and cand.is_file():
            return cand.resolve()
    return None


def _join_portable_rel(base: Path, rel_path: str) -> Path:
    """Safely join a portable relative path (supporting '/' or '\\') onto a local OS base path."""
    parts = [p for p in (rel_path or "").replace("\\", "/").split("/") if p and p != "."]
    return base.joinpath(*parts) if parts else base


def _join_portable_url(base_url: str, rel_path: str) -> str:
    """Join a portable relative path onto an HTTP(S) base URL with safe per-segment encoding."""
    parts = [quote(p, safe="") for p in (rel_path or "").replace("\\", "/").split("/") if p and p != "."]
    clean_base = base_url.rstrip("/")
    return f"{clean_base}/{'/'.join(parts)}" if parts else clean_base


def _resolve_portable_target(
    base_root: Optional[Union[Path, str]],
    rel_path: str,
) -> Tuple[Dict[str, str], bool]:
    """
    Resolve a portable relative path against a local Path, SMB UNC Path, or HTTP(S) base URL.
    - HTTP(S) returns {'url': ...} without setting 'abs_path' (avoids misleading local file readers).
    - Local / SMB returns {'abs_path': ...} when reachable, gracefully returning ({}, False) on OSError.
    """
    if not base_root:
        return {}, False
    if isinstance(base_root, str) and is_http_url(base_root):
        return {"url": _join_portable_url(base_root, rel_path)}, True

    cand = _join_portable_rel(Path(base_root), rel_path)
    try:
        if cand.exists():
            return {"abs_path": str(cand)}, True
    except OSError:
        return {}, False
    return {}, False


def resolve_runtime_doc_root(meta: Dict[str, str]) -> Optional[Union[Path, str]]:
    """5-tier dynamic doc root resolution (MCP env -> dist/local/paths.json -> CATEnv -> default).
    Supports local directory (default), Samba UNC, or optional HTTP(S) base URL.
    """
    return _resolve_doc_root_5tier(
        release_hint=meta.get("catia_release", ""),
        legacy_meta_path=meta.get("doc_root", ""),
    )


def resolve_runtime_install_root(meta: Dict[str, str]) -> Optional[Union[Path, str]]:
    """5-tier dynamic install root resolution (MCP env -> dist/local/paths.json -> CATEnv -> default).
    Supports local directory (default), Samba UNC, or optional HTTP(S) base URL.
    """
    return _resolve_install_root_5tier(
        release_hint=meta.get("catia_release", ""),
        legacy_meta_path=meta.get("install_root", ""),
    )


from src.engine.text_utils import split_camel_case as _split_camel_case
from src.engine.synonyms import expand_bilingual_queries


def _format_fts_tokens(query: str, joiner: str = " AND ") -> str:
    """Convert raw query into safe FTS5 prefix MATCH syntax, preserving explicit OR."""
    raw = (query or "").strip()
    if not raw:
        return ""
    if " OR " in raw:
        parts = [p.strip() for p in raw.split(" OR ") if p.strip()]
        formatted = []
        for p in parts:
            sub = _format_fts_tokens(p, joiner=" AND ")
            if sub:
                formatted.append(f"({sub})")
        return " OR ".join(formatted)

    cleaned = re.sub(r'["\'\*\^\:\(\)\{\}\[\]\+\-\~\?\\/\.]+', " ", raw)
    tokens = [t.strip() for t in cleaned.split() if t.strip() and t.upper() not in {"AND", "OR", "NOT"}]
    if not tokens:
        return ""
    return joiner.join(f'"{t}"*' for t in tokens)


_DOC_TOC_CHAR_THRESHOLD = 2500


def _extract_sections_toc(body_text: str) -> List[Dict[str, Any]]:
    """Parse Markdown H1-H4 headings (outside fenced code blocks) into an indexed TOC."""
    if not body_text:
        return []
    lines = body_text.splitlines()
    raw_headings: List[Tuple[int, int, str]] = []
    in_fence = False
    for idx, ln in enumerate(lines):
        stripped = ln.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if m:
            raw_headings.append((idx, len(m.group(1)), m.group(2).strip()))

    toc: List[Dict[str, Any]] = []
    total = len(lines)
    for pos, (start_idx, level, title) in enumerate(raw_headings):
        next_start = raw_headings[pos + 1][0] if pos + 1 < len(raw_headings) else total
        # Section own block lines (until next heading of any level) vs hierarchical span
        hier_end = total
        for j in range(pos + 1, len(raw_headings)):
            if raw_headings[j][1] <= level:
                hier_end = raw_headings[j][0]
                break
        slice_text = "\n".join(lines[start_idx:hier_end]).strip()
        own_text = "\n".join(lines[start_idx:next_start]).strip()
        toc.append({
            "index": pos + 1,
            "level": level,
            "title": title,
            "line_start": start_idx + 1,
            "line_end": hier_end,
            "char_count": len(slice_text),
            "own_chars": len(own_text),
        })
    return toc


def _slice_doc_section(
    body_text: str,
    sections_toc: List[Dict[str, Any]],
    section: str,
) -> Tuple[str, bool, List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """
    Slice a Markdown body by '#N' section index or heading substring.
    Returns (sliced_body, matched, ambiguous_matches, selected_section).
    """
    lines = body_text.splitlines()
    sec_raw = (section or "").strip()
    if not sec_raw:
        return body_text, False, [], None

    # 1. Exact index selector: '#3' or '3'
    idx_match = re.match(r"^#?(\d+)$", sec_raw)
    if idx_match and sections_toc:
        target_idx = int(idx_match.group(1))
        for item in sections_toc:
            if item["index"] == target_idx:
                sliced = "\n".join(lines[item["line_start"] - 1 : item["line_end"]]).strip()
                return sliced, True, [], item
        return body_text, False, [], None

    # 2. Substring match across indexed headings (exact title prioritized)
    sec_low = sec_raw.lower()
    exact_hits = [s for s in sections_toc if s["title"].lower() == sec_low]
    hits = exact_hits if exact_hits else [s for s in sections_toc if sec_low in s["title"].lower()]
    if hits:
        chosen = hits[0]
        sliced = "\n".join(lines[chosen["line_start"] - 1 : chosen["line_end"]]).strip()
        ambiguous = hits if len(hits) > 1 else []
        return sliced, True, ambiguous, chosen

    return body_text, False, [], None


def _extract_lead_summary(body_text: str, max_chars: int = 520) -> str:
    """Extract concise opening paragraph(s) before the first subheading, breaking cleanly on sentence boundaries."""
    if not body_text:
        return ""
    lines = body_text.splitlines()
    lead_lines: List[str] = []
    skipped_h1 = False
    for ln in lines:
        s = ln.strip()
        if not skipped_h1 and re.match(r"^#\s+", s):
            skipped_h1 = True
            continue
        if skipped_h1 and re.match(r"^#{1,4}\s+", s):
            break
        if re.match(r"^#{2,4}\s+", s):
            break
        lead_lines.append(ln)
    full_lead = "\n".join(lead_lines).strip()
    if len(full_lead) <= max_chars:
        return full_lead

    window = full_lead[:max_chars]
    min_keep = int(max_chars * 0.45)
    cut_pos = 0
    for m in re.finditer(r"[.!?。](?=\s|$)|\n", window):
        end_idx = m.end()
        if end_idx >= min_keep:
            cut_pos = end_idx
    if cut_pos > 0:
        cut = window[:cut_pos].rstrip()
    else:
        cut = window.rsplit(" ", 1)[0].rstrip() or window.rstrip()

    rem = max(1, len(full_lead) - len(cut))
    return f'{cut}\n… (truncated, {rem} more chars -> pass view="full")'


class CatalystDocsDB:
    """Thread-safe read-only query engine over portable catalyst_docs.db."""

    def __init__(self, db_path: Optional[Union[str, Path]] = None) -> None:
        resolved = resolve_docs_db_path(db_path)
        if resolved is None:
            raise FileNotFoundError(
                "CATalyst offline docs database (catalyst_docs.db) not found. "
                "Build it locally with: `uv run python build_docs.py --doc-root <Bxxdoc> --install-root <Bxx>`."
            )
        self.db_path = resolved
        self._local = threading.local()
        self._catnls_lock = threading.Lock()
        self._catnls_ready = False

    @property
    def conn(self) -> sqlite3.Connection:
        conn_instance = getattr(self._local, "conn", None)
        if conn_instance is None:
            conn_instance = sqlite3.connect(self.db_path, check_same_thread=False)
            conn_instance.row_factory = sqlite3.Row
            self._local.conn = conn_instance
        return conn_instance

    def get_meta(self) -> Dict[str, str]:
        cur = self.conn.cursor()
        cur.execute("SELECT key, value FROM docs_meta")
        return {row["key"]: row["value"] for row in cur.fetchall()}

    def _has_column(self, table: str, column: str) -> bool:
        cur = self.conn.cursor()
        cur.execute(f"PRAGMA table_info({table})")
        return any(row["name"] == column for row in cur.fetchall())

    def search_docs(
        self,
        query: str,
        category: str = "all",
        module: str = "",
        solution: str = "",
        include_snippet: bool = True,
        limit: int = 10,
    ) -> Dict[str, Any]:
        """Full-text BM25 search across indexed CATIA V5 HTML documentation."""
        meta = self.get_meta()
        clamped = max(1, min(limit, 30))
        fts_and = _format_fts_tokens(query, joiner=" AND ")
        if not fts_and:
            return {
                "catia_release": meta.get("catia_release", "unknown"),
                "query": query,
                "total_matches": 0,
                "results": [],
            }

        cat_norm = (category or "all").strip().lower()
        mod_norm = (module or "").strip()
        sol_norm = (solution or "").strip()
        has_links = self._has_column("doc_pages", "linked_files_json")

        def _exec(match_expr: str) -> Tuple[List[sqlite3.Row], int]:
            where_parts = ["doc_pages_fts MATCH ?"]
            params: List[Any] = [match_expr]
            if cat_norm and cat_norm != "all":
                where_parts.append("p.category = ?")
                params.append(cat_norm)
            if mod_norm:
                where_parts.append("LOWER(p.module) LIKE LOWER(?)")
                params.append(f"%{mod_norm}%")
            if sol_norm:
                where_parts.append("LOWER(p.solution) LIKE LOWER(?)")
                params.append(f"%{sol_norm}%")

            where_sql = " AND ".join(where_parts)
            extra_cols = ", p.linked_files_json" if has_links else ""
            sql = f"""
                SELECT
                    p.doc_id,
                    p.module,
                    p.solution,
                    p.product_name,
                    p.category,
                    p.title,
                    p.options_anchors,
                    p.summary,
                    p.warnings,
                    p.images_json{extra_cols},
                    snippet(doc_pages_fts, 5, '', '', '...', 24) AS snippet,
                    (
                        bm25(doc_pages_fts, 10.0, 8.0, 8.0, 5.0, 4.0, 1.0)
                        + CASE WHEN p.doc_id LIKE '%Source%.htm' THEN 4.0 ELSE 0.0 END
                        + CASE WHEN p.category IN ('options', 'user_guide') THEN -1.5 ELSE 0.0 END
                    ) AS score
                FROM doc_pages_fts
                JOIN doc_pages p ON p.id = doc_pages_fts.rowid
                WHERE {where_sql}
                ORDER BY score ASC
                LIMIT ?
            """
            cur = self.conn.cursor()
            cur.execute(sql, params + [clamped])
            fetched = cur.fetchall()
            if len(fetched) < clamped:
                return fetched, len(fetched)
            cur.execute(
                f"SELECT COUNT(*) AS cnt FROM doc_pages_fts JOIN doc_pages p ON p.id = doc_pages_fts.rowid WHERE {where_sql}",
                params,
            )
            total_avail = int(cur.fetchone()["cnt"])
            return fetched, total_avail

        rows, total_avail = _exec(fts_and)
        fallback_used = False
        if not rows:
            camel_split = _split_camel_case(query)
            if camel_split != query:
                fts_camel = _format_fts_tokens(camel_split, joiner=" AND ")
                if fts_camel and fts_camel != fts_and:
                    rows, total_avail = _exec(fts_camel)
        if not rows and (" AND " in fts_and or _split_camel_case(query) != query):
            fts_or = _format_fts_tokens(_split_camel_case(query), joiner=" OR ")
            if fts_or:
                rows, total_avail = _exec(fts_or)
                fallback_used = bool(rows)
        if not rows:
            for alt_q in expand_bilingual_queries(query):
                alt_fts = _format_fts_tokens(alt_q, joiner=" AND ")
                if alt_fts:
                    rows, total_avail = _exec(alt_fts)
                    if rows:
                        fallback_used = True
                        break
                alt_or = _format_fts_tokens(alt_q, joiner=" OR ")
                if alt_or and alt_or != alt_fts:
                    rows, total_avail = _exec(alt_or)
                    if rows:
                        fallback_used = True
                        break

        results: List[Dict[str, Any]] = []
        for r in rows:
            imgs = json.loads(r["images_json"] or "[]")
            lfiles = json.loads(r["linked_files_json"] or "[]") if has_links else []
            warn_preview = (r["warnings"] or "").strip()
            if len(warn_preview) > 220:
                warn_preview = warn_preview[:220] + "..."
            raw_snip = re.sub(r"(?:^|\s)#+\s+", " ", (r["snippet"] or ""))
            clean_snip = re.sub(r"\s+", " ", raw_snip).strip()

            item: Dict[str, Any] = {
                "doc_id": r["doc_id"],
                "title": r["title"],
                "module": r["module"],
                "category": r["category"],
            }
            if include_snippet and clean_snip:
                item["snippet"] = clean_snip
            if r["product_name"] and r["product_name"] != r["module"]:
                item["product_name"] = r["product_name"]
            if r["solution"] and not (r["category"] == "automation_doc" and r["solution"] == "Automation Documentation"):
                item["solution"] = r["solution"]
            if r["options_anchors"]:
                item["options_anchors"] = r["options_anchors"]
            if r["summary"]:
                item["summary"] = r["summary"]
            if warn_preview:
                item["warnings_preview"] = warn_preview
            if imgs:
                item["image_count"] = len(imgs)
            if lfiles:
                item["linked_file_count"] = len(lfiles)
            results.append(item)

        out: Dict[str, Any] = {
            "catia_release": meta.get("catia_release", "unknown"),
            "query": query,
            "total_matches": len(results),
            "total_available": total_avail,
            "has_more": total_avail > len(results),
            "results": results,
        }
        if cat_norm != "all":
            out["category_filter"] = cat_norm
        if mod_norm:
            out["module_filter"] = mod_norm
        if fallback_used:
            out["or_fallback_used"] = True
        return out

    def get_doc_page(
        self,
        doc_id: str,
        section: str = "",
        view: str = "auto",
        include_images: Optional[bool] = None,
        max_chars: int = 12000,
        start_line: int = 0,
        end_line: int = 0,
    ) -> Optional[Dict[str, Any]]:
        """
        Retrieve a single official documentation page with progressive TOC distillation and lossless section slicing.
        view: 'auto' (TOC when long + multi-section, full when short), 'toc', 'full', 'warnings', or 'assets'.
        Resolves relative paths of HTML, images, and linked sample files against runtime CATALYST_DOC_ROOT.
        """
        meta = self.get_meta()
        norm_id = (doc_id or "").strip().replace("\\", "/")
        cur = self.conn.cursor()
        cur.execute("SELECT * FROM doc_pages WHERE doc_id = ?", (norm_id,))
        row = cur.fetchone()
        if not row:
            cur.execute("SELECT * FROM doc_pages WHERE LOWER(doc_id) LIKE LOWER(?) LIMIT 1", (f"%/{norm_id}",))
            row = cur.fetchone()
        if not row:
            return None

        row_dict = dict(row)
        raw_body = row_dict.get("body_text") or ""
        raw_warnings = (row_dict.get("warnings") or "").strip()
        raw_imgs = json.loads(row_dict.get("images_json") or "[]")
        raw_linked_docs = json.loads(row_dict.get("linked_docs_json") or "[]")
        raw_linked_files = json.loads(row_dict.get("linked_files_json") or "[]")

        sections_toc = _extract_sections_toc(raw_body)
        sec_filter = (section or "").strip()
        has_slice = bool(sec_filter or start_line > 0 or end_line > 0)
        view_norm = (view or "auto").strip().lower()
        if view_norm not in ("auto", "toc", "full", "warnings", "assets"):
            view_norm = "auto"

        if view_norm in ("warnings", "assets"):
            view_mode = view_norm
        elif view_norm == "toc" and not has_slice:
            view_mode = "toc"
        elif has_slice:
            view_mode = "section" if sec_filter else "lines"
        elif view_norm == "auto" and len(raw_body) > _DOC_TOC_CHAR_THRESHOLD and len(sections_toc) >= 3:
            view_mode = "toc"
        else:
            view_mode = "full"

        resolved_include_images = True if include_images is None else bool(include_images)

        body = raw_body
        section_matched = False
        ambiguous_matches: List[Dict[str, Any]] = []
        selected_section: Optional[Dict[str, Any]] = None
        if sec_filter and view_mode not in ("warnings", "assets"):
            body, section_matched, ambiguous_matches, selected_section = _slice_doc_section(
                raw_body, sections_toc, sec_filter
            )

        if (start_line > 0 or end_line > 0) and view_mode not in ("toc", "warnings", "assets"):
            lines = body.splitlines()
            s_idx = max(0, start_line - 1) if start_line > 0 else 0
            e_idx = end_line if end_line > 0 else len(lines)
            body = "\n".join(lines[s_idx:e_idx])

        truncated = False
        if view_mode == "toc":
            body = ""
        elif view_mode in ("warnings", "assets"):
            body = ""
        elif max_chars > 0 and len(body) > max_chars:
            omitted = len(body) - max_chars
            body = f"{body[:max_chars]}\n\n... [truncated {omitted} chars; pass section=... or larger max_chars]"
            truncated = True

        doc_root_loc = resolve_runtime_doc_root(meta)
        doc_scheme = classify_location_scheme(doc_root_loc)
        had_unreachable_target = False

        def _attach_target(rel_p: str) -> Dict[str, Any]:
            nonlocal had_unreachable_target
            entry: Dict[str, Any] = {"rel_path": rel_p}
            if doc_root_loc:
                resolved_fields, ok = _resolve_portable_target(doc_root_loc, rel_p)
                if ok:
                    entry.update(resolved_fields)
                else:
                    had_unreachable_target = True
            return entry

        warning_lines = [ln.strip() for ln in raw_warnings.splitlines() if ln.strip()]
        result: Dict[str, Any] = {
            "catia_release": meta.get("catia_release", "unknown"),
            "doc_root_resolved": str(doc_root_loc) if doc_root_loc else None,
            "doc_root_scheme": doc_scheme,
            "doc_id": row_dict["doc_id"],
            "title": row_dict["title"],
            "module": row_dict["module"],
            "solution": row_dict["solution"],
            "product_name": row_dict["product_name"],
            "category": row_dict["category"],
            "view_mode": view_mode,
            "body_chars": len(raw_body),
            "body_lines": len(raw_body.splitlines()) if raw_body else 0,
            "ix_keywords": row_dict.get("ix_keywords") or "",
            "options_anchors": row_dict.get("options_anchors") or "",
            "headings": row_dict.get("headings") or "",
            "summary": row_dict.get("summary") or "",
            "warnings": raw_warnings,
            "warnings_count": len(warning_lines),
            "images_count": len(raw_imgs),
            "linked_docs_count": len(raw_linked_docs),
            "linked_files_count": len(raw_linked_files),
            "section_filter": section or None,
            "section_matched": section_matched if sec_filter else None,
            "truncated": truncated,
            "body_text": body,
        }
        if sections_toc:
            result["sections_toc"] = sections_toc
        if view_mode == "toc":
            lead = _extract_lead_summary(raw_body)
            if lead:
                result["lead_summary"] = lead
        if selected_section:
            result["selected_section"] = selected_section
        if ambiguous_matches:
            result["section_ambiguous_matches"] = [
                {
                    "index": s["index"],
                    "title": s["title"],
                    "line_start": s["line_start"],
                    "line_end": s["line_end"],
                    "char_count": s["char_count"],
                }
                for s in ambiguous_matches
            ]

        if doc_root_loc:
            page_fields, page_ok = _resolve_portable_target(doc_root_loc, row_dict["doc_id"])
            if page_ok:
                result.update(page_fields)
            else:
                had_unreachable_target = True
        else:
            result["path_setup_hint"] = (
                "CATIA doc root not configured on this machine (abs_path/url omitted). "
                "Set CATALYST_DOC_ROOT in MCP env or run `uv run python build_docs.py --set-paths` "
                "to point to your local Bxxdoc directory (or optional SMB/HTTP prefix)."
            )

        if resolved_include_images and view_mode not in ("toc", "warnings"):
            result["images"] = [_attach_target(rel_img) for rel_img in raw_imgs]

        if raw_linked_docs and view_mode not in ("toc", "warnings"):
            result["linked_docs"] = raw_linked_docs

        if raw_linked_files and view_mode not in ("toc", "warnings"):
            resolved_files = []
            for rf in raw_linked_files:
                item = _attach_target(rf)
                ext = Path(rf).suffix.lower()
                item["ext"] = ext
                item["is_binary"] = ext in BINARY_SAMPLE_EXTS
                resolved_files.append(item)
            result["linked_files"] = resolved_files

        if doc_root_loc and had_unreachable_target and doc_scheme in ("local", "smb"):
            result["path_unreachable_hint"] = (
                f"Configured doc root ({doc_root_loc}) is currently unreachable or missing some assets; "
                "full-text content from catalyst_docs.db remains available."
            )

        return result

    def _ensure_catnls_kind_and_accelerators(self, meta: Dict[str, str], need_accelerators: bool = False) -> None:
        """
        Self-heal legacy catalyst_docs.db:
        1) Add and backfill `entry_kind` ('option'|'header'|'accelerator'|'ui') if missing.
        2) Incrementally ingest .Accelerator shortcuts from local *.CATRsc files if missing.
        """
        with self._catnls_lock:
            cur = self.conn.cursor()
            if not self._catnls_ready:
                if not self._has_column("catnls_entries", "entry_kind"):
                    cur.execute("ALTER TABLE catnls_entries ADD COLUMN entry_kind TEXT DEFAULT 'ui'")
                    cur.execute("CREATE INDEX IF NOT EXISTS idx_catnls_kind ON catnls_entries(entry_kind)")
                    cur.execute("UPDATE catnls_entries SET entry_kind = 'accelerator' WHERE LOWER(nls_key) LIKE '%.accelerator'")
                    cur.execute(
                        "UPDATE catnls_entries SET entry_kind = 'option' "
                        "WHERE entry_kind = 'ui' AND (is_option_file = 1 OR LOWER(nls_key) LIKE '%option%')"
                    )
                    cur.execute(
                        "UPDATE catnls_entries SET entry_kind = 'header' "
                        "WHERE entry_kind = 'ui' AND ("
                        "LOWER(file_stem) LIKE '%header' OR LOWER(file_stem) LIKE '%cmd' "
                        "OR LOWER(nls_key) LIKE '%.title' OR LOWER(nls_key) LIKE '%.help' "
                        "OR LOWER(nls_key) LIKE '%.shorthelp' OR LOWER(nls_key) LIKE '%.longhelp' "
                        "OR LOWER(nls_key) LIKE '%.undotitle')"
                    )
                    self.conn.commit()
                self._catnls_ready = True

            if need_accelerators:
                has_acc = cur.execute(
                    "SELECT 1 FROM catnls_entries WHERE entry_kind = 'accelerator' LIMIT 1"
                ).fetchone()
                if not has_acc:
                    install_root = resolve_runtime_install_root(meta)
                    if isinstance(install_root, Path):
                        msg_dir = install_root / "resources" / "msgcatalog"
                        if not msg_dir.exists() and list(install_root.glob("*.CATRsc")):
                            msg_dir = install_root
                        if msg_dir.exists():
                            rsc_rows = []
                            for fp in sorted(msg_dir.glob("*.CATRsc")):
                                rsc_rows.extend(parse_catrsc_file(fp))
                            if rsc_rows:
                                cur.executemany(
                                    "INSERT INTO catnls_entries (file_stem, nls_key, text, is_option_file, entry_kind) "
                                    "VALUES (?, ?, ?, ?, ?)",
                                    rsc_rows,
                                )
                                cur.execute("INSERT INTO catnls_fts(catnls_fts) VALUES('rebuild')")
                                self.conn.commit()

    def search_settings(
        self,
        query: str = "",
        nls_file: str = "",
        options_only: bool = True,
        scope: str = "all",
        include_related_docs: Optional[bool] = None,
        limit: int = 15,
    ) -> Dict[str, Any]:
        """
        Search CATNls/CATRsc catalog entries across scoped targets:
        - scope='all': default broad search (honors options_only)
        - scope='options': Tools>Options & .CATSettings keys (+ related_option_docs & XML hint)
        - scope='headers': GUI Command Header IDs (e.g. OpenInNewWnd, CATFileHeader) without Options noise
        - scope='accelerators': Keyboard shortcuts from *.CATRsc (e.g. Ctrl+N, Ctrl+O)
        """
        meta = self.get_meta()
        scope_norm = (scope or "all").strip().lower()
        if scope_norm not in ("all", "options", "headers", "accelerators"):
            scope_norm = "all"

        self._ensure_catnls_kind_and_accelerators(meta, need_accelerators=(scope_norm in ("accelerators", "all") and "+" in (query or "")))

        clamped = max(1, min(limit, 50))
        q = (query or "").strip()
        nf = (nls_file or "").strip()
        for ext_sfx in (".catnls", ".catrsc"):
            if nf.lower().endswith(ext_sfx):
                nf = nf[: -len(ext_sfx)]

        cur = self.conn.cursor()
        nls_rows: List[sqlite3.Row] = []
        total_nls_avail = 0

        def _exec_nls(select_sql: str, count_sql: str, q_params: List[Any], lim: int) -> Tuple[List[sqlite3.Row], int]:
            cur.execute(select_sql, q_params + [lim])
            fetched = cur.fetchall()
            if len(fetched) < lim:
                return fetched, len(fetched)
            cur.execute(count_sql, q_params)
            return fetched, int(cur.fetchone()[0])

        scope_clause = ""
        if scope_norm == "options":
            scope_clause = "c.entry_kind = 'option'"
        elif scope_norm == "headers":
            scope_clause = "c.entry_kind = 'header'"
        elif scope_norm == "accelerators":
            scope_clause = "c.entry_kind = 'accelerator'"
        elif options_only:
            scope_clause = "c.is_option_file = 1"

        if nf and not q:
            where_nf = ["LOWER(file_stem) LIKE LOWER(?)"]
            params_nf: List[Any] = [f"%{nf}%"]
            if scope_clause:
                where_nf.append(scope_clause.replace("c.", ""))
            where_nf_sql = " AND ".join(where_nf)
            nls_rows, total_nls_avail = _exec_nls(
                f"SELECT file_stem, nls_key, text, is_option_file, entry_kind FROM catnls_entries WHERE {where_nf_sql} ORDER BY id ASC LIMIT ?",
                f"SELECT COUNT(*) FROM catnls_entries WHERE {where_nf_sql}",
                params_nf,
                clamped,
            )
        elif q:
            fts_q = _format_fts_tokens(q, joiner=" AND ")
            if fts_q:
                where = ["catnls_fts MATCH ?"]
                params: List[Any] = [fts_q]
                if nf:
                    where.append("LOWER(c.file_stem) LIKE LOWER(?)")
                    params.append(f"%{nf}%")
                if scope_clause:
                    where.append(scope_clause)
                where_sql = " AND ".join(where)
                count_sql_fts = f"SELECT COUNT(*) FROM catnls_fts JOIN catnls_entries c ON c.id = catnls_fts.rowid WHERE {where_sql}"
                if scope_norm == "accelerators":
                    sql = f"""
                        SELECT c.file_stem, c.nls_key, c.text, c.is_option_file, c.entry_kind,
                               bm25(catnls_fts, 4.0, 6.0, 2.0) AS score
                        FROM catnls_fts
                        JOIN catnls_entries c ON c.id = catnls_fts.rowid
                        WHERE {where_sql}
                        ORDER BY CASE WHEN LOWER(c.text) = LOWER(?) THEN 0 ELSE 1 END, score ASC
                        LIMIT ?
                    """
                    cur.execute(sql, params + [q, clamped])
                    nls_rows = cur.fetchall()
                    if len(nls_rows) < clamped:
                        total_nls_avail = len(nls_rows)
                    else:
                        cur.execute(count_sql_fts, params)
                        total_nls_avail = int(cur.fetchone()[0])
                else:
                    sql = f"""
                        SELECT c.file_stem, c.nls_key, c.text, c.is_option_file, c.entry_kind,
                               bm25(catnls_fts, 4.0, 6.0, 2.0) AS score
                        FROM catnls_fts
                        JOIN catnls_entries c ON c.id = catnls_fts.rowid
                        WHERE {where_sql}
                        ORDER BY score ASC
                        LIMIT ?
                    """
                    nls_rows, total_nls_avail = _exec_nls(sql, count_sql_fts, params, clamped)

                if not nls_rows:
                    camel_q = _split_camel_case(q)
                    if camel_q != q:
                        fts_camel = _format_fts_tokens(camel_q, joiner=" AND ")
                        if fts_camel and fts_camel != fts_q:
                            camel_params = [fts_camel] + params[1:]
                            if scope_norm == "accelerators":
                                cur.execute(sql, camel_params + [q, clamped])
                                nls_rows = cur.fetchall()
                                total_nls_avail = len(nls_rows)
                                if len(nls_rows) >= clamped:
                                    cur.execute(count_sql_fts, camel_params)
                                    total_nls_avail = int(cur.fetchone()[0])
                            else:
                                nls_rows, total_nls_avail = _exec_nls(sql, count_sql_fts, camel_params, clamped)

                if not nls_rows and scope_norm == "all" and options_only:
                    where_relaxed = [w for w in where if w != "c.is_option_file = 1"]
                    where_rel_sql = " AND ".join(where_relaxed)
                    nls_rows, total_nls_avail = _exec_nls(
                        f"""
                        SELECT c.file_stem, c.nls_key, c.text, c.is_option_file, c.entry_kind,
                               bm25(catnls_fts, 4.0, 6.0, 2.0) AS score
                        FROM catnls_fts
                        JOIN catnls_entries c ON c.id = catnls_fts.rowid
                        WHERE {where_rel_sql}
                        ORDER BY score ASC
                        LIMIT ?
                        """,
                        f"SELECT COUNT(*) FROM catnls_fts JOIN catnls_entries c ON c.id = catnls_fts.rowid WHERE {where_rel_sql}",
                        params,
                        clamped,
                    )

                if not nls_rows and scope_norm == "accelerators":
                    where_like = ["(LOWER(c.text) LIKE LOWER(?) OR LOWER(c.nls_key) LIKE LOWER(?))"]
                    like_params: List[Any] = [f"%{q}%", f"%{q}%"]
                    if nf:
                        where_like.append("LOWER(c.file_stem) LIKE LOWER(?)")
                        like_params.append(f"%{nf}%")
                    where_like.append("c.entry_kind = 'accelerator'")
                    where_like_sql = " AND ".join(where_like)
                    nls_rows, total_nls_avail = _exec_nls(
                        f"SELECT c.file_stem, c.nls_key, c.text, c.is_option_file, c.entry_kind FROM catnls_entries c WHERE {where_like_sql} ORDER BY c.id ASC LIMIT ?",
                        f"SELECT COUNT(*) FROM catnls_entries c WHERE {where_like_sql}",
                        like_params,
                        clamped,
                    )

                if not nls_rows and scope_norm in ("all", "options"):
                    for alt_q in expand_bilingual_queries(q):
                        alt_fts = _format_fts_tokens(alt_q, joiner=" OR ")
                        if alt_fts:
                            nls_rows, total_nls_avail = _exec_nls(
                                """
                                SELECT c.file_stem, c.nls_key, c.text, c.is_option_file, c.entry_kind,
                                       bm25(catnls_fts, 4.0, 6.0, 2.0) AS score
                                FROM catnls_fts
                                JOIN catnls_entries c ON c.id = catnls_fts.rowid
                                WHERE catnls_fts MATCH ?
                                ORDER BY score ASC
                                LIMIT ?
                                """,
                                "SELECT COUNT(*) FROM catnls_fts WHERE catnls_fts MATCH ?",
                                [alt_fts],
                                clamped,
                            )
                            if nls_rows:
                                break

        show_related = include_related_docs if include_related_docs is not None else (scope_norm in ("all", "options"))
        related_docs: List[Dict[str, Any]] = []
        doc_query = q or nf
        if show_related and doc_query:
            doc_res = self.search_docs(doc_query, category="options", limit=5)
            related_docs = [
                {
                    "doc_id": d["doc_id"],
                    "title": d["title"],
                    "module": d["module"],
                    "options_anchors": d.get("options_anchors"),
                }
                for d in doc_res["results"]
            ]

        out: Dict[str, Any] = {
            "catia_release": meta.get("catia_release", "unknown"),
            "query": q,
            "scope": scope_norm,
            "nls_file_filter": nf or None,
            "total_nls_matches": len(nls_rows),
            "total_nls_available": total_nls_avail,
            "has_more": total_nls_avail > len(nls_rows),
            "nls_entries": [
                {
                    "file_stem": r["file_stem"],
                    "nls_key": r["nls_key"],
                    "text": r["text"],
                    "entry_kind": r["entry_kind"] if "entry_kind" in r.keys() else ("option" if r["is_option_file"] else "ui"),
                    "is_option_file": bool(r["is_option_file"]),
                }
                for r in nls_rows
            ],
        }
        if show_related:
            out["related_option_docs"] = related_docs
            out["xml_roundtrip_hint"] = (
                "For .CATSettings without COM SettingController, export/import via: "
                'CATSTART.exe -run "CATBatGenXMLSet.exe <OutDir> <RepoName>" / '
                'CATSTART.exe -run "CATBatImpXMLSet.exe <XmlFile>" '
                "(Note: DLNames.CATSettings requires CATSysDLExport)."
            )
        return out

    def search_samples(
        self,
        query: str = "",
        ext: str = "",
        module: str = "",
        source: str = "all",
        sample_id: str = "",
        include_content: bool = False,
        include_binary: bool = True,
        max_chars: int = 6000,
        start_line: int = 0,
        end_line: int = 0,
        limit: int = 10,
    ) -> Dict[str, Any]:
        """
        Search official CATIA V5 sample files (both text and binary CAD models).
        Supports targeted single-sample lookup via sample_id and line-range slicing (start_line/end_line).
        Returns portable rel_path plus dynamically resolved abs_path from CATALYST_DOC_ROOT / CATALYST_INSTALL_ROOT.
        """
        meta = self.get_meta()
        clamped = max(1, min(limit, 30))
        q = (query or "").strip()
        target_sample = (sample_id or "").strip().replace("\\", "/")
        ext_norm = (ext or "").strip().lower()
        if ext_norm and not ext_norm.startswith("."):
            ext_norm = f".{ext_norm}"
        mod_norm = (module or "").strip()
        src_norm = (source or "all").strip().lower()
        has_is_binary = self._has_column("doc_samples", "is_binary")

        cur = self.conn.cursor()
        where: List[str] = []
        params: List[Any] = []

        if target_sample:
            where.append("(s.sample_id = ? COLLATE NOCASE OR s.rel_path = ? COLLATE NOCASE)")
            params.extend([target_sample, target_sample])
            if not include_content:
                include_content = True
        elif q:
            fts_q = _format_fts_tokens(q, joiner=" AND ")
            if not fts_q:
                return {
                    "catia_release": meta.get("catia_release", "unknown"),
                    "query": q,
                    "total_matches": 0,
                    "total_available": 0,
                    "has_more": False,
                    "results": [],
                }
            where.append("doc_samples_fts MATCH ?")
            params.append(fts_q)

        if src_norm in ("doc_samples", "startup"):
            where.append("LOWER(s.source) = ?")
            params.append(src_norm)
        if ext_norm:
            where.append("LOWER(s.ext) = ?")
            params.append(ext_norm)
        if mod_norm:
            where.append("LOWER(s.module) LIKE LOWER(?)")
            params.append(f"%{mod_norm}%")
        if has_is_binary and not include_binary:
            where.append("s.is_binary = 0")

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        if q and not target_sample:
            sql = f"""
                SELECT s.*, bm25(doc_samples_fts, 4.0, 10.0, 6.0, 1.0) AS score
                FROM doc_samples_fts
                JOIN doc_samples s ON s.id = doc_samples_fts.rowid
                {where_sql}
                ORDER BY score ASC
                LIMIT ?
            """
            count_sql = f"SELECT COUNT(*) FROM doc_samples_fts JOIN doc_samples s ON s.id = doc_samples_fts.rowid {where_sql}"
        else:
            sql = f"SELECT s.* FROM doc_samples s {where_sql} ORDER BY s.sample_id ASC LIMIT ?"
            count_sql = f"SELECT COUNT(*) FROM doc_samples s {where_sql}"

        cur.execute(sql, params + [clamped])
        rows = cur.fetchall()
        if len(rows) < clamped:
            total_avail = len(rows)
        else:
            cur.execute(count_sql, params)
            total_avail = int(cur.fetchone()[0])

        doc_root_loc = resolve_runtime_doc_root(meta)
        install_root_loc = resolve_runtime_install_root(meta)
        doc_scheme = classify_location_scheme(doc_root_loc)
        install_scheme = classify_location_scheme(install_root_loc)
        had_unreachable = False

        results: List[Dict[str, Any]] = []
        for r in rows:
            rd = dict(r)
            is_bin = bool(rd.get("is_binary", 0))
            rel_path = rd["rel_path"]
            item: Dict[str, Any] = {
                "sample_id": rd["sample_id"],
                "source": rd["source"],
                "module": rd["module"],
                "filename": rd["filename"],
                "ext": rd["ext"],
                "rel_path": rel_path,
                "size_bytes": rd["size_bytes"],
                "is_binary": is_bin,
            }

            # Dynamically resolve local/SMB abs_path or HTTP(S) url from configured roots
            base_root = doc_root_loc if rd["source"] == "doc_samples" else install_root_loc
            if base_root:
                resolved_fields, ok = _resolve_portable_target(base_root, rel_path)
                if ok:
                    item.update(resolved_fields)
                else:
                    had_unreachable = True

            if not is_bin:
                raw_content = rd.get("content") or ""
                content_lines = raw_content.splitlines()
                item["total_lines"] = len(content_lines)
                item["total_chars"] = len(raw_content)
                if include_content:
                    content = raw_content
                    if start_line > 0 or end_line > 0:
                        s_idx = max(0, start_line - 1) if start_line > 0 else 0
                        e_idx = end_line if end_line > 0 else len(content_lines)
                        content = "\n".join(content_lines[s_idx:e_idx])
                    if max_chars > 0 and len(content) > max_chars:
                        content = f"{content[:max_chars]}\n... [truncated {len(content) - max_chars} chars]"
                    item["content"] = content
                else:
                    preview = content_lines[:5]
                    item["preview"] = "\n".join(preview)[:300]
            results.append(item)

        out: Dict[str, Any] = {
            "catia_release": meta.get("catia_release", "unknown"),
            "doc_root_resolved": str(doc_root_loc) if doc_root_loc else None,
            "doc_root_scheme": doc_scheme,
            "install_root_resolved": str(install_root_loc) if install_root_loc else None,
            "install_root_scheme": install_scheme,
            "query": target_sample or q,
            "total_matches": len(results),
            "total_available": total_avail,
            "has_more": total_avail > len(results),
            "results": results,
        }
        if not doc_root_loc and not install_root_loc:
            out["path_setup_hint"] = (
                "CATIA doc/install roots not configured on this machine (abs_path/url omitted). "
                "Set CATALYST_DOC_ROOT / CATALYST_INSTALL_ROOT in MCP env or save them via "
                "`uv run python build_docs.py --set-paths` (supports local path, SMB UNC, or HTTP(S) URL)."
            )
        elif had_unreachable:
            out["path_unreachable_hint"] = (
                "One or more configured local/SMB roots are currently unreachable; "
                "indexed sample metadata and text contents remain available."
            )
        return out

    def get_api_linkages(
        self,
        interface_name: str,
        member_name: Optional[str] = None,
        max_samples: int = 3,
        max_docs: int = 3,
    ) -> Dict[str, Any]:
        """
        Retrieves official sample scripts and documentation pages linked to this interface and/or member.
        Features self-healing: automatically builds doc_api_links if missing.
        """
        if not interface_name:
            return {"linked_official_docs": [], "linked_sample_scripts": []}

        conn = self.conn
        cur = conn.cursor()

        # Check if doc_api_links exists; if missing, trigger self-healing builder
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='doc_api_links'")
        if not cur.fetchone():
            try:
                from .linkage_builder import LinkageBuilder
                builder = LinkageBuilder(docs_db_path=self.db_path)
                builder.build_linkages()
            except Exception as e:
                logger.warning(f"Self-healing LinkageBuilder failed: {e}")
                return {"linked_official_docs": [], "linked_sample_scripts": []}

        canon_iface = interface_name.strip()
        canon_member = member_name.strip() if member_name else None

        meta = self.get_meta()
        doc_root_loc = resolve_runtime_doc_root(meta)
        install_root_loc = resolve_runtime_install_root(meta)

        # 1. Fetch sample links + true count
        s_lim = max(1, max_samples)
        if canon_member:
            cur.execute(
                "SELECT ref_id, rel_path, title, line_no, code_snippet FROM doc_api_links "
                "WHERE interface_name = ? COLLATE NOCASE AND member_name = ? COLLATE NOCASE AND target_type = 'sample' "
                "ORDER BY line_no LIMIT ?",
                (canon_iface, canon_member, s_lim),
            )
            sample_rows = cur.fetchall()
            if len(sample_rows) < s_lim:
                total_samples = len(sample_rows)
            else:
                cur.execute(
                    "SELECT COUNT(*) FROM doc_api_links "
                    "WHERE interface_name = ? COLLATE NOCASE AND member_name = ? COLLATE NOCASE AND target_type = 'sample'",
                    (canon_iface, canon_member),
                )
                total_samples = int(cur.fetchone()[0])
        else:
            cur.execute(
                "SELECT ref_id, rel_path, title, line_no, code_snippet FROM doc_api_links "
                "WHERE interface_name = ? COLLATE NOCASE AND target_type = 'sample' "
                "ORDER BY member_name, line_no LIMIT ?",
                (canon_iface, s_lim),
            )
            sample_rows = cur.fetchall()
            if len(sample_rows) < s_lim:
                total_samples = len(sample_rows)
            else:
                cur.execute(
                    "SELECT COUNT(*) FROM doc_api_links WHERE interface_name = ? COLLATE NOCASE AND target_type = 'sample'",
                    (canon_iface,),
                )
                total_samples = int(cur.fetchone()[0])

        linked_samples = []
        for row in sample_rows:
            ref_id, rel_path = row["ref_id"], row["rel_path"]
            title, line_no = row["title"], row["line_no"]
            code_snippet = (row["code_snippet"] or "").strip()
            entry: Dict[str, Any] = {
                "sample_id": ref_id,
                "file": rel_path,
                "line_no": line_no,
                "code_context": code_snippet,
            }
            fname = title or Path(rel_path).name
            if fname and not rel_path.endswith(fname):
                entry["filename"] = fname
            base_root = doc_root_loc if "doc_samples" in rel_path or "online" in rel_path else install_root_loc
            if base_root:
                resolved_fields, ok = _resolve_portable_target(base_root, rel_path)
                if ok:
                    entry.update(resolved_fields)
            linked_samples.append(entry)

        # 2. Fetch doc links + true count
        d_lim = max(1, max_docs)
        if canon_member:
            cur.execute(
                "SELECT ref_id, rel_path, title, line_no, code_snippet, official_note FROM doc_api_links "
                "WHERE interface_name = ? COLLATE NOCASE AND member_name = ? COLLATE NOCASE AND target_type = 'doc' "
                "ORDER BY line_no LIMIT ?",
                (canon_iface, canon_member, d_lim),
            )
            doc_rows = cur.fetchall()
            if len(doc_rows) < d_lim:
                total_docs = len(doc_rows)
            else:
                cur.execute(
                    "SELECT COUNT(*) FROM doc_api_links "
                    "WHERE interface_name = ? COLLATE NOCASE AND member_name = ? COLLATE NOCASE AND target_type = 'doc'",
                    (canon_iface, canon_member),
                )
                total_docs = int(cur.fetchone()[0])
        else:
            cur.execute(
                "SELECT ref_id, rel_path, title, line_no, code_snippet, official_note FROM doc_api_links "
                "WHERE interface_name = ? COLLATE NOCASE AND target_type = 'doc' "
                "ORDER BY member_name, line_no LIMIT ?",
                (canon_iface, d_lim),
            )
            doc_rows = cur.fetchall()
            if len(doc_rows) < d_lim:
                total_docs = len(doc_rows)
            else:
                cur.execute(
                    "SELECT COUNT(*) FROM doc_api_links WHERE interface_name = ? COLLATE NOCASE AND target_type = 'doc'",
                    (canon_iface,),
                )
                total_docs = int(cur.fetchone()[0])

        linked_docs = []
        for row in doc_rows:
            ref_id, rel_path = row["ref_id"], row["rel_path"]
            title, line_no = row["title"], row["line_no"]
            code_snippet = (row["code_snippet"] or "").strip()
            official_note = re.sub(r"\s+", " ", (row["official_note"] or "")).strip()
            entry = {
                "doc_id": ref_id,
                "title": title or ref_id,
                "line_no": line_no,
                "code_context": code_snippet,
            }
            if rel_path and rel_path != ref_id:
                entry["rel_path"] = rel_path
            if official_note:
                if not canon_member and len(official_note) > 120:
                    official_note = official_note[:120].rsplit(" ", 1)[0] + "..."
                entry["official_note"] = official_note
            if doc_root_loc:
                resolved_fields, ok = _resolve_portable_target(doc_root_loc, rel_path)
                if ok:
                    entry.update(resolved_fields)
            linked_docs.append(entry)

        return {
            "linked_official_docs": linked_docs,
            "total_linked_docs": total_docs,
            "linked_sample_scripts": linked_samples,
            "total_linked_samples": total_samples,
        }

