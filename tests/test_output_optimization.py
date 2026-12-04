"""
Tests for token-efficient output formatting, CHM truncation sanitization,
wildcard/batch member filtering, base-member folding, inline Enum expansion,
terminal creator signature enrichment, and compact IDL card rendering.
"""

from __future__ import annotations

import json
import pytest

from src.engine.db import CatalystDB
from src.engine.formatter import (
    dump_compact_json,
    format_interface_card,
    sanitize_doc_text,
    strip_redundant_fields,
)
from src.mcp.server import get_catia_interface
from src.parser.html_parser import _clean_text


def test_sanitize_doc_text_and_html_clean_text():
    raw_see = "The support direction reference (see"
    assert sanitize_doc_text(raw_see) == "The support direction reference"
    assert _clean_text(raw_see) == "The support direction reference"

    raw_pad = "Creates and returns a new pad within the current body. The created pad"
    assert sanitize_doc_text(raw_pad) == "Creates and returns a new pad within the current body."

    raw_ex = "Represents the intersect boolean operation. Example The following example shows..."
    cleaned = sanitize_doc_text(raw_ex, strip_example=True, max_chars=140)
    assert "Example" not in cleaned
    assert cleaned == "Represents the intersect boolean operation."


def test_strip_redundant_fields_and_compact_json():
    payload = {
        "name": "Pad",
        "properties": [],
        "methods": [{"name": "Foo", "framework": "", "readonly": False, "description": ""}],
        "usecases": [],
    }
    stripped = strip_redundant_fields(payload)
    assert "properties" in stripped  # protected root key
    assert "usecases" not in stripped
    assert stripped["methods"][0] == {"name": "Foo"}

    s = dump_compact_json(payload)
    assert "\n" not in s
    assert ": " not in s


def test_wildcard_and_comma_member_filtering():
    db = CatalystDB()
    # Comma-separated filter
    res_multi = db.get_interface("Pad", member_name="FirstLimit,GetDirection", include_usecases=False)
    assert res_multi is not None
    assert [p["name"] for p in res_multi["properties"]] == ["FirstLimit"]
    assert [m["name"] for m in res_multi["methods"]] == ["GetDirection"]

    # Wildcard filter
    res_wild = db.get_interface("Pad", member_name="*Direction*", include_usecases=False)
    assert res_wild is not None
    prop_names = {p["name"] for p in res_wild["properties"]}
    meth_names = {m["name"] for m in res_wild["methods"]}
    assert "DirectionOrientation" in prop_names
    assert "GetDirection" in meth_names
    assert "SetDirection" in meth_names
    assert "FirstLimit" not in prop_names


def test_base_member_folding_and_inline_enums():
    db = CatalystDB()
    # Default db.get_interface retains GetItem for backward compatibility
    full_pad = db.get_interface("Pad", include_usecases=False)
    assert full_pad is not None
    assert any(m["name"] == "GetItem" for m in full_pad["methods"])

    # Compact MCP-style query folds AnyObject boilerplate and inlines Enums
    compact_pad = db.get_interface(
        "Pad",
        include_usecases=False,
        detail="compact",
        include_base_members=False,
        inline_enums=True,
    )
    assert compact_pad is not None
    assert "GetItem" in (compact_pad.get("omitted_base_members") or [])
    assert not any(m["name"] == "GetItem" for m in compact_pad["methods"])
    assert "sig" in compact_pad["methods"][0]
    assert "params" not in compact_pad["methods"][0]


def test_navigation_path_inlines_terminal_constructor_signature():
    db = CatalystDB()
    nav = db.get_navigation_path("Pad", from_interface="Application", compact=True)
    if nav is None:
        pytest.skip("Synthetic DB without ShapeFactory->Pad edge")
    assert "steps" not in nav
    assert "route" in nav
    assert "(...)" not in nav["python_chain"]
    assert "AddNewPad(" in nav["python_chain"]


def test_mcp_compact_json_and_card_output_budgets():
    # Single-line compact JSON overview
    raw_compact = get_catia_interface(
        "Pad",
        from_interface="Application",
        include_usecases=False,
        output_format="compact_json",
    )
    data = json.loads(raw_compact)
    assert not data.get("isError")
    assert len(raw_compact) < 6000, f"Compact JSON Pad+Nav bloated: {len(raw_compact)} chars"
    assert "\n" not in raw_compact

    # Multi-line pretty JSON overview
    raw_pretty = get_catia_interface(
        "Pad",
        from_interface="Application",
        include_usecases=False,
        output_format="json",
    )
    assert "\n" in raw_pretty
    assert '  "name": "Pad"' in raw_pretty
    assert json.loads(raw_pretty)["name"] == "Pad"

    # Dense IDL Signature Card (default)
    card = get_catia_interface(
        "Pad",
        from_interface="Application",
        include_usecases=False,
    )
    assert card.startswith("# Pad")
    assert len(card) < 4000, f"Card Pad+Nav bloated: {len(card)} chars"

    # Caveat preservation in card format
    puticon_card = get_catia_interface("Material", member_name="PutIcon")
    assert "!CAVEAT[CRITICAL]" in puticon_card
    assert "Safe:" in puticon_card


