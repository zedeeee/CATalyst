"""
Offline CATIA V5 Documentation, CATNls Message Catalog, and Official Samples Parser.
Stores strictly portable relative POSIX paths (zero machine-specific absolute paths in DB).
"""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import unquote

from lxml import html as lxml_html

# Directories inside Bxxdoc/English/online that are pure assets or already covered by catalyst.db
SKIP_TOP_DIRS = {
    "icons_C2",
    "CAAScrAutomationImages",
    "CAAScrJavaScript",
    "interfaces",
}

SKIP_IMG_MARKERS = (
    "icons_c2/",
    "/common/",
    "butix_",
    "sm_bullet",
    "atarget.gif",
    "awarning.gif",
    "aprereq.gif",
    "ascenari.gif",
    "ainfo.gif",
    "anote.gif",
    "atip.gif",
    "aendtask.gif",
    "logo_",
)

TEXT_SAMPLE_EXTS = {".csv", ".catscript", ".txt", ".xml", ".vbs", ".catvbs", ".bas", ".cls"}
BINARY_SAMPLE_EXTS = {
    ".catpart",
    ".catproduct",
    ".catalog",
    ".catdrawing",
    ".catanalysis",
    ".catprocess",
    ".catshape",
    ".catmaterial",
    ".cgr",
    ".model",
    ".xls",
    ".xlsx",
    ".act",
    ".wrl",
    ".stp",
    ".step",
    ".igs",
    ".iges",
}
ALL_DOC_SAMPLE_EXTS = TEXT_SAMPLE_EXTS | BINARY_SAMPLE_EXTS
STARTUP_INDEX_EXTS = ALL_DOC_SAMPLE_EXTS
MAX_TEXT_SAMPLE_BYTES = 256 * 1024

_NOISE_NLS_VALUES = {
    "ok",
    "cancel",
    "apply",
    "close",
    "help",
    "yes",
    "no",
    "browse...",
    "browse",
    "preview",
    "reset",
    "default",
    "none",
    "all",
    "name",
    "name:",
    "type",
    "type:",
    "value",
    "value:",
    "more...",
    "less...",
    "add",
    "remove",
    "delete",
    "edit",
    "new",
    "open",
    "save",
}

_OPTION_FILE_RE = re.compile(
    r"(?i)(?:Option|Setting|ToolsOptions|Cui|Cust|Pref|Env|Catalog|DLName|Drafting|Assembly|Part|Knowledge)"
)
_NLS_KV_RE = re.compile(r'^\s*([A-Za-z0-9_.\-/]+)\s*=\s*"((?:[^"\\]|\\.)*)"\s*;?\s*$')
_WS_RE = re.compile(r"\s+")
_MULTI_NL_RE = re.compile(r"\n{3,}")
_MENTIONED_FILE_RE = re.compile(
    r"\b([A-Za-z0-9_\-]+\.(?:csv|CATScript|CATVbs|CATPart|CATProduct|catalog|CATDrawing|CATAnalysis|CATProcess|txt|xml|xls|xlsx|cgr|model))\b",
    re.I,
)


def normalize_doc_root(path: Optional[Path]) -> Optional[Path]:
    """Allow passing either Bxxdoc, Bxxdoc/English, or Bxxdoc/English/online. Safe against unreachable SMB/UNC."""
    if not path:
        return None
    p = Path(path)
    try:
        if not p.exists():
            return None
        if (p / "English" / "online").is_dir():
            return (p / "English" / "online").resolve()
        if (p / "online").is_dir():
            return (p / "online").resolve()
        return p.resolve()
    except OSError:
        return None


def normalize_install_root(path: Optional[Path]) -> Optional[Path]:
    """Allow passing either Bxx or Bxx/win_b64. Safe against unreachable SMB/UNC."""
    if not path:
        return None
    p = Path(path)
    try:
        if not p.exists():
            return None
        if (p / "win_b64").is_dir():
            return (p / "win_b64").resolve()
        return p.resolve()
    except OSError:
        return None


def detect_release_from_path(path: Optional[Path]) -> str:
    """Infer CATIA release code such as B27 / B32 from path segments if present."""
    if not path:
        return "unknown"
    text = str(path)
    m = re.search(r"\b(B\d{2,3})(?:doc)?\b", text, re.I)
    if m:
        return m.group(1).upper()
    return "unknown"


