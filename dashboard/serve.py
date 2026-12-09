#!/usr/bin/env python3
"""e2e-dashboard: a local dashboard for Playwright runs recorded by the e2e-dashboard reporter.

    python3 dashboard/serve.py --root path/to/playwright/project   ->  http://127.0.0.1:8765
"""
import argparse
import csv
import fnmatch
import gzip
import html
import io
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse, quote

CONFIG_FILE = "e2e-dashboard.config.json"
DEFAULT_IGNORE = ["node_modules", "playwright-report", "test-results", ".git", ".e2e-dashboard", "dist", "build"]

ROOT = Path.cwd()
CFG = {}
DB_PATH = ROOT / ".e2e-dashboard" / "runs.db"
LOG_DIR = DB_PATH.parent / "logs"
TITLE = "E2E Dashboard"

SCHEMA_BOOT = """
CREATE TABLE IF NOT EXISTS launches (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, started_at TEXT, finished_at TEXT, cmd TEXT, pid INTEGER, exit_code INTEGER, log_path TEXT);
"""


def configure(args):
    global ROOT, CFG, DB_PATH, LOG_DIR, TITLE
    ROOT = Path(args.root).resolve()
    cfg_file = ROOT / CONFIG_FILE
    CFG = json.loads(cfg_file.read_text()) if cfg_file.exists() else {}
    db = args.db or os.environ.get("E2E_DASH_DB") or CFG.get("db") or ".e2e-dashboard/runs.db"
    DB_PATH = (ROOT / db).resolve()
    LOG_DIR = DB_PATH.parent / "logs"
    TITLE = args.title or CFG.get("title") or ROOT.name


current = {"proc": None, "launch_id": None, "run_id": None}
lock = threading.Lock()


def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=15000")
    return con


def has_table(con, name):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def now():
    return datetime.now(timezone.utc).isoformat()


def e(v):
    return html.escape("" if v is None else str(v))


def ungz(b):
    if not b:
        return ""
    try:
        return gzip.decompress(b).decode("utf-8", "replace")
    except Exception:
        return ""


def fmt_ms(ms):
    if ms is None:
        return ""
    s = ms / 1000
    return f"{s:.1f}s" if s < 60 else f"{int(s // 60)}m {int(s % 60)}s"


def fmt_at(iso):
    if not iso:
        return ""
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%d %b %H:%M:%S")
    except ValueError:
        return iso


def suite_of(rel):
    """Sidebar group for a spec: the first matching "groups" rule, else its first `groupDepth` folders."""
    for rule in CFG.get("groups", []):
        m = re.search(rule["match"], rel)
        if m:
            return m.expand(rule["name"])
    folders = rel.split("/")[:-1]
    depth = max(int(CFG.get("groupDepth", 1)), 1)
    return "/".join(folders[:depth]) if folders else "(root)"


def list_specs():
    pattern = CFG.get("specPattern", "*.spec.[jt]s")
    ignore = set(DEFAULT_IGNORE) | set(CFG.get("ignoreDirs", []))
    out = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in ignore]
        for f in filenames:
            if fnmatch.fnmatch(f, pattern):
                out.append(Path(dirpath, f).relative_to(ROOT).as_posix())
    return sorted(out)


def latest_by_file(con):
    """Last run's outcome per file: worst final-retry outcome across that file's tests in its most recent run."""
    if not has_table(con, "results"):
        return {}
    rows = con.execute("""
      WITH last AS (SELECT file, run_id, MAX(started_at) at FROM results GROUP BY file),
      fin AS (SELECT r.* FROM results r JOIN last l ON r.file=l.file AND r.run_id=l.run_id
              WHERE r.retry=(SELECT MAX(retry) FROM results x WHERE x.run_id=r.run_id AND x.test_id=r.test_id))
      SELECT file, run_id, MAX(started_at) at, SUM(duration_ms) dur, COUNT(*) n,
             SUM(outcome='unexpected') failed, SUM(outcome='flaky') flaky, SUM(outcome='skipped') skipped,
             MIN(CASE WHEN outcome='unexpected' THEN id END) fail_id, MIN(id) first_id,
             GROUP_CONCAT(test_id, '|') tids, MAX(retry) retry
      FROM fin GROUP BY file""").fetchall()
    out = {}
    for r in rows:
        status = "failed" if r["failed"] else "flaky" if r["flaky"] else "skipped" if r["skipped"] == r["n"] else "passed"
        out[r["file"]] = dict(r) | {"status": status}
    return out


def artifact_counts(con, run_id, tids):
    q = ",".join("?" * len(tids))
    res = {}
    for t in ("calls", "console", "doms"):
        res[t] = con.execute(f"SELECT COUNT(*) FROM {t} WHERE run_id=? AND test_id IN ({q})", (run_id, *tids)).fetchone()[0]
    res["steps"] = con.execute(
        f"SELECT COUNT(*) FROM steps s JOIN results r ON r.id=s.result_id WHERE r.run_id=? AND r.test_id IN ({q})",
        (run_id, *tids)).fetchone()[0]
    res["errors"] = con.execute(
        f"SELECT COUNT(*) FROM console WHERE run_id=? AND test_id IN ({q}) AND type IN ('error','pageerror')",
        (run_id, *tids)).fetchone()[0]
    res["bad_calls"] = con.execute(
        f"SELECT COUNT(*) FROM calls WHERE run_id=? AND test_id IN ({q}) AND (status>=400 OR failure IS NOT NULL)",
        (run_id, *tids)).fetchone()[0]
    return res


