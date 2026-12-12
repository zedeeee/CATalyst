"""
Offline Anti-Hallucination Static Script Verifier for CATalyst (FEAT-02).
Validates Python (via AST) and VBScript/CATScript (via line/regex analysis) against
the local catalyst.db COM IDL catalog and data/pitfalls.json caveats.
"""

from __future__ import annotations

import ast
import difflib
import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from .db import CatalystDB
from .pitfalls import get_method_pitfall

_POLYMORPHIC_BASES = {"document", "factory"}
_OPAQUE_TYPES = {
    "",
    "void",
    "anyobject",
    "catbasedispatch",
    "catbaseunknown",
    "idispatch",
    "iunknown",
    "catvariant",
    "catsafearrayvariant",
    "catbstr",
    "long",
    "double",
    "short",
    "float",
    "boolean",
    "variant",
    "object",
}

_DOC_LITERAL_MAP = {
    "part": "PartDocument",
    "product": "ProductDocument",
    "drawing": "DrawingDocument",
    "material": "MaterialDocument",
    "catalogdocument": "CatalogDocument",
    "analysis": "AnalysisDocument",
    "process": "ProcessDocument",
    ".catpart": "PartDocument",
    ".catproduct": "ProductDocument",
    ".catdrawing": "DrawingDocument",
    ".catmaterial": "MaterialDocument",
    ".catalog": "CatalogDocument",
    ".catanalysis": "AnalysisDocument",
    ".catprocess": "ProcessDocument",
}

_IMAGE_EXT_RE = re.compile(r"\.(?:jpg|jpeg|png|bmp|gif|ico|tif|tiff)$", re.IGNORECASE)
_VBS_MARKER_RE = re.compile(
    r"(?im)^\s*(?:Sub\s+\w+|Function\s+\w+|Dim\s+\w+|Set\s+\w+\s*=|End\s+(?:Sub|Function|If|With)|On\s+Error\s+Resume\s+Next)\b"
)
_PY_MARKER_RE = re.compile(
    r"(?m)^\s*(?:import\s+\w+|from\s+[\w.]+\s+import\s+|def\s+\w+\s*\(|class\s+\w+|for\s+\w+\s+in\s+)"
)


@dataclass
class _MemberMeta:
    name: str
    kind: str  # "property" | "method"
    return_type: str
    params: List[Dict[str, Any]]
    declared_in: str