def test_configurable_output_format_modes_and_env_override(monkeypatch):
    from src.engine.formatter import format_doc_page_card, resolve_output_format
    from src.mcp import server as mcp_server

    # Default is card
    monkeypatch.delenv("CATALYST_OUTPUT_FORMAT", raising=False)
    monkeypatch.delenv("CATALYST_PRETTY_JSON", raising=False)
    assert resolve_output_format() == "card"
    assert resolve_output_format("markdown") == "card"
    assert resolve_output_format("pretty_json") == "json"
    assert resolve_output_format("compact") == "compact_json"

    # Env override to compact_json, explicit arg overrides env
    monkeypatch.setenv("CATALYST_OUTPUT_FORMAT", "compact_json")
    assert resolve_output_format() == "compact_json"
    assert resolve_output_format("json") == "json"
    assert resolve_output_format("card") == "card"

    # Invalid format returns structured error instead of crashing
    bad = mcp_server.get_catia_enum(name="CatHoleType", output_format="xml")
    bad_data = json.loads(bad)
    assert bad_data["isError"] is True
    assert "Unsupported output_format" in bad_data["error"]

    # Reset env to default and verify directory TOC + index drill-down cards
    monkeypatch.delenv("CATALYST_OUTPUT_FORMAT", raising=False)
    uc_toc = mcp_server.get_catia_usecases(interface="Product", source="community")
    assert uc_toc.startswith("# Usecases: Product")
    assert "## Directory" in uc_toc
    uc_single = mcp_server.get_catia_usecases(interface="Product", source="community", index="1")
    assert uc_single.startswith("# Usecases: Product")
    assert "```" in uc_single

    rec_single = mcp_server.search_catia_recipes(query="export step")
    assert rec_single.startswith('# Recipes: "export step"')
    assert "```" in rec_single
    rec_multi = mcp_server.search_catia_recipes(query="Pad", detail="toc")
    assert rec_multi.startswith('# Recipes: "Pad"')
    assert "## Directory" in rec_multi
    rec_pick = mcp_server.search_catia_recipes(query="Pad", index="1")
    assert "```" in rec_pick

    syn_card = mcp_server.get_catia_search_syntax(workbench="PartDesign")
    assert syn_card.startswith("# Search Syntax: PartDesign")
    assert "```python" in syn_card

    enum_card = mcp_server.get_catia_enum(name="CatHoleType")
    assert enum_card.startswith("# Enum: CatHoleType")

    api_card = mcp_server.search_catia_api(query="Pad", limit=3)
    assert api_card.startswith('# API Search: "Pad"')

    # Doc page card renders multi-line Markdown without repeated DocRoot prefix on every image
    doc_payload = {
        "catia_release": "B27",
        "doc_root_resolved": r"C:\B27doc\English\online",
        "doc_root_scheme": "local",
        "doc_id": "cfyug_C2/cfyugline3D.htm",
        "title": "Creating Lines",
        "module": "cfyug_C2",
        "category": "user_guide",
        "warnings": "Line 1 wrapped\nsentence.\nLine 2 warning.",
        "headings": "Sec 1 | Sec 2 | Sec 3 | Sec 4 | Sec 5",
        "body_text": "# Creating Lines\n\n- point-point\n- point-direction",
        "images": [
            {"rel_path": "cfyug_C2/images/a.gif", "abs_path": r"C:\B27doc\English\online\cfyug_C2\images\a.gif"},
            {"rel_path": "cfyug_C2/images/b.gif", "abs_path": r"C:\B27doc\English\online\cfyug_C2\images\b.gif"},
        ],
    }
    doc_card = format_doc_page_card(doc_payload)
    assert doc_card.startswith("# Creating Lines")
    assert "DocRoot (local): C:\\B27doc\\English\\online" in doc_card
    assert "> - Line 1 wrapped sentence." in doc_card
    assert "> - Line 2 warning." in doc_card
    assert doc_card.count("# Creating Lines") == 1
    assert "Headings (5):\n  - Sec 1" in doc_card
    assert "- point-point\n- point-direction" in doc_card
    assert "Images (2): cfyug_C2/images/a.gif, cfyug_C2/images/b.gif" in doc_card
    assert doc_card.count("C:\\B27doc\\English\\online") == 1


