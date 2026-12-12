"""
Tests for atomic DB builds (CatalystBuilder, CatalystDocsBuilder),
safe MCP config registration (UTF-8 BOM, backups, env cleanup),
and real SQL metrics in linkage_diff_reporter.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest import mock

import pytest

import install as installer
from src.parser.builder import CatalystBuilder
from src.parser.docs_builder import CatalystDocsBuilder
from src.tools.linkage_diff_reporter import generate_linkage_report


def _seed_existing_db(db_path: Path, marker: str = "LIVE_DB_OK") -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE sentinel (val TEXT)")
        conn.execute("INSERT INTO sentinel (val) VALUES (?)", (marker,))
        conn.commit()
    finally:
        conn.close()


def _read_sentinel(db_path: Path) -> str:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT val FROM sentinel").fetchone()
        return row[0] if row else ""
    finally:
        conn.close()


def _create_minimal_raw_html(raw_dir: Path) -> None:
    idx_dir = raw_dir / "generated" / "interfaces" / "_index"
    idx_dir.mkdir(parents=True, exist_ok=True)
    (idx_dir / "jsTree.js").write_text("", encoding="utf-8")

    fw_dir = raw_dir / "generated" / "interfaces" / "PartInterfaces"
    fw_dir.mkdir(parents=True, exist_ok=True)
    (fw_dir / "interface_SyntheticPad_1.htm").write_text(
        """
        <html><body>
        <h1>SyntheticPad</h1>
        <script>generatedFatherClass('interface_SyntheticPad_1','SyntheticPad','0');</script>
        <b><i>Synthetic pad fixture.</i></b><hr>
        <a name="FirstLimit"><dt>
        <table><tr><td>o Property <b>FirstLimit</b>( ) As <script>activateLink('Limit','')</script> (Read Only)</td></tr></table>
        <dl><dd>Returns the first limit.</dd></dl>
        </body></html>
        """,
        encoding="utf-8",
    )


def test_catalyst_builder_abort_preserves_existing_db_and_cleans_tmp(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw"
    dist_dir = tmp_path / "dist"
    _create_minimal_raw_html(raw_dir)

    live_db = dist_dir / "catalyst.db"
    _seed_existing_db(live_db, "ORIGINAL_CORE_DB")

    with CatalystBuilder(raw_dir=raw_dir, dist_dir=dist_dir) as builder:
        with mock.patch.object(
            builder.html_parser,
            "parse_interface",
            side_effect=RuntimeError("Simulated parse crash"),
        ):
            with pytest.raises(RuntimeError, match="Simulated parse crash"):
                builder.build()

    assert live_db.exists()
    assert _read_sentinel(live_db) == "ORIGINAL_CORE_DB"
    assert not (dist_dir / "catalyst.building.db").exists()


def test_catalyst_builder_atomic_staging_and_commit(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw"
    dist_dir = tmp_path / "dist"
    _create_minimal_raw_html(raw_dir)

    live_db = dist_dir / "catalyst.db"
    _seed_existing_db(live_db, "OLD_LIVE_DB")

    with CatalystBuilder(raw_dir=raw_dir, dist_dir=dist_dir, auto_commit=False) as builder:
        tmp_db = builder.build(commit=False)
        assert tmp_db == dist_dir / "catalyst.building.db"
        assert tmp_db.exists()
        # Live DB is untouched before commit_atomic()
        assert _read_sentinel(live_db) == "OLD_LIVE_DB"

        committed = builder.commit_atomic()
        assert committed == live_db
        assert not tmp_db.exists()

    conn = sqlite3.connect(live_db)
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM interfaces").fetchall()]
        assert "SyntheticPad" in names
    finally:
        conn.close()


def test_docs_builder_hook_failure_preserves_existing_db_and_cleans_tmp(tmp_path: Path) -> None:
    output_db = tmp_path / "dist" / "local" / "catalyst_docs.db"
    _seed_existing_db(output_db, "ORIGINAL_DOCS_DB")

    seen_hook_paths: list[Path] = []

    def _failing_linkage_hook(tmp_docs_db: Path) -> None:
        seen_hook_paths.append(tmp_docs_db)
        assert tmp_docs_db.name == "catalyst_docs.building.db"
        assert tmp_docs_db.exists()
        # Live DB must still be untouched while hook runs
        assert _read_sentinel(output_db) == "ORIGINAL_DOCS_DB"
        raise RuntimeError("Simulated LinkageBuilder failure")

    builder = CatalystDocsBuilder(output_db=output_db, doc_root=None, install_root=None, release="B27", workers=1)
    with pytest.raises(RuntimeError, match="Simulated LinkageBuilder failure"):
        builder.build(post_build_hook=_failing_linkage_hook)

    assert len(seen_hook_paths) == 1
    assert output_db.exists()
    assert _read_sentinel(output_db) == "ORIGINAL_DOCS_DB"
    assert not output_db.with_name("catalyst_docs.building.db").exists()


def test_register_mcp_config_bom_backups_and_clears_stale_env(tmp_path: Path) -> None:
    cfg_path = tmp_path / "mcp_config.json"
    initial_data = {
        "mcpServers": {
            "other-server": {"command": "node", "args": ["server.js"]},
            "catalyst": {
                "command": "uv",
                "args": ["run", "old.py"],
                "env": {
                    "CUSTOM_KEEP": "yes",
                    "CATALYST_DOC_ROOT": r"D:\Old\B21doc",
                    "CATALYST_INSTALL_ROOT": r"D:\Old\B21",
                },
            },
        }
    }
    # Write with UTF-8 BOM (common on Windows PowerShell Set-Content -Encoding UTF8)
    bom_bytes = b"\xef\xbb\xbf" + json.dumps(initial_data, indent=2).encode("utf-8")
    cfg_path.write_bytes(bom_bytes)

    doc_dir = tmp_path / "B27doc"
    inst_dir = tmp_path / "B27"
    doc_dir.mkdir()
    inst_dir.mkdir()

    # Run 1: updates config, creates .orig.bak
    out1, bak1 = installer.register_mcp_config(
        config_path=cfg_path,
        project_root=tmp_path / "CATalyst",
        uv_bin="uv",
        install_root=inst_dir,
        doc_root=doc_dir,
    )
    assert out1 == cfg_path
    assert bak1 is not None
    assert bak1.name == "mcp_config.json.orig.bak"
    assert bak1.read_bytes() == bom_bytes

    data1 = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert data1["mcpServers"]["other-server"] == initial_data["mcpServers"]["other-server"]
    assert data1["mcpServers"]["catalyst"]["env"]["CUSTOM_KEEP"] == "yes"
    assert data1["mcpServers"]["catalyst"]["env"]["CATALYST_DOC_ROOT"] == str(doc_dir.resolve())
    assert data1["mcpServers"]["catalyst"]["env"]["CATALYST_INSTALL_ROOT"] == str(inst_dir.resolve())

    # Run 2 (identical args): no content change -> no new backup created
    _, bak_noop = installer.register_mcp_config(
        config_path=cfg_path,
        project_root=tmp_path / "CATalyst",
        uv_bin="uv",
        install_root=inst_dir,
        doc_root=doc_dir,
    )
    assert bak_noop is None

    # Run 3: doc_root=None must clear stale CATALYST_DOC_ROOT and NOT overwrite .orig.bak
    _, bak2 = installer.register_mcp_config(
        config_path=cfg_path,
        project_root=tmp_path / "CATalyst",
        uv_bin="uv",
        install_root=inst_dir,
        doc_root=None,
    )
    assert bak2 is not None
    assert bak2 != bak1
    assert ".bak." in bak2.name
    # Original backup remains intact
    assert bak1.read_bytes() == bom_bytes

    data3 = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert data3["mcpServers"]["other-server"] == initial_data["mcpServers"]["other-server"]
    assert data3["mcpServers"]["catalyst"]["env"]["CUSTOM_KEEP"] == "yes"
    assert "CATALYST_DOC_ROOT" not in data3["mcpServers"]["catalyst"]["env"]
    assert data3["mcpServers"]["catalyst"]["env"]["CATALYST_INSTALL_ROOT"] == str(inst_dir.resolve())


def test_linkage_diff_reporter_real_sql_metrics_on_synthetic_dbs(tmp_path: Path) -> None:
    from tests.conftest import build_synthetic_core_db

    core_db = build_synthetic_core_db(tmp_path / "core.db")
    docs_db = tmp_path / "docs.db"

    conn = sqlite3.connect(docs_db)
    try:
        conn.executescript(
            """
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
            """
        )
        script = "\n".join(
            [
                "Set doc = CATIA.ActiveDocument",
                "Set fams = materialDoc.Families",
                "Set fam = fams.Add()",
                "Set mat = fam.Materials.Add()",
                "mat.GetIcon(\"C:\\\\out\\\\\")",
            ]
        )
        conn.execute(
            "INSERT INTO doc_samples (sample_id, source, module, filename, ext, rel_path, size_bytes, is_binary, content) "
            "VALUES ('doc:custom/demo.CATScript', 'doc', 'materials', 'demo.CATScript', '.catscript', "
            "'CAAScdMat/samples/demo.CATScript', 180, 0, ?)",
            (script,),
        )
        conn.execute(
            "INSERT INTO doc_pages (doc_id, module, solution, product_name, category, title, summary, warnings, body_text) "
            "VALUES ('CAAScdMat/demo.htm', 'CAAScdMat', 'Infra', 'Infra', 'automation', 'Demo Page', '', '', ?)",
            ("Set fams = materialDoc.Families\nSet fam = fams.Add()\n",),
        )
        conn.commit()
    finally:
        conn.close()

    # Note: doc_api_links does NOT exist yet; generate_linkage_report must detect COUNT(*) == 0 and build it
    out_md = tmp_path / "linkage_diff.md"
    metrics = generate_linkage_report(core_db_path=core_db, docs_db_path=docs_db, output_md_path=out_md)

    # Verify real SQL counts instead of hardcoded 3777 / 2415 / 12179
    core_conn = sqlite3.connect(core_db)
    try:
        expected_usecases = core_conn.execute("SELECT COUNT(*) FROM usecases").fetchone()[0]
    finally:
        core_conn.close()

    assert metrics["total_usecases"] == expected_usecases
    assert metrics["total_doc_samples"] == 1
    assert metrics["total_doc_pages"] == 1
    assert metrics["total_links"] > 0
    assert metrics["sample_links"] > 0

    report_md = out_md.read_text(encoding="utf-8")
    assert "3,777" not in report_md
    assert "2,415" not in report_md
    assert "12,179" not in report_md
    assert "CAAScdMat/samples/demo.CATScript" in report_md
    # Preserve real CamelCase interface name (not .capitalize() -> Materialdocument / Materialfamily)
    assert "`MaterialDocument`" in report_md
    assert "`MaterialFamily`" in report_md
    assert "`Materialdocument`" not in report_md
    assert "`Materialfamily`" not in report_md
