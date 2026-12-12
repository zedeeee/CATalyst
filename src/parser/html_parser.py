"""
HTML Parser Module for CATalyst.
Extracts structured API metadata (Interfaces, Methods, Properties, Enums) from CATIA CHM HTML dumps.
"""

import codecs
import re
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

_META_CHARSET_RE = re.compile(
    br'<meta\b[^>]*?\bcharset\s*=\s*["\']?\s*([A-Za-z0-9_.:-]+)',
    re.IGNORECASE,
)


def read_html_file(file_path: Path) -> str:
    """Read an HTML file using its declared <meta charset>, falling back to cp1252."""
    raw = file_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")

    encoding = "cp1252"
    m = _META_CHARSET_RE.search(raw[:4096])
    if m:
        declared = m.group(1).decode("ascii", errors="ignore").strip()
        if declared:
            try:
                codecs.lookup(declared)
                encoding = declared
            except LookupError:
                encoding = "cp1252"

    return raw.decode(encoding, errors="replace")

_WS_RE = re.compile(r"\s+")
_DANGLING_SEE_RE = re.compile(r"(?:\s*\(\s*see(?:\s+also)?|\s+The\s+created\s+[a-z]+)\s*$", re.IGNORECASE)
_META_SECTION_DT_RE = re.compile(r"^(?:example|parameters|returns|see\s+also)\b", re.IGNORECASE)
_META_INLINE_LABEL_RE = re.compile(r"^(?:example|see\s+also)\s*:?$", re.IGNORECASE)
_DIR_BRACKET_INOUT_RE = re.compile(
    r"\[\s*in\s*[,/]\s*out\s*\]|\[\s*inout\s*\]|\(\s*in\s*[,/]\s*out\s*\)|\(\s*inout\s*\)",
    re.IGNORECASE,
)
_DIR_BRACKET_OUT_RE = re.compile(r"\[\s*out(?:\s*,\s*retval)?\s*\]|\(\s*out\s*\)", re.IGNORECASE)
_DIR_BRACKET_IN_RE = re.compile(r"\[\s*in\s*\]|\(\s*in\s*\)", re.IGNORECASE)
_DIR_LEAD_INOUT_RE = re.compile(r"^(?:in\s*[,/]\s*out|inout)\s*[:-]", re.IGNORECASE)
_DIR_LEAD_OUT_RE = re.compile(r"^out\s*[:-]", re.IGNORECASE)
_DIR_LEAD_IN_RE = re.compile(r"^in\s*[:-]", re.IGNORECASE)
_DIR_SIG_INOUT_RE = re.compile(r"\b(?:in\s*[,/]\s*out|inout)\b", re.IGNORECASE)
_DIR_SIG_OUT_RE = re.compile(r"\bout\b", re.IGNORECASE)
_DIR_SIG_IN_RE = re.compile(r"\bin\b", re.IGNORECASE)
_ACTIVATE_LINK_RE = re.compile(r"activateLink\(['\"]([^'\"]+)['\"]")


def _extract_doc_direction(text: str) -> Optional[str]:
    """Extract explicit parameter direction ([in], [out], [inout], [in, out]) from doc text."""
    if not text:
        return None
    s = text.strip()
    if _DIR_BRACKET_INOUT_RE.search(s) or _DIR_LEAD_INOUT_RE.match(s):
        return "inout"
    if _DIR_BRACKET_OUT_RE.search(s) or _DIR_LEAD_OUT_RE.match(s):
        return "out"
    if _DIR_BRACKET_IN_RE.search(s) or _DIR_LEAD_IN_RE.match(s):
        return "in"
    return None


def _extract_signature_direction(text: str) -> Optional[str]:
    """Extract explicit parameter direction (in, out, inout, [in, out]) from a signature slice."""
    if not text:
        return None
    bracket_dir = _extract_doc_direction(text)
    if bracket_dir:
        return bracket_dir
    if _DIR_SIG_INOUT_RE.search(text):
        return "inout"
    if _DIR_SIG_OUT_RE.search(text):
        return "out"
    if _DIR_SIG_IN_RE.search(text):
        return "in"
    return None


def _node_text_without_scripts(node: Any) -> str:
    """Return flattened text of a BS4 node excluding <script> tags."""
    if node is None:
        return ""
    parts: List[str] = []
    for desc in node.descendants:
        if getattr(desc, "name", None) is None:
            if desc.find_parent("script") is None:
                parts.append(str(desc))
    return _WS_RE.sub(" ", "".join(parts).replace("\xa0", " ")).strip()


