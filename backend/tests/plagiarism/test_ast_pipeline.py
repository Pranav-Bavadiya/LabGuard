"""Part 16.2 — AST pipeline tests (variable/function renaming, formatting,
small additions, operator/control-flow modification, independent solutions,
partial copying, syntax errors, multiple languages)."""

import pytest

from app.plagiarism.code.ast_compare import (
    analyze_code_segment,
    compare_ast,
    compute_corpus_document_frequency,
    STATUS_COMPLETED,
    STATUS_PARSE_FAILED,
)

BASE_PY = """def total_price(items):
    result = 0
    for item in items:
        if item.price > 0:
            result += item.price
    return result
"""


def _compare(a: str, b: str, language: str = "python"):
    aa = analyze_code_segment(a, language)
    bb = analyze_code_segment(b, language)
    df, n = compute_corpus_document_frequency([aa, bb])
    return compare_ast(aa, bb, df, n)


def test_variable_renaming_scores_high():
    renamed = BASE_PY.replace("result", "acc").replace("items", "values").replace("item", "v")
    r = _compare(BASE_PY, renamed)
    assert r.status == STATUS_COMPLETED
    assert r.whole_program_similarity > 0.95


def test_function_identifier_renaming_scores_high():
    renamed = BASE_PY.replace("total_price", "computeTotal")
    r = _compare(BASE_PY, renamed)
    assert r.whole_program_similarity > 0.9


def test_formatting_whitespace_and_comments_do_not_affect_similarity():
    reformatted = (
        "def total_price(items):\n"
        "    # compute the total\n"
        "    result = 0\n\n"
        "    for item in items:\n"
        "        if item.price > 0:\n"
        "            result += item.price\n"
        "    return result\n"
    )
    r = _compare(BASE_PY, reformatted)
    assert r.whole_program_similarity > 0.99


def test_small_statement_addition_still_detected_via_partial_matching():
    augmented = BASE_PY.replace(
        "return result",
        "print(result)\n    return result",
    )
    r = _compare(BASE_PY, augmented)
    assert r.status == STATUS_COMPLETED
    assert r.partial_similarity > 0.5
    assert r.matched_subtree_count > 0


def test_operator_modification_is_reflected_not_erased():
    changed = BASE_PY.replace("result += item.price", "result -= item.price")
    same = _compare(BASE_PY, BASE_PY)
    diff = _compare(BASE_PY, changed)
    # must be reflected: strictly less similar than the identical case
    assert diff.whole_program_similarity < same.whole_program_similarity
    assert same.whole_program_similarity == pytest.approx(1.0, abs=1e-6)


def test_control_flow_modification_not_treated_as_identical():
    while_version = (
        "def total_price(items):\n"
        "    result = 0\n"
        "    idx = 0\n"
        "    while idx < len(items):\n"
        "        item = items[idx]\n"
        "        if item.price > 0:\n"
        "            result += item.price\n"
        "        idx += 1\n"
        "    return result\n"
    )
    r = _compare(BASE_PY, while_version)
    assert r.whole_program_similarity < 0.99
    # but some partial structure (the if/attribute-access pattern) still matches
    assert r.matched_subtree_count > 0


def test_independently_written_solutions_are_not_falsely_flagged():
    independent = """def total_price(items):
    return sum(i.price for i in items if i.price > 0)
"""
    renamed = BASE_PY.replace("result", "acc").replace("items", "values").replace("item", "v")
    same_algo = _compare(BASE_PY, renamed)
    diff_algo = _compare(BASE_PY, independent)
    assert diff_algo.whole_program_similarity < same_algo.whole_program_similarity
    assert diff_algo.whole_program_similarity < 0.5


def test_partial_code_copying_detected_even_with_surrounding_differences():
    wrapper_a = (
        "def helper():\n"
        "    pass\n\n"
        + BASE_PY
        + "\ndef unrelated():\n    x = 1\n    y = 2\n    return x + y\n"
    )
    wrapper_b = (
        "def totally_different_setup():\n"
        "    z = 42\n\n"
        + BASE_PY.replace("total_price", "sum_prices")
    )
    r = _compare(wrapper_a, wrapper_b)
    assert r.matched_subtree_count > 0
    assert r.partial_similarity > 0.1


def test_syntax_error_recovery_reports_parse_failed_not_silent_zero():
    broken = "def f(x:\n    return x +\n"
    aa = analyze_code_segment(broken, "python")
    # Either flagged as parse_failed outright, or completed with warnings
    # recorded -- but never silently treated as if nothing happened.
    assert aa.status in (STATUS_PARSE_FAILED, STATUS_COMPLETED)
    if aa.status == STATUS_COMPLETED:
        assert aa.warnings


@pytest.mark.parametrize(
    "language,source",
    [
        ("python", "def f(x):\n    return x + 1\n"),
        ("java", "class A { int f(int x) { return x + 1; } }"),
        ("cpp", "int f(int x){ return x + 1; }"),
        ("javascript", "function f(x) { return x + 1; }"),
    ],
)
def test_multiple_languages_each_analyze_successfully(language, source):
    result = analyze_code_segment(source, language)
    assert result.status == STATUS_COMPLETED
    assert result.features is not None
    assert result.features.total_nodes > 0
