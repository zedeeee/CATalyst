#!/usr/bin/env python
"""
Command Line Interface for CATalyst.
Unified with MCP Server formatting ('card' / 'json' / 'compact_json') and parameter semantics.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("catalyst_cli")

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception as e:
        logger.debug(f"Failed to reconfigure Windows stdio encoding: {e}")

from src.engine.db import CatalystDB
from src.engine.docs_db import CatalystDocsDB, resolve_docs_db_path
from src.engine.formatter import (
    format_doc_page_card,
    format_enum_card,
    format_interface_card,
    format_interface_chain_card,
    format_mcp_output,
    format_recipes_card,
    format_script_verification_card,
    format_search_api_card,
    format_search_docs_card,
    format_search_samples_card,
    format_search_settings_card,
    format_search_syntax_card,
    format_session_info_card,
    format_usecases_card,
    resolve_output_format,
)
from src.engine.script_verifier import verify_catia_script


def _clamp_int(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def _parse_index_spec(index_spec: str) -> tuple[List[int], Optional[str]]:
    spec = (index_spec or "").strip()
    if not spec:
        return [], None
    indices: List[int] = []
    for raw_tok in spec.split(","):
        tok = raw_tok.strip().lstrip("#")
        if not tok or not tok.isdigit() or int(tok) <= 0:
            return [], f"Invalid --index '{index_spec}'. Expected positive 1-based integer(s) like '1' or '1,3'."
        indices.append(int(tok))
    return indices, None


def _validate_line_range(start_line: int, end_line: int) -> Optional[str]:
    if start_line < 0 or end_line < 0:
        return "Invalid line range: --start-line and --end-line must be >= 0."
    if start_line > 0 and end_line > 0 and start_line > end_line:
        return f"Invalid line range: --start-line ({start_line}) must be <= --end-line ({end_line})."
    return None


def _format_path_card(data: Dict[str, Any]) -> str:
    if data.get("isError"):
        return f"ERROR: {data.get('error', 'Unknown error')}"
    lines: List[str] = [f"# Path: {data.get('source', '')} -> {data.get('target', '')}"]
    lines.append(f"Hops: {data.get('hops', 0)}")
    if data.get("python_chain"):
        lines.append(f"Chain: `{data['python_chain']}`")
    if data.get("route"):
        lines.append(f"Route: {data['route']}")
    if data.get("terminal_pitfall"):
        tp = data["terminal_pitfall"]
        lines.append(f"!CreatorCaveat[{tp.get('severity', 'WARN')}]: {tp.get('summary', '')}")
        if tp.get("safe_pattern"):
            lines.append(f"Safe: {tp['safe_pattern']}")
    steps = data.get("steps") or []
    if steps:
        lines.append("Steps:")
        for idx, step in enumerate(steps, 1):
            via = step.get("via") or step.get("member") or ""
            lines.append(f"  {idx}. {step.get('from', '')} --({via})--> {step.get('to', '')}")
    return "\n".join(lines)


def _open_optional_docs_db() -> Optional[CatalystDocsDB]:
    try:
        resolved = resolve_docs_db_path()
        if resolved is None:
            return None
        return CatalystDocsDB(resolved)
    except Exception as e:
        logger.debug(f"Optional CatalystDocsDB unavailable: {e}")
        return None


def _close_quietly(inst: Any) -> None:
    if inst is None:
        return
    close_fn = getattr(inst, "close_all", None) or getattr(inst, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception as e:
            logger.debug(f"Failed to close DB instance: {e}")


def build_parser() -> argparse.ArgumentParser:
    format_parent = argparse.ArgumentParser(add_help=False)
    format_parent.add_argument(
        "--format",
        "-f",
        dest="output_format",
        choices=["card", "json", "compact_json"],
        default="",
        help="Output format: card, json (pretty), or compact_json (single-line). Defaults to CATALYST_OUTPUT_FORMAT or 'card'.",
    )

    parser = argparse.ArgumentParser(
        description="CATalyst V5 Automation API, Docs, Command Headers & Shortcuts CLI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  catalyst_cli.py get Pad --from Application --format card --no-usecases\n"
            "  catalyst_cli.py get HybridShapeFactory --member \"*Fillet*\" --format card\n"
            "  catalyst_cli.py path RenderingMaterial --from Application\n"
            "  catalyst_cli.py search AddNewPad --detail compact --no-cross-links\n"
            "  catalyst_cli.py search OpenInNewWnd --include-catnls\n"
            "  catalyst_cli.py settings OpenInNewWnd --scope headers\n"
            "  catalyst_cli.py settings \"Ctrl+N\" --scope accelerators\n"
            "  catalyst_cli.py docs \"Catalog Batch Mode\" --category user_guide --no-snippet\n"
            "  catalyst_cli.py samples AISC_C --ext .catpart --source startup\n"
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    get_parser = subparsers.add_parser(
        "get",
        parents=[format_parent],
        help="Get interface details or filter by member(s)/wildcards",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  catalyst_cli.py get Pad --member GetDirection\n"
            "  catalyst_cli.py get Pad --from Application --format card --no-usecases\n"
            "  catalyst_cli.py get HybridShapeFactory --member \"*Fillet*\" --format card\n"
        ),
    )
    get_parser.add_argument("name", type=str, help="Name of the interface (e.g., Pad, VisPropertySet)")
    get_parser.add_argument("--member", "-m", type=str, default=None, help="Filter to specific member(s) (exact, comma-list, or wildcard '*Fillet*')")
    get_parser.add_argument("--from", dest="from_interface", type=str, default=None, help="Compute shortest navigation path from root interface")
    get_parser.add_argument("--no-usecases", action="store_true", help="Omit code examples to save space")
    get_parser.add_argument("--max-usecases", type=int, default=3, help="Maximum usecases/linkages to return (0..20, default: 3)")
    get_parser.add_argument("--detail", choices=["auto", "summary", "compact", "full"], default="auto", help="Output detail level")
    get_parser.add_argument("--include-base", action="store_true", help="Include AnyObject/CATBaseDispatch boilerplate members")

    path_parser = subparsers.add_parser(
        "path",
        parents=[format_parent],
        help="Find shortest COM object navigation path between two interfaces",
    )
    path_parser.add_argument("target", type=str, help="Target interface name (e.g., Material, Pad, RenderingMaterial)")
    path_parser.add_argument("--from", dest="from_interface", type=str, default="Application", help="Starting interface (default: Application)")

    usecase_parser = subparsers.add_parser(
        "usecase",
        parents=[format_parent],
        help="Get targeted examples for an interface (Official / Community)",
    )
    usecase_parser.add_argument("interface", type=str, help="Name of the interface (e.g., Pad, Product, VisPropertySet)")
    usecase_parser.add_argument("--member", "-m", type=str, default=None, help="Specific method/property context")
    usecase_parser.add_argument("--source", "-s", choices=["all", "official", "community"], default="all", help="Filter by source")
    usecase_parser.add_argument("--query", "-q", type=str, default=None, help="Optional scenario keywords")
    usecase_parser.add_argument("--detail", choices=["auto", "toc", "full"], default="auto", help="Output detail level")
    usecase_parser.add_argument("--index", type=str, default="", help="1-based index selector (e.g. '2' or '1,3')")
    usecase_parser.add_argument("--limit", "-l", type=int, default=5, help="Max examples to return (1..50)")

    recipe_parser = subparsers.add_parser(
        "recipe",
        parents=[format_parent],
        help="Search community industrial recipes by scenario intent",
    )
    recipe_parser.add_argument("query", type=str, help="Intent or scenario keywords (e.g., 'export step', 'bounding box')")
    recipe_parser.add_argument("--workbench", "-w", type=str, default=None, help="Workbench filter (e.g., PartDesign, Assembly, Drafting)")
    recipe_parser.add_argument("--source", "-s", choices=["all", "official", "community"], default="all", help="Source filter")
    recipe_parser.add_argument("--detail", choices=["auto", "toc", "full"], default="auto", help="Output detail level")
    recipe_parser.add_argument("--index", type=str, default="", help="1-based index selector (e.g. '2' or '1,3')")
    recipe_parser.add_argument("--limit", "-l", type=int, default=5, help="Max recipes to return (1..50)")

    syntax_parser = subparsers.add_parser(
        "syntax",
        parents=[format_parent],
        help="Get Selection.Search query syntax grammar",
    )
    syntax_parser.add_argument("--workbench", "-w", type=str, default=None, help="Workbench (e.g., PartDesign, GSD, Drafting)")
    syntax_parser.add_argument("--type", "-t", type=str, default=None, help="Geometry type (e.g., Pad, Hole, Point)")

    search_parser = subparsers.add_parser(
        "search",
        parents=[format_parent],
        help="Search COM interfaces, enums, properties, methods (and optional CATNls headers)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  catalyst_cli.py search PartNumber --type property\n"
            "  catalyst_cli.py search Fillet --detail compact --no-cross-links\n"
            "  catalyst_cli.py search OpenInNewWnd --include-catnls\n"
        ),
    )
    search_parser.add_argument("query", type=str, help="Search query")
    search_parser.add_argument(
        "--type",
        "-t",
        choices=["all", "interface", "enum", "property", "method"],
        default="all",
        help="Filter results by item type",
    )
    search_parser.add_argument("--detail", choices=["compact", "full"], default="full", help="Compact omits descriptions")
    search_parser.add_argument("--include-catnls", action="store_true", help="Also probe *.CATNls/*.CATRsc when 0 COM hits")
    search_parser.add_argument("--no-cross-links", action="store_true", help="Skip host_interfaces_summary, related_recipes, and related_docs")
    search_parser.add_argument("--limit", "-l", type=int, default=20, help="Max results to return (1..50)")

    enum_parser = subparsers.add_parser(
        "enum",
        parents=[format_parent],
        help="Get enum details or reverse lookup by value/member",
    )
    enum_parser.add_argument("name", type=str, nargs="?", default="", help="Name of the enum or member (e.g., CatProductSource or catProductMade)")
    enum_parser.add_argument("--value", "-v", type=str, default=None, help="Numeric value / index to reverse lookup")
    enum_parser.add_argument("--member", "-m", type=str, default=None, help="Member name to reverse lookup")
    enum_parser.add_argument("--detail", choices=["auto", "full"], default="auto", help="Output detail level")

    info_parser = subparsers.add_parser(
        "info",
        parents=[format_parent],
        help="Get diagnostic report or structured session info of running CATIA instance",
    )
    info_parser.add_argument("--clsid", type=str, default=None, help="Custom CLSID for ROT bridge connection")

    check_parser = subparsers.add_parser(
        "check",
        parents=[format_parent],
        help="Statically verify a Python or VBScript/CATScript CATIA script offline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  catalyst_cli.py check my_macro.py\n"
            "  catalyst_cli.py check macro.CATScript --language vbscript --format json\n"
        ),
    )
    check_parser.add_argument("file", type=str, help="Path to Python (.py) or VBScript/CATScript script file")
    check_parser.add_argument(
        "--language",
        "-l",
        choices=["auto", "python", "vbscript"],
        default="auto",
        help="Script language (default: auto)",
    )

    chain_parser = subparsers.add_parser(
        "chain",
        parents=[format_parent],
        help="Resolve multi-hop COM navigation chain with intermediate signatures and caveats",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  catalyst_cli.py chain Pad --from Application\n"
            "  catalyst_cli.py chain RenderingMaterial --from Application --max-hops 8 --format json\n"
        ),
    )
    chain_parser.add_argument("target", type=str, help="Target interface name (e.g., Material, Pad, RenderingMaterial)")
    chain_parser.add_argument("--from", dest="from_interface", type=str, default="Application", help="Starting interface (default: Application)")
    chain_parser.add_argument("--max-hops", type=int, default=8, help="Max BFS hops to search (1..15, default: 8)")

    docs_parser = subparsers.add_parser(
        "docs",
        parents=[format_parent],
        help="Search offline CATIA V5 User's Guide and Options docs",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Example: catalyst_cli.py docs \"Catalog Batch Mode\" --category user_guide --no-snippet",
    )
    docs_parser.add_argument("query", type=str, help="Search keywords")
    docs_parser.add_argument("--category", "-c", choices=["all", "user_guide", "options", "automation_doc"], default="all")
    docs_parser.add_argument("--module", "-m", type=str, default="", help="Module filter (e.g., cceug_C2)")
    docs_parser.add_argument("--solution", "-s", type=str, default="", help="Solution filter")
    docs_parser.add_argument("--no-snippet", action="store_true", help="Omit text snippets for compact index output")
    docs_parser.add_argument("--limit", "-l", type=int, default=10)

    doc_page_parser = subparsers.add_parser(
        "doc-page",
        parents=[format_parent],
        help="Read a specific offline documentation page",
    )
    doc_page_parser.add_argument("doc_id", type=str, help="Doc ID (e.g., cceug_C2/cceugbt0102.htm)")
    doc_page_parser.add_argument("--section", type=str, default="", help="Optional heading substring or '#N' section index")
    doc_page_parser.add_argument("--view", choices=["auto", "toc", "full", "warnings", "assets"], default="auto", help="View mode")
    doc_page_parser.add_argument("--start-line", type=int, default=0, help="Optional 1-based start line")
    doc_page_parser.add_argument("--end-line", type=int, default=0, help="Optional 1-based end line")
    doc_page_parser.add_argument("--include-images", action="store_true", default=None, help="Include screenshot paths in card/output")
    doc_page_parser.add_argument("--max-chars", type=int, default=12000)

    settings_parser = subparsers.add_parser(
        "settings",
        parents=[format_parent],
        help="Search CATNls options, Command Header IDs, and CATRsc keyboard shortcuts",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  catalyst_cli.py settings FavoriteCatalog --scope options\n"
            "  catalyst_cli.py settings OpenInNewWnd --scope headers\n"
            "  catalyst_cli.py settings \"Ctrl+N\" --scope accelerators\n"
        ),
    )
    settings_parser.add_argument("query", type=str, nargs="?", default="", help="UI wording, Command Header ID, shortcut ('Ctrl+N'), or option key")
    settings_parser.add_argument("--nls-file", type=str, default="", help="File stem filter (e.g., CATCuiOptionEditor, CATFileHeader)")
    settings_parser.add_argument("--scope", choices=["all", "options", "headers", "accelerators"], default="all", help="Scoped catalog target")
    settings_parser.add_argument("--all", dest="all_entries", action="store_true", help="Do not restrict to option/LongHelp files (when scope=all)")
    settings_parser.add_argument("--no-related-docs", action="store_true", help="Omit related_option_docs and xml_roundtrip_hint")
    settings_parser.add_argument("--limit", "-l", type=int, default=15)

    samples_parser = subparsers.add_parser(
        "samples",
        parents=[format_parent],
        help="Search official CATIA V5 samples (text + binary CAD models)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Example: catalyst_cli.py samples AISC_C --ext .catpart --source startup",
    )
    samples_parser.add_argument("query", type=str, nargs="?", default="", help="Filename or content keywords")
    samples_parser.add_argument("--ext", type=str, default="", help="Extension filter (e.g., .csv, .catpart)")
    samples_parser.add_argument("--module", "-m", type=str, default="", help="Module filter")
    samples_parser.add_argument("--source", choices=["all", "doc_samples", "startup"], default="all", help="Filter by official doc samples vs win_b64/startup/")
    samples_parser.add_argument("--sample-id", type=str, default="", help="Targeted sample_id or rel_path for 100%% content retrieval")
    samples_parser.add_argument("--content", action="store_true", help="Print full text sample content")
    samples_parser.add_argument("--text-only", action="store_true", help="Exclude binary CAD/Excel samples")
    samples_parser.add_argument("--start-line", type=int, default=0, help="Optional 1-based start line for slicing sample content")
    samples_parser.add_argument("--end-line", type=int, default=0, help="Optional 1-based end line for slicing sample content")
    samples_parser.add_argument("--max-chars", type=int, default=6000, help="Max characters per text sample")
    samples_parser.add_argument("--limit", "-l", type=int, default=10)

    return parser


def main(argv: Optional[List[str]] = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)

    out_fmt = getattr(args, "output_format", "")
    try:
        resolved_fmt = resolve_output_format(out_fmt)
    except ValueError as err:
        print(f"Error: {err}", file=sys.stderr)
        sys.exit(1)

    if args.command == "info":
        try:
            from src.client import CatiaClient

            client = CatiaClient(clsid=args.clsid)
            try:
                has_session_info = callable(getattr(client, "get_session_info", None))
                has_diag_report = callable(getattr(client, "get_diagnostic_report", None))
                if resolved_fmt in ("json", "compact_json") or (out_fmt and has_session_info):
                    if has_session_info:
                        info = client.get_session_info()
                        print(format_mcp_output(info, output_format=resolved_fmt, card_renderer=format_session_info_card))
                    else:
                        report = client.get_diagnostic_report()
                        print(format_mcp_output({"report": report}, output_format=resolved_fmt))
                elif has_diag_report:
                    print(client.get_diagnostic_report())
                elif has_session_info:
                    info = client.get_session_info()
                    print(format_mcp_output(info, output_format=resolved_fmt, card_renderer=format_session_info_card))
                else:
                    raise RuntimeError("CatiaClient provides neither get_diagnostic_report nor get_session_info.")
            finally:
                close_fn = getattr(client, "close", None)
                if callable(close_fn):
                    close_fn()
        except Exception as e:
            print(f"Error connecting to CATIA: {e}", file=sys.stderr)
            sys.exit(1)
        return

    script_path: Optional[Path] = None
    script_code: str = ""
    if args.command == "check":
        script_path = Path(args.file)
        if not script_path.exists() or not script_path.is_file():
            print(f"Error: Script file not found: {args.file}", file=sys.stderr)
            sys.exit(1)
        try:
            script_code = script_path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as e:
            print(f"Error reading script file '{args.file}': {e}", file=sys.stderr)
            sys.exit(1)

    if args.command in ("docs", "doc-page", "settings", "samples"):
        docs_db: Optional[CatalystDocsDB] = None
        try:
            docs_db = CatalystDocsDB()
        except FileNotFoundError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

        try:
            if args.command == "docs":
                res = docs_db.search_docs(
                    args.query,
                    category=args.category,
                    module=args.module,
                    solution=args.solution,
                    include_snippet=not args.no_snippet,
                    limit=_clamp_int(args.limit, 1, 50),
                )
                print(format_mcp_output(res, output_format=resolved_fmt, card_renderer=format_search_docs_card))

            elif args.command == "doc-page":
                line_err = _validate_line_range(args.start_line, args.end_line)
                if line_err:
                    print(f"Error: {line_err}", file=sys.stderr)
                    sys.exit(1)
                eff_view = args.view
                if resolved_fmt in ("json", "compact_json") and eff_view == "auto" and not (
                    args.section or args.start_line or args.end_line
                ):
                    eff_view = "full"
                res = docs_db.get_doc_page(
                    doc_id=args.doc_id,
                    section=args.section,
                    view=eff_view,
                    include_images=args.include_images,
                    max_chars=_clamp_int(args.max_chars, 1, 200000),
                    start_line=args.start_line,
                    end_line=args.end_line,
                )
                if not res:
                    print(f"Documentation page '{args.doc_id}' not found.", file=sys.stderr)
                    sys.exit(1)
                if resolved_fmt == "card" and args.include_images is True:
                    res["card_include_assets"] = True
                print(format_mcp_output(res, output_format=resolved_fmt, card_renderer=format_doc_page_card))

            elif args.command == "settings":
                if not (args.query or "").strip() and not (args.nls_file or "").strip():
                    print("Error: Provide 'query' or '--nls-file'.", file=sys.stderr)
                    sys.exit(1)
                inc_rel = False if args.no_related_docs else None
                res = docs_db.search_settings(
                    args.query,
                    nls_file=args.nls_file,
                    options_only=not args.all_entries,
                    scope=args.scope,
                    include_related_docs=inc_rel,
                    limit=_clamp_int(args.limit, 1, 50),
                )
                print(format_mcp_output(res, output_format=resolved_fmt, card_renderer=format_search_settings_card))

            elif args.command == "samples":
                line_err = _validate_line_range(args.start_line, args.end_line)
                if line_err:
                    print(f"Error: {line_err}", file=sys.stderr)
                    sys.exit(1)
                res = docs_db.search_samples(
                    args.query,
                    ext=args.ext,
                    module=args.module,
                    source=args.source,
                    sample_id=args.sample_id,
                    include_content=args.content,
                    include_binary=not args.text_only,
                    max_chars=_clamp_int(args.max_chars, 1, 200000),
                    start_line=args.start_line,
                    end_line=args.end_line,
                    limit=_clamp_int(args.limit, 1, 50),
                )
                print(format_mcp_output(res, output_format=resolved_fmt, card_renderer=format_search_samples_card))
        finally:
            _close_quietly(docs_db)
        return

    db: Optional[CatalystDB] = None
    docs_db_opt: Optional[CatalystDocsDB] = None
    try:
        db = CatalystDB()
    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    try:
        if args.command == "get":
            eff_max_usecases = _clamp_int(args.max_usecases, 0, 20)
            eff_include_usecases = (not args.no_usecases) and eff_max_usecases > 0
            res = db.get_interface(
                args.name,
                member_name=args.member,
                include_usecases=eff_include_usecases,
                max_usecases=eff_max_usecases,
                detail=args.detail,
                include_base_members=args.include_base,
                inline_enums=True,
            )
            if not res:
                print(f"Interface '{args.name}' not found.", file=sys.stderr)
                sys.exit(1)

            if args.from_interface and isinstance(res, dict) and "name" in res:
                is_compact_nav = (args.detail != "full") and (not args.member)
                nav = db.get_navigation_path(
                    res["name"],
                    from_interface=args.from_interface,
                    compact=is_compact_nav,
                )
                if nav:
                    res["navigation_path"] = nav

            if eff_max_usecases > 0 and isinstance(res, dict) and "name" in res and "member_not_found" not in res:
                docs_db_opt = _open_optional_docs_db()
                if docs_db_opt is not None:
                    try:
                        target_member = (args.member or "").strip()
                        linkages = docs_db_opt.get_api_linkages(
                            res["name"],
                            member_name=target_member if (target_member and "*" not in target_member and "," not in target_member) else None,
                            max_samples=eff_max_usecases,
                            max_docs=eff_max_usecases,
                        )
                        if linkages.get("linked_official_docs"):
                            res["linked_official_docs"] = linkages["linked_official_docs"]
                        if "total_linked_docs" in linkages:
                            res["total_linked_docs"] = linkages["total_linked_docs"]
                        if linkages.get("linked_sample_scripts"):
                            res["linked_sample_scripts"] = linkages["linked_sample_scripts"]
                        if "total_linked_samples" in linkages:
                            res["total_linked_samples"] = linkages["total_linked_samples"]
                    except Exception as le:
                        logger.debug(f"Failed to enrich CLI get with docs linkages: {le}")

            print(format_mcp_output(res, output_format=resolved_fmt, card_renderer=format_interface_card))

        elif args.command == "path":
            nav = db.get_navigation_path(args.target, from_interface=args.from_interface)
            if not nav:
                print(f"No COM navigation path found from '{args.from_interface}' to '{args.target}'.", file=sys.stderr)
                sys.exit(1)
            print(format_mcp_output(nav, output_format=resolved_fmt, card_renderer=_format_path_card))

        elif args.command == "chain":
            eff_hops = _clamp_int(args.max_hops, 1, 15)
            chain_res = db.get_interface_chain(
                args.target,
                from_interface=args.from_interface,
                max_hops=eff_hops,
            )
            print(format_mcp_output(chain_res, output_format=resolved_fmt, card_renderer=format_interface_chain_card))

        elif args.command == "check":
            res = verify_catia_script(script_code, db, language=args.language)
            res["file_path"] = str(script_path)
            print(format_mcp_output(res, output_format=resolved_fmt, card_renderer=format_script_verification_card))
            if not res.get("valid"):
                sys.exit(1)

        elif args.command == "usecase":
            idx_spec = (args.index or "").strip()
            requested_indices, idx_err = _parse_index_spec(idx_spec)
            if idx_err:
                print(f"Error: {idx_err}", file=sys.stderr)
                sys.exit(1)

            eff_limit = _clamp_int(args.limit, 1, 50)
            fetch_limit = max(eff_limit, max(requested_indices), 50) if requested_indices else eff_limit
            meta_res = db.get_usecases_with_meta(
                args.interface,
                member=args.member,
                source=args.source,
                query=args.query,
                limit=fetch_limit,
            )
            results = meta_res["items"]
            detail_norm = args.detail
            if requested_indices and results:
                sliced = db.slice_entries_by_index(results, idx_spec)
                if not sliced:
                    print(f"Error: Index '{idx_spec}' is out of range. Valid range is 1..{len(results)}.", file=sys.stderr)
                    sys.exit(1)
                results = sliced
                if detail_norm == "auto":
                    detail_norm = "full"

            payload: Dict[str, Any] = {
                "interface": args.interface,
                "member": args.member or "",
                "query": args.query or "",
                "source_filter": args.source,
                "detail_mode": detail_norm,
                "index_filter": idx_spec or None,
                "total_examples": len(results),
                "total_available": meta_res["total_available"],
                "has_more": meta_res["has_more"] if results else False,
                "usecases": results,
            }
            if not results:
                desc = f"{args.interface}.{args.member}" if args.member else args.interface
                payload["message"] = f"No code examples found for '{desc}'."
            print(format_mcp_output(payload, output_format=resolved_fmt, card_renderer=format_usecases_card))

        elif args.command == "recipe":
            idx_spec = (args.index or "").strip()
            requested_indices, idx_err = _parse_index_spec(idx_spec)
            if idx_err:
                print(f"Error: {idx_err}", file=sys.stderr)
                sys.exit(1)

            eff_limit = _clamp_int(args.limit, 1, 50)
            fetch_limit = max(eff_limit, max(requested_indices), 50) if requested_indices else eff_limit
            meta_res = db.search_recipes_with_meta(
                query=args.query,
                workbench=args.workbench,
                source=args.source,
                limit=fetch_limit,
            )
            results = meta_res["items"]
            detail_norm = args.detail
            if requested_indices and results:
                sliced = db.slice_entries_by_index(results, idx_spec)
                if not sliced:
                    print(f"Error: Index '{idx_spec}' is out of range. Valid range is 1..{len(results)}.", file=sys.stderr)
                    sys.exit(1)
                results = sliced
                if detail_norm == "auto":
                    detail_norm = "full"

            payload = {
                "query": args.query,
                "workbench_filter": args.workbench,
                "source_filter": args.source,
                "detail_mode": detail_norm,
                "index_filter": idx_spec or None,
                "total_matches": len(results),
                "total_available": meta_res["total_available"],
                "has_more": meta_res["has_more"],
                "recipes": results,
            }
            print(format_mcp_output(payload, output_format=resolved_fmt, card_renderer=format_recipes_card))

        elif args.command == "syntax":
            syntax_data = db.get_search_syntax(workbench=args.workbench, query_type=args.type)
            print(format_mcp_output(syntax_data, output_format=resolved_fmt, card_renderer=format_search_syntax_card))

        elif args.command == "enum":
            if not (args.name or "").strip() and not (args.member or "").strip() and args.value is None:
                print("Error: Provide enum name, --member, or --value.", file=sys.stderr)
                sys.exit(1)
            res = db.get_enum(name=args.name, value=args.value, member_name=args.member)
            if not res:
                query_str = args.name or args.member or f"value={args.value}"
                print(f"Enum '{query_str}' not found.", file=sys.stderr)
                sys.exit(1)
            res["detail_mode"] = args.detail
            print(format_mcp_output(res, output_format=resolved_fmt, card_renderer=format_enum_card))

        elif args.command == "search":
            eff_limit = _clamp_int(args.limit, 1, 50)
            include_cross_links = not args.no_cross_links
            search_meta = db.search_with_meta(args.query, item_type=args.type, limit=eff_limit, detail=args.detail)
            results = search_meta["results"]

            reverse_hosts = None
            if include_cross_links and args.type in ("all", "property", "method"):
                member_lookup = db.get_interfaces_by_member(
                    args.query,
                    member_type=args.type if args.type != "all" else None,
                )
                if member_lookup["total_host_interfaces"] > 0:
                    reverse_hosts = member_lookup

            payload = {
                "query": args.query,
                "filter_type": args.type,
                "total_matches": len(results),
                "total_available": search_meta["total_available"],
                "has_more": search_meta["has_more"],
                "results": results,
            }
            if reverse_hosts:
                payload["host_interfaces_summary"] = reverse_hosts

            if include_cross_links and args.type == "all":
                comm_hints = db.search_recipes(args.query, source="community", limit=2)
                if comm_hints:
                    payload["related_recipes"] = [
                        {"interface": r["interface"], "title": r["title"], "workbench": r["workbench"]}
                        for r in comm_hints
                    ]

            if len(results) == 0 or (include_cross_links and args.type == "all"):
                docs_db_opt = _open_optional_docs_db()
                if docs_db_opt is not None:
                    if include_cross_links and args.type == "all":
                        try:
                            doc_hits = docs_db_opt.search_docs(args.query, limit=2)
                            if doc_hits.get("results"):
                                payload["related_docs"] = [
                                    {"doc_id": d["doc_id"], "title": d["title"], "category": d["category"]}
                                    for d in doc_hits["results"]
                                ]
                        except Exception as de:
                            logger.debug(f"Failed to cross-link related docs in CLI search: {de}")
                    if len(results) == 0 and not reverse_hosts and args.include_catnls:
                        try:
                            nls_hits = docs_db_opt.search_settings(
                                query=args.query,
                                options_only=False,
                                scope="all",
                                include_related_docs=False,
                                limit=6,
                            )
                            if nls_hits.get("nls_entries"):
                                payload["related_catnls_headers"] = nls_hits["nls_entries"]
                        except Exception as ne:
                            logger.debug(f"Failed to probe CATNls headers in CLI search: {ne}")

            print(format_mcp_output(payload, output_format=resolved_fmt, card_renderer=format_search_api_card))
    finally:
        _close_quietly(docs_db_opt)
        _close_quietly(db)


if __name__ == "__main__":
    main()
