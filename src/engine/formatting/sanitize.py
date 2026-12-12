"""
Text sanitization, CHM truncation cleanup, and code-language detection utilities.
"""

from __future__ import annotations

import re

_TRUNCATED_TAIL_RE = re.compile(
    r"(?:\s*\(\s*see(?:\s+also)?|\s+The\s+created\s+[a-z]+|\s+For\s+more\s+information,?\s*see)\s*$",
    re.IGNORECASE,
)
_INLINE_EXAMPLE_RE = re.compile(
    r"(?:^|(?<=[\.\!\?])\s*|\n\s*)Example(?:\s*:|\s+(?:This|The|Sub|Dim|Set)\b).*$",
    re.DOTALL,
)
_WS_RE = re.compile(r"\s+")


def sanitize_doc_text(
    text: str,
    *,
    strip_example: bool = False,
    max_chars: int = 0,
) -> str:
    """
    Clean broken CHM HTML text artifacts (e.g. dangling '(see' from malformed <a> tags)
    and optionally strip verbose inline VB examples or cap length cleanly.
    """
    if not text:
        return ""
    s = _WS_RE.sub(" ", text).strip()
    if strip_example:
        s = _INLINE_EXAMPLE_RE.sub("", s).strip()
    s = _TRUNCATED_TAIL_RE.sub("", s).strip()
    # Close dangling unmatched '(' created by truncated CHM link blocks
    if s.endswith("("):
        s = s[:-1].rstrip()
    if max_chars > 0 and len(s) > max_chars:
        cut = s[:max_chars].rsplit(" ", 1)[0].rstrip(" ,;:")
        s = f"{cut}..." if cut else s[:max_chars]
    return s


def _guess_code_lang(code: str) -> str:
    """Heuristically identify VBScript vs Python snippets for Markdown code fences."""
    low = (code or "").lower()
    if any(tok in low for tok in ("sub catmain", "dim ", "set ", "end sub", "msgbox ")):
        return "vbscript"
    if any(tok in low for tok in ("import ", "def ", "win32com", "catia.", "print(")):
        return "python"
    return ""


__all__ = [
    "_TRUNCATED_TAIL_RE",
    "_INLINE_EXAMPLE_RE",
    "_WS_RE",
    "sanitize_doc_text",
    "_guess_code_lang",
]
