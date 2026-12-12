"""
Database Engine Module for CATalyst.
Provides a clean Python API over the generated SQLite database for fast retrieval.
"""

import os
import re
import json
import fnmatch
import sqlite3
import logging
import threading
from pathlib import Path
from typing import Dict, List, Optional, Any, Union, Set

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def _resolve_db_path(db_path: Optional[Union[str, Path]] = None) -> Path:
    """
    Resolves the SQLite database file path with multi-tier fallback detection:
    1. CATALYST_DB_PATH environment variable
    2. Explicit db_path passed to constructor
    3. PROJECT_ROOT / dist / catalyst.db
    4. CWD / dist / catalyst.db
    5. PROJECT_ROOT / catalyst.db
    6. CWD / catalyst.db
    """
    candidates: List[Path] = []

    env_path = os.environ.get("CATALYST_DB_PATH")
    if env_path:
        candidates.append(Path(env_path))

    if db_path is not None:
        candidates.append(Path(db_path))

    cwd = Path.cwd()
    candidates.extend([
        PROJECT_ROOT / "dist" / "catalyst.db",
        cwd / "dist" / "catalyst.db",
        PROJECT_ROOT / "catalyst.db",
        cwd / "catalyst.db",
    ])

    seen = set()
    unique_candidates: List[Path] = []
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except Exception:
            resolved = candidate
        if resolved not in seen:
            seen.add(resolved)
            unique_candidates.append(candidate)

    for candidate in unique_candidates:
        if candidate.exists() and candidate.is_file():
            return candidate.resolve()

    probed_str = "\n".join(f"  - {p.resolve() if hasattr(p, 'resolve') else p}" for p in unique_candidates)
    raise FileNotFoundError(
        f"CATalyst SQLite database not found. Probed paths:\n{probed_str}\n"
        "Please set CATALYST_DB_PATH or run `python build.py` to generate dist/catalyst.db."
    )


resolve_db_path = _resolve_db_path


from .search_grammar import get_search_grammar
from .pitfalls import get_method_pitfall
from .text_utils import expand_camel_tokens, split_camel_case
from .object_graph import ObjectGraph
from .synonyms import contains_cjk, expand_bilingual_queries
from .formatter import format_member_signature, sanitize_doc_text
from .sqlite_base import BaseSQLiteEngine, build_fts5_query, escape_like

_escape_like = escape_like

_BASE_NOISE_INTERFACES: Set[str] = {
    "anyobject",
    "catbasedispatch",
    "catbaseunknown",
    "idispatch",
    "iunknown",
}
_PRIMITIVE_IDL_TYPES: Set[str] = {
    "",
    "void",
    "boolean",
    "long",
    "double",
    "short",
    "float",
    "catbstr",
    "catvariant",
    "catsafearrayvariant",
    "anyobject",
    "reference",
    "catbasedispatch",
}


def _generate_python_method_hint(method_name: str, return_type: str, params: List[Dict[str, str]]) -> Optional[Dict[str, str]]:
    """
    Generates pywin32 Python COM calling convention hints for CATIA methods,
    specifically highlighting tuple return unpacking for [out] parameters and safe arrays.
    """
    hints = {}
    out_params = []
    in_params = []
    has_safearray = False

    for p in params:
        p_name = p.get("name", "")
        p_type = p.get("type", "")
        p_dir = (p.get("direction") or "").strip().lower()
        if p_type == "CATSafeArrayVariant" or "SafeArray" in p_type:
            has_safearray = True

        # In CATIA COM IDL:
        # - 'io*' ([in, out]) must remain in BOTH in_params and out_params
        # - 'o*' (pure [out]) is only returned in out_params
        is_inout = (p_dir == "inout") or (
            not p_dir and p_name.startswith("io") and len(p_name) > 2 and p_name[2].isupper()
        )
        is_out = (p_dir == "out") or (
            not p_dir and p_name.startswith("o") and len(p_name) > 1 and p_name[1].isupper()
        )

        if is_inout:
            in_params.append(p_name)
            out_params.append(p_name)
        elif is_out:
            out_params.append(p_name)
        else:
            in_params.append(p_name)

    if out_params:
        ret_clean = return_type.strip() if return_type and return_type.strip().lower() != "void" else ""
        if ret_clean:
            lhs = "result, " + ", ".join(out_params)
        elif len(out_params) == 1:
            lhs = out_params[0]
        else:
            lhs = f"({', '.join(out_params)})"

        in_args_str = ", ".join(in_params)
        hints["pywin32_call"] = f"{lhs} = obj.{method_name}({in_args_str})"
        hints["out_parameters"] = f"In Python (pywin32), out parameters ({', '.join(out_params)}) are returned as a tuple."

    if has_safearray:
        hints["safearray_note"] = "Parameters of type CATSafeArrayVariant must be passed as Python tuple/list (e.g. (x, y, z))."

    return hints if hints else None


def _format_fts_query(query_str: str, joiner: str = " AND ") -> str:
    """
    Sanitizes and formats a user search query into a valid SQLite FTS5 MATCH expression.
    Delegates to shared build_fts5_query helper.
    """
    return build_fts5_query(query_str, operator=joiner)