class _DBSchemaIndex:
    """Lightweight in-memory projection of catalyst.db for static script verification."""

    def __init__(self, db: CatalystDB) -> None:
        self.interfaces: Dict[str, str] = {}
        self.members: Dict[str, Dict[str, _MemberMeta]] = {}
        self.subtypes_by_base: Dict[str, List[str]] = {}
        self._load(db)

    def _load(self, db: CatalystDB) -> None:
        cur = db.conn.cursor()
        for iface, chain_json in cur.execute("SELECT name, inheritance_chain FROM interfaces").fetchall():
            ilow = iface.lower()
            self.interfaces[ilow] = iface
            self.members.setdefault(ilow, {})
            try:
                chain = json.loads(chain_json) if chain_json else [iface]
            except Exception:
                chain = [iface]
            for anc in chain[1:]:
                anc_low = (anc or "").lower()
                if anc_low in _POLYMORPHIC_BASES:
                    self.subtypes_by_base.setdefault(anc_low, []).append(iface)

        for iface, p_name, p_type, decl in cur.execute(
            "SELECT interface_name, name, type, declared_in FROM properties"
        ).fetchall():
            ilow = iface.lower()
            self.members.setdefault(ilow, {})[p_name.lower()] = _MemberMeta(
                name=p_name,
                kind="property",
                return_type=p_type or "",
                params=[],
                declared_in=decl or iface,
            )

        for iface, m_name, r_type, params_json, decl in cur.execute(
            "SELECT interface_name, name, return_type, params_json, declared_in FROM methods"
        ).fetchall():
            ilow = iface.lower()
            try:
                params = json.loads(params_json) if params_json else []
                if not isinstance(params, list):
                    params = []
            except Exception:
                params = []
            self.members.setdefault(ilow, {})[m_name.lower()] = _MemberMeta(
                name=m_name,
                kind="method",
                return_type=r_type or "",
                params=params,
                declared_in=decl or iface,
            )

    def is_known_interface(self, name: Optional[str]) -> bool:
        if not name:
            return False
        low = name.lower()
        return low in self.interfaces and low not in _OPAQUE_TYPES

    def resolve_member(self, iface_name: str, member_name: str) -> Tuple[Optional[_MemberMeta], Optional[str]]:
        """
        Resolve a member on `iface_name`.
        If `iface_name` is a polymorphic base (Document/Factory), also checks known concrete subtypes
        so runtime-valid calls like `doc.Part` or `doc.Product` are accepted.
        Returns (MemberMeta, effective_owner_iface) or (None, None).
        """
        ilow = iface_name.lower()
        mlow = member_name.lower()
        direct = self.members.get(ilow, {}).get(mlow)
        if direct is not None:
            return direct, self.interfaces.get(ilow, iface_name)

        if ilow in _POLYMORPHIC_BASES:
            for sub in self.subtypes_by_base.get(ilow, []):
                sub_m = self.members.get(sub.lower(), {}).get(mlow)
                if sub_m is not None:
                    return sub_m, sub
        return None, None

    def infer_member_return_type(
        self,
        owner_iface: str,
        member: _MemberMeta,
        first_str_arg: Optional[str] = None,
    ) -> Optional[str]:
        mlow = member.name.lower()
        # Special runtime string-dispatched CATIA factories/workbenches
        if first_str_arg:
            arg_low = first_str_arg.strip().lower()
            if mlow in ("getworkbench", "gettechnologicalobject"):
                if arg_low in self.interfaces:
                    return self.interfaces[arg_low]
            if mlow == "add" and owner_iface.lower() == "documents":
                mapped = _DOC_LITERAL_MAP.get(arg_low)
                if mapped and mapped.lower() in self.interfaces:
                    return self.interfaces[mapped.lower()]
            if mlow in ("open", "read") and owner_iface.lower() == "documents":
                for ext, mapped in _DOC_LITERAL_MAP.items():
                    if ext.startswith(".") and arg_low.endswith(ext) and mapped.lower() in self.interfaces:
                        return self.interfaces[mapped.lower()]

        ret = (member.return_type or "").strip()
        ret_low = ret.lower()
        # Property name refinement for Factory/Document properties (e.g. Part.ShapeFactory -> ShapeFactory)
        if member.kind == "property" and ret_low in _POLYMORPHIC_BASES and mlow in self.interfaces:
            return self.interfaces[mlow]
        if ret_low in self.interfaces and ret_low not in _OPAQUE_TYPES:
            return self.interfaces[ret_low]
        return None

    def suggest_members(self, iface_name: str, bad_member: str) -> str:
        ilow = iface_name.lower()
        candidates = [m.name for m in self.members.get(ilow, {}).values()]
        if ilow in _POLYMORPHIC_BASES:
            for sub in self.subtypes_by_base.get(ilow, []):
                candidates.extend(m.name for m in self.members.get(sub.lower(), {}).values())
        unique_cands = sorted(set(candidates))
        matches = difflib.get_close_matches(bad_member, unique_cands, n=3, cutoff=0.55)
        if matches:
            return f"Did you mean: {', '.join(matches)}? Check get_catia_interface('{iface_name}')."
        return f"Verify valid members using get_catia_interface('{iface_name}')."


def _compute_arg_bounds(params: List[Dict[str, Any]], language: str) -> Tuple[int, int]:
    """Compute (min_args, max_args) for a COM method in Python (pywin32) or VBScript."""
    total = len(params)
    if total == 0:
        return 0, 0

    in_count = 0
    optional_in_count = 0
    optional_total = 0

    for p in params:
        p_name = (p.get("name") or "").strip()
        p_dir = (p.get("direction") or "").strip().lower()
        p_desc = (p.get("description") or "").lower()
        is_optional = "optional" in p_desc

        is_inout = (p_dir == "inout") or (
            not p_dir and p_name.startswith("io") and len(p_name) > 2 and p_name[2].isupper()
        )
        is_out = (p_dir == "out") or (
            not p_dir and p_name.startswith("o") and len(p_name) > 1 and p_name[1].isupper()
        )

        if is_optional:
            optional_total += 1
        if is_inout or not is_out:
            in_count += 1
            if is_optional:
                optional_in_count += 1

    if language == "python":
        min_args = max(0, in_count - optional_in_count)
        max_args = total
    else:
        min_args = max(0, total - optional_total)
        max_args = total
    return min_args, max_args


