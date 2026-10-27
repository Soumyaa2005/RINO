"""The rules engine: applies the six triage rules from rules.yaml to raw findings.

Pure function, no database or network: raw findings + context in, triaged
findings out. Every decision records a plain-language reason so a developer can
see why a finding got its severity.

  1. Not a code bug      -> flaky tests and missing third-party packages set aside
  2. Drop noise          -> excluded paths, hidden pylint categories, assert-in-tests
  3. One cause, one finding -> fingerprint merge, test grouping, pylint+pytest merge
  4. Severity by evidence
  5. Context shifts severity one level (non-production code down, regressions up)
  6. Action by severity  -> only Critical goes to GitHub
"""

import hashlib
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

from app.analysis.parsers import RawFinding, is_test_file
from app.analysis.rules import LEVELS, Rules
from app.models import FindingCategory, Severity


@dataclass
class TriageInput:
    raw: list[RawFinding]
    flaky_test_ids: set[str] = field(default_factory=set)
    previous_passed: set[str] = field(default_factory=set)  # test ids that passed in the previous run
    previous_fingerprints: set[str] = field(default_factory=set)
    has_previous_run: bool = False
    repo_has_module: Callable[[str], bool] = lambda name: False
    read_line: Callable[[str, int], str | None] = lambda path, line: None


@dataclass
class Triaged:
    fingerprint: str
    category: FindingCategory
    source: str
    kind: str
    rule_id: str
    message: str
    file: str | None
    line: int | None
    symbol: str | None
    code_line: str | None
    details: str
    test_ids: list[str]
    occurrences: int = 1
    also_reported_by: list[str] = field(default_factory=list)
    severity: Severity | None = None
    base_severity: Severity | None = None
    reason: str = ""
    adjustments: list[str] = field(default_factory=list)
    action: str = "dashboard"
    is_new: bool = True
    regression: bool = False
    priority: int = 0
    pylint_category: str | None = None
    tool_severity: str | None = None
    tool_confidence: str | None = None


@dataclass
class TriageResult:
    findings: list[Triaged]  # code findings first (by priority), then not-a-bug entries
    filtered: Counter

    def counts(self) -> dict:
        code = [f for f in self.findings if f.category == FindingCategory.code]
        out = {s.value: sum(1 for f in code if f.severity == s) for s in Severity}
        out["flaky"] = sum(1 for f in self.findings if f.category == FindingCategory.flaky)
        out["environment"] = sum(1 for f in self.findings if f.category == FindingCategory.environment)
        out["new"] = sum(1 for f in code if f.is_new)
        out["filtered"] = sum(self.filtered.values())
        return out


def _sha1(*parts: object) -> str:
    return hashlib.sha1("|".join("" if p is None else str(p) for p in parts).encode()).hexdigest()


def _shift(sev: Severity, steps: int) -> Severity:
    i = max(0, min(len(LEVELS) - 1, LEVELS.index(sev) + steps))
    return LEVELS[i]


def _starts(path: str | None, prefixes: list[str]) -> str | None:
    if not path:
        return None
    for p in prefixes:
        if path.startswith(p) or f"/{p}" in f"/{path}":
            return p
    return None


UNABLE_TO_IMPORT_RE = re.compile(r"Unable to import '([\w.]+)'")
CANNOT_IMPORT_RE = re.compile(r"Cannot import '([\w.]+)'")
NO_NAME_RE = re.compile(r"No name '(\w+)' in module '([\w.]+)'")


def _module_name(path: str | None) -> str | None:
    """"src/app/x.py" -> "app.x"; "app/__init__.py" -> "app"."""
    if not path or not path.endswith(".py"):
        return None
    mod = path[:-3]
    if mod.startswith("src/"):
        mod = mod[4:]
    if mod.endswith("/__init__"):
        mod = mod[: -len("/__init__")]
    return mod.replace("/", ".")


def _excluded(path: str | None, prefixes: list[str]) -> bool:
    if not path:
        return False
    norm = f"/{path}"
    return any(f"/{p.strip('/')}/" in norm for p in prefixes)


# ----------------------------------------------------------------------------- rule 4: base severity


