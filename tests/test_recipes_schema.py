import ast
import json
import sqlite3
import urllib.parse
from pathlib import Path

try:
    import pytest
except ImportError:
    class DummyPytest:
        def fixture(self, *args, **kwargs):
            def decorator(func):
                return func
            return decorator

        def skip(self, msg=""):
            pass
    pytest = DummyPytest()

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VALID_EXECUTION_MODES = {"com", "batch", "decision", "cli"}
NON_COM_RECEIVERS = {"os", "path", "subprocess", "Path", "win32com", "client", "dynamic", "json", "re", "sys", "f"}
PYTHON_STDLIB_METHODS = {
    "makedirs", "join", "normpath", "mkdir", "with_suffix", "write_text", "read_text",
    "write", "run", "Dispatch", "startswith", "endswith", "lower", "upper", "strip",
    "split", "splitlines", "append", "extend", "format", "items", "keys", "values",
    "get", "pop", "replace", "encode", "decode",
}


def _root_receiver_name(node: ast.AST) -> str:
    curr = node
    while isinstance(curr, ast.Attribute):
        curr = curr.value
    return curr.id if isinstance(curr, ast.Name) else ""


def test_community_recipes_schema():
    recipes_dir = PROJECT_ROOT / "data" / "recipes"
    assert recipes_dir.exists(), "data/recipes directory must exist"

    required_top_keys = ["interface_name", "title", "workbench", "tags", "provenance", "description", "code"]
    required_prov_keys = ["source_type", "source_url", "source_ref", "author", "license", "original_language", "verified_date"]

    json_files = list(recipes_dir.glob("*.json"))
    assert len(json_files) > 0, "At least one community recipe JSON file must exist"

    for json_file in json_files:
        with open(json_file, "r", encoding="utf-8") as f:
            recipes = json.load(f)

        assert isinstance(recipes, list), f"{json_file} must contain a JSON array of recipe objects"

        for idx, recipe in enumerate(recipes):
            # 1. Validate top-level keys
            for key in required_top_keys:
                assert key in recipe and recipe[key], f"Recipe #{idx} in {json_file.name} missing or empty '{key}'"

            # 2. Validate execution_mode when present
            exec_mode = str(recipe.get("execution_mode", "com")).strip().lower()
            assert exec_mode in VALID_EXECUTION_MODES, (
                f"Recipe #{idx} has unsupported execution_mode '{exec_mode}'"
            )

            # 3. Validate provenance structure
            prov = recipe["provenance"]
            assert isinstance(prov, dict), f"Recipe #{idx} provenance must be a dict"
            for pkey in required_prov_keys:
                assert pkey in prov and prov[pkey], f"Recipe #{idx} provenance missing '{pkey}'"

            # 4. Validate source_url format
            url = prov["source_url"]
            parsed_url = urllib.parse.urlparse(url)
            assert parsed_url.scheme in ("http", "https") and parsed_url.netloc, f"Recipe #{idx} has invalid source_url: {url}"

            # 5. Validate Python AST Syntax
            code_str = recipe["code"]
            try:
                tree = ast.parse(code_str)
            except SyntaxError as e:
                assert False, f"Recipe #{idx} has invalid Python syntax: {e}"
            assert len(tree.body) > 0, f"Recipe #{idx} code must not be empty"

            # 6. Execution mode & anti-hallucination / anti-dead-code checks
            if exec_mode == "com":
                assert "win32com" in code_str, f"COM Recipe #{idx} must target win32com"
            assert "_ = win32com.client.Dispatch" not in code_str, (
                f"Recipe #{idx} contains dead dummy win32com.client.Dispatch assignment"
            )
            assert "GetPointsEnvelope" not in code_str, (
                f"Recipe #{idx} contains hallucinated GetPointsEnvelope API"
            )
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr == "AddNewBoundary":
                        assert len(node.args) >= 3, (
                            f"Recipe #{idx} calls AddNewBoundary with invalid arity ({len(node.args)} args)"
                        )

            assert "c:\\users" not in code_str.lower(), f"Recipe #{idx} contains unsanitized user paths"


