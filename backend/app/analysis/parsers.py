"""Turn pytest (JUnit XML), pylint (JSON) and bandit (JSON) output into one shape.

Everything here is pure: text in, data out. Paths are made relative to the
repo root, so `/work/app/x.py` and `app/x.py` are the same file.
"""

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

# A traceback frame in pytest's --tb=short format:  app/calc.py:12: in add
FRAME_RE = re.compile(r"^(?P<path>[^\s:][^:\n]*\.py):(?P<line>\d+): in (?P<func>\S+)\s*$", re.M)
# The exception line pytest prints with an "E" gutter:  E   NameError: name 'x' is not defined
E_LINE_RE = re.compile(r"^E\s+(?P<text>\S.*)$", re.M)
EXC_TYPE_RE = re.compile(r"^(?P<type>(?:[A-Za-z_][\w]*\.)*[A-Za-z_]\w*(?:Error|Exception|Exit|Interrupt|Failure|Warning))\b")
SYNTAX_FILE_RE = re.compile(r'File "(?P<path>[^"]+\.py)", line (?P<line>\d+)')
MISSING_MODULE_RE = re.compile(r"No module named '(?P<mod>[\w.]+)'")


@dataclass
class Frame:
    path: str
    line: int
    func: str


@dataclass
class TestCase:
    __test__ = False  # not a pytest class

    test_id: str
    outcome: str  # passed, failed, error, skipped
    duration: float = 0.0
    message: str = ""
    output: str = ""
    collection_error: bool = False


@dataclass
class RawFinding:
    """One tool report before triage."""

    source: str  # pytest, pylint, bandit
    kind: str  # test_failure, collection_error, test_timeout, lint, security
    rule_id: str
    message: str
    file: str | None = None
    line: int | None = None
    symbol: str | None = None
    code_line: str | None = None
    details: str = ""
    test_ids: list[str] = field(default_factory=list)
    exc_type: str | None = None
    missing_module: str | None = None
    pylint_category: str | None = None
    tool_severity: str | None = None
    tool_confidence: str | None = None


def rel_path(path: str, repo_root: str = "/work") -> str:
    path = path.replace("\\", "/")
    for prefix in (repo_root.rstrip("/") + "/", "/work/", "./"):
        if path.startswith(prefix):
            return path[len(prefix):]
    return path


def is_repo_path(path: str) -> bool:
    """Frames from the repo are relative; stdlib and site-packages are absolute."""
    return not path.startswith("/") and "site-packages/" not in path and not path.startswith("<")


# ----------------------------------------------------------------------------- pytest


def _test_id(classname: str, name: str, file_exists) -> str:
    """Rebuild the pytest node id ("tests/test_x.py::TestA::test_b") from JUnit's dotted classname."""
    parts = [p for p in classname.split(".") if p] if classname else []
    for i in range(len(parts), 0, -1):
        candidate = "/".join(parts[:i]) + ".py"
        if file_exists(candidate):
            return "::".join([candidate, *parts[i:], name])
    return "::".join([*parts, name]) if parts else name


def parse_junit(xml_text: str, file_exists=lambda p: False) -> list[TestCase]:
    root = ET.fromstring(xml_text)
    cases: list[TestCase] = []
    for tc in root.iter("testcase"):
        classname, name = tc.get("classname", ""), tc.get("name", "")
        failure, error, skipped = tc.find("failure"), tc.find("error"), tc.find("skipped")
        node = failure if failure is not None else error
        collection = error is not None and (error.get("message", "").startswith("collection failure") or not classname)
        if collection:
            # pytest puts the module path in `name` for collection errors: "tests.test_x"
            test_id = _test_id(name, "", file_exists).rstrip(":") or name
        else:
            test_id = _test_id(classname, name, file_exists)
        if failure is not None:
            outcome = "failed"
        elif error is not None:
            outcome = "error"
        elif skipped is not None:
            outcome = "skipped"
        else:
            outcome = "passed"
        cases.append(
            TestCase(
                test_id=test_id,
                outcome=outcome,
                duration=float(tc.get("time", "0") or 0),
                message=(node.get("message", "") if node is not None else ""),
                output=((node.text or "") if node is not None else ""),
                collection_error=collection,
            )
        )
    return cases


def parse_frames(text: str, repo_root: str = "/work") -> list[Frame]:
    return [Frame(rel_path(m["path"], repo_root), int(m["line"]), m["func"]) for m in FRAME_RE.finditer(text)]


def exception_of(message: str, output: str) -> tuple[str, str]:
    """(exception type, one-line message) for a failed test."""
    e_lines = [m["text"].strip() for m in E_LINE_RE.finditer(output)]
    for text in reversed(e_lines):
        m = EXC_TYPE_RE.match(text)
        if m:
            return m["type"].split(".")[-1], text
    for text in (message, *e_lines):
        m = EXC_TYPE_RE.match(text or "")
        if m:
            return m["type"].split(".")[-1], text
    first = (message or (e_lines[0] if e_lines else "")).strip()
    if first.startswith("assert") or "AssertionError" in output:
        return "AssertionError", first or "assertion failed"
    if first.startswith("Failed: Timeout"):
        return "Timeout", first
    return "Failure", first or "test failed"


def is_test_file(path: str, test_paths: list[str]) -> bool:
    name = path.rsplit("/", 1)[-1]
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or name == "conftest.py"
        or any(path.startswith(p) for p in test_paths)
    )


