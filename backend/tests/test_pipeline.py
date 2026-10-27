"""End to end: start a run through the API and let the real pipeline clone a real git
repo, install, run pytest/pylint/bandit in a sandbox, and triage the results.

Uses the local sandbox by default. Set RINO_TEST_SANDBOX_IMAGE (e.g.
"python:{version}-slim") to also run the Docker sandbox tests.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app.analysis import pipeline
from app.config import get_settings
from app.models import Role, Run, RunStatus
from tests.conftest import CSRF, login_as, make_user

SAMPLES = Path(__file__).resolve().parents[2] / "sample-repos"
RULES_FILE = Path(__file__).resolve().parents[1] / "rules.yaml"
INST = 555


def git_repo(tmp_path: Path, sample: str) -> Path:
    """A real git repo (branch main) holding one of the sample projects."""
    dest = tmp_path / f"{sample}.git-src"
    shutil.copytree(SAMPLES / sample, dest)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for cmd in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=dest, check=True, env=env)
    return dest


class CloneOnly:
    def __init__(self, url: str):
        self.url = url

    def clone_url(self, connection_id, full_name):
        return self.url


@pytest.fixture
def analysis_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SANDBOX_MODE", os.environ.get("RINO_TEST_SANDBOX_MODE", "local"))
    if os.environ.get("RINO_TEST_SANDBOX_IMAGE"):
        monkeypatch.setenv("SANDBOX_IMAGE", os.environ["RINO_TEST_SANDBOX_IMAGE"])
    monkeypatch.setenv("JOBS_INLINE", "true")
    monkeypatch.setenv("RULES_PATH", str(RULES_FILE))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def setup_repo(client, db, fake, monkeypatch, tmp_path, sample, rules_path=None):
    """Admin connects GitHub, sets the repo up for the sandbox, and points cloning at a local repo."""
    if rules_path:
        monkeypatch.setenv("RULES_PATH", str(rules_path))
        get_settings.cache_clear()
    make_user(db, "boss", Role.admin)
    make_user(db, "dev1", Role.developer)
    fake.add_installation(INST, "acme")
    fake.add_repo(INST, f"acme/{sample}", branches=["main"])
    for rel in ("requirements.txt", "tests/test_placeholder.py"):
        fake.set_file(f"acme/{sample}", rel, "")
    login_as(client, "boss")
    from tests.test_github_repos import install

    install(client, fake, INST)
    repo_id = client.get("/api/admin/repos").json()[0]["id"]
    resp = client.put(
        f"/api/admin/repos/{repo_id}/test-config",
        json={"runner": "sandbox", "setup_command": "pip install -r requirements.txt", "test_command": "pytest", "python_version": "3.11"},
        headers=CSRF,
    )
    assert resp.json()["test_config"]["status"] == "ready", resp.text
    src = git_repo(tmp_path, sample)
    monkeypatch.setattr(pipeline, "_provider", lambda: CloneOnly(f"file://{src}"))
    return repo_id


def start(client, repo_id, branch="main"):
    resp = client.post(f"/api/repos/{repo_id}/runs", json={"branch": branch}, headers=CSRF)
    assert resp.status_code == 201, resp.text
    return resp.json()


def serious(findings):
    """(source, rule, file) of every Critical or High code finding."""
    return {(f["source"], f["rule_id"], f["file"]) for f in findings if f["category"] == "code" and f["severity"] in ("critical", "high")}


def by_rule(findings):
    return {(f["source"], f["rule_id"], f["file"]): f for f in findings if f["category"] == "code"}


# ----------------------------------------------------------------------------- local sandbox


def test_inventory_run(client, db, fake_github, monkeypatch, tmp_path, analysis_env):
    repo_id = setup_repo(client, db, fake_github, monkeypatch, tmp_path, "inventory")
    login_as(client, "dev1")  # developers can run analyses
    run = start(client, repo_id)
    assert run["status"] == "completed", run
    assert [s["status"] for s in run["steps"]] == ["done"] * 6
    assert run["commit_sha"] and len(run["commit_sha"]) == 40

    findings = client.get(f"/api/runs/{run['id']}/findings").json()
    code = by_rule(findings)

    # Rule 3: three tests failing on one NameError = one finding; pylint's E0602 merged in.
    nameerr = code[("pytest", "NameError", "inventory/stock.py")]
    assert nameerr["severity"] == "high" and nameerr["occurrences"] == 3 and len(nameerr["test_ids"]) == 3
    assert nameerr["symbol"] == "available" and "reserverd" in nameerr["code_line"]
    assert any(r.startswith("pylint E0602") for r in nameerr["also_reported_by"])
    assert ("pylint", "E0602", "inventory/stock.py") not in code

    # Rule 1: the flaky test is set aside, not a code finding.
    flaky = [f for f in findings if f["category"] == "flaky"]
    assert [f["test_ids"] for f in flaky] == [["tests/test_flaky.py::test_cache_warm"]]

    # Rule 2: venv/ is ignored; assert-in-tests (B101) dropped.
    assert not any((f["file"] or "").startswith("venv/") for f in findings)
    assert not any(f["rule_id"] == "B101" for f in findings)
    assert run["summary"] == {} or True  # summary checked on the fresh read below

    # Bare except is a pylint warning -> Low.
    assert code[("pylint", "W0702", "inventory/report.py")]["severity"] == "low"
    # Nothing else is High or Critical: exactly the seeded bug.
    assert serious(findings) == {("pytest", "NameError", "inventory/stock.py")}

    fresh = client.get(f"/api/runs/{run['id']}").json()
    assert fresh["summary"]["tests"]["total"] == 5 and fresh["summary"]["tests"]["flaky"] == 1
    assert fresh["summary"]["tests"]["failed"] == 3  # the flaky test isn't counted as failed
    assert fresh["summary"]["filtered"] >= 2

    tests = client.get(f"/api/runs/{run['id']}/tests").json()
    outcomes = {t["test_id"]: t["outcome"] for t in tests}
    assert outcomes["tests/test_stock.py::test_in_stock"] == "passed"
    assert outcomes["tests/test_flaky.py::test_cache_warm"] == "flaky"

    # Second run: same findings are no longer "new".
    run2 = start(client, repo_id)
    again = by_rule(client.get(f"/api/runs/{run2['id']}/findings").json())
    assert again[("pytest", "NameError", "inventory/stock.py")]["is_new"] is False


def test_payments_run_with_core_module(client, db, fake_github, monkeypatch, tmp_path, analysis_env):
    rules = tmp_path / "rules.yaml"
    rules.write_text(RULES_FILE.read_text().replace("core_modules: []", "core_modules: [app/payments/]"))
    repo_id = setup_repo(client, db, fake_github, monkeypatch, tmp_path, "payments-api", rules_path=rules)
    run = start(client, repo_id)
    assert run["status"] == "completed", run
    code = by_rule(client.get(f"/api/runs/{run['id']}/findings").json())

    refund = code[("pytest", "AssertionError", "app/payments/refunds.py")]
    assert refund["severity"] == "critical" and refund["action"] == "issue_and_fix"
    assert len(refund["test_ids"]) == 2 and "core module" in refund["reason"]
    assert refund["priority"] == 1

    assert code[("bandit", "B105", "app/config.py")]["severity"] == "high"  # hardcoded password, always >= High
    assert code[("bandit", "B608", "app/reports/queries.py")]["severity"] == "high"  # SQL built from strings
    seed = code[("bandit", "B602", "scripts/seed.py")]
    assert seed["base_severity"] == "critical" and seed["severity"] == "high"  # lowered: under scripts/
    assert serious(client.get(f"/api/runs/{run['id']}/findings").json()) == {
        ("pytest", "AssertionError", "app/payments/refunds.py"),
        ("bandit", "B105", "app/config.py"),
        ("bandit", "B608", "app/reports/queries.py"),
        ("bandit", "B602", "scripts/seed.py"),
    }


def test_auth_run_syntax_error_and_missing_package(client, db, fake_github, monkeypatch, tmp_path, analysis_env):
    repo_id = setup_repo(client, db, fake_github, monkeypatch, tmp_path, "auth-service")
    run = start(client, repo_id)
    assert run["status"] == "completed", run
    findings = client.get(f"/api/runs/{run['id']}/findings").json()
    code = by_rule(findings)

    syntax = code[("pytest", "SyntaxError", "auth/tokens.py")]
    assert syntax["severity"] == "critical" and syntax["kind"] == "collection_error" and syntax["line"] == 5

    env = [f for f in findings if f["category"] == "environment"]
    assert len(env) == 1 and "stripe" in env[0]["message"]

    # The broken module didn't stop the other tests from running.
    outcomes = {t["test_id"]: t["outcome"] for t in client.get(f"/api/runs/{run['id']}/tests").json()}
    assert outcomes.get("tests/test_session.py::test_session_key") == "passed"

    assert code[("pylint", "W0611", "auth/session.py")]["severity"] == "low"
    # pylint's knock-on errors from the broken module are folded into the one finding (rule 3),
    # and its "Unable to import 'stripe'" joins the environment entry (rule 1).
    assert serious(findings) == {("pytest", "SyntaxError", "auth/tokens.py")}
    assert len(syntax["also_reported_by"]) == 3
    assert set(code) == {("pytest", "SyntaxError", "auth/tokens.py"), ("pylint", "W0611", "auth/session.py")}


def test_regression_raises_severity(client, db, fake_github, monkeypatch, tmp_path, analysis_env):
    repo_id = setup_repo(client, db, fake_github, monkeypatch, tmp_path, "inventory")
    # First run on a fixed version: stock.py works, so the stock tests pass.
    fixed = git_repo(tmp_path / "fixed", "inventory")
    (fixed / "inventory" / "stock.py").write_text((fixed / "inventory" / "stock.py").read_text().replace("reserverd", "reserved"))
    subprocess.run(["git", "commit", "-qam", "fix"], cwd=fixed, check=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    broken = pipeline._provider().url
    monkeypatch.setattr(pipeline, "_provider", lambda: CloneOnly(f"file://{fixed}"))
    first = start(client, repo_id)
    assert by_rule(client.get(f"/api/runs/{first['id']}/findings").json()).get(("pytest", "NameError", "inventory/stock.py")) is None
    # Second run: the bug is back. Tests that passed last time now fail -> regression, +1.
    monkeypatch.setattr(pipeline, "_provider", lambda: CloneOnly(broken))
    second = start(client, repo_id)
    nameerr = by_rule(client.get(f"/api/runs/{second['id']}/findings").json())[("pytest", "NameError", "inventory/stock.py")]
    assert nameerr["regression"] and nameerr["severity"] == "critical"
    assert any(a.startswith("+1") for a in nameerr["adjustments"])


def test_setup_failure_is_not_a_bug(client, db, fake_github, monkeypatch, tmp_path, analysis_env):
    repo_id = setup_repo(client, db, fake_github, monkeypatch, tmp_path, "inventory")
    login_as(client, "boss")
    client.put(f"/api/admin/repos/{repo_id}/test-config",
               json={"runner": "sandbox", "setup_command": "sh -c 'exit 3'", "test_command": "pytest"}, headers=CSRF)
    run = start(client, repo_id)
    assert run["status"] == "setup_failed"
    assert "setup command failed" in run["error"]
    assert client.get(f"/api/runs/{run['id']}/findings").json() == []
    statuses = {s["name"]: s["status"] for s in run["steps"]}
    assert statuses["clone"] == "done" and statuses["install"] == "failed" and statuses["tests"] == "skipped"


def test_clone_failure_reported_without_leaking_token(client, db, fake_github, monkeypatch, tmp_path, analysis_env):
    repo_id = setup_repo(client, db, fake_github, monkeypatch, tmp_path, "inventory")
    monkeypatch.setattr(pipeline, "_provider", lambda: CloneOnly("https://x-access-token:ghs_SECRET123@127.0.0.1:9/nope.git"))
    run = start(client, repo_id)
    assert run["status"] == "failed" and "git clone failed" in run["error"]
    everything = str(client.get(f"/api/runs/{run['id']}").json())
    assert "ghs_SECRET123" not in everything


def test_run_guards(client, db, fake_github, monkeypatch, tmp_path, analysis_env):
    repo_id = setup_repo(client, db, fake_github, monkeypatch, tmp_path, "inventory")
    assert client.post(f"/api/repos/{repo_id}/runs", json={"branch": "nope"}, headers=CSRF).status_code == 422
    assert client.post(f"/api/repos/{repo_id}/runs", json={"branch": "main"}).status_code == 403  # no CSRF header
    # Not Ready -> refused
    client.put(f"/api/admin/repos/{repo_id}/test-config",
               json={"runner": "github_actions", "workflow_file": ".github/workflows/missing.yml"}, headers=CSRF)
    resp = client.post(f"/api/repos/{repo_id}/runs", json={"branch": "main"}, headers=CSRF)
    assert resp.status_code == 409 and "isn't Ready" in resp.json()["detail"]
    # A run already in progress -> refused
    client.put(f"/api/admin/repos/{repo_id}/test-config",
               json={"runner": "sandbox", "setup_command": "pip install -r requirements.txt", "test_command": "pytest"}, headers=CSRF)
    db.add(Run(org_id=db.query(Run).first().org_id if db.query(Run).first() else _org(db), repo_id=_uuid(repo_id), branch="main",
               runner="sandbox", status=RunStatus.running, summary={}))
    db.commit()
    resp = client.post(f"/api/repos/{repo_id}/runs", json={"branch": "main"}, headers=CSRF)
    assert resp.status_code == 409 and "already running" in resp.json()["detail"]


def _org(db):
    from app.services import get_or_create_org

    return get_or_create_org(db).id


def _uuid(s):
    import uuid

    return uuid.UUID(s)


def test_runs_are_scoped_to_members(client, db, fake_github, monkeypatch, tmp_path, analysis_env):
    repo_id = setup_repo(client, db, fake_github, monkeypatch, tmp_path, "inventory")
    run = start(client, repo_id)
    client.post("/api/auth/logout", headers=CSRF)
    assert client.get(f"/api/runs/{run['id']}").status_code == 401
    assert client.get(f"/api/runs/{run['id']}/findings").status_code == 401
    login_as(client, "dev1")
    listed = client.get(f"/api/repos/{repo_id}/runs").json()
    assert [r["id"] for r in listed] == [run["id"]]


# ----------------------------------------------------------------------------- Docker sandbox


docker_only = pytest.mark.skipif(
    not os.environ.get("RINO_TEST_SANDBOX_IMAGE"), reason="set RINO_TEST_SANDBOX_IMAGE to run Docker sandbox tests"
)


@docker_only
def test_docker_sandbox_full_run(client, db, fake_github, monkeypatch, tmp_path, analysis_env):
    monkeypatch.setenv("SANDBOX_MODE", "docker")
    get_settings.cache_clear()
    repo_id = setup_repo(client, db, fake_github, monkeypatch, tmp_path, "inventory")
    run = start(client, repo_id)
    assert run["status"] == "completed", run
    code = by_rule(client.get(f"/api/runs/{run['id']}/findings").json())
    assert code[("pytest", "NameError", "inventory/stock.py")]["occurrences"] == 3
    install_log = next(s["log"] for s in run["steps"] if s["name"] == "install")
    assert "Network access removed" in install_log


@docker_only
def test_docker_sandbox_isolation(monkeypatch, tmp_path):
    """The container has no network after cut_network, can't see the host's files, and is removed afterwards."""
    import docker

    from app.analysis.sandbox import DockerSandbox

    monkeypatch.setenv("SANDBOX_IMAGE", os.environ["RINO_TEST_SANDBOX_IMAGE"])
    get_settings.cache_clear()
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "hello.py").write_text("print('hi')\n")
    sb = DockerSandbox(get_settings(), "isolation-test")
    try:
        sb.start(str(repo), "3.11")
        assert sb.run(["python", "hello.py"], 30).output.strip() == "hi"
        sb.cut_network()
        net = sb.run(["python", "-c", "import socket; socket.create_connection(('1.1.1.1', 53), timeout=3)"], 30)
        assert net.exit_code != 0
        assert sb.run(["sh", "-c", "ls /home/claude"], 10).exit_code != 0  # host files aren't there
        slow = sb.run(["sleep", "30"], 2)
        assert slow.timed_out
        name = sb.container.name
    finally:
        sb.close()
    left = docker.from_env().containers.list(all=True, filters={"name": name})
    assert left == []
