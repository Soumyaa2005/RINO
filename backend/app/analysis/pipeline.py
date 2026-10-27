"""One analysis run, end to end. Runs in the RQ worker.

  clone -> install -> tests -> flaky check -> static checks -> triage

Each step's status and log are saved as it goes, so the dashboard can show
progress. Repo code only ever runs inside the sandbox; the clone in the worker
is only read (for code lines and module lookups) and deleted afterwards.
"""

import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.analysis.parsers import findings_from_tests, parse_bandit, parse_junit, parse_pylint, retarget_assertions
from app.analysis.rules import RulesError, load_rules
from app.analysis.sandbox import Sandbox, make_sandbox
from app.analysis.triage import TriageInput, triage
from app.config import Settings, get_settings
from app.db import SessionLocal
from app.git_providers.github import get_git_provider
from app.models import Finding, FindingCategory, Run, RunnerType, RunStatus, RunStep, TestResult, utcnow

log = logging.getLogger(__name__)

STEPS = ["clone", "install", "tests", "flaky_check", "static_checks", "triage"]
FINISHED_OK = (RunStatus.completed, RunStatus.no_tests, RunStatus.timed_out)
TOKEN_RE = re.compile(r"x-access-token:[^@\s]+@")


class StepFailed(Exception):
    def __init__(self, status: RunStatus, message: str):
        super().__init__(message)
        self.status = status


class RunTimedOut(Exception):
    pass


def _provider():
    return get_git_provider()


def _scrub(text: str, secrets: list[str]) -> str:
    text = TOKEN_RE.sub("x-access-token:***@", text)
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


class _Tracker:
    """Writes step progress to the database as the run goes."""

    def __init__(self, db: Session, run: Run, secrets: list[str]):
        self.db, self.run, self.secrets = db, run, secrets
        self.steps = {s.name: s for s in run.steps}

    def start(self, name: str) -> None:
        step = self.steps[name]
        step.status, step.started_at = "running", utcnow()
        self.db.commit()

    def log(self, name: str, text: str) -> None:
        step = self.steps[name]
        step.log = ((step.log or "") + _scrub(text, self.secrets).rstrip() + "\n")[-100_000:]
        self.db.commit()

    def finish(self, name: str, status: str = "done") -> None:
        step = self.steps[name]
        step.status, step.finished_at = status, utcnow()
        self.db.commit()

    def skip_rest(self) -> None:
        for step in self.steps.values():
            if step.status == "pending":
                step.status = "skipped"
            elif step.status == "running":
                step.status, step.finished_at = "failed", utcnow()
        self.db.commit()


def create_steps(run: Run) -> None:
    run.steps = [RunStep(position=i, name=name, status="pending", log="") for i, name in enumerate(STEPS)]


def run_analysis(run_id: str) -> None:
    """Entry point for the worker."""
    settings = get_settings()
    with SessionLocal() as db:
        run = db.get(Run, uuid.UUID(str(run_id)))
        if run is None or run.status != RunStatus.queued:
            return
        run.status, run.started_at = RunStatus.running, utcnow()
        db.commit()
        _execute(db, run, settings)


