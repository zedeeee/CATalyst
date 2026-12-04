# CATalyst MCP Token-Saving Tips & Patterns

Load this file only when optimizing large queries or handling tricky CATIA COM edge cases.

## Token-Saving Parameters

- **All 10 MCP Tools (`output_format`)**:
  - Default is `card` (readable, token-efficient Markdown/IDL text cards without escaped `\n` or repeated path roots).
  - Pass `output_format="json"` (multiline indented) or `output_format="compact_json"` (single-line) only when strict programmatic JSON parsing is needed, or override globally via `CATALYST_OUTPUT_FORMAT`.
- **`get_catia_interface`**:
  - `detail="auto"` (default): compact overview folding `AnyObject` boilerplate (`omitted_base_members`), collapsing `Examples` into a directory TOC, and flagging omitted enums (`omitted_enums`) or truncated specs (`has_hidden_details`).
  - Pass exact `member_name="..."` (<=3 hits) or `detail="full"` for 100% untruncated descriptions, `params[].description`, `returns_desc`, `out_parameters`, `safearray_note`, and doc `official_note`.
  - `member_name`: accepts exact name, comma list (`"FirstLimit,GetDirection"`), or `*`/`?` wildcards (`"*Fillet*"`).
- **`get_catia_usecases` & `search_catia_recipes`**:
  - `detail="auto"` (default): shows a compact Directory TOC when >=2 hits match; pass `index="N"` (or `"1,3"`) or `detail="full"` to fetch 100% full code for chosen entries.
- **`get_catia_enum`**:
  - Single-value reverse lookup (`value` / `member_name`) renders the matched item untruncated; pass `detail="full"` to disable 140-char truncation across all enum values.
- **`search_catia_api`**:
  - Pass `detail="compact"` and `include_cross_links=False` to suppress descriptions, host summaries, and cross-DB links.
  - Supports bilingual CN/EN queries (e.g., `"凸台"`, `"缩略图"`, `"几何图形集"`), and reports `total_available` / `has_more` (`Shown/Total`) when capped by `limit`.
  - Pass `include_catnls=True` if a single identifier returns 0 COM hits (probes `*.CATNls`/`*.CATRsc`).
- **`search_catia_settings`**:
  - Always pass `scope="headers"` (for `CATIA.StartCommand` IDs like `OpenInNewWnd`) or `scope="accelerators"` (for shortcuts like `Ctrl+N`) to automatically omit unrelated `Tools > Options` docs and XML hints.
- **`search_catia_docs` & `get_catia_doc_page`**:
  - Pass `include_snippet=False` in `search_catia_docs` for a pure `doc_id` index.
  - In `card` mode, `get_catia_doc_page(..., view="auto")` returns a distilled TOC (with `#N` indices, section sizes, and asset/warning counts) for long multi-section pages (>2500 chars); then drill down with `section="#N"`, `section="Heading"`, `view="warnings"`, `view="assets"`, or `view="full"`. Use `start_line`/`end_line` for long `*Source.htm` script pages.
- **`search_catia_samples`**:
  - Narrow via `source="startup"` (`win_b64/startup/`) or `source="doc_samples"`. Previews include `total_lines`/`total_chars`; pass `sample_id="<rel_path>"` (plus optional `start_line`/`end_line`) for 100% file extraction.

## Common Pitfalls & Conventions

- `Material.PutIcon(iPath)`: must pass directory path ending with `\` (CATIA appends `<Material.Name>.jpg`); passing a file path raises `E_FAIL`.
- `CatalogDocument.CreateCatalogFromcsv`: run headless (`CNEXT -batch`) with ANSI CSV (no UTF-8 BOM).
- `DesignTable.Synchronize`: external `.txt` requires Windows CRLF (`\r\n`).
- Python `win32com`: generate pure Python `win32com.client` code unless VBScript/VBA is explicitly requested.
