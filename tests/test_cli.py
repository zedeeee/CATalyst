"""
End-to-end CLI tests covering all 12 subcommands of catalyst_cli.py (P1-02).
Runs completely offline using isolated synthetic core & docs SQLite databases.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

import catalyst_cli
from tests.conftest import build_synthetic_core_db


def _build_cli_docs_db(tmp_path: Path) -> tuple[Path, Path, Path]:
    doc_root = tmp_path / "B27doc" / "English" / "online"
    install_root = tmp_path / "B27" / "win_b64"
    (doc_root / "cceug_C2" / "images").mkdir(parents=True, exist_ok=True)
    (doc_root / "cceug_C2" / "images" / "layout.gif").write_bytes(b"GIF89a")
    (doc_root / "cceug_C2" / "samples").mkdir(parents=True, exist_ok=True)
    csv_rel = "cceug_C2/samples/BatchCatalog.csv"
    (doc_root / csv_rel).write_text(
        "CHAPTER;First\nKeywords;Name\nTypes;String\nEND\n",
        encoding="utf-8",
    )
    bin_rel = "cceug_C2/samples/FHC_M03.CATPart"
    (doc_root / bin_rel).write_bytes(b"\x00\x01FAKE_CATPART")
    (doc_root / "cceug_C2" / "cceugbt0102.htm").write_text("<html></html>", encoding="utf-8")

    (install_root / "resources" / "msgcatalog").mkdir(parents=True, exist_ok=True)

    docs_db_path = tmp_path / "catalyst_docs.db"
    conn = sqlite3.connect(docs_db_path)
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE docs_meta (key TEXT PRIMARY KEY, value TEXT);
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
        CREATE TABLE catnls_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_stem TEXT NOT NULL,
            nls_key TEXT NOT NULL,
            text TEXT NOT NULL,
            is_option_file INTEGER DEFAULT 0,
            entry_kind TEXT DEFAULT 'ui'
        );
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
        CREATE VIRTUAL TABLE doc_pages_fts USING fts5(
            title, ix_keywords, options_anchors, headings, warnings, body_text,
            content='doc_pages', content_rowid='id', tokenize='unicode61'
        );
        CREATE VIRTUAL TABLE doc_samples_fts USING fts5(
            module, filename, rel_path, content,
            content='doc_samples', content_rowid='id', tokenize='unicode61'
        );
        CREATE VIRTUAL TABLE catnls_fts USING fts5(
            file_stem, nls_key, text,
            content='catnls_entries', content_rowid='id', tokenize='unicode61'
        );
        """
    )

    cur.execute("INSERT INTO docs_meta VALUES ('catia_release', 'B27')")
    cur.execute("INSERT INTO docs_meta VALUES ('portable_relative_paths', 'true')")

    body_text = (
        "# Creating a Catalog in Batch Mode\n\n"
        "Introductory paragraph.\n\n"
        "## Overview\n\n"
        "Use Catalog Batch Mode to generate catalogs from CSV.\n\n"
        "## CSV Format\n\n"
        "Provide CHAPTER and END markers in BatchCatalog.csv.\n"
    )
    cur.execute(
        """
        INSERT INTO doc_pages (
            doc_id, module, solution, product_name, category, title,
            ix_keywords, options_anchors, headings, summary, warnings, body_text,
            images_json, linked_docs_json, linked_files_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "cceug_C2/cceugbt0102.htm",
            "cceug_C2",
            "Infrastructure",
            "Component Catalog Editor",
            "user_guide",
            "Creating a Catalog in Batch Mode",
            "catalog;batch mode",
            "ToolsOptions.Infrastructure.Catalogs",
            "Overview | CSV Format",
            "Explains Catalog Batch Mode creation.",
            "Keyword Name is not automatically added in Batch mode.",
            body_text,
            json.dumps(["cceug_C2/images/layout.gif"]),
            json.dumps(["bascuctg_C2/bascuctg0000.htm"]),
            json.dumps([csv_rel]),
        ),
    )

    cur.execute(
        """
        INSERT INTO doc_samples (sample_id, source, module, filename, ext, rel_path, size_bytes, is_binary, content)
        VALUES (?, 'doc_samples', 'cceug_C2', 'BatchCatalog.csv', '.csv', ?, 50, 0, ?)
        """,
        (f"doc:{csv_rel}", csv_rel, "CHAPTER;First\nKeywords;Name\nTypes;String\nEND\n"),
    )
    cur.execute(
        """
        INSERT INTO doc_samples (sample_id, source, module, filename, ext, rel_path, size_bytes, is_binary, content)
        VALUES (?, 'startup', 'startup', 'FHC_M03.CATPart', '.catpart', ?, 16, 1, '')
        """,
        (f"startup:{bin_rel}", bin_rel),
    )

    cur.executemany(
        "INSERT INTO catnls_entries (file_stem, nls_key, text, is_option_file, entry_kind) VALUES (?, ?, ?, ?, ?)",
        [
            (
                "CATCuiOptionEditor",
                "CATCuiOptionEditor.FavoriteCatalog.Title",
                "Favorite Catalog",
                1,
                "option",
            ),
            (
                "CATFileHeader",
                "CATFileHeader.OpenInNewWnd.Title",
                "Open in New Window",
                0,
                "header",
            ),
            (
                "CATFileHeader",
                "CATFileHeader.New.Accelerator",
                "Ctrl+N",
                0,
                "accelerator",
            ),
        ],
    )

    cur.executemany(
        "INSERT INTO doc_api_links (interface_name, member_name, target_type, ref_id, rel_path, title, line_no, code_snippet, official_note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "Pad",
                "GetDirection",
                "doc",
                "cceug_C2/cceugbt0102.htm",
                "cceug_C2/cceugbt0102.htm",
                "Creating a Catalog in Batch Mode",
                12,
                "oPad.GetDirection(ioDir)",
                "Official note for Pad",
            ),
            (
                "Pad",
                "GetDirection",
                "sample",
                f"doc:{csv_rel}",
                csv_rel,
                "BatchCatalog.csv",
                1,
                "CHAPTER;First",
                "",
            ),
        ],
    )

    cur.execute("INSERT INTO doc_pages_fts(doc_pages_fts) VALUES('rebuild')")
    cur.execute("INSERT INTO doc_samples_fts(doc_samples_fts) VALUES('rebuild')")
    cur.execute("INSERT INTO catnls_fts(catnls_fts) VALUES('rebuild')")
    conn.commit()
    conn.close()
    return docs_db_path, doc_root, install_root


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    core_db = build_synthetic_core_db(tmp_path / "catalyst.db")
    docs_db, doc_root, install_root = _build_cli_docs_db(tmp_path)

    monkeypatch.setenv("CATALYST_DB_PATH", str(core_db))
    monkeypatch.setenv("CATALYST_DOCS_DB_PATH", str(docs_db))
    monkeypatch.setenv("CATALYST_DOC_ROOT", str(doc_root))
    monkeypatch.setenv("CATALYST_INSTALL_ROOT", str(install_root))
    monkeypatch.delenv("CATALYST_OUTPUT_FORMAT", raising=False)
    monkeypatch.delenv("CATALYST_PRETTY_JSON", raising=False)
    return core_db, docs_db


@pytest.mark.parametrize(
    "argv_base",
    [
        ["get", "Pad", "--member", "GetDirection"],
        ["path", "RenderingMaterial", "--from", "Application"],
        ["usecase", "MaterialFamilies", "--limit", "2"],
        ["recipe", "export step", "--limit", "2"],
        ["syntax", "--workbench", "PartDesign"],
        ["search", "PartNumber", "--type", "property"],
        ["enum", "CatProductSource", "--value", "1"],
        ["docs", "Catalog Batch Mode", "--category", "user_guide"],
        ["doc-page", "cceug_C2/cceugbt0102.htm"],
        ["settings", "OpenInNewWnd", "--scope", "headers"],
        ["samples", "BatchCatalog", "--ext", ".csv"],
    ],
)
def test_cli_all_query_subcommands_support_card_json_and_compact_json(
    cli_env,
    capsys: pytest.CaptureFixture[str],
    argv_base: list[str],
):
    # 1. --format card
    catalyst_cli.main([*argv_base, "--format", "card"])
    card_out = capsys.readouterr().out.strip()
    assert card_out
    assert card_out.startswith("#")

    # 2. --format json (multiline pretty)
    catalyst_cli.main([*argv_base, "--format", "json"])
    json_out = capsys.readouterr().out.strip()
    assert "\n" in json_out
    parsed_json = json.loads(json_out)
    assert isinstance(parsed_json, dict)
    assert not parsed_json.get("isError")

    # 3. --format compact_json (single-line)
    catalyst_cli.main([*argv_base, "--format", "compact_json"])
    compact_out = capsys.readouterr().out.strip()
    assert "\n" not in compact_out
    parsed_compact = json.loads(compact_out)
    assert isinstance(parsed_compact, dict)
    assert not parsed_compact.get("isError")


def test_cli_output_format_env_and_pretty_json_scope(
    cli_env,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    # Default with CATALYST_PRETTY_JSON=1 alone stays card
    monkeypatch.setenv("CATALYST_PRETTY_JSON", "1")
    catalyst_cli.main(["enum", "CatHoleType"])
    out_card = capsys.readouterr().out.strip()
    assert out_card.startswith("# Enum: CatHoleType")

    # CATALYST_OUTPUT_FORMAT=compact_json + CATALYST_PRETTY_JSON=1 upgrades to multiline json
    monkeypatch.setenv("CATALYST_OUTPUT_FORMAT", "compact_json")
    catalyst_cli.main(["enum", "CatHoleType"])
    out_upgraded = capsys.readouterr().out.strip()
    assert "\n" in out_upgraded
    assert json.loads(out_upgraded)["name"] == "CatHoleType"

    # Explicit --format compact_json is NOT overridden by CATALYST_PRETTY_JSON=1
    catalyst_cli.main(["enum", "CatHoleType", "--format", "compact_json"])
    out_explicit = capsys.readouterr().out.strip()
    assert "\n" not in out_explicit
    assert json.loads(out_explicit)["name"] == "CatHoleType"


def test_cli_get_flags_and_docs_linkages(
    cli_env,
    capsys: pytest.CaptureFixture[str],
):
    catalyst_cli.main(["get", "Pad", "--from", "Application", "--no-usecases", "--format", "json"])
    data = json.loads(capsys.readouterr().out)
    assert data["name"] == "Pad"
    assert "usecases" not in data
    assert "navigation_path" in data

    # With usecases/linkages enabled, docs_db linkages are attached
    catalyst_cli.main(["get", "Pad", "--member", "GetDirection", "--max-usecases", "2", "--format", "json"])
    data_links = json.loads(capsys.readouterr().out)
    assert data_links["total_linked_docs"] == 1
    assert data_links["linked_official_docs"][0]["doc_id"] == "cceug_C2/cceugbt0102.htm"
    assert data_links["total_linked_samples"] == 1

    # --include-base includes AnyObject members
    catalyst_cli.main(["get", "Pad", "--include-base", "--detail", "full", "--format", "json"])
    data_base = json.loads(capsys.readouterr().out)
    prop_names = {p["name"] for p in data_base["properties"]}
    assert "Name" in prop_names

    # Missing interface exits with code 1
    with pytest.raises(SystemExit) as exc:
        catalyst_cli.main(["get", "NoSuchInterface999"])
    assert exc.value.code == 1
    assert "not found" in capsys.readouterr().err.lower()


def test_cli_usecase_recipe_enum_search_syntax_flags(
    cli_env,
    capsys: pytest.CaptureFixture[str],
):
    # usecase TOC & --index selection
    catalyst_cli.main(["usecase", "MaterialFamilies", "--detail", "toc", "--format", "card"])
    toc_out = capsys.readouterr().out
    assert "Directory" in toc_out

    catalyst_cli.main(["usecase", "MaterialFamilies", "--index", "2", "--format", "json"])
    uc_data = json.loads(capsys.readouterr().out)
    assert uc_data["total_examples"] == 1
    assert uc_data["index_filter"] == "2"
    assert uc_data["detail_mode"] == "full"

    # Out-of-range index exits 1 with valid range hint
    with pytest.raises(SystemExit) as exc:
        catalyst_cli.main(["usecase", "MaterialFamilies", "--index", "99"])
    assert exc.value.code == 1
    assert "Valid range is 1.." in capsys.readouterr().err

    # recipe --index selection and out-of-range error
    catalyst_cli.main(["recipe", "material", "--source", "all", "--index", "1", "--format", "json"])
    rc_data = json.loads(capsys.readouterr().out)
    assert rc_data["total_matches"] == 1
    assert rc_data["detail_mode"] == "full"

    with pytest.raises(SystemExit) as exc2:
        catalyst_cli.main(["recipe", "material", "--index", "99"])
    assert exc2.value.code == 1
    assert "Valid range is 1.." in capsys.readouterr().err

    # search --include-catnls & --no-cross-links
    catalyst_cli.main(["search", "OpenInNewWnd", "--include-catnls", "--format", "json"])
    nls_search = json.loads(capsys.readouterr().out)
    assert nls_search["total_matches"] == 0
    assert len(nls_search["related_catnls_headers"]) >= 1

    catalyst_cli.main(["search", "PartNumber", "--detail", "compact", "--no-cross-links", "--format", "json"])
    compact_search = json.loads(capsys.readouterr().out)
    assert "host_interfaces_summary" not in compact_search
    assert "related_recipes" not in compact_search

    # enum --member & missing args
    catalyst_cli.main(["enum", "--member", "catProductMade", "--detail", "full", "--format", "json"])
    enum_data = json.loads(capsys.readouterr().out)
    assert enum_data["matched_value"]["name"] == "catProductMade"
    assert enum_data["detail_mode"] == "full"

    with pytest.raises(SystemExit) as exc3:
        catalyst_cli.main(["enum"])
    assert exc3.value.code == 1

    # syntax --type
    catalyst_cli.main(["syntax", "--type", "Hole", "--format", "json"])
    syn_data = json.loads(capsys.readouterr().out)
    assert "matched_types" in syn_data


def test_cli_docs_doc_page_settings_samples_flags(
    cli_env,
    capsys: pytest.CaptureFixture[str],
):
    # docs --no-snippet
    catalyst_cli.main(["docs", "Catalog Batch Mode", "--no-snippet", "--format", "json"])
    docs_data = json.loads(capsys.readouterr().out)
    assert docs_data["total_matches"] == 1
    assert "snippet" not in docs_data["results"][0]

    # doc-page --view warnings / --view assets --include-images / --section / line slicing
    catalyst_cli.main(["doc-page", "cceug_C2/cceugbt0102.htm", "--view", "warnings", "--format", "card"])
    assert "Warnings" in capsys.readouterr().out

    catalyst_cli.main(["doc-page", "cceug_C2/cceugbt0102.htm", "--view", "assets", "--include-images", "--format", "card"])
    assert "layout.gif" in capsys.readouterr().out

    catalyst_cli.main(["doc-page", "cceug_C2/cceugbt0102.htm", "--section", "CSV Format", "--format", "json"])
    sec_data = json.loads(capsys.readouterr().out)
    assert sec_data["section_matched"] is True
    assert "BatchCatalog.csv" in sec_data["body_text"]

    with pytest.raises(SystemExit) as exc:
        catalyst_cli.main(["doc-page", "cceug_C2/cceugbt0102.htm", "--start-line", "5", "--end-line", "2"])
    assert exc.value.code == 1

    with pytest.raises(SystemExit) as exc2:
        catalyst_cli.main(["doc-page", "missing/page.htm"])
    assert exc2.value.code == 1

    # settings --scope accelerators & --no-related-docs & --nls-file --all
    catalyst_cli.main(["settings", "Ctrl+N", "--scope", "accelerators", "--no-related-docs", "--format", "json"])
    acc_data = json.loads(capsys.readouterr().out)
    assert acc_data["total_nls_matches"] == 1
    assert "related_option_docs" not in acc_data

    catalyst_cli.main(["settings", "--nls-file", "CATCuiOptionEditor", "--all", "--format", "json"])
    opt_data = json.loads(capsys.readouterr().out)
    assert opt_data["total_nls_matches"] == 1

    with pytest.raises(SystemExit) as exc3:
        catalyst_cli.main(["settings"])
    assert exc3.value.code == 1

    # samples --sample-id + line slicing + --text-only
    catalyst_cli.main([
        "samples",
        "--sample-id",
        "doc:cceug_C2/samples/BatchCatalog.csv",
        "--start-line",
        "1",
        "--end-line",
        "2",
        "--max-chars",
        "500",
        "--format",
        "json",
    ])
    smp_data = json.loads(capsys.readouterr().out)
    assert smp_data["total_matches"] == 1
    assert "CHAPTER;First" in smp_data["results"][0]["content"]
    assert "END" not in smp_data["results"][0]["content"]

    catalyst_cli.main(["samples", "FHC_M03", "--text-only", "--format", "json"])
    bin_excl = json.loads(capsys.readouterr().out)
    assert bin_excl["total_matches"] == 0


def test_cli_info_subcommand(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    fake_client_mod = SimpleNamespace(
        CatiaClient=lambda clsid=None: SimpleNamespace(
            get_diagnostic_report=lambda: f"CATIA Diagnostic OK (clsid={clsid})"
        )
    )
    monkeypatch.setitem(sys.modules, "src.client", fake_client_mod)
    catalyst_cli.main(["info", "--clsid", "FAKE-CLSID"])
    assert "CATIA Diagnostic OK (clsid=FAKE-CLSID)" in capsys.readouterr().out

    def _fail_client(clsid=None):
        raise RuntimeError("CATIA not running")

    monkeypatch.setitem(sys.modules, "src.client", SimpleNamespace(CatiaClient=_fail_client))
    with pytest.raises(SystemExit) as exc:
        catalyst_cli.main(["info"])
    assert exc.value.code == 1
    assert "Error connecting to CATIA" in capsys.readouterr().err
