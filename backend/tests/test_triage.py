"""Unit tests for the parsers and the six triage rules, using the real rules.yaml."""

import json
from pathlib import Path

import pytest

from app.analysis.parsers import (
    RawFinding,
    exception_of,
    findings_from_tests,
    parse_bandit,
    parse_junit,
    parse_pylint,
)
from app.analysis.rules import RulesError, load_rules
from app.analysis.triage import TriageInput, triage
from app.models import FindingCategory, Severity

RULES_FILE = Path(__file__).resolve().parents[1] / "rules.yaml"


@pytest.fixture
def rules():
    return load_rules(RULES_FILE)


def pytest_fail(test_id, exc="NameError", file="app/stock.py", symbol="available", line=3, kind="test_failure", **kw):
    return RawFinding(source="pytest", kind=kind, rule_id=exc, exc_type=exc, message=f"{exc}: boom",
                      file=file, line=line, symbol=symbol, test_ids=[test_id], **kw)


def pylint(msg_id, category, file="app/x.py", symbol="f", line=1):
    return RawFinding(source="pylint", kind="lint", rule_id=msg_id, message=f"{msg_id} msg",
                      file=file, line=line, symbol=symbol, pylint_category=category)


def bandit(test_id, sev, conf, file="app/x.py", line=1, code="x = 1"):
    return RawFinding(source="bandit", kind="security", rule_id=test_id, message=f"{test_id} msg",
                      file=file, line=line, code_line=code, tool_severity=sev, tool_confidence=conf)


def run(rules, raw, **kw):
    return triage(TriageInput(raw=raw, **kw), rules)


def code_findings(result):
    return [f for f in result.findings if f.category == FindingCategory.code]


# ----------------------------------------------------------------------------- rules.yaml


def test_shipped_rules_file_is_valid(rules):
    assert rules.severity.bandit.matrix["HIGH"]["HIGH"] == Severity.critical
    assert "B105" in rules.severity.bandit.at_least_high


def test_broken_rules_file_fails_loudly(tmp_path):
    bad = tmp_path / "rules.yaml"
    bad.write_text("severity:\n  bandit:\n    matrix:\n      HIGH: {HIGH: critical}\n")
    with pytest.raises(RulesError, match="matrix is missing"):
        load_rules(bad)
    bad.write_text("severity: [unclosed")
    with pytest.raises(RulesError, match="valid YAML"):
        load_rules(bad)


# ----------------------------------------------------------------------------- parsers


JUNIT = """<?xml version="1.0"?><testsuites><testsuite>
<testcase classname="tests.test_stock" name="test_a" time="0.01"><failure message="NameError: name 'x' is not defined">tests/test_stock.py:5: in test_a
    assert available({}, "a") == 0
inventory/stock.py:3: in available
    return x
E   NameError: name 'x' is not defined</failure></testcase>
<testcase classname="tests.test_stock.TestGroup" name="test_b" time="0.02" />
<testcase classname="tests.test_stock" name="test_c" time="0"><skipped message="later"/></testcase>
<testcase classname="" name="tests.test_tokens" time="0"><error message="collection failure">tests/test_tokens.py:1: in &lt;module&gt;
    from auth.tokens import check
E     File "/work/auth/tokens.py", line 5
E       def check(token)
E   SyntaxError: expected ':'</error></testcase>
</testsuite></testsuites>"""

EXISTING = {"tests/test_stock.py", "tests/test_tokens.py"}


def test_parse_junit_rebuilds_node_ids_and_outcomes():
    cases = parse_junit(JUNIT, file_exists=lambda p: p in EXISTING)
    assert [(c.test_id, c.outcome) for c in cases] == [
        ("tests/test_stock.py::test_a", "failed"),
        ("tests/test_stock.py::TestGroup::test_b", "passed"),
        ("tests/test_stock.py::test_c", "skipped"),
        ("tests/test_tokens.py", "error"),
    ]
    assert cases[-1].collection_error


def test_failure_is_blamed_on_deepest_product_frame():
    cases = parse_junit(JUNIT, file_exists=lambda p: p in EXISTING)
    found = findings_from_tests(cases, ["tests/"])
    nameerr = found[0]
    assert (nameerr.file, nameerr.line, nameerr.symbol, nameerr.rule_id) == ("inventory/stock.py", 3, "available", "NameError")


def test_syntax_error_points_at_broken_file_not_test():
    cases = parse_junit(JUNIT, file_exists=lambda p: p in EXISTING)
    syntax = findings_from_tests(cases, ["tests/"])[1]
    assert syntax.kind == "collection_error"
    assert (syntax.file, syntax.line, syntax.rule_id) == ("auth/tokens.py", 5, "SyntaxError")