def _extract_param_sig_details(tt_tag: Any, prev_tt_tag: Any = None) -> tuple[str, Optional[str]]:
    """
    Extract (param_type, explicit_direction) for a <tt> parameter tag inside a method signature <table>.
    Supports both multi-<td> Dassault CHM tables and single-<td> inline signatures.
    """
    p_type = "Any"
    sig_dir: Optional[str] = None
    td = tt_tag.find_parent("td")
    if not td:
        return p_type, sig_dir

    prev_td = td.find_previous_sibling("td")
    if prev_td is not None:
        script_tag = prev_td.find("script")
        if script_tag and script_tag.string:
            t_match = _ACTIVATE_LINK_RE.search(script_tag.string)
            if t_match:
                p_type = t_match.group(1)
        prev_txt = _node_text_without_scripts(prev_td)
        if "(" in prev_txt:
            prev_txt = prev_txt.rsplit("(", 1)[-1]
        sig_dir = _extract_signature_direction(prev_txt)

    # Also inspect slice inside `td` before `tt_tag` (after prev_tt_tag if in same <td>)
    td_parts: List[str] = []
    td_scripts: List[str] = []
    seen_prev = prev_tt_tag is None or prev_tt_tag.find_parent("td") is not td
    for desc in td.descendants:
        if desc is tt_tag:
            break
        if not seen_prev:
            if desc is prev_tt_tag:
                seen_prev = True
            continue
        if getattr(desc, "name", None) == "script" and desc.string:
            td_scripts.append(desc.string)
        elif getattr(desc, "name", None) is None and desc.find_parent("script") is None:
            if prev_tt_tag is None or desc.find_parent("tt") is not prev_tt_tag:
                td_parts.append(str(desc))

    td_slice = _WS_RE.sub(" ", "".join(td_parts).replace("\xa0", " "))
    # Preserve comma inside bracketed [in, out] / (in, out) before splitting parameter separators
    td_slice = re.sub(r"([\[(]\s*in)\s*,\s*(out\s*[\])])", r"\1/\2", td_slice, flags=re.I)
    for delim in (",", "("):
        if delim in td_slice:
            td_slice = td_slice.rsplit(delim, 1)[-1]

    if p_type == "Any" and td_scripts:
        t_match = _ACTIVATE_LINK_RE.search(td_scripts[-1])
        if t_match:
            p_type = t_match.group(1)

    if sig_dir is None:
        sig_dir = _extract_signature_direction(td_slice.strip())

    return p_type, sig_dir


def _clean_text(text: str) -> str:
    s = _WS_RE.sub(" ", (text or "").replace("\xa0", " ")).strip()
    s = _DANGLING_SEE_RE.sub("", s).strip()
    if s.endswith("("):
        s = s[:-1].rstrip()
    return s


def _extract_text_before_nested_blocks(node: Any) -> str:
    """Collect text from node children before any nested <dl>, <pre>, or <table> block."""
    if node is None:
        return ""
    parts: List[str] = []
    for child in node.children:
        tag = getattr(child, "name", None)
        if tag in ("dl", "pre", "table", "h2", "hr"):
            break
        if tag == "br":
            parts.append(" ")
        elif tag is None:
            parts.append(str(child))
        else:
            # Strip trailing nested dl/pre/table inside wrapped inline nodes if any
            if hasattr(child, "find") and child.find(["dl", "pre", "table"]):
                parts.append(_extract_text_before_nested_blocks(child))
            else:
                parts.append(child.get_text(" ", strip=False))
    return _clean_text("".join(parts))


def _render_value_dl(dl_tag: Any) -> tuple[str, bool]:
    """
    Serialize a nested <dl> legal/possible-values list until any meta section (<dt>Example/Parameters/Returns).
    Returns (rendered_text, hit_meta_section).
    """
    entries: List[tuple[str, str]] = []
    hit_meta = False
    for dt in dl_tag.find_all("dt", recursive=False):
        label = _clean_text(dt.get_text(" ", strip=True))
        if _META_SECTION_DT_RE.match(label):
            hit_meta = True
            break
        desc = ""
        for sib in dt.find_next_siblings():
            sib_tag = getattr(sib, "name", None)
            if sib_tag == "dt":
                break
            if sib_tag == "dd":
                desc = _extract_text_before_nested_blocks(sib)
                break
        if label or desc:
            entries.append((label, desc))

    if not entries:
        return "", hit_meta

    has_desc = any(desc for _, desc in entries)
    if not has_desc:
        return ", ".join(label for label, _ in entries if label), hit_meta

    rendered_items: List[str] = []
    for label, desc in entries:
        if label and desc:
            sep = " " if label.endswith(":") else ": "
            rendered_items.append(f"{label}{sep}{desc}")
        else:
            rendered_items.append(label or desc)
    return "; ".join(rendered_items), hit_meta


