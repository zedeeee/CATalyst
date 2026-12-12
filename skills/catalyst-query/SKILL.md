---
name: catalyst-query
description: >-
  Queries CATalyst for verified CATIA V5 COM APIs, object paths, caveats, docs,
  Command Headers, shortcuts, and samples. Use before writing CATIA V5 macros,
  Python win32com scripts, or CATIA configuration/batch workflows.
---

# CATalyst Query Workflow

Query CATalyst as ground truth before writing any CATIA V5 macro, Python `win32com` script, or configuration/batch workflow.

## Query Routing

1. **COM API & Object Path**:
   - Unknown symbol -> `search_catia_api` (check `Matches: Shown/Total` in `card` or `total_available`/`has_more` in JSON if capped).
   - Overview -> `get_catia_interface(name, from_interface="Application")` returns a compact IDL signature card + `Examples`/`Docs`/`Omitted Enums` index.
   - Single-member lossless spec -> pass exact `member_name="..."` (or `detail="full"`) for 100% untruncated descriptions, `Returns:`, `OutParams:`, and `SafeArray:` notes.
   - Big factories (`ShapeFactory`, `HybridShapeFactory`) -> wildcard `member_name="*Fillet*"`.
   - Usecases / Recipes -> multi-hit queries default to a lightweight TOC (`index="N"` or `detail="full"` for 100% code).
2. **Non-COM / GUI / Config / Samples**:
   - Long offline docs (`get_catia_doc_page`) -> `view="auto"` outputs a distilled Contents TOC; drill down via `section="#N"` / `section="Title"` or `view="warnings"|"assets"|"full"`.
   - `CATIA.StartCommand` IDs or shortcuts -> `search_catia_settings(scope="headers"|"accelerators")`.
   - `Tools > Options` / `.CATSettings` -> `search_catia_settings(scope="options")` + `search_catia_docs`.
   - Sample files -> `search_catia_samples` preview, then `sample_id="<rel_path>"` (with `start_line`/`end_line`) for 100% text.
3. **No MCP Available**: Read [CLI & Setup](./references/cli_and_setup.md) or run `uv run python catalyst_cli.py --help`.

## Rules & Validation

- **Zero Hallucination**: Verify exact spelling, parameter count/direction, and return type against CATalyst output; never invent APIs.
- **Obey Caveats**: When `!CAVEAT` / `!CreatorCaveat` (JSON `pitfall_warning`) is returned (e.g., `Material.PutIcon` trailing `\`), strictly apply its `Safe:` (`safe_pattern`) guidance.
- **Verify Before Finalizing**: Confirm `[out]` tuple unpacking from `py:` / `OutParams:` (JSON `python_mapping`), pass `CATSafeArrayVariant` as Python `list`/`tuple` (`SafeArray:`), and verify object reachability via `Nav(...):` (JSON `navigation_path`).

## References (Load On Demand)

- Token-saving options & edge-case patterns: [MCP Tips](./references/mcp_tips.md)
- CLI commands & DB setup: [CLI & Setup](./references/cli_and_setup.md)
