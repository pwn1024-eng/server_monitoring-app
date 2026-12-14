import os, sqlite3, threading, time
from datetime import datetime, timezone
from urllib.parse import urlparse
import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

DB = os.getenv('DATABASE_PATH', '/data/monitor.db')
INTERVAL = max(10, int(os.getenv('CHECK_INTERVAL_SECONDS', '30')))
TIMEOUT = max(1, int(os.getenv('REQUEST_TIMEOUT_SECONDS', '5')))
app = FastAPI(title='Live Server Monitor', version='1.0.0')


def now(): return datetime.now(timezone.utc).isoformat(timespec='seconds')

def connect():
    os.makedirs(os.path.dirname(DB) or '.', exist_ok=True)
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    with connect() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS monitors (
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, target TEXT NOT NULL,
          kind TEXT NOT NULL CHECK(kind IN ('http','tcp')), created_at TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'PENDING', response_ms REAL, last_checked TEXT,
          last_error TEXT, checks INTEGER NOT NULL DEFAULT 0, successes INTEGER NOT NULL DEFAULT 0)''')
        c.execute('''CREATE TABLE IF NOT EXISTS history (
          id INTEGER PRIMARY KEY AUTOINCREMENT, monitor_id INTEGER NOT NULL,
          checked_at TEXT NOT NULL, status TEXT NOT NULL, response_ms REAL,
          error TEXT, FOREIGN KEY(monitor_id) REFERENCES monitors(id) ON DELETE CASCADE)''')

class MonitorIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    target: str = Field(min_length=1, max_length=500)
    kind: str = 'http'


def normalize_target(target, kind):
    target = target.strip()
    if kind == 'http':
        if not target.startswith(('http://','https://')): target = 'https://' + target
        p = urlparse(target)
        if p.scheme not in ('http','https') or not p.hostname: raise ValueError('Enter a valid HTTP/HTTPS URL or hostname.')
        if p.username or p.password: raise ValueError('Do not put credentials in the URL.')
        return target
    if kind == 'tcp':
        # Accept host:port and bracketed IPv6 [address]:port.
        if target.startswith('[') and ']:' in target:
            host, port = target[1:].split(']:',1)
        elif target.count(':') == 1:
            host, port = target.rsplit(':',1)
        else: raise ValueError('TCP target must be hostname:port or [IPv6]:port.')
        if not host or not port.isdigit() or not 1 <= int(port) <= 65535: raise ValueError('Provide a valid hostname and port (1-65535).')
        return f'{host}:{int(port)}'
    raise ValueError('Monitor type must be http or tcp.')

def check_one(row):
    start = time.perf_counter(); error = None; status = 'DOWN'
    try:
        if row['kind'] == 'http':
            r = requests.get(row['target'], timeout=TIMEOUT, allow_redirects=True,
                            headers={'User-Agent':'LiveServerMonitor/1.0'}, stream=True)
            code = r.status_code; r.close()
            # 2xx/3xx/4xx mean the web service responded; 5xx is degraded/down.
            status = 'UP' if code < 500 else 'DEGRADED'
            if code >= 500: error = f'HTTP {code}'
        else:
            import socket
            host, port = row['target'].rsplit(':',1)
            if host.startswith('[') and host.endswith(']'): host = host[1:-1]
            with socket.create_connection((host, int(port)), timeout=TIMEOUT): pass
            status = 'UP'
    except requests.exceptions.SSLError: error = 'TLS certificate or handshake error'
    except requests.exceptions.Timeout: error = f'Timeout after {TIMEOUT}s'
    except requests.exceptions.RequestException as e: error = str(e)[:250]
    except Exception as e: error = str(e)[:250]
    ms = round((time.perf_counter()-start)*1000, 2)
    with connect() as c:
        c.execute('UPDATE monitors SET status=?, response_ms=?, last_checked=?, last_error=?, checks=checks+1, successes=successes+? WHERE id=?',
                  (status, ms, now(), error, 1 if status == 'UP' else 0, row['id']))
        c.execute('INSERT INTO history(monitor_id,checked_at,status,response_ms,error) VALUES(?,?,?,?,?)',
                  (row['id'], now(), status, ms, error))
        # Keep the last 7 days of checks per monitor.
        c.execute("DELETE FROM history WHERE checked_at < datetime('now','-7 days') AND monitor_id=?", (row['id'],))

def scheduler():
    while True:
        try:
            with connect() as c: rows = c.execute('SELECT * FROM monitors').fetchall()
            for row in rows: check_one(row)
        except Exception as e: print('monitor cycle error:', e, flush=True)
        time.sleep(INTERVAL)

@app.on_event('startup')
def startup():
    init_db()
    threading.Thread(target=scheduler, daemon=True).start()

@app.get('/', response_class=HTMLResponse)
def home():
    return HTMLResponse(HTML)

@app.get('/api/health')
def health(): return {'status':'ok','interval_seconds':INTERVAL}

@app.get('/api/monitors')
def list_monitors():
    with connect() as c:
        rows = c.execute('''SELECT m.*, (SELECT COUNT(*) FROM history h WHERE h.monitor_id=m.id AND h.status='UP') AS successful_checks,
          (SELECT COUNT(*) FROM history h WHERE h.monitor_id=m.id) AS recorded_checks FROM monitors m ORDER BY m.id DESC''').fetchall()
        return [dict(r) for r in rows]

@app.post('/api/monitors', status_code=201)
def add_monitor(data: MonitorIn):
    try: target = normalize_target(data.target, data.kind)
    except ValueError as e: raise HTTPException(400, str(e))
    with connect() as c:
        cur = c.execute('INSERT INTO monitors(name,target,kind,created_at) VALUES(?,?,?,?)',
                        (data.name.strip(), target, data.kind, now()))
        mid = cur.lastrowid
        row = c.execute('SELECT * FROM monitors WHERE id=?',(mid,)).fetchone()
    threading.Thread(target=check_one, args=(row,), daemon=True).start()
    return {'id':mid,'message':'Monitor added; first check started.'}

@app.delete('/api/monitors/{monitor_id}')
def delete_monitor(monitor_id: int):
    with connect() as c:
        c.execute('DELETE FROM history WHERE monitor_id=?',(monitor_id,))
        cur = c.execute('DELETE FROM monitors WHERE id=?',(monitor_id,))
        if not cur.rowcount: raise HTTPException(404,'Monitor not found')
    return {'message':'Monitor deleted'}

@app.get('/api/monitors/{monitor_id}/history')
def history(monitor_id: int):
    with connect() as c:
        exists = c.execute('SELECT id FROM monitors WHERE id=?',(monitor_id,)).fetchone()
        if not exists: raise HTTPException(404,'Monitor not found')
        return [dict(r) for r in c.execute('SELECT checked_at,status,response_ms,error FROM history WHERE monitor_id=? ORDER BY id DESC LIMIT 100',(monitor_id,)).fetchall()]

HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Live Server Monitor</title>
<style>
:root{color-scheme:dark;--bg:#0b1120;--panel:#121c2e;--line:#24324a;--muted:#9baec8;--text:#e9f0fb;--green:#35d39a;--red:#ff647c;--yellow:#ffc857;--blue:#79aaff}
*{box-sizing:border-box}body{margin:0;background:linear-gradient(135deg,#0b1120,#101a2d);color:var(--text);font:15px system-ui,-apple-system,Segoe UI,sans-serif}main{max-width:1200px;margin:auto;padding:28px 20px}.top{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap}.brand{display:flex;align-items:center;gap:12px}.logo{width:42px;height:42px;border-radius:13px;background:#203a61;display:grid;place-items:center;color:var(--blue);font-size:24px}.sub{color:var(--muted);margin-top:4px}.pill{border:1px solid var(--line);padding:8px 12px;border-radius:99px;color:var(--muted);font-size:12px}.cards{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin:24px 0}.card,.panel{background:rgba(18,28,46,.94);border:1px solid var(--line);border-radius:16px;padding:18px}.label{color:var(--muted);font-size:13px}.value{font-size:30px;font-weight:700;margin-top:8px}.green{color:var(--green)}.red{color:var(--red)}.yellow{color:var(--yellow)}.blue{color:var(--blue)}.content{display:grid;grid-template-columns:340px 1fr;gap:16px}.panel h2{font-size:17px;margin:0 0 16px}.field{margin-bottom:12px}label{display:block;color:var(--muted);font-size:12px;margin-bottom:6px}input,select{width:100%;background:#0b1424;border:1px solid var(--line);border-radius:9px;padding:11px;color:var(--text);outline:none}input:focus,select:focus{border-color:var(--blue)}button{border:0;border-radius:9px;padding:11px 14px;background:#3977d5;color:white;font-weight:600;cursor:pointer}button.secondary{background:#24324a;color:var(--text)}button.danger{background:#492333;color:#ff9aab}.full{width:100%}.listhead{display:flex;align-items:center;justify-content:space-between;margin-bottom:12px}.tablewrap{overflow-x:auto}table{width:100%;border-collapse:collapse;min-width:560px}th,td{text-align:left;padding:13px 10px;border-bottom:1px solid var(--line);font-size:13px}th{color:var(--muted);font-weight:500}.status{display:inline-flex;align-items:center;gap:7px;font-weight:600;font-size:12px}.dot{width:8px;height:8px;border-radius:50%;background:var(--muted)}.UP .dot{background:var(--green);box-shadow:0 0 10px #35d39a66}.DOWN .dot{background:var(--red)}.DEGRADED .dot{background:var(--yellow)}.PENDING .dot{background:var(--muted)}.target{color:var(--muted);max-width:240px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.empty{text-align:center;color:var(--muted);padding:35px 10px}.notice{color:var(--muted);font-size:12px;line-height:1.6;margin-top:14px}.refresh{font-size:12px;color:var(--muted)}.toast{margin:12px 0;color:var(--yellow);font-size:13px}.foot{color:var(--muted);font-size:12px;margin-top:18px}
@media(max-width:850px){.content{grid-template-columns:1fr}.cards{grid-template-columns:repeat(2,1fr)}}@media(max-width:480px){main{padding:18px 12px}.cards{gap:8px}.card{padding:13px}.value{font-size:25px}}
</style></head><body><main>
<header class="top"><div class="brand"><div class="logo">⌁</div><div><h1 style="font-size:22px;margin:0">Live Server Monitor</h1><div class="sub">Infrastructure availability dashboard</div></div></div><div class="pill">● Monitoring active · checks every <span id="interval">30</span>s</div></header>
<section class="cards"><div class="card"><div class="label">Total monitors</div><div class="value" id="total">0</div></div><div class="card"><div class="label">Online</div><div class="value green" id="up">0</div></div><div class="card"><div class="label">Offline</div><div class="value red" id="down">0</div></div><div class="card"><div class="label">Degraded</div><div class="value yellow" id="degraded">0</div></div></section>
<section class="content"><div class="panel"><h2>Add a monitor</h2><form id="add"><div class="field"><label for="name">Monitor name</label><input id="name" placeholder="Production website" maxlength="80" required></div><div class="field"><label for="kind">Check type</label><select id="kind"><option value="http">HTTP / HTTPS</option><option value="tcp">TCP port</option></select></div><div class="field"><label for="target">URL or hostname:port</label><input id="target" placeholder="https://example.com" required></div><button class="full" type="submit">＋ Add monitor</button></form><div id="toast" class="toast"></div><div class="notice">HTTP checks report UP for responses below 500, including 4xx responses (the web server is reachable). TCP checks confirm that a port accepts connections. Avoid adding URLs that contain credentials.</div></div>
<div class="panel"><div class="listhead"><h2 style="margin:0">Monitored services</h2><span class="refresh" id="updated">Loading…</span></div><div class="tablewrap"><table><thead><tr><th>Service</th><th>Status</th><th>Response</th><th>Last check</th><th></th></tr></thead><tbody id="rows"></tbody></table></div><div class="foot">History is retained for 7 days. Refreshes automatically every 10 seconds.</div></div></section>
<div class="foot">For private use: keep this dashboard behind a VPN or authenticated reverse proxy. Do not expose it directly to the public internet.</div></main>
<script>
const $=id=>document.getElementById(id);let monitors=[];
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function time(s){if(!s)return '—';try{return new Date(s).toLocaleString()}catch{return s}}
function statusLabel(s){return s==='UP'?'Online':s==='DOWN'?'Offline':s==='DEGRADED'?'Degraded':'Checking'}
async function load(){try{const r=await fetch('/api/monitors');if(!r.ok)throw Error('API returned '+r.status);monitors=await r.json();$('total').textContent=monitors.length;$('up').textContent=monitors.filter(m=>m.status==='UP').length;$('down').textContent=monitors.filter(m=>m.status==='DOWN').length;$('degraded').textContent=monitors.filter(m=>m.status==='DEGRADED').length;
$('rows').innerHTML=monitors.length?monitors.map(m=>`<tr><td><strong>${esc(m.name)}</strong><div class="target" title="${esc(m.target)}">${esc(m.target)}</div></td><td><span class="status ${esc(m.status)}"><span class="dot"></span>${statusLabel(m.status)}</span>${m.last_error?`<div class="target" title="${esc(m.last_error)}">${esc(m.last_error)}</div>`:''}</td><td>${m.response_ms==null?'—':esc(m.response_ms)+' ms'}</td><td>${esc(time(m.last_checked))}</td><td><button class="danger" onclick="removeMonitor(${m.id})" title="Delete monitor">×</button></td></tr>`).join(''):'<tr><td colspan="5" class="empty">No monitors yet. Add a URL or TCP port to begin.</td></tr>';
$('updated').textContent='Updated '+new Date().toLocaleTimeString()}catch(e){$('updated').textContent='Connection error';$('toast').textContent='Unable to load monitor data: '+e.message}}
async function removeMonitor(id){if(!confirm('Delete this monitor and its history?'))return;const r=await fetch('/api/monitors/'+id,{method:'DELETE'});if(r.ok)load();else alert('Could not delete monitor')}
$('kind').addEventListener('change',()=>{$('target').placeholder=$('kind').value==='http'?'https://example.com':'example.com:443'});
$('add').addEventListener('submit',async e=>{e.preventDefault();$('toast').textContent='';const payload={name:$('name').value.trim(),target:$('target').value.trim(),kind:$('kind').value};try{const r=await fetch('/api/monitors',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});const d=await r.json();if(!r.ok)throw Error(d.detail||'Could not add monitor');$('name').value='';$('target').value='';$('toast').textContent=d.message;load()}catch(err){$('toast').textContent=err.message}});
load();setInterval(load,10000);fetch('/api/health').then(r=>r.json()).then(d=>$('interval').textContent=d.interval_seconds).catch(()=>{});
</script></body></html>'''