def parse_toc_xml(doc_root: Path) -> Dict[str, Tuple[str, str]]:
    """
    Parse official CATIA_*_TOC.xml under doc_root (e.g. CATIA_P3_TOC.xml).
    Returns mapping: module_dir -> (solution_name, product_name).
    """
    mapping: Dict[str, Tuple[str, str]] = {}
    toc_files = sorted(doc_root.glob("*TOC.xml"))
    if not toc_files:
        return mapping

    for toc_file in toc_files:
        try:
            root = ET.parse(toc_file).getroot()
        except Exception:
            continue
        for sol in root.findall(".//ITEM"):
            if sol.attrib.get("searchFilter") == "Solution":
                solution_name = (sol.attrib.get("name") or "").strip()
                for ditem in sol.findall("DITEM"):
                    mod_dir = (ditem.attrib.get("dir") or "").strip()
                    prod_name = (ditem.attrib.get("name") or "").strip()
                    if mod_dir and mod_dir not in mapping:
                        mapping[mod_dir] = (solution_name, prod_name)
    return mapping


def classify_module(module_dir: str, toc_map: Dict[str, Tuple[str, str]]) -> Optional[Tuple[str, str, str]]:
    """
    Classify a top-level directory under doc_root.
    Returns (category, solution, product_name) or None if the directory should be skipped.
    """
    if module_dir in SKIP_TOP_DIRS:
        return None
    low = module_dir.lower()
    if low.endswith("images") or low.endswith("javascript"):
        return None

    solution, product = toc_map.get(module_dir, ("", ""))

    if low.startswith("bascu") or low == "caascrsettings":
        return ("options", solution or "Tools > Options", product or module_dir)

    if low.startswith("caascd") or low.startswith("caascr"):
        return ("automation_doc", solution or "Automation Documentation", product or module_dir)

    return ("user_guide", solution or "User's Guide", product or module_dir)


def build_module_sample_lookup(doc_root: Path) -> Dict[str, Dict[str, str]]:
    """
    Build lookup: module_name -> {filename_lower: rel_path_posix}
    so HTML pages mentioning e.g. 'BatchCatalog.csv' or 'PktRod.CATPart' bind directly to exact relative paths.
    """
    lookup: Dict[str, Dict[str, str]] = {}
    for root, _, files in os.walk(doc_root):
        rp = Path(root)
        rel_parts = rp.relative_to(doc_root).parts
        if not rel_parts:
            continue
        if "samples" not in [p.lower() for p in rel_parts]:
            continue
        mod = rel_parts[0]
        mod_map = lookup.setdefault(mod, {})
        for fn in files:
            ext = Path(fn).suffix.lower()
            if ext not in ALL_DOC_SAMPLE_EXTS:
                continue
            rel_posix = (rp / fn).relative_to(doc_root).as_posix()
            mod_map.setdefault(fn.lower(), rel_posix)
    return lookup


_BLOCK_TAGS = frozenset(
    {
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "p",
        "ul",
        "ol",
        "li",
        "table",
        "pre",
        "blockquote",
        "div",
        "hr",
        "dl",
        "dt",
        "dd",
    }
)
_LAYOUT_ICON_MARKERS = (
    "atarget.gif",
    "awarning.gif",
    "aprereq.gif",
    "ascenari.gif",
    "ainfo.gif",
    "anote.gif",
    "atip.gif",
    "aendtask.gif",
    "butix_",
)
_PUNCT_SPACE_RE = re.compile(r"\s+([,.;:!?])(?=\s|$)")


def _clean_inline(text: str) -> str:
    s = _WS_RE.sub(" ", (text or "").replace("\xa0", " ")).strip()
    return _PUNCT_SPACE_RE.sub(r"\1", s)


def _extract_table_row_text(img_el: Any) -> str:
    tr = img_el.getparent()
    while tr is not None and getattr(tr, "tag", "").lower() != "tr":
        tr = tr.getparent()
    if tr is None:
        return ""
    items: List[str] = []
    for td in tr.findall("./td"):
        if td.find(".//img") is not None and not _clean_inline(" ".join(td.itertext())):
            continue
        li_nodes = td.findall(".//li")
        if li_nodes:
            for li in li_nodes:
                t = _clean_inline(" ".join(li.itertext()))
                if t:
                    items.append(t)
        else:
            t = _clean_inline(" ".join(td.itertext()))
            if t:
                items.append(t)
    return "\n".join(items)