def findings_from_tests(cases: list[TestCase], test_paths: list[str], repo_root: str = "/work") -> list[RawFinding]:
    out: list[RawFinding] = []
    for case in cases:
        if case.outcome not in ("failed", "error"):
            continue
        exc_type, exc_text = exception_of(case.message, case.output)
        frames = [f for f in parse_frames(case.output, repo_root) if is_repo_path(f.path)]
        # Blame the deepest frame in product code; fall back to the test itself.
        product = [f for f in frames if not is_test_file(f.path, test_paths)]
        where = (product or frames or [None])[-1]

        missing = MISSING_MODULE_RE.search(exc_text or case.output)
        if case.collection_error:
            kind = "collection_error"
            if exc_type == "SyntaxError" or where is None:
                m = SYNTAX_FILE_RE.search(case.output)
                if m:
                    where = Frame(rel_path(m["path"], repo_root), int(m["line"]), "<module>")
        elif exc_type == "Timeout" or "Timeout >" in (case.message or ""):
            kind = "test_timeout"
        else:
            kind = "test_failure"

        file = where.path if where else case.test_id.split("::")[0]
        out.append(
            RawFinding(
                source="pytest",
                kind=kind,
                rule_id=exc_type,
                message=exc_text,
                file=file,
                line=where.line if where else None,
                symbol=where.func if where else None,
                details=case.output.strip(),
                test_ids=[case.test_id],
                exc_type=exc_type,
                missing_module=missing["mod"] if missing else None,
            )
        )
    return out


# ----------------------------------------------------------------------------- pylint

PYLINT_CATEGORY = {"F": "fatal", "E": "error", "W": "warning", "C": "convention", "R": "refactor", "I": "info"}


def parse_pylint(json_text: str, repo_root: str = "/work") -> list[RawFinding]:
    text = json_text.strip()
    if not text:
        return []
    try:
        items = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("[")  # pylint can print a warning line before the JSON
        items = json.loads(text[start:]) if start >= 0 else []
    out = []
    for it in items:
        msg_id = it.get("message-id", "")
        out.append(
            RawFinding(
                source="pylint",
                kind="lint",
                rule_id=msg_id,
                message=f"{it.get('symbol', '')}: {it.get('message', '')}".strip(": "),
                file=rel_path(it.get("path", ""), repo_root),
                line=it.get("line"),
                symbol=it.get("obj") or None,
                pylint_category=PYLINT_CATEGORY.get(msg_id[:1], it.get("type")),
            )
        )
    return out


# ----------------------------------------------------------------------------- bandit


def parse_bandit(json_text: str, repo_root: str = "/work") -> list[RawFinding]:
    text = json_text.strip()
    if not text:
        return []
    start = text.find("{")
    data = json.loads(text[start:]) if start >= 0 else {}
    out = []
    for r in data.get("results", []):
        code = r.get("code") or ""
        line_no = r.get("line_number")
        # bandit's `code` is a few numbered lines; keep the one that was flagged.
        flagged = next((ln.split(" ", 1)[1] for ln in code.splitlines() if ln.split(" ", 1)[0] == str(line_no) and " " in ln), None)
        out.append(
            RawFinding(
                source="bandit",
                kind="security",
                rule_id=r.get("test_id", ""),
                message=f"{r.get('test_name', '')}: {r.get('issue_text', '')}".strip(": "),
                file=rel_path(r.get("filename", ""), repo_root),
                line=line_no,
                code_line=flagged,
                details=code.strip(),
                tool_severity=(r.get("issue_severity") or "").upper(),
                tool_confidence=(r.get("issue_confidence") or "").upper(),
            )
        )
    return out


# ----------------------------------------------------------------------------- assertion blame

WHERE_CALL_RE = re.compile(r"^E\s+\+\s+where .*? = (?:[A-Za-z_][\w]*\.)*(?P<name>[A-Za-z_]\w*)\(", re.M)


def _import_map(test_source: str) -> dict[str, tuple[str, str]]:
    """Names a test file imports -> (module, original name). `from a.b import f as g` gives {"g": ("a.b", "f")}."""
    import ast

    try:
        tree = ast.parse(test_source)
    except SyntaxError:
        return {}
    names: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                names[alias.asname or alias.name] = (node.module, alias.name)
    return names


def _def_line(source: str, name: str) -> int | None:
    import ast

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
            return node.lineno
    return None


def retarget_assertions(raws: list[RawFinding], read_source, test_paths: list[str]) -> None:
    """A failing `assert` only shows the test in its traceback. When pytest's
    "where X = func(...)" points at a function the test imported from the repo,
    blame that function instead, so related failures group and core modules match.
    `read_source(path)` returns a repo file's text or None."""
    for raw in raws:
        if raw.source != "pytest" or raw.kind != "test_failure" or raw.rule_id != "AssertionError":
            continue
        if not raw.file or not is_test_file(raw.file, test_paths):
            continue
        called = [m["name"] for m in WHERE_CALL_RE.finditer(raw.details)]
        if not called:
            continue
        test_source = read_source(raw.file)
        if not test_source:
            continue
        imports = _import_map(test_source)
        for called_as in called:
            target = imports.get(called_as)
            if not target:
                continue
            module, name = target
            base = module.replace(".", "/")
            for candidate in (f"{base}.py", f"{base}/__init__.py", f"src/{base}.py", f"src/{base}/__init__.py"):
                source = read_source(candidate)
                if source is None:
                    continue
                line = _def_line(source, name)
                if line is None:
                    continue
                raw.details = f"Assertion failed on the value returned by {name}() in {candidate}.\n\n{raw.details}"
                raw.file, raw.line, raw.symbol = candidate, line, name
                break
            else:
                continue
            break
