"""Language detection and the tree-sitter parser abstraction.

Every supported language goes through tree-sitter — there is no
Python-``ast``-only special case and no per-language hand-rolled parser.
``tree_sitter_language_pack`` ships prebuilt grammars for ~370 languages, so
in practice "support a language" means "tree-sitter-language-pack knows its
grammar name and we have an extension/fence-alias mapping to it".

Everything here is deterministic: the same source + language always
produces the same tree and the same error ratio.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

try:
    from tree_sitter_language_pack import get_language as _ts_get_language
    from tree_sitter_language_pack import get_parser as _ts_get_parser

    TREE_SITTER_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only when dependency missing
    TREE_SITTER_AVAILABLE = False
    _ts_get_language = None  # type: ignore[assignment]
    _ts_get_parser = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# Extension -> tree-sitter-language-pack grammar name.
EXTENSION_LANGUAGE_MAP: dict[str, str] = {
    ".py": "python",
    ".pyw": "python",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".hxx": "cpp",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
    ".rb": "ruby",
    ".php": "php",
    ".cs": "c_sharp",
    ".rs": "rust",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".swift": "swift",
    ".scala": "scala",
    ".sql": "sql",
    ".sh": "bash",
    ".bash": "bash",
    ".m": "matlab",
    ".lua": "lua",
    ".r": "r",
    ".pl": "perl",
    ".hs": "haskell",
    ".ml": "ocaml",
}

# Fence-info-string (```python, ```py, ```js, ...) -> grammar name.
FENCE_LANGUAGE_ALIASES: dict[str, str] = {
    "python": "python", "py": "python", "py3": "python",
    "java": "java",
    "c": "c",
    "cpp": "cpp", "c++": "cpp", "cxx": "cpp",
    "javascript": "javascript", "js": "javascript", "node": "javascript",
    "typescript": "typescript", "ts": "typescript",
    "tsx": "tsx",
    "jsx": "javascript",
    "go": "go", "golang": "go",
    "ruby": "ruby", "rb": "ruby",
    "php": "php",
    "csharp": "c_sharp", "c#": "c_sharp", "cs": "c_sharp",
    "rust": "rust", "rs": "rust",
    "kotlin": "kotlin", "kt": "kotlin",
    "swift": "swift",
    "scala": "scala",
    "sql": "sql",
    "sh": "bash", "bash": "bash", "shell": "bash",
    "lua": "lua",
    "r": "r",
    "perl": "perl", "pl": "perl",
    "haskell": "haskell", "hs": "haskell",
    "ocaml": "ocaml", "ml": "ocaml",
}

# Languages a heuristic ("is this unlabeled block actually source code, and
# in which language") is allowed to try, in priority order. Kept short and
# deliberate: broadening this list raises false-positive risk in Part 3
# classification without much real-world benefit.
HEURISTIC_CANDIDATE_LANGUAGES: list[str] = [
    "python", "java", "cpp", "c", "javascript", "typescript", "go", "rust",
]


class UnsupportedLanguageError(Exception):
    """Raised when a language has no tree-sitter grammar available."""


@dataclass(frozen=True)
class ParseOutcome:
    language: str
    tree: object  # tree_sitter.Tree
    source_bytes: bytes
    error_ratio: float
    node_count: int
    error_count: int
    has_syntax_errors: bool


_parser_cache: dict[str, object] = {}
_cache_lock = threading.Lock()

# Grammar names differ between tree-sitter-language-pack releases (e.g.
# "c_sharp" in 0.x vs "csharp" in 1.x). Tried in order when the canonical
# name is rejected, so ``.cs`` files keep working across pack versions.
_GRAMMAR_NAME_FALLBACKS: dict[str, tuple[str, ...]] = {
    "c_sharp": ("csharp",),
    "csharp": ("c_sharp",),
}


def is_tree_sitter_available() -> bool:
    return TREE_SITTER_AVAILABLE


def detect_language_from_extension(filename: str) -> Optional[str]:
    ext = Path(filename).suffix.lower()
    return EXTENSION_LANGUAGE_MAP.get(ext)


def detect_language_from_fence_info(info_string: str) -> Optional[str]:
    if not info_string:
        return None
    key = info_string.strip().split()[0].lower()
    return FENCE_LANGUAGE_ALIASES.get(key)


def supported_languages() -> set[str]:
    return set(EXTENSION_LANGUAGE_MAP.values()) | set(FENCE_LANGUAGE_ALIASES.values())


def get_ts_parser(language: str):
    """Return a cached tree-sitter Parser for ``language``.

    Raises UnsupportedLanguageError (never silently falls back) when the
    grammar pack cannot provide the language.
    """
    if not TREE_SITTER_AVAILABLE:
        raise UnsupportedLanguageError(
            "tree-sitter-language-pack is not installed; cannot parse any language"
        )

    with _cache_lock:
        cached = _parser_cache.get(language)
        if cached is not None:
            return cached

    parser = None
    last_exc: Exception | None = None
    for grammar_name in (language, *_GRAMMAR_NAME_FALLBACKS.get(language, ())):
        try:
            parser = _ts_get_parser(grammar_name)
            break
        except Exception as exc:  # noqa: BLE001 - grammar pack raises various errors
            last_exc = exc
    if parser is None:
        raise UnsupportedLanguageError(
            f"No tree-sitter grammar available for language '{language}': {last_exc}"
        ) from last_exc

    with _cache_lock:
        _parser_cache[language] = parser
    return parser


def _count_nodes_and_errors(node) -> tuple[int, int]:
    """Walk the tree counting total nodes and ERROR/MISSING nodes."""
    total = 0
    errors = 0
    stack = [node]
    while stack:
        n = stack.pop()
        total += 1
        if n.is_error or n.has_error and n.type == "ERROR":
            errors += 1
        elif n.type == "ERROR":
            errors += 1
        if getattr(n, "is_missing", False):
            errors += 1
        stack.extend(n.children)
    return total, errors


def parse_source(source: str, language: str) -> ParseOutcome:
    """Parse ``source`` as ``language`` with tree-sitter.

    Always returns a ParseOutcome (tree-sitter never throws on malformed
    input — it produces ERROR nodes instead), so this function reports parse
    quality via ``error_ratio`` rather than raising, except when the
    language itself is unsupported.
    """
    parser = get_ts_parser(language)
    source_bytes = source.encode("utf-8", errors="replace")
    tree = parser.parse(source_bytes)
    total, errors = _count_nodes_and_errors(tree.root_node)
    error_ratio = (errors / total) if total else 1.0
    return ParseOutcome(
        language=language,
        tree=tree,
        source_bytes=source_bytes,
        error_ratio=error_ratio,
        node_count=total,
        error_count=errors,
        has_syntax_errors=tree.root_node.has_error,
    )


# Node types that indicate genuine program *structure* rather than a bare
# sequence of identifiers (which many grammars will happily "parse" as a
# sequence of expression statements with zero error nodes). Requiring a
# minimum count of these makes the heuristic conservative: prose should
# never satisfy it, per Part 3.2 ("classification must be conservative").
#
# Deliberately EXCLUDES binary_expression/binary_operator: ordinary English
# sentences routinely contain words that double as operators in some
# grammar's keyword set ("in", "is", "as", "or"), and a permissive grammar
# (JavaScript especially) will happily parse "used in the lab and its
# analysis" as a binary expression with zero/near-zero error nodes. Only
# node types that require real punctuation/structure around a keyword
# (parens, colons, braces) are trustworthy signals here.
_STRUCTURAL_NODE_TYPES: set[str] = {
    "function_definition", "function_declaration", "method_declaration",
    "class_definition", "class_declaration",
    "if_statement", "for_statement", "while_statement", "do_statement",
    "call_expression", "call", "method_invocation",
    "assignment_expression", "assignment", "variable_declaration",
    "import_statement", "import_from_statement", "preproc_include",
    "return_statement",
}
_MIN_STRUCTURAL_SIGNALS = 2
_MAX_HEURISTIC_ERROR_RATIO = 0.05


def _structural_signal_count(node) -> int:
    count = 0
    stack = [node]
    while stack:
        n = stack.pop()
        if n.type in _STRUCTURAL_NODE_TYPES:
            count += 1
        stack.extend(n.children)
    return count


def structural_signal_count(outcome: ParseOutcome) -> int:
    """Number of genuine program-structure nodes (functions, loops, calls,
    assignments, imports, ...) in a parse tree. Public wrapper used by the
    PDF code/text classifier's parser-validation step."""
    return _structural_signal_count(outcome.tree.root_node)


