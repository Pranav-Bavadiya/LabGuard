"""K-gram generation, deterministic hashing, and the Winnowing algorithm
(Part 5B.3 / 5B.4 / 5B.5).

``t = k + w - 1`` is the guaranteed matching-substring length for identical
normalized token sequences under standard Winnowing — this module does not
claim that guarantee extends to arbitrary modifications; it is purely a
property of unmodified, identical runs.
"""

from __future__ import annotations

import hashlib
from collections import deque
from dataclasses import dataclass

from .tokenizer import Token

DEFAULT_K = 15
DEFAULT_W = 4


@dataclass
class KGram:
    tokens: list[Token]
    start_byte: int
    end_byte: int
    hash_digest: str
    hash_int: int


def generate_kgrams(tokens: list[Token], k: int = DEFAULT_K) -> list[KGram]:
    """Generate overlapping k-grams of normalized tokens.

    For a token sequence of length n: number of k-grams = max(0, n - k + 1).
    Never raises on short sequences — simply returns an empty list.
    """
    n = len(tokens)
    if n == 0 or k <= 0 or n < k:
        return []

    kgrams: list[KGram] = []
    for start in range(0, n - k + 1):
        window = tokens[start:start + k]
        signature = "\x1f".join(t.normalized for t in window)
        digest = hashlib.sha256(signature.encode("utf-8")).hexdigest()
        kgrams.append(
            KGram(
                tokens=window,
                start_byte=window[0].start_byte,
                end_byte=window[-1].end_byte,
                hash_digest=digest,
                # Stable 63-bit int derived from the digest, deterministic
                # across runs/machines (same normalized k-gram -> same hash,
                # always — Part 5B.4).
                hash_int=int(digest[:16], 16),
            )
        )
    return kgrams


@dataclass
class Fingerprint:
    hash_digest: str
    hash_int: int
    kgram_index: int  # index into the kgrams list this fingerprint was chosen from
    start_byte: int
    end_byte: int


def winnow(kgrams: list[KGram], w: int = DEFAULT_W) -> list[Fingerprint]:
    """Standard Winnowing over a sequence of k-gram hashes.

    Uses the rightmost-minimum tie-breaking convention: when a sliding
    window of ``w`` consecutive hashes has more than one minimal value, the
    rightmost (most recent) occurrence is selected. Consecutive duplicate
    selections (the same k-gram position chosen by adjacent windows) are
    only recorded once.

    Runs in O(n) via a monotonic deque rather than O(n*w) — important once
    a submission has thousands of k-grams (Part 14 performance notes).
    """
    n = len(kgrams)
    if n == 0 or w <= 0:
        return []

    if n < w:
        # Degenerate case: fewer k-grams than the window size -> one window
        # covering everything, rightmost minimum wins.
        min_val = min(kg.hash_int for kg in kgrams)
        rightmost_idx = max(i for i, kg in enumerate(kgrams) if kg.hash_int == min_val)
        kg = kgrams[rightmost_idx]
        return [
            Fingerprint(
                hash_digest=kg.hash_digest, hash_int=kg.hash_int,
                kgram_index=rightmost_idx, start_byte=kg.start_byte, end_byte=kg.end_byte,
            )
        ]

    dq: deque[int] = deque()  # indices into kgrams, hash values non-decreasing front->back
    fingerprints: list[Fingerprint] = []
    last_selected: int | None = None

    for i in range(n):
        # Evict from the back any index whose value is >= the new value so
        # that, among equal values, the most-recently-seen (rightmost)
        # index is the one kept — this is what implements rightmost-min.
        while dq and kgrams[dq[-1]].hash_int >= kgrams[i].hash_int:
            dq.pop()
        dq.append(i)

        while dq[0] <= i - w:
            dq.popleft()

        if i >= w - 1:
            pos = dq[0]
            if pos != last_selected:
                kg = kgrams[pos]
                fingerprints.append(
                    Fingerprint(
                        hash_digest=kg.hash_digest, hash_int=kg.hash_int,
                        kgram_index=pos, start_byte=kg.start_byte, end_byte=kg.end_byte,
                    )
                )
                last_selected = pos

    return fingerprints


__all__ = ["KGram", "Fingerprint", "generate_kgrams", "winnow", "DEFAULT_K", "DEFAULT_W"]
