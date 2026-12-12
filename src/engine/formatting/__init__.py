"""
Modular Output Formatting, Sanitization & Token-Efficiency Package for CATalyst.
"""

from __future__ import annotations

from .api_cards import (
    _append_code_entries,
    _append_kv_bar,
    _card_error_or_none,
    _format_match_count,
    format_enum_card,
    format_interface_card,
    format_interface_chain_card,
    format_member_signature,
    format_recipes_card,
    format_script_verification_card,
    format_search_api_card,
    format_search_syntax_card,
    format_session_info_card,
    format_usecases_card,
)
from .docs_cards import (
    _append_compact_list,
    _append_doc_assets,
    _format_nonzero_assets_line,
    _normalize_warning_lines,
    _strip_duplicate_leading_h1,
    format_doc_page_card,
    format_search_docs_card,
    format_search_samples_card,
    format_search_settings_card,
)
from .json_codec import (
    OUTPUT_FORMAT_ALIASES,
    VALID_OUTPUT_FORMATS,
    dump_compact_json,
    dump_pretty_json,
    format_mcp_output,
    resolve_output_format,
    strip_redundant_fields,
)
from .sanitize import (
    _INLINE_EXAMPLE_RE,
    _TRUNCATED_TAIL_RE,
    _WS_RE,
    _guess_code_lang,
    sanitize_doc_text,
)

__all__ = [
    "OUTPUT_FORMAT_ALIASES",
    "VALID_OUTPUT_FORMATS",
    "_TRUNCATED_TAIL_RE",
    "_INLINE_EXAMPLE_RE",
    "_WS_RE",
    "sanitize_doc_text",
    "strip_redundant_fields",
    "resolve_output_format",
    "dump_compact_json",
    "dump_pretty_json",
    "format_mcp_output",
    "format_member_signature",
    "_format_match_count",
    "format_interface_card",
    "_card_error_or_none",
    "_guess_code_lang",
    "_append_kv_bar",
    "_append_code_entries",
    "_append_compact_list",
    "_normalize_warning_lines",
    "_strip_duplicate_leading_h1",
    "_append_doc_assets",
    "_format_nonzero_assets_line",
    "format_doc_page_card",
    "format_usecases_card",
    "format_recipes_card",
    "format_enum_card",
    "format_search_syntax_card",
    "format_search_docs_card",
    "format_search_api_card",
    "format_search_settings_card",
    "format_search_samples_card",
    "format_script_verification_card",
    "format_session_info_card",
    "format_interface_chain_card",
]
