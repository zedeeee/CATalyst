"""
Comprehensive Feature Tests for CATalyst (FEAT-01 through FEAT-06).
All tests run 100% offline in a clean clone without dist/catalyst.db or dist/local/catalyst_docs.db.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from src import client as client_mod
from src.client import (
    CatiaClient,
    HRESULT_CO_E_CLASSSTRING,
    HRESULT_MK_E_UNAVAILABLE,
    HRESULT_RPC_E_CALL_REJECTED,
    HRESULT_RPC_E_SERVERCALL_RETRYLATER,
    classify_com_error,
)
from src.engine.db import CatalystDB, _generate_python_method_hint
from src.engine.docs_db import CatalystDocsDB
from src.engine.object_graph import ObjectGraph, materialize_object_edges
from src.engine.pitfalls import get_method_pitfall
from src.engine.script_verifier import verify_catia_script
from src.engine.search_grammar import get_search_grammar
from src.engine.synonyms import expand_bilingual_queries
from src.parser.builder import CatalystBuilder
from src.parser.docs_builder import CatalystDocsBuilder
from src.parser.html_parser import CatiaHtmlParser
from tests.conftest import build_synthetic_core_db

PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# FEAT-01: HTML parameter direction (in / out / inout / [in, out]) -> params_json & Python unpacking
# ---------------------------------------------------------------------------


def test_feat01_html_direction_parsing_and_python_unpacking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    raw_dir = tmp_path / "raw"
    iface_dir = raw_dir / "generated" / "interfaces" / "TestFw"
    idx_dir = raw_dir / "generated" / "interfaces" / "_index"
    iface_dir.mkdir(parents=True)
    idx_dir.mkdir(parents=True)
    (idx_dir / "jsTree.js").write_text("", encoding="utf-8")

    html_content = """
    <html><body>
    <script>generatedFatherClass('interface_SyntheticDirectionApi_1','SyntheticDirectionApi','0');</script>
    <b><i>Synthetic direction test interface.</i></b><hr>

    <a name="TransformCoords"></a>
    <table>
      <tr>
        <td>o Func <b>TransformCoords</b>(
          [in] <script>activateLink('double','double')</script></td><td><tt>scaleFactor</tt>,</td>
        <td>[in, out] <script>activateLink('CATSafeArrayVariant','CATSafeArrayVariant')</script></td><td><tt>coordsArr</tt>,</td>
        <td>[out] <script>activateLink('CATBSTR','CATBSTR')</script></td><td><tt>statusLabel</tt>) As <script>activateLink('long','long')</script>
      </tr>
    </table>
    <dl><dd>Transforms coordinates and returns status.</dd></dl>

    <a name="InlineDirMethod"></a>
    <table>
      <tr>
        <td>o Sub <b>InlineDirMethod</b>(in <script>activateLink('CATBSTR','CATBSTR')</script> <tt>label</tt>, inout <script>activateLink('long','long')</script> <tt>counter</tt>, out <script>activateLink('double','double')</script> <tt>measured</tt>)</td>
      </tr>
    </table>
    <dl><dd>Inline single-cell direction signature.</dd></dl>

    <a name="DocOnlyDirMethod"></a>
    <table>
      <tr>
        <td>o Sub <b>DocOnlyDirMethod</b>(<script>activateLink('CATBSTR','CATBSTR')</script> <tt>inputName</tt>, <script>activateLink('long','long')</script> <tt>bufOut</tt>, <script>activateLink('CATSafeArrayVariant','CATSafeArrayVariant')</script> <tt>stateArr</tt>)</td>
      </tr>
    </table>
    <dl>
      <dd>Directions specified only in Parameters documentation.
      <dl>
        <dt><b>Parameters:</b>
        <dd>
          <dl>
            <dt><tt>inputName</tt>
            <dd>[in] Input identifier.
            <dt><tt>bufOut</tt>
            <dd>[out] Output value returned to caller.
            <dt><tt>stateArr</tt>
            <dd>inout: In-out state buffer.
          </dl>
      </dl>
    </dl>
    </body></html>
    """
    html_file = iface_dir / "interface_SyntheticDirectionApi_1.htm"
    html_file.write_text(html_content, encoding="utf-8")

    parsed = CatiaHtmlParser().parse_interface(html_file)
    methods_by_name = {m["name"]: m for m in parsed["methods"]}

    assert [p.get("direction") for p in methods_by_name["TransformCoords"]["params"]] == [
        "in",
        "inout",
        "out",
    ]
    assert [p.get("direction") for p in methods_by_name["InlineDirMethod"]["params"]] == [
        "in",
        "inout",
        "out",
    ]
    assert [p.get("direction") for p in methods_by_name["DocOnlyDirMethod"]["params"]] == [
        "in",
        "out",
        "inout",
    ]

    # End-to-end through CatalystBuilder -> params_json -> CatalystDB.get_interface
    dist_dir = tmp_path / "dist"
    built_db = CatalystBuilder(raw_dir=raw_dir, dist_dir=dist_dir, workers=1).build()

    conn = sqlite3.connect(built_db)
    try:
        row = conn.execute(
            "SELECT params_json FROM methods WHERE interface_name = 'SyntheticDirectionApi' AND name = 'TransformCoords'"
        ).fetchone()
        assert row is not None
        stored_params = json.loads(row[0])
        assert [p.get("direction") for p in stored_params] == ["in", "inout", "out"]
    finally:
        conn.close()

    monkeypatch.setenv("CATALYST_DB_PATH", str(built_db))
    db = CatalystDB(built_db)
    try:
        full_info = db.get_interface("SyntheticDirectionApi", detail="full", include_usecases=False)
        assert full_info is not None
        full_methods = {m["name"]: m for m in full_info["methods"]}

        # Non-Hungarian param names still unpack correctly via `direction`
        assert (
            full_methods["TransformCoords"]["python_mapping"]["pywin32_call"]
            == "result, coordsArr, statusLabel = obj.TransformCoords(scaleFactor, coordsArr)"
        )
        assert (
            full_methods["InlineDirMethod"]["python_mapping"]["pywin32_call"]
            == "(counter, measured) = obj.InlineDirMethod(label, counter)"
        )
        assert (
            full_methods["DocOnlyDirMethod"]["python_mapping"]["pywin32_call"]
            == "(bufOut, stateArr) = obj.DocOnlyDirMethod(inputName, stateArr)"
        )

        compact_info = db.get_interface("SyntheticDirectionApi", detail="compact", include_usecases=False)
        compact_methods = {m["name"]: m for m in compact_info["methods"]}
        assert (
            compact_methods["TransformCoords"]["py"]
            == "result, coordsArr, statusLabel = obj.TransformCoords(scaleFactor, coordsArr)"
        )
    finally:
        db.close_all()


def test_feat01_generate_python_method_hint_direction_variants():
    # Single out param with void return -> no parentheses, excluded from args
    h1 = _generate_python_method_hint(
        "ReadSingle",
        "void",
        [
            {"name": "key", "type": "CATBSTR", "direction": "in"},
            {"name": "val", "type": "double", "direction": "out"},
        ],
    )
    assert h1 is not None
    assert h1["pywin32_call"] == "val = obj.ReadSingle(key)"

    # Explicit direction overrides heuristic naming (e.g. param named 'order' starts with 'o' but is [in])
    h2 = _generate_python_method_hint(
        "ProcessOrder",
        "void",
        [
            {"name": "order", "type": "long", "direction": "in"},
            {"name": "resultVal", "type": "long", "direction": "out"},
        ],
    )
    assert h2 is not None
    assert h2["pywin32_call"] == "resultVal = obj.ProcessOrder(order)"


# ---------------------------------------------------------------------------
# FEAT-02: verify_catia_script (Python & VBScript)
# ---------------------------------------------------------------------------


def _build_verifier_synthetic_db(db_path: Path) -> Path:
    build_synthetic_core_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.executemany(
        "INSERT OR REPLACE INTO interfaces VALUES (?, ?, ?, ?)",
        [
            ("HybridShapeFactory", "HybridShapeInterfaces", "GSD wireframe/surface factory.", json.dumps(["HybridShapeFactory", "Factory", "AnyObject"])),
            ("HybridBodies", "MecModInterfaces", "Collection of HybridBody.", json.dumps(["HybridBodies", "Collection", "AnyObject"])),
            ("HybridBody", "MecModInterfaces", "Geometrical set.", json.dumps(["HybridBody", "AnyObject"])),
            ("Reference", "InfInterfaces", "Generic B-Rep reference.", json.dumps(["Reference", "AnyObject"])),
        ],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO properties (interface_name, name, type, readonly, declared_in, description) VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("Part", "HybridShapeFactory", "Factory", 1, "Part", "Returns HybridShapeFactory."),
            ("Part", "HybridBodies", "HybridBodies", 1, "Part", "Returns HybridBodies collection."),
            ("Part", "MainBody", "AnyObject", 1, "Part", "Returns MainBody."),
        ],
    )
    conn.executemany(
        "INSERT OR REPLACE INTO methods (interface_name, name, return_type, params_json, declared_in, description, returns_desc) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "HybridShapeFactory",
                "AddNewBoundary",
                "AnyObject",
                json.dumps([
                    {"name": "iPropType", "type": "long", "direction": "in"},
                    {"name": "iInitialElement", "type": "Reference", "direction": "in"},
                    {"name": "iSupport", "type": "Reference", "direction": "in"},
                    {"name": "iBehavior", "type": "long", "direction": "in", "description": "Optional propagation behavior."},
                ]),
                "HybridShapeFactory",
                "Creates a boundary curve.",
                "",
            ),
            (
                "Part",
                "CreateReferenceFromObject",
                "Reference",
                json.dumps([{"name": "iObject", "type": "AnyObject", "direction": "in"}]),
                "Part",
                "Creates a Reference from an object.",
                "",
            ),
            (
                "Part",
                "Update",
                "void",
                json.dumps([]),
                "Part",
                "Updates the part.",
                "",
            ),
            (
                "HybridBodies",
                "Item",
                "HybridBody",
                json.dumps([{"name": "iIndex", "type": "CATVariant", "direction": "in"}]),
                "HybridBodies",
                "Gets a HybridBody by 1-based index or name.",
                "",
            ),
        ],
    )
    conn.commit()
    conn.close()
    return db_path


def test_feat02_verify_catia_script_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = _build_verifier_synthetic_db(tmp_path / "verifier_py.db")
    monkeypatch.setenv("CATALYST_DB_PATH", str(db_path))
    db = CatalystDB(db_path)
    try:
        # 1. Hallucinated API (GetPointsEnvelope)
        halluc_res = verify_catia_script(
            "import win32com.client\n"
            "catia = win32com.client.Dispatch('CATIA.Application')\n"
            "part = catia.ActiveDocument.Part\n"
            "part.GetPointsEnvelope()\n",
            db,
        )
        assert halluc_res["language"] == "python"
        assert halluc_res["valid"] is False
        assert any(
            e["code"] == "UNKNOWN_MEMBER" and "GetPointsEnvelope" in e["message"]
            for e in halluc_res["errors"]
        )

        # 2. AddNewBoundary with insufficient arguments (expects 3..4, got 1)
        arity_res = verify_catia_script(
            "import win32com.client\n"
            "catia = win32com.client.Dispatch('CATIA.Application')\n"
            "part = catia.ActiveDocument.Part\n"
            "hsf = part.HybridShapeFactory\n"
            "ref1 = part.CreateReferenceFromObject(part.MainBody)\n"
            "hsf.AddNewBoundary(ref1)\n",
            db,
        )
        assert arity_res["valid"] is False
        assert any(
            e["code"] == "ARG_COUNT_MISMATCH" and "AddNewBoundary" in e["message"]
            for e in arity_res["errors"]
        )

        # 3. Item(0) 1-based out-of-bounds warning
        idx_res = verify_catia_script(
            "import win32com.client\n"
            "catia = win32com.client.Dispatch('CATIA.Application')\n"
            "part = catia.ActiveDocument.Part\n"
            "hb = part.HybridBodies.Item(0)\n",
            db,
        )
        assert idx_res["valid"] is True
        assert any(w["code"] == "ONE_BASED_INDEX" for w in idx_res["warnings"])

        # 4. PutIcon("C:\\icons\\steel.jpg") contract violation
        puticon_res = verify_catia_script(
            "import win32com.client\n"
            "catia = win32com.client.Dispatch('CATIA.Application')\n"
            "mat_doc = catia.ActiveDocument\n"
            "mat = mat_doc.Families.Item(1).Materials.Item(1)\n"
            'mat.PutIcon("C:\\\\icons\\\\steel.jpg")\n',
            db,
        )
        assert puticon_res["valid"] is False
        assert any(
            e["code"] == "PITFALL_VIOLATION" and "PutIcon" in e["message"]
            for e in puticon_res["errors"]
        )

        # 5. Valid Python script passes cleanly
        valid_res = verify_catia_script(
            "import win32com.client\n"
            "catia = win32com.client.Dispatch('CATIA.Application')\n"
            "part = catia.ActiveDocument.Part\n"
            "hb = part.HybridBodies.Item(1)\n"
            "ref1 = part.CreateReferenceFromObject(hb)\n"
            "ref2 = part.CreateReferenceFromObject(part.MainBody)\n"
            "bnd = part.HybridShapeFactory.AddNewBoundary(0, ref1, ref2)\n"
            "pad = part.ShapeFactory.AddNewPad(hb, 25.0)\n"
            "part.Update()\n",
            db,
        )
        assert valid_res["language"] == "python"
        assert valid_res["valid"] is True
        assert valid_res["errors"] == []
        assert valid_res["checked_calls"] >= 8
    finally:
        db.close_all()


def test_feat02_verify_catia_script_vbscript(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = _build_verifier_synthetic_db(tmp_path / "verifier_vbs.db")
    monkeypatch.setenv("CATALYST_DB_PATH", str(db_path))
    db = CatalystDB(db_path)
    try:
        # 1. Hallucinated API in VBScript
        halluc_res = verify_catia_script(
            "Sub CATMain()\n"
            "  Dim partDoc As PartDocument\n"
            "  Set partDoc = CATIA.ActiveDocument\n"
            "  Dim oPart As Part\n"
            "  Set oPart = partDoc.Part\n"
            "  oPart.GetPointsEnvelope()\n"
            "End Sub\n",
            db,
        )
        assert halluc_res["language"] == "vbscript"
        assert halluc_res["valid"] is False
        assert any(
            e["code"] == "UNKNOWN_MEMBER" and "GetPointsEnvelope" in e["message"]
            for e in halluc_res["errors"]
        )

        # 2. AddNewBoundary insufficient args in VBScript
        arity_res = verify_catia_script(
            "Sub CATMain()\n"
            "  Dim partDoc As PartDocument\n"
            "  Set partDoc = CATIA.ActiveDocument\n"
            "  Dim oPart As Part\n"
            "  Set oPart = partDoc.Part\n"
            "  Dim hsf As HybridShapeFactory\n"
            "  Set hsf = oPart.HybridShapeFactory\n"
            "  hsf.AddNewBoundary(oRef1)\n"
            "End Sub\n",
            db,
        )
        assert arity_res["language"] == "vbscript"
        assert arity_res["valid"] is False
        assert any(
            e["code"] == "ARG_COUNT_MISMATCH" and "AddNewBoundary" in e["message"]
            for e in arity_res["errors"]
        )

        # 3. Item(0) out-of-bounds warning in VBScript
        idx_res = verify_catia_script(
            "Sub CATMain()\n"
            "  Dim partDoc As PartDocument\n"
            "  Set partDoc = CATIA.ActiveDocument\n"
            "  Set hb = partDoc.Part.HybridBodies.Item(0)\n"
            "End Sub\n",
            db,
        )
        assert idx_res["language"] == "vbscript"
        assert idx_res["valid"] is True
        assert any(w["code"] == "ONE_BASED_INDEX" for w in idx_res["warnings"])

        # 4. PutIcon("C:\icons\steel.jpg") violation in VBScript
        puticon_res = verify_catia_script(
            "Sub CATMain()\n"
            "  Dim oMat As Material\n"
            '  oMat.PutIcon("C:\\icons\\steel.jpg")\n'
            "End Sub\n",
            db,
        )
        assert puticon_res["language"] == "vbscript"
        assert puticon_res["valid"] is False
        assert any(
            e["code"] == "PITFALL_VIOLATION" and "PutIcon" in e["message"]
            for e in puticon_res["errors"]
        )

        # 5. Valid VBScript passes cleanly
        valid_res = verify_catia_script(
            "Sub CATMain()\n"
            "  Dim partDoc As PartDocument\n"
            "  Set partDoc = CATIA.ActiveDocument\n"
            "  Dim oPart As Part\n"
            "  Set oPart = partDoc.Part\n"
            "  Dim hb As HybridBody\n"
            "  Set hb = oPart.HybridBodies.Item(1)\n"
            "  Dim r1 As Reference\n"
            "  Set r1 = oPart.CreateReferenceFromObject(hb)\n"
            "  Dim bnd\n"
            "  Set bnd = oPart.HybridShapeFactory.AddNewBoundary(0, r1, r1)\n"
            "  oPart.Update()\n"
            "End Sub\n",
            db,
        )
        assert valid_res["language"] == "vbscript"
        assert valid_res["valid"] is True
        assert valid_res["errors"] == []
        assert valid_res["checked_calls"] >= 5
    finally:
        db.close_all()


# ---------------------------------------------------------------------------
# FEAT-03: CatiaClient (classify_com_error, dynamic_dispatch, get_session_info)
# ---------------------------------------------------------------------------


def test_feat03_classify_com_error_and_dynamic_dispatch(monkeypatch: pytest.MonkeyPatch):
    assert classify_com_error(ImportError("No module named win32com"))[0] == "pywin32_missing"

    monkeypatch.setattr(client_mod.sys, "platform", "linux")
    assert classify_com_error(OSError("not windows"))[0] == "not_supported_platform"

    monkeypatch.setattr(client_mod.sys, "platform", "win32")

    class _FakeComError(Exception):
        def __init__(self, hresult: int, msg: str = ""):
            super().__init__(hresult, msg)
            self.hresult = hresult

    assert classify_com_error(_FakeComError(HRESULT_RPC_E_CALL_REJECTED, "Call rejected"))[0] == "rpc_busy_or_modal_dialog"
    assert classify_com_error(_FakeComError(HRESULT_RPC_E_SERVERCALL_RETRYLATER, "Retry later"))[0] == "rpc_busy_or_modal_dialog"
    assert classify_com_error(_FakeComError(HRESULT_MK_E_UNAVAILABLE, "Operation unavailable"))[0] == "catia_not_running"
    assert classify_com_error(_FakeComError(HRESULT_CO_E_CLASSSTRING, "Invalid class string"))[0] == "catia_not_running"
    assert classify_com_error(RuntimeError("unexpected failure"))[0] == "com_error"

    # dynamic_dispatch behaviors
    assert CatiaClient.dynamic_dispatch(None) is None

    plain_obj = SimpleNamespace(Name="NoOleObj")
    assert CatiaClient.dynamic_dispatch(plain_obj) is plain_obj

    ole_sentinel = object()
    com_obj = SimpleNamespace(_oleobj_=ole_sentinel)
    wrapped_sentinel = SimpleNamespace(wrapped=True)

    fake_dynamic_mod = types.ModuleType("win32com.client.dynamic")
    fake_dynamic_mod.Dispatch = mock.MagicMock(return_value=wrapped_sentinel)
    fake_client_mod = types.ModuleType("win32com.client")
    fake_client_mod.dynamic = fake_dynamic_mod
    fake_win32_mod = types.ModuleType("win32com")
    fake_win32_mod.client = fake_client_mod

    with mock.patch.dict(
        sys.modules,
        {
            "win32com": fake_win32_mod,
            "win32com.client": fake_client_mod,
            "win32com.client.dynamic": fake_dynamic_mod,
        },
    ):
        res = CatiaClient.dynamic_dispatch(com_obj)
        assert res is wrapped_sentinel
        fake_dynamic_mod.Dispatch.assert_called_once_with(ole_sentinel)

        fake_dynamic_mod.Dispatch.side_effect = RuntimeError("dispatch error")
        assert CatiaClient.dynamic_dispatch(com_obj) is com_obj


def test_feat03_get_session_info_graceful_and_mocked_session(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(client_mod, "_collect_catenv_info", lambda release_hint="": {"doc_root": None, "install_root": None, "detected_release": None})
    monkeypatch.setattr(client_mod, "_check_docs_db_alignment", lambda rel: {"docs_db_available": False, "status": "docs_db_missing", "session_release": rel})

    client = CatiaClient()

    # 1. Non-Windows platform returns gracefully
    monkeypatch.setattr(client_mod.sys, "platform", "linux")
    linux_info = client.get_session_info()
    assert linux_info["available"] is False
    assert linux_info["status"] == "unavailable"
    assert linux_info["error_code"] == "not_supported_platform"
    assert linux_info["hint"]

    # 2. Windows without pywin32 returns gracefully
    monkeypatch.setattr(client_mod.sys, "platform", "win32")
    monkeypatch.setattr(CatiaClient, "is_pywin32_available", staticmethod(lambda: False))
    no_pywin_info = client.get_session_info()
    assert no_pywin_info["available"] is False
    assert no_pywin_info["error_code"] == "pywin32_missing"

    # 3. Windows with pywin32 but no running CATIA instance
    monkeypatch.setattr(CatiaClient, "is_pywin32_available", staticmethod(lambda: True))
    monkeypatch.setattr(client_mod, "com_initialized", lambda: mock.MagicMock(__enter__=lambda s: False, __exit__=lambda s, *a: None))

    class _UnavailableExc(Exception):
        hresult = HRESULT_MK_E_UNAVAILABLE

    monkeypatch.setattr(client, "connect", mock.MagicMock(side_effect=_UnavailableExc("Operation unavailable")))
    no_catia_info = client.get_session_info()
    assert no_catia_info["available"] is False
    assert no_catia_info["status"] == "unavailable"
    assert no_catia_info["error_code"] == "catia_not_running"

    # 4. Windows with CATIA busy / modal dialog (RPC_E_CALL_REJECTED)
    class _BusyExc(Exception):
        hresult = HRESULT_RPC_E_CALL_REJECTED

    monkeypatch.setattr(client, "connect", mock.MagicMock(side_effect=_BusyExc("Call was rejected by callee")))
    busy_info = client.get_session_info()
    assert busy_info["available"] is False
    assert busy_info["status"] == "error"
    assert busy_info["error_code"] == "rpc_busy_or_modal_dialog"

    # 5. Active mocked CATIA session
    fake_app = SimpleNamespace(
        Name="CATIA",
        Caption="CATIA V5",
        Visible=True,
        SystemConfiguration=SimpleNamespace(Release=27, ServicePack=6),
        GetWorkbenchId=lambda: "PartWorkbench",
        Documents=SimpleNamespace(Count=1),
        ActiveDocument=SimpleNamespace(
            Name="Bracket.CATPart",
            FullName=r"D:\models\Bracket.CATPart",
            Selection=SimpleNamespace(Count=3),
        ),
    )
    monkeypatch.setattr(client, "connect", mock.MagicMock(return_value=fake_app))
    ok_info = client.get_session_info()
    assert ok_info["available"] is True
    assert ok_info["status"] == "connected"
    assert ok_info["application_name"] == "CATIA"
    assert ok_info["release"] == "V5R27"
    assert ok_info["service_pack"] == "SP6"
    assert ok_info["visible"] is True
    assert ok_info["workbench_id"] == "PartWorkbench"
    assert ok_info["open_documents_count"] == 1
    assert ok_info["active_document"] == {
        "name": "Bracket.CATPart",
        "type": "PartDocument",
        "full_name": r"D:\models\Bracket.CATPart",
    }
    assert ok_info["selection_count"] == 3


# ---------------------------------------------------------------------------
# FEAT-04: ObjectGraph polymorphic edges & CatalystDB.get_interface_chain
# ---------------------------------------------------------------------------


def test_feat04_object_graph_polymorphic_edges(tmp_path: Path):
    db_file = tmp_path / "feat04_graph.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE interfaces (name TEXT PRIMARY KEY, framework TEXT, description TEXT, inheritance_chain TEXT);
        CREATE TABLE properties (interface_name TEXT, name TEXT, type TEXT, readonly BOOLEAN, declared_in TEXT, description TEXT DEFAULT '');
        CREATE TABLE methods (interface_name TEXT, name TEXT, return_type TEXT, params_json TEXT, declared_in TEXT, description TEXT DEFAULT '', returns_desc TEXT DEFAULT '');
        """
    )
    conn.executemany(
        "INSERT INTO interfaces VALUES (?, '', '', ?)",
        [
            ("Application", json.dumps(["Application", "AnyObject"])),
            ("AnyObject", json.dumps(["AnyObject"])),
            ("Document", json.dumps(["Document", "AnyObject"])),
            ("PartDocument", json.dumps(["PartDocument", "Document", "AnyObject"])),
            ("ProductDocument", json.dumps(["ProductDocument", "Document", "AnyObject"])),
            ("Part", json.dumps(["Part", "AnyObject"])),
            ("Product", json.dumps(["Product", "AnyObject"])),
            ("SPAWorkbench", json.dumps(["SPAWorkbench", "Workbench", "AnyObject"])),
            ("Inertia", json.dumps(["Inertia", "AnyObject"])),
            ("Parameters", json.dumps(["Parameters", "Collection", "AnyObject"])),
            ("Length", json.dumps(["Length", "RealParam", "Parameter", "AnyObject"])),
            ("Formula", json.dumps(["Formula", "Relation", "AnyObject"])),
            ("RealParam", json.dumps(["RealParam", "Parameter", "AnyObject"])),
            ("Measurable", json.dumps(["Measurable", "AnyObject"])),
        ],
    )
    conn.executemany(
        "INSERT INTO properties VALUES (?, ?, ?, 1, ?, '')",
        [
            ("Application", "ActiveDocument", "Document", "Application"),
            ("PartDocument", "Part", "Part", "PartDocument"),
            ("ProductDocument", "Product", "Product", "ProductDocument"),
            ("Part", "Parameters", "Parameters", "Part"),
        ],
    )
    conn.executemany(
        "INSERT INTO methods VALUES (?, ?, ?, ?, ?, '', '')",
        [
            (
                "SPAWorkbench",
                "ResolveMeasurable",
                "void",
                json.dumps([
                    {"name": "iTarget", "type": "AnyObject", "direction": "in"},
                    {"name": "oMeasurable", "type": "Measurable", "direction": "out"},
                ]),
                "SPAWorkbench",
            ),
        ],
    )
    conn.commit()

    # Check both direct graph construction and materialized object_edges reload
    for phase in ("direct", "materialized"):
        if phase == "materialized":
            edge_count = materialize_object_edges(conn)
            assert edge_count > 0
        graph = ObjectGraph(conn)

        # 1. GetWorkbench("SPAWorkbench") polymorphic edge
        spa_nav = graph.find_navigation_path("Application", "SPAWorkbench")
        assert spa_nav is not None
        assert 'GetWorkbench("SPAWorkbench")' in spa_nav["python_chain"]

        # 2. GetTechnologicalObject("Inertia") polymorphic edge
        inertia_nav = graph.find_navigation_path("Product", "Inertia")
        assert inertia_nav is not None
        assert 'GetTechnologicalObject("Inertia")' in inertia_nav["python_chain"]

        # 3. Parameters -> Length / Formula / RealParam polymorphic edges
        for target_param in ("Length", "Formula", "RealParam"):
            p_nav = graph.find_navigation_path("Parameters", target_param)
            assert p_nav is not None
            assert p_nav["python_chain"] == "parameters.Item(1)"

        # 4. out_param edge: SPAWorkbench.ResolveMeasurable -> Measurable
        meas_nav = graph.find_navigation_path("SPAWorkbench", "Measurable")
        assert meas_nav is not None
        assert meas_nav["steps"][0]["kind"] == "out_param"
        assert meas_nav["steps"][0]["via"] == "ResolveMeasurable"

    conn.close()


