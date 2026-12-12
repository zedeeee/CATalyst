"""
Static Implementation Caveat Miner for CATalyst.
Scans parsed CHM member descriptions (<dl><dd>), official documentation warnings,
and doc_api_links sample code for contract discrepancy clues (e.g. path vs folder,
batch-only methods, silent no-ops, inline commented workarounds).
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

_DESC_CAVEAT_RULES: List[Tuple[str, re.Pattern[str], str]] = [
    (
        "FOLDER_PATH_CONTRACT",
        re.compile(r"\bpath of the folder\b|\bfolder where\b|Ex\s*:\s*[A-Za-z]:\\[^.\n]*\\", re.IGNORECASE),
        "Documentation requires a folder path (often with trailing separator), not a filename.",
    ),
    (
        "BATCH_MODE_ONLY",
        re.compile(r"\bBatch Mode\b|\bbatch only\b|\bCNEXT\s*-batch\b", re.IGNORECASE),
        "Method involves CATIA Batch Mode constraints.",
    ),
    (
        "SILENT_NOOP_BEHAVIOR",
        re.compile(r"\bdoes nothing if\b|\bno effect if\b|\bsilently\b", re.IGNORECASE),
        "Method may silently no-op without raising an exception under invalid preconditions.",
    ),
    (
        "STRICT_PRECONDITION",
        re.compile(
            r"\b(?:only available (?:if|when|in|for|with)|not supported|deprecated|obsolete|"
            r"cannot be called|must be called (?:before|after)|"
            r"must be (?:active|loaded|opened|in design mode|updated|set before|created before)|"
            r"has to be (?:active|loaded|opened|called|set before)|"
            r"fails? if|will fail)\b",
            re.IGNORECASE,
        ),
        "Member documentation specifies explicit runtime preconditions or deprecation.",
    ),
]

_INLINE_WORKAROUND_RE = re.compile(r"\)\s*'\s*[&+]|[A-Za-z0-9_]+\.[A-Za-z0-9_]+\([^)]*\)\s*'\s*(?:todo|fixme|bug|hack|note|&)", re.IGNORECASE)


def mine_all_caveats(
    conn: sqlite3.Connection,
    docs_conn: Optional[sqlite3.Connection] = None,
) -> List[Dict[str, Any]]:
    """
    Mine implementation caveats from an open core catalyst.db connection (methods + properties
    descriptions & optional official_note) and an optional catalyst_docs.db connection.
    Intended for direct reuse by builder.py when populating `method_caveats`.
    """
    candidates: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str, str]] = set()
    cur = conn.cursor()

    def _record(
        iface: str,
        member: str,
        member_kind: str,
        signal_source: str,
        category: str,
        rationale: str,
        evidence: str,
    ) -> None:
        key = (iface.lower(), member.lower(), category)
        if key not in seen:
            seen.add(key)
            candidates.append({
                "interface": iface,
                "member": member,
                "member_kind": member_kind,
                "signal_source": signal_source,
                "category": category,
                "rationale": rationale,
                "evidence": (evidence or "")[:300],
            })

    # 1a. Scan method descriptions (and optional official_note) in catalyst.db
    meth_cols = {r[1] for r in cur.execute("PRAGMA table_info(methods)").fetchall()}
    if "description" in meth_cols:
        has_meth_note = "official_note" in meth_cols
        note_expr = "COALESCE(official_note, '')" if has_meth_note else "''"
        for iface, m_name, decl, desc, params_json, off_note in cur.execute(
            f"SELECT interface_name, name, declared_in, COALESCE(description, ''), COALESCE(params_json, '[]'), {note_expr} "
            f"FROM methods WHERE declared_in = interface_name AND (length(description) > 0 OR length({note_expr}) > 0)"
        ).fetchall():
            full_text = desc
            if off_note:
                full_text = f"{full_text} {off_note}".strip()
            try:
                for p in json.loads(params_json):
                    if isinstance(p, dict) and p.get("description"):
                        full_text += " " + p["description"]
            except Exception:
                pass

            for cat, pat, rationale in _DESC_CAVEAT_RULES:
                if pat.search(full_text):
                    _record(iface, m_name, "method", "chm_member_doc", cat, rationale, off_note or desc)
            if off_note and off_note.strip():
                _record(
                    iface,
                    m_name,
                    "method",
                    "chm_official_note",
                    "OFFICIAL_NOTE",
                    "Official documentation highlights an explicit caveat/note for this method.",
                    off_note.strip(),
                )

    # 1b. Scan property descriptions (and optional official_note) in catalyst.db
    prop_cols = {r[1] for r in cur.execute("PRAGMA table_info(properties)").fetchall()}
    if "description" in prop_cols:
        has_prop_note = "official_note" in prop_cols
        note_expr = "COALESCE(official_note, '')" if has_prop_note else "''"
        for iface, p_name, decl, desc, off_note in cur.execute(
            f"SELECT interface_name, name, declared_in, COALESCE(description, ''), {note_expr} "
            f"FROM properties WHERE declared_in = interface_name AND (length(description) > 0 OR length({note_expr}) > 0)"
        ).fetchall():
            full_text = f"{desc} {off_note}".strip()
            for cat, pat, rationale in _DESC_CAVEAT_RULES:
                if pat.search(full_text):
                    _record(iface, p_name, "property", "chm_property_doc", cat, rationale, off_note or desc)
            if off_note and off_note.strip():
                _record(
                    iface,
                    p_name,
                    "property",
                    "chm_official_note",
                    "OFFICIAL_NOTE",
                    "Official documentation highlights an explicit caveat/note for this property.",
                    off_note.strip(),
                )

    # 2. Scan doc_api_links & official_note in catalyst_docs.db (if provided)
    if docs_conn is not None:
        dcur = docs_conn.cursor()
        has_links = (
            dcur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='doc_api_links'").fetchone()
            is not None
        )
        if has_links:
            for iface, m_name, ttype, rel_path, line_no, snip, note in dcur.execute(
                "SELECT interface_name, member_name, target_type, rel_path, line_no, code_snippet, COALESCE(official_note, '') "
                "FROM doc_api_links"
            ).fetchall():
                src_ref = f"{ttype}:{rel_path}#L{line_no}"
                if _INLINE_WORKAROUND_RE.search(snip):
                    _record(
                        iface,
                        m_name,
                        "method",
                        src_ref,
                        "INLINE_WORKAROUND_COMMENT",
                        "Sample or doc code contains inline commented workaround right after method call.",
                        snip,
                    )

                if any(k in m_name.lower() or k in snip.lower() for k in ("folder", "path", "icon", "dir")):
                    if re.search(r"(?:ssep|\\['\"]\s*)\)", snip, re.IGNORECASE):
                        _record(
                            iface,
                            m_name,
                            "method",
                            src_ref,
                            "SAMPLE_TRAILING_SEP",
                            "Sample passes path ending in folder separator.",
                            snip,
                        )

                if note and note.strip():
                    matched_rule = False
                    for cat, pat, rationale in _DESC_CAVEAT_RULES:
                        if pat.search(note):
                            matched_rule = True
                            _record(iface, m_name, "method", src_ref, cat, rationale, note.strip())
                    if not matched_rule:
                        _record(
                            iface,
                            m_name,
                            "method",
                            src_ref,
                            "OFFICIAL_NOTE",
                            "Official documentation page includes an explicit warning/note for this member.",
                            note.strip(),
                        )

    return candidates


class CaveatMiner:
    """Extracts candidate implementation caveats directly from catalyst.db and catalyst_docs.db."""

    def __init__(
        self,
        core_db_path: Optional[Path | str] = None,
        docs_db_path: Optional[Path | str] = None,
    ) -> None:
        self.core_db_path = Path(core_db_path) if core_db_path else (PROJECT_ROOT / "dist" / "catalyst.db")
        self.docs_db_path = Path(docs_db_path) if docs_db_path else (PROJECT_ROOT / "dist" / "local" / "catalyst_docs.db")

    def mine_caveats(self, output_path: Optional[Path | str] = None) -> List[Dict[str, Any]]:
        if not self.core_db_path.exists():
            raise FileNotFoundError(f"Core DB not found: {self.core_db_path}")

        core_conn = sqlite3.connect(str(self.core_db_path))
        docs_conn: Optional[sqlite3.Connection] = None
        try:
            if self.docs_db_path.exists():
                docs_conn = sqlite3.connect(str(self.docs_db_path))
            candidates = mine_all_caveats(core_conn, docs_conn=docs_conn)
        finally:
            core_conn.close()
            if docs_conn is not None:
                docs_conn.close()

        if output_path is not None:
            out_file = Path(output_path)
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_text(json.dumps(candidates, indent=2, ensure_ascii=False), encoding="utf-8")

        return candidates


if __name__ == "__main__":
    out = PROJECT_ROOT / "dist" / "local" / "extracted_caveats.json"
    cands = CaveatMiner().mine_caveats(output_path=out)
    print(f"Mined {len(cands)} caveat candidates -> {out}")