def _base(f: Triaged, rules: Rules) -> tuple[Severity, str]:
    sev_rules = rules.severity
    if f.source == "pytest":
        if f.kind == "collection_error":
            what = "has a syntax error" if f.rule_id == "SyntaxError" else "fails to import"
            return sev_rules.pytest.collection_error, f"Repo code {what}, so tests can't even load"
        if f.kind == "test_timeout":
            return sev_rules.pytest.test_timeout, "A test ran past the time limit (likely a hang)"
        core = _starts(f.file, sev_rules.core_modules)
        if core:
            return Severity.critical, f"Failing test whose error is in a core module ({core})"
        n = len(f.test_ids)
        return sev_rules.pytest.test_failure, f"{n} failing test{'s' if n != 1 else ''} ({f.rule_id})"

    if f.source == "pylint":
        if f.rule_id in sev_rules.pylint.critical:
            return Severity.critical, f"pylint {f.rule_id}: the code can't be parsed"
        category = f.pylint_category or "warning"
        sev = sev_rules.pylint.by_category.get(category, Severity.low)
        return sev, f"pylint {category} {f.rule_id}"

    if f.source == "bandit":
        s, c = f.tool_severity or "LOW", f.tool_confidence or "LOW"
        sev = sev_rules.bandit.matrix.get(s, {}).get(c, Severity.low)
        reason = f"bandit {f.rule_id}: {s.lower()} severity, {c.lower()} confidence"
        if f.rule_id in sev_rules.bandit.at_least_high and LEVELS.index(sev) < LEVELS.index(Severity.high):
            sev = Severity.high
            reason += "; this check is always at least High"
        return sev, reason

    return Severity.low, "Unrecognised source"


# ----------------------------------------------------------------------------- engine