def test_feat04_catalyst_db_get_interface_chain_application_to_pad(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    core_db = build_synthetic_core_db(tmp_path / "feat04_chain.db")
    conn = sqlite3.connect(core_db)
    # Add an out_param method on Pad to verify out_param chain tips too
    conn.execute("INSERT INTO interfaces VALUES ('Limit', 'PartInterfaces', 'Limit interface.', '[\"Limit\", \"AnyObject\"]')")
    conn.execute(
        "INSERT INTO methods VALUES ('Pad', 'GetLimits', 'void', ?, 'Pad', 'Gets pad limit via out param.', '')",
        (json.dumps([{"name": "oLimit", "type": "Limit", "direction": "out"}]),),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("CATALYST_DB_PATH", str(core_db))
    db = CatalystDB(core_db)
    try:
        chain = db.get_interface_chain("Pad", from_interface="Application")
        assert chain["found"] is True
        assert chain["source"] == "Application"
        assert chain["target"] == "Pad"
        assert chain["hops"] >= 4
        assert "PartDocument" in chain["route"]
        assert "ShapeFactory" in chain["route"]
        assert chain["python_chain"].startswith("catia.ActiveDocument.")
        assert "AddNewPad(iSketch: AnyObject, iHeight: double) -> Pad" in chain["python_chain"]
        assert any(st["kind"] == "subtype_cast" for st in chain["steps"])
        assert any("Runtime downcast" in tip for tip in chain["navigation_tips"])

        node_roles = {n["name"]: n["role"] for n in chain["nodes"]}
        assert node_roles["Application"] == "start"
        assert node_roles["Pad"] == "target"
        assert node_roles["Part"] == "intermediate"
        target_node = next(n for n in chain["nodes"] if n["name"] == "Pad")
        assert len(target_node["key_members"]) > 0

        # out_param chain tip
        limit_chain = db.get_interface_chain("Limit", from_interface="Pad")
        assert limit_chain["found"] is True
        assert any(st["kind"] == "out_param" for st in limit_chain["steps"])
        assert any("[out] parameter tuple" in tip for tip in limit_chain["navigation_tips"])

        # Missing target returns found=False cleanly
        missing = db.get_interface_chain("NonExistentInterfaceXYZ", from_interface="Application")
        assert missing["found"] is False
    finally:
        db.close_all()


# ---------------------------------------------------------------------------
# FEAT-05: search_settings bidirectional bridge, Simplified_Chinese CATNls, synonyms, search_grammar
# ---------------------------------------------------------------------------


def test_feat05_search_settings_bridge_and_simplified_chinese_catnls(tmp_path: Path):
    doc_root = tmp_path / "B27doc" / "English" / "online"
    install_root = tmp_path / "B27" / "win_b64"

    # Synthetic CAAScrSettings doc linking CacheSettingAtt <-> Cache.CATSettings <-> CATBatGenXMLSet
    settings_doc_dir = doc_root / "CAAScrSettings"
    settings_doc_dir.mkdir(parents=True)
    (settings_doc_dir / "Cache.htm").write_text(
        """<html><head><title>Cache Settings</title></head><body>
        <h1>Cache <a name="ToolsOptions.Infrastructure.ProductStructure.Cache"></a></h1>
        <p>Setting Repository: Cache.CATSettings</p>
        <p>COM controller interface: <code>CacheSettingAtt</code>.</p>
        <p>Export XML via <code>CATBatGenXMLSet.exe outdir Cache</code>.</p>
        </body></html>""",
        encoding="utf-8",
    )

    msg_dir = install_root / "resources" / "msgcatalog"
    zh_dir = msg_dir / "Simplified_Chinese"
    zh_dir.mkdir(parents=True)

    # English CATNls: one backed by CacheSettingAtt, one without COM controller (CatalogOption -> XML bridge)
    (msg_dir / "CATCacheOption.CATNls").write_text(
        'CATCacheOption.CacheActivation.Title = "Work with the cache system";\n'
        'CATCacheOption.CacheActivation.LongHelp = "Activates CGR cache mode.";\n',
        encoding="utf-8",
    )
    (msg_dir / "CATCatalogOption.CATNls").write_text(
        'CATCatalogOption.ResolvedComponents.Title = "Allow family component dynamic resolution";\n',
        encoding="utf-8",
    )

    # Simplified Chinese CATNls encoded in GBK
    (zh_dir / "CATCuiOptionEditor.CATNls").write_bytes(
        (
            'CATCuiOptionEditor.ResolvedComponents.Title = "允许在目录中动态解析族组件";\n'
            'CATCuiOptionEditor.CacheMode.LongHelp = "启用装配体轻量化缓存加载模式";\n'
        ).encode("gbk")
    )

    docs_db_path = tmp_path / "catalyst_docs.db"
    summary = CatalystDocsBuilder(
        output_db=docs_db_path,
        doc_root=tmp_path / "B27doc",
        install_root=tmp_path / "B27",
        release="B27",
        workers=1,
    ).build()
    assert summary["nls_zh_count"] == 2
    assert summary["setting_controller_count"] >= 1

    conn = sqlite3.connect(docs_db_path)
    try:
        sc_rows = conn.execute(
            "SELECT setting_att, repository_name, catsettings_file, options_path FROM setting_controllers"
        ).fetchall()
        assert any(r[0] == "CacheSettingAtt" and r[1] == "Cache" and r[2] == "Cache.CATSettings" for r in sc_rows)
    finally:
        conn.close()

    docs_db = CatalystDocsDB(docs_db_path)
    try:
        # 1. *SettingAtt bridge
        cache_res = docs_db.search_settings("cache system", scope="options")
        assert cache_res["total_nls_matches"] >= 1
        cache_entry = cache_res["nls_entries"][0]
        assert cache_entry["setting_controller"] == "CacheSettingAtt"
        assert "catia.SettingControllers.Item('CacheSettingAtt')" in cache_entry["automation_bridge"]

        # 2. Fallback XML roundtrip bridge (CATBatGenXMLSet / CATBatImpXMLSet)
        cat_res = docs_db.search_settings("dynamic resolution", nls_file="CATCatalogOption", scope="options")
        assert cat_res["total_nls_matches"] == 1
        cat_entry = cat_res["nls_entries"][0]
        assert cat_entry["setting_controller"] is None
        assert "CATBatGenXMLSet.exe" in cat_entry["automation_bridge"]
        assert "CATBatImpXMLSet.exe" in cat_entry["automation_bridge"]
        assert "CATBatGenXMLSet.exe" in cat_res["xml_roundtrip_hint"]

        # 3. Simplified Chinese search hits lang='zh'
        zh_res = docs_db.search_settings("动态解析", scope="options")
        assert zh_res["total_nls_matches"] >= 1
        assert any(e.get("lang") == "zh" and "动态解析" in e["text"] for e in zh_res["nls_entries"])
    finally:
        docs_db.close_all()


def test_feat05_synonyms_new_terms_and_search_grammar_workbenches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Synonyms: 拔模 / 抽壳 / 阵列
    draft_exp = expand_bilingual_queries("拔模")
    assert any("Draft" in q for q in draft_exp)
    assert any("AddNewDraft" in q for q in draft_exp)

    shell_exp = expand_bilingual_queries("抽壳")
    assert any("Shell" in q for q in shell_exp)
    assert any("AddNewShell" in q for q in shell_exp)

    pat_exp = expand_bilingual_queries("阵列")
    assert any("Pattern" in q for q in pat_exp)
    assert any("RectPattern" in q for q in pat_exp)

    assert any("RectPattern" in q for q in expand_bilingual_queries("矩形阵列"))
    assert any("CircPattern" in q for q in expand_bilingual_queries("圆形阵列"))

    # Search grammar: Knowledgeware / SheetMetal / DMU
    kwe = get_search_grammar(workbench="Knowledgeware")
    assert kwe["workbench"] == "Knowledgeware"
    assert kwe["prefix"] == "CATKweSearch"
    kwe_types = {t["type"] for t in kwe["types"]}
    assert {"Formula", "Rule", "Check", "DesignTable", "Parameter"}.issubset(kwe_types)

    smd = get_search_grammar(workbench="SheetMetal", query_type="Bend")
    assert smd["workbench"] == "SheetMetal"
    assert smd["prefix"] == "CATSmdSearch"
    assert smd["suggested_query"] == "CATSmdSearch.Bend,all"

    dmu = get_search_grammar(workbench="DMU")
    assert dmu["workbench"] == "DMU"
    assert dmu["prefix"] == "CATDMUSearch"
    dmu_types = {t["type"] for t in dmu["types"]}
    assert {"Clash", "Distance", "Section", "AnnotatedView"}.issubset(dmu_types)

    # Also verify CatalystDB.get_search_syntax delegates consistently
    core_db = build_synthetic_core_db(tmp_path / "feat05_grammar.db")
    monkeypatch.setenv("CATALYST_DB_PATH", str(core_db))
    db = CatalystDB(core_db)
    try:
        overview = db.get_search_syntax()
        assert {"Knowledgeware", "SheetMetal", "DMU"}.issubset(set(overview["workbenches"].keys()))
        assert db.get_search_syntax(workbench="SheetMetal")["prefix"] == "CATSmdSearch"
    finally:
        db.close_all()


# ---------------------------------------------------------------------------
# FEAT-06: CATALYST_EXTRA_RECIPES_DIR, data/pitfalls.json, CatalystBuilder method_caveats
# ---------------------------------------------------------------------------


def test_feat06_extra_recipes_dir_hot_mount_and_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    core_db = build_synthetic_core_db(tmp_path / "feat06_recipes.db")
    extra_dir = tmp_path / "team_private_recipes"
    extra_dir.mkdir()

    recipe_1 = [
        {
            "interface_name": "Part",
            "title": "Team Private Sheetmetal Flange Helper",
            "workbench": "SheetMetal",
            "tags": "sheetmetal,flange,PrivateFlangeHotMountToken",
            "provenance": {
                "source_type": "internal",
                "source_url": "https://intranet.example.com/recipes/flange",
                "source_ref": "TeamLib",
                "author": "AeroTeam",
                "license": "MIT",
                "original_language": "Python",
                "verified_date": "2026-12-01",
            },
            "description": "Custom team recipe for PrivateFlangeHotMountToken generation.",
            "code": "import win32com.client\ncatia = win32com.client.Dispatch('CATIA.Application')\n",
        }
    ]
    (extra_dir / "team_recipes_1.json").write_text(json.dumps(recipe_1, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("CATALYST_DB_PATH", str(core_db))
    monkeypatch.setenv("CATALYST_EXTRA_RECIPES_DIR", str(extra_dir))

    db = CatalystDB(core_db)
    try:
        hits = db.search_recipes("PrivateFlangeHotMountToken", source="community", limit=5)
        assert len(hits) == 1
        assert hits[0]["title"] == "Team Private Sheetmetal Flange Helper"

        uc_hits = db.get_usecases("Part", source="community", query="PrivateFlangeHotMountToken")
        assert len(uc_hits) == 1

        # Hot-reload: add a second file on the SAME CatalystDB instance without restarting or rebuilding DB
        recipe_2 = [
            {
                "interface_name": "Pad",
                "title": "Hot Reloaded Pad Macro",
                "workbench": "PartDesign",
                "tags": "pad,HotReloadSecondFileToken",
                "description": "Added dynamically while DB is open.",
                "code": "import win32com.client\n",
            }
        ]
        (extra_dir / "team_recipes_2.json").write_text(json.dumps(recipe_2, ensure_ascii=False), encoding="utf-8")
        hits_2 = db.search_recipes("HotReloadSecondFileToken", source="community", limit=5)
        assert len(hits_2) == 1
        assert hits_2[0]["title"] == "Hot Reloaded Pad Macro"
    finally:
        db.close_all()


def test_feat06_pitfalls_json_coverage():
    pitfalls_path = PROJECT_ROOT / "data" / "pitfalls.json"
    assert pitfalls_path.exists()
    items = json.loads(pitfalls_path.read_text(encoding="utf-8"))
    assert isinstance(items, list)
    assert len(items) >= 10

    required_fields = ("interface", "member", "severity", "category", "summary", "detail", "safe_pattern")
    for idx, entry in enumerate(items):
        for field in required_fields:
            assert entry.get(field), f"pitfalls.json entry #{idx} missing non-empty '{field}'"

    expected_pairs = [
        ("Material", "PutIcon"),
        ("CatalogDocument", "CreateCatalogFromcsv"),
        ("DesignTable", "Synchronize"),
        ("Application", "DisplayFileAlerts"),
        ("Product", "ApplyWorkMode"),
        ("Document", "ExportData"),
        ("Selection", "Search"),
        ("Part", "InWorkObject"),
        ("VisPropertySet", "SetRealColor"),
        ("DesignTable", "AddAssociation"),
    ]
    for iface, member in expected_pairs:
        pf = get_method_pitfall(iface, member)
        assert pf is not None, f"Missing pitfall for {iface}.{member}"


def test_feat06_builder_method_caveats_and_get_interface_auto_caveats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    raw_dir = tmp_path / "raw"
    iface_dir = raw_dir / "generated" / "interfaces" / "CATMatInterfaces"
    idx_dir = raw_dir / "generated" / "interfaces" / "_index"
    iface_dir.mkdir(parents=True)
    idx_dir.mkdir(parents=True)
    (idx_dir / "jsTree.js").write_text("", encoding="utf-8")

    html_content = """
    <html><body>
    <script>generatedFatherClass('interface_Material_1','Material','0');</script>
    <b><i>Represents a CATIA Material.</i></b><hr>

    <a name="CacheFlag"></a>
    <table><tr><td>o Property <b>CacheFlag</b>( ) As <script>activateLink('boolean','boolean')</script> (Read Only)</td></tr></table>
    <dl><dd>Returns cache flag. The material document must be active before reading this flag.</dd></dl>

    <a name="PutIcon"></a>
    <table><tr><td>o Sub <b>PutIcon</b>(<script>activateLink('CATBSTR','CATBSTR')</script> <tt>iPath</tt>)</td></tr></table>
    <dl><dd>Reads the icon. The parameter is the path of the folder where the JPEG is going to be read Ex : E:\\folder\\</dd></dl>

    <a name="BatchSync"></a>
    <table><tr><td>o Sub <b>BatchSync</b>()</td></tr></table>
    <dl><dd>Synchronizes material catalog. Only usable in Batch Mode.</dd></dl>

    <a name="SilentReset"></a>
    <table><tr><td>o Sub <b>SilentReset</b>()</td></tr></table>
    <dl><dd>Resets material cache. This method does nothing if no rendering data exists.</dd></dl>
    </body></html>
    """
    (iface_dir / "interface_Material_1.htm").write_text(html_content, encoding="utf-8")

    dist_dir = tmp_path / "dist"
    built_db = CatalystBuilder(raw_dir=raw_dir, dist_dir=dist_dir, workers=1).build()

    conn = sqlite3.connect(built_db)
    try:
        rows = conn.execute(
            "SELECT interface_name, member_name, member_kind, category, rule FROM method_caveats"
        ).fetchall()
        assert len(rows) >= 4
        categories_by_member = {(r[1], r[3]) for r in rows}
        assert ("PutIcon", "FOLDER_PATH_CONTRACT") in categories_by_member
        assert ("BatchSync", "BATCH_MODE_ONLY") in categories_by_member
        assert ("SilentReset", "SILENT_NOOP_BEHAVIOR") in categories_by_member
        assert ("CacheFlag", "STRICT_PRECONDITION") in categories_by_member

        meta_cnt = conn.execute(
            "SELECT value FROM core_meta WHERE key = 'method_caveat_count'"
        ).fetchone()
        assert meta_cnt is not None and int(meta_cnt[0]) == len(rows)
    finally:
        conn.close()

    monkeypatch.setenv("CATALYST_DB_PATH", str(built_db))
    db = CatalystDB(built_db)
    try:
        for detail_mode in ("full", "compact"):
            info = db.get_interface("Material", detail=detail_mode, include_usecases=False)
            assert info is not None
            props = {p["name"]: p for p in info["properties"]}
            methods = {m["name"]: m for m in info["methods"]}

            assert "auto_caveats" in props["CacheFlag"]
            assert any(c["category"] == "STRICT_PRECONDITION" for c in props["CacheFlag"]["auto_caveats"])

            # PutIcon keeps curated pitfall_warning AND surfaces auto_caveats
            assert "pitfall_warning" in methods["PutIcon"]
            assert "auto_caveats" in methods["PutIcon"]
            assert any(c["category"] == "FOLDER_PATH_CONTRACT" for c in methods["PutIcon"]["auto_caveats"])

            assert any(c["category"] == "BATCH_MODE_ONLY" for c in methods["BatchSync"]["auto_caveats"])
            assert any(c["category"] == "SILENT_NOOP_BEHAVIOR" for c in methods["SilentReset"]["auto_caveats"])
    finally:
        db.close_all()