class CatalystDB(BaseSQLiteEngine):
    def __init__(self, db_path: Optional[Union[str, Path]] = None):
        super().__init__(_resolve_db_path(db_path))
        self._fts_lock = threading.Lock()
        self._fts_checked = False
        self._comm_fts_lock = threading.Lock()
        self._comm_fts_conn: Optional[sqlite3.Connection] = None
        self._comm_recipes_cache: List[Dict[str, Any]] = []
        self._comm_fts_sig: Optional[tuple] = None
        self._graph_lock = threading.Lock()
        self._object_graph: Optional[ObjectGraph] = None

    def _on_new_connection(self, conn: sqlite3.Connection) -> None:
        if not self._fts_checked:
            with self._fts_lock:
                if not self._fts_checked:
                    self._ensure_fts_indexes(conn)
                    self._fts_checked = True

    def _ensure_fts_indexes(self, conn: sqlite3.Connection):
        """
        Idempotently verifies and builds FTS5 virtual tables if missing or legacy.
        Allows legacy databases to automatically gain CamelCase + weighted BM25 search capabilities.
        """
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='usecases_fts'")
            has_usecases_fts = cursor.fetchone() is not None

            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='apis_fts'")
            has_apis_fts = cursor.fetchone() is not None
            has_modern_apis_fts = has_apis_fts and self._has_column("apis_fts", "camel_tokens", conn)

            if not has_usecases_fts:
                cursor.execute("""
                    CREATE VIRTUAL TABLE IF NOT EXISTS usecases_fts USING fts5(
                        id UNINDEXED,
                        interface_name,
                        title,
                        workbench,
                        tags,
                        context,
                        code,
                        tokenize = 'unicode61'
                    )
                """)
                cursor.execute("""
                    INSERT INTO usecases_fts (id, interface_name, title, workbench, tags, context, code)
                    SELECT id, interface_name, title, workbench, tags, context, code FROM usecases
                """)

            if not has_modern_apis_fts:
                if has_apis_fts:
                    cursor.execute("DROP TABLE IF EXISTS apis_fts")
                cursor.execute("""
                    CREATE VIRTUAL TABLE IF NOT EXISTS apis_fts USING fts5(
                        item_type,
                        name,
                        camel_tokens,
                        description,
                        framework,
                        parent_interface,
                        declared_in,
                        data_type,
                        readonly UNINDEXED,
                        is_inherited UNINDEXED,
                        tokenize = 'unicode61'
                    )
                """)
                has_prop_desc = self._has_column("properties", "description", conn)
                has_meth_desc = self._has_column("methods", "description", conn)
                has_meth_ret = self._has_column("methods", "returns_desc", conn)

                fts_rows = []
                for name, desc, fw in cursor.execute(
                    "SELECT name, COALESCE(description, ''), COALESCE(framework, '') FROM interfaces"
                ).fetchall():
                    fts_rows.append(("interface", name, expand_camel_tokens(name), desc, fw, "", name, "", 0, 0))

                for name, desc, vjson in cursor.execute(
                    "SELECT name, COALESCE(description, ''), COALESCE(values_json, '[]') FROM enums"
                ).fetchall():
                    try:
                        vnames = " ".join(v.get("name", "") for v in json.loads(vjson) if v.get("name"))
                    except Exception:
                        vnames = ""
                    tokens = f"{expand_camel_tokens(name)} {vnames}".strip()
                    fts_rows.append(("enum", name, tokens, desc, "", "", name, "", 0, 0))

                prop_desc_expr = "COALESCE(description, '')" if has_prop_desc else "''"
                for iface, name, ptype, ro, decl, desc in cursor.execute(
                    f"SELECT interface_name, name, COALESCE(type, ''), readonly, COALESCE(declared_in, ''), {prop_desc_expr} FROM properties"
                ).fetchall():
                    full_name = f"{iface}.{name}"
                    is_inh = 0 if (not decl or decl.lower() == iface.lower()) else 1
                    fts_rows.append(("property", full_name, expand_camel_tokens(name), desc, "", iface, decl, ptype, ro, is_inh))

                meth_desc_expr = "COALESCE(description, '')" if has_meth_desc else "''"
                meth_ret_expr = "COALESCE(returns_desc, '')" if has_meth_ret else "''"
                for iface, name, rtype, decl, desc, ret_desc in cursor.execute(
                    f"SELECT interface_name, name, COALESCE(return_type, ''), COALESCE(declared_in, ''), {meth_desc_expr}, {meth_ret_expr} FROM methods"
                ).fetchall():
                    full_name = f"{iface}.{name}"
                    full_desc = f"{desc} {ret_desc}".strip()
                    is_inh = 0 if (not decl or decl.lower() == iface.lower()) else 1
                    fts_rows.append(("method", full_name, expand_camel_tokens(name), full_desc, "", iface, decl, rtype, 0, is_inh))

                cursor.executemany(
                    "INSERT INTO apis_fts ("
                    "item_type, name, camel_tokens, description, framework, parent_interface, declared_in, data_type, readonly, is_inherited"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    fts_rows,
                )
            conn.commit()
        except sqlite3.OperationalError as e:
            logger.warning(f"FTS5 auto-initialization skipped due to SQLite operational error (e.g. readonly DB): {e}")
            try:
                conn.rollback()
            except Exception:
                pass
        except Exception as e:
            logger.warning(f"FTS5 auto-initialization skipped or unsupported: {e}")
            try:
                conn.rollback()
            except Exception:
                pass

    @staticmethod
    def _get_recipe_files() -> List[Path]:
        """
        Collect all recipe JSON files from built-in data/recipes/ plus any extra team directories
        configured via CATALYST_EXTRA_RECIPES_DIR (separated by os.pathsep).
        """
        dirs: List[Path] = []
        builtin_dir = PROJECT_ROOT / "data" / "recipes"
        if builtin_dir.exists() and builtin_dir.is_dir():
            dirs.append(builtin_dir)

        extra_env = os.environ.get("CATALYST_EXTRA_RECIPES_DIR", "").strip()
        if extra_env:
            for raw_dir in extra_env.split(os.pathsep):
                cleaned = raw_dir.strip()
                if not cleaned:
                    continue
                p = Path(cleaned)
                if p.exists() and p.is_dir():
                    dirs.append(p)

        seen_files: Set[Path] = set()
        files: List[Path] = []
        for d in dirs:
            for json_file in sorted(d.glob("*.json")):
                try:
                    resolved = json_file.resolve()
                except OSError:
                    resolved = json_file
                if resolved not in seen_files:
                    seen_files.add(resolved)
                    files.append(json_file)
        return files

    def _load_community_recipes(self) -> List[Dict[str, Any]]:
        """
        Dynamically loads community and extra team recipes from data/recipes/ and
        CATALYST_EXTRA_RECIPES_DIR on disk for hot-reloading without rebuilding catalyst.db.
        """
        files = self._get_recipe_files()
        if not files:
            return []

        recipes = []
        for json_file in files:
            try:
                with open(json_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        for item in data:
                            if not isinstance(item, dict):
                                continue
                            entry = {
                                "interface": item.get("interface_name", "General"),
                                "source": "community",
                                "title": item.get("title", ""),
                                "workbench": item.get("workbench", ""),
                                "tags": item.get("tags", ""),
                                "provenance": item.get("provenance", {"license": "MIT"}),
                                "context": item.get("description", ""),
                                "code": item.get("code", "")
                            }
                            recipes.append(entry)
            except Exception as e:
                logger.warning(f"Failed to load recipe file {json_file}: {e}")
        return recipes

    def get_interface(
        self,
        name: str,
        member_name: Optional[str] = None,
        include_usecases: bool = True,
        max_usecases: int = 3,
        detail: str = "full",
        include_base_members: bool = True,
        inline_enums: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Retrieves an interface by name with optional member filtering (supports exact,
        comma-separated, and '*'/'?' wildcards), base-member folding, and adaptive detail granularity.
        """
        if not name:
            return None
        cursor = self.conn.cursor()

        # 1. Fetch Interface metadata
        cursor.execute("SELECT * FROM interfaces WHERE name = ? COLLATE NOCASE", (name.strip(),))
        i_row = cursor.fetchone()
        if not i_row:
            return None

        canonical_name = i_row["name"]
        raw_member = (member_name or "").strip()
        member_patterns = [p.strip().lower() for p in raw_member.split(",") if p.strip()] if raw_member else []
        detail_norm = (detail or "full").strip().lower()
        if detail_norm == "auto":
            effective_detail = "full" if member_patterns else "compact"
        elif detail_norm in ("summary", "compact", "full"):
            effective_detail = detail_norm
        else:
            effective_detail = "full"

        def _matches_member(cand_name: str) -> bool:
            if not member_patterns:
                return True
            cand_low = cand_name.lower()
            for pat in member_patterns:
                if "*" in pat or "?" in pat:
                    if fnmatch.fnmatchcase(cand_low, pat):
                        return True
                elif cand_low == pat:
                    return True
            return False

        fold_base = (not include_base_members) and (not member_patterns) and (
            canonical_name.lower() not in _BASE_NOISE_INTERFACES
        )
        omitted_base_members: List[str] = []

        # 2. Fetch Properties once (eliminates redundant COUNT(*) query)
        cursor.execute("SELECT * FROM properties WHERE interface_name = ? COLLATE NOCASE ORDER BY name", (canonical_name,))
        all_prop_rows = cursor.fetchall()
        total_props = len(all_prop_rows)

        # 3. Fetch Methods once (eliminates redundant COUNT(*) query)
        cursor.execute("SELECT * FROM methods WHERE interface_name = ? COLLATE NOCASE ORDER BY name", (canonical_name,))
        all_method_rows = cursor.fetchall()
        total_methods = len(all_method_rows)

        iface_desc = i_row["description"] or ""
        if effective_detail != "full":
            iface_desc = sanitize_doc_text(iface_desc, max_chars=220)
        else:
            iface_desc = sanitize_doc_text(iface_desc)

        interface_data: Dict[str, Any] = {
            "name": canonical_name,
            "framework": i_row["framework"],
            "description": iface_desc,
            "inheritance_chain": json.loads(i_row["inheritance_chain"]) if i_row["inheritance_chain"] else [],
            "detail_mode": effective_detail,
            "member_filter_applied": bool(member_patterns),
            "total_properties": total_props,
            "total_methods": total_methods,
            "total_usecases": 0,
            "properties": [],
            "methods": [],
            "usecases": [],
        }

        # Optional auto-mined caveats from method_caveats table (never overwrites curated pitfall_warning)
        auto_caveats_map: Dict[tuple[str, str], List[Dict[str, Any]]] = {}
        if self._has_table("method_caveats"):
            try:
                cav_cols = {r[1] for r in cursor.execute("PRAGMA table_info(method_caveats)").fetchall()}
                iface_col = "interface_name" if "interface_name" in cav_cols else ("interface" if "interface" in cav_cols else "")
                mbr_col = "member_name" if "member_name" in cav_cols else ("member" if "member" in cav_cols else "")
                if iface_col and mbr_col:
                    target_ifaces = {canonical_name}
                    for p in all_prop_rows:
                        if p["declared_in"]:
                            target_ifaces.add(p["declared_in"])
                    for m in all_method_rows:
                        if m["declared_in"]:
                            target_ifaces.add(m["declared_in"])
                    placeholders = ",".join("?" for _ in target_ifaces)
                    cat_expr = "category" if "category" in cav_cols else "'' AS category"
                    rat_expr = "rationale" if "rationale" in cav_cols else "'' AS rationale"
                    ev_expr = "evidence" if "evidence" in cav_cols else "'' AS evidence"
                    src_expr = "signal_source" if "signal_source" in cav_cols else "'' AS signal_source"
                    cursor.execute(
                        f"SELECT {iface_col} AS iface, {mbr_col} AS mbr, {cat_expr}, {rat_expr}, {ev_expr}, {src_expr} "
                        f"FROM method_caveats WHERE {iface_col} COLLATE NOCASE IN ({placeholders})",
                        list(target_ifaces),
                    )
                    for crow in cursor.fetchall():
                        ckey = ((crow["iface"] or "").lower(), (crow["mbr"] or "").lower())
                        auto_caveats_map.setdefault(ckey, []).append({
                            "category": crow["category"] or "",
                            "rationale": crow["rationale"] or "",
                            "evidence": crow["evidence"] or "",
                            "signal_source": crow["signal_source"] or "",
                        })
            except Exception as e:
                logger.debug(f"Failed to query method_caveats for {canonical_name}: {e}")

        # Filter Properties
        raw_props: List[Dict[str, Any]] = []
        for p in all_prop_rows:
            p_name = p["name"]
            if not _matches_member(p_name):
                continue
            decl = p["declared_in"] or canonical_name
            if fold_base and decl.lower() in _BASE_NOISE_INTERFACES:
                omitted_base_members.append(p_name)
                continue
            prop_entry: Dict[str, Any] = {
                "name": p_name,
                "type": p["type"],
                "readonly": bool(p["readonly"]),
                "declared_in": decl,
            }
            if "description" in p.keys() and p["description"]:
                prop_entry["description"] = sanitize_doc_text(p["description"])
            p_caveats = auto_caveats_map.get((canonical_name.lower(), p_name.lower()))
            if not p_caveats and decl and decl.lower() != canonical_name.lower():
                p_caveats = auto_caveats_map.get((decl.lower(), p_name.lower()))
            if p_caveats:
                prop_entry["auto_caveats"] = p_caveats
            raw_props.append(prop_entry)

        # Filter Methods
        raw_methods: List[Dict[str, Any]] = []
        for m in all_method_rows:
            m_name = m["name"]
            if not _matches_member(m_name):
                continue
            decl = m["declared_in"] or canonical_name
            if fold_base and decl.lower() in _BASE_NOISE_INTERFACES:
                omitted_base_members.append(m_name)
                continue
            params = json.loads(m["params_json"])
            for prm in params:
                if prm.get("description"):
                    prm["description"] = sanitize_doc_text(prm["description"])
            method_entry: Dict[str, Any] = {
                "name": m_name,
                "return_type": m["return_type"],
                "params": params,
                "declared_in": decl,
            }
            if "description" in m.keys() and m["description"]:
                method_entry["description"] = sanitize_doc_text(m["description"])
            if "returns_desc" in m.keys() and m["returns_desc"]:
                method_entry["returns_desc"] = sanitize_doc_text(m["returns_desc"])
            py_hints = _generate_python_method_hint(m_name, m["return_type"], params)
            if py_hints:
                method_entry["python_mapping"] = py_hints

            pitfall = get_method_pitfall(canonical_name, m_name)
            if not pitfall and decl and decl.lower() != canonical_name.lower():
                pitfall = get_method_pitfall(decl, m_name)
            if pitfall:
                method_entry["pitfall_warning"] = pitfall

            m_caveats = auto_caveats_map.get((canonical_name.lower(), m_name.lower()))
            if not m_caveats and decl and decl.lower() != canonical_name.lower():
                m_caveats = auto_caveats_map.get((decl.lower(), m_name.lower()))
            if m_caveats:
                method_entry["auto_caveats"] = m_caveats

            raw_methods.append(method_entry)

        # Format properties/methods according to effective_detail
        total_displayed = len(raw_props) + len(raw_methods)
        include_short_desc = total_displayed <= 25

        if effective_detail == "summary":
            interface_data["properties"] = [{"name": p["name"], "type": p["type"]} for p in raw_props]
            interface_data["methods"] = [{"name": m["name"], "return_type": m["return_type"]} for m in raw_methods]
            if any(p.get("description") for p in raw_props) or any(
                m.get("description") or m.get("returns_desc") for m in raw_methods
            ):
                interface_data["has_hidden_details"] = True
        elif effective_detail == "compact":
            hidden_details = False
            for p in raw_props:
                cp: Dict[str, Any] = {
                    "name": p["name"],
                    "sig": format_member_signature(p, canonical_name, is_property=True),
                }
                if p.get("description"):
                    if include_short_desc:
                        full_d = sanitize_doc_text(p["description"])
                        short_d = sanitize_doc_text(p["description"], max_chars=110)
                        if len(short_d) < len(full_d):
                            hidden_details = True
                        cp["description"] = short_d
                    else:
                        hidden_details = True
                if p.get("auto_caveats"):
                    cp["auto_caveats"] = p["auto_caveats"]
                interface_data["properties"].append(cp)

            for m in raw_methods:
                cm: Dict[str, Any] = {
                    "name": m["name"],
                    "sig": format_member_signature(m, canonical_name, is_property=False),
                }
                if isinstance(m.get("python_mapping"), dict) and m["python_mapping"].get("pywin32_call"):
                    cm["py"] = m["python_mapping"]["pywin32_call"]
                if m.get("description"):
                    if include_short_desc:
                        full_d = sanitize_doc_text(m["description"])
                        short_d = sanitize_doc_text(m["description"], max_chars=110)
                        if len(short_d) < len(full_d):
                            hidden_details = True
                        cm["description"] = short_d
                    else:
                        hidden_details = True
                if m.get("returns_desc") or any((prm.get("description") for prm in m.get("params") or [])):
                    hidden_details = True
                if isinstance(m.get("python_mapping"), dict) and (
                    m["python_mapping"].get("out_parameters") or m["python_mapping"].get("safearray_note")
                ):
                    hidden_details = True
                if m.get("pitfall_warning"):
                    cm["pitfall_warning"] = m["pitfall_warning"]
                if m.get("auto_caveats"):
                    cm["auto_caveats"] = m["auto_caveats"]
                interface_data["methods"].append(cm)
            if hidden_details:
                interface_data["has_hidden_details"] = True
        else:
            interface_data["properties"] = raw_props
            interface_data["methods"] = raw_methods

        if omitted_base_members:
            interface_data["omitted_base_members"] = omitted_base_members

        # Optional inline Enum expansion to eliminate follow-up get_catia_enum round-trips
        if inline_enums and (raw_props or raw_methods):
            cand_types: List[str] = []
            seen_types: Set[str] = set()
            for p in raw_props:
                t = (p.get("type") or "").strip()
                if t.lower() not in _PRIMITIVE_IDL_TYPES and t.lower() not in seen_types:
                    seen_types.add(t.lower())
                    cand_types.append(t)
            for m in raw_methods:
                rt = (m.get("return_type") or "").strip()
                if rt.lower() not in _PRIMITIVE_IDL_TYPES and rt.lower() not in seen_types:
                    seen_types.add(rt.lower())
                    cand_types.append(rt)
                for prm in m.get("params") or []:
                    pt = (prm.get("type") or "").strip()
                    if pt.lower() not in _PRIMITIVE_IDL_TYPES and pt.lower() not in seen_types:
                        seen_types.add(pt.lower())
                        cand_types.append(pt)

            if cand_types:
                placeholders = ",".join("?" for _ in cand_types)
                cursor.execute(
                    f"SELECT name, values_json FROM enums WHERE name COLLATE NOCASE IN ({placeholders})",
                    cand_types,
                )
                enum_rows = cursor.fetchall()
                max_inline = len(enum_rows) if (member_patterns or effective_detail == "full") else 8
                referenced_enums: Dict[str, str] = {}
                for erow in enum_rows[:max_inline]:
                    vals = json.loads(erow["values_json"])
                    parts = []
                    val_cap = len(vals) if (member_patterns or effective_detail == "full") else 12
                    for idx, item in enumerate(vals[:val_cap]):
                        v_idx = item.get("value", idx)
                        parts.append(f"{v_idx}={item.get('name', '')}")
                    if len(vals) > val_cap:
                        parts.append(f"...(+{len(vals) - val_cap})")
                    referenced_enums[erow["name"]] = ", ".join(parts)
                if referenced_enums:
                    interface_data["referenced_enums"] = referenced_enums
                interface_data["total_referenced_enums"] = len(enum_rows)
                if len(enum_rows) > max_inline:
                    interface_data["omitted_enums"] = [erow["name"] for erow in enum_rows[max_inline:]]

        # 4. Fetch Usecases (if enabled; max_usecases == 0 explicitly disables usecases)
        total_usecases: Optional[int] = None
        if include_usecases and max_usecases > 0:
            if member_patterns:
                matching_ucs: List[sqlite3.Row] = []
                seen_uc: Set[tuple[str, str]] = set()
                for pat in member_patterns:
                    if "*" not in pat and "?" not in pat:
                        cursor.execute(
                            "SELECT context, code FROM usecases WHERE interface_name = ? COLLATE NOCASE AND context = ? COLLATE NOCASE",
                            (canonical_name, pat),
                        )
                        for uc in cursor.fetchall():
                            uc_key = (uc["context"] or "", uc["code"] or "")
                            if uc_key not in seen_uc:
                                seen_uc.add(uc_key)
                                matching_ucs.append(uc)
                if len(matching_ucs) < max_usecases:
                    like_terms: List[str] = []
                    for pat in member_patterns:
                        cleaned = pat.replace("*", "").replace("?", "").strip()
                        if cleaned:
                            like_terms.append(cleaned)
                    if not like_terms:
                        # Pure wildcard (e.g. "*" or "?") -> match against actual matched members instead of LIKE '%%'
                        like_terms = [p["name"] for p in raw_props[:10]] + [m["name"] for m in raw_methods[:10]]
                    for term in like_terms:
                        esc = _escape_like(term)
                        cursor.execute(
                            "SELECT context, code FROM usecases WHERE interface_name = ? COLLATE NOCASE "
                            "AND (context LIKE ? ESCAPE '\\' OR code LIKE ? ESCAPE '\\')",
                            (canonical_name, f"%{esc}%", f"%{esc}%"),
                        )
                        for uc in cursor.fetchall():
                            uc_key = (uc["context"] or "", uc["code"] or "")
                            if uc_key not in seen_uc:
                                seen_uc.add(uc_key)
                                matching_ucs.append(uc)
                            if len(matching_ucs) >= max_usecases:
                                break
                        if len(matching_ucs) >= max_usecases:
                            break
                for uc in matching_ucs[:max_usecases]:
                    interface_data["usecases"].append({
                        "context": uc["context"],
                        "code": uc["code"],
                    })
            else:
                cursor.execute(
                    "SELECT context, code FROM usecases WHERE interface_name = ? COLLATE NOCASE LIMIT ?",
                    (canonical_name, max_usecases),
                )
                uc_rows = cursor.fetchall()
                for uc in uc_rows:
                    interface_data["usecases"].append({
                        "context": uc["context"],
                        "code": uc["code"],
                    })
                if len(uc_rows) < max_usecases:
                    total_usecases = len(uc_rows)

        if total_usecases is None:
            cursor.execute("SELECT COUNT(*) as cnt FROM usecases WHERE interface_name = ? COLLATE NOCASE", (canonical_name,))
            total_usecases = int(cursor.fetchone()["cnt"])
        interface_data["total_usecases"] = total_usecases

        # If member_name was specified and neither properties nor methods matched
        if member_patterns and not raw_props and not raw_methods:
            return {
                "name": canonical_name,
                "member_not_found": member_name,
                "message": f"Member '{member_name}' not found in interface '{canonical_name}'."
            }

        return interface_data

    def get_usecases(
        self,
        interface: str,
        member: Optional[str] = None,
        source: str = "all",
        query: Optional[str] = None,
        limit: int = 5
    ) -> List[Dict[str, Any]]:
        """
        Retrieves targeted code usecases/recipes for an interface and optional member/query.
        Official examples from SQLite DB + Community recipes dynamically loaded from data/recipes/.
        """
        if not interface:
            return []
        target_if = interface.strip().lower()
        target_mbr = member.strip().lower() if member else None
        target_q = query.strip().lower() if query else None
        target_src = source.strip().lower() if source else "all"
        results: List[Dict[str, Any]] = []

        # 1. Fetch Official Usecases from SQLite DB
        if target_src in ("all", "official"):
            cursor = self.conn.cursor()
            cursor.execute("PRAGMA table_info(usecases)")
            columns = [r[1] for r in cursor.fetchall()]
            has_extended = "source" in columns

            where_clauses = ["interface_name = ? COLLATE NOCASE"]
            params: List[Any] = [interface.strip()]

            if has_extended:
                where_clauses.append("(source = 'official' OR source IS NULL)")

            if target_mbr:
                mbr_esc = _escape_like(member.strip())
                where_clauses.append("(context = ? COLLATE NOCASE OR context LIKE ? ESCAPE '\\' OR code LIKE ? ESCAPE '\\')")
                params.extend([member.strip(), f"%{mbr_esc}%", f"%{mbr_esc}%"])

            if target_q:
                q_words = [w for w in query.strip().split() if w]
                for w in q_words:
                    w_esc = _escape_like(w)
                    if has_extended:
                        where_clauses.append(
                            "(title LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\' OR context LIKE ? ESCAPE '\\' OR code LIKE ? ESCAPE '\\')"
                        )
                        params.extend([f"%{w_esc}%", f"%{w_esc}%", f"%{w_esc}%", f"%{w_esc}%"])
                    else:
                        where_clauses.append("(context LIKE ? ESCAPE '\\' OR code LIKE ? ESCAPE '\\')")
                        params.extend([f"%{w_esc}%", f"%{w_esc}%"])

            where_sql = " AND ".join(where_clauses)
            query_sql = f"SELECT * FROM usecases WHERE {where_sql} ORDER BY rowid ASC LIMIT ?"
            params.append(limit)

            cursor.execute(query_sql, params)
            rows = cursor.fetchall()
            for r in rows:
                entry = {
                    "interface": r["interface_name"],
                    "source": "official",
                    "title": r["title"] if (has_extended and "title" in r.keys() and r["title"]) else f"{r['interface_name']} Official Example ({r['context']})",
                    "workbench": r["workbench"] if (has_extended and "workbench" in r.keys()) else "",
                    "tags": r["tags"] if (has_extended and "tags" in r.keys()) else "",
                    "provenance": {"source": "V5Automation.chm"},
                    "context": r["context"],
                    "code": r["code"]
                }
                results.append(entry)

        # 2. Fetch Community Recipes from mtime-validated cache (avoids repeated disk JSON scans)
        if target_src in ("all", "community") and len(results) < limit:
            with self._comm_fts_lock:
                _, cached_recipes = self._ensure_community_fts_locked()
                comm_recipes = list(cached_recipes)
            for rc in comm_recipes:
                if rc["interface"].lower() != target_if:
                    continue
                if target_mbr and (target_mbr not in rc["context"].lower() and target_mbr not in rc["code"].lower() and target_mbr not in rc["title"].lower()):
                    continue
                if target_q:
                    q_words = [w for w in target_q.split() if w]
                    text_blob = f"{rc['title']} {rc['tags']} {rc['context']} {rc['code']}".lower()
                    if not all(w in text_blob for w in q_words):
                        continue
                results.append(rc)
                if len(results) >= limit:
                    break

        return results[:limit]

    @staticmethod
    def _enrich_code_metrics(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        enriched: List[Dict[str, Any]] = []
        for idx, item in enumerate(entries, 1):
            copy = dict(item)
            code = copy.get("code") or ""
            copy["index"] = idx
            copy["code_lines"] = len(code.splitlines()) if code else 0
            copy["code_chars"] = len(code)
            copy["pitfall_count"] = len(copy.get("pitfalls") or [])
            enriched.append(copy)
        return enriched

    @staticmethod
    def slice_entries_by_index(entries: List[Dict[str, Any]], index_spec: str = "") -> List[Dict[str, Any]]:
        """Filter enriched entries by 1-based comma-separated indices (e.g. '2' or '1,3')."""
        spec = (index_spec or "").strip()
        if not spec:
            return entries
        wanted: List[int] = []
        for tok in spec.split(","):
            tok = tok.strip().lstrip("#")
            if tok.isdigit():
                wanted.append(int(tok))
        if not wanted:
            return entries
        wanted_set = set(wanted)
        return [item for item in entries if item.get("index") in wanted_set]

    def get_usecases_with_meta(
        self,
        interface: str,
        member: Optional[str] = None,
        source: str = "all",
        query: Optional[str] = None,
        limit: int = 5,
    ) -> Dict[str, Any]:
        """Wrapper around get_usecases returning true total_available and has_more metadata."""
        probe_limit = max(limit, 50)
        all_hits = self.get_usecases(interface=interface, member=member, source=source, query=query, limit=probe_limit)
        total_avail = len(all_hits)
        sliced = self._enrich_code_metrics(all_hits[:limit])
        return {
            "items": sliced,
            "total_available": total_avail,
            "has_more": total_avail > len(sliced),
        }

    def _ensure_community_fts_locked(self) -> tuple[sqlite3.Connection, List[Dict[str, Any]]]:
        """Builds/caches an in-memory FTS5 index over data/recipes/*.json and CATALYST_EXTRA_RECIPES_DIR. Caller MUST hold _comm_fts_lock."""
        files = self._get_recipe_files()
        sig_parts = []
        for f in files:
            try:
                sig_parts.append((str(f), f.stat().st_mtime_ns))
            except OSError:
                continue
        sig = tuple(sig_parts)

        if self._comm_fts_conn is not None and self._comm_fts_sig == sig:
            return self._comm_fts_conn, self._comm_recipes_cache

        if self._comm_fts_conn is not None:
            try:
                self._comm_fts_conn.close()
            except Exception:
                pass
            self._comm_fts_conn = None

        recipes = self._load_community_recipes()
        mem = sqlite3.connect(":memory:", check_same_thread=False)
        mem.row_factory = sqlite3.Row
        mem.execute("""
            CREATE VIRTUAL TABLE comm_fts USING fts5(
                idx UNINDEXED,
                title,
                tags,
                interface_name,
                context,
                workbench,
                code,
                tokenize = 'unicode61'
            )
        """)
        rows = []
        for idx, rc in enumerate(recipes):
            rows.append((
                idx,
                expand_camel_tokens(rc.get("title", "")),
                expand_camel_tokens(rc.get("tags", "").replace(",", " ")),
                expand_camel_tokens(rc.get("interface", "")),
                expand_camel_tokens(rc.get("context", "")),
                rc.get("workbench", ""),
                rc.get("code", ""),
            ))
        mem.executemany(
            "INSERT INTO comm_fts (idx, title, tags, interface_name, context, workbench, code) VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        mem.commit()
        self._comm_fts_conn = mem
        self._comm_recipes_cache = recipes
        self._comm_fts_sig = sig
        return mem, recipes

    def _get_community_fts(self) -> tuple[sqlite3.Connection, List[Dict[str, Any]]]:
        """Builds/caches an in-memory FTS5 index over data/recipes/*.json for BM25 ranking."""
        with self._comm_fts_lock:
            return self._ensure_community_fts_locked()

    @staticmethod
    def _rank_and_dedupe_official_recipes(
        entries: List[Dict[str, Any]],
        query: str,
        limit: int,
    ) -> List[Dict[str, Any]]:
        """
        Prioritize full token coverage and multi-line scripts over 1-line boilerplate,
        and collapse duplicate 1-2 line official stubs sharing (interface, title prefix).
        """
        if not entries:
            return []
        tokens = [w for w in re.split(r"\W+", query.lower()) if len(w) >= 2]
        if not tokens:
            tokens = [w for w in query.lower().split() if w]

        scored: List[tuple[int, int, int, Dict[str, Any]]] = []
        for idx, entry in enumerate(entries):
            blob = " ".join(
                str(entry.get(k) or "")
                for k in ("interface", "title", "tags", "context", "code")
            ).lower()
            matched_tokens = sum(1 for tok in tokens if tok in blob)
            code_lines = len((entry.get("code") or "").splitlines())
            is_substantive = 1 if code_lines >= 3 else 0
            scored.append((-matched_tokens, -is_substantive, idx, entry))

        scored.sort(key=lambda item: (item[0], item[1], item[2]))

        deduped: List[Dict[str, Any]] = []
        seen_short_stubs: Set[tuple[str, str]] = set()
        for _, is_substantive, _, entry in scored:
            if not is_substantive:
                raw_title = (entry.get("title") or "").strip()
                prefix = re.sub(r"\s*\([^)]*\)\s*$", "", raw_title).strip().lower()
                stub_key = ((entry.get("interface") or "").lower(), prefix)
                if stub_key in seen_short_stubs:
                    continue
                seen_short_stubs.add(stub_key)
            deduped.append(entry)
            if len(deduped) >= limit:
                break
        return deduped

    def _search_community_recipes(
        self,
        query: str,
        workbench: Optional[str] = None,
        limit: int = 5,
        _return_meta: bool = False,
        _allow_or: bool = True,
    ) -> Any:
        """BM25 FTS5 search over hot-loaded community recipes with OR/CamelCase/substring fallback."""
        search_wb = workbench.strip().lower() if workbench else None
        used_or = False
        hits: List[Dict[str, Any]] = []

        with self._comm_fts_lock:
            mem, recipes = self._ensure_community_fts_locked()
            if not recipes:
                return ([], False) if _return_meta else []
            recipes_snapshot = list(recipes)

            def _run_fts_locked(expr: str) -> List[Dict[str, Any]]:
                if not expr:
                    return []
                cur = mem.cursor()
                cur.execute(
                    """
                    SELECT idx, bm25(comm_fts, 0.0, 10.0, 8.0, 6.0, 4.0, 2.0, 1.0) AS rank
                    FROM comm_fts
                    WHERE comm_fts MATCH ?
                    ORDER BY rank ASC
                    """,
                    (expr,),
                )
                matched: List[Dict[str, Any]] = []
                for r in cur.fetchall():
                    rc = recipes_snapshot[int(r["idx"])]
                    if search_wb and search_wb not in rc["workbench"].lower():
                        continue
                    matched.append(rc)
                    if len(matched) >= limit:
                        break
                return matched

            fts_and = _format_fts_query(query, joiner=" AND ")
            hits = _run_fts_locked(fts_and)
            if not hits:
                camel_q = split_camel_case(query)
                if camel_q != query:
                    hits = _run_fts_locked(_format_fts_query(camel_q, joiner=" AND "))
            if not hits and _allow_or and " " in query.strip():
                fts_or = _format_fts_query(query, joiner=" OR ")
                if fts_or and fts_or != fts_and:
                    hits = _run_fts_locked(fts_or)
                    used_or = bool(hits)

        if not hits:
            q_words = [w for w in query.strip().lower().split() if w]
            for rc in recipes_snapshot:
                if search_wb and search_wb not in rc["workbench"].lower():
                    continue
                text_blob = f"{rc['interface']} {rc['title']} {rc['tags']} {rc['context']} {rc['code']}".lower()
                if all(w in text_blob for w in q_words):
                    hits.append(rc)
                    if len(hits) >= limit:
                        break
            if hits:
                used_or = False
        out = hits[:limit]
        return (out, used_or) if _return_meta else out

    def search_recipes(
        self,
        query: str,
        workbench: Optional[str] = None,
        source: str = "all",
        limit: int = 5,
        _allow_synonym: bool = True,
        _allow_or: bool = True,
        _return_total: bool = False,
        _probe_limit: Optional[int] = None,
    ) -> Any:
        """
        Searches practical code recipes across all interfaces by intent keyword, tags, or workbench.
        Official examples from SQLite DB + Community recipes indexed via BM25 FTS5 with fair dual-track quota.
        """
        if not query:
            return ([], 0) if _return_total else []
        search_q = query.strip().lower()
        search_wb = workbench.strip().lower() if workbench else None
        target_src = source.strip().lower() if source else "all"
        has_cjk = contains_cjk(query)
        # When CJK is present and bilingual expansion is allowed, defer loose OR fallback
        # so bilingual AND expansion runs first and is not hijacked by a stray ASCII token.
        pass_allow_or = _allow_or and not (_allow_synonym and has_cjk)

        probe_cap = max(limit, _probe_limit) if _probe_limit else limit
        official_results: List[Dict[str, Any]] = []
        community_results: List[Dict[str, Any]] = []
        official_used_or = False
        comm_used_or = False
        fetch_limit = max(probe_cap * 6, 30)

        # 1. Official Usecases Search from DB (FTS5 BM25 first, fallback to LIKE)
        if target_src in ("all", "official"):
            cursor = self.conn.cursor()
            cursor.execute("PRAGMA table_info(usecases)")
            columns = [r[1] for r in cursor.fetchall()]
            has_extended = "source" in columns

            def _exec_official_fts(fts_expr: str) -> List[sqlite3.Row]:
                if not fts_expr:
                    return []
                where_clauses = ["usecases_fts MATCH ?"]
                params: List[Any] = [fts_expr]
                if has_extended:
                    where_clauses.append("(source = 'official' OR source IS NULL)")
                if has_extended and search_wb:
                    where_clauses.append("workbench = ? COLLATE NOCASE")
                    params.append(workbench.strip())
                where_sql = " AND ".join(where_clauses)
                fts_sql = f"""
                    SELECT u.*, bm25(usecases_fts, 0.0, 6.0, 10.0, 2.0, 8.0, 4.0, 1.0) as rank
                    FROM usecases_fts fts
                    JOIN usecases u ON fts.id = u.id
                    WHERE {where_sql}
                    ORDER BY rank ASC
                    LIMIT ?
                """
                params.append(fetch_limit)
                cursor.execute(fts_sql, params)
                return cursor.fetchall()

            used_fts = False
            if self._has_table("usecases_fts"):
                try:
                    fts_and = _format_fts_query(query, joiner=" AND ")
                    rows = _exec_official_fts(fts_and)
                    if not rows:
                        camel_q = split_camel_case(query)
                        if camel_q != query:
                            rows = _exec_official_fts(_format_fts_query(camel_q, joiner=" AND "))
                    if not rows and pass_allow_or and " " in query.strip():
                        fts_or = _format_fts_query(query, joiner=" OR ")
                        if fts_or and fts_or != fts_and:
                            rows = _exec_official_fts(fts_or)
                            official_used_or = bool(rows)
                    if rows:
                        used_fts = True
                        raw_official: List[Dict[str, Any]] = []
                        for r in rows:
                            entry = {
                                "interface": r["interface_name"],
                                "source": "official",
                                "title": r["title"] if (has_extended and "title" in r.keys() and r["title"]) else f"{r['interface_name']} Official Example ({r['context']})",
                                "workbench": r["workbench"] if (has_extended and "workbench" in r.keys()) else "",
                                "tags": r["tags"] if (has_extended and "tags" in r.keys()) else "",
                                "provenance": {"source": "V5Automation.chm"},
                                "context": r["context"],
                                "code": r["code"]
                            }
                            raw_official.append(entry)
                        official_results = self._rank_and_dedupe_official_recipes(raw_official, query, probe_cap)
                except Exception as e:
                    logger.debug(f"FTS5 recipe search fallback to LIKE: {e}")

            if not used_fts:
                where_clauses = []
                params = []

                if has_extended:
                    where_clauses.append("(source = 'official' OR source IS NULL)")

                if has_extended and search_wb:
                    where_clauses.append("workbench = ? COLLATE NOCASE")
                    params.append(workbench.strip())

                q_words = [w for w in search_q.split() if w]
                for w in q_words:
                    w_esc = _escape_like(w)
                    if has_extended:
                        where_clauses.append(
                            "(title LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\' OR context LIKE ? ESCAPE '\\' "
                            "OR interface_name LIKE ? ESCAPE '\\' OR code LIKE ? ESCAPE '\\')"
                        )
                        params.extend([f"%{w_esc}%", f"%{w_esc}%", f"%{w_esc}%", f"%{w_esc}%", f"%{w_esc}%"])
                    else:
                        where_clauses.append(
                            "(interface_name LIKE ? ESCAPE '\\' OR context LIKE ? ESCAPE '\\' OR code LIKE ? ESCAPE '\\')"
                        )
                        params.extend([f"%{w_esc}%", f"%{w_esc}%", f"%{w_esc}%"])

                where_sql = " AND ".join(where_clauses) if where_clauses else "1=1"
                query_sql = f"SELECT * FROM usecases WHERE {where_sql} ORDER BY rowid ASC LIMIT ?"
                params.append(fetch_limit)

                cursor.execute(query_sql, params)
                rows = cursor.fetchall()
                raw_official = []
                for r in rows:
                    entry = {
                        "interface": r["interface_name"],
                        "source": "official",
                        "title": r["title"] if (has_extended and "title" in r.keys() and r["title"]) else f"{r['interface_name']} Official Example ({r['context']})",
                        "workbench": r["workbench"] if (has_extended and "workbench" in r.keys()) else "",
                        "tags": r["tags"] if (has_extended and "tags" in r.keys()) else "",
                        "provenance": {"source": "V5Automation.chm"},
                        "context": r["context"],
                        "code": r["code"]
                    }
                    raw_official.append(entry)
                official_results = self._rank_and_dedupe_official_recipes(raw_official, query, probe_cap)

        # 2. Community Recipes Search from data/recipes/ (no starvation when official fills limit)
        if target_src in ("all", "community"):
            community_results, comm_used_or = self._search_community_recipes(
                query=query,
                workbench=workbench,
                limit=probe_cap,
                _return_meta=True,
                _allow_or=pass_allow_or,
            )

        total_avail = 0
        if target_src == "official":
            total_avail = len(official_results)
            merged = official_results[:limit]
        elif target_src == "community":
            total_avail = len(community_results)
            merged = community_results[:limit]
        else:
            # Do not pad strict AND hits from one track with loose OR fallback noise from the other
            if community_results and not comm_used_or and official_used_or:
                official_results = []
            elif official_results and not official_used_or and comm_used_or:
                community_results = []

            total_avail = min(probe_cap, len(community_results) + len(official_results))
            comm_quota = max(2, (limit + 1) // 2)
            merged = []
            merged.extend(community_results[:comm_quota])
            rem = limit - len(merged)
            if rem > 0:
                merged.extend(official_results[:rem])
            rem = limit - len(merged)
            if rem > 0 and len(community_results) > comm_quota:
                merged.extend(community_results[comm_quota:comm_quota + rem])

        if not merged and _allow_synonym:
            alt_queries = expand_bilingual_queries(query)
            seen_keys = set()
            # Pass 1: strict AND bilingual expansion first
            for alt_q in alt_queries:
                for item in self.search_recipes(
                    alt_q, workbench=workbench, source=source, limit=probe_cap, _allow_synonym=False, _allow_or=False
                ):
                    key = (item.get("source"), item.get("interface"), item.get("title"))
                    if key not in seen_keys:
                        seen_keys.add(key)
                        merged.append(item)
                        if len(merged) >= probe_cap:
                            break
                if len(merged) >= probe_cap:
                    break
            # Pass 2: allow OR fallback on bilingual candidates only if strict AND found nothing
            if not merged and _allow_or:
                for alt_q in alt_queries:
                    for item in self.search_recipes(
                        alt_q, workbench=workbench, source=source, limit=probe_cap, _allow_synonym=False, _allow_or=True
                    ):
                        key = (item.get("source"), item.get("interface"), item.get("title"))
                        if key not in seen_keys:
                            seen_keys.add(key)
                            merged.append(item)
                            if len(merged) >= probe_cap:
                                break
                    if len(merged) >= probe_cap:
                        break
            # Pass 3: if CJK deferred original OR fallback and bilingual expansion also missed, try original OR
            if not merged and _allow_or and has_cjk and " " in query.strip():
                merged = self.search_recipes(
                    query, workbench=workbench, source=source, limit=probe_cap, _allow_synonym=False, _allow_or=True
                )
            total_avail = len(merged)

        out = merged[:limit]
        return (out, max(total_avail, len(out))) if _return_total else out

    def search_recipes_with_meta(
        self,
        query: str,
        workbench: Optional[str] = None,
        source: str = "all",
        limit: int = 5,
    ) -> Dict[str, Any]:
        """Wrapper around search_recipes returning true total_available and has_more metadata in a single pass."""
        probe_limit = max(limit * 4, 50)
        hits, total_avail = self.search_recipes(
            query=query,
            workbench=workbench,
            source=source,
            limit=limit,
            _return_total=True,
            _probe_limit=probe_limit,
        )
        enriched = self._enrich_code_metrics(hits)
        return {
            "items": enriched,
            "total_available": total_avail,
            "has_more": total_avail > len(enriched),
        }

    def get_navigation_path(
        self,
        target_interface: str,
        from_interface: str = "Application",
        max_hops: int = 8,
        compact: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Finds the shortest COM access chain from `from_interface` (default 'Application')
        to `target_interface` using the object model graph, enriching terminal method signatures.
        """
        with self._graph_lock:
            if self._object_graph is None:
                self._object_graph = ObjectGraph(self.conn)
            graph = self._object_graph
        nav = graph.find_navigation_path(from_interface, target_interface, max_hops=max_hops, compact=False)
        if not nav:
            return None

        steps = nav.get("steps") or []
        if steps and steps[-1]["kind"] == "method":
            last = steps[-1]
            cur = self.conn.cursor()
            cur.execute(
                "SELECT return_type, params_json, declared_in FROM methods WHERE interface_name = ? COLLATE NOCASE AND name = ? COLLATE NOCASE",
                (last["from"], last["via"]),
            )
            mrow = cur.fetchone()
            declared_in = ""
            if mrow:
                declared_in = mrow["declared_in"] or ""
                params = json.loads(mrow["params_json"]) if mrow["params_json"] else []
                p_str = ", ".join(f"{p.get('name', '')}: {p.get('type', 'Variant')}" for p in params)
                ret = mrow["return_type"] or "void"
                chain = nav.get("python_chain", "")
                for placeholder in (f"{last['via']}(...)", f"{last['via']}(1)"):
                    if chain.endswith(placeholder):
                        nav["python_chain"] = f"{chain[:-len(placeholder)]}{last['via']}({p_str}) -> {ret}"
                        break
            pitfall = get_method_pitfall(last["from"], last["via"])
            if not pitfall and declared_in and declared_in.lower() != last["from"].lower():
                pitfall = get_method_pitfall(declared_in, last["via"])
            if pitfall:
                nav["terminal_pitfall"] = pitfall

        if compact:
            nav.pop("steps", None)
        return nav

    def get_interface_chain(
        self,
        target: str,
        from_interface: str = "Application",
        max_hops: int = 8,
    ) -> Dict[str, Any]:
        """
        Resolves the multi-hop COM navigation path from `from_interface` to `target`
        and returns compact signatures and navigation tips for every intermediate and
        terminal interface along the chain in a single call.
        """
        nav = self.get_navigation_path(
            target_interface=target,
            from_interface=from_interface,
            max_hops=max_hops,
            compact=False,
        )
        if not nav:
            return {
                "found": False,
                "source": from_interface,
                "target": target,
                "hops": -1,
                "route": "",
                "python_chain": "",
                "steps": [],
                "nodes": [],
                "navigation_tips": [],
                "message": f"No navigation path found from '{from_interface}' to '{target}' within {max_hops} hops.",
            }

        raw_steps = nav.get("steps") or []
        ordered_ifaces: List[str] = [nav["source"]]
        seen_ifaces: Set[str] = {nav["source"].lower()}
        next_via_by_iface: Dict[str, str] = {}
        navigation_tips: List[str] = []
        enriched_steps: List[Dict[str, Any]] = []

        for st in raw_steps:
            st_copy = dict(st)
            from_if = st["from"]
            to_if = st["to"]
            via = st["via"]
            kind = st["kind"]

            if kind == "subtype_cast":
                tip = f"Runtime downcast: {from_if} is a polymorphic base; at runtime this object is a {to_if}."
                st_copy["navigation_tip"] = tip
                navigation_tips.append(tip)
            elif kind == "polymorphic_value":
                tip = f"Selection.Item(i).Value returns a polymorphic selected element (expected {to_if})."
                st_copy["navigation_tip"] = tip
                navigation_tips.append(tip)
            elif kind == "out_param":
                tip = f"In Python (pywin32), {from_if}.{via}() returns {to_if} via an [out] parameter tuple."
                st_copy["navigation_tip"] = tip
                navigation_tips.append(tip)

            # Enrich step member signature when via is a direct DB member name
            base_via = via.split("(", 1)[0].strip()
            if base_via and kind != "subtype_cast":
                next_via_by_iface.setdefault(from_if.lower(), base_via)
                m_info = self.get_interface(
                    from_if,
                    member_name=base_via,
                    include_usecases=False,
                    max_usecases=0,
                    detail="compact",
                    include_base_members=True,
                )
                if m_info and not m_info.get("member_not_found"):
                    matched = (m_info.get("properties") or []) + (m_info.get("methods") or [])
                    if matched:
                        st_copy["member_sig"] = matched[0].get("sig", "")
                        if matched[0].get("py"):
                            st_copy["pywin32_call"] = matched[0]["py"]
                        if matched[0].get("pitfall_warning"):
                            pf = matched[0]["pitfall_warning"]
                            navigation_tips.append(f"Pitfall on {from_if}.{base_via}: {pf.get('summary', '')}")

            enriched_steps.append(st_copy)
            if to_if.lower() not in seen_ifaces:
                seen_ifaces.add(to_if.lower())
                ordered_ifaces.append(to_if)

        if nav.get("terminal_pitfall"):
            pf = nav["terminal_pitfall"]
            tip = f"Terminal pitfall: {pf.get('summary', '')}"
            if tip not in navigation_tips:
                navigation_tips.append(tip)

        nodes: List[Dict[str, Any]] = []
        total_nodes = len(ordered_ifaces)
        for idx, iface_name in enumerate(ordered_ifaces):
            is_start = idx == 0
            is_target = idx == total_nodes - 1
            role = "target" if is_target else ("start" if is_start else "intermediate")
            member_cap = 15 if is_target else 8

            info = self.get_interface(
                iface_name,
                include_usecases=False,
                max_usecases=0,
                detail="compact",
                include_base_members=False,
            )
            if not info:
                nodes.append({"name": iface_name, "role": role, "key_members": []})
                continue

            next_hop = next_via_by_iface.get(iface_name.lower(), "")
            key_members: List[Dict[str, Any]] = []
            seen_mbrs: Set[str] = set()

            def _add_compact_member(item: Dict[str, Any], mkind: str) -> None:
                mlow = item["name"].lower()
                if mlow in seen_mbrs:
                    return
                seen_mbrs.add(mlow)
                rec: Dict[str, Any] = {
                    "name": item["name"],
                    "kind": mkind,
                    "sig": item.get("sig", ""),
                }
                if item.get("py"):
                    rec["py"] = item["py"]
                if item.get("pitfall_warning"):
                    rec["pitfall_warning"] = item["pitfall_warning"]
                key_members.append(rec)

            # Always prioritize the next-hop member first for intermediate/start nodes
            if next_hop:
                for p in info.get("properties") or []:
                    if p["name"].lower() == next_hop.lower():
                        _add_compact_member(p, "property")
                for m in info.get("methods") or []:
                    if m["name"].lower() == next_hop.lower():
                        _add_compact_member(m, "method")

            for p in info.get("properties") or []:
                if len(key_members) >= member_cap:
                    break
                _add_compact_member(p, "property")
            for m in info.get("methods") or []:
                if len(key_members) >= member_cap:
                    break
                _add_compact_member(m, "method")

            node_dict: Dict[str, Any] = {
                "name": info["name"],
                "role": role,
                "description": info.get("description", ""),
                "inheritance_chain": info.get("inheritance_chain", []),
                "total_properties": info.get("total_properties", 0),
                "total_methods": info.get("total_methods", 0),
                "key_members": key_members,
            }
            if next_hop:
                node_dict["next_hop_member"] = next_hop
            nodes.append(node_dict)

        return {
            "found": True,
            "source": nav["source"],
            "target": nav["target"],
            "hops": nav["hops"],
            "route": nav["route"],
            "python_chain": nav["python_chain"],
            "steps": enriched_steps,
            "nodes": nodes,
            "navigation_tips": navigation_tips,
            **({"terminal_pitfall": nav["terminal_pitfall"]} if nav.get("terminal_pitfall") else {}),
        }

    def get_search_syntax(
        self,
        workbench: Optional[str] = None,
        query_type: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Retrieves Selection.Search query syntax grammar for CATIA workbenches and geometry types.
        Delegates directly to src.engine.search_grammar.get_search_grammar (single source of truth).
        """
        return get_search_grammar(workbench=workbench, query_type=query_type)

    def get_enum(
        self,
        name: Optional[str] = None,
        value: Optional[Union[int, str]] = None,
        member_name: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """
        Retrieves an enum with bidirectional and reverse-lookup support.
        """
        cursor = self.conn.cursor()
        target_name = (name or "").strip()
        target_member = (member_name or "").strip()
        
        row = None
        if target_name:
            cursor.execute("SELECT * FROM enums WHERE name = ? COLLATE NOCASE", (target_name,))
            row = cursor.fetchone()
            
        member_to_search = target_member or (target_name if not row else "")
        if not row and member_to_search:
            search_pattern = f"%\"{_escape_like(member_to_search)}\"%"
            cursor.execute("SELECT * FROM enums WHERE values_json LIKE ? ESCAPE '\\' COLLATE NOCASE", (search_pattern,))
            candidates = cursor.fetchall()
            for cand in candidates:
                cand_vals = json.loads(cand["values_json"])
                next_val = 0
                for v in cand_vals:
                    resolved_val = v.get("value", next_val)
                    next_val = (resolved_val + 1) if isinstance(resolved_val, int) else (next_val + 1)
                    if v.get("name", "").lower() == member_to_search.lower():
                        row = cand
                        if value is None:
                            value = resolved_val
                        break
                if row:
                    break

        if not row:
            return None

        values = json.loads(row["values_json"])
        next_val = 0
        for item in values:
            if "value" not in item:
                item["value"] = next_val
            next_val = (item["value"] + 1) if isinstance(item["value"], int) else (next_val + 1)

        enum_data: Dict[str, Any] = {
            "name": row["name"],
            "description": row["description"] or "",
            "values": values
        }

        if value is not None or member_to_search:
            matched_item = None
            int_val = None
            str_val = None
            if value is not None:
                if isinstance(value, int):
                    int_val = value
                else:
                    try:
                        int_val = int(value.strip())
                    except ValueError:
                        str_val = value.strip().lower()

            for val_entry in values:
                if int_val is not None and val_entry.get("value") == int_val:
                    matched_item = val_entry
                    break
                elif str_val is not None and val_entry["name"].lower() == str_val:
                    matched_item = val_entry
                    break
                elif member_to_search and val_entry["name"].lower() == member_to_search.lower():
                    matched_item = val_entry
                    break

            if matched_item:
                enum_data["matched_value"] = matched_item

        return enum_data

    def get_interfaces_by_member(
        self,
        member_name: str,
        member_type: Optional[str] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        """
        Reverse searches which interfaces contain or declare a specific property or method.
        Applies a bounded limit (default 20, clamped 1..50) and returns concise member summaries
        to prevent token explosion on pervasive base members like 'Name' or 'Parent'.
        """
        cursor = self.conn.cursor()
        query_member = member_name.strip()
        filter_type = (member_type or "all").lower()
        clamped = max(1, min(int(limit) if limit is not None else 20, 50))

        properties: List[Dict[str, Any]] = []
        methods: List[Dict[str, Any]] = []
        host_interfaces_set: Set[str] = set()
        ordered_hosts: List[str] = []
        seen_hosts: Set[str] = set()

        def _record_host(iface: str) -> None:
            host_interfaces_set.add(iface)
            if iface not in seen_hosts and len(ordered_hosts) < clamped:
                seen_hosts.add(iface)
                ordered_hosts.append(iface)

        total_props = 0
        total_methods = 0

        if filter_type in ("all", "property"):
            cursor.execute(
                "SELECT interface_name, name, type, readonly, declared_in "
                "FROM properties WHERE name = ? COLLATE NOCASE "
                "ORDER BY CASE WHEN LOWER(COALESCE(declared_in, '')) = LOWER(interface_name) THEN 0 ELSE 1 END, "
                "interface_name ASC",
                (query_member,),
            )
            prop_rows = cursor.fetchall()
            total_props = len(prop_rows)
            for row in prop_rows:
                _record_host(row["interface_name"])
                if len(properties) < clamped:
                    properties.append({
                        "interface": row["interface_name"],
                        "property": row["name"],
                        "data_type": row["type"],
                        "readonly": bool(row["readonly"]),
                        "declared_in": row["declared_in"],
                    })

        if filter_type in ("all", "method"):
            cursor.execute(
                "SELECT interface_name, name, return_type, params_json, declared_in "
                "FROM methods WHERE name = ? COLLATE NOCASE "
                "ORDER BY CASE WHEN LOWER(COALESCE(declared_in, '')) = LOWER(interface_name) THEN 0 ELSE 1 END, "
                "interface_name ASC",
                (query_member,),
            )
            meth_rows = cursor.fetchall()
            total_methods = len(meth_rows)
            for row in meth_rows:
                _record_host(row["interface_name"])
                if len(methods) < clamped:
                    raw_params = json.loads(row["params_json"]) if row["params_json"] else []
                    compact_params = [
                        {"name": p.get("name", ""), "type": p.get("type", "")}
                        for p in raw_params
                    ]
                    methods.append({
                        "interface": row["interface_name"],
                        "method": row["name"],
                        "return_type": row["return_type"],
                        "params": compact_params,
                        "declared_in": row["declared_in"],
                    })

        total_hosts = len(host_interfaces_set)
        truncated = (total_hosts > len(ordered_hosts)) or (total_props > len(properties)) or (total_methods > len(methods))

        return {
            "member_name": query_member,
            "total_host_interfaces": total_hosts,
            "host_interfaces": ordered_hosts,
            "properties": properties,
            "methods": methods,
            "truncated": truncated,
        }

    def search(
        self,
        query: str,
        item_type: Optional[str] = None,
        limit: int = 20,
        _allow_synonym: bool = True,
        detail: str = "full",
        _allow_or: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Searches across interfaces, enums, properties, and methods.
        Prioritizes SQLite FTS5 BM25 full-text indexing, with automatic fallback to LIKE queries.
        Supports filtering by item_type ('interface', 'enum', 'property', 'method', or None/'all').
        """
        cursor = self.conn.cursor()
        q_clean = query.strip()
        search_pattern = f"%{_escape_like(q_clean)}%"
        results: List[Dict[str, Any]] = []

        filter_type = item_type.lower() if item_type else "all"
        has_cjk = contains_cjk(q_clean)
        pass_allow_or = _allow_or and not (_allow_synonym and has_cjk)

        # Try FTS5 BM25 search first (weighted + CamelCase + anti-inheritance dilution)
        if self._has_table("apis_fts"):
            try:
                has_modern_fts = self._has_column("apis_fts", "camel_tokens")
                q_esc = _escape_like(q_clean)

                def _exec_api_fts(fts_expr: str) -> List[sqlite3.Row]:
                    if not fts_expr:
                        return []
                    where_clauses = ["apis_fts MATCH ?"]
                    params: List[Any] = [fts_expr]
                    if filter_type != "all":
                        where_clauses.append("item_type = ?")
                        params.append(filter_type)
                    where_sql = " AND ".join(where_clauses)
                    row_limit = limit if limit else 50
                    if has_modern_fts:
                        query_sql = f"""
                            SELECT item_type as type, name, description, framework, parent_interface,
                                   data_type, readonly, declared_in, is_inherited,
                                   (
                                       bm25(apis_fts, 1.0, 16.0, 12.0, 2.0, 1.0, 1.0, 1.0, 1.5, 0.0, 0.0)
                                       * CASE
                                           WHEN item_type = 'interface' THEN 2.0
                                           WHEN item_type = 'enum' THEN 1.8
                                           WHEN is_inherited = 0 THEN 1.5
                                           ELSE 0.25
                                         END
                                       - CASE
                                           WHEN LOWER(name) = LOWER(?) THEN 50.0
                                           WHEN LOWER(name) LIKE '%.' || LOWER(?) ESCAPE '\\' AND is_inherited = 0 THEN 25.0
                                           WHEN LOWER(camel_tokens) LIKE '% ' || LOWER(?) ESCAPE '\\' AND is_inherited = 0 THEN 12.0
                                           ELSE 0.0
                                         END
                                   ) AS rank
                            FROM apis_fts
                            WHERE {where_sql}
                            ORDER BY rank ASC
                            LIMIT ?
                        """
                        exec_params = [q_clean, q_esc, q_esc] + params + [row_limit]
                    else:
                        query_sql = f"""
                            SELECT item_type as type, name, description, framework, parent_interface,
                                   data_type, readonly, declared_in, bm25(apis_fts) AS rank
                            FROM apis_fts
                            WHERE {where_sql}
                            ORDER BY rank ASC
                            LIMIT ?
                        """
                        exec_params = params + [row_limit]
                    cursor.execute(query_sql, exec_params)
                    return cursor.fetchall()

                fts_and = _format_fts_query(q_clean, joiner=" AND ")
                rows = _exec_api_fts(fts_and)
                if not rows:
                    camel_q = split_camel_case(q_clean)
                    if camel_q != q_clean:
                        fts_camel = _format_fts_query(camel_q, joiner=" AND ")
                        if fts_camel and fts_camel != fts_and:
                            rows = _exec_api_fts(fts_camel)
                if not rows and pass_allow_or and " " in q_clean:
                    fts_or = _format_fts_query(q_clean, joiner=" OR ")
                    if fts_or and fts_or != fts_and:
                        rows = _exec_api_fts(fts_or)

                if rows:
                    is_compact = (detail or "full").strip().lower() == "compact"
                    for row in rows:
                        entry = {
                            "type": row["type"],
                            "name": row["name"],
                            "framework": row["framework"] or "",
                            "parent_interface": row["parent_interface"] or "",
                            "data_type": row["data_type"] or "",
                            "readonly": bool(row["readonly"]),
                            "declared_in": row["declared_in"]
                        }
                        if not is_compact:
                            entry["description"] = sanitize_doc_text(row["description"] or "", strip_example=True, max_chars=140)
                        results.append(entry)
                    return results
            except Exception as e:
                logger.debug(f"FTS5 API search fallback to LIKE: {e}")

        # 1. Search Interfaces
        if filter_type in ("all", "interface"):
            cursor.execute("""
                SELECT 'interface' as type, name, description, framework, '' as parent_interface, '' as data_type, 0 as readonly, name as declared_in
                FROM interfaces 
                WHERE name LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\'
                LIMIT ?
            """, (search_pattern, search_pattern, limit))
            for row in cursor.fetchall():
                results.append({
                    "type": row["type"],
                    "name": row["name"],
                    "description": sanitize_doc_text(row["description"] or "", strip_example=True, max_chars=140),
                    "framework": row["framework"],
                    "parent_interface": "",
                    "data_type": "",
                    "readonly": False,
                    "declared_in": row["declared_in"]
                })

        # 2. Search Enums
        if filter_type in ("all", "enum") and (limit is None or len(results) < limit):
            rem = limit - len(results) if limit else 50
            cursor.execute("""
                SELECT 'enum' as type, name, description, '' as framework, '' as parent_interface, '' as data_type, 0 as readonly, name as declared_in
                FROM enums 
                WHERE name LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\' OR values_json LIKE ? ESCAPE '\\'
                LIMIT ?
            """, (search_pattern, search_pattern, search_pattern, rem))
            for row in cursor.fetchall():
                results.append({
                    "type": row["type"],
                    "name": row["name"],
                    "description": row["description"] or "",
                    "framework": "",
                    "parent_interface": "",
                    "data_type": "",
                    "readonly": False,
                    "declared_in": row["declared_in"]
                })

        # 3. Search Properties
        if filter_type in ("all", "property") and (limit is None or len(results) < limit):
            rem = limit - len(results) if limit else 50
            cursor.execute("""
                SELECT 'property' as type, interface_name || '.' || name as name, '' as description, '' as framework,
                       interface_name as parent_interface, type as data_type, readonly, declared_in
                FROM properties
                WHERE name LIKE ? ESCAPE '\\'
                LIMIT ?
            """, (search_pattern, rem))
            for row in cursor.fetchall():
                results.append({
                    "type": row["type"],
                    "name": row["name"],
                    "description": "",
                    "framework": "",
                    "parent_interface": row["parent_interface"],
                    "data_type": row["data_type"],
                    "readonly": bool(row["readonly"]),
                    "declared_in": row["declared_in"]
                })

        # 4. Search Methods
        if filter_type in ("all", "method") and (limit is None or len(results) < limit):
            rem = limit - len(results) if limit else 50
            cursor.execute("""
                SELECT 'method' as type, interface_name || '.' || name as name, '' as description, '' as framework,
                       interface_name as parent_interface, return_type as data_type, 0 as readonly, declared_in
                FROM methods
                WHERE name LIKE ? ESCAPE '\\'
                LIMIT ?
            """, (search_pattern, rem))
            for row in cursor.fetchall():
                results.append({
                    "type": row["type"],
                    "name": row["name"],
                    "description": "",
                    "framework": "",
                    "parent_interface": row["parent_interface"],
                    "data_type": row["data_type"],
                    "readonly": False,
                    "declared_in": row["declared_in"]
                })

        if not results and _allow_synonym:
            alt_queries = expand_bilingual_queries(query)
            seen_names = set()
            target_limit = limit if limit else 20
            # Pass 1: strict AND across bilingual candidates
            for alt_q in alt_queries:
                for item in self.search(
                    alt_q, item_type=item_type, limit=target_limit, _allow_synonym=False, detail=detail, _allow_or=False
                ):
                    key = (item["type"], item["name"])
                    if key not in seen_names:
                        seen_names.add(key)
                        results.append(item)
                        if len(results) >= target_limit:
                            return results[:target_limit]
            # Pass 2: OR fallback across bilingual candidates only if strict AND missed
            if not results and _allow_or:
                for alt_q in alt_queries:
                    for item in self.search(
                        alt_q, item_type=item_type, limit=target_limit, _allow_synonym=False, detail=detail, _allow_or=True
                    ):
                        key = (item["type"], item["name"])
                        if key not in seen_names:
                            seen_names.add(key)
                            results.append(item)
                            if len(results) >= target_limit:
                                return results[:target_limit]
            # Pass 3: deferred original OR fallback for CJK mixed queries
            if not results and _allow_or and has_cjk and " " in q_clean:
                results = self.search(
                    query, item_type=item_type, limit=target_limit, _allow_synonym=False, detail=detail, _allow_or=True
                )

        return results[:limit] if limit else results

    def search_with_meta(
        self,
        query: str,
        item_type: Optional[str] = None,
        limit: int = 20,
        detail: str = "full",
    ) -> Dict[str, Any]:
        """Wrapper around search returning results plus total_available and has_more metadata in a single pass."""
        probe_limit = max(limit * 5, 200) if limit else 0
        all_hits = self.search(query=query, item_type=item_type, limit=probe_limit, detail=detail)
        total_avail = len(all_hits)
        hits = all_hits[:limit] if limit else all_hits
        return {
            "results": hits,
            "total_available": total_avail,
            "has_more": total_avail > len(hits),
        }

    def close(self) -> None:
        """Closes the current thread's SQLite database connection."""
        super().close()
        conns_lock = getattr(self, "_conns_lock", None)
        no_active_conns = True
        if conns_lock is not None:
            with conns_lock:
                no_active_conns = not self._conns
        if no_active_conns:
            comm_lock = getattr(self, "_comm_fts_lock", None)
            if comm_lock is not None:
                with comm_lock:
                    if getattr(self, "_comm_fts_conn", None) is not None:
                        try:
                            self._comm_fts_conn.close()
                        except Exception:
                            pass
                        self._comm_fts_conn = None

    def close_all(self) -> None:
        """Closes all tracked thread-local SQLite connections and the shared community FTS connection."""
        super().close_all()
        comm_lock = getattr(self, "_comm_fts_lock", None)
        if comm_lock is not None:
            with comm_lock:
                if getattr(self, "_comm_fts_conn", None) is not None:
                    try:
                        self._comm_fts_conn.close()
                    except Exception:
                        pass
                    self._comm_fts_conn = None