def triage(inp: TriageInput, rules: Rules) -> TriageResult:
    filtered: Counter = Counter()
    set_aside: list[Triaged] = []
    candidates: list[RawFinding] = []

    # ---- Rule 1: not a code bug
    missing_groups: dict[str, Triaged] = {}
    for raw in inp.raw:
        if raw.source == "pytest" and raw.test_ids and all(t in inp.flaky_test_ids for t in raw.test_ids):
            set_aside.append(
                Triaged(
                    fingerprint=_sha1("flaky", *raw.test_ids),
                    category=FindingCategory.flaky,
                    source="pytest", kind="flaky", rule_id=raw.rule_id,
                    message=f"Flaky: failed, then passed when re-run ({raw.message})",
                    file=raw.file, line=raw.line, symbol=raw.symbol, code_line=None,
                    details=raw.details, test_ids=list(raw.test_ids),
                    reason="Rule 1: passes on re-run, so it's not a reliable bug signal",
                    action="log_only",
                )
            )
            continue
        missing = raw.missing_module if raw.source == "pytest" and raw.exc_type in ("ModuleNotFoundError", "ImportError") else None
        if raw.source == "pylint" and raw.rule_id == "E0401":
            m = UNABLE_TO_IMPORT_RE.search(raw.message)
            missing = m.group(1) if m else None
        if missing and not inp.repo_has_module(missing.split(".")[0]):
            top = missing.split(".")[0]
            g = missing_groups.get(top)
            if g is None:
                g = missing_groups[top] = Triaged(
                    fingerprint=_sha1("environment", top),
                    category=FindingCategory.environment,
                    source="pytest", kind="missing_package", rule_id=raw.exc_type,
                    message=f"Package '{top}' isn't installed. Add it to requirements.txt.",
                    file=None, line=None, symbol=None, code_line=None,
                    details=raw.details, test_ids=[],
                    reason="Rule 1: a missing third-party package is a setup problem, not a code bug",
                    action="log_only",
                )
            g.test_ids.extend(t for t in raw.test_ids if t not in g.test_ids)
            g.occurrences = max(len(g.test_ids), 1)
            if raw.source == "pylint":
                g.also_reported_by.append(f"pylint E0401 ({raw.file}:{raw.line})")
            continue
        candidates.append(raw)
    set_aside.extend(missing_groups.values())

    # ---- Rule 2: noise
    kept: list[RawFinding] = []
    for raw in candidates:
        if _excluded(raw.file, rules.noise.exclude_paths):
            filtered["excluded path"] += 1
        elif raw.source == "pylint" and raw.pylint_category in rules.noise.hide_pylint_categories:
            filtered[f"pylint {raw.pylint_category}"] += 1
        elif (
            raw.source == "bandit"
            and raw.rule_id in rules.noise.drop_bandit_in_test_files
            and raw.file
            and is_test_file(raw.file, rules.noise.test_paths)
        ):
            filtered[f"bandit {raw.rule_id} in test code"] += 1
        else:
            kept.append(raw)

    # ---- Rule 3: one cause, one finding
    groups: dict[str, Triaged] = {}
    for raw in kept:
        code_line = raw.code_line
        if code_line is None and raw.file and raw.line:
            code_line = inp.read_line(raw.file, raw.line)
        if raw.source == "pytest":
            # Same exception in the same function = same cause, whatever the line.
            fp = _sha1("pytest", raw.kind, raw.rule_id, raw.file, raw.symbol)
        else:
            fp = _sha1(raw.source, raw.rule_id, raw.file, raw.symbol, (code_line or "").strip())
        g = groups.get(fp)
        if g is None:
            g = groups[fp] = Triaged(
                fingerprint=fp, category=FindingCategory.code,
                source=raw.source, kind=raw.kind, rule_id=raw.rule_id, message=raw.message,
                file=raw.file, line=raw.line, symbol=raw.symbol,
                code_line=code_line.strip() if code_line else None,
                details=raw.details, test_ids=list(raw.test_ids), occurrences=0,
                pylint_category=raw.pylint_category, tool_severity=raw.tool_severity, tool_confidence=raw.tool_confidence,
            )
        g.occurrences += 1
        g.test_ids.extend(t for t in raw.test_ids if t not in g.test_ids)

    merge_map = rules.dedupe.merge_pylint_with_tests
    pytest_groups = [g for g in groups.values() if g.source == "pytest"]
    for fp, g in list(groups.items()):
        if g.source != "pylint" or g.rule_id not in merge_map:
            continue
        match = next(
            (
                t for t in pytest_groups
                if t.file == g.file
                and t.rule_id in merge_map[g.rule_id]
                and ((t.symbol and t.symbol == g.symbol) or (t.line and t.line == g.line))
            ),
            None,
        )
        if match:
            match.also_reported_by.append(f"pylint {g.rule_id} (line {g.line})")
            del groups[fp]

    # A module that can't be parsed makes every file importing it fail too
    # (pylint E0001 "Cannot import", E0401, E0611). Those are the same cause.
    broken: dict[str, Triaged] = {}
    for g in groups.values():
        if g.rule_id == "SyntaxError" or (g.source == "pylint" and g.rule_id == "E0001" and "Parsing failed" in g.message):
            mod = _module_name(g.file)
            if mod and mod not in broken:
                broken[mod] = g
    if broken:
        for fp, g in list(groups.items()):
            if g.source != "pylint" or g.rule_id not in ("E0001", "E0401", "E0611") or g in broken.values():
                continue
            target = None
            for pattern in (CANNOT_IMPORT_RE, UNABLE_TO_IMPORT_RE):
                m = pattern.search(g.message)
                if m and m.group(1) in broken:
                    target = broken[m.group(1)]
            m = NO_NAME_RE.search(g.message)
            if m:
                target = broken.get(f"{m.group(2)}.{m.group(1)}") or broken.get(m.group(2)) or target
            if target is not None:
                target.also_reported_by.append(f"pylint {g.rule_id} in {g.file}:{g.line} (knock-on)")
                del groups[fp]

    # ---- Rules 4-6
    code: list[Triaged] = []
    for g in groups.values():
        base, reason = _base(g, rules)
        g.base_severity, g.reason = base, reason
        steps = 0
        # For failing tests, g.file is where the error happened (product code when possible),
        # so this only lowers failures whose cause is in test or script code itself.
        lower = _starts(g.file, rules.adjust.lower_one_level_in)
        if lower:
            steps -= 1
            g.adjustments.append(f"-1: the code is under {lower}, not production code")
        if (
            rules.adjust.raise_one_level_for_regressions
            and inp.has_previous_run
            and any(t in inp.previous_passed for t in g.test_ids)
        ):
            steps += 1
            g.regression = True
            g.adjustments.append("+1: regression, these tests passed in the previous run")
        steps = max(-1, min(1, steps))  # rule 5: never more than one level
        g.severity = _shift(base, steps)
        g.action = rules.actions.for_severity(g.severity)
        g.is_new = g.fingerprint not in inp.previous_fingerprints
        code.append(g)

    def sort_key(f: Triaged):
        core = bool(_starts(f.file, rules.severity.core_modules))
        return (-LEVELS.index(f.severity), not f.is_new, not core, -len(f.test_ids), f.file or "", f.line or 0)

    code.sort(key=sort_key)
    ordered = code + sorted(set_aside, key=lambda f: (f.category.value, f.message))
    for i, f in enumerate(ordered, start=1):
        f.priority = i
    return TriageResult(findings=ordered, filtered=filtered)