def _render_value_table(table_tag: Any) -> str:
    """Serialize a nested legal-values <table> into compact key/description items."""
    rows: List[str] = []
    for tr in table_tag.find_all("tr"):
        cells = [_clean_text(td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"], recursive=False)]
        cells = [c for c in cells if c]
        if not cells:
            continue
        if len(cells) >= 2:
            head, tail = cells[0], " — ".join(cells[1:])
            sep = " " if head.endswith(":") else ": "
            rows.append(f"{head}{sep}{tail}")
        else:
            rows.append(cells[0])
    return "; ".join(rows)


def _extract_member_text(node: Any) -> str:
    """
    Collect member/parameter/returns documentation while preserving nested legal-value
    <dl> and <table> lists, stopping before <pre> code examples or meta sections.
    """
    if node is None:
        return ""
    parts: List[str] = []
    for child in node.children:
        tag = getattr(child, "name", None)
        if tag in ("pre", "h2", "hr"):
            break
        if tag in ("b", "strong", "i") and _META_INLINE_LABEL_RE.match(_clean_text(child.get_text(" ", strip=True))):
            break
        if tag == "dl":
            rendered, hit_meta = _render_value_dl(child)
            if rendered:
                parts.append(f" {rendered} ")
            if hit_meta:
                break
        elif tag == "table":
            rendered = _render_value_table(child)
            if rendered:
                parts.append(f" {rendered} ")
        elif tag == "br":
            parts.append(" ")
        elif tag is None:
            parts.append(str(child))
        else:
            if hasattr(child, "find") and child.find(["dl", "pre", "table"]):
                parts.append(f" {_extract_member_text(child)} ")
            else:
                parts.append(child.get_text(" ", strip=False))
    return _clean_text("".join(parts))


def _extract_member_doc(table_tag: Any) -> Dict[str, Any]:
    """Extract sibling <dl><dd> description, parameter docs, direction tags, and Returns notes for a member."""
    doc: Dict[str, Any] = {"description": "", "returns_desc": "", "param_docs": {}, "param_directions": {}}
    anchor = table_tag.find_parent("dt") or table_tag

    target_dl = None
    for sib in anchor.find_next_siblings():
        tag = getattr(sib, "name", None)
        if not tag:
            continue
        if tag in ("table", "h2", "hr", "dt") or (tag == "a" and sib.get("name")):
            break
        if tag == "dl":
            target_dl = sib
            break

    if target_dl is None:
        return doc

    first_dd = target_dl.find("dd")
    if first_dd:
        doc["description"] = _extract_member_text(first_dd)

    for dt in target_dl.find_all("dt"):
        dt_label = _clean_text(dt.get_text(" ", strip=True)).lower()
        if "parameters:" in dt_label:
            param_dd = dt.find_next_sibling("dd")
            if not param_dd:
                continue
            param_dl = param_dd.find("dl")
            search_root = param_dl if param_dl else param_dd
            for p_dt in search_root.find_all("dt", recursive=(param_dl is not None)):
                tt = p_dt.find("tt")
                if not tt:
                    continue
                p_name = tt.get_text(strip=True)
                p_dd = p_dt.find_next_sibling("dd")
                p_desc = _extract_member_text(p_dd)
                dt_tail = _clean_text(p_dt.get_text(" ", strip=True).replace(tt.get_text(" ", strip=True), "", 1))
                p_dir = _extract_doc_direction(dt_tail) or _extract_doc_direction(p_desc)
                if p_name and p_desc:
                    doc["param_docs"][p_name] = p_desc
                if p_name and p_dir:
                    doc["param_directions"][p_name] = p_dir
        elif "returns:" in dt_label:
            ret_dd = dt.find_next_sibling("dd")
            ret_text = _extract_member_text(ret_dd)
            if ret_text:
                doc["returns_desc"] = ret_text

    return doc


def _extract_tail_type(tail: str) -> str:
    am = re.search(r"activateLink\(['\"]([^'\"]+)['\"]", tail)
    if am:
        return am.group(1).strip()
    plain = re.sub(r"<[^>]+>", " ", tail)
    plain = re.sub(r"\(Read Only\)", "", plain, flags=re.I)
    return _clean_text(plain)


def _extract_return_type_from_table(table_tag: Any, default_type: str = "Any") -> str:
    """
    Extract return/property type located strictly after ') As ' (or ' As ' for parentheseless
    properties) across the entire signature table.
    Avoids misreading the first parameter's type on multi-row parameter tables.
    """
    table_html = str(table_tag)
    m = re.search(r"\)\s*As\s*(.+?)(?:</td>|</tr>|</table>)", table_html, re.S | re.I)
    if m:
        extracted = _extract_tail_type(m.group(1))
        if extracted:
            return extracted

    # Parentheseless property signatures, e.g.: o Property Count As long (Read Only)
    if not re.search(r"\([^)]*\bAs\b", table_html, re.I):
        m_no_paren = re.search(r"\bAs\s+(.+?)(?:</td>|</tr>|</table>)", table_html, re.S | re.I)
        if m_no_paren:
            extracted = _extract_tail_type(m_no_paren.group(1))
            if extracted:
                return extracted

    # Fallback for simplified single-row templates without 'As'
    tr = table_tag.find("tr")
    if tr:
        scripts = tr.find_all("script")
        if scripts and scripts[-1].string and "activateLink" in scripts[-1].string:
            am = re.search(r"activateLink\(['\"]([^'\"]+)['\"]", scripts[-1].string)
            if am:
                return am.group(1).strip()
    return default_type


class CatiaHtmlParser:
    def __init__(self):
        # Regex to extract father class from generatedFatherClass('id', 'name', 'type')
        self.father_class_pattern = re.compile(r"generatedFatherClass\(['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]")
        
        # Regex to extract properties and methods signatures
        self.property_pattern = re.compile(r"o\s+Property\s+([A-Za-z0-9_]+)")
        self.func_sub_pattern = re.compile(r"o\s+(Func|Sub)\s+([A-Za-z0-9_]+)")

    def parse_enum(self, file_path: Path) -> Dict[str, Any]:
        """Parses an enum_*.htm file into a structured dictionary."""
        html_content = read_html_file(file_path)

        soup = BeautifulSoup(html_content, "lxml")
        enum_data = {
            "type": "enum",
            "name": "",
            "description": "",
            "values": []
        }

        # Extract Enum Name from <h1>
        h1 = soup.find("h1")
        if h1:
            # e.g., <h1>CatPrismOrientation <font size=-1>(Enumeration)</font></h1>
            enum_data["name"] = h1.text.replace("(Enumeration)", "").strip()

        # Extract Description
        for b_tag in soup.find_all("b"):
            if b_tag.find("i"):
                enum_data["description"] = b_tag.text.strip()
                break

        # Extract Enum Values
        # Typically located in <dt><tt>ValueName</tt><dd>Value Description ...
        dts = soup.find_all("dt")
        for dt in dts:
            tt_val = dt.find("tt")
            if tt_val:
                val_name = tt_val.text.strip()
                if not val_name:
                    continue
                
                # The description is usually in the next <dd> sibling
                dd = dt.find_next_sibling("dd")
                val_desc = dd.text.strip() if dd else ""
                
                enum_data["values"].append({
                    "name": val_name,
                    "description": val_desc
                })

        # Fallback: parse C++/IDL-style <pre>enum EnumName { A, B, ... }</pre> blocks
        if not enum_data["values"]:
            for pre in soup.find_all("pre"):
                pre_text = pre.get_text("\n", strip=False)
                pre_text = re.sub(r"/\*.*?\*/", " ", pre_text, flags=re.S)
                pre_text = re.sub(r"//[^\r\n]*", " ", pre_text)
                m = re.search(r"\benum\s+([A-Za-z_]\w*)\s*\{(.*?)\}", pre_text, re.S | re.I)
                if not m:
                    continue
                parsed_name, body = m.group(1), m.group(2)
                if enum_data["name"] and parsed_name.lower() != enum_data["name"].lower():
                    continue
                if not enum_data["name"]:
                    enum_data["name"] = parsed_name
                for token in body.split(","):
                    item_raw = token.strip()
                    if not item_raw:
                        continue
                    explicit_val = None
                    if "=" in item_raw:
                        lhs, rhs = item_raw.split("=", 1)
                        member = lhs.strip()
                        try:
                            explicit_val = int(rhs.strip(), 0)
                        except ValueError:
                            explicit_val = None
                    else:
                        member = item_raw
                    if member and re.fullmatch(r"[A-Za-z_]\w*", member):
                        entry: Dict[str, Any] = {"name": member, "description": ""}
                        if explicit_val is not None:
                            entry["value"] = explicit_val
                        enum_data["values"].append(entry)
                if enum_data["values"]:
                    break

        return enum_data

    def parse_interface(self, file_path: Path) -> Dict[str, Any]:
        """Parses an interface_*.htm file into a structured dictionary."""
        html_content = read_html_file(file_path)
        soup = BeautifulSoup(html_content, "lxml")
        return self.parse_interface_soup(soup, framework=file_path.parent.name)

    def parse_interface_soup(self, soup: BeautifulSoup, framework: str = "") -> Dict[str, Any]:
        """Parses an already-constructed BeautifulSoup DOM for an interface_*.htm file."""
        interface_data = {
            "type": "interface",
            "name": "",
            "framework": framework,
            "inherits": "",  # Populated by builder.py using jsTree.js
            "description": "",
            "properties": [],
            "methods": []
        }

        # Extract Name from generatedFatherClass script block
        for script in soup.find_all("script"):
            if script.string:
                match = self.father_class_pattern.search(script.string)
                if match:
                    interface_data["name"] = match.group(2)
                    break

        if not interface_data["name"]:
            h1 = soup.find("h1")
            if h1:
                interface_data["name"] = h1.text.split("(")[0].strip()

        # Extract Description (summary in <b><i>...</i></b> plus Role/details up to <hr>)
        for b_tag in soup.find_all("b"):
            if b_tag.find("i"):
                intro_parts = [_clean_text(b_tag.get_text(" ", strip=True))]
                for sib in b_tag.next_siblings:
                    tag = getattr(sib, "name", None)
                    if tag in ("hr", "dl", "h2", "table"):
                        break
                    if tag is None:
                        t = _clean_text(str(sib))
                        if t:
                            intro_parts.append(t)
                    elif tag not in ("script", "br"):
                        t = _clean_text(sib.get_text(" ", strip=True))
                        if t:
                            intro_parts.append(t)
                interface_data["description"] = _clean_text(" ".join(intro_parts))
                break

        # Extract Members (Properties and Methods)
        # We iterate over all <table> tags which represent a Property/Func/Sub signature
        tables = soup.find_all("table")
        for table in tables:
            tr = table.find("tr")
            if not tr:
                continue

            text_content = tr.text.strip()

            # Check for Property
            prop_match = self.property_pattern.search(text_content)
            if prop_match:
                prop_name = prop_match.group(1)
                is_readonly = "(read only)" in table.text.lower()
                prop_type = _extract_return_type_from_table(table, default_type="Any")

                member_doc = _extract_member_doc(table)
                interface_data["properties"].append({
                    "name": prop_name,
                    "type": prop_type,
                    "readonly": is_readonly,
                    "description": member_doc["description"],
                })
                continue

            # Check for Func or Sub
            func_match = self.func_sub_pattern.search(text_content)
            if func_match:
                func_type = func_match.group(1)  # Func or Sub
                func_name = func_match.group(2)

                return_type = "void" if func_type == "Sub" else _extract_return_type_from_table(table, default_type="Any")

                member_doc = _extract_member_doc(table)

                # Extract Parameters (iterate over all <tt> tags within the method's table)
                params = []
                tts = table.find_all("tt")
                prev_tt = None
                for tt in tts:
                    p_name = tt.text.strip()
                    p_type, sig_dir = _extract_param_sig_details(tt, prev_tt)
                    prev_tt = tt

                    p_entry: Dict[str, Any] = {
                        "name": p_name,
                        "type": p_type,
                    }
                    direction = sig_dir or member_doc["param_directions"].get(p_name)
                    if direction:
                        p_entry["direction"] = direction
                    if p_name in member_doc["param_docs"]:
                        p_entry["description"] = member_doc["param_docs"][p_name]
                    params.append(p_entry)

                interface_data["methods"].append({
                    "name": func_name,
                    "return_type": return_type,
                    "params": params,
                    "description": member_doc["description"],
                    "returns_desc": member_doc["returns_desc"],
                })

        return interface_data

if __name__ == "__main__":
    import argparse
    import json
    
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    
    parser = argparse.ArgumentParser(description="Test HTML Parser on a specific file")
    parser.add_argument("file", type=str, help="Path to the .htm file to parse")
    args = parser.parse_args()
    
    html_parser = CatiaHtmlParser()
    target_path = Path(args.file)
    
    if target_path.name.startswith("enum_"):
        res = html_parser.parse_enum(target_path)
    else:
        res = html_parser.parse_interface(target_path)
        
    print(json.dumps(res, indent=2, ensure_ascii=False))