def test_docs_settings_samples_card_renderers_and_real_budget():
    from src.engine.docs_db import resolve_docs_db_path
    from src.engine.formatter import (
        format_search_docs_card,
        format_search_samples_card,
        format_search_settings_card,
    )
    from src.mcp import server as mcp_server

    docs_card = format_search_docs_card({
        "catia_release": "B27",
        "query": "Creating Lines",
        "total_matches": 1,
        "results": [{"doc_id": "cfyug_C2/cfyugline3D.htm", "title": "Creating Lines", "module": "cfyug_C2", "category": "user_guide", "snippet": "Line command"}],
    })
    assert docs_card.startswith('# Docs Search: "Creating Lines"')
    assert "`cfyug_C2/cfyugline3D.htm`" in docs_card

    settings_card = format_search_settings_card({
        "catia_release": "B27",
        "query": "Ctrl+N",
        "scope": "accelerators",
        "total_nls_matches": 1,
        "nls_entries": [{"file_stem": "CATFileHeader", "nls_key": "FileNew.Accelerator", "text": "Ctrl+N", "entry_kind": "accelerator"}],
    })
    assert settings_card.startswith('# Settings Search: "Ctrl+N"')
    assert "`CATFileHeader` :: `FileNew.Accelerator` = Ctrl+N" in settings_card

    samples_card = format_search_samples_card({
        "catia_release": "B27",
        "doc_root_resolved": r"C:\B27doc\English\online",
        "doc_root_scheme": "local",
        "query": "Lines1",
        "total_matches": 1,
        "results": [{"source": "doc_samples", "rel_path": "cfysm_C2/samples/Lines1.CATPart", "ext": ".catpart", "size_bytes": 1024, "is_binary": True}],
    })
    assert samples_card.startswith('# Samples Search: "Lines1"')
    assert "`cfysm_C2/samples/Lines1.CATPart`" in samples_card

    # If local catalyst_docs.db exists, verify TOC distillation, 100% section drill-down, and 3-mode outputs
    docs_path = resolve_docs_db_path()
    if docs_path and docs_path.exists():
        toc_card = mcp_server.get_catia_doc_page(doc_id="cfyug_C2/cfyugline3D.htm")
        assert toc_card.startswith("# Creating Lines")
        assert "## Contents" in toc_card
        assert 'section="#N"' in toc_card

        sec_card = mcp_server.get_catia_doc_page(doc_id="cfyug_C2/cfyugline3D.htm", section="#3")
        assert sec_card.startswith("# Creating Lines")
        assert "Point-Point" in sec_card
        assert "Assets: Images(" in sec_card
        assert len(toc_card) + len(sec_card) < 4000

        warn_card = mcp_server.get_catia_doc_page(doc_id="cfyug_C2/cfyugline3D.htm", view="warnings")
        assert "Warnings (" in warn_card

        pretty_out = mcp_server.get_catia_doc_page(doc_id="cfyug_C2/cfyugline3D.htm", max_chars=2000, output_format="json")
        compact_out = mcp_server.get_catia_doc_page(doc_id="cfyug_C2/cfyugline3D.htm", max_chars=2000, output_format="compact_json")
        assert "\n" in pretty_out and json.loads(pretty_out)["doc_id"] == "cfyug_C2/cfyugline3D.htm"
        assert "\n" not in compact_out and json.loads(compact_out)["doc_id"] == "cfyug_C2/cfyugline3D.htm"
        assert "card_include_assets" not in pretty_out


def test_lossless_member_drilldown_and_zero_silent_loss():
    from src.mcp import server as mcp_server

    # 1. Single-member interface lookup returns 100% untruncated description, returns_desc, and SafeArray notes
    dir_card = mcp_server.get_catia_interface("Pad", member_name="GetDirection", include_usecases=False)
    assert "The array must be previously initialized" in dir_card
    assert "Returns: ioDirection The direction coordinates" in dir_card
    assert "SafeArray:" in dir_card

    # 2. Interface overview hides long code blocks into Examples TOC and signals drill-down
    pad_overview = mcp_server.get_catia_interface("Pad", from_interface="Application")
    assert "get_catia_usecases" in pad_overview
    assert "Drill-down:" in pad_overview

    # 3. Search tools expose true total_available and has_more when capped by limit
    api_limited = json.loads(mcp_server.search_catia_api(query="Pad", limit=2, output_format="json"))
    assert api_limited["total_matches"] == 2
    assert api_limited["total_available"] > 2
    assert api_limited["has_more"] is True
    api_card_limited = mcp_server.search_catia_api(query="Pad", limit=2)
    assert "2/" in api_card_limited and "has more" in api_card_limited

    # 4. Enum full detail disables 140-char truncation
    enum_card = mcp_server.get_catia_enum(name="CatHoleType", detail="full")
    assert "Some enum descriptions truncated" not in enum_card

    # 5. Non-zero asset hint omits zero-count categories
    from src.engine.formatter import format_doc_page_card

    sec_card = format_doc_page_card({
        "doc_id": "prtug_C2/prtugbt0500.htm",
        "title": "Sketch-Based Features",
        "view_mode": "section",
        "section_filter": "#2",
        "section_matched": True,
        "selected_section": {"index": 2, "title": "Intro", "line_start": 5, "line_end": 12, "char_count": 200},
        "body_text": "Section body text.",
        "images_count": 0,
        "linked_docs_count": 25,
        "linked_files_count": 0,
    })
    assert '> Assets: Linked Docs(25) -> pass `view="assets"`' in sec_card
    assert "Images(0)" not in sec_card
    assert "Linked Files(0)" not in sec_card