# ---------- running specs ----------

def project_for(rel):
    """First matching rule in the config's "projects" list; None runs the file under every project that matches it."""
    for rule in CFG.get("projects", []):
        if re.search(rule["match"], rel):
            return rule["project"]
    return None


def known_projects():
    return sorted({r["project"] for r in CFG.get("projects", [])})


def launch(files, headed, project_override="", workers="1", grep=""):
    with lock:
        if current["proc"] and current["proc"].poll() is None:
            return None, "A run is already in progress — stop it first."
        run_id = datetime.now().strftime("%Y%m%d%H%M%S") + "-dash"
        projects = sorted({project_override} if project_override else {p for p in map(project_for, files) if p})
        cmd = [*CFG.get("command", ["npx", "playwright", "test"]), *files, *[f"--project={p}" for p in projects], f"--workers={workers}"]
        if headed:
            cmd.append("--headed")
        if grep:
            cmd += ["--grep", grep]
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_path = LOG_DIR / f"{run_id}.log"
        env = os.environ | {"E2E_DASH_RUN_ID": run_id, "FORCE_COLOR": "0"}
        env.pop("E2E_DASH_CAPTURE", None)
        logf = open(log_path, "w")
        logf.write("$ " + " ".join(cmd) + "\n\n")
        logf.flush()
        proc = subprocess.Popen(cmd, cwd=ROOT, stdout=logf, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        con = db()
        con.executescript(SCHEMA_BOOT)
        cur = con.execute("INSERT INTO launches (run_id,started_at,cmd,pid,log_path) VALUES (?,?,?,?,?)",
                          (run_id, now(), " ".join(cmd), proc.pid, str(log_path)))
        con.commit()
        lid = cur.lastrowid
        con.close()
        current.update(proc=proc, launch_id=lid, run_id=run_id)

        def wait():
            code = proc.wait()
            logf.close()
            c = db()
            c.execute("UPDATE launches SET finished_at=?, exit_code=? WHERE id=?", (now(), code, lid))
            c.commit()
            c.close()
        threading.Thread(target=wait, daemon=True).start()
        return run_id, None


def stop_run():
    p = current["proc"]
    if p and p.poll() is None:
        os.killpg(os.getpgid(p.pid), signal.SIGTERM)
        return True
    return False


# ---------- HTML ----------

CSS = """
:root{--bg:#f4f7f9;--card:#fff;--ink:#16222c;--mut:#5d7183;--line:#dce4ea;--acc:#0b7a9e;--bad:#b3261e;--badsoft:#fbe9e7;
--ok:#1a6b45;--oksoft:#e8f3ec;--warn:#8a5800;--warnsoft:#fdf2df;--mono:ui-monospace,Menlo,Consolas,monospace}
*{box-sizing:border-box}body{margin:0;font:14px system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--ink)}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
.shell{display:grid;grid-template-columns:210px 1fr;min-height:100vh}
nav{background:#e9eef2;border-right:1px solid var(--line);padding:14px 10px;position:sticky;top:0;height:100vh;overflow:auto}
nav h4{font-size:11px;letter-spacing:.1em;text-transform:uppercase;color:var(--mut);margin:16px 6px 6px}
nav a{display:flex;justify-content:space-between;padding:6px 8px;border-radius:6px;color:var(--ink);margin:1px 0}
nav a.on{background:var(--acc);color:#fff}nav a span{font-family:var(--mono);font-size:11px;opacity:.75}
main{padding:18px 22px;min-width:0}h1{font-size:20px;margin:0 0 12px}h2{font-size:16px;margin:22px 0 8px}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px;margin-bottom:12px}
button,.btn{font:inherit;font-size:12.5px;border:0;border-radius:5px;padding:6px 10px;cursor:pointer;background:#5d7183;color:#fff;display:inline-block}
.btn.p,button.p{background:var(--acc)}.btn.r,button.r{background:var(--bad)}button:disabled{opacity:.5;cursor:default}
input,select{font:inherit;padding:5px 7px;border:1px solid var(--line);border-radius:5px;background:#fff}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:8px}
th{text-align:left;font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--mut);padding:9px 8px;border-bottom:1px solid var(--line);font-weight:500}
td{padding:8px;border-bottom:1px solid #eef2f5;vertical-align:top}tr:hover td{background:#fafcfd}
.mono{font-family:var(--mono);font-size:12px}.mut{color:var(--mut)}.small{font-size:12px}
.pill{font-family:var(--mono);font-size:11px;padding:2px 8px;border-radius:99px;display:inline-block}
.failed,.unexpected,.timedOut,.interrupted{background:var(--badsoft);color:var(--bad)}.passed,.expected{background:var(--oksoft);color:var(--ok)}
.flaky,.running{background:var(--warnsoft);color:var(--warn)}.skipped,.none{background:#eef2f5;color:var(--mut)}
pre{background:#0f1720;color:#dde6ec;padding:12px;border-radius:8px;overflow:auto;font-size:12px;max-height:520px;white-space:pre-wrap;word-break:break-word}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px;margin-bottom:12px}
.tabs a{margin-right:14px;font-weight:500}.err td{background:#fff7f6}
details summary{cursor:pointer}.live{border-left:3px solid var(--warn)}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px}iframe{width:100%;height:600px;border:1px solid var(--line);border-radius:8px;background:#fff}
"""

JS = """
function sel(){return [...document.querySelectorAll('input.pick:checked')].map(x=>x.value)}
async function run(files,headed,extra){
  const body=new URLSearchParams();files.forEach(f=>body.append('file',f));if(headed)body.set('headed','1');
  for(const [k,v] of Object.entries(extra||{}))body.set(k,v);
  const r=await fetch('/api/run',{method:'POST',body});const j=await r.json();
  if(j.error){alert(j.error);return}location.href='/run/'+j.run_id}
function bulk(headed){const f=sel();if(!f.length){alert('Tick at least one script');return}
  run(f,headed,{project:document.getElementById('proj')?.value||'',workers:document.getElementById('workers')?.value||'1'})}
function toggleAll(c){document.querySelectorAll('input.pick').forEach(x=>{if(x.closest('tr').style.display!=='none')x.checked=c.checked})}
function filt(){const q=document.getElementById('q').value.toLowerCase();
  document.querySelectorAll('tr[data-f]').forEach(r=>r.style.display=r.dataset.f.includes(q)?'':'none')}
"""


def page(title, body, active=""):
    con = db()
    specs = list_specs()
    latest = latest_by_file(con)
    suites = {}
    for s in specs:
        suites[suite_of(s)] = suites.get(suite_of(s), 0) + 1
    failing = sum(1 for f, r in latest.items() if r["status"] == "failed")
    nruns = con.execute("SELECT COUNT(*) FROM runs").fetchone()[0] if has_table(con, "runs") else 0
    con.close()
    running = current["proc"] is not None and current["proc"].poll() is None
    nav = ['<h4>Scripts</h4>', f'<a href="/" class="{"on" if active == "all" else ""}">All<span>{len(specs)}</span></a>']
    for s, n in sorted(suites.items()):
        nav.append(f'<a href="/?suite={quote(s)}" class="{"on" if active == s else ""}">{e(s)}<span>{n}</span></a>')
    nav += ['<h4>Results</h4>',
            f'<a href="/?status=failed" class="{"on" if active == "failed" else ""}">Failing<span>{failing}</span></a>',
            f'<a href="/runs" class="{"on" if active == "runs" else ""}">Test runs<span>{nruns}</span></a>',
            f'<a href="/flaky" class="{"on" if active == "flaky" else ""}">Flaky<span></span></a>',
            f'<a href="/endpoints" class="{"on" if active == "endpoints" else ""}">Endpoints<span></span></a>']
    if running:
        nav.append(f'<h4>Now</h4><a href="/run/{e(current["run_id"])}" class="live">▶ running<span></span></a>')
    return f"""<!doctype html><html><head><meta charset=utf-8><title>{e(title)} · {e(TITLE)}</title>
<style>{CSS}</style><script>{JS}</script></head><body><div class=shell><nav><b style="padding:6px">{e(TITLE)}</b>{''.join(nav)}</nav>
<main>{body}</main></div></body></html>"""


def scripts_page(qs):
    suite = qs.get("suite", [""])[0]
    status = qs.get("status", [""])[0]
    con = db()
    latest = latest_by_file(con)
    rows = []
    for f in list_specs():
        if suite and suite_of(f) != suite:
            continue
        r = latest.get(f)
        st = r["status"] if r else "none"
        if status and st != status:
            continue
        if r:
            c = artifact_counts(con, r["run_id"], r["tids"].split("|"))
            arts = (f'{c["steps"]} steps · {c["calls"]} calls'
                    f'{" (" + str(c["bad_calls"]) + " ≥400)" if c["bad_calls"] else ""} · {c["console"]} console'
                    f'{" (" + str(c["errors"]) + " err)" if c["errors"] else ""} · {c["doms"]} dom')
            last = f'{fmt_at(r["at"])}<br><span class=mut>({fmt_ms(r["dur"])})</span>'
            link = r["fail_id"] or r["first_id"]
            actions = (f'<a class="btn {"r" if st == "failed" else ""}" href="/result/{link}">'
                       f'{"View error" if st == "failed" else "Details"}</a> ')
        else:
            arts, last, actions = '<span class=mut>—</span>', '<span class=mut>never</span>', ''
        fj = json.dumps([f])
        rows.append(f"""<tr data-f="{e(f.lower())}"><td><input type=checkbox class=pick value="{e(f)}"></td>
<td><b>{e(Path(f).name)}</b><div class="mono mut">{e(f)}</div><div class="small mut">project: {e(project_for(f) or 'all matching')}</div></td>
<td style="white-space:nowrap"><button class=p onclick='run({fj},true)'>▶ Run</button> <button onclick='run({fj},false)'>▶ Headless</button></td>
<td class=small style="white-space:nowrap">{last}<br><a class=small href="/history?file={quote(f)}">history</a></td>
<td><span class="pill {st}">{st}</span></td><td class="mono small">{arts}</td><td style="white-space:nowrap">{actions}</td></tr>""")
    con.close()
    projects = "".join(f"<option>{e(p)}</option>" for p in known_projects())
    body = f"""<h1>{e(suite or ('Failing scripts' if status == 'failed' else 'All scripts'))} <span class=mut>({len(rows)})</span></h1>
<div class=bar><input id=q placeholder="filter by path…" oninput=filt() style="width:260px">
<select onchange="location.href='/?'+new URLSearchParams({{suite:'{e(suite)}',status:this.value}})">
{''.join(f'<option value="{s}" {"selected" if s == status else ""}>{s or "any status"}</option>' for s in ["", "failed", "flaky", "passed", "skipped", "none"])}</select>
<span style="flex:1"></span>project <select id=proj><option value="">auto</option>{projects}</select>
workers <select id=workers><option>1</option><option>2</option></select>
<button onclick="bulk(true)">▶ Bulk run</button><button class=p onclick="bulk(false)">▶ Bulk run headless</button>
<a class=btn href="/export.csv?suite={quote(suite)}&status={quote(status)}">Export CSV</a></div>
<table><thead><tr><th><input type=checkbox onclick=toggleAll(this)></th><th>Script</th><th>Action</th><th>Last run</th><th>Status</th><th>Artifacts</th><th></th></tr></thead>
<tbody>{''.join(rows) or '<tr><td colspan=7 class=mut>No scripts.</td></tr>'}</tbody></table>"""
    return page("Scripts", body, suite or ("failed" if status == "failed" else "all"))


def runs_page():
    con = db()
    rows = con.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 300").fetchall() if has_table(con, "runs") else []
    con.close()
    tr = "".join(f"""<tr><td class=mono><a href="/run/{e(r['id'])}">{e(r['id'])}</a></td><td>{fmt_at(r['started_at'])}</td>
<td><span class="pill {e(r['status'])}">{e(r['status'])}</span></td><td>{e(r['env'])}</td><td class=mono>{e(r['git_branch'])} {e(r['git_sha'])}</td>
<td class=mono>{r['passed'] or 0}✓ {r['failed'] or 0}✗ {r['flaky'] or 0}~ {r['skipped'] or 0}↷ / {r['total'] or 0}</td><td>{fmt_ms(r['duration_ms'])}</td>
<td class="mono small mut">{e((r['argv'] or '')[:120])}</td></tr>""" for r in rows)
    return page("Runs", f"""<h1>Test runs</h1><table><thead><tr><th>Run</th><th>Started</th><th>Status</th><th>Env</th><th>Branch</th>
<th>Result</th><th>Duration</th><th>Args</th></tr></thead><tbody>{tr or '<tr><td colspan=8 class=mut>No runs yet.</td></tr>'}</tbody></table>""", "runs")


def run_page(run_id):
    con = db()
    run = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone() if has_table(con, "runs") else None
    launch_row = con.execute("SELECT * FROM launches WHERE run_id=?", (run_id,)).fetchone() if has_table(con, "launches") else None
    results = con.execute("SELECT * FROM results WHERE run_id=? ORDER BY started_at, retry", (run_id,)).fetchall() if has_table(con, "results") else []
    con.close()
    live = launch_row is not None and launch_row["finished_at"] is None and current["run_id"] == run_id
    head = ""
    if run:
        head = f"""<div class=card><span class="pill {e(run['status'])}">{e(run['status'])}</span> &nbsp;
env <b>{e(run['env'])}</b> · {e(run['base_url'])} · branch <span class=mono>{e(run['git_branch'])} {e(run['git_sha'])}</span>
· started {fmt_at(run['started_at'])} · {fmt_ms(run['duration_ms'])}<div class="mono small mut">{e(run['argv'])}</div></div>"""
    tr = "".join(f"""<tr class="{'err' if r['status'] not in ('passed', 'skipped') else ''}"><td><a href="/result/{r['id']}">{e(r['title'])}</a>
<div class="mono small mut">{e(r['file'])}:{r['line']}</div></td><td>{e(r['project'])}</td><td>{r['retry']}</td>
<td><span class="pill {e(r['status'])}">{e(r['status'])}</span></td><td>{fmt_ms(r['duration_ms'])}</td>
<td class="small">{e((r['error_message'] or '')[:220])}</td></tr>""" for r in results)
    logbox = ""
    if launch_row:
        btn = '<button class=r onclick="fetch(\'/api/stop\',{method:\'POST\'}).then(()=>location.reload())">■ Stop</button>' if live else ""
        exit_ = "" if live else f" · exit {launch_row['exit_code']}"
        logbox = f"""<h2>Console output {btn}<span class="mut small">{exit_}</span></h2><pre id=log>loading…</pre>
<script>async function tail(){{const t=await (await fetch('/log/{e(run_id)}')).text();const p=document.getElementById('log');
const atEnd=p.scrollTop+p.clientHeight>=p.scrollHeight-20;p.textContent=t;if(atEnd)p.scrollTop=p.scrollHeight;}}
tail();{'setInterval(tail,2000);setInterval(()=>fetch("/api/status").then(r=>r.json()).then(j=>{if(!j.running)location.reload()}),4000);' if live else ''}</script>"""
    body = f"""<h1>Run <span class=mono>{e(run_id)}</span></h1>{head}{logbox}<h2>Results ({len(results)})</h2>
<table><thead><tr><th>Test</th><th>Project</th><th>Retry</th><th>Status</th><th>Time</th><th>Error</th></tr></thead>
<tbody>{tr or '<tr><td colspan=6 class=mut>No results recorded yet.</td></tr>'}</tbody></table>"""
    return page(f"Run {run_id}", body, "runs")


def result_page(rid, qs):
    tab = qs.get("tab", ["overview"])[0]
    con = db()
    r = con.execute("SELECT * FROM results WHERE id=?", (rid,)).fetchone()
    if not r:
        return page("Not found", "<h1>No such result</h1>")
    key = (r["run_id"], r["test_id"], r["retry"])
    counts = {t: con.execute(f"SELECT COUNT(*) FROM {t} WHERE run_id=? AND test_id=? AND retry=?", key).fetchone()[0]
              for t in ("calls", "console", "doms")}
    nsteps = con.execute("SELECT COUNT(*) FROM steps WHERE result_id=?", (rid,)).fetchone()[0]
    others = con.execute("""SELECT id, run_id, status, started_at FROM results WHERE file=? AND title=? AND id<>?
                            ORDER BY started_at DESC LIMIT 30""", (r["file"], r["title"], rid)).fetchall()
    tabs = [("overview", "Overview"), ("steps", f"Steps ({nsteps})"), ("calls", f"API calls ({counts['calls']})"),
            ("console", f"Console ({counts['console']})"), ("dom", f"DOM ({counts['doms']})"), ("compare", "Compare")]
    tabbar = '<div class="tabs card">' + "".join(
        f'<a href="/result/{rid}?tab={t}" style="{"text-decoration:underline" if t == tab else ""}">{lbl}</a>' for t, lbl in tabs) + "</div>"
    content = ""
    if tab == "overview":
        ann = json.loads(r["annotations"] or "[]")
        atts = json.loads(r["attachments"] or "[]")
        trace = next((a["path"] for a in atts if a.get("name") == "trace" and a.get("path")), None)
        shots = [a for a in atts if a.get("path") and (a.get("contentType") or "").startswith("image/")]
        content += f"""<div class=card><span class="pill {e(r['status'])}">{e(r['status'])}</span> expected {e(r['expected_status'])} · outcome {e(r['outcome'])}
· project <b>{e(r['project'])}</b> · retry {r['retry']} · worker {r['worker']} · {fmt_ms(r['duration_ms'])} · {fmt_at(r['started_at'])}</div>"""
        if r["error_message"]:
            content += f"<h2>Error</h2><pre>{e(r['error_message'])}</pre>"
            if r["error_snippet"]:
                content += f"<details><summary>Source snippet</summary><pre>{e(r['error_snippet'])}</pre></details>"
            if r["error_stack"]:
                content += f"<details><summary>Stack</summary><pre>{e(r['error_stack'])}</pre></details>"
        bad = con.execute("""SELECT id, method, path, status, failure FROM calls WHERE run_id=? AND test_id=? AND retry=?
                             AND (status>=400 OR failure IS NOT NULL) ORDER BY ord""", key).fetchall()
        if bad:
            content += "<h2>Failed API calls</h2><table>" + "".join(
                f"<tr><td class=mono>{e(c['method'])}</td><td class='mono small'><a href='/call/{c['id']}'>{e(c['path'])}</a></td>"
                f"<td><span class='pill failed'>{e(c['status'] or c['failure'])}</span></td></tr>" for c in bad) + "</table>"
        errs = con.execute("""SELECT type, text FROM console WHERE run_id=? AND test_id=? AND retry=? AND type IN ('error','pageerror')
                              ORDER BY ord LIMIT 20""", key).fetchall()
        if errs:
            content += "<h2>Console errors</h2>" + "".join(f"<pre>[{e(c['type'])}] {e(c['text'][:3000])}</pre>" for c in errs)
        if trace:
            content += f"<h2>Trace</h2><pre>npx playwright show-trace {e(trace)}</pre>"
        for s in shots:
            content += f"<h2>{e(s['name'])}</h2><img src='/file?p={quote(s['path'])}' style='max-width:100%;border:1px solid var(--line)'>"
        if ann:
            content += "<h2>Annotations</h2><table>" + "".join(
                f"<tr><td class=mono>{e(a.get('type'))}</td><td>{e(a.get('description'))}</td></tr>" for a in ann) + "</table>"
        if r["stdout"]:
            content += f"<details><summary>stdout</summary><pre>{e(r['stdout'])}</pre></details>"
        if r["stderr"]:
            content += f"<details><summary>stderr</summary><pre>{e(r['stderr'])}</pre></details>"
        content += "<h2>Other runs of this test</h2><table>" + ("".join(
            f"<tr><td><a href='/result/{o['id']}'>{fmt_at(o['started_at'])}</a></td><td class=mono>{e(o['run_id'])}</td>"
            f"<td><span class='pill {e(o['status'])}'>{e(o['status'])}</span></td>"
            f"<td><a href='/result/{rid}?tab=compare&other={o['id']}'>compare</a></td></tr>" for o in others)
            or "<tr><td class=mut>none</td></tr>") + "</table>"
    elif tab == "steps":
        steps = con.execute("SELECT * FROM steps WHERE result_id=? ORDER BY ord", (rid,)).fetchall()
        content = "<table><thead><tr><th>Step</th><th>Category</th><th>Time</th><th>Where</th></tr></thead>" + "".join(
            f"<tr class='{'err' if s['error'] else ''}'><td style='padding-left:{8 + 16 * s['depth']}px'>{e(s['title'])}"
            f"{'<div class=small style=color:var(--bad)>' + e(s['error'][:500]) + '</div>' if s['error'] else ''}</td>"
            f"<td class='mono small mut'>{e(s['category'])}</td><td class=mono>{s['duration_ms']}ms</td>"
            f"<td class='mono small mut'>{e(s['location'])}</td></tr>" for s in steps) + "</table>"
    elif tab == "calls":
        only = qs.get("only", [""])[0]
        where = " AND (status>=400 OR failure IS NOT NULL)" if only == "bad" else " AND resource_type IN ('xhr','fetch')" if only == "api" else ""
        calls = con.execute(f"SELECT * FROM calls WHERE run_id=? AND test_id=? AND retry=?{where} ORDER BY ord", key).fetchall()
        content = (f"<div class=bar><a href='/result/{rid}?tab=calls'>all</a><a href='/result/{rid}?tab=calls&only=api'>xhr/fetch only</a>"
                   f"<a href='/result/{rid}?tab=calls&only=bad'>failed only</a></div><table><thead><tr><th>#</th><th>Method</th><th>Host</th><th>Path</th>"
                   "<th>Status</th><th>Time</th><th>Type</th></tr></thead>" + "".join(
                       f"<tr class='{'err' if (c['status'] or 0) >= 400 or c['failure'] else ''}'><td class=mono>{c['ord']}</td>"
                       f"<td class=mono>{e(c['method'])}</td><td class='mono small mut'>{e(c['host'])}</td>"
                       f"<td class='mono small'><a href='/call/{c['id']}'>{e(c['path'][:160])}</a></td>"
                       f"<td class=mono>{e(c['status'] or c['failure'] or '')}</td><td class=mono>{c['duration_ms'] or ''}ms</td>"
                       f"<td class='small mut'>{e(c['resource_type'])}</td></tr>" for c in calls) + "</table>")
    elif tab == "console":
        rows = con.execute("SELECT * FROM console WHERE run_id=? AND test_id=? AND retry=? ORDER BY ord", key).fetchall()
        content = "<table>" + "".join(
            f"<tr class='{'err' if c['type'] in ('error', 'pageerror') else ''}'><td class='mono small'>{e(c['type'])}</td>"
            f"<td><pre style='margin:0;max-height:220px'>{e(c['text'])}</pre><div class='mono small mut'>{e(c['location'])}</div></td></tr>"
            for c in rows) + "</table>"
    elif tab == "dom":
        rows = con.execute("SELECT id, url, title, size, at FROM doms WHERE run_id=? AND test_id=? AND retry=? ORDER BY ord", key).fetchall()
        for d in rows:
            content += (f"<div class=card><b>{e(d['title'])}</b> <span class='mono small mut'>{e(d['url'])}</span> · {d['size']} chars "
                        f"· <a href='/dom/{d['id']}?raw=1'>raw HTML</a></div><iframe sandbox src='/dom/{d['id']}'></iframe>")
        content = content or "<p class=mut>No DOM snapshot (the test had no open page at teardown).</p>"
    elif tab == "compare":
        content = compare_block(con, r, qs.get("other", [""])[0], others)
    con.close()
    body = f"""<h1>{e(r['title'])}</h1><div class="mono mut" style="margin:-6px 0 10px">{e(r['file'])}:{r['line']} ·
run <a href="/run/{e(r['run_id'])}">{e(r['run_id'])}</a> · <a href="/history?file={quote(r['file'])}">history</a>
· <button class=p onclick='run({json.dumps([r["file"]])},true,{{grep:{json.dumps(re.escape(r["title"].split(" › ")[-1]))}}})'>▶ Re-run this test</button></div>{tabbar}{content}"""
    return page(r["title"], body)


def norm_path(p):
    p = re.sub(r"\?.*$", "", p or "")
    p = re.sub(r"/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "/:uuid", p)
    return re.sub(r"/\d+(?=/|$)", "/:id", p)


def compare_block(con, r, other_id, others):
    pick = next((o for o in others if o["status"] != r["status"]), None)
    oid = int(other_id) if other_id.isdigit() else (pick["id"] if pick else None)
    if not oid:
        return "<p class=mut>No other run of this test to compare with yet.</p>"
    o = con.execute("SELECT * FROM results WHERE id=?", (oid,)).fetchone()

    def sig(res):
        rows = con.execute("""SELECT method, path, status, failure FROM calls WHERE run_id=? AND test_id=? AND retry=?
                              AND resource_type IN ('xhr','fetch','document') ORDER BY ord""",
                           (res["run_id"], res["test_id"], res["retry"])).fetchall()
        out = {}
        for c in rows:
            k = f"{c['method']} {norm_path(c['path'])}"
            out.setdefault(k, []).append(str(c["status"] or c["failure"]))
        return out
    a, b = sig(r), sig(o)
    keys = sorted(set(a) | set(b))
    tr = []
    for k in keys:
        sa, sb = ",".join(a.get(k, ["—"])), ",".join(b.get(k, ["—"]))
        diff = sa != sb
        tr.append(f"<tr class='{'err' if diff else ''}'><td class='mono small'>{e(k)}</td><td class=mono>{e(sa)}</td><td class=mono>{e(sb)}</td></tr>")
    sel = "".join(f"<option value={x['id']} {'selected' if x['id'] == oid else ''}>{fmt_at(x['started_at'])} · {x['status']}</option>" for x in others)
    changed = sum(1 for k in keys if ",".join(a.get(k, ["—"])) != ",".join(b.get(k, ["—"])))
    return f"""<div class=bar>Compare with <select onchange="location.href='?tab=compare&other='+this.value">{sel}</select>
<span class=mut>{changed} of {len(keys)} endpoints differ (ids/uuids normalised; same environment comparisons only are meaningful)</span></div>
<div class=grid2><div class=card><b>This run</b> <span class="pill {e(r['status'])}">{e(r['status'])}</span> {fmt_at(r['started_at'])}</div>
<div class=card><b>Other run</b> <a href="/result/{o['id']}"><span class="pill {e(o['status'])}">{e(o['status'])}</span> {fmt_at(o['started_at'])}</a></div></div>
<table><thead><tr><th>Endpoint</th><th>This run</th><th>Other run</th></tr></thead>{''.join(tr)}</table>"""


def call_page(cid):
    con = db()
    c = con.execute("SELECT * FROM calls WHERE id=?", (cid,)).fetchone()
    con.close()
    if not c:
        return page("Not found", "<h1>No such call</h1>")
    rid_row = db().execute("SELECT id FROM results WHERE run_id=? AND test_id=? AND retry=?", (c["run_id"], c["test_id"], c["retry"])).fetchone()
    back = f"<a href='/result/{rid_row['id']}?tab=calls'>← back to test</a>" if rid_row else ""
    body = f"""<h1>{e(c['method'])} <span class=mono style="font-size:15px">{e(c['path'])}</span></h1>{back}
<div class=card>status <b>{e(c['status'] or c['failure'])}</b> · {c['duration_ms']}ms · {e(c['resource_type'])} · {e(c['url'])}</div>
<h2>Request <span class="mut small">{e(c['req_type'])}</span></h2><pre>{e(ungz(c['req_body'])) or '<span class=mut>(none)</span>'}</pre>
<h2>Response <span class="mut small">{e(c['resp_type'])} · {c['resp_size'] or 0} bytes</span></h2><pre>{e(ungz(c['resp_body'])) or '(not stored)'}</pre>"""
    return page("Call", body)


def history_page(qs):
    f = qs.get("file", [""])[0]
    con = db()
    rows = con.execute("SELECT * FROM results WHERE file=? ORDER BY started_at DESC LIMIT 500", (f,)).fetchall()
    con.close()
    tr = "".join(f"""<tr><td><a href="/result/{r['id']}">{fmt_at(r['started_at'])}</a></td><td>{e(r['title'])}</td><td>{e(r['project'])}</td>
<td>{r['retry']}</td><td><span class="pill {e(r['status'])}">{e(r['status'])}</span></td><td>{fmt_ms(r['duration_ms'])}</td>
<td class=small>{e((r['error_message'] or '')[:160])}</td></tr>""" for r in rows)
    body = f"""<h1>History</h1><div class="mono mut">{e(f)}</div>
<div class=bar><button class=p onclick='run({json.dumps([f])},true)'>▶ Run</button><button onclick='run({json.dumps([f])},false)'>▶ Headless</button></div>
<table><thead><tr><th>When</th><th>Test</th><th>Project</th><th>Retry</th><th>Status</th><th>Time</th><th>Error</th></tr></thead><tbody>{tr}</tbody></table>"""
    return page("History", body)


def flaky_page():
    con = db()
    rows = con.execute("""SELECT file, title, COUNT(*) n, SUM(status='passed') ok, SUM(status<>'passed' AND status<>'skipped') bad,
                          MAX(started_at) last FROM results GROUP BY file, title HAVING ok>0 AND bad>0 ORDER BY bad*1.0/n DESC""").fetchall() \
        if has_table(con, "results") else []
    con.close()
    tr = "".join(f"""<tr><td>{e(r['title'])}<div class="mono small mut">{e(r['file'])}</div></td><td class=mono>{r['ok']}✓ {r['bad']}✗ / {r['n']}</td>
<td>{fmt_at(r['last'])}</td><td><a href="/history?file={quote(r['file'])}">history</a></td></tr>""" for r in rows)
    return page("Flaky", f"""<h1>Tests that have both passed and failed</h1><p class=mut>Across every recorded run and environment —
open history and compare within one environment before calling one flaky.</p>
<table><thead><tr><th>Test</th><th>Pass/fail</th><th>Last</th><th></th></tr></thead><tbody>{tr or '<tr><td colspan=4 class=mut>None yet.</td></tr>'}</tbody></table>""", "flaky")


def endpoints_page():
    con = db()
    rows = con.execute("""SELECT method, host, path, status, failure, test_id, run_id FROM calls
                          WHERE resource_type IN ('xhr','fetch')""").fetchall() if has_table(con, "calls") else []
    con.close()
    agg = {}
    for c in rows:
        k = (c["method"], c["host"], norm_path(c["path"]))
        a = agg.setdefault(k, {"n": 0, "bad": 0, "statuses": set(), "tests": set()})
        a["n"] += 1
        a["bad"] += 1 if (c["status"] or 0) >= 400 or c["failure"] else 0
        a["statuses"].add(str(c["status"] or c["failure"]))
        a["tests"].add(c["test_id"])
    tr = "".join(f"""<tr class="{'err' if a['bad'] else ''}"><td class=mono>{e(m)}</td><td class="mono small mut">{e(h)}</td><td class="mono small">{e(p)}</td>
<td class=mono>{a['n']}</td><td class=mono>{a['bad']}</td><td class="mono small">{e(', '.join(sorted(a['statuses'])))}</td><td class=mono>{len(a['tests'])}</td></tr>"""
                 for (m, h, p), a in sorted(agg.items(), key=lambda kv: (-kv[1]['bad'], kv[0])))
    return page("Endpoints", f"""<h1>Endpoints seen by the suite <span class=mut>({len(agg)})</span></h1>
<table><thead><tr><th>Method</th><th>Host</th><th>Path</th><th>Calls</th><th>≥400</th><th>Statuses</th><th>Tests</th></tr></thead><tbody>{tr}</tbody></table>""", "endpoints")


def export_csv(qs):
    con = db()
    latest = latest_by_file(con)
    con.close()
    suite, status = qs.get("suite", [""])[0], qs.get("status", [""])[0]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["file", "suite", "project", "status", "last_run", "duration_ms", "tests", "failed", "run_id"])
    for f in list_specs():
        r = latest.get(f)
        st = r["status"] if r else "none"
        if (suite and suite_of(f) != suite) or (status and st != status):
            continue
        w.writerow([f, suite_of(f), project_for(f) or "", st, r["at"] if r else "", r["dur"] if r else "",
                    r["n"] if r else "", r["failed"] if r else "", r["run_id"] if r else ""])
    return buf.getvalue()


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, ctype="text/html; charset=utf-8", code=200, extra=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        p = u.path
        try:
            if p == "/":
                return self.send(scripts_page(qs))
            if p == "/runs":
                return self.send(runs_page())
            if p == "/flaky":
                return self.send(flaky_page())
            if p == "/endpoints":
                return self.send(endpoints_page())
            if p == "/history":
                return self.send(history_page(qs))
            if p == "/export.csv":
                return self.send(export_csv(qs), "text/csv", extra={"Content-Disposition": "attachment; filename=e2e-scripts.csv"})
            if m := re.fullmatch(r"/run/([\w\-]+)", p):
                return self.send(run_page(m[1]))
            if m := re.fullmatch(r"/result/(\d+)", p):
                return self.send(result_page(int(m[1]), qs))
            if m := re.fullmatch(r"/call/(\d+)", p):
                return self.send(call_page(int(m[1])))
            if m := re.fullmatch(r"/dom/(\d+)", p):
                con = db()
                d = con.execute("SELECT html FROM doms WHERE id=?", (int(m[1]),)).fetchone()
                con.close()
                text = ungz(d["html"]) if d else ""
                if qs.get("raw"):
                    return self.send(text, "text/plain; charset=utf-8")
                return self.send(text, extra={"Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline' *; img-src * data:; font-src *"})
            if m := re.fullmatch(r"/log/([\w\-]+)", p):
                f = LOG_DIR / f"{m[1]}.log"
                return self.send(f.read_text(errors="replace")[-400000:] if f.exists() else "(no log)", "text/plain; charset=utf-8")
            if p == "/file":
                f = Path(qs.get("p", [""])[0]).resolve()
                if not str(f).startswith(str(ROOT)) or not f.is_file():
                    return self.send("forbidden", "text/plain", 403)
                ctype = "image/png" if f.suffix == ".png" else "image/jpeg" if f.suffix in (".jpg", ".jpeg") else "application/octet-stream"
                return self.send(f.read_bytes(), ctype)
            if p == "/api/status":
                running = current["proc"] is not None and current["proc"].poll() is None
                return self.send(json.dumps({"running": running, "run_id": current["run_id"]}), "application/json")
            self.send("not found", "text/plain", 404)
        except Exception as ex:  # keep the dashboard up while a run writes to the db
            self.send(page("Error", f"<h1>Error</h1><pre>{e(repr(ex))}</pre>"), code=500)

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        form = parse_qs(self.rfile.read(n).decode())
        if u.path == "/api/run":
            specs = set(list_specs())
            files = [f for f in form.get("file", []) if f in specs]
            if not files:
                return self.send(json.dumps({"error": "No known spec files given."}), "application/json")
            run_id, err = launch(files, bool(form.get("headed")), form.get("project", [""])[0],
                                 form.get("workers", ["1"])[0] if form.get("workers", ["1"])[0] in ("1", "2") else "1",
                                 form.get("grep", [""])[0])
            return self.send(json.dumps({"run_id": run_id, "error": err}), "application/json")
        if u.path == "/api/stop":
            return self.send(json.dumps({"stopped": stop_run()}), "application/json")
        self.send("not found", "text/plain", 404)


def main():
    ap = argparse.ArgumentParser(description="Local dashboard for Playwright runs recorded by e2e-dashboard.")
    ap.add_argument("--root", default=os.environ.get("E2E_DASH_ROOT", "."), help="Playwright project folder (holds playwright.config)")
    ap.add_argument("--db", help="SQLite file, relative to --root (default .e2e-dashboard/runs.db)")
    ap.add_argument("--port", type=int)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--title")
    args = ap.parse_args()
    configure(args)
    port = args.port or int(os.environ.get("E2E_DASH_PORT", 0)) or CFG.get("port", 8765)
    con = db()
    con.executescript(SCHEMA_BOOT)
    con.close()
    srv = ThreadingHTTPServer((args.host, port), H)
    print(f"{TITLE} -> http://{args.host}:{port}  (root: {ROOT}, db: {DB_PATH})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        stop_run()
        sys.exit(0)


if __name__ == "__main__":
    main()