def _detect_language(code: str, language: str) -> str:
    lang = (language or "auto").strip().lower()
    if lang in ("python", "py"):
        return "python"
    if lang in ("vbscript", "vbs", "catscript", "vba", "vb"):
        return "vbscript"

    vbs_hits = len(_VBS_MARKER_RE.findall(code))
    py_hits = len(_PY_MARKER_RE.findall(code))
    if vbs_hits > 0 and py_hits == 0:
        return "vbscript"
    try:
        ast.parse(code)
        return "python"
    except SyntaxError:
        if vbs_hits > 0:
            return "vbscript"
        return "python"


def _make_issue(line: int, severity: str, code: str, message: str, suggestion: str) -> Dict[str, Any]:
    return {
        "line": int(line),
        "severity": severity,
        "code": code,
        "message": message,
        "suggestion": suggestion,
    }


def _check_puticon_literal(
    line: int,
    first_str_arg: Optional[str],
    issues: List[Dict[str, Any]],
) -> bool:
    """Validate PutIcon string literal against folder-with-trailing-backslash contract."""
    if first_str_arg is None:
        return False
    val = first_str_arg.strip()
    if not val:
        return False
    bad_ext = bool(_IMAGE_EXT_RE.search(val))
    missing_sep = not (val.endswith("\\") or val.endswith("/"))
    if bad_ext or missing_sep:
        pf = get_method_pitfall("Material", "PutIcon") or {}
        reason = (
            f"PutIcon argument '{val}' contains an image file extension; CATIA internally appends '<Material.Name>.jpg'."
            if bad_ext
            else f"PutIcon argument '{val}' is missing a trailing backslash ('\\\\')."
        )
        issues.append(
            _make_issue(
                line=line,
                severity="error",
                code="PITFALL_VIOLATION",
                message=f"Material.PutIcon contract violation: {reason}",
                suggestion=pf.get(
                    "safe_pattern",
                    r"oMaterial.PutIcon(r'C:\path\to\icons\')  # Pass folder path ending with backslash",
                ),
            )
        )
        return True
    return False


def _check_pitfall_for_call(
    line: int,
    iface_name: str,
    member: _MemberMeta,
    first_str_arg: Optional[str],
    issues: List[Dict[str, Any]],
) -> None:
    if member.name.lower() == "puticon":
        if _check_puticon_literal(line, first_str_arg, issues):
            return

    pf = get_method_pitfall(iface_name, member.name)
    if not pf and member.declared_in and member.declared_in.lower() != iface_name.lower():
        pf = get_method_pitfall(member.declared_in, member.name)
    if not pf:
        return

    issues.append(
        _make_issue(
            line=line,
            severity="warning",
            code="PITFALL_WARNING",
            message=f"{iface_name}.{member.name} pitfall ({pf.get('severity', 'HIGH')}): {pf.get('summary', '')}",
            suggestion=pf.get("safe_pattern", f"Review pitfall for {iface_name}.{member.name}."),
        )
    )


