"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";

import { PageHeader, useMe } from "@/components/AppShell";
import { useRepoSelection } from "@/components/RepoSelection";
import {
  ACTIVE_RUN,
  api,
  ApiError,
  formatDate,
  RUNNER_LABELS,
  type Finding,
  type Run,
  type RunStep,
  type Severity,
  type TestResultRow,
} from "@/lib/api";

const STEP_LABELS: Record<string, string> = {
  clone: "Clone",
  install: "Install",
  tests: "Run tests",
  flaky_check: "Re-run failures",
  static_checks: "pylint & bandit",
  triage: "Triage",
};

const SEVERITIES: Severity[] = ["critical", "high", "medium", "low"];

function shortDate(iso: string): string {
  return new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

const SEVERITY_STYLE: Record<Severity, string> = {
  critical: "bg-red-600 text-white",
  high: "bg-orange-100 text-orange-900",
  medium: "bg-amber-50 text-amber-900",
  low: "bg-canvas text-ink-soft",
};

const STATUS_TEXT: Record<Run["status"], string> = {
  queued: "Queued",
  running: "Running",
  completed: "Completed",
  no_tests: "No tests found",
  setup_failed: "Setup failed",
  timed_out: "Timed out",
  failed: "Failed",
};

export default function DashboardPage() {
  const me = useMe();
  const { repos, repo, branch, branchError } = useRepoSelection();
  const cfg = repo?.test_config ?? null;
  const ready = cfg?.status === "ready";
  const sandbox = cfg?.runner === "sandbox";

  const [runs, setRuns] = useState<Run[] | null>(null);
  const [runId, setRunId] = useState<string | null>(null);
  const [run, setRun] = useState<Run | null>(null);
  const [findings, setFindings] = useState<Finding[] | null>(null);
  const [tests, setTests] = useState<TestResultRow[] | null>(null);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadRuns = useCallback(async () => {
    if (!repo || !branch) return;
    try {
      const list = await api<Run[]>(`/repos/${repo.id}/runs?branch=${encodeURIComponent(branch)}&limit=20`);
      setRuns(list);
      setRunId((current) => (current && list.some((r) => r.id === current) ? current : (list[0]?.id ?? null)));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't load runs");
    }
  }, [repo, branch]);

  useEffect(() => {
    setRuns(null);
    setRunId(null);
    setRun(null);
    setError(null);
    loadRuns();
  }, [loadRuns]);

  // Load the selected run; poll every 2s while it's queued or running.
  useEffect(() => {
    if (!runId) {
      setRun(null);
      setFindings(null);
      setTests(null);
      return;
    }
    let stop = false;
    let timer: ReturnType<typeof setTimeout>;
    setFindings(null);
    setTests(null);
    const tick = async () => {
      try {
        const r = await api<Run>(`/runs/${runId}`);
        if (stop) return;
        setRun(r);
        if (ACTIVE_RUN.includes(r.status)) {
          timer = setTimeout(tick, 2000);
        } else {
          const [f, t] = await Promise.all([api<Finding[]>(`/runs/${runId}/findings`), api<TestResultRow[]>(`/runs/${runId}/tests`)]);
          if (stop) return;
          setFindings(f);
          setTests(t);
          setRuns((list) => list?.map((x) => (x.id === r.id ? r : x)) ?? null);
        }
      } catch (e) {
        if (!stop) setError(e instanceof Error ? e.message : "Couldn't load the run");
      }
    };
    tick();
    return () => {
      stop = true;
      clearTimeout(timer);
    };
  }, [runId]);

  async function startAnalysis() {
    if (!repo || !branch) return;
    setStarting(true);
    setError(null);
    try {
      const created = await api<Run>(`/repos/${repo.id}/runs`, { method: "POST", body: { branch } });
      setRuns((list) => [created, ...(list ?? [])]);
      setRunId(created.id);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "Couldn't start the analysis");
    } finally {
      setStarting(false);
    }
  }

  if (repos !== null && repos.length === 0) {
    return (
      <>
        <PageHeader title="Repository Dashboard" />
        <div className="card p-8 text-center text-sm text-ink-soft">
          <p className="font-medium text-ink">No repository connected yet</p>
          {me.role === "admin" ? (
            <p className="mt-1">
              Connect one from{" "}
              <Link href="/repositories" className="text-accent underline underline-offset-2">
                Repository Setup
              </Link>
              .
            </p>
          ) : (
            <p className="mt-1">An Admin needs to connect a repository before you can run an analysis.</p>
          )}
        </div>
      </>
    );
  }

  const active = run ? ACTIVE_RUN.includes(run.status) : false;
  const blocked = !cfg || !ready ? (me.role === "admin" ? "Finish this repo's test environment in Repository Setup first." : "An Admin needs to finish this repo's test environment first.") : !sandbox ? "GitHub Actions and dev-instance runs arrive in build step 8. Switch this repo to Rino sandbox in Repository Setup for now." : null;

  return (
    <>
      <PageHeader title="Repository Dashboard" subtitle={repo ? `${repo.full_name} · ${branch ?? "…"}` : undefined} />

      {/* ---- Controls ---- */}
      <div className="card mb-4 flex flex-wrap items-center justify-between gap-4 px-5 py-4">
        <div className="text-sm">
          <p className="label">Test environment</p>
          {cfg ? (
            <p className="mt-1">
              {RUNNER_LABELS[cfg.runner]}
              {cfg.runner === "sandbox" && <span className="ml-2 font-mono text-xs text-ink-faint">{cfg.test_command}</span>}
              {!ready && <Tag tone="warn">Needs attention</Tag>}
            </p>
          ) : (
            <p className="mt-1 text-ink-soft">Not set up</p>
          )}
          {branchError && <p className="mt-1 text-xs text-red-700">{branchError}</p>}
        </div>
        <div className="flex items-center gap-3">
          {runs && runs.length > 0 && (
            <select className="input w-64 py-1.5 text-sm" value={runId ?? ""} onChange={(e) => setRunId(e.target.value)} aria-label="Run">
              {runs.map((r) => {
                const shown = r.id === run?.id ? run : r;
                return (
                  <option key={r.id} value={r.id}>
                    {shortDate(shown.created_at)} · {STATUS_TEXT[shown.status]}
                  </option>
                );
              })}
            </select>
          )}
          <button className="btn-primary" disabled={!!blocked || !branch || starting || active} onClick={startAnalysis}>
            {starting ? "Starting…" : active ? "Analysis running…" : "Start Analysis"}
          </button>
        </div>
      </div>
      {blocked && <p className="-mt-2 mb-4 text-right text-xs text-ink-faint">{blocked}</p>}
      {error && (
        <p role="alert" className="mb-4 rounded-md bg-red-50 px-3 py-2 text-sm text-red-800">
          {error}
        </p>
      )}

      {runs !== null && runs.length === 0 && !run && (
        <div className="card p-8 text-center text-sm text-ink-faint">No analysis runs on this branch yet.</div>
      )}

      {run && <RunView run={run} findings={findings} tests={tests} />}
    </>
  );
}

