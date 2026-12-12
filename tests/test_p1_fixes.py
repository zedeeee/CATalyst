"""
Regression tests covering P1-01 and P1-03 through P1-06 fixes on isolated synthetic fixtures.
Safe to run in clean clones without dist/catalyst.db or dist/local/catalyst_docs.db.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from src.engine import local_config
from src.engine.db import CatalystDB, _generate_python_method_hint
from src.engine.docs_db import CatalystDocsDB
from src.engine.formatter import format_interface_card
from src.engine.object_graph import ObjectGraph
from src.engine.synonyms import expand_bilingual_queries
from src.mcp import server as mcp_server
from src.parser import chm_unpacker
from src.parser.docs_parser import collect_samples, parse_catnls_file
from src.parser.inheritance import InheritanceTree
from tests.conftest import build_synthetic_core_db
from tests.test_p0_fixes import _init_synthetic_docs_db


# ---------------------------------------------------------------------------
# P1-01: Bilingual expansion priority, synonym dedup, accelerators & samples
# ---------------------------------------------------------------------------


def test_p1_01_bilingual_synonyms_and_search_recipes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    # Synonym generation must avoid mutually exclusive AND ("export step stp") and duplicate tokens ("Pad Pad")
    step_variants = expand_bilingual_queries("export step")
    assert all("export step stp" not in v.lower() for v in step_variants)

    pad_variants = expand_bilingual_queries("凸台 Pad")
    assert pad_variants
    for v in pad_variants:
        words = [w.lower() for w in v.split()]
        assert len(words) == len(set(words)), f"Duplicate token in variant: {v}"

    core_db = build_synthetic_core_db(tmp_path / "core.db")
    monkeypatch.setenv("CATALYST_DB_PATH", str(core_db))
    db = CatalystDB(core_db)
    try:
        # "导出 step" finds STEP community recipe
        step_hits = db.search_recipes("导出 step", limit=5)
        assert step_hits
        assert any("step" in (r.get("title", "") + r.get("tags", "")).lower() for r in step_hits)

        # "凸台 direction" prioritizes bilingual AND -> Pad.GetDirection / Pad.SetDirection
        api_hits = db.search("凸台 direction", limit=10)
        assert api_hits
        assert any("Pad." in item["name"] and "Direction" in item["name"] for item in api_hits)

        # search_recipes("凸台", source="official") does not bypass bilingual expansion
        official_pad = db.search_recipes("凸台", source="official", limit=5)
        assert official_pad
        assert official_pad[0]["source"] == "official"
        assert official_pad[0]["interface"] == "Pad"
    finally:
        db.close_all()


def test_p1_01_docs_db_accelerators_and_bilingual_samples(tmp_path: Path):
    docs_db_path = _init_synthetic_docs_db(tmp_path / "docs.db")
    conn = sqlite3.connect(docs_db_path)
    conn.execute(
        "INSERT INTO catnls_entries (file_stem, nls_key, text, is_option_file, entry_kind) "
        "VALUES ('CATFileHeader', 'CATFileHeader.New.Accelerator', 'Ctrl+N', 0, 'accelerator')"
    )
    conn.execute(
        "INSERT INTO doc_samples (sample_id, source, module, filename, ext, rel_path, size_bytes, is_binary, content) "
        "VALUES ('doc:CAAScdMat/samples/exportMaterial.CATScript', 'doc_samples', 'CAAScdMat', "
        "'exportMaterial.CATScript', '.catscript', 'CAAScdMat/samples/exportMaterial.CATScript', 120, 0, "
        "'Sub CATMain()\n  oDoc.ExportData \"mat\", \"Material\"\nEnd Sub')"
    )
    conn.execute("INSERT INTO catnls_fts(catnls_fts) VALUES('rebuild')")
    conn.execute("INSERT INTO doc_samples_fts(doc_samples_fts) VALUES('rebuild')")
    conn.commit()
    conn.close()

    docs_db = CatalystDocsDB(docs_db_path)
    try:
        # Query without '+' still probes accelerators when scope='accelerators'
        acc = docs_db.search_settings("Ctrl", scope="accelerators")
        assert acc["total_nls_matches"] == 1
        assert acc["nls_entries"][0]["text"] == "Ctrl+N"

        # Bilingual sample search ("导出材质" -> ExportData Material)
        smp = docs_db.search_samples("导出材质")
        assert smp["total_matches"] == 1
        assert smp["results"][0]["filename"] == "exportMaterial.CATScript"
    finally:
        docs_db.close_all()


# ---------------------------------------------------------------------------
# P1-03: MCP boundary validation, lossless detail='full', and rate limiting
# ---------------------------------------------------------------------------


def test_p1_03_mcp_validation_limits_and_lossless_rendering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    core_db = build_synthetic_core_db(tmp_path / "core.db")
    # Add 3 extra *Direction* methods on Pad so >3 members match member_name="*Direction*"
    conn = sqlite3.connect(core_db)
    for idx in range(1, 4):
        conn.execute(
            "INSERT INTO methods (interface_name, name, return_type, params_json, declared_in, description, returns_desc) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "Pad",
                f"CheckDirection{idx}",
                "long",
                json.dumps([{"name": "oFlag", "type": "long"}]),
                "Pad",
                f"Checks direction variant {idx}.",
                f"Detailed return note {idx} that must render in lossless full mode.",
            ),
        )
    conn.commit()
    conn.close()

    docs_db_path = _init_synthetic_docs_db(tmp_path / "docs.db")
    dconn = sqlite3.connect(docs_db_path)
    dconn.execute(
        "INSERT INTO doc_api_links (interface_name, member_name, target_type, ref_id, rel_path, title, line_no, code_snippet, official_note) "
        "VALUES ('Pad', 'GetDirection', 'doc', 'ug/pad.htm', 'ug/pad.htm', 'Pad Guide', 10, 'pad.GetDirection d', 'Note')"
    )
    dconn.commit()
    dconn.close()

    monkeypatch.setenv("CATALYST_DB_PATH", str(core_db))
    monkeypatch.setenv("CATALYST_DOCS_DB_PATH", str(docs_db_path))
    monkeypatch.setattr(mcp_server, "_db_instance", None)
    monkeypatch.setattr(mcp_server, "_docs_db_instance", None)

    try:
        # limit=-1 clamps safely to 1
        lim_res = json.loads(mcp_server.search_catia_api(query="Pad", limit=-1, output_format="json"))
        assert not lim_res.get("isError")
        assert lim_res["total_matches"] <= 1

        # max_usecases=0 omits both usecases and doc linkages
        zero_uc = json.loads(mcp_server.get_catia_interface(name="Pad", max_usecases=0, output_format="json"))
        assert not zero_uc.get("isError")
        assert "usecases" not in zero_uc
        assert "linked_official_docs" not in zero_uc
        assert "linked_sample_scripts" not in zero_uc

        # Invalid detail='foo' returns structured error
        bad_detail = json.loads(mcp_server.get_catia_interface(name="Pad", detail="foo", output_format="json"))
        assert bad_detail.get("isError") is True
        assert "Invalid 'detail'" in bad_detail["error"]

        # Out-of-range index='99' returns valid range hint
        bad_idx_uc = json.loads(
            mcp_server.get_catia_usecases(interface="MaterialFamilies", index="99", output_format="json")
        )
        assert bad_idx_uc.get("isError") is True
        assert "Valid range is 1.." in bad_idx_uc["error"]

        bad_idx_rc = json.loads(
            mcp_server.search_catia_recipes(query="material", index="99", output_format="json")
        )
        assert bad_idx_rc.get("isError") is True
        assert "Valid range is 1.." in bad_idx_rc["error"]

        # member_name='*Direction*', detail='full' renders lossless even with >3 matched methods
        card = mcp_server.get_catia_interface(
            name="Pad",
            member_name="*Direction*",
            detail="full",
            output_format="card",
        )
        assert "OutParams:" in card
        assert "SafeArray:" in card
        assert "Detailed return note 1 that must render in lossless full mode." in card

        # get_interfaces_by_member caps host lists & members cleanly
        db = mcp_server.get_db()
        assert db is not None
        capped = db.get_interfaces_by_member("Name", limit=5)
        assert capped["total_host_interfaces"] >= 20
        assert len(capped["host_interfaces"]) <= 5
        assert len(capped["properties"]) <= 5
        assert capped["truncated"] is True
    finally:
        if mcp_server._db_instance is not None:
            mcp_server._db_instance.close_all()
        if mcp_server._docs_db_instance is not None:
            mcp_server._docs_db_instance.close_all()
        mcp_server._db_instance = None
        mcp_server._docs_db_instance = None


def test_p1_03_formatter_detail_full_lossless_with_empty_props():
    payload = {
        "name": "Dummy",
        "detail_mode": "full",
        "member_filter_applied": "*Foo*",
        "properties": [],
        "methods": [
            {
                "name": f"Foo{i}",
                "return_type": "void",
                "params": [],
                "declared_in": "Dummy",
                "description": f"Method {i}",
                "returns_desc": f"Lossless return {i}",
            }
            for i in range(5)
        ],
    }
    card = format_interface_card(payload)
    assert "Lossless return 4" in card


# ---------------------------------------------------------------------------
# P1-04: ObjectGraph subtype cast blocking, io* params, and 'result' naming
# ---------------------------------------------------------------------------


def test_p1_04_object_graph_blocks_factory_cross_jump_and_enriches_item(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    core_db = build_synthetic_core_db(tmp_path / "core.db")
    conn = sqlite3.connect(core_db)
    conn.execute(
        "INSERT INTO interfaces (name, framework, description, inheritance_chain) VALUES (?, ?, ?, ?)",
        ("HybridShapeFactory", "HybridShapeInterfaces", "GSD factory.", json.dumps(["HybridShapeFactory", "Factory", "AnyObject"])),
    )
    conn.execute(
        "INSERT INTO properties (interface_name, name, type, readonly, declared_in, description) VALUES (?, ?, ?, ?, ?, ?)",
        ("Part", "HybridShapeFactory", "Factory", 1, "Part", "Returns HybridShapeFactory."),
    )
    conn.commit()

    graph = ObjectGraph(conn)
    # Concrete ShapeFactory must NOT jump via Factory base downcast into HybridShapeFactory
    assert graph.find_navigation_path("ShapeFactory", "HybridShapeFactory") is None
    conn.close()

    # Terminal Item edge enriches exact Item(...) signature via CatalystDB.get_navigation_path
    monkeypatch.setenv("CATALYST_DB_PATH", str(core_db))
    db = CatalystDB(core_db)
    try:
        nav = db.get_navigation_path("MaterialFamily", from_interface="MaterialFamilies")
        assert nav is not None
        assert "Item(iIndex: CATVariant) -> MaterialFamily" in nav["python_chain"]
    finally:
        db.close_all()


def test_p1_04_pywin32_inout_and_result_naming():
    # io* parameter appears in BOTH arguments and return unpacking
    hint_io = _generate_python_method_hint(
        "GetDirection",
        "void",
        [{"name": "ioDirection", "type": "CATSafeArrayVariant"}],
    )
    assert hint_io is not None
    assert hint_io["pywin32_call"] == "ioDirection = obj.GetDirection(ioDirection)"
    assert "ioDirection" in hint_io["out_parameters"]

    # Non-void return + pure o* out parameters uses 'result' instead of '*_status'
    hint_ret = _generate_python_method_hint(
        "GetRealColor",
        "CatVisPropertyStatus",
        [
            {"name": "oRed", "type": "long"},
            {"name": "oGreen", "type": "long"},
            {"name": "oBlue", "type": "long"},
        ],
    )
    assert hint_ret is not None
    assert hint_ret["pywin32_call"] == "result, oRed, oGreen, oBlue = obj.GetRealColor()"
    assert "_status" not in hint_ret["pywin32_call"]


# ---------------------------------------------------------------------------
# P1-05: InheritanceTree, chm_unpacker timeouts/exit codes, CATNls & UTF-16 BOM
# ---------------------------------------------------------------------------


def test_p1_05_inheritance_missing_file_and_self_loop(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        InheritanceTree(tmp_path / "missing_jsTree.js")

    js_tree = tmp_path / "jsTree.js"
    js_tree.write_text(
        'fatherLink["A"]="A";\n'
        'fatherLink["B"]="C";\n'
        'fatherLink["C"]="B";\n',
        encoding="utf-8",
    )
    tree = InheritanceTree(js_tree)
    assert tree.get_ancestors("A") == []
    assert tree.get_ancestors("B") == ["C"]


def test_p1_05_chm_unpacker_timeout_and_nonzero_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_chm = tmp_path / "V5Automation.chm"
    fake_chm.write_bytes(b"ITSF_FAKE")
    out_dir = tmp_path / "raw"
    out_dir.mkdir()

    monkeypatch.setattr(chm_unpacker, "_find_7z", lambda: "7z")

    # Non-zero exit code -> False
    nonzero_proc = mock.MagicMock(returncode=2, stdout="", stderr="Archive error")
    with mock.patch("src.parser.chm_unpacker.subprocess.run", return_value=nonzero_proc) as run_mock:
        ok = chm_unpacker.unpack_chm(fake_chm, out_dir)
        assert ok is False
        kwargs = run_mock.call_args.kwargs
        assert kwargs["encoding"] == "utf-8"
        assert kwargs["errors"] == "replace"
        assert kwargs["timeout"] == 300

    # TimeoutExpired -> False
    with mock.patch(
        "src.parser.chm_unpacker.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd="7z", timeout=300),
    ):
        assert chm_unpacker.unpack_chm(fake_chm, out_dir) is False


def test_p1_05_docs_parser_multiline_catnls_and_utf16_bom_sample(tmp_path: Path):
    nls_file = tmp_path / "CATCuiOptionEditor.CATNls"
    nls_file.write_text(
        'KeyBackslash.Title = "First line " \\\n'
        '  "second line"; // trailing comment\n'
        'KeyConcat.LongHelp = "Part A " +\n'
        '  "Part B";\n'
        'KeyMultilineQuote.ShortHelp = "Line one\n'
        'Line two";\n',
        encoding="utf-8",
    )
    rows = parse_catnls_file(nls_file)
    by_key = {k: v for _, k, v, _ in rows}
    assert by_key["KeyBackslash.Title"] == "First line second line"
    assert by_key["KeyConcat.LongHelp"] == "Part A Part B"
    assert by_key["KeyMultilineQuote.ShortHelp"] == "Line one Line two"

    # UTF-16 LE BOM sample file must be decoded as text (is_binary=0), not skipped as binary
    doc_root = tmp_path / "B27doc" / "English" / "online"
    smp_dir = doc_root / "CAAScdInf" / "samples"
    smp_dir.mkdir(parents=True)
    script_path = smp_dir / "Utf16Sample.CATScript"
    script_path.write_bytes("Sub CATMain()\r\n  MsgBox \"Hello UTF16\"\r\nEnd Sub\r\n".encode("utf-16"))

    samples = collect_samples(doc_root=doc_root)
    assert len(samples) == 1
    assert samples[0]["is_binary"] == 0
    assert "Hello UTF16" in samples[0]["content"]


# ---------------------------------------------------------------------------
# P1-06: JSON "null" resilience, LIKE escaping, and deep HTTP doc root URL
# ---------------------------------------------------------------------------


def test_p1_06_json_null_columns_and_like_escaping(tmp_path: Path):
    docs_db_path = _init_synthetic_docs_db(tmp_path / "docs.db")
    conn = sqlite3.connect(docs_db_path)
    conn.execute(
        """
        INSERT INTO doc_pages (
            doc_id, module, solution, product_name, category, title,
            ix_keywords, options_anchors, headings, summary, warnings, body_text,
            images_json, linked_docs_json, linked_files_json
        ) VALUES (?, ?, ?, ?, ?, ?, '', '', '', 'Summary', '', ?, 'null', 'null', 'null')
        """,
        ("mod/null_test.htm", "mod_100%", "Sol", "Prod", "user_guide", "NullJsonPage", "Body text with unique_token."),
    )
    conn.execute(
        """
        INSERT INTO doc_pages (
            doc_id, module, solution, product_name, category, title,
            ix_keywords, options_anchors, headings, summary, warnings, body_text,
            images_json, linked_docs_json, linked_files_json
        ) VALUES (?, ?, ?, ?, ?, ?, '', '', '', 'Summary', '', ?, '[]', '[]', '[]')
        """,
        ("mod/decoy.htm", "mod_100abc", "Sol", "Prod", "user_guide", "DecoyPage", "Body text with unique_token."),
    )
    conn.executemany(
        "INSERT INTO catnls_entries (file_stem, nls_key, text, is_option_file, entry_kind) VALUES (?, ?, ?, 1, 'option')",
        [
            ("foo_bar", "foo_bar.Opt", "Exact underscore stem",),
            ("fooxbar", "fooxbar.Opt", "Decoy wildcard stem",),
        ],
    )
    conn.execute("INSERT INTO doc_pages_fts(doc_pages_fts) VALUES('rebuild')")
    conn.execute("INSERT INTO catnls_fts(catnls_fts) VALUES('rebuild')")
    conn.commit()
    conn.close()

    docs_db = CatalystDocsDB(docs_db_path)
    try:
        # JSON "null" does not crash search_docs or get_doc_page, and % in module is escaped
        sres = docs_db.search_docs("unique_token", module="100%")
        assert sres["total_matches"] == 1
        assert sres["results"][0]["doc_id"] == "mod/null_test.htm"

        page = docs_db.get_doc_page("mod/null_test.htm")
        assert page is not None
        assert page["images"] == []
        assert page["images_count"] == 0
        assert page["linked_docs_count"] == 0
        assert page["linked_files_count"] == 0
        assert page.get("linked_docs", []) == []
        assert page.get("linked_files", []) == []

        # '_' in nls_file does not wildcard-match 'fooxbar'
        nres = docs_db.search_settings("", nls_file="foo_bar")
        assert nres["total_nls_matches"] == 1
        assert nres["nls_entries"][0]["file_stem"] == "foo_bar"
    finally:
        docs_db.close_all()


def test_p1_06_normalize_http_doc_root_preserves_deep_online_url():
    assert (
        local_config.normalize_http_doc_root("https://docs.example.com/B27doc/English/online/cceug_C2")
        == "https://docs.example.com/B27doc/English/online/cceug_C2"
    )
    assert (
        local_config.normalize_http_doc_root("https://docs.example.com/B27doc/CATIA_P3_default.htm")
        == "https://docs.example.com/B27doc/English/online"
    )
