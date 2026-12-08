"""Language-aware tokenization and normalization for the token
fingerprinting pipeline (Part 5B.1 / 5B.2).

Tokens come from tree-sitter's own lexer/parser output (every leaf node of
the parse tree, in source order) rather than a whitespace split, so
keywords, identifiers, operators, numeric/string/char literals, and
punctuation are all correctly distinguished per-language without writing a
bespoke lexer for each of the ~370 languages tree-sitter-language-pack
supports.

Normalization mirrors ``ast_normalize`` so the same source produces
consistent canonical identifiers across both pipelines:

- identifiers -> ``ID_<n>`` by order of first appearance in the file
- numeric/string/char literals -> a type category token
- comments -> dropped entirely (do not affect the token sequence)
- keywords, operators, punctuation -> preserved verbatim (never collapsed
  into one generic token, so ``+``/``-``, ``==``/``=``, ``&&``/``||`` all
  stay distinguishable)
"""

from __future__ import annotations

from dataclasses import dataclass

from .ast_normalize import (
    CHAR_LITERAL_NODE_TYPES,
    COMMENT_NODE_TYPES,
    IDENTIFIER_NODE_TYPES,
    LIT_CHAR,
    LIT_NUM,
    LIT_STR,
    NUMERIC_LITERAL_NODE_TYPES,
    SCOPE_BOUNDARY_NODE_TYPES,
    STRING_LITERAL_NODE_TYPES,
)
from .languages import ParseOutcome, UnsupportedLanguageError, parse_source


@dataclass
class Token:
    normalized: str       # canonical token used for k-grams/hashing
    original_type: str    # raw tree-sitter node type
    start_byte: int
    end_byte: int


def _walk_tokens(node, source_bytes: bytes, scope_stack: list, out: list) -> None:
    if node.type in COMMENT_NODE_TYPES:
        return

    is_scope_boundary = node.type in SCOPE_BOUNDARY_NODE_TYPES
    if is_scope_boundary:
        scope_stack.append({})

    if not node.children:
        text = source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")
        if text:
            if node.type in IDENTIFIER_NODE_TYPES:
                scope = scope_stack[-1]
                if text not in scope:
                    scope[text] = f"ID_{len(scope)}"
                normalized = scope[text]
            elif node.type in NUMERIC_LITERAL_NODE_TYPES:
                normalized = LIT_NUM
            elif node.type in STRING_LITERAL_NODE_TYPES:
                normalized = LIT_STR
            elif node.type in CHAR_LITERAL_NODE_TYPES:
                normalized = LIT_CHAR
            else:
                # Keyword, operator, or punctuation: kept exactly as written.
                normalized = text
            out.append(
                Token(
                    normalized=normalized, original_type=node.type,
                    start_byte=node.start_byte, end_byte=node.end_byte,
                )
            )
    else:
        for child in node.children:
            _walk_tokens(child, source_bytes, scope_stack, out)

    if is_scope_boundary:
        scope_stack.pop()


def tokenize_source(outcome: ParseOutcome) -> list[Token]:
    """Tokenize an already-parsed source (see ``languages.parse_source``).

    Identifier canonicalization is scope-scoped the same way
    ``ast_normalize.ASTNormalizer`` is, so both pipelines agree on what
    "the same identifier" means.
    """
    tokens: list[Token] = []
    _walk_tokens(outcome.tree.root_node, outcome.source_bytes, [{}], tokens)
    return tokens


def tokenize(source: str, language: str) -> list[Token]:
    """Convenience wrapper: parse + tokenize in one call.

    Raises ``UnsupportedLanguageError`` if the language has no grammar.
    """
    outcome = parse_source(source, language)
    return tokenize_source(outcome)


__all__ = ["Token", "tokenize", "tokenize_source"]