// ----------------------------------------------------------------------------- one run

function RunView({ run, findings, tests }: { run: Run; findings: Finding[] | null; tests: TestResultRow[] | null }) {
  const [filter, setFilter] = useState<Severity | "all">("all");
  const code = useMemo(() => findings?.filter((f) => f.category === "code") ?? [], [findings]);
  const notBugs = useMemo(() => findings?.filter((f) => f.category !== "code") ?? [], [findings]);
  const shown = filter === "all" ? code : code.filter((f) => f.severity === filter);
  const s = run.summary ?? {};
  const t = s.tests;
  const done = !ACTIVE_RUN.includes(run.status);

  return (
    <>
      <Progress run={run} />

      {done && run.error && (
        <p
          role="status"
          className={`mb-4 rounded-md px-3 py-2 text-sm ${run.status === "completed" || run.status === "no_tests" ? "bg-amber-50 text-amber-900" : "bg-red-50 text-red-800"}`}
        >
          <b>{STATUS_TEXT[run.status]}.</b> {run.error}
        </p>
      )}

      {done && findings && (
        <>
          <div className="mb-6 grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
            {SEVERITIES.map((sev) => (
              <button
                key={sev}
                onClick={() => setFilter(filter === sev ? "all" : sev)}
                className={`card px-4 py-3 text-left transition-colors ${filter === sev ? "ring-2 ring-ink" : "hover:border-ink-faint"}`}
                aria-pressed={filter === sev}
              >
                <p className="label">{sev}</p>
                <p className={`mt-1 text-2xl font-semibold ${sev === "critical" && (s.critical ?? 0) > 0 ? "text-red-700" : ""}`}>{s[sev] ?? 0}</p>
              </button>
            ))}
            <div className="card px-4 py-3">
              <p className="label">Tests failed</p>
              <p className="mt-1 text-2xl font-semibold">
                {t ? t.failed + t.error : 0}
                <span className="ml-1 text-sm font-normal text-ink-faint">/ {t?.total ?? 0}</span>
              </p>
            </div>
            <div className="card px-4 py-3">
              <p className="label">Not code bugs</p>
              <p className="mt-1 text-2xl font-semibold">{(s.flaky ?? 0) + (s.environment ?? 0)}</p>
            </div>
          </div>

          <section className="card mb-6">
            <div className="flex items-center justify-between border-b border-line px-5 py-3">
              <div>
                <h2 className="font-medium">Findings{filter !== "all" && <span className="ml-2 text-sm font-normal text-ink-soft">· {filter} only</span>}</h2>
                <p className="text-xs text-ink-faint">
                  In priority order. {s.filtered ? `${s.filtered} filtered as noise. ` : ""}AI explanations arrive in build step 5.
                </p>
              </div>
              {filter !== "all" && (
                <button className="btn-secondary px-2.5 py-1 text-xs" onClick={() => setFilter("all")}>
                  Show all
                </button>
              )}
            </div>
            {shown.length === 0 ? (
              <p className="px-5 py-6 text-sm text-ink-faint">{code.length === 0 ? "No code findings." : "Nothing at this severity."}</p>
            ) : (
              <ul className="divide-y divide-line">
                {shown.map((f) => (
                  <FindingRow key={f.id} f={f} />
                ))}
              </ul>
            )}
          </section>

          {notBugs.length > 0 && (
            <section className="card mb-6">
              <div className="border-b border-line px-5 py-3">
                <h2 className="font-medium">Not code bugs</h2>
                <p className="text-xs text-ink-faint">Flaky tests and setup problems. Rino never raises issues or fixes for these.</p>
              </div>
              <ul className="divide-y divide-line">
                {notBugs.map((f) => (
                  <li key={f.id} className="px-5 py-3 text-sm">
                    <Tag tone={f.category === "flaky" ? "muted" : "warn"}>{f.category === "flaky" ? "Flaky" : "Environment"}</Tag>
                    <span className="ml-2">{f.message}</span>
                    {f.test_ids.length > 0 && <p className="mt-1 font-mono text-xs text-ink-faint">{f.test_ids.join(", ")}</p>}
                  </li>
                ))}
              </ul>
            </section>
          )}

          {tests && tests.length > 0 && <TestsTable tests={tests} />}
        </>
      )}
    </>
  );
}