def _render_inline_child(child: Any, parts: List[str], *, stop_at_blocks: bool = False) -> None:
    tag = getattr(child, "tag", "")
    if not isinstance(tag, str):
        return
    t = tag.lower()
    if stop_at_blocks and t in _BLOCK_TAGS:
        return
    if t in ("script", "style", "noscript", "img"):
        return
    if t == "br":
        parts.append(" ")
    elif t in ("kbd", "code", "tt"):
        inner = _clean_inline("".join(child.itertext()))
        if inner:
            inner_safe = inner.replace("`", "'")
            parts.append(f" `{inner_safe}` ")
    elif t in ("b", "strong"):
        inner = _clean_inline("".join(child.itertext()))
        if inner:
            parts.append(f" **{inner}** ")
    else:
        if child.text:
            parts.append(child.text)
        for sub in child:
            _render_inline_child(sub, parts, stop_at_blocks=stop_at_blocks)
            if sub.tail:
                parts.append(sub.tail)


def _finalize_inline_parts(parts: List[str]) -> str:
    cleaned = _clean_inline("".join(parts))
    cleaned = re.sub(r"\(\s+(`[^`]+`|\*\*[^*]+\*\*)", r"(\1", cleaned)
    cleaned = re.sub(r"(`[^`]+`|\*\*[^*]+\*\*)\s+([,.;:!?)])", r"\1\2", cleaned)
    return cleaned


def _render_inline(el: Any, *, stop_at_blocks: bool = False) -> str:
    """Render inline HTML nodes preserving **bold** and `code/kbd` semantics without crossing into child blocks."""
    parts: List[str] = []
    if el.text:
        parts.append(el.text)
    for child in el:
        _render_inline_child(child, parts, stop_at_blocks=stop_at_blocks)
        if child.tail:
            parts.append(child.tail)
    return _finalize_inline_parts(parts)


def _is_data_table(table_el: Any) -> bool:
    """Distinguish true tabular data (parameters, options, matrices) from Dassault layout tables."""
    if table_el.xpath(".//table | .//h1 | .//h2 | .//h3 | .//h4 | .//ol | .//ul | .//pre"):
        return False
    for img in table_el.xpath(".//img[@src]"):
        src_low = (img.attrib.get("src") or "").lower()
        if any(marker in src_low for marker in _LAYOUT_ICON_MARKERS):
            return False

    rows = table_el.xpath("./tr | ./thead/tr | ./tbody/tr")
    if len(rows) < 2:
        return False

    has_header = bool(table_el.xpath("./thead | ./tr/th | ./tbody/tr/th"))
    border_attr = (table_el.attrib.get("border") or "").strip()
    has_visible_border = border_attr not in ("", "0")

    row_widths: List[int] = []
    cell_lengths: List[int] = []
    for tr in rows:
        cells = tr.xpath("./td | ./th")
        non_empty = 0
        for c in cells:
            txt = _render_inline(c)
            if txt:
                non_empty += 1
                cell_lengths.append(len(txt))
        if non_empty > 0:
            row_widths.append(len(cells))

    if len(row_widths) < 2 or max(row_widths, default=0) < 2:
        return False
    if has_header or has_visible_border:
        return True
    avg_len = sum(cell_lengths) / max(1, len(cell_lengths))
    return len(set(row_widths)) == 1 and avg_len <= 90


def _render_gfm_table(table_el: Any, indent: str = "") -> str:
    rows = table_el.xpath("./tr | ./thead/tr | ./tbody/tr")
    matrix: List[List[str]] = []
    for tr in rows:
        cells = tr.xpath("./td | ./th")
        row_vals = [_render_inline(c).replace("|", "\\|") for c in cells]
        if any(row_vals):
            matrix.append(row_vals)
    if not matrix:
        return ""
    col_count = max(len(r) for r in matrix)
    norm_rows = [r + [""] * (col_count - len(r)) for r in matrix]
    # Drop columns that are completely empty (e.g., icon-only toolbar columns)
    active_cols = [c for c in range(col_count) if any(r[c] for r in norm_rows)]
    if not active_cols:
        return ""
    if len(active_cols) == 1:
        col_idx = active_cols[0]
        return "\n".join(f"{indent}- {r[col_idx]}" for r in norm_rows if r[col_idx])
    trimmed = [[r[c] for c in active_cols] for r in norm_rows]
    header = "| " + " | ".join(trimmed[0]) + " |"
    sep = "| " + " | ".join([":---"] * len(active_cols)) + " |"
    body_lines = ["| " + " | ".join(r) + " |" for r in trimmed[1:]]
    all_lines = [f"{indent}{ln}" for ln in ([header, sep] + body_lines)]
    return "\n".join(all_lines)


