"""AST feature extraction.

Extracts multiple, independent feature families from a normalized AST
(Part 5A.3) rather than relying on generic node-type counts alone:

  A. Node-type histogram.
  B. Parent-child relationship pairs.
  C. Subtree fingerprints — a SHA-256 digest of every subtree with at least
     ``min_subtree_nodes`` nodes, carrying its node count and byte span so
     matches can be mapped back to source positions (Part 5A.3.C / 5A.6).
  D. Ordered structural pattern — the full preorder type sequence.
  E. Structural statistics — total node count and max depth.

Everything here is exact: a subtree fingerprint is a SHA-256 digest of its
full normalized textual signature, not a MinHash sketch, so "the same
fingerprint" means "the same normalized subtree" (modulo the astronomically
small chance of a SHA-256 collision) rather than an approximate estimate.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from dataclasses import dataclass, field

from .ast_normalize import NormalizedNode

DEFAULT_MIN_SUBTREE_NODES = 4


@dataclass
class SubtreeFingerprint:
    digest: str
    node_count: int
    start_byte: int
    end_byte: int


@dataclass
class ASTFeatures:
    node_type_histogram: Counter
    parent_child_pairs: Counter
    subtree_fingerprints: list[SubtreeFingerprint]
    preorder_type_sequence: list[str]
    total_nodes: int
    max_depth: int


def _stable_digest(signature: str) -> str:
    return hashlib.sha256(signature.encode("utf-8")).hexdigest()


def extract_features(
    root: NormalizedNode, min_subtree_nodes: int = DEFAULT_MIN_SUBTREE_NODES
) -> ASTFeatures:
    histogram: Counter = Counter()
    pairs: Counter = Counter()
    fingerprints: list[SubtreeFingerprint] = []
    preorder: list[str] = []
    depth_tracker = {"max": 0}

    def visit(node: NormalizedNode, depth: int, parent_type: str | None) -> tuple[str, int]:
        depth_tracker["max"] = max(depth_tracker["max"], depth)
        histogram[node.type] += 1
        preorder.append(node.type)
        if parent_type is not None:
            pairs[(parent_type, node.type)] += 1

        child_signatures: list[str] = []
        count = 1
        for child in node.children:
            child_sig, child_count = visit(child, depth + 1, node.type)
            child_signatures.append(child_sig)
            count += child_count

        signature = f"{node.type}({','.join(child_signatures)})"
        if count >= min_subtree_nodes:
            fingerprints.append(
                SubtreeFingerprint(
                    digest=_stable_digest(signature),
                    node_count=count,
                    start_byte=node.start_byte,
                    end_byte=node.end_byte,
                )
            )
        return signature, count

    _, total = visit(root, 0, None)

    return ASTFeatures(
        node_type_histogram=histogram,
        parent_child_pairs=pairs,
        subtree_fingerprints=fingerprints,
        preorder_type_sequence=preorder,
        total_nodes=total,
        max_depth=depth_tracker["max"],
    )


__all__ = [
    "SubtreeFingerprint",
    "ASTFeatures",
    "extract_features",
    "DEFAULT_MIN_SUBTREE_NODES",
]
