"""Start analysis runs and read their results (any signed-in member)."""

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import jobs
from app.analysis.pipeline import create_steps
from app.db import get_db
from app.git_providers.base import GitProvider, GitProviderError
from app.git_providers.github import get_git_provider
from app.models import ConfigStatus, Finding, Repo, Run, RunnerType, RunStatus, TestResult, User
from app.routers.repos import _visible
from app.security import require_member
from app.services import audit

router = APIRouter(tags=["runs"])
ACTIVE = (RunStatus.queued, RunStatus.running)


class StartRunIn(BaseModel):
    branch: str


class StepOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    name: str
    status: str
    log: str
    started_at: datetime | None
    finished_at: datetime | None


class RunOut(BaseModel):
    id: uuid.UUID
    repo_id: uuid.UUID
    repo_full_name: str
    branch: str
    commit_sha: str | None
    runner: RunnerType
    status: RunStatus
    error: str | None
    summary: dict
    started_by: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    steps: list[StepOut] | None = None

    @classmethod
    def build(cls, run: Run, with_steps: bool = False) -> "RunOut":
        return cls(
            id=run.id, repo_id=run.repo_id, repo_full_name=run.repo.full_name, branch=run.branch,
            commit_sha=run.commit_sha, runner=run.runner, status=run.status, error=run.error,
            summary=run.summary or {}, started_by=run.started_by.github_login if run.started_by else None,
            created_at=run.created_at, started_at=run.started_at, finished_at=run.finished_at,
            steps=[StepOut.model_validate(s) for s in run.steps] if with_steps else None,
        )


class FindingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    category: str
    source: str
    kind: str
    rule_id: str
    severity: str | None
    base_severity: str | None
    reason: str
    adjustments: list[str]
    action: str
    priority: int
    file: str | None
    line: int | None
    symbol: str | None
    message: str
    code_line: str | None
    details: str | None
    test_ids: list[str]
    occurrences: int
    also_reported_by: list[str]
    is_new: bool
    regression: bool
    explanation: str | None


class TestResultOut(BaseModel):
    __test__ = False
    model_config = ConfigDict(from_attributes=True)
    test_id: str
    outcome: str
    duration: float
    message: str | None
    output: str | None


def _member_repo(db: Session, user: User, repo_id: uuid.UUID) -> Repo:
    repo = db.scalars(_visible(user.org_id).where(Repo.id == repo_id)).first()
    if repo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Repository not found")
    return repo


def _member_run(db: Session, user: User, run_id: uuid.UUID) -> Run:
    run = db.get(Run, run_id)
    if run is None or run.org_id != user.org_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
    return run


@router.post("/api/repos/{repo_id}/runs", response_model=RunOut, status_code=status.HTTP_201_CREATED)
def start_run(
    repo_id: uuid.UUID,
    body: StartRunIn,
    user: User = Depends(require_member),
    db: Session = Depends(get_db),
    provider: GitProvider = Depends(get_git_provider),
) -> RunOut:
    repo = _member_repo(db, user, repo_id)
    cfg = repo.test_config
    if cfg is None or cfg.status != ConfigStatus.ready:
        raise HTTPException(status.HTTP_409_CONFLICT, "This repo's test environment isn't Ready yet. An Admin can fix it in Repository Setup.")
    if cfg.runner != RunnerType.sandbox:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Running tests through GitHub Actions or a dev instance arrives in build step 8. Set this repo to Rino sandbox for now.",
        )
    try:
        branches = provider.list_branches(repo.installation.installation_id, repo.full_name)
    except GitProviderError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc))
    if body.branch not in branches:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "That branch doesn't exist on GitHub")
    busy = db.scalars(select(Run).where(Run.repo_id == repo.id, Run.status.in_(ACTIVE))).first()
    if busy is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "An analysis is already running for this repository")

    run = Run(
        org_id=user.org_id, repo_id=repo.id, branch=body.branch, runner=cfg.runner,
        status=RunStatus.queued, started_by_id=user.id, summary={},
    )
    create_steps(run)
    db.add(run)
    db.flush()
    audit(db, "run.started", org_id=user.org_id, actor=user, target_type="run", target_id=str(run.id),
          details={"repo": repo.full_name, "branch": body.branch})
    db.commit()

    try:
        jobs.enqueue_run(str(run.id))
    except Exception as exc:
        db.refresh(run)
        if run.status == RunStatus.queued:
            run.status, run.error = RunStatus.failed, f"Couldn't queue the analysis: {type(exc).__name__}. Is the worker running?"
            db.commit()
    db.refresh(run)
    return RunOut.build(run, with_steps=True)


@router.get("/api/repos/{repo_id}/runs", response_model=list[RunOut])
def list_runs(
    repo_id: uuid.UUID,
    branch: str | None = None,
    limit: int = Query(20, ge=1, le=100),
    user: User = Depends(require_member),
    db: Session = Depends(get_db),
) -> list[RunOut]:
    repo = _member_repo(db, user, repo_id)
    q = select(Run).where(Run.repo_id == repo.id)
    if branch:
        q = q.where(Run.branch == branch)
    return [RunOut.build(r) for r in db.scalars(q.order_by(Run.created_at.desc()).limit(limit)).all()]


@router.get("/api/runs/{run_id}", response_model=RunOut)
def get_run(run_id: uuid.UUID, user: User = Depends(require_member), db: Session = Depends(get_db)) -> RunOut:
    return RunOut.build(_member_run(db, user, run_id), with_steps=True)


@router.get("/api/runs/{run_id}/findings", response_model=list[FindingOut])
def get_findings(run_id: uuid.UUID, user: User = Depends(require_member), db: Session = Depends(get_db)) -> list[Finding]:
    run = _member_run(db, user, run_id)
    return list(db.scalars(select(Finding).where(Finding.run_id == run.id).order_by(Finding.priority)).all())


@router.get("/api/runs/{run_id}/tests", response_model=list[TestResultOut])
def get_tests(run_id: uuid.UUID, user: User = Depends(require_member), db: Session = Depends(get_db)) -> list[TestResult]:
    run = _member_run(db, user, run_id)
    order = {"failed": 0, "error": 0, "flaky": 1, "skipped": 2, "passed": 3}
    rows = db.scalars(select(TestResult).where(TestResult.run_id == run.id)).all()
    return sorted(rows, key=lambda t: (order.get(t.outcome, 9), t.test_id))