def _row_callout_prefix(tr: Any) -> str:
    for td in tr.xpath("./td"):
        for img in td.xpath("./img[@src] | ./p/img[@src] | ./a/img[@src]"):
            src_low = (img.attrib.get("src") or "").lower()
            if "awarning.gif" in src_low:
                return "**Warning:** "
            if "atip.gif" in src_low or "anote.gif" in src_low:
                return "**Note:** "
    return ""


def _render_list(list_el: Any, ordered: bool, indent_level: int = 0) -> List[str]:
    out: List[str] = []
    indent = "  " * indent_level
    counter = 1
    for li in list_el:
        tag = getattr(li, "tag", "")
        if not isinstance(tag, str) or tag.lower() != "li":
            continue
        val_attr = (li.attrib.get("value") or "").strip()
        if ordered and val_attr.isdigit():
            counter = int(val_attr)
        prefix = f"{counter}. " if ordered else "- "
        if ordered:
            counter += 1

        # Separate leading inline/first-p text from trailing sub-blocks (tables, nested lists, extra paragraphs)
        sub_indent = "   " if ordered else "  "
        lead_text = ""
        sub_blocks: List[str] = []
        consumed_first_p = False

        inline_buf: List[str] = []
        if li.text:
            inline_buf.append(li.text)

        def _flush_inline_to_sub_or_lead() -> None:
            nonlocal lead_text
            txt = _finalize_inline_parts(inline_buf)
            inline_buf.clear()
            if not txt:
                return
            if not lead_text:
                lead_text = txt
            else:
                sub_blocks.append(f"{indent}{sub_indent}{txt}")

        for child in li:
            ctag = getattr(child, "tag", "")
            if not isinstance(ctag, str):
                if child.tail:
                    inline_buf.append(child.tail)
                continue
            ct = ctag.lower()
            if ct in ("script", "style", "noscript"):
                continue
            if ct == "p" and not consumed_first_p and not lead_text and not _clean_inline("".join(inline_buf)):
                consumed_first_p = True
                # Only use first <p> as lead if it has no child blocks
                if not child.xpath(".//table | .//ul | .//ol | .//pre"):
                    lead_text = _render_inline(child)
                else:
                    _flush_inline_to_sub_or_lead()
                    _walk_container(child, sub_blocks, indent_level=indent_level + 1)
            elif ct in _BLOCK_TAGS:
                _flush_inline_to_sub_or_lead()
                _walk_element(child, sub_blocks, indent_level=indent_level + 1)
            else:
                _render_inline_child(child, inline_buf)
            if child.tail:
                inline_buf.append(child.tail)

        _flush_inline_to_sub_or_lead()

        if lead_text:
            out.append(f"{indent}{prefix}{lead_text}")
            out.extend(sub_blocks)
        elif sub_blocks:
            first_blk = sub_blocks[0].lstrip()
            out.append(f"{indent}{prefix}{first_blk}")
            out.extend(sub_blocks[1:])
    return out


def _walk_container(container: Any, blocks: List[str], indent_level: int = 0) -> None:
    """Stream-walk mixed inline/block children so lead text before nested lists/tables is preserved without duplication."""
    indent = "  " * indent_level
    inline_parts: List[str] = []
    if container.text:
        inline_parts.append(container.text)

    def _flush_inline() -> None:
        if not inline_parts:
            return
        txt = _finalize_inline_parts(inline_parts)
        inline_parts.clear()
        if txt:
            blocks.append(f"{indent}{txt}")

    for child in container:
        ctag = getattr(child, "tag", "")
        if not isinstance(ctag, str):
            if child.tail:
                inline_parts.append(child.tail)
            continue
        ct = ctag.lower()
        if ct in ("script", "style", "noscript"):
            continue
        if ct in _BLOCK_TAGS:
            _flush_inline()
            _walk_element(child, blocks, indent_level=indent_level)
        else:
            _render_inline_child(child, inline_parts)
        if child.tail:
            inline_parts.append(child.tail)
    _flush_inline()


