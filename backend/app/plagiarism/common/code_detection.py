"""Evidence for "is this block of extracted document text source code?"

Used ONLY by the PDF classifier (``pdf_segmentation``). Ordinary files are
routed by extension and notebooks by cell type, so neither ever reaches
this module.

Three layers, cheapest first, so expensive work only happens for blocks
that already look like code:

1. ``line_code_score`` -- per-line structural evidence (definitions,
   control flow, imports, declarations/assignments, calls, braces and
   semicolons, operator density, identifier shapes) MINUS prose evidence
   (sentence-shaped word runs, stopword density, sentence punctuation).
   A paragraph is never called code just because it contains "if", "for",
   "class" or "return": those words only count inside code-shaped syntax.
2. ``rank_language_candidates`` -- per-language keyword/syntax signatures
   give a short, ranked candidate list for a candidate block.
3. ``validate_code_block`` -- tree-sitter parses the block ONLY for those
   few candidates, reporting the parse-error ratio and the number of real
   program-structure nodes. Parse errors lower confidence but never veto
   code on their own (student snippets are often incomplete).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from ..code.languages import (
    UnsupportedLanguageError,
    is_tree_sitter_available,
    parse_source,
    structural_signal_count,
)

# ---------------------------------------------------------------------------
# Layer 1: line-level structure
# ---------------------------------------------------------------------------

STRONG_LINE_SCORE = 2.0  # a line at/above this can seed a code region
COMPATIBLE_LINE_SCORE = 0.3  # code-compatible: may extend a region, never seed one
PROSE_LINE_SCORE = -1.0  # at/below this a line reads as natural language

_C_TYPES = (
    r"(?:void|int|long|short|float|double|char|bool|boolean|byte|auto|size_t|"
    r"string|String|unsigned|signed|std::\w+(?:<[^>]*>)?|vector<[^>]*>|"
    r"(?:List|ArrayList|Map|HashMap|Set|HashSet)<[^>]*>|Integer|Object)"
)

# (pattern, score). The strongest matching pattern counts (not the sum), so
# one line can't be over-counted by several overlapping patterns.
_STRONG_PATTERNS: list[tuple[re.Pattern[str], float]] = [
    (re.compile(p), s)
    for p, s in [
        # --- definitions ---
        (r"^(async\s+)?def\s+\w+\s*\(.*\)\s*(->\s*.+)?:\s*(#.*)?$", 3.0),
        (r"^class\s+\w+\s*(\(.*\))?\s*:\s*$", 3.0),
        (r"^(export\s+)?(default\s+)?(async\s+)?function\b\s*\*?\s*\w*\s*\(", 3.0),
        (r"^(pub(\([\w:]+\))?\s+)?(async\s+)?fn\s+\w+\s*[<(]", 3.0),
        (r"^func\s+(\([^)]*\)\s*)?\w+\s*\(", 3.0),
        (r"^fun\s+[\w.]+\s*\(", 3.0),
        (r"^template\s*<", 3.0),
        (r"^((static|inline|virtual|extern|const|constexpr|explicit|unsigned|signed|final)\s+)*"
         + _C_TYPES + r"\s*[\*&]*\s+[\*&]*[A-Za-z_][\w:]*\s*\(.*\)\s*(const)?\s*(override)?\s*\{?\s*;?$", 3.0),
        (r"^(public|private|protected|internal)\s+.*\w+\s*\(.*\)\s*(throws\s+[\w., ]+)?\s*\{?\s*$", 2.5),
        (r"^((public|private|protected|internal|abstract|final|static|sealed|export|data)\s+)*"
         r"(class|interface|enum|struct|record|object|trait|impl)\s+\w+[^.;!?]*\{\s*$", 2.5),
        (r"^(struct|union|enum|typedef)\s+\w+", 2.0),
        # --- imports / includes / modules ---
        (r"^import\s+[\w.*]+(\s+as\s+\w+)?(\s*,\s*[\w.]+(\s+as\s+\w+)?)*\s*;?$", 3.0),
        (r"^from\s+[\w.]+\s+import\s+[\w*(][\w\s,*()]*$", 3.0),
        (r"^import\s+(\{[^}]*\}|\*\s+as\s+\w+|\w+)\s+from\s+['\"]", 3.0),
        (r"^#\s*(include|define|ifndef|ifdef|endif|pragma|undef)\b", 3.0),
        (r"^using\s+(namespace\s+)?[\w.:]+\s*;$", 3.0),
        (r"^use\s+[\w:]+(::\{[^}]*\}|::\*)?\s*;$", 3.0),
        (r"^package\s+[\w.]+\s*;?$", 2.5),
        (r"^(require|require_relative)\s*\(?['\"]", 2.5),
        (r"^(library|require)\(\w+\)$", 2.5),
        (r"^#!\s*/", 3.0),
        # --- control flow ---
        (r"^(if|elif|while|with)\s+.+:\s*(#.*)?$", 2.0),
        (r"^for\s+[\w\s,()]+\s+in\s+.+:\s*(#.*)?$", 2.5),
        (r"^(else|try|finally)\s*:\s*$", 2.5),
        (r"^except(\s+[\w.(), ]+(\s+as\s+\w+)?)?\s*:\s*$", 2.5),
        (r"^(if|for|while|switch|catch|foreach)\s*\(.*\)\s*\{?\s*$", 2.5),
        (r"^\}?\s*else(\s+if\s*\(.*\))?\s*\{?\s*$", 2.5),
        (r"^do\s*\{\s*$", 2.5),
        (r"^(case\s+.+|default)\s*:\s*$", 2.0),
        (r"^(public|private|protected)\s*:\s*$", 2.0),
        (r"^(break|continue|pass)\s*;?$", 2.5),
        # "return x.y * 3.14" is code; "return to the menu." is a sentence:
        # a period is allowed only when it is not sentence-final.
        (r"^(return|yield|raise|throw)(\s+(?:[^.!?]|[.!?](?=\S))*)?;?$", 2.0),
        # --- declarations / assignments / calls ---
        (r"^(export\s+)?(const|let|var|val)\s+(mut\s+)?[\w{}\[\], ]+\s*(:\s*[\w<>\[\]]+\s*)?=", 2.5),
        (r"^(const\s+|static\s+|final\s+)*" + _C_TYPES
         + r"(\[\])?\s*[\*&]?\s*[A-Za-z_]\w*(\[[^\]]*\])*\s*(=.*)?;\s*$", 2.5),
        (r"^[A-Za-z_][\w.]*(\[[^\]]*\])*(\s*,\s*[A-Za-z_][\w.]*(\[[^\]]*\])*)*\s*"
         r"(=|\+=|-=|\*=|/=|%=|//=|\*\*=|<<=|>>=|&=|\|=|\^=|:=|<-)\s*[^=\s].*$", 2.0),
        (r"^[A-Za-z_][\w.]*(\[[^\]]*\])*(\.[A-Za-z_]\w*)*\(.*\)\s*;?\s*$", 2.0),
        (r"^(\w+\.)*\w+(\+\+|--)\s*;?$", 2.0),
        (r"^(print|printf|println|puts|console\.log|System\.out\.print(ln|f)?|fmt\.Print\w*|scanf|echo)\s*\(", 2.5),
        (r"^(std::)?(cout|cin|cerr)\s*(<<|>>)", 3.0),
        (r"^@\w+(\.\w+)*(\(.*\))?$", 2.0),
        (r"^(SELECT|INSERT|UPDATE|DELETE|CREATE|DROP|ALTER)\s+[\w*(]", 2.5),
        # --- structure-only lines ---
        (r"^[{}()\[\];,]+$", 2.0),
        (r"^\}", 2.0),
        (r"\{\s*$", 2.0),
    ]
]

_COMMENT_RE = re.compile(
    r"^(//|/\*|\*/|\*\s|\*$|--\s|%\s|<!--|"
    r"#(?![\d\s]*$)(?!\d)(?!!)(?!\s*(include|define|ifndef|ifdef|endif|pragma|undef|if|else|elif)\b))"
)
_DOCSTRING_RE = re.compile(r"^[rbuf]?(\"\"\"|''')")
_OPERATOR_RE = re.compile(r"==|!=|<=|>=|&&|\|\||\+\+|--|->|=>|::|<<|>>|\+=|-=|\*=|/=")
_IDENT_SHAPE_RE = re.compile(
    r"\b[a-z][a-z0-9]*_[a-z0-9_]+\b|\b[a-z]+[A-Z][A-Za-z0-9]*\b|\w\.\w+\("
)
_INDEX_RE = re.compile(r"\w\[[^\]]+\]")
_LANGUAGE_NAME_RE = re.compile(r"\b(C\+\+|C#|F#|g\+\+)(?=[\s.,;:!?)]|$)")
_SYMBOL_CHARS = frozenset("{}[]();=<>+-*/%&|!^~")
_PROSE_TOKEN_RE = re.compile(r"^[(\"'“‘]?[A-Za-z][a-z'’\-]*[)\"'”’]?[.,;:!?]?$")

# Natural-language function words that are NOT also common programming
# keywords ("if", "for", "in", "is", "not", "and", "or", "this", "return"
# are deliberately absent so real code never gets penalized for them).
_STOPWORDS = frozenset(
    """
    the an of to are was were be been being that these those which who whom
    we our us they their them it its he she his her you your has have had
    can could would should will may might must also than there such each
    into using used how what when where why very some many most both between
    because so but about after before during through over under per
    """.split()
)


@dataclass(frozen=True)
class LineEvidence:
    score: float  # structural code score (layout not included)
    strong: float  # best strong-pattern score matched (0 if none)
    comment_like: bool
    prose_penalty: float


def line_code_score(text: str) -> LineEvidence:
    """Structural code-vs-prose evidence for ONE line (no layout info)."""
    s = text.strip()
    if not s:
        return LineEvidence(0.0, 0.0, False, 0.0)
    # Language names in prose ("written in C++", "C#") are not operators.
    s = _LANGUAGE_NAME_RE.sub("Lang", s)

    strong = 0.0
    for pattern, value in _STRONG_PATTERNS:
        if value > strong and pattern.search(s):
            strong = value

    comment_like = bool(_COMMENT_RE.match(s)) or bool(_DOCSTRING_RE.match(s))

    additive = 0.0
    if s.endswith(";"):
        additive += 1.0
    if _OPERATOR_RE.search(s):
        additive += 1.0
    nonspace = [c for c in s if not c.isspace()]
    if nonspace:
        density = sum(1 for c in nonspace if c in _SYMBOL_CHARS) / len(nonspace)
        if density > 0.2:
            additive += 1.5
        elif density > 0.12:
            additive += 0.75
    additive += min(1.0, 0.5 * len(_IDENT_SHAPE_RE.findall(s)))
    if _INDEX_RE.search(s):
        additive += 0.5
    additive = min(additive, 2.0)

    # --- prose evidence ---
    tokens = s.split()
    penalty = 0.0
    if tokens:
        prose_tokens = sum(1 for t in tokens if _PROSE_TOKEN_RE.match(t))
        prose_frac = prose_tokens / len(tokens)
        if len(tokens) >= 6 and prose_frac >= 0.8:
            penalty -= 1.5
        elif len(tokens) >= 4 and prose_frac >= 0.9:
            penalty -= 0.75

        words = [t.strip(".,;:!?\"'()[]“”‘’") for t in tokens]
        alpha_words = [w for w in words if len(w) >= 2 and w.replace("-", "").replace("'", "").isalpha()]
        if len(alpha_words) >= 4:
            stop_ratio = sum(1 for w in alpha_words if w.lower() in _STOPWORDS) / len(alpha_words)
            if stop_ratio >= 0.3:
                penalty -= 1.5
            elif stop_ratio >= 0.2:
                penalty -= 1.0

        if len(tokens) >= 4 and s[-1] in ".?!" and tokens[-1][:-1].replace("-", "").isalpha():
            penalty -= 0.75
        if len(tokens) >= 5 and re.match(r"^[A-Z][a-z]", s) and prose_frac >= 0.6:
            penalty -= 0.5

    if strong >= STRONG_LINE_SCORE:
        penalty *= 0.5  # real syntax outweighs incidental prose shape
    if comment_like:
        # Comments and docstrings are prose-shaped by nature; they are
        # code-compatible (may extend a code region) but never seed one.
        score = max(COMPATIBLE_LINE_SCORE + 0.3, min(strong + additive, STRONG_LINE_SCORE - 0.1))
        return LineEvidence(score, strong, True, penalty)

    return LineEvidence(strong + additive + penalty, strong, False, penalty)


# ---------------------------------------------------------------------------
# Layer 2: language signatures
# ---------------------------------------------------------------------------

_SIG = {
    "python": [
        (r"^\s*(async\s+)?def\s+\w+\s*\(.*\)\s*(->.*)?:\s*$", 3), (r"^\s*class\s+\w+\s*(\(.*\))?\s*:\s*$", 3),
        (r"^\s*(from\s+[\w.]+\s+)?import\s+[\w.]+(\s+as\s+\w+)?\s*$", 2),
        (r"^\s*(if|elif|while|for|with|try|except|else|finally)\b.*:\s*$", 1.5),
        (r"\belif\b", 2), (r"\bself\b", 1.5), (r"\b(None|True|False)\b", 1), (r"\bprint\s*\(", 1),
        (r"\b(range|len|enumerate|append)\s*\(", 1), (r"\blambda\b", 1), (r"^\s*[rbuf]?(\"\"\"|''')", 1.5),
        (r"^\s*#(?!\s*(include|define|pragma))", 0.5),
    ],
    "cpp": [
        (r"#\s*include\s*<(iostream|vector|string|algorithm|map|set|bits/stdc\+\+\.h|unordered_map|queue|stack|fstream|sstream)>", 4),
        (r"\bstd::", 3), (r"\b(cout|cin|cerr|endl)\b", 3), (r"\busing\s+namespace\b", 3), (r"\btemplate\s*<", 3),
        (r"\b(vector|map|set|pair|unordered_map)\s*<", 2), (r"\bnullptr\b", 2), (r"\bclass\s+\w+", 1),
        (r"::", 1), (r"\bauto\b", 1), (r"#\s*include\s*[<\"]", 1), (r"\b(int|void|bool)\s+\w+\s*\(", 1),
    ],
    "c": [
        (r"#\s*include\s*<(stdio|stdlib|string|math|ctype|stdbool|limits|time|unistd)\.h>", 4),
        (r"\b(printf|scanf|malloc|calloc|free|fprintf|puts|getchar|strlen|strcpy|strcmp)\s*\(", 2),
        (r"#\s*include\s*[<\"]", 1), (r"\b(int|void|char|float|double)\s+\*?\w+\s*\(", 1),
        (r"\bstruct\s+\w+", 1), (r"->", 0.5),
    ],
    "java": [
        (r"\bpublic\s+static\s+void\s+main\b", 4), (r"\bSystem\.(out|err|in)\b", 4), (r"^\s*import\s+java\.", 4),
        (r"\bpublic\s+(static\s+)?(final\s+)?(abstract\s+)?class\b", 3), (r"@Override", 3),
        (r"\b(private|protected|public)\s+\w+", 1.5), (r"\b(extends|implements)\b", 1.5),
        (r"\b(String|Integer|ArrayList|HashMap|Scanner)\b", 1), (r"\bnew\s+\w+(<.*>)?\s*\(", 1),
    ],
    "javascript": [
        (r"\bconsole\.(log|error|warn)\s*\(", 4), (r"\b(document|window)\.", 3), (r"\bmodule\.exports\b", 3),
        (r"\bfunction\b\s*\w*\s*\(", 2.5), (r"\brequire\s*\(", 2.5), (r"^\s*import\s+.+\s+from\s+['\"]", 2.5),
        (r"^\s*(const|let|var)\s+\w+", 2), (r"===|!==", 2), (r"=>", 1.5), (r"\bundefined\b", 1.5),
    ],
    "typescript": [
        (r":\s*(number|string|boolean|void|any|unknown|never)(\[\])?\b", 3),
        (r"^\s*(export\s+)?interface\s+\w+", 3), (r"^\s*(export\s+)?type\s+\w+\s*=", 3),
        (r"\bconsole\.log\s*\(", 1), (r"^\s*(const|let)\s+\w+", 1), (r"=>", 0.5),
    ],
    "go": [
        (r"^\s*package\s+\w+\s*$", 3), (r"^\s*func\s+", 3), (r"\bfmt\.\w+\(", 4), (r":=", 2),
        (r"^\s*import\s+(\(|\")", 2), (r"\b(chan|defer|go\s+func)\b", 2),
    ],
    "rust": [
        (r"\bprintln!\s*\(|\bvec!\s*\[", 4), (r"^\s*(pub\s+)?fn\s+\w+", 3), (r"\blet\s+mut\b", 3),
        (r"^\s*use\s+\w+(::\w+)+", 2.5), (r"\bimpl\b", 2), (r"&mut\b|\b(i32|u32|i64|u64|usize|f64)\b", 1.5),
    ],
    "c_sharp": [
        (r"^\s*using\s+System", 4), (r"\bConsole\.(Write|WriteLine|ReadLine)\s*\(", 4),
        (r"\bstatic\s+void\s+Main\b", 4), (r"\bnamespace\s+[\w.]+", 2), (r"\{\s*get;", 3),
    ],
    "kotlin": [(r"^\s*fun\s+\w+", 3), (r"^\s*val\s+\w+", 2), (r"\bprintln\s*\(", 1)],
    "swift": [(r"\b(guard|if)\s+let\b", 3), (r"^\s*func\s+\w+\s*\(.*\)\s*(->\s*\w+)?\s*\{", 2),
              (r"^\s*(let|var)\s+\w+\s*:\s*\w+", 1.5)],
    "php": [(r"<\?php", 5), (r"\$\w+\s*=", 2.5), (r"\becho\s", 1.5)],
    "ruby": [(r"^\s*def\s+\w+[?!]?(\(.*\))?\s*$", 2.5), (r"^\s*end\s*$", 2), (r"\bputs\s", 3),
             (r"\.each\s+do\b|\bdo\s*\|", 3), (r"^\s*require\s+['\"]", 2)],
    "sql": [(r"^\s*(SELECT|INSERT|UPDATE|DELETE|CREATE|DROP|ALTER)\b", 3),
            (r"\b(FROM|WHERE|JOIN|GROUP BY|ORDER BY|VALUES|INTO|PRIMARY KEY)\b", 1.5)],
    "bash": [(r"^#!\s*/bin/(ba)?sh", 5), (r"^\s*(echo|export|fi|done|esac)\b", 2),
             (r"^\s*(if|while|for)\s+.*;\s*(then|do)\s*$", 3), (r"\$\{?\w+\}?", 0.5)],
    "r": [(r"<-", 2.5), (r"\b(library|require)\s*\(", 2), (r"\b(data\.frame|ggplot)\s*\(", 2)],
    "lua": [(r"\blocal\s+\w+", 2.5), (r"~=", 2), (r"\bthen\s*$", 1)],
    "perl": [(r"^\s*use\s+strict", 4), (r"\bmy\s+[$@%]\w+", 3)],
    "scala": [(r"^\s*object\s+\w+", 2), (r"\bdef\s+\w+\s*\(.*\)\s*:\s*\w+\s*=", 3)],
    "haskell": [(r"::\s*\w+\s*->", 3), (r"^\s*module\s+\w+", 2), (r"^\s*where\s*$", 1)],
}
LANGUAGE_SIGNATURES: dict[str, list[tuple[re.Pattern[str], float]]] = {
    lang: [(re.compile(p), w) for p, w in pats] for lang, pats in _SIG.items()
}

# Parsed when no signature is decisive (kept short: each is a full parse).
FALLBACK_CANDIDATES: tuple[str, ...] = ("python", "java", "cpp", "javascript", "c")
_MIN_SIGNATURE_SCORE = 1.5
_MAX_PARSE_CANDIDATES = 3
_PER_PATTERN_CAP = 3


def rank_language_candidates(source: str) -> list[tuple[str, float]]:
    """Rank languages by syntax-signature hits (no parsing). Highest first."""
    lines = source.splitlines()
    scores: dict[str, float] = {}
    for lang, patterns in LANGUAGE_SIGNATURES.items():
        total = 0.0
        for pattern, weight in patterns:
            hits = 0
            for line in lines:
                if pattern.search(line):
                    hits += 1
                    if hits >= _PER_PATTERN_CAP:
                        break
            total += weight * hits
        if total > 0:
            scores[lang] = total
    return sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))


# ---------------------------------------------------------------------------
# Layer 3: parser validation
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CodeValidation:
    language: Optional[str]
    signature_score: float
    parsed: bool  # was any parser actually run successfully
    error_ratio: Optional[float]
    structural_signals: int
    parser_quality: Optional[float]  # [0, 1]; None when no parser ran


def _parser_quality(error_ratio: float, signals: int) -> float:
    return max(0.0, 1.0 - min(1.0, error_ratio / 0.25)) * min(1.0, signals / 3.0)


def validate_code_block(source: str, language_hint: Optional[str] = None) -> CodeValidation:
    """Pick the most likely language for a candidate code block and measure
    how well it parses. Only a handful of parses ever happen per block."""
    ranked = rank_language_candidates(source)
    signature = dict(ranked)
    if language_hint:
        candidates = [language_hint]
    else:
        candidates = [lang for lang, score in ranked if score >= _MIN_SIGNATURE_SCORE][:_MAX_PARSE_CANDIDATES]
        if not candidates:
            candidates = list(FALLBACK_CANDIDATES)

    if not is_tree_sitter_available():
        lang = candidates[0] if (language_hint or ranked) else None
        return CodeValidation(lang, signature.get(lang, 0.0) if lang else 0.0, False, None, 0, None)

    best: tuple[float, str, float, int, float] | None = None  # (key, lang, err, signals, quality)
    for lang in candidates:
        try:
            outcome = parse_source(source, lang)
        except UnsupportedLanguageError:
            continue
        signals = structural_signal_count(outcome)
        quality = _parser_quality(outcome.error_ratio, signals)
        key = 2.0 * quality + min(1.0, signature.get(lang, 0.0) / 8.0)
        if best is None or key > best[0]:
            best = (key, lang, outcome.error_ratio, signals, quality)

    if best is None:
        lang = candidates[0] if (language_hint or ranked) else None
        return CodeValidation(lang, signature.get(lang, 0.0) if lang else 0.0, False, None, 0, None)

    _, lang, err, signals, quality = best
    return CodeValidation(lang, signature.get(lang, 0.0), True, err, signals, quality)


__all__ = [
    "LineEvidence",
    "line_code_score",
    "rank_language_candidates",
    "validate_code_block",
    "CodeValidation",
    "STRONG_LINE_SCORE",
    "COMPATIBLE_LINE_SCORE",
    "PROSE_LINE_SCORE",
]