def best_effort_detect_language(
    source: str, candidates: Optional[list[str]] = None
) -> tuple[Optional[str], Optional[ParseOutcome]]:
    """Try parsing ``source`` against a short list of candidate languages and
    return the one with the lowest syntax-error ratio, for use ONLY when no
    extension/fence-info signal is available (Part 3.2 heuristic path).

    Returns (None, None) if no candidate both (a) parses with a low error
    ratio AND (b) exhibits real program structure (function/if/for/call/...),
    so that ordinary prose is never misclassified as code just because some
    permissive grammar happened to accept it as a token sequence.
    """
    if not TREE_SITTER_AVAILABLE:
        return None, None

    scored: list[tuple[float, int, str, ParseOutcome]] = []
    for lang in candidates or HEURISTIC_CANDIDATE_LANGUAGES:
        try:
            outcome = parse_source(source, lang)
        except UnsupportedLanguageError:
            continue
        if outcome.error_ratio > _MAX_HEURISTIC_ERROR_RATIO:
            continue
        signals = _structural_signal_count(outcome.tree.root_node)
        if signals < _MIN_STRUCTURAL_SIGNALS:
            continue
        scored.append((outcome.error_ratio, -signals, lang, outcome))

    if not scored:
        return None, None

    scored.sort(key=lambda t: (t[0], t[1]))
    _, _, best_lang, best_outcome = scored[0]
    return best_lang, best_outcome


__all__ = [
    "UnsupportedLanguageError",
    "ParseOutcome",
    "is_tree_sitter_available",
    "detect_language_from_extension",
    "detect_language_from_fence_info",
    "supported_languages",
    "get_ts_parser",
    "parse_source",
    "structural_signal_count",
    "best_effort_detect_language",
    "EXTENSION_LANGUAGE_MAP",
    "FENCE_LANGUAGE_ALIASES",
    "HEURISTIC_CANDIDATE_LANGUAGES",
]
