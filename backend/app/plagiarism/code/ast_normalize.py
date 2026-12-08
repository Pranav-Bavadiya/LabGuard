"""AST normalization.

Produces a language-agnostic ``NormalizedNode`` tree from a tree-sitter
parse tree:

- Identifiers are canonicalized to ``ID_<n>`` by order of first appearance
  *within that file* (deterministic, scope-naive but consistent) so that
  variable/function renaming does not defeat structural comparison.
- Numeric/string/char literals are normalized to a type category
  (``LIT_NUM`` / ``LIT_STR`` / ``LIT_CHAR``) — the original value is kept on
  the node for cases that need it, but never participates in the structural
  signature, per Part 5A.2 ("consider normalization into type categories").
- Comments are dropped from the structural signature entirely (they must
  not affect structural comparison) but are never required for correctness
  elsewhere.
- Everything else — keywords, operators, punctuation, control-flow
  constructs — is kept completely untouched: tree-sitter represents these
  as their own (unnamed) node whose ``type`` IS the literal text (e.g. a
  ``+`` node, a ``for`` node), so ``+`` vs ``-``, ``==`` vs ``=``, ``&&`` vs
  ``||``, and ``for``/``while``/``if`` are distinguishable by construction
  (Part 18, rule 11) — nothing here collapses them into one generic token.

Normalization is deterministic: the same source always yields the same
normalized tree and the same identifier canonicalization.
"""

from __future__ import annotations

from dataclasses import dataclass, field

IDENTIFIER_NODE_TYPES = {
    "identifier", "property_identifier", "field_identifier", "type_identifier",
    "shorthand_property_identifier", "shorthand_property_identifier_pattern",
    "name", "simple_identifier", "variable_name",
}

NUMERIC_LITERAL_NODE_TYPES = {
    "integer", "float", "number", "numeric_literal", "decimal_integer_literal",
    "hex_integer_literal", "octal_integer_literal", "int_literal", "float_literal",
}

STRING_LITERAL_NODE_TYPES = {
    "string", "string_literal", "interpreted_string_literal", "raw_string_literal",
    "string_fragment",
}

CHAR_LITERAL_NODE_TYPES = {"char_literal", "character_literal"}

COMMENT_NODE_TYPES = {"comment", "line_comment", "block_comment"}

# Identifier canonicalization resets at each of these boundaries rather than
# running once globally over the whole file. Without this, two copies of the
# *same* function embedded at different positions in two otherwise-different
# files get misaligned canonical IDs purely because unrelated code before
# them introduced a different number of identifiers first -- which would
# defeat partial-copying detection (Part 16.2 Test H). This is a deliberately
# modest, practical stand-in for full scope-aware binding resolution (Part
# 5A.2 "prefer scope-aware canonicalization"): it is not a real symbol table,
# but it keeps each function/class's own identifiers self-consistent
# regardless of where that function sits in the surrounding file.
SCOPE_BOUNDARY_NODE_TYPES = {
    "function_definition", "function_declaration", "method_declaration",
    "class_definition", "class_declaration", "function_item", "lambda",
}

LIT_NUM = "LIT_NUM"
LIT_STR = "LIT_STR"
LIT_CHAR = "LIT_CHAR"


@dataclass
class NormalizedNode:
    type: str
    original_type: str
    start_byte: int
    end_byte: int
    children: list["NormalizedNode"] = field(default_factory=list)
    value: str | None = None  # populated for literals/identifiers only

    @property
    def is_leaf(self) -> bool:
        return not self.children


class ASTNormalizer:
    """Normalizes one tree-sitter tree. Identifier canonicalization is
    scoped to a single ``normalize()`` call (i.e. one file/segment)."""

    def normalize(self, root_node, source_bytes: bytes) -> NormalizedNode:
        self._scope_stack: list[dict[str, str]] = [{}]
        self._source = source_bytes
        return self._walk(root_node)

    def _text(self, node) -> str:
        return self._source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")

    def _canon_identifier(self, text: str) -> str:
        scope = self._scope_stack[-1]
        if text not in scope:
            scope[text] = f"ID_{len(scope)}"
        return scope[text]

    def _walk(self, node) -> NormalizedNode | None:
        if node.type in COMMENT_NODE_TYPES:
            return None

        is_scope_boundary = node.type in SCOPE_BOUNDARY_NODE_TYPES
        if is_scope_boundary:
            self._scope_stack.append({})

        try:
            return self._walk_inner(node)
        finally:
            if is_scope_boundary:
                self._scope_stack.pop()

    def _walk_inner(self, node) -> NormalizedNode | None:
        if node.is_named and not node.children:
            if node.type in IDENTIFIER_NODE_TYPES:
                text = self._text(node)
                return NormalizedNode(
                    type=self._canon_identifier(text),
                    original_type=node.type,
                    start_byte=node.start_byte,
                    end_byte=node.end_byte,
                    value=text,
                )
            if node.type in NUMERIC_LITERAL_NODE_TYPES:
                return NormalizedNode(
                    type=LIT_NUM, original_type=node.type,
                    start_byte=node.start_byte, end_byte=node.end_byte,
                    value=self._text(node),
                )
            if node.type in STRING_LITERAL_NODE_TYPES:
                return NormalizedNode(
                    type=LIT_STR, original_type=node.type,
                    start_byte=node.start_byte, end_byte=node.end_byte,
                    value=self._text(node),
                )
            if node.type in CHAR_LITERAL_NODE_TYPES:
                return NormalizedNode(
                    type=LIT_CHAR, original_type=node.type,
                    start_byte=node.start_byte, end_byte=node.end_byte,
                    value=self._text(node),
                )

        children: list[NormalizedNode] = []
        for child in node.children:
            normalized_child = self._walk(child)
            if normalized_child is not None:
                children.append(normalized_child)

        return NormalizedNode(
            type=node.type,
            original_type=node.type,
            start_byte=node.start_byte,
            end_byte=node.end_byte,
            children=children,
        )


__all__ = ["ASTNormalizer", "NormalizedNode", "LIT_NUM", "LIT_STR", "LIT_CHAR"]
