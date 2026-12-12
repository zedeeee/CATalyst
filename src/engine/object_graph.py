"""
COM Object Model Directed Graph & Shortest-Path Navigator for CATalyst.
Derives directed navigation edges from CATIA V5 IDL property/method return types
and concrete Factory/Document subtype casts to help Agents traverse from root objects
(e.g. Application / PartDocument / MaterialDocument) to target interfaces.
"""

from __future__ import annotations

import heapq
import json
import sqlite3
from typing import Any, Dict, List, Optional, Set, Tuple

# Base interfaces whose subtype cast is too generic/fan-out heavy for BFS downcasting
_NON_DOWNCAST_BASES = {
    "anyobject",
    "catbasedispatch",
    "catbaseunknown",
    "idispatch",
    "iunknown",
    "collection",
    "reference",
    "references",
}

# Specialized polymorphic base types returned by factory/document APIs
_POLYMORPHIC_CAST_BASES = {"document", "factory"}

# Generic AnyObject back-jump or lookup members suppressed during forward navigation
_DEMOTED_NAV_MEMBERS = {"application", "parent", "getitem"}


class ObjectGraph:
    """In-memory weighted directed graph over CATIA V5 COM interfaces."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.canonical_ifaces: Dict[str, str] = {}
        self.edges: Dict[str, List[Tuple[str, str, str, float, str]]] = {}
        self.polymorphic_bases_of: Dict[str, Set[str]] = {}
        self._build_from_db(conn)

    def _build_from_db(self, conn: sqlite3.Connection) -> None:
        cur = conn.cursor()

        # Load canonical interface names and inheritance chains
        subtypes_by_base: Dict[str, List[str]] = {}
        for row in cur.execute("SELECT name, inheritance_chain FROM interfaces"):
            iface = row[0]
            iface_low = iface.lower()
            self.canonical_ifaces[iface_low] = iface
            chain = json.loads(row[1]) if row[1] else [iface]
            # Direct/nearest base classes (skip self at index 0)
            for anc in chain[1:]:
                anc_low = anc.lower()
                if anc_low in _POLYMORPHIC_CAST_BASES:
                    subtypes_by_base.setdefault(anc_low, []).append(iface)
                    self.polymorphic_bases_of.setdefault(iface_low, set()).add(anc_low)

        seen_edges: Set[Tuple[str, str, str, str]] = set()

        def _add_edge(src: str, mbr: str, kind: str, tgt: str, weight: float, decl: str) -> None:
            key = (src.lower(), mbr.lower(), kind, tgt.lower())
            if key in seen_edges:
                return
            seen_edges.add(key)
            self.edges.setdefault(src.lower(), []).append((mbr, kind, tgt, weight, decl))

        def _add_runtime_polymorphic_edges() -> None:
            """Add CATIA V5 runtime polymorphic forwarding edges when both endpoints exist in DB."""
            # 1. Document.GetWorkbench("SPAWorkbench") -> SPAWorkbench
            spa_canon = self.canonical_ifaces.get("spaworkbench")
            if spa_canon:
                for doc_key in ("document", "partdocument", "productdocument"):
                    doc_canon = self.canonical_ifaces.get(doc_key)
                    if doc_canon:
                        _add_edge(doc_canon, 'GetWorkbench("SPAWorkbench")', "method", spa_canon, 1.2, doc_canon)

            # 2. Product.GetTechnologicalObject("Inertia") -> Inertia
            prod_canon = self.canonical_ifaces.get("product")
            inertia_canon = self.canonical_ifaces.get("inertia")
            if prod_canon and inertia_canon:
                _add_edge(prod_canon, 'GetTechnologicalObject("Inertia")', "method", inertia_canon, 1.2, prod_canon)

            # 3. Selection.Item(i).Value -> common CATIA features/objects (higher weight so direct paths stay preferred)
            sel_canon = self.canonical_ifaces.get("selection")
            if sel_canon:
                for tgt_key in (
                    "selectedelement",
                    "anyobject",
                    "pad",
                    "pocket",
                    "product",
                    "part",
                    "body",
                    "hybridbody",
                    "hybridshape",
                    "sketch",
                    "drawingview",
                    "material",
                ):
                    tgt_canon = self.canonical_ifaces.get(tgt_key)
                    if tgt_canon and tgt_canon.lower() != sel_canon.lower():
                        _add_edge(sel_canon, "Item(1).Value", "polymorphic_value", tgt_canon, 8.0, sel_canon)

            # 4. Parameters -> RealParam / Length / Formula / StrParam / IntParam / BoolParam
            params_canon = self.canonical_ifaces.get("parameters")
            if params_canon:
                param_targets = [
                    ("realparam", "Item(1)", 1.5),
                    ("length", "Item(1)", 1.5),
                    ("formula", "Item(1)", 1.8),
                    ("strparam", "Item(1)", 1.5),
                    ("intparam", "Item(1)", 1.5),
                    ("boolparam", "Item(1)", 1.5),
                ]
                for tgt_key, via_expr, wt in param_targets:
                    tgt_canon = self.canonical_ifaces.get(tgt_key)
                    if tgt_canon:
                        _add_edge(params_canon, via_expr, "method", tgt_canon, wt, params_canon)

        # Prefer pre-computed object_edges table when present
        has_edges_table = (
            cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='object_edges'").fetchone()
            is not None
        )

        if has_edges_table:
            for row in cur.execute(
                "SELECT source_interface, member_name, member_kind, target_interface, weight, declared_in FROM object_edges"
            ):
                src, mbr, kind, tgt, weight, decl = row
                _add_edge(src, mbr, kind, tgt, float(weight), decl or src)
            _add_runtime_polymorphic_edges()
            return

        # 1. Property edges
        for src, p_name, p_type, decl in cur.execute(
            "SELECT interface_name, name, type, declared_in FROM properties"
        ):
            src_canon = self.canonical_ifaces.get(src.lower(), src)
            decl_canon = decl or src_canon
            # Special CATIA IDL case: Part.ShapeFactory / Part.HybridShapeFactory return 'Factory'
            # in IDL, while concrete interface matches property name.
            refined_tgt = self.canonical_ifaces.get(p_name.lower())
            base_tgt = self.canonical_ifaces.get((p_type or "").lower())

            if refined_tgt and base_tgt and base_tgt.lower() in _POLYMORPHIC_CAST_BASES:
                target = refined_tgt
            elif base_tgt:
                target = base_tgt
            else:
                continue

            if target.lower() == src_canon.lower():
                continue
            # Prevent concrete Document/Factory subtypes from degenerating back to their polymorphic base
            if target.lower() in self.polymorphic_bases_of.get(src_canon.lower(), set()):
                continue

            is_inherited = decl_canon.lower() != src_canon.lower()
            base_cost = 1.0 if not is_inherited else 2.5
            if p_name.lower() in _DEMOTED_NAV_MEMBERS:
                base_cost = 25.0
            _add_edge(src_canon, p_name, "property", target, base_cost, decl_canon)

        # 2. Method return-type edges and [out]/[inout] parameter object return edges
        meth_cols = {r[1] for r in cur.execute("PRAGMA table_info(methods)").fetchall()}
        has_params_json = "params_json" in meth_cols
        meth_sql = (
            "SELECT interface_name, name, return_type, params_json, declared_in FROM methods"
            if has_params_json
            else "SELECT interface_name, name, return_type, '[]', declared_in FROM methods"
        )
        for src, m_name, r_type, params_json, decl in cur.execute(meth_sql):
            src_canon = self.canonical_ifaces.get(src.lower(), src)
            decl_canon = decl or src_canon
            is_inherited = decl_canon.lower() != src_canon.lower()
            m_low = m_name.lower()
            if m_low in _DEMOTED_NAV_MEMBERS:
                cost = 25.0
            elif m_low == "item":
                cost = 1.0 if not is_inherited else 2.0
            elif m_low.startswith(("add", "create", "open", "get")):
                cost = 1.3 if not is_inherited else 2.5
            else:
                cost = 1.8 if not is_inherited else 3.0

            target = self.canonical_ifaces.get((r_type or "").lower())
            if target and target.lower() != src_canon.lower():
                # Prevent concrete Document/Factory subtypes from degenerating back to their polymorphic base
                if target.lower() not in self.polymorphic_bases_of.get(src_canon.lower(), set()):
                    _add_edge(src_canon, m_name, "method", target, cost, decl_canon)

            # [out] / [inout] parameter object return edges
            if params_json:
                try:
                    params = json.loads(params_json)
                except Exception:
                    params = []
                if isinstance(params, list):
                    for prm in params:
                        if not isinstance(prm, dict):
                            continue
                        p_name = (prm.get("name") or "").strip()
                        p_type = (prm.get("type") or "").strip()
                        p_dir = (prm.get("direction") or "").strip().lower()
                        is_out_like = (p_dir in ("out", "inout")) or (
                            not p_dir
                            and (
                                (p_name.startswith("o") and len(p_name) > 1 and p_name[1].isupper())
                                or (p_name.startswith("io") and len(p_name) > 2 and p_name[2].isupper())
                            )
                        )
                        if not is_out_like:
                            continue
                        out_target = self.canonical_ifaces.get(p_type.lower())
                        if not out_target or out_target.lower() == src_canon.lower():
                            continue
                        if out_target.lower() in self.polymorphic_bases_of.get(src_canon.lower(), set()):
                            continue
                        _add_edge(src_canon, m_name, "out_param", out_target, cost + 0.3, decl_canon)

        # 3. Polymorphic Document / Factory downcast edges
        for base_low, subs in subtypes_by_base.items():
            base_canon = self.canonical_ifaces.get(base_low)
            if not base_canon or base_low in _NON_DOWNCAST_BASES:
                continue
            for sub in subs:
                _add_edge(base_canon, f"[as {sub}]", "subtype_cast", sub, 0.5, base_canon)

        # 4. Runtime polymorphic forwarding edges
        _add_runtime_polymorphic_edges()

    def find_navigation_path(
        self,
        source_iface: str,
        target_iface: str,
        max_hops: int = 8,
        compact: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Compute the lowest-cost directed navigation path from source_iface to target_iface.
        Uses Dijkstra with cycle protection and avoids AnyObject.Parent/Application loops.
        """
        src_canon = self.canonical_ifaces.get((source_iface or "").strip().lower())
        tgt_canon = self.canonical_ifaces.get((target_iface or "").strip().lower())
        if not src_canon or not tgt_canon:
            return None

        if src_canon == tgt_canon:
            out: Dict[str, Any] = {
                "source": src_canon,
                "target": tgt_canon,
                "hops": 0,
                "route": src_canon,
                "python_chain": src_canon.lower(),
            }
            if not compact:
                out["steps"] = []
            return out

        tgt_low = tgt_canon.lower()
        src_low = src_canon.lower()
        # Heap items: (total_cost, real_hops, curr_iface_lower, path_steps)
        # Dominance map: node_low -> {real_hops: best_cost}
        # A candidate (new_hops, new_cost) is pruned iff an existing entry has h <= new_hops and cost <= new_cost.
        pq: List[Tuple[float, int, str, List[Dict[str, str]]]] = [(0.0, 0, src_low, [])]
        best_by_hops: Dict[str, Dict[int, float]] = {src_low: {0: 0.0}}

        while pq:
            cost, hops, curr_low, steps = heapq.heappop(pq)
            if curr_low == tgt_low:
                # Filter out subtype casts when synthesizing copy-ready Python chain
                py_parts = ["catia" if src_canon == "Application" else src_canon[0].lower() + src_canon[1:]]
                route_parts = [src_canon]
                for st in steps:
                    if st["kind"] == "subtype_cast":
                        route_parts.append(f"{st['via']}->{st['to']}")
                        continue
                    route_parts.append(f".{st['via']}->{st['to']}")
                    if "(" in st["via"]:
                        py_parts.append(st["via"])
                    elif st["kind"] in ("method", "out_param"):
                        if st["via"].lower() == "item":
                            py_parts.append("Item(1)")
                        else:
                            py_parts.append(f"{st['via']}(...)")
                    else:
                        py_parts.append(st["via"])

                out = {
                    "source": src_canon,
                    "target": tgt_canon,
                    "hops": hops,
                    "route": " ".join(route_parts),
                    "python_chain": ".".join(py_parts),
                }
                if not compact:
                    out["steps"] = steps
                return out

            if cost > best_by_hops.get(curr_low, {}).get(hops, float("inf")):
                continue

            curr_canon = self.canonical_ifaces.get(curr_low, curr_low)
            curr_poly_bases = self.polymorphic_bases_of.get(curr_low, set())
            for mbr, kind, next_canon, edge_w, decl in self.edges.get(curr_low, []):
                # Do not traverse through AnyObject back-jumps unless directly starting there
                if mbr.lower() in _DEMOTED_NAV_MEMBERS and len(steps) > 0:
                    continue
                next_low = next_canon.lower()
                # Tighten polymorphic Document/Factory downcast edges:
                # 1. Never degenerate from a concrete subtype (e.g. PartDocument/ShapeFactory) back to its polymorphic base.
                if kind != "subtype_cast" and next_low in curr_poly_bases:
                    continue
                # 2. Never chain subtype casts or cast back out of a degenerate base edge.
                if kind == "subtype_cast":
                    if steps and steps[-1]["kind"] == "subtype_cast":
                        continue
                    if steps and curr_low in self.polymorphic_bases_of.get(steps[-1]["from"].lower(), set()):
                        continue

                next_hops = hops if kind == "subtype_cast" else hops + 1
                if next_hops > max_hops:
                    continue

                new_cost = cost + edge_w
                node_best = best_by_hops.setdefault(next_low, {})
                if any(h <= next_hops and c <= new_cost for h, c in node_best.items()):
                    continue
                # Remove strictly dominated entries with higher hops and higher/equal cost
                dominated = [h for h, c in node_best.items() if h >= next_hops and c >= new_cost]
                for h in dominated:
                    del node_best[h]
                node_best[next_hops] = new_cost

                new_steps = steps + [{
                    "from": curr_canon,
                    "via": mbr,
                    "kind": kind,
                    "to": next_canon,
                    "declared_in": decl,
                }]
                heapq.heappush(pq, (new_cost, next_hops, next_low, new_steps))

        return None