def _execute(db: Session, run: Run, settings: Settings) -> None:
    repo = run.repo
    cfg = repo.test_config
    workdir = tempfile.mkdtemp(prefix="rino-clone-")
    repo_dir = os.path.join(workdir, "repo")
    secrets: list[str] = []
    tracker = _Tracker(db, run, secrets)
    deadline = time.monotonic() + settings.run_timeout_seconds
    sandbox: Sandbox | None = None
    partial = False

    def remaining() -> int:
        left = int(deadline - time.monotonic())
        if left <= 0:
            raise RunTimedOut()
        return left

    try:
        if cfg is None or run.runner != RunnerType.sandbox:
            raise StepFailed(RunStatus.failed, "This repo's tests aren't set to run in the Rino sandbox")
        try:
            rules = load_rules(settings.rules_path)
        except RulesError as exc:
            raise StepFailed(RunStatus.failed, str(exc))

        # ---------------- clone
        tracker.start("clone")
        try:
            url = _provider().clone_url(repo.installation.installation_id, repo.full_name)
        except Exception as exc:
            raise StepFailed(RunStatus.failed, f"Couldn't get access to the repository: {exc}")
        token = TOKEN_RE.search(url)
        if token:
            secrets.append(token.group(0)[len("x-access-token:"):-1])
        proc = subprocess.run(
            ["git", "clone", "--depth", "1", "--single-branch", "--branch", run.branch, "--", url, repo_dir],
            capture_output=True, text=True, timeout=min(300, remaining()),
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        if proc.returncode != 0:
            tracker.log("clone", proc.stderr)
            raise StepFailed(RunStatus.failed, f"git clone failed: {_scrub(proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else 'unknown error', secrets)}")
        sha = subprocess.run(["git", "-C", repo_dir, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        run.commit_sha = sha or None
        # The .git folder holds the access token in its config; it never goes near the sandbox.
        shutil.rmtree(os.path.join(repo_dir, ".git"), ignore_errors=True)
        tracker.log("clone", f"Cloned {repo.full_name}@{run.branch} ({sha[:12]})")
        tracker.finish("clone")

        # ---------------- install
        tracker.start("install")
        sandbox = make_sandbox(settings, str(run.id))
        sandbox.start(repo_dir, cfg.python_version)
        if cfg.setup_command:
            tracker.log("install", f"$ {cfg.setup_command}")
            res = sandbox.run([cfg.setup_command], timeout=remaining(), shell=True)
            tracker.log("install", res.output)
            if res.timed_out:
                raise RunTimedOut()
            if res.exit_code != 0:
                raise StepFailed(RunStatus.setup_failed, f"The setup command failed (exit code {res.exit_code}). See the install log.")
        tools = settings.sandbox_tools.split()
        res = sandbox.run(["python", "-m", "pip", "install", "-q", *tools], timeout=remaining())
        if res.exit_code != 0:
            tracker.log("install", res.output)
            raise StepFailed(RunStatus.setup_failed, "Couldn't install Rino's test tools (pytest, pylint, bandit) in the sandbox.")
        sandbox.cut_network()
        tracker.log("install", "Dependencies installed. Network access removed for the rest of the run.")
        tracker.finish("install")

        # ---------------- tests
        tracker.start("tests")
        junit_path = sandbox.results_path("junit.xml")
        test_cmd = _as_module(shlex.split(cfg.test_command or "pytest")) + [
            f"--junitxml={junit_path}", "-o", "junit_family=xunit2", "--tb=short", "-p", "no:cacheprovider",
            # A module that fails to import shouldn't stop every other test from running.
            "--continue-on-collection-errors",
            f"--timeout={settings.per_test_timeout_seconds}",
        ]
        cases = []
        no_tests = False
        for attempt in (1, 2):
            tracker.log("tests", f"$ {cfg.test_command}  (attempt {attempt})")
            res = sandbox.run(test_cmd, timeout=remaining())
            tracker.log("tests", res.output[-20_000:])
            if res.timed_out:
                partial = True
                break
            xml = sandbox.read_file(junit_path)
            if res.exit_code == 5:
                no_tests = True
                break
            if res.exit_code in (0, 1) or (res.exit_code == 2 and xml):
                cases = parse_junit(xml or "<testsuites/>", file_exists=lambda p: os.path.isfile(os.path.join(repo_dir, p)))
                break
            if attempt == 2:
                raise StepFailed(RunStatus.setup_failed, f"pytest couldn't run (exit code {res.exit_code}). See the tests log.")
        counts = {o: sum(1 for c in cases if c.outcome == o) for o in ("passed", "failed", "error", "skipped")}
        tracker.log("tests", "No tests were found." if no_tests else f"{len(cases)} tests: " + ", ".join(f"{v} {k}" for k, v in counts.items()))
        tracker.finish("tests")

        # ---------------- flaky check (rule 1)
        tracker.start("flaky_check")
        flaky: set[str] = set()
        to_rerun = [c.test_id for c in cases if c.outcome in ("failed", "error") and not c.collection_error]
        to_rerun = to_rerun[: rules.not_a_bug.max_tests_to_rerun]
        if partial or not to_rerun or rules.not_a_bug.flaky_reruns == 0:
            tracker.log("flaky_check", "Nothing to re-run.")
        for test_id in to_rerun if not partial else []:
            for _ in range(rules.not_a_bug.flaky_reruns):
                r = sandbox.run(
                    ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--timeout={settings.per_test_timeout_seconds}", test_id],
                    timeout=remaining(),
                )
                if r.exit_code == 0:
                    flaky.add(test_id)
                    break
        if to_rerun and not partial:
            tracker.log("flaky_check", f"Re-ran {len(to_rerun)} failing test(s); {len(flaky)} passed on re-run (flaky).")
        tracker.finish("flaky_check")

        # ---------------- static checks
        tracker.start("static_checks")
        ignore = ",".join(sorted({p.strip("/").split("/")[-1] for p in rules.noise.exclude_paths if p.strip("/")}))
        pylint_out, bandit_out = sandbox.results_path("pylint.json"), sandbox.results_path("bandit.json")
        r = sandbox.run(
            ["python", "-m", "pylint", "--output-format=json", f"--output={pylint_out}", "--recursive=y", f"--ignore={ignore}", "."],
            timeout=remaining(),
        )
        pylint_raw = parse_pylint(sandbox.read_file(pylint_out) or "", sandbox.repo_root)
        if r.exit_code & 32:  # usage error
            tracker.log("static_checks", f"pylint couldn't run: {r.output[-2000:]}")
        excludes = ",".join(f"./{p.strip('/')}" for p in rules.noise.exclude_paths)
        r = sandbox.run(["python", "-m", "bandit", "-r", ".", "-f", "json", "-o", bandit_out, "-q", "-x", excludes], timeout=remaining())
        bandit_raw = parse_bandit(sandbox.read_file(bandit_out) or "", sandbox.repo_root)
        if r.exit_code not in (0, 1):
            tracker.log("static_checks", f"bandit couldn't run: {r.output[-2000:]}")
        tracker.log("static_checks", f"pylint: {len(pylint_raw)} messages. bandit: {len(bandit_raw)} issues.")
        tracker.finish("static_checks")

        # ---------------- triage
        tracker.start("triage")
        _triage_and_save(db, run, rules, repo_dir, sandbox.repo_root, cases, flaky, pylint_raw, bandit_raw, tracker)
        tracker.finish("triage")

        run.status = RunStatus.timed_out if partial else (RunStatus.no_tests if no_tests else RunStatus.completed)
        if partial:
            run.error = "The run hit the time limit. Results so far are kept and marked incomplete."
        elif no_tests:
            run.error = "pytest found no tests. Static checks still ran."

    except RunTimedOut:
        run.status = RunStatus.timed_out
        run.error = f"The run went over {settings.run_timeout_seconds // 60} minutes and was stopped."
    except StepFailed as exc:
        run.status, run.error = exc.status, _scrub(str(exc), secrets)
    except Exception as exc:  # never leave a run stuck in "running"
        log.exception("Run %s crashed", run.id)
        run.status, run.error = RunStatus.failed, _scrub(f"Rino hit an internal error: {type(exc).__name__}: {exc}", secrets)
    finally:
        if sandbox is not None:
            sandbox.close()
        shutil.rmtree(workdir, ignore_errors=True)
        tracker.skip_rest()
        run.finished_at = utcnow()
        db.commit()


def _as_module(parts: list[str]) -> list[str]:
    """Run pytest as `python -m pytest`: uses the sandbox's own Python and puts the repo
    root on the import path, so `tests/` can import the project like it does locally."""
    if parts[:1] == ["pytest"]:
        return ["python", "-m", "pytest", *parts[1:]]
    if parts[:3] == ["python3", "-m", "pytest"]:
        return ["python", "-m", "pytest", *parts[3:]]
    return parts


def _repo_has_module(repo_dir: str):
    def check(name: str) -> bool:
        for base in ("", "src"):
            root = os.path.join(repo_dir, base)
            if os.path.isfile(os.path.join(root, f"{name}.py")) or os.path.isdir(os.path.join(root, name)):
                return True
        return False

    return check


def _source_reader(repo_dir: str):
    root = os.path.normpath(repo_dir)

    def read(path: str) -> str | None:
        full = os.path.normpath(os.path.join(root, path))
        if not full.startswith(root + os.sep) or not os.path.isfile(full):
            return None  # never read outside the clone
        with open(full, encoding="utf-8", errors="replace") as fh:
            return fh.read()

    return read


def _line_reader(repo_dir: str):
    cache: dict[str, list[str]] = {}

    def read(path: str, line: int) -> str | None:
        full = os.path.normpath(os.path.join(repo_dir, path))
        if not full.startswith(os.path.normpath(repo_dir) + os.sep):
            return None  # never read outside the clone
        if path not in cache:
            try:
                with open(full, encoding="utf-8", errors="replace") as fh:
                    cache[path] = fh.read().splitlines()
            except OSError:
                cache[path] = []
        lines = cache[path]
        return lines[line - 1] if 0 < line <= len(lines) else None

    return read


def _previous_run(db: Session, run: Run) -> Run | None:
    return db.scalars(
        select(Run)
        .where(
            Run.repo_id == run.repo_id,
            Run.branch == run.branch,
            Run.id != run.id,
            Run.status.in_(FINISHED_OK),
            Run.created_at < run.created_at,
        )
        .order_by(Run.created_at.desc())
        .limit(1)
    ).first()


def _triage_and_save(db, run, rules, repo_dir, sandbox_root, cases, flaky, pylint_raw, bandit_raw, tracker) -> None:
    prev = _previous_run(db, run)
    prev_passed: set[str] = set()
    prev_fps: set[str] = set()
    if prev is not None:
        prev_passed = set(db.scalars(select(TestResult.test_id).where(TestResult.run_id == prev.id, TestResult.outcome == "passed")).all())
        prev_fps = set(db.scalars(select(Finding.fingerprint).where(Finding.run_id == prev.id, Finding.category == FindingCategory.code)).all())

    test_raw = findings_from_tests(cases, rules.noise.test_paths, sandbox_root)
    retarget_assertions(test_raw, _source_reader(repo_dir), rules.noise.test_paths)
    raw = test_raw + pylint_raw + bandit_raw
    result = triage(
        TriageInput(
            raw=raw,
            flaky_test_ids=flaky,
            previous_passed=prev_passed,
            previous_fingerprints=prev_fps,
            has_previous_run=prev is not None,
            repo_has_module=_repo_has_module(repo_dir),
            read_line=_line_reader(repo_dir),
        ),
        rules,
    )

    for c in cases:
        db.add(
            TestResult(
                run_id=run.id, test_id=c.test_id[:500],
                outcome="flaky" if c.test_id in flaky else c.outcome,
                duration=c.duration, message=(c.message or None), output=(c.output[-20_000:] or None),
            )
        )
    for f in result.findings:
        db.add(
            Finding(
                run_id=run.id, repo_id=run.repo_id, fingerprint=f.fingerprint, category=f.category,
                source=f.source, kind=f.kind, rule_id=f.rule_id[:100], severity=f.severity,
                base_severity=f.base_severity, reason=f.reason, adjustments=f.adjustments, action=f.action,
                priority=f.priority, file=f.file, line=f.line, symbol=(f.symbol or None) and f.symbol[:255],
                message=f.message, code_line=f.code_line, details=(f.details[-20_000:] if f.details else None),
                test_ids=f.test_ids, occurrences=f.occurrences, also_reported_by=f.also_reported_by,
                is_new=f.is_new, regression=f.regression,
            )
        )
    counts = result.counts()
    final = ["flaky" if c.test_id in flaky else c.outcome for c in cases]
    tests = {o: final.count(o) for o in ("passed", "failed", "error", "skipped", "flaky")}
    tests["total"] = len(cases)
    run.summary = {**counts, "tests": tests, "filtered_by": dict(result.filtered), "previous_run_id": str(prev.id) if prev else None}
    tracker.log(
        "triage",
        f"{counts['critical']} critical, {counts['high']} high, {counts['medium']} medium, {counts['low']} low. "
        f"{counts['flaky']} flaky, {counts['environment']} environment, {counts['filtered']} filtered as noise.",
    )
