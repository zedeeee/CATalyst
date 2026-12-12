"""
SQLite FTS5 Builder for CATalyst Offline Documentation Extension DB (catalyst_docs.db).
Produces a 100% portable, machine-independent database containing only relative POSIX paths.
Absolute paths are resolved dynamically at runtime from CATALYST_DOC_ROOT / CATALYST_INSTALL_ROOT.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

try:
    from tqdm import tqdm
except ImportError:
    def tqdm(iterable, *args, **kwargs):
        return iterable

from .docs_parser import (
    build_module_sample_lookup,
    classify_catnls_entry,
    collect_samples,
    detect_release_from_path,
    extract_setting_controllers_from_catnls,
    extract_setting_controllers_from_doc,
    init_doc_html_worker,
    iter_doc_html_tasks,
    link_catnls_stems_to_controllers,
    normalize_doc_root,
    normalize_install_root,
    parse_catnls_file,
    parse_catrsc_file,
    parse_doc_html_task_with_status,
    parse_toc_xml,
)
from src.engine.text_utils import expand_camel_tokens

logger = logging.getLogger(__name__)


class CatalystDocsBuilder:
    """Builds portable, version-aligned catalyst_docs.db with relative path references only."""

    def __init__(
        self,
        output_db: str | Path,
        doc_root: Optional[str | Path] = None,
        install_root: Optional[str | Path] = None,
        release: str = "",
        only_modules: Optional[Iterable[str]] = None,
        workers: Optional[int] = None,
    ) -> None:
        self.output_db = Path(output_db)
        self.doc_root = normalize_doc_root(Path(doc_root)) if doc_root else None
        self.install_root = normalize_install_root(Path(install_root)) if install_root else None
        self.release = (
            release.strip()
            or detect_release_from_path(self.doc_root)
            or detect_release_from_path(self.install_root)
            or "unknown"
        )
        self.only_modules = list(only_modules) if only_modules else None
        self.workers = workers if workers and workers > 0 else max(1, min((os.cpu_count() or 4), 8))

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        cur = conn.cursor()
        cur.executescript(
            """
            PRAGMA synchronous = OFF;
            PRAGMA journal_mode = MEMORY;
            PRAGMA temp_store = MEMORY;

            DROP TABLE IF EXISTS docs_meta;
            DROP TABLE IF EXISTS doc_pages_fts;
            DROP TABLE IF EXISTS doc_pages;
            DROP TABLE IF EXISTS catnls_fts;
            DROP TABLE IF EXISTS catnls_entries;
            DROP TABLE IF EXISTS doc_samples_fts;
            DROP TABLE IF EXISTS doc_samples;
            DROP TABLE IF EXISTS setting_controllers;

            CREATE TABLE docs_meta (
                key TEXT PRIMARY KEY,
                value TEXT
            );

            CREATE TABLE doc_pages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_id TEXT UNIQUE NOT NULL,
                module TEXT NOT NULL,
                solution TEXT,
                product_name TEXT,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                ix_keywords TEXT,
                options_anchors TEXT,
                headings TEXT,
                summary TEXT,
                warnings TEXT,
                body_text TEXT,
                images_json TEXT,
                linked_docs_json TEXT,
                linked_files_json TEXT,
                camel_tokens TEXT DEFAULT '',
                sections_toc_json TEXT DEFAULT '[]'
            );

            CREATE INDEX idx_doc_pages_module ON doc_pages(module);
            CREATE INDEX idx_doc_pages_category ON doc_pages(category);
            CREATE INDEX idx_doc_pages_solution ON doc_pages(solution);

            CREATE VIRTUAL TABLE doc_pages_fts USING fts5(
                title,
                ix_keywords,
                options_anchors,
                headings,
                warnings,
                body_text,
                camel_tokens,
                content='doc_pages',
                content_rowid='id',
                tokenize='unicode61'
            );

            CREATE TABLE catnls_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_stem TEXT NOT NULL,
                nls_key TEXT NOT NULL,
                text TEXT NOT NULL,
                is_option_file INTEGER DEFAULT 0,
                entry_kind TEXT DEFAULT 'ui',
                lang TEXT DEFAULT 'en'
            );

            CREATE INDEX idx_catnls_stem ON catnls_entries(file_stem);
            CREATE INDEX idx_catnls_opt ON catnls_entries(is_option_file);
            CREATE INDEX idx_catnls_kind ON catnls_entries(entry_kind);
            CREATE INDEX idx_catnls_lang ON catnls_entries(lang);

            CREATE VIRTUAL TABLE catnls_fts USING fts5(
                file_stem,
                nls_key,
                text,
                content='catnls_entries',
                content_rowid='id',
                tokenize='unicode61'
            );

            CREATE TABLE doc_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sample_id TEXT UNIQUE NOT NULL,
                source TEXT NOT NULL,
                module TEXT,
                filename TEXT NOT NULL,
                ext TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                size_bytes INTEGER,
                is_binary INTEGER DEFAULT 0,
                content TEXT NOT NULL,
                camel_tokens TEXT DEFAULT ''
            );

            CREATE INDEX idx_doc_samples_ext ON doc_samples(ext);
            CREATE INDEX idx_doc_samples_module ON doc_samples(module);
            CREATE INDEX idx_doc_samples_bin ON doc_samples(is_binary);

            CREATE VIRTUAL TABLE doc_samples_fts USING fts5(
                module,
                filename,
                rel_path,
                content,
                camel_tokens,
                content='doc_samples',
                content_rowid='id',
                tokenize='unicode61'
            );

            CREATE TABLE setting_controllers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                setting_att TEXT DEFAULT '',
                repository_name TEXT DEFAULT '',
                catsettings_file TEXT DEFAULT '',
                options_path TEXT DEFAULT '',
                nls_file_stem TEXT DEFAULT '',
                doc_id TEXT DEFAULT '',
                source TEXT DEFAULT 'caascr_settings',
                notes TEXT DEFAULT ''
            );

            CREATE INDEX idx_setting_ctrl_att ON setting_controllers(setting_att COLLATE NOCASE);
            CREATE INDEX idx_setting_ctrl_repo ON setting_controllers(repository_name COLLATE NOCASE);
            CREATE INDEX idx_setting_ctrl_nls ON setting_controllers(nls_file_stem COLLATE NOCASE);
            """
        )
        conn.commit()

    @staticmethod
    def _cleanup_tmp(tmp_db: Path) -> None:
        for path in (
            tmp_db,
            Path(f"{tmp_db}-wal"),
            Path(f"{tmp_db}-shm"),
        ):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug(f"Could not remove temporary docs DB file {path}: {exc}")

    def _replace_atomic(self, tmp_db: Path) -> None:
        try:
            os.replace(tmp_db, self.output_db)
        except PermissionError:
            logger.warning(f"Target DB {self.output_db} is locked; copying via SQLite backup API...")
            src_conn = sqlite3.connect(tmp_db)
            dst_conn = sqlite3.connect(self.output_db)
            try:
                src_conn.backup(dst_conn)
            except sqlite3.OperationalError as exc:
                logger.error(f"SQLite backup fallback failed for {self.output_db}: {exc}")
                raise
            finally:
                dst_conn.close()
                src_conn.close()
            self._cleanup_tmp(tmp_db)
        else:
            for sidecar in (Path(f"{tmp_db}-wal"), Path(f"{tmp_db}-shm")):
                try:
                    sidecar.unlink(missing_ok=True)
                except OSError:
                    pass

    def build(
        self,
        post_build_hook: Optional[Callable[[Path], Any]] = None,
    ) -> Dict[str, object]:
        t0 = time.perf_counter()
        self.output_db.parent.mkdir(parents=True, exist_ok=True)
        tmp_db = self.output_db.with_name(f"{self.output_db.stem}.building{self.output_db.suffix}")
        self._cleanup_tmp(tmp_db)

        try:
            conn = sqlite3.connect(tmp_db)
            try:
                self._init_schema(conn)
                page_count, skipped_pages, failed_pages = self._build_doc_pages(conn)
                nls_count, nls_zh_count = self._build_catnls(conn)
                sample_count, text_sample_count, binary_sample_count = self._build_samples(conn)
                setting_ctrl_count = self._build_setting_controllers(conn)

                logger.info("Rebuilding FTS5 external content indexes...")
                cur = conn.cursor()
                cur.execute("INSERT INTO doc_pages_fts(doc_pages_fts) VALUES('rebuild')")
                cur.execute("INSERT INTO catnls_fts(catnls_fts) VALUES('rebuild')")
                cur.execute("INSERT INTO doc_samples_fts(doc_samples_fts) VALUES('rebuild')")

                elapsed = round(time.perf_counter() - t0, 2)
                # Portable metadata: intentionally omit machine-specific absolute paths.
                # Runtime path resolution reads CATALYST_DOC_ROOT / CATALYST_INSTALL_ROOT from MCP env.
                meta_rows = [
                    ("schema_version", "2"),
                    ("portable_relative_paths", "true"),
                    ("catia_release", self.release),
                    ("built_at", datetime.now().astimezone().isoformat(timespec="seconds")),
                    ("build_seconds", str(elapsed)),
                    ("page_count", str(page_count)),
                    ("skipped_doc_files", str(skipped_pages)),
                    ("failed_doc_files", str(failed_pages)),
                    ("nls_count", str(nls_count)),
                    ("nls_zh_count", str(nls_zh_count)),
                    ("sample_count", str(sample_count)),
                    ("text_sample_count", str(text_sample_count)),
                    ("binary_sample_count", str(binary_sample_count)),
                    ("setting_controller_count", str(setting_ctrl_count)),
                ]
                cur.executemany("INSERT OR REPLACE INTO docs_meta(key, value) VALUES(?, ?)", meta_rows)
                cur.execute("ANALYZE")
                conn.commit()
            finally:
                conn.close()

            if post_build_hook is not None:
                post_build_hook(tmp_db)

            self._replace_atomic(tmp_db)
        except Exception:
            self._cleanup_tmp(tmp_db)
            raise
        finally:
            self._cleanup_tmp(tmp_db)

        size_mb = round(self.output_db.stat().st_size / (1024 * 1024), 2)
        summary = {
            "output_db": str(self.output_db),
            "catia_release": self.release,
            "page_count": page_count,
            "skipped_doc_files": skipped_pages,
            "failed_doc_files": failed_pages,
            "nls_count": nls_count,
            "nls_zh_count": nls_zh_count,
            "sample_count": sample_count,
            "text_sample_count": text_sample_count,
            "binary_sample_count": binary_sample_count,
            "setting_controller_count": setting_ctrl_count,
            "size_mb": size_mb,
            "build_seconds": round(time.perf_counter() - t0, 2),
        }
        logger.info(
            f"Built portable {self.output_db} ({size_mb} MB) in {summary['build_seconds']}s: "
            f"{page_count} pages (skipped={skipped_pages}, failed={failed_pages}), "
            f"{nls_count} CATNls entries, "
            f"{sample_count} samples ({text_sample_count} text + {binary_sample_count} binary)."
        )
        return summary

    def _build_doc_pages(self, conn: sqlite3.Connection) -> tuple[int, int, int]:
        if not self.doc_root or not self.doc_root.exists():
            logger.info("No doc_root provided or path missing; skipping HTML User's Guide indexing.")
            return 0, 0, 0

        toc_map = parse_toc_xml(self.doc_root)
        sample_lookup = build_module_sample_lookup(self.doc_root)
        tasks = iter_doc_html_tasks(
            self.doc_root, toc_map, sample_lookup=None, only_modules=self.only_modules
        )
        logger.info(f"Indexing {len(tasks)} HTML documentation files using {self.workers} workers...")

        cur = conn.cursor()
        batch: List[tuple] = []
        inserted = 0
        skipped = 0
        failed = 0

        def _flush() -> None:
            nonlocal inserted
            if not batch:
                return
            cur.executemany(
                """
                INSERT OR REPLACE INTO doc_pages (
                    doc_id, module, solution, product_name, category,
                    title, ix_keywords, options_anchors, headings,
                    summary, warnings, body_text, images_json,
                    linked_docs_json, linked_files_json,
                    camel_tokens, sections_toc_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                batch,
            )
            inserted += len(batch)
            batch.clear()

        def _row_from_res(res: Dict[str, object]) -> tuple:
            return (
                res["doc_id"],
                res["module"],
                res["solution"],
                res["product_name"],
                res["category"],
                res["title"],
                res["ix_keywords"],
                res["options_anchors"],
                res["headings"],
                res["summary"],
                res["warnings"],
                res["body_text"],
                json.dumps(res["images"], ensure_ascii=False),
                json.dumps(res["linked_docs"], ensure_ascii=False),
                json.dumps(res["linked_files"], ensure_ascii=False),
                res.get("camel_tokens", ""),
                json.dumps(res.get("sections_toc", []), ensure_ascii=False),
            )

        def _consume(status: str, res: Optional[Dict[str, object]]) -> None:
            nonlocal skipped, failed
            if status == "ok" and res is not None:
                batch.append(_row_from_res(res))
                if len(batch) >= 500:
                    _flush()
            elif status == "failed":
                failed += 1
            else:
                skipped += 1

        if self.workers > 1 and len(tasks) >= 50:
            with ProcessPoolExecutor(
                max_workers=self.workers,
                initializer=init_doc_html_worker,
                initargs=(sample_lookup,),
            ) as pool:
                for status, res in tqdm(
                    pool.map(parse_doc_html_task_with_status, tasks, chunksize=40),
                    total=len(tasks),
                    desc="Parsing HTML Docs",
                ):
                    _consume(status, res)
        else:
            init_doc_html_worker(sample_lookup)
            for t in tqdm(tasks, desc="Parsing HTML Docs"):
                status, res = parse_doc_html_task_with_status(t)
                _consume(status, res)

        _flush()
        conn.commit()
        logger.info(
            f"HTML docs parsing complete: {inserted} parsed, {skipped} skipped, {failed} failed."
        )
        return inserted, skipped, failed

    def _build_catnls(self, conn: sqlite3.Connection) -> tuple[int, int]:
        if not self.install_root or not self.install_root.exists():
            logger.info("No install_root provided or path missing; skipping CATNls indexing.")
            return 0, 0

        msg_dir = self.install_root / "resources" / "msgcatalog"
        if not msg_dir.exists():
            if list(self.install_root.glob("*.CATNls")) or (self.install_root / "Simplified_Chinese").is_dir():
                msg_dir = self.install_root
            else:
                logger.info(f"msgcatalog directory not found under {self.install_root}; skipping CATNls.")
                return 0, 0

        nls_files = sorted(msg_dir.glob("*.CATNls"))
        rsc_files = sorted(msg_dir.glob("*.CATRsc"))
        zh_dir = msg_dir / "Simplified_Chinese"
        zh_nls_files = sorted(zh_dir.glob("*.CATNls")) if zh_dir.is_dir() else []
        logger.info(
            f"Indexing {len(nls_files)} CATNls, {len(rsc_files)} CATRsc, "
            f"and {len(zh_nls_files)} Simplified_Chinese CATNls files from {msg_dir}..."
        )

        cur = conn.cursor()
        batch: List[tuple] = []
        inserted = 0
        zh_inserted = 0
        en_seen: set[tuple[str, str, str]] = set()
        insert_sql = (
            "INSERT INTO catnls_entries (file_stem, nls_key, text, is_option_file, entry_kind, lang) "
            "VALUES (?, ?, ?, ?, ?, ?)"
        )

        for fp in tqdm(nls_files, desc="Parsing CATNls"):
            for stem, key, val, is_opt in parse_catnls_file(fp):
                kind = classify_catnls_entry(stem, key, is_opt)
                en_seen.add((stem.lower(), key.lower(), val))
                batch.append((stem, key, val, is_opt, kind, "en"))
            if len(batch) >= 2000:
                cur.executemany(insert_sql, batch)
                inserted += len(batch)
                batch.clear()

        for fp in rsc_files:
            rsc_rows = parse_catrsc_file(fp)
            if rsc_rows:
                batch.extend((stem, key, val, is_opt, kind, "en") for stem, key, val, is_opt, kind in rsc_rows)
            if len(batch) >= 2000:
                cur.executemany(insert_sql, batch)
                inserted += len(batch)
                batch.clear()

        if batch:
            cur.executemany(insert_sql, batch)
            inserted += len(batch)
            batch.clear()

        for fp in tqdm(zh_nls_files, desc="Parsing Simplified_Chinese CATNls"):
            for stem, key, val, is_opt in parse_catnls_file(fp, prefer_cjk=True):
                if (stem.lower(), key.lower(), val) in en_seen:
                    continue
                kind = classify_catnls_entry(stem, key, is_opt)
                batch.append((stem, key, val, is_opt, kind, "zh"))
            if len(batch) >= 2000:
                cur.executemany(insert_sql, batch)
                zh_inserted += len(batch)
                inserted += len(batch)
                batch.clear()

        if batch:
            cur.executemany(insert_sql, batch)
            zh_inserted += len(batch)
            inserted += len(batch)
            batch.clear()

        conn.commit()
        return inserted, zh_inserted

    def _build_setting_controllers(self, conn: sqlite3.Connection) -> int:
        """Build *SettingAtt <-> .CATSettings <-> CATNls mapping table for bidirectional search_settings()."""
        cur = conn.cursor()
        records: List[Dict[str, str]] = []

        doc_rows = cur.execute(
            """
            SELECT doc_id, module, category, title, COALESCE(options_anchors, ''),
                   COALESCE(headings, ''), COALESCE(body_text, '')
            FROM doc_pages
            WHERE LOWER(module) = 'caascrsettings'
               OR category = 'options'
               OR body_text LIKE '%SettingAtt%'
               OR body_text LIKE '%CATSettings%'
               OR body_text LIKE '%CATBatGenXMLSet%'
            """
        ).fetchall()
        for doc_id, module, category, title, opt_anchors, headings, body_text in doc_rows:
            records.extend(
                extract_setting_controllers_from_doc(
                    doc_id=doc_id,
                    module=module,
                    category=category,
                    title=title,
                    options_anchors=opt_anchors,
                    headings=headings,
                    body_text=body_text,
                )
            )

        option_stems = [
            row[0]
            for row in cur.execute(
                "SELECT DISTINCT file_stem FROM catnls_entries WHERE is_option_file = 1 OR entry_kind = 'option'"
            ).fetchall()
        ]
        nls_setting_rows = cur.execute(
            """
            SELECT file_stem, nls_key, text, is_option_file
            FROM catnls_entries
            WHERE file_stem LIKE '%SettingAtt%'
               OR nls_key LIKE '%SettingAtt%'
               OR text LIKE '%SettingAtt%'
               OR text LIKE '%CATSettings%'
               OR text LIKE '%CATBatGenXMLSet%'
            """
        ).fetchall()
        if nls_setting_rows:
            records.extend(extract_setting_controllers_from_catnls(nls_setting_rows))

        link_catnls_stems_to_controllers(records, option_stems)

        deduped: List[tuple[str, str, str, str, str, str, str, str]] = []
        seen: set[tuple[str, str, str, str]] = set()
        for rec in records:
            att = (rec.get("setting_att") or "").strip()
            repo = (rec.get("repository_name") or "").strip()
            cat_file = (rec.get("catsettings_file") or "").strip()
            opt_path = (rec.get("options_path") or "").strip()
            nls_stem = (rec.get("nls_file_stem") or "").strip()
            doc_id = (rec.get("doc_id") or "").strip()
            source = (rec.get("source") or "caascr_settings").strip()
            notes = (rec.get("notes") or "").strip()
            if not att and not repo:
                continue
            key = (att.lower(), repo.lower(), nls_stem.lower(), doc_id.lower())
            if key in seen:
                continue
            seen.add(key)
            deduped.append((att, repo, cat_file, opt_path, nls_stem, doc_id, source, notes))

        if deduped:
            cur.executemany(
                """
                INSERT INTO setting_controllers (
                    setting_att, repository_name, catsettings_file,
                    options_path, nls_file_stem, doc_id, source, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                deduped,
            )
            conn.commit()
        return len(deduped)

    def _build_samples(self, conn: sqlite3.Connection) -> tuple[int, int, int]:
        samples = collect_samples(
            doc_root=self.doc_root,
            install_root=self.install_root,
            only_modules=self.only_modules,
        )
        if not samples:
            return 0, 0, 0
        text_cnt = sum(1 for s in samples if s["is_binary"] == 0)
        bin_cnt = len(samples) - text_cnt
        logger.info(
            f"Indexing {len(samples)} official sample files ({text_cnt} text + {bin_cnt} binary metadata)..."
        )
        cur = conn.cursor()
        cur.executemany(
            """
            INSERT OR REPLACE INTO doc_samples (
                sample_id, source, module, filename, ext, rel_path, size_bytes, is_binary, content, camel_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    s["sample_id"],
                    s["source"],
                    s["module"],
                    s["filename"],
                    s["ext"],
                    s["rel_path"],
                    s["size_bytes"],
                    s["is_binary"],
                    s["content"],
                    expand_camel_tokens(f"{s['module']} {s['filename']} {s['rel_path']}"),
                )
                for s in samples
            ],
        )
        conn.commit()
        return len(samples), text_cnt, bin_cnt
