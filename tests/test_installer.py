"""
Regression tests for CHM unpacker reliability, explicit 7z/hh choice,
cross-platform path parsing/joining, CATEnv release alignment,
and one-click MCP installer compatibility.
Runnable via both `pytest` and stdlib `python -m unittest`.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import install as installer
from src.engine import docs_db, local_config
from src.parser import chm_unpacker


class TestChmUnpackerAndInstaller(unittest.TestCase):
    def test_has_extracted_html_ignores_gitkeep(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            (out_dir / ".gitkeep").write_text("", encoding="utf-8")
            self.assertFalse(chm_unpacker._has_extracted_html(out_dir))

            nested = out_dir / "generated" / "interfaces"
            nested.mkdir(parents=True)
            (nested / "Pad.htm").write_text("<html></html>", encoding="utf-8")
            self.assertTrue(chm_unpacker._has_extracted_html(out_dir))

    def test_no_silent_hh_fallback_when_7z_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chm = root / "My Source Dir" / "V5Automation.chm"
            chm.parent.mkdir(parents=True)
            chm.write_bytes(b"ITSF")
            out_dir = root / "My Target Dir" / "raw"

            with (
                mock.patch.object(chm_unpacker, "_find_7z", return_value=None),
                mock.patch.object(chm_unpacker, "_unpack_with_hh", return_value=True) as mock_hh,
            ):
                ok_default = chm_unpacker.unpack_chm(chm, out_dir, allow_hh_fallback=False)
                self.assertFalse(ok_default)
                mock_hh.assert_not_called()

                if os.name == "nt":
                    ok_explicit = chm_unpacker.unpack_chm(chm, out_dir, allow_hh_fallback=True)
                    self.assertTrue(ok_explicit)
                    mock_hh.assert_called_once()

    def test_ensure_unpacker_choice_noninteractive_policy(self):
        with (
            mock.patch.object(chm_unpacker, "_find_7z", return_value=None),
            mock.patch.object(chm_unpacker, "_find_hh", return_value=r"C:\Windows\hh.exe"),
        ):
            ready, use_hh = chm_unpacker.ensure_unpacker_choice(interactive=False, allow_hh_fallback=False)
            self.assertEqual((ready, use_hh), (False, False))

            if os.name == "nt":
                ready2, use_hh2 = chm_unpacker.ensure_unpacker_choice(interactive=False, allow_hh_fallback=True)
                self.assertEqual((ready2, use_hh2), (True, True))

    def test_7z_invocation_preserves_spaces_in_source_and_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chm = root / "Program Files" / "Dassault Systemes" / "V5Automation.chm"
            chm.parent.mkdir(parents=True)
            chm.write_bytes(b"ITSF")
            out_dir = root / "My Projects" / "CATalyst Repo" / "data" / "raw"

            captured_cmd = []

            def _fake_run(cmd, **kwargs):
                captured_cmd.extend(cmd)
                (out_dir / "index.htm").write_text("<html>ok</html>", encoding="utf-8")
                return mock.Mock(returncode=0, stderr="")

            with (
                mock.patch.object(chm_unpacker, "_find_7z", return_value="7z"),
                mock.patch.object(chm_unpacker.subprocess, "run", side_effect=_fake_run),
            ):
                ok = chm_unpacker.unpack_chm(chm, out_dir)
                self.assertTrue(ok)
                self.assertEqual(captured_cmd[0], "7z")
                self.assertEqual(captured_cmd[1], "x")
                self.assertEqual(captured_cmd[2], str(chm.resolve()))
                self.assertEqual(captured_cmd[3], f"-o{out_dir.resolve()}")

    def test_parse_user_path_handles_spaces_quotes_powershell_and_mixed_slashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "Folder With Spaces" / "Sub Dir" / "V5Automation.chm"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"ITSF")

            # Quoted path with spaces
            p1 = local_config.parse_user_path(f'"{target}"')
            self.assertEqual(p1.resolve(), target.resolve())

            # PowerShell drag-and-drop syntax: & 'path with spaces'
            p2 = local_config.parse_user_path(f"& '{target}'")
            self.assertEqual(p2.resolve(), target.resolve())

            # Mixed '/' and '\' separators
            mixed = target.as_posix().replace("/Sub Dir/", "\\Sub Dir/")
            p3 = local_config.parse_user_path(mixed)
            self.assertEqual(p3.resolve(), target.resolve())

    def test_join_portable_rel_handles_both_slash_styles(self):
        base = Path("/opt/catia/B27doc/English/online") if os.name != "nt" else Path(r"D:\Docs\B27doc\English\online")
        p_posix = docs_db._join_portable_rel(base, "cceug_C2/images/pic.png")
        p_win = docs_db._join_portable_rel(base, r"cceug_C2\images\pic.png")
        self.assertEqual(p_posix, p_win)
        self.assertEqual(p_posix, base / "cceug_C2" / "images" / "pic.png")

    def test_catenv_blocks_cross_release_plugin_docs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            b27_inst = root / "Dassault Systemes" / "B27" / "win_b64"
            (b27_inst / "resources" / "msgcatalog").mkdir(parents=True)

            b21_plugin_doc = root / "TY3ToCATIA_WIN64" / "B21" / "win_b64" / "doc" / "English" / "online"
            (b21_plugin_doc / "plugin_C2").mkdir(parents=True)

            catenv_dir = root / "CATEnv"
            catenv_dir.mkdir()
            (catenv_dir / "CATIA_P3.V5-6R2017.B27.txt").write_text(
                f"CATInstallPath={b27_inst}\nCATDocView={root / 'Dassault Systemes' / 'B27doc'}\n",
                encoding="utf-8",
            )
            (catenv_dir / "Ty3CatiaV5.5-B21.txt").write_text(
                f"CATDocView={root / 'TY3ToCATIA_WIN64' / 'B21' / 'win_b64' / 'doc'}\n",
                encoding="utf-8",
            )

            found_doc, found_inst = local_config.discover_from_catenv(catenv_dirs=[catenv_dir])
            self.assertEqual(found_inst, b27_inst.resolve())
            self.assertIsNone(found_doc)

    def test_resolve_chm_from_user_input_accepts_file_or_install_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            b27 = Path(tmp) / "Dassault Systemes" / "B27"
            chm = b27 / "win_b64" / "code" / "bin" / "V5Automation.chm"
            chm.parent.mkdir(parents=True)
            chm.write_bytes(b"ITSF")

            self.assertEqual(installer._resolve_chm_from_user_input(f"& '{chm}'"), chm.resolve())
            self.assertEqual(installer._resolve_chm_from_user_input(str(b27)), chm.resolve())
            self.assertEqual(installer._resolve_chm_from_user_input(str(b27 / "win_b64")), chm.resolve())

    def test_register_mcp_config_preserves_other_servers_and_uses_native_separators(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "mcp_config.json"
            original = {
                "mcpServers": {
                    "kicad-mcp": {"command": "node", "args": ["index.js"]},
                    "catalyst": {
                        "command": "uv",
                        "args": ["run", "src/mcp/server.py"],
                        "env": {"CUSTOM_FLAG": "keep_me"},
                    },
                }
            }
            cfg_path.write_text(json.dumps(original, indent=2), encoding="utf-8")

            b27_inst = root / "Program Files" / "Dassault Systemes" / "B27" / "win_b64"
            b27_inst.mkdir(parents=True)

            out_cfg, bak = installer.register_mcp_config(
                config_path=cfg_path,
                project_root=root / "My Projects" / "CATalyst",
                uv_bin=str(root / "uv" / "uv.exe"),
                install_root=b27_inst,
                doc_root=None,
            )

            self.assertEqual(out_cfg, cfg_path)
            self.assertIsNotNone(bak)
            self.assertTrue(bak.is_file())

            updated = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["mcpServers"]["kicad-mcp"], original["mcpServers"]["kicad-mcp"])

            cat = updated["mcpServers"]["catalyst"]
            self.assertIn("src.mcp.server", cat["args"])
            self.assertEqual(cat["env"]["CUSTOM_FLAG"], "keep_me")
            self.assertEqual(cat["env"]["PYTHONUTF8"], "1")
            expected_inst = str(b27_inst.parent.resolve())
            self.assertEqual(cat["env"]["CATALYST_INSTALL_ROOT"], expected_inst)
            self.assertNotIn("CATALYST_DOC_ROOT", cat["env"])

    def test_install_ps1_is_pure_ascii_for_powershell_51(self):
        ps1_bytes = (Path(__file__).resolve().parent.parent / "install.ps1").read_bytes()
        try:
            ps1_bytes.decode("ascii")
        except UnicodeDecodeError as exc:
            self.fail(
                f"install.ps1 must stay pure ASCII to avoid Windows PowerShell 5.1 codepage parsing bugs: {exc}"
            )

    def _prepare_core_db_env(self):
        """Ensure CATALYST_DB_PATH points to an existing or temporary synthetic core DB."""
        project_root = Path(__file__).resolve().parent.parent
        env = dict(os.environ)
        real_db = project_root / "dist" / "catalyst.db"
        if env.get("CATALYST_DB_PATH") or real_db.is_file():
            return env, None

        from tests.conftest import build_synthetic_core_db

        tmp_dir_obj = tempfile.TemporaryDirectory()
        synth_db = build_synthetic_core_db(Path(tmp_dir_obj.name) / "catalyst.db")
        env["CATALYST_DB_PATH"] = str(synth_db)
        return env, tmp_dir_obj

    def test_run_mcp_self_check_succeeds_under_default_card_mode(self):
        env, tmp_dir_obj = self._prepare_core_db_env()
        try:
            with mock.patch.dict(os.environ, env, clear=True):
                os.environ.pop("CATALYST_OUTPUT_FORMAT", None)
                res = installer.run_mcp_self_check(expect_docs_db=False)
        finally:
            if tmp_dir_obj is not None:
                import src.mcp.server as mcp_server

                mcp_server._close_db_instance(mcp_server._db_instance, "CatalystDB")
                mcp_server._db_instance = None
                mcp_server._close_db_instance(mcp_server._docs_db_instance, "CatalystDocsDB")
                mcp_server._docs_db_instance = None
                tmp_dir_obj.cleanup()
        self.assertTrue(res["core_ok"])
        self.assertIn(res["active_tools"], (6, 10))

    def test_mcp_stdio_handshake_smoke(self):
        import asyncio
        import subprocess
        import sys
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        project_root = Path(__file__).resolve().parent.parent
        expected_tools = {
            "get_catia_interface",
            "get_catia_usecases",
            "search_catia_recipes",
            "get_catia_search_syntax",
            "search_catia_api",
            "get_catia_enum",
            "search_catia_docs",
            "get_catia_doc_page",
            "search_catia_settings",
            "search_catia_samples",
            "verify_catia_script",
            "get_catia_session_info",
            "get_catia_interface_chain",
        }

        # Windows asyncio requires socket.socketpair() for its self-pipe; restricted sandboxes
        # that block loopback sockets hang inside new_event_loop(). Probe safely with timeout=2.
        try:
            subprocess.run(
                [sys.executable, "-c", "import socket; s=socket.socketpair(); s[0].close(); s[1].close()"],
                check=True,
                timeout=2,
                capture_output=True,
            )
        except (subprocess.TimeoutExpired, OSError):
            import src.mcp.server as mcp_server

            if hasattr(mcp_server.mcp, "_tool_manager"):
                reg = {t.name for t in mcp_server.mcp._tool_manager.list_tools()}
                self.assertTrue(expected_tools.issubset(reg))
            self.skipTest("Loopback socketpair blocked by restricted sandbox; skipping live stdio subprocess handshake.")

        env, tmp_dir_obj = self._prepare_core_db_env()

        async def _probe():
            server_params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "src.mcp.server"],
                cwd=str(project_root),
                env=env,
            )
            async with stdio_client(server_params) as (read, write):
                async with ClientSession(read, write) as session:
                    await asyncio.wait_for(session.initialize(), timeout=10)
                    tools_resp = await asyncio.wait_for(session.list_tools(), timeout=10)
                    tool_names = {t.name for t in tools_resp.tools}
                    call_resp = await asyncio.wait_for(
                        session.call_tool(
                            "get_catia_interface",
                            {"name": "Pad", "member_name": "GetDirection"},
                        ),
                        timeout=10,
                    )
                    text = "".join(
                        getattr(block, "text", "") for block in (call_resp.content or [])
                    )
                    return tool_names, text

        try:
            tool_names, card_text = asyncio.run(asyncio.wait_for(_probe(), timeout=20))
        finally:
            if tmp_dir_obj is not None:
                tmp_dir_obj.cleanup()
        self.assertTrue(expected_tools.issubset(tool_names))
        self.assertTrue(card_text.startswith("# Pad"))
        self.assertIn("GetDirection", card_text)


if __name__ == "__main__":
    unittest.main()
