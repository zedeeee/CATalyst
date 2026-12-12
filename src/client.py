"""
CATIA COM Automation Client & Diagnostic Module.
Provides thread-safe COM initialization, dynamic dispatch helpers, structured
error classification, and read-only session diagnostics for active CATIA V5 instances.
"""

from __future__ import annotations

import logging
import os
import platform
import re
import sqlite3
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Standard COM HRESULT codes relevant to CATIA V5 automation
HRESULT_MK_E_UNAVAILABLE = -2147221021      # 0x800401E3: Operation unavailable (CATIA not in ROT)
HRESULT_CO_E_CLASSSTRING = -2147221005      # 0x800401F3: Invalid class string / prog_id not registered
HRESULT_RPC_E_CALL_REJECTED = -2147418111   # 0x80010001: Call was rejected by callee (modal dialog / busy)
HRESULT_RPC_E_SERVERCALL_RETRYLATER = -2147417846  # 0x8001010A: Message filter indicated busy
HRESULT_RPC_E_CHANGED_MODE = -2147417850    # 0x80010106: Cannot change thread mode after it is set

# Document extension -> CATIA Automation interface name fallback
_EXT_TO_DOC_TYPE: Dict[str, str] = {
    ".catpart": "PartDocument",
    ".catproduct": "ProductDocument",
    ".catdrawing": "DrawingDocument",
    ".catmaterial": "MaterialDocument",
    ".catalog": "CatalogDocument",
    ".catprocess": "ProcessDocument",
    ".catanalysis": "AnalysisDocument",
    ".catshape": "PartDocument",
}

_THREAD_COM_STATE = threading.local()


def _extract_hresult(exc: BaseException) -> Optional[int]:
    """Extract signed 32-bit COM HRESULT from pywintypes.com_error or compatible exceptions."""
    hr = getattr(exc, "hresult", None)
    if isinstance(hr, int):
        return hr
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int):
        return args[0]
    return None


def classify_com_error(exc: BaseException) -> Tuple[str, str]:
    """
    Classify a CATIA COM connection/invocation exception into a canonical
    `(error_code, actionable_hint)` pair.
    """
    if isinstance(exc, ImportError):
        return (
            "pywin32_missing",
            "Install pywin32 (`uv pip install pywin32` or `pip install pywin32`) to enable CATIA COM automation.",
        )
    if isinstance(exc, OSError) and sys.platform != "win32":
        return (
            "not_supported_platform",
            "CATIA V5 COM Automation is only supported on Windows platforms.",
        )

    hr = _extract_hresult(exc)
    msg_low = str(exc).lower()

    if hr in (HRESULT_RPC_E_CALL_REJECTED, HRESULT_RPC_E_SERVERCALL_RETRYLATER) or (
        "call was rejected by callee" in msg_low
        or "rpc_e_call_rejected" in msg_low
        or "servercall_retrylater" in msg_low
    ):
        return (
            "rpc_busy_or_modal_dialog",
            "CATIA V5 rejected the COM call (RPC_E_CALL_REJECTED). Dismiss any open modal dialog, "
            "exit active sketch/command edit mode, or wait for CATIA to finish computing.",
        )

    if hr in (HRESULT_MK_E_UNAVAILABLE, HRESULT_CO_E_CLASSSTRING) or (
        "operation unavailable" in msg_low
        or "mk_e_unavailable" in msg_low
        or "invalid class string" in msg_low
    ):
        return (
            "catia_not_running",
            "No active CATIA V5 instance was found in the Windows Running Object Table (ROT). "
            "Start CATIA V5 (CNEXT.exe) and ensure CATalyst and CATIA share the same privilege level (admin vs non-admin).",
        )

    return (
        "com_error",
        f"Unexpected COM error while communicating with CATIA V5 ({exc}). "
        "Verify CATIA V5 is responsive and running under the same user session and privilege level.",
    )


def ensure_com_initialized() -> bool:
    """
    Safely initialize COM on the current thread via `pythoncom.CoInitialize()`.
    Returns True if this call initialized COM (so the caller owns matching CoUninitialize),
    or False on non-Windows / when pythoncom is absent / when the thread is already initialized.
    """
    if sys.platform != "win32":
        return False
    try:
        import pythoncom  # type: ignore[import-not-found]
    except ImportError:
        return False

    try:
        pythoncom.CoInitialize()
        depth = getattr(_THREAD_COM_STATE, "depth", 0)
        _THREAD_COM_STATE.depth = depth + 1
        return True
    except Exception as exc:
        hr = _extract_hresult(exc)
        if hr == HRESULT_RPC_E_CHANGED_MODE:
            logger.debug("COM already initialized with a different apartment model on this thread.")
            return False
        logger.debug("pythoncom.CoInitialize() failed: %s", exc)
        return False


