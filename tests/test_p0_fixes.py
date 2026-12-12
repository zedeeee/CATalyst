"""
Regression tests covering P0-01 through P0-07 fixes on isolated synthetic databases.
Safe to run in clean clones without dist/catalyst.db or dist/local/catalyst_docs.db.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
from pathlib import Path

import pytest

from src.engine import db as db_mod
from src.engine import pitfalls as pitfalls_mod
from src.engine.db import CatalystDB
from src.engine.docs_db import CatalystDocsDB
from src.engine.formatter import sanitize_doc_text
from src.engine.pitfalls import get_interface_pitfalls, get_method_pitfall
from src.tools.linkage_diff_reporter import generate_linkage_report
from tests.conftest import build_synthetic_core_db


def _init_synthetic_docs_db(
    db_path: Path,
    *,
    with_entry_kind: bool = True,
    with_doc_api_links: bool = True,
) -> Path:
    """Create a minimal synthetic catalyst_docs.db for P0 tests."""
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.executescript(
        """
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
            linked_files_json TEXT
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
            content TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE doc_pages_fts USING fts5(
            title,
            ix_keywords,
            options_anchors,
            headings,
            warnings,
            body_text,
            content='doc_pages',
            content_rowid='id',
            tokenize='unicode61'
        );
        CREATE VIRTUAL TABLE doc_samples_fts USING fts5(
            module,
            filename,
            rel_path,
            content,
            content='doc_samples',
            content_rowid='id',
            tokenize='unicode61'
        );
        """
    )
    if with_entry_kind:
        cur.execute(
            """
            CREATE TABLE catnls_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_stem TEXT NOT NULL,
                nls_key TEXT NOT NULL,
                text TEXT NOT NULL,
                is_option_file INTEGER DEFAULT 0,
                entry_kind TEXT DEFAULT 'ui'
            )
            """
        )
    else:
        cur.execute(
            """
            CREATE TABLE catnls_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_stem TEXT NOT NULL,
                nls_key TEXT NOT NULL,
                text TEXT NOT NULL,
                is_option_file INTEGER DEFAULT 0
            )
            """
        )
    cur.execute(
        """
        CREATE VIRTUAL TABLE catnls_fts USING fts5(
            file_stem,
            nls_key,
            text,
            content='catnls_entries',
            content_rowid='id',
            tokenize='unicode61'
        )
        """
    )
    if with_doc_api_links:
        cur.execute(
            """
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
            )
            """
        )
    cur.execute("INSERT INTO docs_meta VALUES ('catia_release', 'B27')")
    cur.execute("INSERT INTO docs_meta VALUES ('portable_relative_paths', 'true')")
    conn.commit()
    conn.close()
    return db_path


# ---------------------------------------------------------------------------
# P0-01: FTS5 bm25() weight alignment with UNINDEXED columns
# ---------------------------------------------------------------------------


def test_p0_01_title_ranks_before_workbench_for_official_and_community_recipes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    core_db = build_synthetic_core_db(tmp_path / "core.db")
    conn = sqlite3.connect(core_db)
    # Insert workbench-hit row first (smaller id) and title-hit row second (larger id)
    conn.execute(
        "INSERT INTO usecases (interface_name, source, title, workbench, tags, provenance_json, context, code) "
        "VALUES (?, 'official', ?, ?, ?, NULL, ?, ?)",
        (
            "Pad",
            "Alpha Operation",
            "QuasarUniqueToken",
            "alpha",
            "alpha ctx",
            "Dim a\na = 1\na = 2",
        ),
    )
    conn.execute(
        "INSERT INTO usecases (interface_name, source, title, workbench, tags, provenance_json, context, code) "
        "VALUES (?, 'official', ?, ?, ?, NULL, ?, ?)",
        (
            "Prism",
            "QuasarUniqueToken Guide",
            "GeneralWB",
            "beta",
            "beta ctx",
            "Dim b\nb = 1\nb = 2",
        ),
    )
    conn.execute("DELETE FROM usecases_fts")
    conn.execute(
        "INSERT INTO usecases_fts (id, interface_name, title, workbench, tags, context, code) "
        "SELECT id, COALESCE(interface_name,''), COALESCE(title,''), COALESCE(workbench,''), "
        "COALESCE(tags,''), COALESCE(context,''), COALESCE(code,'') FROM usecases"
    )
    conn.commit()

    # Verify raw FTS5 BM25 ordering directly (id UNINDEXED -> weight 0.0, title=10.0 > workbench=2.0)
    fts_rows = conn.execute(
        """
        SELECT u.title, bm25(usecases_fts, 0.0, 6.0, 10.0, 2.0, 8.0, 4.0, 1.0) AS rank
        FROM usecases_fts fts
        JOIN usecases u ON fts.id = u.id
        WHERE usecases_fts MATCH '"QuasarUniqueToken"*'
        ORDER BY rank ASC
        """
    ).fetchall()
    conn.close()
    assert [r[0] for r in fts_rows] == ["QuasarUniqueToken Guide", "Alpha Operation"]

    # Prepare isolated community recipes JSON under tmp_path
    recipes_dir = tmp_path / "data" / "recipes"
    recipes_dir.mkdir(parents=True)
    (recipes_dir / "p0_01_recipes.json").write_text(
        json.dumps(
            [
                {
                    "interface_name": "Pad",
                    "title": "Alpha Community Entry",
                    "workbench": "NebulaUniqueToken",
                    "tags": "alpha",
                    "description": "alpha description",
                    "code": "x = 1",
                },
                {
                    "interface_name": "Prism",
                    "title": "NebulaUniqueToken Helper",
                    "workbench": "OtherWorkbench",
                    "tags": "beta",
                    "description": "beta description",
                    "code": "y = 1",
                },
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(db_mod, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("CATALYST_DB_PATH", str(core_db))

    db = CatalystDB(core_db)
    try:
        official_hits = db.search_recipes("QuasarUniqueToken", source="official", limit=5)
        assert len(official_hits) == 2
        assert official_hits[0]["title"] == "QuasarUniqueToken Guide"

        comm_hits = db.search_recipes("NebulaUniqueToken", source="community", limit=5)
        assert len(comm_hits) == 2
        assert comm_hits[0]["title"] == "NebulaUniqueToken Helper"

        # Verify apis_fts 10-column bm25() executes cleanly
        api_hits = db.search("Pad", item_type="interface", limit=5)
        assert api_hits and api_hits[0]["name"] == "Pad"
    finally:
        db.close_all()


# ---------------------------------------------------------------------------
# P0-02: Case-insensitive inline enum lookup (WHERE name COLLATE NOCASE IN ...)
# ---------------------------------------------------------------------------


def test_p0_02_inline_enums_case_insensitive_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    core_db = build_synthetic_core_db(tmp_path / "core.db")
    conn = sqlite3.connect(core_db)
    conn.execute(
        "INSERT INTO enums (name, description, values_json) VALUES (?, ?, ?)",
        (
            "CatPadType",
            "Pad extrusion type enum.",
            json.dumps(
                [
                    {"name": "catPadNormal", "value": 0, "description": "Normal pad"},
                    {"name": "catPadThick", "value": 1, "description": "Thick pad"},
                ]
            ),
        ),
    )
    conn.execute(
        "INSERT INTO methods (interface_name, name, return_type, params_json, declared_in, description, returns_desc) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "Pad",
            "SetPadType",
            "void",
            json.dumps([{"name": "iPadType", "type": "catpadtype"}]),
            "Pad",
            "Sets pad type.",
            "",
        ),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("CATALYST_DB_PATH", str(core_db))
    db = CatalystDB(core_db)
    try:
        res = db.get_interface("Pad", member_name="SetPadType", inline_enums=True)
        assert res is not None
        assert "referenced_enums" in res
        assert "CatPadType" in res["referenced_enums"]
        assert "0=catPadNormal" in res["referenced_enums"]["CatPadType"]
        assert "1=catPadThick" in res["referenced_enums"]["CatPadType"]
    finally:
        db.close_all()


# ---------------------------------------------------------------------------
# P0-03: get_api_linkages resolves doc: samples against doc_root, not install_root
# ---------------------------------------------------------------------------


def test_p0_03_get_api_linkages_routes_doc_samples_to_doc_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    doc_root = tmp_path / "B27doc" / "English" / "online"
    install_root = tmp_path / "B27" / "win_b64"
    rel_path = "CAAScdMat/samples/importMaterialLibrary.CATScript"

    # Place matching file under BOTH roots so only correct doc: prefix routing selects doc_root
    doc_sample_file = doc_root / rel_path
    doc_sample_file.parent.mkdir(parents=True, exist_ok=True)
    doc_sample_file.write_text("' doc root sample\n", encoding="utf-8")

    install_decoy_file = install_root / rel_path
    install_decoy_file.parent.mkdir(parents=True, exist_ok=True)
    install_decoy_file.write_text("' install root decoy\n", encoding="utf-8")

    docs_db_path = _init_synthetic_docs_db(tmp_path / "catalyst_docs.db")
    conn = sqlite3.connect(docs_db_path)
    conn.execute(
        "INSERT INTO doc_api_links "
        "(interface_name, member_name, target_type, ref_id, rel_path, title, line_no, code_snippet, official_note) "
        "VALUES (?, ?, 'sample', ?, ?, ?, ?, ?, ?)",
        (
            "Material",
            "PutIcon",
            f"doc:{rel_path}",
            rel_path,
            "importMaterialLibrary.CATScript",
            42,
            "oMaterial.PutIcon(sFolderIcon & sSep)",
            "",
        ),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("CATALYST_DOC_ROOT", str(doc_root))
    monkeypatch.setenv("CATALYST_INSTALL_ROOT", str(install_root))
    monkeypatch.setenv("CATALYST_DOCS_DB_PATH", str(docs_db_path))

    docs_db = CatalystDocsDB(docs_db_path)
    try:
        links = docs_db.get_api_linkages("Material", "PutIcon")
        samples = links["linked_sample_scripts"]
        assert len(samples) == 1
        resolved_abs = Path(samples[0]["abs_path"]).resolve()
        assert resolved_abs == doc_sample_file.resolve()
        assert doc_root.resolve() in resolved_abs.parents
        assert install_root.resolve() not in resolved_abs.parents
    finally:
        docs_db.close_all()


# ---------------------------------------------------------------------------
# P0-06: Thread safety, close_all(), readonly DB resilience, pitfalls shallow copy
# ---------------------------------------------------------------------------


def test_p0_06_concurrent_db_queries_and_close_all(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    core_db = build_synthetic_core_db(tmp_path / "core.db")
    monkeypatch.setenv("CATALYST_DB_PATH", str(core_db))
    db = CatalystDB(core_db)
    errors: list[BaseException] = []
    num_threads = 6
    barrier = threading.Barrier(num_threads)

    def _worker():
        try:
            barrier.wait(timeout=5)
            for _ in range(10):
                iface = db.get_interface("Pad", member_name="GetDirection")
                assert iface is not None
                assert iface["name"] == "Pad"
                recipes = db.search_recipes("step", limit=3)
                assert isinstance(recipes, list)
        except BaseException as exc:  # pragma: no cover - captured for assertion
            errors.append(exc)

    try:
        threads = [threading.Thread(target=_worker) for _ in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
            assert not t.is_alive()
        assert errors == []

        # Concurrent close_all() calls must be idempotent and exception-free
        close_barrier = threading.Barrier(4)

        def _closer():
            try:
                close_barrier.wait(timeout=5)
                db.close_all()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        closers = [threading.Thread(target=_closer) for _ in range(4)]
        for t in closers:
            t.start()
        for t in closers:
            t.join(timeout=10)
            assert not t.is_alive()
        assert errors == []
        assert len(db._conns) == 0

        # Re-open after close_all() works cleanly
        assert db.get_interface("Pad") is not None
    finally:
        db.close_all()


def test_p0_06_readonly_docs_db_does_not_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    # Omit entry_kind column and doc_api_links table to exercise both self-heal write paths
    docs_db_path = _init_synthetic_docs_db(
        tmp_path / "readonly_docs.db",
        with_entry_kind=False,
        with_doc_api_links=False,
    )
    conn = sqlite3.connect(docs_db_path)
    conn.execute(
        "INSERT INTO catnls_entries (file_stem, nls_key, text, is_option_file) VALUES (?, ?, ?, ?)",
        (
            "CATCuiOptionEditor",
            "CATCuiOptionEditor.Catalog.Option",
            "Allow family component dynamic resolution in catalog",
            1,
        ),
    )
    conn.execute("INSERT INTO catnls_fts(catnls_fts) VALUES('rebuild')")
    conn.commit()
    conn.close()

    os.chmod(docs_db_path, stat.S_IREAD)
    monkeypatch.setenv("CATALYST_DOCS_DB_PATH", str(docs_db_path))
    docs_db = CatalystDocsDB(docs_db_path)
    try:
        settings = docs_db.search_settings("catalog")
        assert settings["total_nls_matches"] >= 1
        assert settings["nls_entries"][0]["nls_key"] == "CATCuiOptionEditor.Catalog.Option"

        links = docs_db.get_api_linkages("Material", "PutIcon")
        assert links["linked_official_docs"] == []
        assert links["linked_sample_scripts"] == []
    finally:
        docs_db.close_all()
        os.chmod(docs_db_path, stat.S_IWRITE | stat.S_IREAD)


def test_p0_06_pitfalls_returns_shallow_copy_without_cache_mutation():
    p1 = get_method_pitfall("Material", "PutIcon")
    assert p1 is not None
    original_summary = p1["summary"]
    p1["summary"] = "MUTATED_SUMMARY"
    p1["extra_key"] = "SHOULD_NOT_PERSIST"

    p2 = get_method_pitfall("Material", "PutIcon")
    assert p2 is not None
    assert p2["summary"] == original_summary
    assert "extra_key" not in p2

    iface_pitfalls = get_interface_pitfalls("Material")
    assert "puticon" in iface_pitfalls
    iface_pitfalls["puticon"]["summary"] = "MUTATED_AGAIN"
    iface_pitfalls["fake_member"] = {"severity": "LOW"}

    iface_pitfalls_fresh = get_interface_pitfalls("Material")
    assert "fake_member" not in iface_pitfalls_fresh
    assert iface_pitfalls_fresh["puticon"]["summary"] == original_summary


# ---------------------------------------------------------------------------
# P0-07: sanitize_doc_text precision, base-class Pitfall inheritance & reporter
# ---------------------------------------------------------------------------


def test_p0_07_sanitize_doc_text_preserves_inline_for_example_phrase():
    text = "Use this option, for example when exporting STEP."
    assert sanitize_doc_text(text, strip_example=True) == text

    with_chm_example = "Sets the pad direction. Example: Sub CATMain() End Sub"
    assert sanitize_doc_text(with_chm_example, strip_example=True) == "Sets the pad direction."


def test_p0_07_subclass_inherits_base_class_pitfall_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    core_db = build_synthetic_core_db(tmp_path / "core.db")
    conn = sqlite3.connect(core_db)
    conn.execute(
        "INSERT INTO methods (interface_name, name, return_type, params_json, declared_in, description, returns_desc) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "PartDocument",
            "ExportData",
            "void",
            json.dumps([{"name": "fileName", "type": "CATBSTR"}, {"name": "format", "type": "CATBSTR"}]),
            "Document",
            "Exports the document data.",
            "",
        ),
    )
    conn.commit()
    conn.close()

    tmp_pitfalls = tmp_path / "pitfalls.json"
    tmp_pitfalls.write_text(
        json.dumps(
            [
                {
                    "interface": "Document",
                    "member": "ExportData",
                    "severity": "HIGH",
                    "category": "RUNTIME_ENVIRONMENT",
                    "summary": "Target file must not already exist when DisplayFileAlerts is False.",
                    "safe_pattern": "if os.path.exists(out): os.remove(out)",
                }
            ]
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(pitfalls_mod, "PITFALLS_JSON_PATH", tmp_pitfalls)
    monkeypatch.setattr(pitfalls_mod, "_CACHED_MTIME", None)
    monkeypatch.setattr(pitfalls_mod, "_CACHED_MAP", None)
    monkeypatch.setenv("CATALYST_DB_PATH", str(core_db))

    db = CatalystDB(core_db)
    try:
        res = db.get_interface("PartDocument", member_name="ExportData")
        assert res is not None
        assert len(res["methods"]) == 1
        m = res["methods"][0]
        assert m["declared_in"] == "Document"
        assert "pitfall_warning" in m
        assert m["pitfall_warning"]["interface"] == "Document"
        assert m["pitfall_warning"]["severity"] == "HIGH"
    finally:
        db.close_all()


def test_p0_07_generate_linkage_report_real_counts_on_synthetic_dbs(tmp_path: Path):
    core_db = build_synthetic_core_db(tmp_path / "core.db")
    docs_db = _init_synthetic_docs_db(tmp_path / "catalyst_docs.db")
    conn = sqlite3.connect(docs_db)
    conn.execute(
        "INSERT INTO doc_pages (doc_id, module, solution, product_name, category, title, summary, warnings, body_text) "
        "VALUES ('ug/doc1.htm', 'ug', 'Infra', 'Infra', 'user_guide', 'Doc 1', '', '', 'Body')"
    )
    conn.execute(
        "INSERT INTO doc_samples (sample_id, source, module, filename, ext, rel_path, size_bytes, is_binary, content) "
        "VALUES ('s1', 'doc_samples', 'mat', 'matSample.CATScript', '.catscript', 'CAAScdMat/samples/matSample.CATScript', 50, 0, 'Sub CATMain()')"
    )
    conn.execute(
        "INSERT INTO doc_api_links "
        "(interface_name, member_name, target_type, ref_id, rel_path, title, line_no, code_snippet, official_note) "
        "VALUES ('SystemConfiguration', 'ServicePack', 'sample', 's1', 'CAAScdMat/samples/matSample.CATScript', 'matSample.CATScript', 1, 'sp = sc.ServicePack', '')"
    )
    conn.commit()
    conn.close()

    out_md = tmp_path / "linkage_diff.md"
    metrics = generate_linkage_report(
        core_db_path=core_db,
        docs_db_path=docs_db,
        output_md_path=out_md,
    )
    assert metrics["total_doc_pages"] == 1
    assert metrics["total_doc_samples"] == 1
    assert metrics["total_links"] == 1
    assert metrics["sample_links"] == 1
    assert metrics["doc_links"] == 0
    content = out_md.read_text(encoding="utf-8")
    assert "`SystemConfiguration`" in content
    assert "`CAAScdMat/samples/matSample.CATScript`" in content