function Progress({ run }: { run: Run }) {
  const steps = run.steps ?? [];
  const [open, setOpen] = useState<string | null>(null);
  const openStep = steps.find((s) => s.name === open);
  return (
    <section className="card mb-6 px-5 py-4">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2 text-sm">
        <span className="font-medium">
          {STATUS_TEXT[run.status]}
          {ACTIVE_RUN.includes(run.status) && <span className="ml-2 inline-block h-2 w-2 animate-pulse rounded-full bg-accent align-middle" />}
        </span>
        <span className="text-xs text-ink-faint">
          {run.started_by ? `Started by ${run.started_by} · ` : ""}
          {formatDate(run.created_at)}
          {run.commit_sha ? ` · ${run.commit_sha.slice(0, 7)}` : ""}
          {run.finished_at && run.started_at ? ` · ${Math.max(1, Math.round((+new Date(run.finished_at) - +new Date(run.started_at)) / 1000))}s` : ""}
        </span>
      </div>
      <ol className="grid grid-cols-3 gap-2 md:grid-cols-6">
        {steps.map((s) => (
          <li key={s.name}>
            <button
              onClick={() => setOpen(open === s.name ? null : s.name)}
              className={`w-full rounded-md border px-2.5 py-2 text-left text-xs ${stepStyle(s)} ${open === s.name ? "ring-1 ring-ink" : ""}`}
              aria-expanded={open === s.name}
            >
              <span className="block font-medium">{STEP_LABELS[s.name] ?? s.name}</span>
              <span className="block capitalize opacity-80">{s.status === "done" ? "Done" : s.status}</span>
            </button>
          </li>
        ))}
      </ol>
      {openStep && (
        <pre className="mt-3 max-h-80 overflow-auto rounded-md bg-ink p-3 font-mono text-xs leading-relaxed text-white">
          {openStep.log || "No output."}
        </pre>
      )}
    </section>
  );
}

function stepStyle(s: RunStep): string {
  switch (s.status) {
    case "done":
      return "border-accent/30 bg-accent-soft text-accent";
    case "running":
      return "border-ink bg-white text-ink";
    case "failed":
      return "border-red-200 bg-red-50 text-red-800";
    case "skipped":
      return "border-line bg-canvas text-ink-faint line-through";
    default:
      return "border-line bg-white text-ink-faint";
  }
}

const ACTION_LABEL: Record<string, string> = {
  issue_and_fix: "GitHub Issue + fix (step 5)",
  needs_attention: "Needs attention",
};

