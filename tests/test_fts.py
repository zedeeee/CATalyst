"""
Unit tests for FTS5 full-text indexing, query sanitization, and BM25 ranking.
"""

import pytest
from src.engine.db import CatalystDB, _format_fts_query


@pytest.fixture
def db():
    return CatalystDB()


def test_format_fts_query():
    # Empty query
    assert _format_fts_query("") == ""
    assert _format_fts_query("   ") == ""

    # Normal multi-word
    res = _format_fts_query("export step")
    assert res == '"export"* AND "step"*'

    # Query with syntax punctuation
    res_punct = _format_fts_query('export: (step) + [stl]* "iges"')
    assert '"export"*' in res_punct
    assert '"step"*' in res_punct
    assert '"stl"*' in res_punct
    assert '"iges"*' in res_punct
    assert "(" not in res_punct and ")" not in res_punct


def test_fts_tables_exist(db):
    assert db._has_table("usecases_fts")
    assert db._has_table("apis_fts")


def test_fts_search_recipes_bm25(db):
    recipes = db.search_recipes("export step", limit=5)
    assert len(recipes) > 0
    # Recipe titles or context should match
    assert any("step" in r["title"].lower() or "step" in r["code"].lower() for r in recipes)


def test_fts_search_api_bm25(db):
    # Searching 'Pad' should put interface Pad at or near the top
    results = db.search("Pad", item_type="interface", limit=5)
    assert len(results) > 0
    assert results[0]["name"] == "Pad"
    assert results[0]["type"] == "interface"


def test_fts_fallback_on_empty_match(db):
    # Searching non-existent query should cleanly return empty list without crashing
    results = db.search("NonExistentXYZWord123456", limit=5)
    assert results == []


def test_search_recipes_isolates_or_noise_and_dedupes_short_stubs(db):
    # Multi-word query with community AND hits must not be padded with official OR-only 1-line stubs
    recipes = db.search_recipes("export step", limit=5)
    assert len(recipes) >= 1
    assert any(r["source"] == "community" and "step" in r["title"].lower() for r in recipes)
    assert not any("Export3DXmlSettingAtt" in r["interface"] for r in recipes)

    # Short 1-2 line official stubs sharing (interface, title prefix) collapse to 1 representative
    stub_sample = [
        {"interface": "FooAtt", "source": "official", "title": "FooAtt Official Example (PropA)", "code": "x = obj.PropA"},
        {"interface": "FooAtt", "source": "official", "title": "FooAtt Official Example (PropB)", "code": "x = obj.PropB"},
        {"interface": "Bar", "source": "official", "title": "Bar Multi-line Example", "code": "Sub CATMain()\n  Dim a\n  a = 1\nEnd Sub"},
    ]
    ranked = CatalystDB._rank_and_dedupe_official_recipes(stub_sample, "FooAtt", limit=5)
    foo_hits = [r for r in ranked if r["interface"] == "FooAtt"]
    assert len(foo_hits) == 1
