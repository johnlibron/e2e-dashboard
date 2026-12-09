# e2e-dashboard

A local run history and debugging dashboard for [Playwright](https://playwright.dev) test suites.

Every test run is recorded into one SQLite file: the result and error of each test, its steps, every API call
it made (with request and response bodies), browser console output and page errors, and the page's HTML at the
end of the test. A small local web app then lets you browse, re-run and compare those runs.

It has **no runtime dependencies**: the recorder uses Node's built-in `node:sqlite`, and the dashboard is a single
Python file using only the standard library.

## Why

When an end-to-end test fails, the screenshot rarely tells you why. The answer is usually in the network: a 500 from
one service, a 403 because the test user lost a permission, a response that changed shape. This tool keeps that
evidence for every run, so you can:

- see which API calls failed in the run that broke, without re-running it;
- compare a failing run with an earlier passing run of the same test, endpoint by endpoint;
- spot tests that pass and fail on the same code (flaky) and the endpoints that fail most;
- run a single spec, a selection, or one test, headed or headless, from the browser.

## Requirements

- Node.js 22.5 or later (for `node:sqlite`)
- Python 3.9 or later
- `@playwright/test` 1.40 or later in the suite you want to record

## Quick start (demo)

```bash
git clone https://github.com/johnlibron/e2e-dashboard.git
cd e2e-dashboard
npm install
npx playwright install chromium
npm run demo        # runs two tests against a fake shop; one fails on purpose
npm run dashboard   # http://127.0.0.1:8765
```

The demo is an ordinary Playwright project (`demo`) configured at the repo root, so the usual Playwright tools
work on it too: `npx playwright test --ui` (or `npm run demo:ui`) for UI mode, and `npm run report` for
Playwright's own HTML report. Its tests live in `example/tests/`.

## Adding it to your suite

**1. Record runs** — add the reporter next to your existing ones in `playwright.config.ts`:

```ts
reporter: [
  ['html', { open: 'never' }],
  ['/path/to/e2e-dashboard/src/reporter.ts'],
],
```

**2. Record API calls, console and DOM** — extend your `test` once, in your fixtures file:

```ts
import { test as base } from '@playwright/test';
import { withCapture } from '/path/to/e2e-dashboard/src/capture';

export const test = withCapture(base);
export { expect } from '@playwright/test';
```

If you already have a custom `context` fixture, use the `Recorder` class directly instead: call
`recorder.attachToContext(context)` before `use`, `recorder.snapshotDom(context)` after it, and `recorder.flush()`
when the test ends.

**3. Open the dashboard:**

```bash
python3 /path/to/e2e-dashboard/dashboard/serve.py --root /path/to/your/suite
```

Steps 1 and 2 are independent: the reporter alone gives results, steps and history; the fixture adds the network,
console and DOM evidence.

## Configuration

Optional. Put `e2e-dashboard.config.json` next to your `playwright.config.ts`:

```json
{
  "title": "My app e2e",
  "db": ".e2e-dashboard/runs.db",
  "port": 8765,
  "command": ["npx", "playwright", "test"],
  "specPattern": "*.spec.[jt]s",
  "ignoreDirs": ["fixtures"],
  "groupDepth": 1,
  "groups": [
    { "match": "^tests/api/", "name": "api" },
    { "match": "^features/([^/]+)/", "name": "feature: \\1" }
  ],
  "keepBodiesDays": 30,
  "projects": [
    { "match": "^regression/", "project": "regression" },
    { "match": "^smoke/", "project": "chromium" }
  ],
  "envFromHost": [
    { "match": "staging", "env": "staging" }
  ]
}
```

| Key | Default | What it does |
| --- | --- | --- |
| `title` | folder name | Name shown in the dashboard. |
| `db` | `.e2e-dashboard/runs.db` | SQLite file, relative to the config. |
| `port` | `8765` | Dashboard port. |
| `command` | `npx playwright test` | How the dashboard starts a run. |
| `specPattern` | `*.spec.[jt]s` | Which files the scripts list shows. |
| `ignoreDirs` | — | Extra folders to skip when listing specs. |
| `groupDepth` | `1` | How many leading folders name a spec's sidebar group: `1` groups `tests/api/users.spec.ts` under `tests`, `2` under `tests/api`. Specs at the top level go under `(root)`. |
| `groups` | — | Named groups by path regex, checked in order before `groupDepth`. `name` can use the match's capture groups (`\1`; write `\\1` inside the JSON string). |
| `keepBodiesDays` | `30` | Request and response bodies older than this are cleared; the rest of the history stays. |
| `projects` | — | Which Playwright project to run a file under, by path regex. Without a match, the file runs under every project that includes it. |
| `envFromHost` | — | Names the environment of a run from its `baseURL` host. Localhost is `local`; anything else defaults to the host name. |

Environment variables:

| Variable | What it does |
| --- | --- |
| `E2E_DASH_CAPTURE=0` | Turns off API, console and DOM recording for a run. |
| `E2E_DASH_DB` | Overrides the database path. |
| `E2E_DASH_ENV` | Names the environment of a run explicitly. |
| `E2E_DASH_LABEL` | Free-text label stored on the run. |
| `E2E_DASH_REDACT_KEYS` | Extra regex of body / query keys to mask, added to the built-in list. |
| `E2E_DASH_KEEP_DAYS` | Overrides `keepBodiesDays`. |

Passing `--reporter` on the Playwright command line replaces the reporters in your config, so that run is not
recorded.

## What you get

- **Scripts** — every spec, grouped by top-level folder, with its last status, when it last ran, how long it took
  and what was recorded. Run it headed or headless, tick several and bulk-run them, filter, export CSV.
- **Run** — live console output while it runs, a Stop button, then every result.
- **Result** — the error with source snippet and stack, failed API calls, console errors, screenshots and the
  `show-trace` command; tabs for steps, all API calls (click one for its bodies), console and the saved DOM.
- **Compare** — the endpoints this run called next to another run of the same test, with numeric ids and UUIDs
  normalised, differing rows highlighted.
- **Flaky** — tests that have both passed and failed.
- **Endpoints** — every API the suite has touched, how often, with which statuses, and from how many tests.

## Privacy

Everything stays on your machine. The dashboard listens on `127.0.0.1` only. Values under keys that look secret
(`password`, `token`, `secret`, `authorization`, `cookie`, `session`, `api_key`, …) are masked in request bodies,
response bodies, URLs and step titles before they are written. Request headers are not stored. Recorded data can
still contain personal or business data from the app under test, so keep the database out of version control (the
default location is easy to add to `.gitignore`).

## Schema

`runs` → `results` (one row per test attempt) → `steps`; `calls`, `console` and `doms` join a result on
`(run_id, test_id, retry)`. Bodies and DOM are stored gzip-compressed. It is plain SQLite, so you can query it with
any SQLite client.

## License

MIT