function FindingRow({ f }: { f: Finding }) {
  const [open, setOpen] = useState(false);
  const where = f.file ? `${f.file}${f.line ? `:${f.line}` : ""}` : "—";
  return (
    <li>
      <button onClick={() => setOpen(!open)} className="flex w-full items-start gap-3 px-5 py-3 text-left text-sm hover:bg-canvas" aria-expanded={open}>
        <span className="w-6 shrink-0 pt-0.5 text-right text-xs text-ink-faint">{f.priority}</span>
        <span className={`w-20 shrink-0 rounded px-1.5 py-0.5 text-center text-xs font-semibold uppercase ${f.severity ? SEVERITY_STYLE[f.severity] : ""}`}>
          {f.severity}
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate">{f.message}</span>
          <span className="mt-0.5 block truncate font-mono text-xs text-ink-faint">
            {where}
            {f.symbol && f.symbol !== "<module>" ? ` · ${f.symbol}` : ""} · {f.source} {f.rule_id}
            {f.test_ids.length > 0 ? ` · ${f.test_ids.length} test${f.test_ids.length > 1 ? "s" : ""}` : ""}
          </span>
        </span>
        <span className="flex shrink-0 flex-wrap justify-end gap-1">
          {f.is_new && <Tag tone="info">New</Tag>}
          {f.regression && <Tag tone="warn">Regression</Tag>}
          {ACTION_LABEL[f.action] && <Tag tone={f.action === "issue_and_fix" ? "critical" : "muted"}>{ACTION_LABEL[f.action]}</Tag>}
        </span>
      </button>
      {open && (
        <div className="space-y-3 bg-canvas px-5 py-4 pl-[7.5rem] text-sm">
          <div>
            <p className="label">Why {f.severity}</p>
            <p className="mt-1">
              {f.reason}
              {f.base_severity && f.base_severity !== f.severity ? ` (base: ${f.base_severity})` : ""}
            </p>
            {f.adjustments.map((a) => (
              <p key={a} className="text-ink-soft">
                {a}
              </p>
            ))}
            {f.also_reported_by.length > 0 && <p className="text-ink-soft">Also reported by {f.also_reported_by.join(", ")}</p>}
          </div>
          {f.code_line && (
            <div>
              <p className="label">Code</p>
              <pre className="mt-1 overflow-x-auto rounded border border-line bg-white px-3 py-2 font-mono text-xs">{f.code_line}</pre>
            </div>
          )}
          {f.test_ids.length > 0 && (
            <div>
              <p className="label">Affected tests</p>
              <ul className="mt-1 font-mono text-xs text-ink-soft">
                {f.test_ids.map((id) => (
                  <li key={id}>{id}</li>
                ))}
              </ul>
            </div>
          )}
          {f.details && (
            <div>
              <p className="label">Output</p>
              <pre className="mt-1 max-h-72 overflow-auto rounded border border-line bg-white px-3 py-2 font-mono text-xs leading-relaxed">{f.details}</pre>
            </div>
          )}
          <p className="text-xs text-ink-faint">AI explanation of the likely root cause arrives in build step 5.</p>
        </div>
      )}
    </li>
  );
}

function TestsTable({ tests }: { tests: TestResultRow[] }) {
  const [open, setOpen] = useState(false);
  const failing = tests.filter((t) => t.outcome === "failed" || t.outcome === "error").length;
  return (
    <section className="card">
      <button onClick={() => setOpen(!open)} className="flex w-full items-center justify-between px-5 py-3 text-left" aria-expanded={open}>
        <span>
          <span className="font-medium">Test results</span>
          <span className="ml-2 text-sm text-ink-soft">
            {tests.length} tests · {failing} failing
          </span>
        </span>
        <span className="text-xs text-ink-faint">{open ? "Hide" : "Show"}</span>
      </button>
      {open && (
        <table className="w-full border-t border-line text-left text-sm">
          <tbody>
            {tests.map((t) => (
              <tr key={t.test_id} className="border-b border-line last:border-0">
                <td className="px-5 py-2 font-mono text-xs">{t.test_id}</td>
                <td className="px-3 py-2">
                  <Tag tone={t.outcome === "passed" ? "ok" : t.outcome === "skipped" || t.outcome === "flaky" ? "muted" : "critical"}>{t.outcome}</Tag>
                </td>
                <td className="px-5 py-2 text-right text-xs text-ink-faint">{t.duration.toFixed(2)}s</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

function Tag({ tone, children }: { tone: "ok" | "warn" | "muted" | "info" | "critical"; children: React.ReactNode }) {
  const styles = {
    ok: "bg-accent-soft text-accent",
    warn: "bg-amber-50 text-amber-900",
    muted: "bg-white text-ink-soft border border-line",
    info: "bg-sky-50 text-sky-900",
    critical: "bg-red-50 text-red-800",
  }[tone];
  return <span className={`ml-2 inline-block whitespace-nowrap rounded px-1.5 py-0.5 text-xs font-medium first:ml-0 ${styles}`}>{children}</span>;
}