@pytest.mark.parametrize(
    "message,output,expected",
    [
        ("assert 3 == 2", "E   assert 3 == 2", "AssertionError"),
        ("AssertionError: cold\nassert False", "E   AssertionError: cold\nE   assert False", "AssertionError"),
        ("Failed: Timeout >60.0s", "", "Timeout"),
        ("", "E   ModuleNotFoundError: No module named 'requests'", "ModuleNotFoundError"),
        ("", "E   app.errors.PaymentError: nope", "PaymentError"),
    ],
)
def test_exception_type_detection(message, output, expected):
    assert exception_of(message, output)[0] == expected


def test_parse_pylint_and_bandit():
    py = parse_pylint(json.dumps([{"type": "error", "module": "a", "obj": "f", "line": 3, "column": 1,
                                    "path": "app/a.py", "symbol": "undefined-variable", "message": "Undefined variable 'x'",
                                    "message-id": "E0602"}]))
    assert (py[0].rule_id, py[0].pylint_category, py[0].symbol, py[0].file) == ("E0602", "error", "f", "app/a.py")
    bd = parse_bandit(json.dumps({"results": [{"filename": "./app/c.py", "line_number": 2, "test_id": "B105",
                                                "test_name": "hardcoded_password_string", "issue_text": "Possible hardcoded password",
                                                "issue_severity": "LOW", "issue_confidence": "MEDIUM",
                                                "code": "1 USER = 'a'\n2 PASSWORD = 'x'\n"}]}))
    assert (bd[0].file, bd[0].code_line, bd[0].tool_severity) == ("app/c.py", "PASSWORD = 'x'", "LOW")


# ----------------------------------------------------------------------------- rule 1: not a code bug


def test_rule1_flaky_test_set_aside(rules):
    res = run(rules, [pytest_fail("tests/t.py::test_x")], flaky_test_ids={"tests/t.py::test_x"})
    assert code_findings(res) == []
    assert res.findings[0].category == FindingCategory.flaky and res.findings[0].action == "log_only"


def test_rule1_missing_third_party_package_is_environment(rules):
    raw = [
        pytest_fail("tests/a.py", exc="ModuleNotFoundError", kind="collection_error", missing_module="requests"),
        pytest_fail("tests/b.py", exc="ModuleNotFoundError", kind="collection_error", missing_module="requests.adapters"),
    ]
    res = run(rules, raw)
    assert code_findings(res) == []
    env = res.findings[0]
    assert env.category == FindingCategory.environment and env.test_ids == ["tests/a.py", "tests/b.py"]
    assert "requests" in env.message


def test_rule1_missing_repo_module_is_a_real_bug(rules):
    raw = [pytest_fail("tests/a.py", exc="ModuleNotFoundError", kind="collection_error", missing_module="app.helpers")]
    res = run(rules, raw, repo_has_module=lambda name: name == "app")
    assert code_findings(res)[0].severity == Severity.critical


# ----------------------------------------------------------------------------- rule 2: noise


def test_rule2_noise_is_filtered_and_counted(rules):
    raw = [
        pylint("E0602", "error", file="venv/lib/junk.py"),
        pylint("C0114", "convention"),
        pylint("R0913", "refactor"),
        bandit("B101", "LOW", "HIGH", file="tests/test_a.py"),
        bandit("B101", "LOW", "HIGH", file="app/real.py"),  # assert in product code is kept
    ]
    res = run(rules, raw)
    assert [f.file for f in code_findings(res)] == ["app/real.py"]
    assert res.counts()["filtered"] == 4
    assert res.filtered["excluded path"] == 1


# ----------------------------------------------------------------------------- rule 3: one cause, one finding


def test_rule3_tests_failing_from_same_error_merge(rules):
    raw = [pytest_fail(f"tests/t.py::test_{i}", line=3 + (i % 2)) for i in range(3)]
    found = code_findings(run(rules, raw))
    assert len(found) == 1 and found[0].occurrences == 3 and len(found[0].test_ids) == 3


def test_rule3_identical_tool_reports_merge(rules):
    raw = [bandit("B608", "MEDIUM", "MEDIUM"), bandit("B608", "MEDIUM", "MEDIUM")]
    assert code_findings(run(rules, raw))[0].occurrences == 2


def test_rule3_pylint_merges_into_matching_test_failure(rules):
    raw = [pytest_fail("tests/t.py::test_a"), pylint("E0602", "error", file="app/stock.py", symbol="available", line=3)]
    found = code_findings(run(rules, raw))
    assert len(found) == 1 and found[0].source == "pytest"
    assert found[0].also_reported_by == ["pylint E0602 (line 3)"]


