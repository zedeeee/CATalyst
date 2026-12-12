"""
Builder Module for CATalyst.
Orchestrates the ETL pipeline: HTML Parsing -> Inheritance Fusion -> Usecase Extraction -> SQLite/JSON Export.
"""

import hashlib
import inspect
import json
import logging
import os
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from bs4 import BeautifulSoup
try:
    from tqdm import tqdm
except ImportError:
    def tqdm(iterable, *args, **kwargs):
        return iterable

from .html_parser import (
    CatiaHtmlParser,
    read_html_file,
)
from .inheritance import InheritanceTree
from .usecase_parser import UsecaseParser, _IGNORED_ANCHORS
from src.engine.text_utils import expand_camel_tokens
from src.engine.object_graph import materialize_object_edges

logger = logging.getLogger(__name__)

_PARALLEL_FILE_THRESHOLD = 64
_WORKER_HTML_PARSER: CatiaHtmlParser | None = None


def _get_worker_html_parser() -> CatiaHtmlParser:
    global _WORKER_HTML_PARSER
    if _WORKER_HTML_PARSER is None:
        _WORKER_HTML_PARSER = CatiaHtmlParser()
    return _WORKER_HTML_PARSER


def _extract_interface_from_soup(
    soup: BeautifulSoup,
    file_path: Path,
    html_parser: CatiaHtmlParser,
) -> dict[str, Any]:
    """Extract interface metadata from an already-parsed BeautifulSoup DOM."""
    return html_parser.parse_interface_soup(soup, framework=file_path.parent.name)


def _extract_usecases_from_soup(soup: BeautifulSoup, file_path: Path) -> list[dict[str, str]]:
    """Extract inline VBScript examples from an already-parsed BeautifulSoup DOM."""
    examples: list[dict[str, str]] = []
    top_pre_tags = [p for p in soup.find_all("pre") if p.find_parent("pre") is None]
    seen_hashes: set[str] = set()

    for pre in top_pre_tags:
        code_snippet = pre.get_text().strip()
        if not code_snippet:
            continue

        normalized_code = "\n".join(line.rstrip() for line in code_snippet.splitlines() if line.strip())
        code_hash = hashlib.sha256(normalized_code.encode("utf-8")).hexdigest()
        if code_hash in seen_hashes:
            continue
        seen_hashes.add(code_hash)

        context_name = "Overview"
        prev_a = pre.find_previous("a", attrs={"name": True})
        if prev_a and prev_a.get("name"):
            raw_ctx = prev_a["name"].strip()
            if raw_ctx and raw_ctx.lower() not in _IGNORED_ANCHORS:
                context_name = raw_ctx

        examples.append({
            "context": context_name,
            "code": code_snippet,
            "source_file": file_path.name,
        })

    return examples


def _parse_core_html_file(file_path_str: str) -> tuple[str, str, Any]:
    """
    Top-level picklable worker for ProcessPoolExecutor.
    Reads each HTML file once and builds a single BeautifulSoup DOM for both interface and usecase extraction.
    """
    file_path = Path(file_path_str)
    html_parser = _get_worker_html_parser()

    if file_path.name.startswith("enum_"):
        enum_data = html_parser.parse_enum(file_path)
        if enum_data["name"]:
            return ("enum", file_path.stem, enum_data)
        return ("skipped", file_path_str, None)

    if file_path.name.startswith("interface_"):
        html_content = read_html_file(file_path)
        soup = BeautifulSoup(html_content, "lxml")
        interface_data = _extract_interface_from_soup(soup, file_path, html_parser)
        if interface_data["name"]:
            usecases = _extract_usecases_from_soup(soup, file_path)
            return (
                "interface",
                file_path.stem,
                {
                    "data": interface_data,
                    "usecases": usecases,
                    "id": file_path.stem,
                },
            )
        return ("skipped", file_path_str, None)

    return ("skipped", file_path_str, None)