class _PythonScriptAnalyzer:
    def __init__(self, code: str, schema: _DBSchemaIndex) -> None:
        self.code = code
        self.schema = schema
        self.issues: List[Dict[str, Any]] = []
        self.checked_calls = 0
        self.var_types: Dict[str, str] = {}
        self.uses_products = False
        self.uses_apply_work_mode = False
        self.uses_dynamic_dispatch = False
        self.needs_dynamic_dispatch_line: Optional[int] = None
        self.needs_dynamic_dispatch_type: Optional[str] = None
        self.first_products_line: Optional[int] = None
        self._checked_nodes: Set[int] = set()

    def run(self) -> None:
        try:
            tree = ast.parse(self.code)
        except SyntaxError as exc:
            self.issues.append(
                _make_issue(
                    line=exc.lineno or 1,
                    severity="error",
                    code="SYNTAX_ERROR",
                    message=f"Python syntax error: {exc.msg}",
                    suggestion="Fix Python syntax before verifying CATIA COM calls.",
                )
            )
            return

        # Pre-scan for dynamic.Dispatch and ApplyWorkMode usage anywhere in script
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                if node.attr == "ApplyWorkMode":
                    self.uses_apply_work_mode = True
                elif node.attr == "Dispatch" and isinstance(node.value, ast.Attribute) and node.value.attr == "dynamic":
                    self.uses_dynamic_dispatch = True
                elif node.attr == "Dispatch" and isinstance(node.value, ast.Name) and node.value.id == "dynamic":
                    self.uses_dynamic_dispatch = True
                elif node.attr in ("Products", "ReferenceProduct"):
                    self.uses_products = True
                    if self.first_products_line is None:
                        self.first_products_line = node.lineno
                elif node.attr in ("DesignTables", "CreateCatalogFromcsv"):
                    if self.needs_dynamic_dispatch_line is None:
                        self.needs_dynamic_dispatch_line = node.lineno
                        self.needs_dynamic_dispatch_type = (
                            "CatalogDocument" if node.attr == "CreateCatalogFromcsv" else "DesignTable"
                        )
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value in ("CatalogDocument", "DesignTable") and self.needs_dynamic_dispatch_line is None:
                    self.needs_dynamic_dispatch_line = node.lineno
                    self.needs_dynamic_dispatch_type = node.value

        self._visit_block(tree.body)

        # Whole-script anti-pattern checks
        if self.uses_products and not self.uses_apply_work_mode:
            self.issues.append(
                _make_issue(
                    line=self.first_products_line or 1,
                    severity="warning",
                    code="MISSING_APPLY_WORK_MODE",
                    message="Assembly Products traversal/operation detected without ApplyWorkMode(DESIGN_MODE).",
                    suggestion="Call root_product.ApplyWorkMode(2) (DESIGN_MODE) before accessing sub-product geometry or parts in visualization/CGR mode.",
                )
            )
        if self.needs_dynamic_dispatch_line is not None and not self.uses_dynamic_dispatch:
            self.issues.append(
                _make_issue(
                    line=self.needs_dynamic_dispatch_line,
                    severity="warning",
                    code="DYNAMIC_DISPATCH_RECOMMENDED",
                    message=f"{self.needs_dynamic_dispatch_type} usage detected without win32com.client.dynamic.Dispatch.",
                    suggestion="Wrap the object with win32com.client.dynamic.Dispatch(obj) to avoid gen_py early-binding base-class casting errors.",
                )
            )

    def _mark_dynamic_if_needed(self, iface: Optional[str], line: int) -> None:
        if iface and iface.lower() in ("catalogdocument", "designtable"):
            if self.needs_dynamic_dispatch_line is None:
                self.needs_dynamic_dispatch_line = line
                self.needs_dynamic_dispatch_type = iface

    def _visit_block(self, stmts: List[ast.stmt]) -> None:
        for stmt in stmts:
            self._visit_stmt(stmt)

    def _visit_stmt(self, stmt: ast.stmt) -> None:
        if isinstance(stmt, ast.Assign):
            inferred = self._eval_expr(stmt.value)
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name):
                    if inferred:
                        self.var_types[tgt.id] = inferred
                        self._mark_dynamic_if_needed(inferred, stmt.lineno)
                    else:
                        self.var_types.pop(tgt.id, None)
        elif isinstance(stmt, ast.AnnAssign):
            ann_type = self._extract_annotation_type(stmt.annotation)
            inferred = self._eval_expr(stmt.value) if stmt.value is not None else None
            chosen = ann_type or inferred
            if isinstance(stmt.target, ast.Name) and chosen:
                self.var_types[stmt.target.id] = chosen
                self._mark_dynamic_if_needed(chosen, stmt.lineno)
        elif isinstance(stmt, ast.Expr):
            self._eval_expr(stmt.value)
        elif isinstance(stmt, ast.For):
            iter_type = self._eval_expr(stmt.iter)
            if iter_type and isinstance(stmt.target, ast.Name):
                item_meta, owner = self.schema.resolve_member(iter_type, "Item")
                if item_meta and owner:
                    elem_type = self.schema.infer_member_return_type(owner, item_meta)
                    if elem_type:
                        self.var_types[stmt.target.id] = elem_type
                        self._mark_dynamic_if_needed(elem_type, stmt.lineno)
            self._visit_block(stmt.body)
            self._visit_block(stmt.orelse)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            saved = dict(self.var_types)
            for arg in stmt.args.args:
                ann = self._extract_annotation_type(arg.annotation)
                if ann:
                    self.var_types[arg.arg] = ann
                    self._mark_dynamic_if_needed(ann, stmt.lineno)
            self._visit_block(stmt.body)
            self.var_types = saved
        elif isinstance(stmt, ast.If):
            self._eval_expr(stmt.test)
            self._visit_block(stmt.body)
            self._visit_block(stmt.orelse)
        elif isinstance(stmt, ast.While):
            self._eval_expr(stmt.test)
            self._visit_block(stmt.body)
            self._visit_block(stmt.orelse)
        elif isinstance(stmt, ast.With):
            for item in stmt.items:
                t = self._eval_expr(item.context_expr)
                if t and isinstance(item.optional_vars, ast.Name):
                    self.var_types[item.optional_vars.id] = t
            self._visit_block(stmt.body)
        elif isinstance(stmt, ast.Try):
            self._visit_block(stmt.body)
            for h in stmt.handlers:
                self._visit_block(h.body)
            self._visit_block(stmt.orelse)
            self._visit_block(stmt.finalbody)
        elif isinstance(stmt, ast.Return) and stmt.value is not None:
            self._eval_expr(stmt.value)

    def _extract_annotation_type(self, ann: Optional[ast.expr]) -> Optional[str]:
        if isinstance(ann, ast.Name) and self.schema.is_known_interface(ann.id):
            return self.schema.interfaces[ann.id.lower()]
        if isinstance(ann, ast.Constant) and isinstance(ann.value, str) and self.schema.is_known_interface(ann.value):
            return self.schema.interfaces[ann.value.lower()]
        return None

    @staticmethod
    def _first_str_literal(call: ast.Call) -> Optional[str]:
        if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
            return call.args[0].value
        return None

    @staticmethod
    def _is_zero_literal(node: ast.expr) -> bool:
        return isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool) and node.value == 0

    def _eval_expr(self, expr: ast.expr) -> Optional[str]:
        if isinstance(expr, ast.Name):
            if expr.id in self.var_types:
                return self.var_types[expr.id]
            if expr.id == "CATIA" and "application" in self.schema.interfaces:
                return self.schema.interfaces["application"]
            return None

        if isinstance(expr, ast.Call):
            return self._eval_call(expr)

        if isinstance(expr, ast.Attribute):
            return self._eval_attr(expr, is_call_target=False)

        # Recurse into sub-expressions so nested calls are still checked
        for child in ast.iter_child_nodes(expr):
            if isinstance(child, ast.expr):
                self._eval_expr(child)
        return None

    def _eval_call(self, call: ast.Call) -> Optional[str]:
        # Evaluate argument expressions first
        arg_types = [self._eval_expr(a) for a in call.args]
        for kw in call.keywords:
            self._eval_expr(kw.value)

        first_str = self._first_str_literal(call)
        func = call.func

        # Detect COM entry points: Dispatch("CATIA.Application"), GetActiveObject("CATIA.Application"), dynamic.Dispatch(x)
        if isinstance(func, ast.Attribute):
            fname_low = func.attr.lower()
            if fname_low in ("dispatch", "getactiveobject", "gencache"):
                if first_str and "catia.application" in first_str.lower():
                    return self.schema.interfaces.get("application", "Application")
                if arg_types and arg_types[0]:
                    return arg_types[0]
                return None

            # Check Item(0) 1-based indexing anti-pattern on any call
            if fname_low == "item" and call.args and self._is_zero_literal(call.args[0]):
                self.issues.append(
                    _make_issue(
                        line=call.lineno,
                        severity="warning",
                        code="ONE_BASED_INDEX",
                        message="CATIA COM collections are 1-based; Item(0) will raise an index out-of-bounds error.",
                        suggestion="Use Item(1) for the first element or iterate with range(1, collection.Count + 1).",
                    )
                )

            # Check PutIcon literal pitfall even when receiver type is unknown
            recv_type = self._eval_expr(func.value)
            if not recv_type:
                if fname_low == "puticon":
                    _check_puticon_literal(call.lineno, first_str, self.issues)
                return None

            return self._check_member_access(
                line=call.lineno,
                node_id=id(call),
                recv_type=recv_type,
                member_name=func.attr,
                is_call=True,
                call_node=call,
                first_str=first_str,
            )

        if isinstance(func, ast.Name):
            if func.id.lower() in ("dispatch", "getactiveobject"):
                if first_str and "catia.application" in first_str.lower():
                    return self.schema.interfaces.get("application", "Application")
                if arg_types and arg_types[0]:
                    return arg_types[0]
            elif func.id == "CatiaClient":
                return "__catia_client__"
        return None

    def _eval_attr(self, attr: ast.Attribute, is_call_target: bool) -> Optional[str]:
        recv_type = self._eval_expr(attr.value)
        if recv_type == "__catia_client__" and attr.attr in ("app", "application", "catia"):
            return self.schema.interfaces.get("application", "Application")
        if not recv_type:
            return None
        return self._check_member_access(
            line=attr.lineno,
            node_id=id(attr),
            recv_type=recv_type,
            member_name=attr.attr,
            is_call=is_call_target,
            call_node=None,
            first_str=None,
        )

    def _check_member_access(
        self,
        line: int,
        node_id: int,
        recv_type: str,
        member_name: str,
        is_call: bool,
        call_node: Optional[ast.Call],
        first_str: Optional[str],
    ) -> Optional[str]:
        if not self.schema.is_known_interface(recv_type):
            return None
        # Ignore Python dunder / standard COM wrapper helpers
        if member_name.startswith("__") and member_name.endswith("__"):
            return None
        if member_name in ("_oleobj_", "_prop_map_get_", "_prop_map_put_", "CLSID"):
            return None

        if node_id not in self._checked_nodes:
            self._checked_nodes.add(node_id)
            self.checked_calls += 1

        meta, owner = self.schema.resolve_member(recv_type, member_name)
        if meta is None or owner is None:
            self.issues.append(
                _make_issue(
                    line=line,
                    severity="error",
                    code="UNKNOWN_MEMBER",
                    message=f"'{member_name}' is not a valid member of CATIA interface '{recv_type}'.",
                    suggestion=self.schema.suggest_members(recv_type, member_name),
                )
            )
            return None

        if is_call and call_node is not None and meta.kind == "method":
            has_starred = any(isinstance(a, ast.Starred) for a in call_node.args) or any(
                kw.arg is None for kw in call_node.keywords
            )
            if not has_starred:
                arg_count = len(call_node.args) + len(call_node.keywords)
                min_args, max_args = _compute_arg_bounds(meta.params, "python")
                if arg_count < min_args or arg_count > max_args:
                    sig_params = ", ".join(f"{p.get('name', '')}: {p.get('type', '')}" for p in meta.params)
                    self.issues.append(
                        _make_issue(
                            line=line,
                            severity="error",
                            code="ARG_COUNT_MISMATCH",
                            message=(
                                f"{owner}.{meta.name} expects {min_args}"
                                + (f"..{max_args}" if max_args != min_args else "")
                                + f" argument(s) in Python, got {arg_count}."
                            ),
                            suggestion=f"IDL signature: {owner}.{meta.name}({sig_params})",
                        )
                    )
            _check_pitfall_for_call(line, owner, meta, first_str, self.issues)
        elif not is_call:
            _check_pitfall_for_call(line, owner, meta, None, self.issues)

        ret_type = self.schema.infer_member_return_type(owner, meta, first_str_arg=first_str)
        self._mark_dynamic_if_needed(ret_type, line)
        if owner.lower() == "productdocument":
            self.uses_products = True
            if self.first_products_line is None:
                self.first_products_line = line
        return ret_type