def materialize_object_edges(conn: sqlite3.Connection) -> int:
    """Persist object_edges table into catalyst.db during build.py."""
    cur = conn.cursor()
    # Drop BEFORE instantiating ObjectGraph so it derives fresh edges from properties/methods
    cur.execute("DROP TABLE IF EXISTS object_edges")
    conn.commit()
    graph = ObjectGraph(conn)

    cur.executescript("""
        CREATE TABLE object_edges (
            source_interface TEXT NOT NULL,
            member_name TEXT NOT NULL,
            member_kind TEXT NOT NULL,
            target_interface TEXT NOT NULL,
            weight REAL NOT NULL,
            declared_in TEXT
        );
        CREATE INDEX idx_object_edges_src ON object_edges(source_interface);
        CREATE INDEX idx_object_edges_tgt ON object_edges(target_interface);
    """)
    rows: List[Tuple[str, str, str, str, float, str]] = []
    for src_low, edge_list in graph.edges.items():
        src_canon = graph.canonical_ifaces.get(src_low, src_low)
        for mbr, kind, tgt, weight, decl in edge_list:
            rows.append((src_canon, mbr, kind, tgt, weight, decl))
    cur.executemany(
        "INSERT INTO object_edges (source_interface, member_name, member_kind, target_interface, weight, declared_in) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    return len(rows)