class CatalystBuilder:
    def __init__(
        self,
        raw_dir: str | Path,
        dist_dir: str | Path,
        db_filename: str = "catalyst.db",
        auto_commit: bool = True,
        workers: int | None = None,
        catia_release: str = "unknown",
        chm_sha256: str = "",
    ):
        self.raw_dir = Path(raw_dir)
        self.dist_dir = Path(dist_dir)
        self.db_path = self.dist_dir / db_filename
        self.tmp_db_path = self.db_path.with_name(f"{self.db_path.stem}.building{self.db_path.suffix}")
        self._auto_commit = auto_commit
        self.workers = workers if (workers is not None and workers > 0) else max(1, min((os.cpu_count() or 4), 8))
        self.catia_release = (catia_release or "unknown").strip() or "unknown"
        self.chm_sha256 = (chm_sha256 or "").strip()
        self.conn: sqlite3.Connection | None = None

        self.html_parser = CatiaHtmlParser()
        self.usecase_parser = UsecaseParser()

        jstree_path = self.raw_dir / "generated" / "interfaces" / "_index" / "jsTree.js"
        self.inheritance_tree = InheritanceTree(jstree_path)

        self._init_db()

    def _init_db(self):
        """Initializes the SQLite database schema in a staging file without touching the live DB."""
        self.dist_dir.mkdir(parents=True, exist_ok=True)
        self.cleanup_tmp()

        self.conn = sqlite3.connect(self.tmp_db_path)
        cursor = self.conn.cursor()

        cursor.execute("DROP TABLE IF EXISTS core_meta")
        cursor.execute("DROP TABLE IF EXISTS interfaces")
        cursor.execute("DROP TABLE IF EXISTS properties")
        cursor.execute("DROP TABLE IF EXISTS methods")
        cursor.execute("DROP TABLE IF EXISTS enums")
        cursor.execute("DROP TABLE IF EXISTS usecases")
        cursor.execute("DROP TABLE IF EXISTS method_caveats")

        # Core Build Metadata Table
        cursor.execute('''
            CREATE TABLE core_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        ''')

        # Interfaces Table
        cursor.execute('''
            CREATE TABLE interfaces (
                name TEXT PRIMARY KEY,
                framework TEXT,
                description TEXT,
                inheritance_chain TEXT
            )
        ''')
        
        # Properties Table (Flattened with declared_in & member description)
        cursor.execute('''
            CREATE TABLE properties (
                interface_name TEXT,
                name TEXT,
                type TEXT,
                readonly BOOLEAN,
                declared_in TEXT,
                description TEXT DEFAULT '',
                UNIQUE(interface_name, name),
                FOREIGN KEY(interface_name) REFERENCES interfaces(name)
            )
        ''')
        
        # Methods Table (Flattened with declared_in & member documentation)
        cursor.execute('''
            CREATE TABLE methods (
                interface_name TEXT,
                name TEXT,
                return_type TEXT,
                params_json TEXT,
                declared_in TEXT,
                description TEXT DEFAULT '',
                returns_desc TEXT DEFAULT '',
                UNIQUE(interface_name, name),
                FOREIGN KEY(interface_name) REFERENCES interfaces(name)
            )
        ''')
        
        # Enums Table
        cursor.execute('''
            CREATE TABLE enums (
                name TEXT PRIMARY KEY,
                description TEXT,
                values_json TEXT
            )
        ''')
        
        # Usecases Table (Dual-track: Official Ground Truth + Community Recipes)
        cursor.execute('''
            CREATE TABLE usecases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                interface_name TEXT,
                source TEXT DEFAULT 'official',
                title TEXT,
                workbench TEXT,
                tags TEXT,
                provenance_json TEXT,
                context TEXT,
                code TEXT,
                FOREIGN KEY(interface_name) REFERENCES interfaces(name)
            )
        ''')

        # Mined Static Caveats Table (FEAT-06)
        cursor.execute('''
            CREATE TABLE method_caveats (
                interface_name TEXT NOT NULL,
                member_name TEXT NOT NULL,
                member_kind TEXT DEFAULT 'method',
                category TEXT NOT NULL,
                severity TEXT DEFAULT 'WARNING',
                rule TEXT NOT NULL,
                source_text TEXT DEFAULT ''
            )
        ''')

        # FTS5 Virtual Tables for high-speed BM25 search (fail explicitly if unavailable)
        cursor.execute("DROP TABLE IF EXISTS usecases_fts")
        cursor.execute("DROP TABLE IF EXISTS apis_fts")
        cursor.execute('''
            CREATE VIRTUAL TABLE usecases_fts USING fts5(
                id UNINDEXED,
                interface_name,
                title,
                workbench,
                tags,
                context,
                code,
                content='usecases',
                content_rowid='id',
                tokenize = 'unicode61'
            )
        ''')
        cursor.execute('''
            CREATE VIRTUAL TABLE apis_fts USING fts5(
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
        ''')
        
        self.conn.commit()

    def build(self, commit: bool | None = None) -> Path:
        """Executes the full ETL build process into a temporary DB, then atomically commits if requested."""
        should_commit = self._auto_commit if commit is None else commit
        try:
            if self.conn is None:
                self._init_db()

            interfaces_dir = self.raw_dir / "generated" / "interfaces"
            if not interfaces_dir.exists():
                raise FileNotFoundError(f"Interfaces directory not found: {interfaces_dir}")

            htm_files = list(interfaces_dir.rglob("*.htm"))
            if not htm_files:
                raise FileNotFoundError(f"No HTML files found to process under: {interfaces_dir}")

            # Pass 1: Parse all base HTML files into memory (single-read + single-DOM)
            logger.info("Pass 1: Parsing HTML files...")
            raw_interfaces: dict[str, dict[str, Any]] = {}
            parsed_files = 0
            skipped_files = 0

            cursor = self.conn.cursor()

            candidate_files: list[Path] = []
            for file_path in htm_files:
                if "_index" in file_path.parts:
                    skipped_files += 1
                    continue
                if file_path.name.startswith(("enum_", "interface_")):
                    candidate_files.append(file_path)
                else:
                    skipped_files += 1

            use_patched_parsers = (
                getattr(self.html_parser.parse_interface, "__func__", None) is not CatiaHtmlParser.parse_interface
                or getattr(self.html_parser.parse_enum, "__func__", None) is not CatiaHtmlParser.parse_enum
                or getattr(self.usecase_parser.extract_examples, "__func__", None) is not UsecaseParser.extract_examples
            )

            def _record_parsed(kind: str, stem: str, payload: Any) -> None:
                nonlocal parsed_files, skipped_files
                if kind == "enum":
                    cursor.execute(
                        "INSERT OR REPLACE INTO enums (name, description, values_json) VALUES (?, ?, ?)",
                        (
                            payload["name"],
                            payload["description"],
                            json.dumps(payload["values"], ensure_ascii=False),
                        ),
                    )
                    parsed_files += 1
                elif kind == "interface":
                    raw_interfaces[stem] = payload
                    parsed_files += 1
                else:
                    skipped_files += 1

            if not use_patched_parsers and self.workers > 1 and len(candidate_files) >= _PARALLEL_FILE_THRESHOLD:
                logger.info(
                    f"Parsing {len(candidate_files)} HTML files across {self.workers} worker processes..."
                )
                file_strs = [str(p) for p in candidate_files]
                with ProcessPoolExecutor(max_workers=self.workers) as pool:
                    for kind, stem, payload in tqdm(
                        pool.map(_parse_core_html_file, file_strs, chunksize=32),
                        total=len(file_strs),
                        desc="Parsing HTML",
                    ):
                        _record_parsed(kind, stem, payload)
            else:
                for file_path in tqdm(candidate_files, desc="Parsing HTML"):
                    if use_patched_parsers:
                        if file_path.name.startswith("enum_"):
                            enum_data = self.html_parser.parse_enum(file_path)
                            if enum_data["name"]:
                                _record_parsed("enum", file_path.stem, enum_data)
                            else:
                                _record_parsed("skipped", file_path.stem, None)
                        elif file_path.name.startswith("interface_"):
                            interface_data = self.html_parser.parse_interface(file_path)
                            usecases = self.usecase_parser.extract_examples(file_path)
                            if interface_data["name"]:
                                _record_parsed(
                                    "interface",
                                    file_path.stem,
                                    {
                                        "data": interface_data,
                                        "usecases": usecases,
                                        "id": file_path.stem,
                                    },
                                )
                            else:
                                _record_parsed("skipped", file_path.stem, None)
                    else:
                        kind, stem, payload = _parse_core_html_file(str(file_path))
                        _record_parsed(kind, stem, payload)

            logger.info(f"HTML parsing complete: {parsed_files} parsed, {skipped_files} skipped.")

            # Pass 2: Inheritance Fusion and DB Insertion
            logger.info("Pass 2: Inheritance Fusion and Database Construction...")

            for class_id, payload in tqdm(raw_interfaces.items(), desc="Fusing Inheritance"):
                i_data = payload["data"]
                i_name = i_data["name"]

                # Resolve Ancestors
                ancestors_ids = self.inheritance_tree.get_ancestors(class_id)

                # Build actual name chain: Self -> Parent -> Grandparent
                ancestor_names = []
                for anc_id in ancestors_ids:
                    if anc_id in raw_interfaces:
                        ancestor_names.append(raw_interfaces[anc_id]["data"]["name"])

                chain_list = [i_name] + ancestor_names

                # Insert Base Interface
                cursor.execute(
                    "INSERT OR REPLACE INTO interfaces (name, framework, description, inheritance_chain) VALUES (?, ?, ?, ?)",
                    (i_name, i_data["framework"], i_data["description"], json.dumps(chain_list, ensure_ascii=False))
                )

                # Insert Usecases (deduplicated by interface, context, and code hash)
                inserted_usecase_hashes = set()
                for uc in payload["usecases"]:
                    code_norm = "\n".join(l.rstrip() for l in uc["code"].splitlines() if l.strip())
                    uc_hash = hashlib.sha256(f"{i_name}:{uc['context']}:{code_norm}".encode("utf-8")).hexdigest()
                    if uc_hash in inserted_usecase_hashes:
                        continue
                    inserted_usecase_hashes.add(uc_hash)
                    cursor.execute(
                        """
                        INSERT INTO usecases (interface_name, source, title, workbench, tags, provenance_json, context, code)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            i_name,
                            "official",
                            f"{i_name} Official Example ({uc['context']})",
                            i_data.get("framework", ""),
                            i_name.lower(),
                            json.dumps({"source": "V5Automation.chm"}, ensure_ascii=False),
                            uc["context"],
                            uc["code"]
                        )
                    )

                # Collect all properties and methods (start with self)
                # Use dictionary to override parent methods with child methods if overridden
                fused_props = {p["name"]: {**p, "declared_in": i_name} for p in i_data["properties"]}
                fused_methods = {m["name"]: {**m, "declared_in": i_name} for m in i_data["methods"]}

                # Traverse ancestors (closest first)
                for anc_id in ancestors_ids:
                    if anc_id in raw_interfaces:
                        anc_data = raw_interfaces[anc_id]["data"]
                        anc_name = anc_data["name"]

                        for p in anc_data["properties"]:
                            if p["name"] not in fused_props:
                                fused_props[p["name"]] = {**p, "declared_in": anc_name}

                        for m in anc_data["methods"]:
                            if m["name"] not in fused_methods:
                                fused_methods[m["name"]] = {**m, "declared_in": anc_name}

                # Insert Fused Properties
                for p_name, p_data in fused_props.items():
                    cursor.execute(
                        "INSERT OR REPLACE INTO properties (interface_name, name, type, readonly, declared_in, description) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            i_name,
                            p_name,
                            p_data["type"],
                            p_data["readonly"],
                            p_data["declared_in"],
                            p_data.get("description", ""),
                        )
                    )

                # Insert Fused Methods
                for m_name, m_data in fused_methods.items():
                    cursor.execute(
                        "INSERT OR REPLACE INTO methods (interface_name, name, return_type, params_json, declared_in, description, returns_desc) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            i_name,
                            m_name,
                            m_data["return_type"],
                            json.dumps(m_data["params"], ensure_ascii=False),
                            m_data["declared_in"],
                            m_data.get("description", ""),
                            m_data.get("returns_desc", ""),
                        )
                    )

            self.conn.commit()

            # Pass 3: Import Community Recipes
            logger.info("Pass 3: Importing Curated Community Recipes...")
            self.import_community_recipes()

            # Create COLLATE NOCASE & lookup indices for zero-scan queries
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_props_interface_nocase ON properties(interface_name COLLATE NOCASE)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_props_name_nocase ON properties(name COLLATE NOCASE)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_methods_interface_nocase ON methods(interface_name COLLATE NOCASE)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_methods_name_nocase ON methods(name COLLATE NOCASE)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_enums_name_nocase ON enums(name COLLATE NOCASE)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_usecases_interface_nocase ON usecases(interface_name COLLATE NOCASE)"
            )
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_usecases_lookup ON usecases(interface_name, context)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_usecases_source ON usecases(source)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_usecases_tags ON usecases(tags)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_usecases_workbench ON usecases(workbench)")
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_method_caveats_lookup "
                "ON method_caveats(interface_name COLLATE NOCASE, member_name COLLATE NOCASE)"
            )
            self.conn.commit()

            # Pass 4: Populate FTS5 Search Indexes, Object Graph & Static Method Caveats
            logger.info("Pass 4: Populating FTS5 Full-Text Search Indexes & Object Graph...")
            self._populate_fts_indexes(cursor)
            edge_count = materialize_object_edges(self.conn)
            logger.info(f"Materialized {edge_count} COM object graph navigation edges.")
            caveat_count = self._populate_method_caveats(cursor)
            logger.info(f"Populated {caveat_count} static method/property caveats.")

            core_meta_rows = [
                ("schema_version", "2"),
                ("catia_release", self.catia_release),
                ("chm_sha256", self.chm_sha256),
                ("built_at", datetime.now().astimezone().isoformat(timespec="seconds")),
                ("parsed_files", str(parsed_files)),
                ("skipped_files", str(skipped_files)),
                ("method_caveat_count", str(caveat_count)),
            ]
            cursor.executemany("INSERT OR REPLACE INTO core_meta(key, value) VALUES(?, ?)", core_meta_rows)
            cursor.execute("ANALYZE")
            self.conn.commit()
        except Exception:
            self.cleanup_tmp()
            raise
        finally:
            self.close()

        if should_commit:
            return self.commit_atomic()

        logger.info(f"Staging build complete. Temporary database ready at {self.tmp_db_path}")
        return self.tmp_db_path

    def commit_atomic(self) -> Path:
        """Atomically replaces the live DB with the completed temporary DB."""
        self.close()
        if not self.tmp_db_path.exists():
            raise FileNotFoundError(f"Staging database not found: {self.tmp_db_path}")

        try:
            os.replace(self.tmp_db_path, self.db_path)
        except PermissionError:
            logger.warning(f"Target DB {self.db_path} is locked; copying via SQLite backup API...")
            src_conn = sqlite3.connect(self.tmp_db_path)
            dst_conn = sqlite3.connect(self.db_path)
            try:
                src_conn.backup(dst_conn)
            except sqlite3.OperationalError as exc:
                logger.error(f"SQLite backup fallback failed for {self.db_path}: {exc}")
                raise
            finally:
                dst_conn.close()
                src_conn.close()
            self.cleanup_tmp()
        else:
            # Remove any stray WAL/SHM sidecars of the staging file
            for sidecar in (Path(f"{self.tmp_db_path}-wal"), Path(f"{self.tmp_db_path}-shm")):
                try:
                    sidecar.unlink(missing_ok=True)
                except OSError:
                    pass

        logger.info(f"Build complete. Database saved to {self.db_path}")
        return self.db_path

    def cleanup_tmp(self) -> None:
        """Closes any open staging connection and removes temporary staging files."""
        self.close()
        for path in (
            self.tmp_db_path,
            Path(f"{self.tmp_db_path}-wal"),
            Path(f"{self.tmp_db_path}-shm"),
        ):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug(f"Could not remove staging file {path}: {exc}")

    def _populate_fts_indexes(self, cursor: sqlite3.Cursor):
        """Populates FTS5 virtual tables from structured relational tables (fails explicitly on error)."""
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='usecases_fts'")
        if not cursor.fetchone():
            raise RuntimeError("FTS5 virtual table 'usecases_fts' is missing.")
        cursor.execute("INSERT INTO usecases_fts(usecases_fts) VALUES('rebuild')")

        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='apis_fts'")
        if not cursor.fetchone():
            raise RuntimeError("FTS5 virtual table 'apis_fts' is missing.")
        cursor.execute("DELETE FROM apis_fts")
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

        for iface, name, ptype, ro, decl, desc in cursor.execute(
            "SELECT interface_name, name, COALESCE(type, ''), readonly, COALESCE(declared_in, ''), COALESCE(description, '') FROM properties"
        ).fetchall():
            full_name = f"{iface}.{name}"
            is_inh = 0 if (not decl or decl.lower() == iface.lower()) else 1
            fts_rows.append(("property", full_name, expand_camel_tokens(name), desc, "", iface, decl, ptype, ro, is_inh))

        for iface, name, rtype, decl, desc, ret_desc in cursor.execute(
            "SELECT interface_name, name, COALESCE(return_type, ''), COALESCE(declared_in, ''), COALESCE(description, ''), COALESCE(returns_desc, '') FROM methods"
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
        self.conn.commit()
        logger.info("Successfully populated FTS5 full-text search indexes.")

    def _populate_method_caveats(self, cursor: sqlite3.Cursor) -> int:
        """Mine static implementation caveats from CHM member docs and materialize into method_caveats."""
        try:
            from src.engine import caveat_miner as caveat_miner_mod
        except ImportError as exc:
            logger.warning(f"caveat_miner unavailable, skipping method_caveats population: {exc}")
            return 0

        docs_db_candidate = self.dist_dir / "local" / "catalyst_docs.db"
        raw_caveats: list[dict[str, Any]] = []
        try:
            mine_all = getattr(caveat_miner_mod, "mine_all_caveats", None)
            if callable(mine_all):
                sig = inspect.signature(mine_all)
                params = sig.parameters
                kwargs: dict[str, Any] = {}
                if "conn" in params:
                    kwargs["conn"] = self.conn
                elif "core_db_path" in params:
                    kwargs["core_db_path"] = self.tmp_db_path
                    if "docs_db_path" in params:
                        kwargs["docs_db_path"] = docs_db_candidate
                if kwargs:
                    raw_caveats = mine_all(**kwargs) or []
                elif len(params) >= 1:
                    raw_caveats = mine_all(self.tmp_db_path) or []
                else:
                    raw_caveats = mine_all() or []
            else:
                miner = caveat_miner_mod.CaveatMiner(
                    core_db_path=self.tmp_db_path,
                    docs_db_path=docs_db_candidate,
                )
                raw_caveats = miner.mine_caveats()
        except Exception as exc:
            logger.warning(f"Caveat mining skipped due to error: {exc}")
            return 0

        default_severities = {
            "FOLDER_PATH_CONTRACT": "WARNING",
            "BATCH_MODE_ONLY": "WARNING",
            "SILENT_NOOP_BEHAVIOR": "WARNING",
            "INLINE_WORKAROUND_COMMENT": "WARNING",
            "SAMPLE_TRAILING_SEP": "WARNING",
            "STRICT_PRECONDITION": "INFO",
        }
        rows: list[tuple[str, str, str, str, str, str, str]] = []
        seen: set[tuple[str, str, str, str]] = set()
        for item in raw_caveats:
            if not isinstance(item, dict):
                continue
            iface = str(item.get("interface_name") or item.get("interface") or "").strip()
            member = str(item.get("member_name") or item.get("member") or "").strip()
            category = str(item.get("category") or "").strip()
            if not iface or not member or not category:
                continue
            member_kind = str(item.get("member_kind") or "method").strip() or "method"
            severity = str(item.get("severity") or default_severities.get(category, "WARNING")).strip()
            rule = str(item.get("rule") or item.get("rationale") or "").strip()
            source_text = str(item.get("source_text") or item.get("evidence") or "").strip()
            dedup_key = (iface.lower(), member.lower(), member_kind.lower(), category)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            rows.append((iface, member, member_kind, category, severity, rule, source_text))

        cursor.execute("DELETE FROM method_caveats")
        if rows:
            cursor.executemany(
                "INSERT INTO method_caveats "
                "(interface_name, member_name, member_kind, category, severity, rule, source_text) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        self.conn.commit()
        return len(rows)

    def import_community_recipes(self, recipes_path: str | Path | None = None):
        """Imports all curated community recipes from data/recipes/*.json into the usecases table."""
        if recipes_path is None:
            recipes_target = Path(__file__).resolve().parent.parent.parent / "data" / "recipes"
        else:
            recipes_target = Path(recipes_path)

        if not recipes_target.exists():
            logger.info(f"Community recipes path not found at {recipes_target}, skipping.")
            return

        if recipes_target.is_dir():
            recipe_files = sorted(recipes_target.glob("*.json"))
        else:
            recipe_files = [recipes_target]

        if not recipe_files:
            logger.info(f"No recipe JSON files found under {recipes_target}, skipping.")
            return

        cursor = self.conn.cursor()
        inserted_count = 0
        for json_file in recipe_files:
            with open(json_file, "r", encoding="utf-8") as f:
                recipes = json.load(f)
            if not isinstance(recipes, list):
                raise ValueError(f"Expected a JSON list in recipe file {json_file}, got {type(recipes).__name__}")
            for item in recipes:
                if not isinstance(item, dict):
                    raise ValueError(f"Expected recipe object dict in {json_file}, got {type(item).__name__}")
                cursor.execute(
                    """
                    INSERT INTO usecases (interface_name, source, title, workbench, tags, provenance_json, context, code)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.get("interface_name", "General"),
                        "community",
                        item.get("title", ""),
                        item.get("workbench", ""),
                        item.get("tags", ""),
                        json.dumps(item.get("provenance", {}), ensure_ascii=False),
                        item.get("description", ""),
                        item.get("code", ""),
                    ),
                )
                inserted_count += 1
        self.conn.commit()
        logger.info(f"Successfully imported {inserted_count} community recipes from {len(recipe_files)} file(s).")

    def close(self):
        """Closes the underlying SQLite database connection."""
        if hasattr(self, 'conn') and self.conn:
            self.conn.close()
            self.conn = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None:
            self.cleanup_tmp()
        else:
            self.close()

    def __del__(self):
        self.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    builder = CatalystBuilder(raw_dir="data/raw", dist_dir="dist")
    builder.build()