# --- VBScript / CATScript line-level analyzer ---

_VBS_DIM_RE = re.compile(r"\bDim\s+([A-Za-z_][A-Za-z0-9_]*)\s+As\s+([A-Za-z_][A-Za-z0-9_]*)\b", re.IGNORECASE)
_VBS_ASSIGN_RE = re.compile(r"^\s*(?:Set\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$", re.IGNORECASE)
_VBS_CALL_PREFIX_RE = re.compile(r"^\s*Call\s+", re.IGNORECASE)
_VBS_WITH_RE = re.compile(r"^\s*With\s+(.+?)\s*$", re.IGNORECASE)
_VBS_END_WITH_RE = re.compile(r"^\s*End\s+With\b", re.IGNORECASE)
_VBS_CHAIN_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*(?:\s*\([^()]*\))?(?:\s*\.\s*[A-Za-z_][A-Za-z0-9_]*(?:\s*\([^()]*\))?)+)"
)
_VBS_SEG_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?:\s*\(([^()]*)\))?")
_VBS_LEADING_DOT_RE = re.compile(r"(?<![A-Za-z0-9_)\]])\.(?=[A-Za-z_])")


def _strip_vbs_comment(line: str) -> str:
    in_quotes = False
    for i, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "'" and not in_quotes:
            return line[:i]
    return line