def uninitialize_com() -> None:
    """Safely release one COM initialization reference on the current thread."""
    if sys.platform != "win32":
        return
    depth = getattr(_THREAD_COM_STATE, "depth", 0)
    if depth <= 0:
        return
    try:
        import pythoncom  # type: ignore[import-not-found]
        pythoncom.CoUninitialize()
    except Exception as exc:
        logger.debug("pythoncom.CoUninitialize() failed: %s", exc)
    finally:
        _THREAD_COM_STATE.depth = max(0, depth - 1)


@contextmanager
def com_initialized() -> Iterator[bool]:
    """
    Thread-safe context manager wrapping `CoInitialize()` / `CoUninitialize()`.
    No-op on non-Windows platforms or when `pythoncom` is unavailable.
    """
    owned = ensure_com_initialized()
    try:
        yield owned
    finally:
        if owned:
            uninitialize_com()


def _normalize_release_to_bxx(release_raw: Any) -> Optional[str]:
    """Convert numeric or string release (e.g. 27, 'V5R27', 'B27') into canonical 'B27' token."""
    if release_raw is None:
        return None
    text = str(release_raw).strip().upper()
    if not text or text == "UNKNOWN":
        return None
    m = re.search(r"\bB(\d{2,3})\b", text)
    if m:
        return f"B{m.group(1)}"
    m = re.search(r"V5R(\d{2,3})", text)
    if m:
        return f"B{m.group(1)}"
    if text.isdigit():
        return f"B{text}"
    return None


def _infer_document_type(doc_obj: Any, doc_name: str, full_name: str) -> str:
    """Infer CATIA Automation document interface type from COM metadata or filename extension."""
    # Try COM TypeName / class name first (ignoring generic CDispatch / Document wrappers)
    cls_name = type(doc_obj).__name__
    if cls_name and cls_name not in ("CDispatch", "DispatchBaseClass", "Document", "MagicMock", "Mock", "SimpleNamespace"):
        return cls_name

    for candidate in (full_name, doc_name):
        if not candidate:
            continue
        ext = Path(candidate).suffix.lower()
        if ext in _EXT_TO_DOC_TYPE:
            return _EXT_TO_DOC_TYPE[ext]
    return "Document"


def _collect_catenv_info(release_hint: str = "") -> Dict[str, Any]:
    """Read-only CATEnv discovery wrapper that never raises."""
    try:
        from src.engine.local_config import discover_from_catenv
        from src.parser.docs_parser import detect_release_from_path

        doc_root, install_root = discover_from_catenv(release_hint=release_hint)
        detected_rel = None
        if install_root:
            rel = detect_release_from_path(install_root)
            if rel and rel.lower() != "unknown":
                detected_rel = rel.upper()
        if not detected_rel and doc_root:
            rel = detect_release_from_path(doc_root)
            if rel and rel.lower() != "unknown":
                detected_rel = rel.upper()
        return {
            "doc_root": str(doc_root) if doc_root else None,
            "install_root": str(install_root) if install_root else None,
            "detected_release": detected_rel,
        }
    except Exception as exc:
        logger.debug("Failed to collect CATEnv info: %s", exc)
        return {
            "doc_root": None,
            "install_root": None,
            "detected_release": None,
        }


def _check_docs_db_alignment(session_release_bxx: Optional[str]) -> Dict[str, Any]:
    """Compare live CATIA session release against local catalyst_docs.db metadata."""
    result: Dict[str, Any] = {
        "docs_db_available": False,
        "docs_db_path": None,
        "docs_db_release": None,
        "session_release": session_release_bxx,
        "aligned": None,
        "status": "docs_db_missing",
    }
    try:
        from src.engine.docs_db import resolve_docs_db_path

        docs_path = resolve_docs_db_path()
        if not docs_path or not docs_path.exists():
            return result

        result["docs_db_available"] = True
        result["docs_db_path"] = str(docs_path)

        uri = f"file:{docs_path.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            cur = conn.cursor()
            cur.execute("SELECT value FROM docs_meta WHERE key = 'catia_release'")
            row = cur.fetchone()
            docs_rel_raw = row[0] if row else None
        finally:
            conn.close()

        docs_rel_bxx = _normalize_release_to_bxx(docs_rel_raw)
        result["docs_db_release"] = docs_rel_bxx or (str(docs_rel_raw) if docs_rel_raw else None)

        if not docs_rel_bxx:
            result["status"] = "docs_release_unknown"
        elif not session_release_bxx:
            result["status"] = "session_release_unknown"
        elif docs_rel_bxx == session_release_bxx:
            result["aligned"] = True
            result["status"] = "aligned"
        else:
            result["aligned"] = False
            result["status"] = "mismatch"
    except Exception as exc:
        logger.debug("Failed to check catalyst_docs.db alignment: %s", exc)
        result["status"] = "check_error"
    return result


