import zlib from 'zlib';
import type { BrowserContext, Request, TestInfo } from '@playwright/test';
import { openDb, runId, workerDbPath } from './db';
import { redactBody, redactUrl } from './redact';

const BODY_TYPES = /json|text|xml|x-www-form-urlencoded|javascript|graphql/i;
const KEEP_TYPES = new Set(['xhr', 'fetch', 'document', 'websocket', 'eventsource', 'other']);
const MAX_BODY = 512 * 1024;
const MAX_DOM = 8 * 1024 * 1024;

function gz(text: string | undefined | null): Buffer | null {
  if (text == null || text === '') return null;
  return zlib.gzipSync(Buffer.from(text));
}

type Call = {
  ord: number; at: string; method: string; url: string; host: string; path: string; resourceType: string;
  status: number | null; durationMs: number | null; failure: string | null; reqType: string; respType: string;
  reqBody: string | null; respBody: string | null; respSize: number | null;
};

export class Recorder {
  private calls: Call[] = [];
  private console: { ord: number; at: string; type: string; text: string; location: string }[] = [];
  private doms: { ord: number; at: string; url: string; title: string; html: string }[] = [];
  private pending = new Set<Promise<unknown>>();
  private starts = new WeakMap<Request, number>();
  private byRequest = new WeakMap<Request, Call>();
  private seq = 0;
  private contexts = new WeakSet<BrowserContext>();

  constructor(private readonly testInfo: TestInfo) {}

  private track<T>(p: Promise<T>): void {
    const wrapped = p.catch(() => undefined).finally(() => this.pending.delete(wrapped));
    this.pending.add(wrapped);
  }

  async attachToContext(context: BrowserContext): Promise<void> {
    if (this.contexts.has(context)) return;
    this.contexts.add(context);

    context.on('request', (req) => {
      if (!KEEP_TYPES.has(req.resourceType())) return;
      this.starts.set(req, Date.now());
      let host = ''; let p = req.url();
      try { const u = new URL(req.url()); host = u.host; p = u.pathname + u.search; } catch { /* keep raw */ }
      const headers = req.headers();
      const reqType = headers['content-type'] ?? '';
      let reqBody: string | null = null;
      try {
        const body = req.postData();
        if (body && body.length <= MAX_BODY) reqBody = redactBody(body, reqType);
      } catch { /* binary */ }
      const call: Call = {
        ord: this.seq++, at: new Date().toISOString(), method: req.method(), url: redactUrl(req.url()),
        host, path: redactUrl(`http://x${p}`).slice(8), resourceType: req.resourceType(), status: null,
        durationMs: null, failure: null, reqType, respType: '', reqBody, respBody: null, respSize: null,
      };
      this.calls.push(call);
      this.byRequest.set(req, call);
    });

    context.on('response', (res) => {
      const call = this.byRequest.get(res.request());
      if (!call) return;
      call.status = res.status();
      call.respType = res.headers()['content-type'] ?? '';
      call.durationMs = Date.now() - (this.starts.get(res.request()) ?? Date.now());
      if (call.resourceType === 'document' || !BODY_TYPES.test(call.respType)) return;
      this.track(res.body().then((buf) => {
        call.respSize = buf.length;
        if (buf.length <= MAX_BODY) call.respBody = redactBody(buf.toString('utf8'), call.respType);
      }));
    });

    context.on('requestfailed', (req) => {
      const call = this.byRequest.get(req);
      if (!call) return;
      call.durationMs = Date.now() - (this.starts.get(req) ?? Date.now());
      call.failure = req.failure()?.errorText ?? 'failed';
    });

    context.on('console', (msg) => {
      const loc = msg.location();
      this.console.push({
        ord: this.seq++, at: new Date().toISOString(), type: msg.type(), text: msg.text().slice(0, 20000),
        location: loc?.url ? `${loc.url}:${loc.lineNumber}` : '',
      });
    });

    context.on('weberror', (err) => {
      const e = err.error();
      this.console.push({
        ord: this.seq++, at: new Date().toISOString(), type: 'pageerror',
        text: `${e.message}\n${e.stack ?? ''}`.slice(0, 20000), location: err.page()?.url() ?? '',
      });
    });
  }

  private async settle(): Promise<void> {
    await Promise.race([Promise.all([...this.pending]), new Promise((r) => setTimeout(r, 10000))]);
  }

  async snapshotDom(context: BrowserContext): Promise<void> {
    await this.settle();
    for (const page of context.pages()) {
      if (page.isClosed()) continue;
      try {
        const html = await page.content();
        this.doms.push({
          ord: this.seq++, at: new Date().toISOString(), url: redactUrl(page.url()),
          title: await page.title().catch(() => ''), html: html.length > MAX_DOM ? html.slice(0, MAX_DOM) : html,
        });
      } catch { /* page torn down */ }
    }
  }

  async flush(): Promise<void> {
    await this.settle();
    if (!this.calls.length && !this.console.length && !this.doms.length) return;
    const db = openDb(workerDbPath());
    const key = [runId(), this.testInfo.testId, this.testInfo.retry] as const;
    const insCall = db.prepare(`INSERT INTO calls (run_id,test_id,retry,ord,at,method,url,host,path,resource_type,status,
      duration_ms,failure,req_type,resp_type,req_body,resp_body,resp_size) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`);
    const insCon = db.prepare('INSERT INTO console (run_id,test_id,retry,ord,at,type,text,location) VALUES (?,?,?,?,?,?,?,?)');
    const insDom = db.prepare('INSERT INTO doms (run_id,test_id,retry,ord,at,url,title,html,size) VALUES (?,?,?,?,?,?,?,?,?)');
    db.exec('BEGIN IMMEDIATE');
    try {
      for (const c of this.calls) {
        insCall.run(...key, c.ord, c.at, c.method, c.url, c.host, c.path, c.resourceType, c.status, c.durationMs,
          c.failure, c.reqType, c.respType, gz(c.reqBody), gz(c.respBody), c.respSize);
      }
      for (const m of this.console) insCon.run(...key, m.ord, m.at, m.type, m.text, m.location);
      for (const d of this.doms) insDom.run(...key, d.ord, d.at, d.url, d.title, gz(d.html), d.html.length);
      db.exec('COMMIT');
    } catch (e) {
      db.exec('ROLLBACK');
      console.warn(`[e2e-dashboard] could not write run data: ${(e as Error).message}`);
    }
  }
}

export function captureEnabled(): boolean {
  return process.env.E2E_DASH_CAPTURE !== '0';
}

/**
 * Extends a Playwright `test` so every test records its calls, console and final DOM:
 *   export const test = withCapture(base);
 */
export function withCapture<T extends { extend: (fixtures: any) => any }>(base: T): T {
  return base.extend({
    recorder: [async ({}, use: (r: Recorder | null) => Promise<void>, testInfo: TestInfo) => {
      const recorder = captureEnabled() ? new Recorder(testInfo) : null;
      await use(recorder);
      await recorder?.flush();
    }, { auto: true }],
    context: async ({ context, recorder }: { context: BrowserContext; recorder: Recorder | null }, use: (c: BrowserContext) => Promise<void>) => {
      await recorder?.attachToContext(context);
      await use(context);
      await recorder?.snapshotDom(context);
    },
  }) as T;
}