def _split_vbs_args(args_str: str) -> List[str]:
    text = (args_str or "").strip()
    if not text:
        return []
    parts: List[str] = []
    curr: List[str] = []
    depth = 0
    in_quotes = False
    for ch in text:
        if ch == '"':
            in_quotes = not in_quotes
            curr.append(ch)
        elif not in_quotes and ch == "(":
            depth += 1
            curr.append(ch)
        elif not in_quotes and ch == ")":
            depth = max(0, depth - 1)
            curr.append(ch)
        elif not in_quotes and depth == 0 and ch == ",":
            parts.append("".join(curr).strip())
            curr = []
        else:
            curr.append(ch)
    parts.append("".join(curr).strip())
    return parts


def _extract_vbs_str_literal(arg: str) -> Optional[str]:
    s = (arg or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"' and '"' not in s[1:-1]:
        return s[1:-1]
    return None


class _VBScriptAnalyzer:
    def __init__(self, code: str, schema: _DBSchemaIndex) -> None:
        self.code = code
        self.schema = schema
        self.issues: List[Dict[str, Any]] = []
        self.checked_calls = 0
        self.var_types: Dict[str, str] = {}
        if "application" in schema.interfaces:
            self.var_types["catia"] = schema.interfaces["application"]
        self.uses_products = False
        self.uses_apply_work_mode = False
        self.first_products_line: Optional[int] = None

    def run(self) -> None:
        with_stack: List[Optional[str]] = []
        for lineno, raw_line in enumerate(self.code.splitlines(), 1):
            line = _strip_vbs_comment(raw_line).strip()
            if not line:
                continue

            if re.search(r"\bApplyWorkMode\b", line, re.IGNORECASE):
                self.uses_apply_work_mode = True
            if re.search(r"\.(?:Products|ReferenceProduct)\b", line, re.IGNORECASE):
                self.uses_products = True
                if self.first_products_line is None:
                    self.first_products_line = lineno

            if _VBS_END_WITH_RE.match(line):
                if with_stack:
                    with_stack.pop()
                continue

            m_with = _VBS_WITH_RE.match(line)
            if m_with:
                expr = m_with.group(1).strip()
                t = self._eval_chain_text(lineno, expr)
                with_stack.append(t)
                continue

            if with_stack and with_stack[-1]:
                placeholder = "__catalyst_with__"
                self.var_types[placeholder] = with_stack[-1]
                line = _VBS_LEADING_DOT_RE.sub(f"{placeholder}.", line)

            # Dim x As Type
            for m_dim in _VBS_DIM_RE.finditer(line):
                vname, tname = m_dim.group(1), m_dim.group(2)
                if self.schema.is_known_interface(tname):
                    self.var_types[vname.lower()] = self.schema.interfaces[tname.lower()]
                continue

            # Assignment: Set x = expr / x = expr
            m_assign = _VBS_ASSIGN_RE.match(line)
            if m_assign and not re.match(r"^\s*(?:If|ElseIf|For|While|Dim)\b", line, re.IGNORECASE):
                lhs = m_assign.group(1).strip()
                rhs = m_assign.group(2).strip()
                if re.search(r'CreateObject\s*\(\s*"CATIA\.Application"\s*\)', rhs, re.IGNORECASE):
                    self.var_types[lhs.lower()] = self.schema.interfaces.get("application", "Application")
                    continue
                rhs_type = self._eval_chain_text(lineno, rhs)
                if rhs_type:
                    self.var_types[lhs.lower()] = rhs_type
                continue

            # Standalone statement / Call
            clean_stmt = _VBS_CALL_PREFIX_RE.sub("", line)
            self._eval_chain_text(lineno, clean_stmt)

        if self.uses_products and not self.uses_apply_work_mode:
            self.issues.append(
                _make_issue(
                    line=self.first_products_line or 1,
                    severity="warning",
                    code="MISSING_APPLY_WORK_MODE",
                    message="Assembly Products traversal/operation detected without ApplyWorkMode(DESIGN_MODE).",
                    suggestion="Call rootProduct.ApplyWorkMode DESIGN_MODE before accessing sub-product geometry or parts.",
                )
            )

    def _eval_chain_text(self, lineno: int, text: str) -> Optional[str]:
        # Standalone variable reference
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", text):
            return self.var_types.get(text.lower())

        last_type: Optional[str] = None
        for m_chain in _VBS_CHAIN_RE.finditer(text):
            chain_str = m_chain.group(1)
            segs = _VBS_SEG_RE.findall(chain_str)
            if len(segs) < 2:
                continue

            root_name, _ = segs[0]
            curr_type = self.var_types.get(root_name.lower())

            for idx in range(1, len(segs)):
                mbr_name, args_raw = segs[idx]
                has_parens = f"{mbr_name}(" in chain_str or f"{mbr_name} (" in chain_str
                args_list = _split_vbs_args(args_raw) if has_parens else []
                first_str = _extract_vbs_str_literal(args_list[0]) if args_list else None

                # Item(0) check regardless of receiver type
                if mbr_name.lower() == "item" and args_list and args_list[0].strip() == "0":
                    self.issues.append(
                        _make_issue(
                            line=lineno,
                            severity="warning",
                            code="ONE_BASED_INDEX",
                            message="CATIA COM collections are 1-based; Item(0) will raise an index out-of-bounds error.",
                            suggestion="Use Item(1) for the first element or loop For i = 1 To collection.Count.",
                        )
                    )

                if not curr_type or not self.schema.is_known_interface(curr_type):
                    if mbr_name.lower() == "puticon":
                        _check_puticon_literal(lineno, first_str, self.issues)
                    curr_type = None
                    continue

                self.checked_calls += 1
                meta, owner = self.schema.resolve_member(curr_type, mbr_name)
                if meta is None or owner is None:
                    self.issues.append(
                        _make_issue(
                            line=lineno,
                            severity="error",
                            code="UNKNOWN_MEMBER",
                            message=f"'{mbr_name}' is not a valid member of CATIA interface '{curr_type}'.",
                            suggestion=self.schema.suggest_members(curr_type, mbr_name),
                        )
                    )
                    curr_type = None
                    continue

                if meta.kind == "method" and has_parens:
                    min_args, max_args = _compute_arg_bounds(meta.params, "vbscript")
                    if len(args_list) < min_args or len(args_list) > max_args:
                        sig_params = ", ".join(f"{p.get('name', '')}: {p.get('type', '')}" for p in meta.params)
                        self.issues.append(
                            _make_issue(
                                line=lineno,
                                severity="error",
                                code="ARG_COUNT_MISMATCH",
                                message=(
                                    f"{owner}.{meta.name} expects {min_args}"
                                    + (f"..{max_args}" if max_args != min_args else "")
                                    + f" argument(s), got {len(args_list)}."
                                ),
                                suggestion=f"IDL signature: {owner}.{meta.name}({sig_params})",
                            )
                        )

                _check_pitfall_for_call(lineno, owner, meta, first_str, self.issues)
                curr_type = self.schema.infer_member_return_type(owner, meta, first_str_arg=first_str)
            last_type = curr_type
        return last_type


def verify_catia_script(
    code: str,
    db: CatalystDB,
    language: str = "auto",
) -> Dict[str, Any]:
    """
    Statically verify a Python or VBScript/CATScript CATIA V5 automation script offline
    against catalyst.db (IDL members & argument counts) and data/pitfalls.json.
    """
    src = code or ""
    detected_lang = _detect_language(src, language)
    schema = _DBSchemaIndex(db)

    if detected_lang == "python":
        analyzer: Any = _PythonScriptAnalyzer(src, schema)
    else:
        analyzer = _VBScriptAnalyzer(src, schema)

    analyzer.run()

    errors = [iss for iss in analyzer.issues if iss["severity"] == "error"]
    warnings = [iss for iss in analyzer.issues if iss["severity"] == "warning"]
    valid = len(errors) == 0

    if valid and not warnings:
        summary = f"PASS ({detected_lang}): {analyzer.checked_calls} COM member access(es) verified, 0 errors, 0 warnings."
    elif valid:
        summary = (
            f"PASS WITH WARNINGS ({detected_lang}): {analyzer.checked_calls} COM member access(es) verified, "
            f"0 errors, {len(warnings)} warning(s)."
        )
    else:
        summary = (
            f"FAILED ({detected_lang}): {analyzer.checked_calls} COM member access(es) verified, "
            f"{len(errors)} error(s), {len(warnings)} warning(s)."
        )

    return {
        "valid": valid,
        "language": detected_lang,
        "errors": errors,
        "warnings": warnings,
        "checked_calls": analyzer.checked_calls,
        "summary": summary,
    }