def test_rule3_unrelated_pylint_error_not_merged(rules):
    raw = [pytest_fail("tests/t.py::test_a"), pylint("E0602", "error", file="app/other.py", symbol="g")]
    assert len(code_findings(run(rules, raw))) == 2


# ----------------------------------------------------------------------------- rule 4: severity by evidence


def test_rule4_severity_table(rules):
    raw = [
        pytest_fail("tests/a.py", exc="SyntaxError", kind="collection_error", file="app/a.py", symbol="<module>"),
        pytest_fail("tests/t.py::test_x", file="app/b.py"),
        pytest_fail("tests/t.py::test_slow", exc="Timeout", kind="test_timeout", file="app/c.py"),
        bandit("B324", "HIGH", "HIGH", file="app/d.py"),
        bandit("B324", "HIGH", "MEDIUM", file="app/e.py"),
        bandit("B105", "LOW", "MEDIUM", file="app/f.py"),   # always at least High
        bandit("B110", "MEDIUM", "MEDIUM", file="app/g.py"),
        pylint("E1120", "error", file="app/h.py"),
        pylint("E0001", "error", file="app/i.py"),
        pylint("W0611", "warning", file="app/j.py"),
    ]
    sev = {f.file: f.severity for f in code_findings(run(rules, raw))}
    assert sev == {
        "app/a.py": Severity.critical,
        "app/b.py": Severity.high,
        "app/c.py": Severity.high,
        "app/d.py": Severity.critical,
        "app/e.py": Severity.high,
        "app/f.py": Severity.high,
        "app/g.py": Severity.medium,
        "app/h.py": Severity.medium,
        "app/i.py": Severity.critical,
        "app/j.py": Severity.low,
    }


def test_rule4_failing_test_in_core_module_is_critical(rules):
    rules.severity.core_modules = ["app/payments/"]
    found = code_findings(run(rules, [pytest_fail("tests/t.py::test_refund", file="app/payments/refunds.py")]))
    assert found[0].severity == Severity.critical
    assert "core module" in found[0].reason


# ----------------------------------------------------------------------------- rule 5: context shifts one level


def test_rule5_non_production_code_drops_one_level(rules):
    found = code_findings(run(rules, [bandit("B602", "HIGH", "HIGH", file="scripts/seed.py")]))
    assert found[0].base_severity == Severity.critical and found[0].severity == Severity.high
    assert found[0].adjustments[0].startswith("-1")


def test_rule5_regression_rises_one_level(rules):
    found = code_findings(run(rules, [pytest_fail("tests/t.py::test_x")],
                              previous_passed={"tests/t.py::test_x"}, has_previous_run=True))
    assert found[0].severity == Severity.critical and found[0].regression


def test_rule5_never_more_than_one_level(rules):
    # Low can't drop below low; up and down together cancel out.
    raw = [pytest_fail("tests/t.py::test_x", file="tests/helpers.py", symbol="make")]
    found = code_findings(run(rules, raw, previous_passed={"tests/t.py::test_x"}, has_previous_run=True))
    assert found[0].severity == Severity.high  # -1 and +1 cancel
    low = code_findings(run(rules, [pylint("W0611", "warning", file="tests/test_a.py")]))
    assert low[0].severity == Severity.low


def test_rule5_no_regression_without_previous_run(rules):
    found = code_findings(run(rules, [pytest_fail("tests/t.py::test_x")], previous_passed={"tests/t.py::test_x"}))
    assert found[0].severity == Severity.high and not found[0].regression


# ----------------------------------------------------------------------------- rule 6: action and priority


def test_rule6_only_critical_goes_to_github_and_comes_first(rules):
    raw = [
        pylint("W0611", "warning", file="app/z.py"),
        bandit("B110", "MEDIUM", "MEDIUM", file="app/y.py"),
        pytest_fail("tests/t.py::test_x", file="app/b.py"),
        pytest_fail("tests/a.py", exc="SyntaxError", kind="collection_error", file="app/a.py", symbol="<module>"),
    ]
    found = code_findings(run(rules, raw))
    assert [(f.severity, f.action) for f in found] == [
        (Severity.critical, "issue_and_fix"),
        (Severity.high, "needs_attention"),
        (Severity.medium, "dashboard"),
        (Severity.low, "dashboard"),
    ]
    assert [f.priority for f in found] == [1, 2, 3, 4]


def test_new_vs_existing_findings(rules):
    first = code_findings(run(rules, [pytest_fail("tests/t.py::test_x")]))
    again = code_findings(run(rules, [pytest_fail("tests/t.py::test_x")], previous_fingerprints={first[0].fingerprint}))
    assert first[0].is_new and not again[0].is_new