def _walk_element(el: Any, blocks: List[str], indent_level: int = 0) -> None:
    tag = getattr(el, "tag", "")
    if not isinstance(tag, str):
        return
    t = tag.lower()
    indent = "  " * indent_level

    if t in ("h1", "h2", "h3", "h4", "h5", "h6"):
        txt = _render_inline(el)
        if txt:
            lvl = min(4, int(t[1]))
            blocks.append(f"{'#' * lvl} {txt}")
    elif t == "pre":
        code_txt = (el.text_content() or "").replace("\xa0", " ").strip("\r\n")
        if code_txt:
            blocks.append(f"{indent}```\n{code_txt}\n{indent}```")
    elif t == "ul":
        items = _render_list(el, ordered=False, indent_level=indent_level)
        if items:
            blocks.append("\n".join(items))
    elif t == "ol":
        items = _render_list(el, ordered=True, indent_level=indent_level)
        if items:
            blocks.append("\n".join(items))
    elif t == "table":
        if _is_data_table(el):
            tbl_md = _render_gfm_table(el, indent=indent)
            if tbl_md:
                blocks.append(tbl_md)
        else:
            for tr in el.xpath("./tr | ./thead/tr | ./tbody/tr"):
                callout = _row_callout_prefix(tr)
                row_blocks: List[str] = []
                for td in tr.xpath("./td | ./th"):
                    _walk_container(td, row_blocks, indent_level=indent_level)
                if callout and row_blocks:
                    quoted: List[str] = []
                    for blk_idx, blk in enumerate(row_blocks):
                        sub_lines = blk.splitlines() or [blk]
                        for ln_idx, sub_ln in enumerate(sub_lines):
                            clean_sub = sub_ln.lstrip()
                            if blk_idx == 0 and ln_idx == 0:
                                quoted.append(f"{indent}> {callout}{clean_sub}")
                            else:
                                quoted.append(f"{indent}> {clean_sub}")
                    row_blocks = ["\n".join(quoted)]
                blocks.extend(row_blocks)
    elif t == "hr":
        blocks.append("---")
    elif t == "blockquote":
        inner_blocks: List[str] = []
        _walk_container(el, inner_blocks, indent_level=0)
        if inner_blocks:
            blocks.extend(inner_blocks if indent_level > 0 else [f"{indent}{b}" for b in inner_blocks])
    elif t in ("p", "div", "dt", "dd", "dl", "body"):
        _walk_container(el, blocks, indent_level=indent_level)


def _node_to_markdown(root_el: Any) -> str:
    for bad in root_el.xpath(".//script | .//style | .//noscript"):
        parent = bad.getparent()
        if parent is not None:
            parent.remove(bad)

    blocks: List[str] = []
    _walk_container(root_el, blocks, indent_level=0)

    if not blocks:
        return _clean_inline(root_el.text_content() or "")

    deduped: List[str] = []
    prev = ""
    for blk in blocks:
        s = blk.strip()
        if not s or s == prev:
            continue
        deduped.append(blk)
        prev = s

    return _MULTI_NL_RE.sub("\n\n", "\n\n".join(deduped)).strip()


def _resolve_rel_href(rel_parent: Path, raw_href: str) -> Optional[str]:
    href = unquote((raw_href or "").strip())
    if not href or href.startswith("#"):
        return None
    low = href.lower()
    if low.startswith(("http://", "https://", "mailto:", "javascript:", "ftp:")):
        return None
    # Strip anchor fragment and query string
    href = href.split("#", 1)[0].split("?", 1)[0].strip()
    if not href:
        return None
    norm = os.path.normpath(str(rel_parent / href)).replace("\\", "/")
    if norm.startswith("..") or norm.startswith("/"):
        return None
    return norm


