"""Load and validate rules.yaml. A broken file fails loudly instead of silently mis-triaging."""

from pathlib import Path

import yaml
from pydantic import BaseModel, Field, field_validator

from app.models import Severity

LEVELS = [Severity.low, Severity.medium, Severity.high, Severity.critical]


class NotABug(BaseModel):
    flaky_reruns: int = Field(2, ge=0, le=5)
    max_tests_to_rerun: int = Field(20, ge=0, le=200)


class Noise(BaseModel):
    exclude_paths: list[str] = ["venv/", ".venv/", "build/", "dist/", "migrations/", "node_modules/", "site-packages/"]
    hide_pylint_categories: list[str] = ["convention", "refactor", "info"]
    drop_bandit_in_test_files: list[str] = ["B101"]
    test_paths: list[str] = ["tests/", "test/"]


class Dedupe(BaseModel):
    merge_pylint_with_tests: dict[str, list[str]] = {}


class PytestSeverity(BaseModel):
    collection_error: Severity = Severity.critical
    test_failure: Severity = Severity.high
    test_timeout: Severity = Severity.high


class PylintSeverity(BaseModel):
    critical: list[str] = ["E0001"]
    by_category: dict[str, Severity] = {"fatal": Severity.medium, "error": Severity.medium, "warning": Severity.low}


class BanditSeverity(BaseModel):
    matrix: dict[str, dict[str, Severity]]
    at_least_high: list[str] = []

    @field_validator("matrix")
    @classmethod
    def _full(cls, v):
        for sev in ("HIGH", "MEDIUM", "LOW"):
            for conf in ("HIGH", "MEDIUM", "LOW"):
                if conf not in v.get(sev, {}):
                    raise ValueError(f"bandit matrix is missing {sev}/{conf}")
        return v


class SeverityRules(BaseModel):
    core_modules: list[str] = []
    pytest: PytestSeverity = PytestSeverity()
    pylint: PylintSeverity = PylintSeverity()
    bandit: BanditSeverity


class Adjust(BaseModel):
    lower_one_level_in: list[str] = ["tests/", "test/", "scripts/", "examples/"]
    raise_one_level_for_regressions: bool = True


class Actions(BaseModel):
    critical: str = "issue_and_fix"
    high: str = "needs_attention"
    medium: str = "dashboard"
    low: str = "dashboard"

    def for_severity(self, sev: Severity) -> str:
        return getattr(self, sev.value)


class Rules(BaseModel):
    version: int = 1
    not_a_bug: NotABug = NotABug()
    noise: Noise = Noise()
    dedupe: Dedupe = Dedupe()
    severity: SeverityRules
    adjust: Adjust = Adjust()
    actions: Actions = Actions()


class RulesError(Exception):
    pass


def load_rules(path: str | Path) -> Rules:
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except OSError as exc:
        raise RulesError(f"Can't read rules file {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise RulesError(f"rules file {path} isn't valid YAML: {exc}") from exc
    try:
        return Rules.model_validate(data or {})
    except ValueError as exc:
        raise RulesError(f"rules file {path} has a problem: {exc}") from exc