def test_recipes_com_methods_exist_in_real_db():
    real_db = PROJECT_ROOT / "dist" / "catalyst.db"
    if not real_db.exists():
        pytest.skip("dist/catalyst.db not built; skipping COM method existence gate")
        return

    conn = sqlite3.connect(f"file:{real_db}?mode=ro", uri=True)
    try:
        known_interfaces = {
            row[0].lower()
            for row in conn.execute("SELECT name FROM interfaces").fetchall()
            if row and row[0]
        }
        known_methods = {
            row[0].lower()
            for row in conn.execute("SELECT DISTINCT name FROM methods").fetchall()
            if row and row[0]
        }
    finally:
        conn.close()

    recipes_dir = PROJECT_ROOT / "data" / "recipes"
    for json_file in sorted(recipes_dir.glob("*.json")):
        recipes = json.loads(json_file.read_text(encoding="utf-8"))
        for idx, recipe in enumerate(recipes):
            iface = str(recipe.get("interface_name", "")).strip().lower()
            if iface and iface != "general":
                assert iface in known_interfaces, (
                    f"Recipe #{idx} in {json_file.name} references unknown interface '{recipe.get('interface_name')}'"
                )

            exec_mode = str(recipe.get("execution_mode", "com")).strip().lower()
            if exec_mode != "com":
                continue

            tree = ast.parse(recipe["code"])
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                    continue
                method_name = node.func.attr
                if method_name in PYTHON_STDLIB_METHODS:
                    continue
                root_recv = _root_receiver_name(node.func.value)
                if root_recv in NON_COM_RECEIVERS:
                    continue
                if isinstance(node.func.value, ast.Call) and isinstance(node.func.value.func, ast.Name):
                    if node.func.value.func.id == "Path":
                        continue
                assert method_name.lower() in known_methods, (
                    f"Recipe #{idx} in {json_file.name} calls unknown COM method '{method_name}'"
                )


def test_recipes_verify_catia_script_real_db_gate():
    """Run verify_catia_script gate across all community recipes when real dist/catalyst.db exists."""
    real_db = PROJECT_ROOT / "dist" / "catalyst.db"
    if not real_db.exists():
        pytest.skip("dist/catalyst.db not built; skipping verify_catia_script real DB gate")
        return

    from src.engine.db import CatalystDB
    from src.engine.script_verifier import verify_catia_script

    db = CatalystDB(real_db)
    try:
        recipes_dir = PROJECT_ROOT / "data" / "recipes"
        for json_file in sorted(recipes_dir.glob("*.json")):
            recipes = json.loads(json_file.read_text(encoding="utf-8"))
            for idx, recipe in enumerate(recipes):
                res = verify_catia_script(recipe["code"], db, language="python")
                assert res["valid"] is True and not res["errors"], (
                    f"Recipe #{idx} ('{recipe.get('title', '')}') in {json_file.name} "
                    f"failed verify_catia_script: {res['errors']}"
                )
    finally:
        db.close_all()


def test_recipes_verify_catia_script_synthetic_core_gate(tmp_path: Path, monkeypatch):
    """Always verify script_verifier gate behavior using an isolated synthetic DB (no dist/catalyst.db needed)."""
    from src.engine.db import CatalystDB
    from src.engine.script_verifier import verify_catia_script
    from tests.conftest import build_synthetic_core_db

    synth_db_path = build_synthetic_core_db(tmp_path / "synth_recipes_gate.db")
    monkeypatch.setenv("CATALYST_DB_PATH", str(synth_db_path))
    db = CatalystDB(synth_db_path)
    try:
        # 1. Non-COM recipes (batch / decision) from data/recipes must pass cleanly
        recipes_dir = PROJECT_ROOT / "data" / "recipes"
        for json_file in sorted(recipes_dir.glob("*.json")):
            recipes = json.loads(json_file.read_text(encoding="utf-8"))
            for idx, recipe in enumerate(recipes):
                exec_mode = str(recipe.get("execution_mode", "com")).strip().lower()
                if exec_mode == "com":
                    continue
                res = verify_catia_script(recipe["code"], db, language="python")
                assert res["valid"] is True and not res["errors"], (
                    f"Non-COM Recipe #{idx} in {json_file.name} failed verify_catia_script: {res['errors']}"
                )

        # 2. Valid COM snippet using synthetic DB interfaces passes with zero errors
        valid_com = (
            "import win32com.client\n"
            "catia = win32com.client.Dispatch('CATIA.Application')\n"
            "part = catia.ActiveDocument.Part\n"
            "pad = part.ShapeFactory.AddNewPad(None, 20.0)\n"
            "pad.GetDirection([0.0, 0.0, 1.0])\n"
        )
        ok_res = verify_catia_script(valid_com, db, language="python")
        assert ok_res["valid"] is True
        assert ok_res["errors"] == []
        assert ok_res["checked_calls"] >= 4

        # 3. Anti-pattern recipe code is intercepted
        bad_com = (
            "import win32com.client\n"
            "catia = win32com.client.Dispatch('CATIA.Application')\n"
            "part = catia.ActiveDocument.Part\n"
            "part.GetPointsEnvelope()\n"
        )
        bad_res = verify_catia_script(bad_com, db, language="python")
        assert bad_res["valid"] is False
        assert any(err["code"] == "UNKNOWN_MEMBER" for err in bad_res["errors"])
    finally:
        db.close_all()