def parse_doc_html_task(
    args: Tuple[str, str, str, str, str, str, Dict[str, str]]
) -> Optional[Dict[str, Any]]:
    """
    Top-level picklable worker for ProcessPoolExecutor.
    args = (abs_path_str, rel_path_posix, module, category, solution, product_name, mod_sample_map)
    """
    abs_path_str, rel_path, module, category, solution, product_name, mod_sample_map = args
    fp = Path(abs_path_str)
    try:
        raw_bytes = fp.read_bytes()
    except OSError:
        return None
    if not raw_bytes:
        return None

    try:
        html_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        html_text = raw_bytes.decode("cp1252", errors="replace")

    try:
        doc = lxml_html.fromstring(html_text)
    except Exception:
        return None

    if doc.xpath(".//frameset"):
        return None

    title_nodes = doc.xpath(".//title/text()")
    title = _clean_inline(" ".join(title_nodes))
    if not title:
        h1_nodes = doc.xpath(".//h1")
        if h1_nodes:
            title = _clean_inline(" ".join(h1_nodes[0].itertext()))
    if not title:
        title = fp.stem

    headings_list: List[str] = []
    for h in doc.xpath(".//h1 | .//h2 | .//h3"):
        ht = _clean_inline(" ".join(h.itertext()))
        if ht and ht not in headings_list:
            headings_list.append(ht)

    ix_keywords: List[str] = []
    options_anchors: List[str] = []
    for a in doc.xpath(".//a[@name]"):
        aname = (a.attrib.get("name") or "").strip()
        if not aname:
            continue
        if aname.startswith("ix-"):
            kw = aname[3:].replace("::", " ").replace(";", ", ").strip()
            if kw and kw not in ix_keywords:
                ix_keywords.append(kw)
        elif "ToolsOptions" in aname or aname.startswith("Options."):
            if aname not in options_anchors:
                options_anchors.append(aname)

    rel_parent = Path(rel_path).parent

    # Extract hyperlinks to sibling docs and non-HTML linked asset/sample files
    linked_docs: List[str] = []
    linked_files: List[str] = []
    linked_files_seen: Set[str] = set()

    for a in doc.xpath(".//a[@href]"):
        resolved = _resolve_rel_href(rel_parent, a.attrib.get("href") or "")
        if not resolved or resolved == rel_path:
            continue
        res_low = resolved.lower()
        if res_low.endswith((".htm", ".html")):
            if not res_low.endswith("toc.htm") and resolved not in linked_docs:
                linked_docs.append(resolved)
        else:
            ext = Path(resolved).suffix.lower()
            if ext in ALL_DOC_SAMPLE_EXTS and resolved not in linked_files_seen:
                linked_files_seen.add(resolved)
                linked_files.append(resolved)

    summaries: List[str] = []
    warnings: List[str] = []
    images: List[str] = []

    for img in doc.xpath(".//img[@src]"):
        src = (img.attrib.get("src") or "").strip().replace("\\", "/")
        if not src:
            continue
        src_low = src.lower()
        if "atarget.gif" in src_low:
            txt = _extract_table_row_text(img)
            if txt and txt not in summaries:
                summaries.append(txt)
            continue
        if "awarning.gif" in src_low:
            txt = _extract_table_row_text(img)
            if txt and txt not in warnings:
                warnings.append(txt)
            continue
        if any(m in src_low for m in SKIP_IMG_MARKERS):
            continue
        norm_img = os.path.normpath(str(rel_parent / src)).replace("\\", "/")
        if not norm_img.startswith("..") and norm_img not in images:
            images.append(norm_img)

    body_nodes = doc.xpath(".//body")
    body_root = body_nodes[0] if body_nodes else doc
    body_text = _node_to_markdown(body_root)
    if not body_text or len(body_text) < 20:
        return None

    # Resolve sample filenames explicitly mentioned in prose against this module's samples/
    if mod_sample_map:
        for m in _MENTIONED_FILE_RE.finditer(body_text):
            fname_low = m.group(1).lower()
            matched_rel = mod_sample_map.get(fname_low)
            if matched_rel and matched_rel not in linked_files_seen:
                linked_files_seen.add(matched_rel)
                linked_files.append(matched_rel)

    final_category = "options" if options_anchors else category

    return {
        "doc_id": rel_path,
        "module": module,
        "solution": solution,
        "product_name": product_name,
        "category": final_category,
        "title": title,
        "ix_keywords": "; ".join(ix_keywords),
        "options_anchors": "; ".join(options_anchors),
        "headings": " | ".join(headings_list[:20]),
        "summary": " ".join(summaries[:2]),
        "warnings": "\n".join(warnings[:6]),
        "body_text": body_text,
        "images": images[:20],
        "linked_docs": linked_docs[:25],
        "linked_files": linked_files[:25],
    }