def test_fingerprint_ignores_line_moves(rules):
    a = code_findings(run(rules, [bandit("B608", "MEDIUM", "MEDIUM", line=10, code="q = f'...'")]))
    b = code_findings(run(rules, [bandit("B608", "MEDIUM", "MEDIUM", line=42, code="  q = f'...'  ")]))
    assert a[0].fingerprint == b[0].fingerprint


# ----------------------------------------------------------------------------- assertion blame


def test_failed_assert_is_blamed_on_the_imported_function():
    from app.analysis.parsers import retarget_assertions

    files = {
        "tests/test_refunds.py": "from app.payments.refunds import refund_total as rt, can_refund\n",
        "app/payments/refunds.py": "X = 1\n\n\ndef rt_helper():\n    pass\n\n\ndef refund_total(a, f):\n    return a + f\n",
    }
    raw = pytest_fail("tests/test_refunds.py::test_a", exc="AssertionError", file="tests/test_refunds.py", symbol="test_a")
    raw.details = "tests/test_refunds.py:5: in test_a\n    assert rt(100, 2) == 98\nE   assert 102 == 98\nE    +  where 102 = rt(100, 2)"
    retarget_assertions([raw], files.get, ["tests/"])
    assert (raw.file, raw.line, raw.symbol) == ("app/payments/refunds.py", 8, "refund_total")


def test_assert_blame_leaves_unknown_calls_alone():
    from app.analysis.parsers import retarget_assertions

    raw = pytest_fail("tests/t.py::test_a", exc="AssertionError", file="tests/t.py", symbol="test_a")
    raw.details = "E   assert 1 == 2\nE    +  where 1 = len([0])"
    retarget_assertions([raw], {"tests/t.py": "import os\n"}.get, ["tests/"])
    assert raw.file == "tests/t.py"


def test_pytest_always_runs_as_module():
    from app.analysis.pipeline import _as_module

    assert _as_module(["pytest", "-q", "tests/"]) == ["python", "-m", "pytest", "-q", "tests/"]
    assert _as_module(["python3", "-m", "pytest"]) == ["python", "-m", "pytest"]
    assert _as_module(["python", "-m", "pytest", "-x"]) == ["python", "-m", "pytest", "-x"]


def test_tokens_are_scrubbed_from_logs():
    from app.analysis.pipeline import _scrub

    text = "fatal: unable to access 'https://x-access-token:ghs_abc123@github.com/a/b.git/': 403"
    assert "ghs_abc123" not in _scrub(text, [])
    assert _scrub("token ghs_zzz leaked", ["ghs_zzz"]) == "token *** leaked"


def test_rule3_syntax_error_knock_on_errors_merge(rules):
    raw = [
        pytest_fail("tests/test_tokens.py", exc="SyntaxError", kind="collection_error", file="auth/tokens.py", symbol="<module>", line=5),
        pylint("E0001", "error", file="auth/tokens.py", symbol=None, line=5),
        RawFinding(source="pylint", kind="lint", rule_id="E0001", file="tests/test_tokens.py", line=1, pylint_category="error",
                   message="syntax-error: Cannot import 'auth.tokens' due to 'expected ':' (auth.tokens, line 5)'"),
        RawFinding(source="pylint", kind="lint", rule_id="E0611", file="tests/test_tokens.py", line=1, pylint_category="error",
                   message="no-name-in-module: No name 'tokens' in module 'auth'"),
    ]
    raw[1].message = "syntax-error: Parsing failed: 'expected ':' (auth.tokens, line 5)'"
    found = code_findings(run(rules, raw))
    assert len(found) == 1 and found[0].rule_id == "SyntaxError"
    assert len(found[0].also_reported_by) == 3


def test_rule1_pylint_import_error_for_missing_package_is_environment(rules):
    raw = [
        pytest_fail("tests/test_notify.py", exc="ModuleNotFoundError", kind="collection_error", missing_module="stripe"),
        RawFinding(source="pylint", kind="lint", rule_id="E0401", file="tests/test_notify.py", line=1, pylint_category="error",
                   message="import-error: Unable to import 'stripe'"),
    ]
    res = run(rules, raw)
    assert code_findings(res) == []
    env = [f for f in res.findings if f.category == FindingCategory.environment]
    assert len(env) == 1 and env[0].also_reported_by == ["pylint E0401 (tests/test_notify.py:1)"]


def test_rule1_pylint_import_error_for_repo_module_stays(rules):
    raw = [RawFinding(source="pylint", kind="lint", rule_id="E0401", file="app/a.py", line=1, pylint_category="error",
                      message="import-error: Unable to import 'app.helpers'")]
    assert len(code_findings(run(rules, raw, repo_has_module=lambda n: n == "app"))) == 1
