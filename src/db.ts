import fs from 'fs';
import path from 'path';

export const CONFIG_FILE = 'e2e-dashboard.config.json';

export type DashboardConfig = {
  title?: string;
  db?: string;
  port?: number;
  keepBodiesDays?: number;
  redactKeys?: string;
  command?: string[];
  ignoreDirs?: string[];
  specPattern?: string;
  projects?: { match: string; project: string }[];
  envFromHost?: { match: string; env: string }[];
};

export function loadConfig(rootDir: string): DashboardConfig {
  const file = path.join(rootDir, CONFIG_FILE);
  if (!fs.existsSync(file)) return {};
  return JSON.parse(fs.readFileSync(file, 'utf8')) as DashboardConfig;
}

export function resolveDbPath(rootDir: string, config: DashboardConfig = loadConfig(rootDir)): string {
  const configured = process.env.E2E_DASH_DB || config.db || '.e2e-dashboard/runs.db';
  return path.resolve(rootDir, configured);
}

const SCHEMA = `
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT, status TEXT,
  argv TEXT, env TEXT, base_url TEXT, git_branch TEXT, git_sha TEXT,
  total INTEGER, passed INTEGER, failed INTEGER, skipped INTEGER, flaky INTEGER, duration_ms INTEGER, label TEXT
);
CREATE TABLE IF NOT EXISTS results (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, test_id TEXT NOT NULL, retry INTEGER NOT NULL,
  file TEXT NOT NULL, line INTEGER, title TEXT NOT NULL, project TEXT, status TEXT NOT NULL, expected_status TEXT,
  outcome TEXT, duration_ms INTEGER, started_at TEXT, worker INTEGER,
  error_message TEXT, error_stack TEXT, error_snippet TEXT, annotations TEXT, attachments TEXT, stdout TEXT, stderr TEXT
);
CREATE INDEX IF NOT EXISTS results_file ON results(file, started_at);
CREATE INDEX IF NOT EXISTS results_key ON results(run_id, test_id, retry);
CREATE TABLE IF NOT EXISTS steps (
  id INTEGER PRIMARY KEY AUTOINCREMENT, result_id INTEGER NOT NULL REFERENCES results(id) ON DELETE CASCADE,
  ord INTEGER, depth INTEGER, category TEXT, title TEXT, duration_ms INTEGER, error TEXT, location TEXT
);
CREATE INDEX IF NOT EXISTS steps_result ON steps(result_id);
CREATE TABLE IF NOT EXISTS calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, test_id TEXT NOT NULL, retry INTEGER NOT NULL,
  ord INTEGER, at TEXT, method TEXT, url TEXT, host TEXT, path TEXT, resource_type TEXT, status INTEGER,
  duration_ms INTEGER, failure TEXT, req_type TEXT, resp_type TEXT, req_body BLOB, resp_body BLOB, resp_size INTEGER
);
CREATE INDEX IF NOT EXISTS calls_key ON calls(run_id, test_id, retry);
CREATE TABLE IF NOT EXISTS console (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, test_id TEXT NOT NULL, retry INTEGER NOT NULL,
  ord INTEGER, at TEXT, type TEXT, text TEXT, location TEXT
);
CREATE INDEX IF NOT EXISTS console_key ON console(run_id, test_id, retry);
CREATE TABLE IF NOT EXISTS doms (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, test_id TEXT NOT NULL, retry INTEGER NOT NULL,
  ord INTEGER, at TEXT, url TEXT, title TEXT, html BLOB, size INTEGER
);
CREATE INDEX IF NOT EXISTS doms_key ON doms(run_id, test_id, retry);
CREATE TABLE IF NOT EXISTS launches (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, started_at TEXT, finished_at TEXT, cmd TEXT,
  pid INTEGER, exit_code INTEGER, log_path TEXT
);
`;

// node:sqlite ships with Node 22.5+, so the recorder needs no native dependency.
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { DatabaseSync } = require('node:sqlite');

const open = new Map<string, any>();

export function openDb(file: string): any {
  const existing = open.get(file);
  if (existing) return existing;
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const db = new DatabaseSync(file);
  db.exec('PRAGMA journal_mode=WAL; PRAGMA busy_timeout=15000; PRAGMA foreign_keys=ON;');
  db.exec(SCHEMA);
  open.set(file, db);
  return db;
}

export function runId(): string {
  return process.env.E2E_DASH_RUN_ID || 'adhoc';
}

export function workerDbPath(): string {
  return process.env.E2E_DASH_DB_RESOLVED || resolveDbPath(process.cwd());
}