def iter_doc_html_tasks(
    doc_root: Path,
    toc_map: Dict[str, Tuple[str, str]],
    sample_lookup: Dict[str, Dict[str, str]],
    only_modules: Optional[Iterable[str]] = None,
) -> List[Tuple[str, str, str, str, str, str, Dict[str, str]]]:
    """Collect candidate HTML files across doc_root, skipping navigation frames and assets."""
    module_filter = {m.strip().lower() for m in (only_modules or []) if m.strip()}
    tasks: List[Tuple[str, str, str, str, str, str, Dict[str, str]]] = []

    for child in sorted(doc_root.iterdir(), key=lambda p: p.name):
        if not child.is_dir():
            continue
        mod = child.name
        if module_filter and mod.lower() not in module_filter:
            continue
        cls = classify_module(mod, toc_map)
        if cls is None:
            continue
        category, solution, product_name = cls
        mod_samples = sample_lookup.get(mod, {})

        for root, dirs, files in os.walk(child):
            dirs[:] = [
                d
                for d in dirs
                if d.lower() not in {"_navigation", "images", "samples", "icons"}
            ]
            rp = Path(root)
            for fn in files:
                fn_low = fn.lower()
                if not (fn_low.endswith(".htm") or fn_low.endswith(".html")):
                    continue
                if fn_low.endswith("toc.htm") or fn_low.endswith("_toc.htm"):
                    continue
                fp = rp / fn
                rel_posix = fp.relative_to(doc_root).as_posix()
                tasks.append((str(fp), rel_posix, mod, category, solution, product_name, mod_samples))
    return tasks


def parse_catnls_file(fp: Path) -> List[Tuple[str, str, str, int]]:
    """Parse a single .CATNls file into rows: (file_stem, nls_key, text, is_option_file)."""
    try:
        raw = fp.read_bytes()
    except OSError:
        return []
    if not raw:
        return []

    for enc in ("utf-8-sig", "utf-8", "cp1252", "gbk"):
        try:
            content = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        content = raw.decode("utf-8", errors="replace")

    stem = fp.stem
    is_opt = 1 if _OPTION_FILE_RE.search(stem) else 0
    rows: List[Tuple[str, str, str, int]] = []

    for line in content.splitlines():
        s = line.strip()
        if not s or s.startswith("//") or s.startswith("#") or "=" not in s:
            continue
        m = _NLS_KV_RE.match(s)
        if not m:
            continue
        key = m.group(1).strip()
        val = m.group(2).replace('\\"', '"').replace("\\n", " ").strip()
        val = _clean_inline(val)
        if len(val) < 3:
            continue
        if val.lower() in _NOISE_NLS_VALUES:
            continue
        row_opt = 1 if (is_opt or ".LongHelp" in key or ".ShortHelp" in key or "Option" in key) else 0
        rows.append((stem, key, val, row_opt))

    return rows


def classify_catnls_entry(file_stem: str, nls_key: str, is_option_file: int) -> str:
    """Classify a catalog entry into 'accelerator', 'option', 'header', or 'ui'."""
    key_low = (nls_key or "").lower()
    stem_low = (file_stem or "").lower()
    if key_low.endswith(".accelerator"):
        return "accelerator"
    if is_option_file or "option" in key_low or "toolsoptions" in key_low:
        return "option"
    if stem_low.endswith(("header", "cmd")) or key_low.endswith((".title", ".help", ".shorthelp", ".longhelp", ".undotitle")):
        return "header"
    return "ui"