class CatiaClient:
    """
    Client for interacting with and diagnosing running CATIA V5 COM instances.
    """

    def __init__(self, clsid: Optional[str] = None):
        self.prog_id = clsid if clsid else "CATIA.Application"
        self._application = None
        self._owns_com_init = False
        self.last_error_code: Optional[str] = None
        self.last_error_hint: Optional[str] = None

    @staticmethod
    def is_pywin32_available() -> bool:
        """Checks if win32com is installed and usable on the current system."""
        try:
            import win32com.client  # noqa: F401
            return True
        except ImportError:
            return False

    @staticmethod
    def dynamic_dispatch(obj: Any) -> Any:
        """
        Safely wrap a COM dispatch object via `win32com.client.dynamic.Dispatch(obj._oleobj_)`
        to bypass `gen_py` early-binding base-class downcasts (e.g., CatalogDocument, DesignTable).
        Returns `obj` unchanged when `obj` is None, on non-Windows, or when win32com is unavailable.
        """
        if obj is None:
            return None
        oleobj = getattr(obj, "_oleobj_", None)
        if oleobj is None:
            return obj
        try:
            import win32com.client.dynamic  # type: ignore[import-not-found]
            return win32com.client.dynamic.Dispatch(oleobj)
        except ImportError:
            return obj
        except Exception as exc:
            logger.debug("dynamic_dispatch fallback to original object: %s", exc)
            return obj

    @staticmethod
    def com_scope() -> Any:
        """Return a thread-safe COM initialization context manager."""
        return com_initialized()

    def close(self) -> None:
        """Release cached COM reference and uninitialize COM if initialized by this client."""
        self._application = None
        if self._owns_com_init:
            self._owns_com_init = False
            uninitialize_com()

    def __enter__(self) -> "CatiaClient":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def connect(self) -> Any:
        """
        Attempts to connect to an active CATIA V5 instance via COM ROT (Running Object Table).
        Thread-safely initializes COM before attaching.
        Raises OSError (non-Windows), ImportError (missing pywin32), or the underlying COM error.
        """
        self.last_error_code = None
        self.last_error_hint = None

        if sys.platform != "win32":
            self.last_error_code = "not_supported_platform"
            self.last_error_hint = "CATIA V5 COM Automation is only supported on Windows platforms."
            raise OSError("CATIA V5 Automation is only supported on Windows platforms.")

        if not self.is_pywin32_available():
            self.last_error_code = "pywin32_missing"
            self.last_error_hint = (
                "The 'pywin32' package is required to connect to CATIA V5. "
                "Install it via `pip install pywin32` or `uv pip install pywin32`."
            )
            raise ImportError(self.last_error_hint)

        if not self._owns_com_init and getattr(_THREAD_COM_STATE, "depth", 0) == 0:
            self._owns_com_init = ensure_com_initialized()

        import win32com.client
        try:
            self._application = win32com.client.GetActiveObject(self.prog_id)
            return self._application
        except Exception as exc:
            self._application = None
            code, hint = classify_com_error(exc)
            self.last_error_code = code
            self.last_error_hint = hint
            logger.debug("CATIA COM connect failed [%s]: %s", code, exc)
            raise

    def is_running(self) -> bool:
        """Returns True if an active CATIA V5 instance can be reached."""
        try:
            self.connect()
            return self._application is not None
        except Exception as exc:
            logger.debug("is_running() returned False: %s", exc)
            return False

    def get_session_info(self) -> Dict[str, Any]:
        """
        Read-only structured diagnostic snapshot of the host environment and active CATIA V5 session.
        Never raises uncaught exceptions on non-Windows platforms or when CATIA is not running.
        """
        pywin32_ok = self.is_pywin32_available()
        warnings: List[str] = []

        info: Dict[str, Any] = {
            "platform": sys.platform,
            "os": f"{platform.system()} {platform.release()}".strip(),
            "architecture": platform.architecture()[0],
            "python_version": platform.python_version(),
            "pywin32_available": pywin32_ok,
            "prog_id": self.prog_id,
            "available": False,
            "status": "unavailable",
            "error_code": None,
            "hint": None,
            "application_name": None,
            "caption": None,
            "visible": None,
            "release": None,
            "service_pack": None,
            "open_documents_count": 0,
            "active_document": None,
            "workbench_id": None,
            "selection_count": None,
            "catenv_info": {},
            "docs_db_alignment": {},
            "warnings": warnings,
        }

        if sys.platform != "win32":
            info["error_code"] = "not_supported_platform"
            info["hint"] = "CATIA V5 COM Automation is only supported on Windows platforms."
            info["catenv_info"] = _collect_catenv_info()
            info["docs_db_alignment"] = _check_docs_db_alignment(None)
            return info

        if not pywin32_ok:
            info["error_code"] = "pywin32_missing"
            info["hint"] = "Install pywin32 (`uv pip install pywin32` or `pip install pywin32`) to inspect live CATIA sessions."
            info["catenv_info"] = _collect_catenv_info()
            info["docs_db_alignment"] = _check_docs_db_alignment(None)
            return info

        session_release_bxx: Optional[str] = None
        with com_initialized():
            try:
                app = self.connect()
            except Exception as exc:
                code, hint = classify_com_error(exc)
                info["status"] = "unavailable" if code in ("catia_not_running", "not_supported_platform", "pywin32_missing") else "error"
                info["error_code"] = code
                info["hint"] = hint
                info["catenv_info"] = _collect_catenv_info()
                info["docs_db_alignment"] = _check_docs_db_alignment(None)
                return info

            info["available"] = True
            info["status"] = "connected"

            # Application Name & Caption
            try:
                info["application_name"] = getattr(app, "Name", None)
                info["caption"] = getattr(app, "Caption", None)
            except Exception as exc:
                logger.debug("Failed reading Application Name/Caption: %s", exc)
                warnings.append(f"Failed to read Application Name/Caption: {exc}")

            # SystemConfiguration -> Release & ServicePack
            try:
                sys_conf = getattr(app, "SystemConfiguration", None)
                if sys_conf is not None:
                    rel = getattr(sys_conf, "Release", None)
                    sp = getattr(sys_conf, "ServicePack", None)
                    if rel is not None and str(rel).strip() != "":
                        rel_str = str(rel).strip()
                        info["release"] = rel_str if rel_str.upper().startswith("V5R") else f"V5R{rel_str}"
                        session_release_bxx = _normalize_release_to_bxx(rel_str)
                    if sp is not None and str(sp).strip() != "":
                        sp_str = str(sp).strip()
                        info["service_pack"] = sp_str if sp_str.upper().startswith("SP") else f"SP{sp_str}"
            except Exception as exc:
                logger.debug("Failed reading SystemConfiguration: %s", exc)
                warnings.append(f"Failed to read SystemConfiguration: {exc}")

            # Visibility
            try:
                vis = getattr(app, "Visible", None)
                if vis is not None:
                    info["visible"] = bool(vis)
            except Exception as exc:
                logger.debug("Failed reading Application.Visible: %s", exc)
                warnings.append(f"Failed to read Application.Visible: {exc}")

            # Active Workbench ID
            try:
                get_wb = getattr(app, "GetWorkbenchId", None)
                if callable(get_wb):
                    wb_id = get_wb()
                    if wb_id:
                        info["workbench_id"] = str(wb_id)
            except Exception as exc:
                logger.debug("Failed reading GetWorkbenchId(): %s", exc)
                warnings.append(f"Failed to read GetWorkbenchId(): {exc}")

            # Documents, ActiveDocument & Selection
            try:
                docs = getattr(app, "Documents", None)
                doc_count = int(getattr(docs, "Count", 0) or 0) if docs is not None else 0
                info["open_documents_count"] = doc_count
                if doc_count > 0:
                    active_doc = getattr(app, "ActiveDocument", None)
                    if active_doc is not None:
                        doc_name = str(getattr(active_doc, "Name", "") or "")
                        full_name = str(getattr(active_doc, "FullName", "") or "")
                        doc_type = _infer_document_type(active_doc, doc_name, full_name)
                        info["active_document"] = {
                            "name": doc_name or "Unknown",
                            "type": doc_type,
                            "full_name": full_name,
                        }
                        try:
                            sel = getattr(active_doc, "Selection", None)
                            if sel is not None:
                                info["selection_count"] = int(getattr(sel, "Count", 0) or 0)
                        except Exception as sel_exc:
                            logger.debug("Failed reading ActiveDocument.Selection.Count: %s", sel_exc)
                            warnings.append(f"Failed to read Selection.Count: {sel_exc}")
            except Exception as exc:
                logger.debug("Failed reading Documents/ActiveDocument: %s", exc)
                warnings.append(f"Failed to read Documents/ActiveDocument: {exc}")

        info["catenv_info"] = _collect_catenv_info(release_hint=session_release_bxx or "")
        info["docs_db_alignment"] = _check_docs_db_alignment(session_release_bxx)
        return info

    def get_diagnostic_report(self) -> str:
        """
        Generates a comprehensive Markdown diagnostic report of the host environment
        and the currently active CATIA V5 instance.
        """
        info = self.get_session_info()
        lines: List[str] = []
        lines.append("# CATIA V5 Diagnostic Report\n")
        lines.append("## Host Environment")
        lines.append(f"- **Operating System**: `{info['os']}` ({info['architecture']})")
        lines.append(f"- **Python Version**: `{info['python_version']}`")
        lines.append(f"- **Platform**: `{info['platform']}`")
        lines.append(f"- **pywin32 Available**: `{'Yes' if info['pywin32_available'] else 'No'}`\n")

        lines.append("## CATIA Connection Status")
        if info["error_code"] == "not_supported_platform":
            lines.append("> ❌ **Unavailable**: CATIA V5 Automation COM API requires a Windows environment.\n")
            return "\n".join(lines)

        if info["error_code"] == "pywin32_missing":
            lines.append("> ⚠️ **pywin32 Missing**: Please install pywin32 (`pip install pywin32`).\n")
            return "\n".join(lines)

        if info["available"]:
            lines.append("> ✅ **Connected**: Successfully attached to active CATIA V5 session via Running Object Table (ROT).\n")
            lines.append("## Instance Information")
            if info.get("application_name"):
                lines.append(f"- **Application Name**: `{info['application_name']}`")
            if info.get("caption"):
                lines.append(f"- **Window Caption**: `{info['caption']}`")
            if info.get("release"):
                lines.append(f"- **Release**: `{info['release']}`")
            if info.get("service_pack"):
                lines.append(f"- **Service Pack**: `{info['service_pack']}`")
            if info.get("visible") is not None:
                lines.append(f"- **Visible**: `{'Yes' if info['visible'] else 'No'}`")
            if info.get("workbench_id"):
                lines.append(f"- **Workbench ID**: `{info['workbench_id']}`")
            lines.append(f"- **Open Documents**: `{info.get('open_documents_count', 0)}`")
            active_doc = info.get("active_document")
            if isinstance(active_doc, dict):
                lines.append(f"- **Active Document**: `{active_doc.get('name', 'Unknown')}` (`{active_doc.get('type', 'Document')}`)")
                if active_doc.get("full_name"):
                    lines.append(f"- **Active Document Path**: `{active_doc['full_name']}`")
            if info.get("selection_count") is not None:
                lines.append(f"- **Selection Count**: `{info['selection_count']}`")
        else:
            lines.append(f"> ❌ **Connection Failed** (`{info.get('error_code')}`): {info.get('hint', 'Unable to connect.')}\n")
            lines.append("### Troubleshooting Steps:")
            if info.get("error_code") == "rpc_busy_or_modal_dialog":
                lines.append("1. **Close Modal Dialogs**: Check CATIA V5 for open dialog boxes or popups blocking COM RPC.")
                lines.append("2. **Exit Edit Mode**: Finish active sketch or feature dialog before invoking automation.")
            else:
                lines.append("1. **Verify Process**: Ensure CATIA V5 (`CNEXT.exe`) is running and fully initialized.")
                lines.append("2. **Integrity / Privilege Level**: Ensure CATalyst and CATIA run with matching privilege levels (e.g., both non-admin or both Administrator).")
                lines.append("3. **ROT Registration**: If CATIA was started via automation without UI or under a different session, it may not be in the global ROT.")

        align = info.get("docs_db_alignment") or {}
        if align.get("docs_db_available"):
            lines.append("\n## Local Documentation Alignment")
            lines.append(f"- **Status**: `{align.get('status')}`")
            lines.append(f"- **Docs DB Release**: `{align.get('docs_db_release') or 'Unknown'}`")
            if align.get("session_release"):
                lines.append(f"- **Session Release**: `{align['session_release']}`")

        return "\n".join(lines)


if __name__ == "__main__":
    client = CatiaClient()
    print(client.get_diagnostic_report())
