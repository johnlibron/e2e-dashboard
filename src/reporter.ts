import { execSync } from 'child_process';
import path from 'path';
import type { FullConfig, FullResult, Reporter, Suite, TestCase, TestResult, TestStep } from '@playwright/test/reporter';
import { loadConfig, openDb, resolveDbPath, type DashboardConfig } from './db';
import { redactText } from './redact';

// Workers inherit E2E_DASH_RUN_ID and E2E_DASH_DB_RESOLVED from this process; that is how capture rows join a run.

const ANSI = /\u001b\[[0-9;]*m/g;
const strip = (s?: string) => (s ?? '').replace(ANSI, '');
const KEEP_STEPS = new Set(['test.step', 'expect', 'pw:api', 'hook']);

type StepRow = { start: number; depth: number; category: string; title: string; duration: number; error: string; location: string };

function git(cmd: string, cwd: string): string {
  try { return execSync(`git ${cmd}`, { cwd, stdio: ['ignore', 'pipe', 'ignore'] }).toString().trim(); } catch { return ''; }
}

function depthOf(step: TestStep): number {
  let d = 0;
  for (let p = step.parent; p; p = p.parent) d++;
  return d;
}

function envName(baseURL: string, config: DashboardConfig): string {
  if (process.env.E2E_DASH_ENV) return process.env.E2E_DASH_ENV;
  let host = '';
  try { host = new URL(baseURL).hostname; } catch { /* no baseURL */ }
  for (const rule of config.envFromHost ?? []) if (new RegExp(rule.match, 'i').test(host)) return rule.env;
  if (!host || ['localhost', '127.0.0.1', '[::1]'].includes(host)) return 'local';
  return host;
}

export default class DashboardReporter implements Reporter {
  private readonly runId: string;
  private rootDir = '';
  private dbFile = '';
  private readonly startedAt = Date.now();
  private steps = new Map<TestResult, StepRow[]>();

  constructor() {
    this.runId = process.env.E2E_DASH_RUN_ID || `${new Date().toISOString().replace(/[-:.TZ]/g, '').slice(0, 14)}-${process.pid}`;
    process.env.E2E_DASH_RUN_ID = this.runId;
  }

  printsToStdio(): boolean { return false; }

  private db(): any { return openDb(this.dbFile); }

  onBegin(config: FullConfig, suite: Suite): void {
    const configDir = config.configFile ? path.dirname(config.configFile) : config.rootDir;
    this.rootDir = configDir;
    const dash = loadConfig(configDir);
    this.dbFile = resolveDbPath(configDir, dash);
    process.env.E2E_DASH_DB_RESOLVED = this.dbFile;
    const baseURL = String(config.projects.find((p) => p.use?.baseURL)?.use.baseURL ?? '');
    this.db().prepare(`INSERT OR REPLACE INTO runs (id,started_at,status,argv,env,base_url,git_branch,git_sha,total,label)
      VALUES (?,?,?,?,?,?,?,?,?,?)`).run(
      this.runId, new Date(this.startedAt).toISOString(), 'running', process.argv.slice(2).join(' '), envName(baseURL, dash),
      redactText(baseURL), git('rev-parse --abbrev-ref HEAD', configDir), git('rev-parse --short HEAD', configDir),
      suite.allTests().length, process.env.E2E_DASH_LABEL ?? null,
    );
    const keepDays = Number(process.env.E2E_DASH_KEEP_DAYS ?? dash.keepBodiesDays ?? 30);
    this.db().prepare("UPDATE calls SET req_body=NULL, resp_body=NULL WHERE at < datetime('now', ?) AND (req_body IS NOT NULL OR resp_body IS NOT NULL)")
      .run(`-${keepDays} days`);
  }

  onStepEnd(_test: TestCase, result: TestResult, step: TestStep): void {
    if (!KEEP_STEPS.has(step.category)) return;
    const list = this.steps.get(result) ?? [];
    list.push({
      start: step.startTime.getTime(), depth: depthOf(step), category: step.category, title: redactText(step.title),
      duration: step.duration, error: strip(step.error?.message).slice(0, 4000),
      location: step.location ? `${path.relative(this.rootDir, step.location.file)}:${step.location.line}` : '',
    });
    this.steps.set(result, list);
  }

  onTestEnd(test: TestCase, result: TestResult): void {
    const db = this.db();
    const err = result.errors[0];
    const titlePath = test.titlePath().slice(3).join(' › ') || test.title;
    const ins = db.prepare(`INSERT INTO results (run_id,test_id,retry,file,line,title,project,status,expected_status,outcome,
      duration_ms,started_at,worker,error_message,error_stack,error_snippet,annotations,attachments,stdout,stderr)
      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`).run(
      this.runId, test.id, result.retry, path.relative(this.rootDir, test.location.file), test.location.line, titlePath,
      test.parent.project()?.name ?? '', result.status, test.expectedStatus, test.outcome(), result.duration,
      result.startTime.toISOString(), result.workerIndex,
      err ? strip(err.message).slice(0, 20000) : null, err ? strip(err.stack).slice(0, 40000) : null,
      err ? strip(err.snippet) : null,
      JSON.stringify([...test.annotations, ...result.annotations]),
      JSON.stringify(result.attachments.map((a) => ({ name: a.name, contentType: a.contentType, path: a.path ?? null }))),
      result.stdout.map(String).join('').slice(-20000), result.stderr.map(String).join('').slice(-20000),
    );
    const steps = this.steps.get(result) ?? [];
    this.steps.delete(result);
    if (!steps.length) return;
    steps.sort((a, b) => a.start - b.start || a.depth - b.depth);
    const insStep = db.prepare('INSERT INTO steps (result_id,ord,depth,category,title,duration_ms,error,location) VALUES (?,?,?,?,?,?,?,?)');
    db.exec('BEGIN');
    steps.forEach((s, ord) => insStep.run(ins.lastInsertRowid, ord, s.depth, s.category, s.title, s.duration, s.error, s.location));
    db.exec('COMMIT');
  }

  onEnd(result: FullResult): void {
    if (!this.dbFile) return;
    const db = this.db();
    const c = db.prepare(`SELECT
        SUM(outcome='expected') passed, SUM(outcome='unexpected') failed, SUM(outcome='skipped') skipped, SUM(outcome='flaky') flaky
      FROM results r WHERE run_id=? AND retry=(SELECT MAX(retry) FROM results WHERE run_id=r.run_id AND test_id=r.test_id)`).get(this.runId);
    db.prepare('UPDATE runs SET finished_at=?, status=?, passed=?, failed=?, skipped=?, flaky=?, duration_ms=? WHERE id=?').run(
      new Date().toISOString(), result.status, c.passed ?? 0, c.failed ?? 0, c.skipped ?? 0, c.flaky ?? 0,
      Math.round(result.duration), this.runId,
    );
  }
}