def parse_catrsc_file(fp: Path) -> List[Tuple[str, str, str, int, str]]:
    """
    Parse a single .CATRsc file for keyboard shortcut bindings (.Accelerator = "Ctrl+...").
    Returns rows: (file_stem, nls_key, text, is_option_file=0, entry_kind='accelerator').
    """
    try:
        raw = fp.read_bytes()
    except OSError:
        return []
    if not raw:
        return []

    for enc in ("utf-8-sig", "utf-8", "cp1252", "gbk"):
        try:
            content = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        content = raw.decode("utf-8", errors="replace")

    stem = fp.stem
    rows: List[Tuple[str, str, str, int, str]] = []
    for line in content.splitlines():
        s = line.strip()
        if not s or s.startswith("//") or s.startswith("#") or ".Accelerator" not in s or "=" not in s:
            continue
        m = _NLS_KV_RE.match(s)
        if not m:
            continue
        key = m.group(1).strip()
        if not key.lower().endswith(".accelerator"):
            continue
        val = _clean_inline(m.group(2).replace('\\"', '"'))
        if not val:
            continue
        rows.append((stem, key, val, 0, "accelerator"))
    return rows


def _decode_text_file(fp: Path) -> Optional[str]:
    try:
        raw = fp.read_bytes()
    except OSError:
        return None
    if not raw or b"\x00" in raw[:4096]:
        return None
    for enc in ("utf-8-sig", "utf-8", "gbk", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def collect_samples(
    doc_root: Optional[Path] = None,
    install_root: Optional[Path] = None,
    only_modules: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """
    Collect all official sample files with portable relative POSIX paths:
    - Text samples (.csv, .CATScript, .txt, .xml, .vbs): indexed with full text content (is_binary=0)
    - Binary CAD/Excel samples (.CATPart, .CATProduct, .catalog, .cgr, .xls, etc.): indexed by
      relative path & metadata only (is_binary=1, content=''), enabling zero-bloat lookup & runtime path resolution.
    """
    module_filter = {m.strip().lower() for m in (only_modules or []) if m.strip()}
    samples: List[Dict[str, Any]] = []

    if doc_root and doc_root.exists():
        for root, _, files in os.walk(doc_root):
            rp = Path(root)
            rel_parts = rp.relative_to(doc_root).parts
            if not rel_parts:
                continue
            mod = rel_parts[0]
            if module_filter and mod.lower() not in module_filter:
                continue
            if "samples" not in [p.lower() for p in rel_parts]:
                continue
            for fn in files:
                fp = rp / fn
                ext = fp.suffix.lower()
                if ext not in ALL_DOC_SAMPLE_EXTS:
                    continue
                try:
                    sz = fp.stat().st_size
                except OSError:
                    continue
                if sz == 0:
                    continue

                rel_posix = fp.relative_to(doc_root).as_posix()
                if ext in TEXT_SAMPLE_EXTS and sz <= MAX_TEXT_SAMPLE_BYTES:
                    text = _decode_text_file(fp)
                    is_bin = 0 if (text and text.strip()) else 1
                    content = text if is_bin == 0 else ""
                else:
                    is_bin = 1
                    content = ""

                samples.append(
                    {
                        "sample_id": f"doc:{rel_posix}",
                        "source": "doc_samples",
                        "module": mod,
                        "filename": fn,
                        "ext": ext,
                        "rel_path": rel_posix,
                        "size_bytes": sz,
                        "is_binary": is_bin,
                        "content": content,
                    }
                )

    if install_root and install_root.exists():
        startup_dir = install_root / "startup"
        if startup_dir.exists():
            for root, _, files in os.walk(startup_dir):
                rp = Path(root)
                for fn in files:
                    fp = rp / fn
                    ext = fp.suffix.lower()
                    if ext not in STARTUP_INDEX_EXTS:
                        continue
                    try:
                        sz = fp.stat().st_size
                    except OSError:
                        continue
                    if sz == 0:
                        continue
                    rel_posix = f"startup/{fp.relative_to(startup_dir).as_posix()}"
                    top_mod = fp.relative_to(startup_dir).parts[0] if fp.relative_to(startup_dir).parts else "startup"
                    if ext in TEXT_SAMPLE_EXTS and sz <= MAX_TEXT_SAMPLE_BYTES:
                        text = _decode_text_file(fp)
                        is_bin = 0 if (text and text.strip()) else 1
                        content = text if is_bin == 0 else ""
                    else:
                        is_bin = 1
                        content = ""
                    samples.append(
                        {
                            "sample_id": f"startup:{rel_posix}",
                            "source": "startup",
                            "module": top_mod,
                            "filename": fn,
                            "ext": ext,
                            "rel_path": rel_posix,
                            "size_bytes": sz,
                            "is_binary": is_bin,
                            "content": content,
                        }
                    )

    return samples
