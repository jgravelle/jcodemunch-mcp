"""Parser package for extracting symbols from source code."""

from .symbols import Symbol, make_symbol_id, compute_content_hash
from .languages import LanguageSpec, LANGUAGE_REGISTRY, LANGUAGE_EXTENSIONS, PYTHON_SPEC, get_language_for_path
from .extractor import CallCollectionUnavailable, collect_file_call_names, parse_file
from .parse_cache import cached_parse_file
from .hierarchy import SymbolNode, build_symbol_tree, flatten_tree

__all__ = [
    "Symbol",
    "make_symbol_id",
    "compute_content_hash",
    "LanguageSpec",
    "LANGUAGE_REGISTRY",
    "LANGUAGE_EXTENSIONS",
    "PYTHON_SPEC",
    "get_language_for_path",
    "parse_file",
    "collect_file_call_names",
    "CallCollectionUnavailable",
    "cached_parse_file",
    "SymbolNode",
    "build_symbol_tree",
    "flatten_tree",
]
