#!/usr/bin/env python3
"""
Live page of the agents run by agent.py / queue.sh.

  python3 dashboard.py [port]          (default 8765)

One page laid out like a chat app: the tasks on the left, the selected
task's "conversation" (model turns, tool calls, nudges, review) in the
middle with a box to send a correction, its description, reports and
review fixed on the right; one column on a phone. "+ New task" writes a
task file. Everything is read from the data folder on each request.
Environment:
  AGENT_DATA       data folder (tasks/, logs/, review/, STATO.md); default ./agents
  AGENT_DASH_HOST  address to listen on (default 127.0.0.1; 0.0.0.0 = LAN)
  AGENT_DASH_PIN   PIN asked for changes coming from another device; without
                   it, other devices can only look
A correction or a new task starts queue.sh (next to this file) if no queue runs.
"""
import glob
import json
import os
import re
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

G = os.path.abspath(os.environ.get("AGENT_DATA", os.path.join(os.getcwd(), "agents")))
ROOT = os.path.dirname(G)
HOST = os.environ.get("AGENT_DASH_HOST", "127.0.0.1")
PIN = os.environ.get("AGENT_DASH_PIN", "")
TASKS = os.path.join(G, "tasks")
LOGS = os.path.join(G, "logs")
REVIEW = os.path.join(G, "review")
STATO = os.path.join(G, "STATO.md")
QUEUE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "queue.sh")


def read(path, limit=None):
    try:
        with open(path, errors="replace") as f:
            return f.read(limit) if limit else f.read()
    except OSError:
        return ""


def done_set():
    return {int(n) for n in re.findall(r"(?m)^\s*FATTO\s+(\d+)\s*$", read(STATO))}


def procs():
    """Command lines of the running agent and queue processes."""
    out = []
    for c in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(c, "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        if "agent.py" in cmd or "queue.sh" in cmd:
            out.append(cmd)
    return out


def task_files():
    items = []
    for p in glob.glob(os.path.join(TASKS, "*.md")):
        name = os.path.basename(p)[:-3]
        m = re.match(r"(\d+)", name)
        if m:
            items.append((int(m.group(1)), name, p))
    return sorted(items)


def title_of(text, name):
    first = text.split("\n", 1)[0].lstrip("# ").strip()
    return first or name


def log_events(name):
    """The runner's per-step lines for a task."""
    ev = []
    for line in read(os.path.join(LOGS, name + ".jsonl")).splitlines():
        try:
            ev.append(json.loads(line))
        except ValueError:
            pass
    return ev


def reports_of(text):
    paths = []
    for p in re.findall(r"`([^`\s]+)`", text):
        full = os.path.abspath(os.path.expanduser(p))
        if not p.endswith("/") and (full + "/").startswith(G + "/") and p not in paths:
            paths.append(p)
    out = []
    for p in paths:
        full = os.path.expanduser(p)
        out.append({"path": p, "exists": os.path.exists(full),
                    "discarded": os.path.exists(full + ".scartato"),
                    "text": read(full, 20000) or read(full + ".scartato", 20000)})
    return out


def review_of(name):
    r = read(os.path.join(REVIEW, name + ".md"), 20000)
    c = os.path.exists(os.path.join(REVIEW, name + ".claude.md"))
    verdict = r.split("\n", 1)[0].strip() if r else ("in attesa di Claude" if c else "")
    return {"verdict": verdict, "text": r, "claude": c}


def is_running(name, pr):
    return any(re.search(r"agent\.py .*tasks/%s\.md" % re.escape(name), c) for c in pr)


def summary(num, name, path, done, running):
    text = read(path)
    ev = log_events(name)
    models, tokens, times = {}, 0, []
    for e in ev:
        if "msg" in e:
            m = e.get("picked") or e.get("model") or "?"
            models[m] = models.get(m, 0) + 1
            tokens += ((e.get("usage") or {}).get("total_tokens") or 0)
        if e.get("t"):
            times.append(e["t"])
    out_tail = read(os.path.join(LOGS, name + ".out"))[-3000:]
    if running:
        state = "in corso"
    elif num in done:
        state = "fatto"
    elif ev or out_tail:
        state = "fermo"	# ran, ended without finishing (step limit, errors)
    else:
        state = "in coda"
    logf = os.path.join(LOGS, name + ".jsonl")
    if not times and os.path.exists(logf):
        times = [os.path.getctime(logf), os.path.getmtime(logf)]
    rv = review_of(name)
    return {"num": num, "name": name, "title": title_of(text, name), "state": state,
            "models": models, "tokens": tokens, "steps": sum(models.values()),
            "start": min(times) if times else None, "end": max(times) if times else None,
            "verdict": rv["verdict"],
            "discarded": any(r["discarded"] for r in reports_of(text))}


def all_jobs():
    done, pr = done_set(), procs()
    return [summary(num, name, path, done, is_running(name, pr))
            for num, name, path in task_files()]


def tpm_now():
    now, used = time.time(), 0
    for line in read(os.path.join(LOGS, "tpm.ledger")).splitlines():
        parts = line.split()
        try:
            if now - float(parts[0]) < 60:
                used += int(parts[1])
        except (ValueError, IndexError):
            pass
    return used


def detail(num):
    for n, name, path in task_files():
        if n == num:
            text = read(path)
            return {"summary": summary(n, name, path, done_set(), is_running(name, procs())),
                    "text": text, "events": log_events(name)[-400:],
                    "reports": reports_of(text), "review": review_of(name),
                    "out": read(os.path.join(LOGS, name + ".out"))[-4000:]}
    return None


def queue_running():
    return any("queue.sh" in c for c in procs())


def start_queue():
    if queue_running():
        return "coda già attiva"
    log = os.path.join(LOGS, "queue-dash-%d.log" % int(time.time()))
    subprocess.Popen(["setsid", "nohup", "bash", QUEUE, "2"], cwd=ROOT, env={**os.environ, "AGENT_DATA": G},
                     stdout=open(log, "w"), stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, start_new_session=True)
    return "coda avviata"


def new_task(title, body):
    nums = [n for n, _, _ in task_files()]
    num = (max(nums) + 1) if nums else 1
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "compito"
    path = os.path.join(TASKS, "%02d-%s.md" % (num, slug))
    with open(path, "w") as f:
        f.write("# Compito %d — %s\n%s\n" % (num, title.strip(), body.strip()))
    return num, start_queue()


def correct(num, text):
    """The owner's correction: appended to the task, the task is run again."""
    for n, name, path in task_files():
        if n == num:
            with open(path, "a") as f:
                f.write("\n\n## Correzione del proprietario (%s)\n%s\n"
                        % (time.strftime("%Y-%m-%d %H:%M"), text.strip()))
            keep = [l for l in read(STATO).splitlines()
                    if not re.match(r"^\s*FATTO\s+%d\s*$" % num, l)]
            with open(STATO, "w") as f:
                f.write("\n".join(keep) + "\n")
            return start_queue()
    return "compito non trovato"


PAGE = r"""<!doctype html>
<html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent Dashboard</title>
<style>
:root{--bg:#171717;--side:#0f0f0f;--panel:#1e1e1e;--line:#2c2c2c;--text:#e8e8e8;--dim:#9a9a9a;
--acc:#4fa3ff;--ok:#3fbf6f;--run:#f0b429;--bad:#ef5350;--bub:#262626;--me:#1d3557}
*{box-sizing:border-box}html,body{height:100%;margin:0}
body{background:var(--bg);color:var(--text);font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
display:grid;grid-template-columns:300px 1fr 380px;grid-template-rows:100%;overflow:hidden}
aside,main,section{min-height:0;display:flex;flex-direction:column}
aside{background:var(--side);border-right:1px solid var(--line)}
.brand{padding:14px 14px 8px;font-weight:600;font-size:15px}
.brand small{display:block;color:var(--dim);font-weight:400;font-size:12px;margin-top:2px}
.newbtn{margin:6px 12px 8px;padding:9px;border:1px solid var(--line);border-radius:10px;background:var(--panel);
color:var(--text);cursor:pointer;text-align:left;font-size:14px}.newbtn:hover{border-color:var(--acc)}
.search{margin:0 12px 8px;padding:8px 10px;border-radius:8px;border:1px solid var(--line);background:#141414;color:var(--text)}
.filters{display:flex;gap:4px;padding:0 12px 8px;flex-wrap:wrap}
.filters button{background:none;border:1px solid var(--line);color:var(--dim);border-radius:12px;padding:2px 9px;cursor:pointer;font-size:12px}
.filters button.on{color:var(--text);border-color:var(--acc)}
#list{overflow-y:auto;flex:1;padding:0 6px 10px}
.item{padding:8px 10px;border-radius:8px;cursor:pointer;display:flex;gap:8px;align-items:flex-start}
.item:hover{background:#1b1b1b}.item.sel{background:#262626}
.dot{width:8px;height:8px;border-radius:50%;margin-top:6px;flex:none;background:var(--dim)}
.dot.in-corso{background:var(--run);animation:p 1.2s infinite}.dot.fatto{background:var(--ok)}
.dot.fermo{background:var(--bad)}.dot.in-coda{background:#666}
@keyframes p{50%{opacity:.3}}
.item .t{font-size:13px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.item .m{font-size:11px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.item .tw{min-width:0;flex:1}
main{border-right:1px solid var(--line)}
.head{padding:12px 18px;border-bottom:1px solid var(--line)}
.head h2{margin:0;font-size:16px}.head .meta{color:var(--dim);font-size:12px;margin-top:3px}
.badge{display:inline-block;padding:1px 7px;border-radius:9px;font-size:11px;margin-right:5px;border:1px solid var(--line)}
.badge.ok{color:var(--ok);border-color:var(--ok)}.badge.bad{color:var(--bad);border-color:var(--bad)}
.badge.run{color:var(--run);border-color:var(--run)}
#conv{flex:1;overflow-y:auto;padding:18px}
.msg{max-width:860px;margin:0 auto 14px}
.who{font-size:11px;color:var(--dim);margin-bottom:3px}
.bubble{background:var(--bub);border-radius:12px;padding:10px 13px;white-space:pre-wrap;word-wrap:break-word}
.bubble.task{background:var(--me)}
.bubble.review{border:1px solid #6a4fc6}
.tool{max-width:860px;margin:0 auto 8px;border:1px solid var(--line);border-radius:10px;font-size:12px}
.tool summary{padding:6px 10px;cursor:pointer;color:var(--dim);list-style:none;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tool summary b{color:var(--acc);font-weight:600}
.tool pre{margin:0;padding:8px 10px;border-top:1px solid var(--line);max-height:300px;overflow:auto;white-space:pre-wrap}
.note{max-width:860px;margin:0 auto 12px;font-size:12px;color:var(--run);border-left:3px solid var(--run);padding:4px 10px}
.composer{border-top:1px solid var(--line);padding:12px 18px}
.composer form{max-width:860px;margin:0 auto;display:flex;gap:8px}
textarea{flex:1;resize:none;height:62px;border-radius:12px;border:1px solid var(--line);background:#141414;color:var(--text);padding:10px;font:inherit}
.send{flex:none;border:0;border-radius:10px;background:var(--acc);color:#fff;padding:0 16px;cursor:pointer;font-weight:600}
textarea{min-width:0}
.send:disabled{opacity:.4}
.hint{max-width:860px;margin:5px auto 0;font-size:11px;color:var(--dim)}
section{background:var(--panel)}
.tabs{display:flex;border-bottom:1px solid var(--line)}
.tabs button{flex:1;background:none;border:0;color:var(--dim);padding:11px 4px;cursor:pointer;font-size:13px;border-bottom:2px solid transparent}
.tabs button.on{color:var(--text);border-bottom-color:var(--acc)}
#side{flex:1;overflow-y:auto;padding:14px;font-size:13px}
#side pre{white-space:pre-wrap;word-wrap:break-word;background:#161616;border:1px solid var(--line);border-radius:8px;padding:10px;font-size:12px}
#side h4{margin:14px 0 6px;font-size:13px}
.stats{display:grid;grid-template-columns:1fr 1fr;gap:6px}
.stat{background:#161616;border:1px solid var(--line);border-radius:8px;padding:7px 9px}
.stat b{display:block;font-size:15px}.stat span{font-size:11px;color:var(--dim)}
.empty{color:var(--dim);text-align:center;margin-top:30vh}
dialog{background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:14px;width:min(640px,92vw);padding:18px}
dialog::backdrop{background:#0009}
dialog input,dialog textarea{width:100%;margin:6px 0 10px;border-radius:8px;border:1px solid var(--line);background:#141414;color:var(--text);padding:9px;font:inherit}
dialog textarea{height:220px;resize:vertical}
.row{display:flex;gap:8px;justify-content:flex-end}
.btn2{background:none;border:1px solid var(--line);color:var(--text);border-radius:10px;padding:8px 14px;cursor:pointer}
#toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%);background:#333;padding:8px 14px;border-radius:10px;display:none}
@media (max-width:1100px){body{grid-template-columns:240px 1fr}section{display:none}}
@media (max-width:768px){body{display:block;overflow:auto;font-size:16px}aside{height:auto;max-height:45vh}main{min-height:80vh}section{display:flex;max-height:none}.item{padding:12px}.send,.newbtn{min-height:44px}#conv{max-height:60vh}}
</style></head><body>
<aside>
  <div class="brand">Agent Dashboard<small id="top">…</small></div>
  <button class="newbtn" onclick="document.getElementById('dlg').showModal()">＋ Nuovo compito</button>
  <input class="search" id="q" placeholder="Cerca compiti…" oninput="renderList()">
  <div class="filters" id="filters"></div>
  <div id="list"></div>
</aside>
<main>
  <div class="head" id="head"><h2>Seleziona un compito</h2><div class="meta"></div></div>
  <div id="conv"><div class="empty">Nessun compito selezionato</div></div>
  <div class="composer"><form id="fc">
    <textarea id="corr" placeholder="Manda una correzione all'agente: il compito ripartirà con questa nota… (Ctrl+Invio)"></textarea>
    <button class="send" id="sendb" disabled>Invia</button></form>
    <div class="hint">La correzione viene aggiunta al compito e il compito torna in coda.</div></div>
</main>
<section>
  <div class="tabs"><button class="on" data-t="info">Dettagli</button><button data-t="rep">Report</button>
  <button data-t="rev">Revisione</button><button data-t="out">Log</button></div>
  <div id="side"></div>
</section>
<dialog id="dlg"><form method="dialog" id="fn">
  <h3 style="margin-top:0">Nuovo compito</h3>
  <label>Titolo</label><input id="nt" required placeholder="es. Wi-Fi: controlla il clock di riferimento">
  <label>Istruzioni (file, righe, report da scrivere dentro la cartella dati, tra apici inversi)</label>
  <textarea id="nb" required></textarea>
  <div class="row"><button class="btn2" value="cancel" formnovalidate>Annulla</button>
  <button class="send" value="ok">Crea e avvia</button></div></form></dialog>
<div id="toast"></div>
<script>
let jobs=[],sel=null,det=null,tab="info",filt="tutti",jump=true;
const $=id=>document.getElementById(id);
function pinHdr(){let p="";try{p=localStorage.getItem("agentPin")||""}catch(e){}
  if(!/^(127\.0\.0\.1|localhost|\[::1\])$/.test(location.hostname)&&!p){p=prompt("PIN")||"";try{localStorage.setItem("agentPin",p)}catch(e){}}
  return {"Content-Type":"application/json","X-Pin":p}}
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const ago=t=>{if(!t)return"";const d=Date.now()/1000-t;if(d<60)return Math.round(d)+" s fa";if(d<3600)return Math.round(d/60)+" min fa";if(d<86400)return Math.round(d/3600)+" h fa";return new Date(t*1000).toLocaleDateString("it")};
const dur=(a,b)=>{if(!a||!b)return"–";const s=Math.round(b-a);return s<60?s+" s":Math.round(s/60)+" min"};
const fmt=n=>n>=1e6?(n/1e6).toFixed(1)+"M":n>=1e3?(n/1e3).toFixed(1)+"k":String(n||0);
function toast(t){const e=$("toast");e.textContent=t;e.style.display="block";setTimeout(()=>e.style.display="none",3000)}
const FILTERS=["tutti","in corso","in coda","fermo","fatto"];
$("filters").innerHTML=FILTERS.map(f=>`<button data-f="${f}" class="${f==filt?"on":""}">${f}</button>`).join("");
$("filters").onclick=e=>{if(!e.target.dataset.f)return;filt=e.target.dataset.f;
  [...$("filters").children].forEach(b=>b.classList.toggle("on",b.dataset.f==filt));renderList()};
document.querySelector(".tabs").onclick=e=>{if(!e.target.dataset.t)return;tab=e.target.dataset.t;
  [...document.querySelectorAll(".tabs button")].forEach(b=>b.classList.toggle("on",b.dataset.t==tab));renderSide()};
function renderList(){
  const q=$("q").value.toLowerCase();
  const l=jobs.filter(j=>(filt=="tutti"||j.state==filt)&&(!q||(j.num+" "+j.title).toLowerCase().includes(q)))
    .sort((a,b)=>b.num-a.num);
  $("list").innerHTML=l.map(j=>{const top=Object.entries(j.models).sort((a,b)=>b[1]-a[1])[0];
    const v=j.verdict?` · ${esc(j.verdict.replace("VERDETTO: ",""))}`:"";
    return `<div class="item ${j.num==sel?"sel":""}" data-n="${j.num}"><div class="dot ${j.state.replace(" ","-")}"></div>
    <div class="tw"><div class="t">${j.num} · ${esc(j.title.replace(/^Compito \d+\s*[—-]\s*/,""))}</div>
    <div class="m">${j.state}${j.discarded?" · scartato":""}${v} · ${top?esc(top[0]):"—"} · ${ago(j.end)}</div></div></div>`}).join("")
    ||`<div class="m" style="padding:12px">Nessun compito</div>`;
}
$("list").onclick=e=>{const it=e.target.closest(".item");if(!it)return;sel=+it.dataset.n;jump=true;renderList();loadDetail()};
function badge(s){const c=s=="fatto"?"ok":s=="fermo"?"bad":s=="in corso"?"run":"";return `<span class="badge ${c}">${s}</span>`}
function renderHead(){const s=det.summary;
  $("head").innerHTML=`<h2>${esc(s.title)}</h2><div class="meta">${badge(s.state)}${s.verdict?`<span class="badge">${esc(s.verdict)}</span>`:""}
  ${s.steps} passi · ${fmt(s.tokens)} token · ${dur(s.start,s.end)} · ${ago(s.end)}</div>`}
function renderConv(){
  const c=$("conv");const atBottom=c.scrollHeight-c.scrollTop-c.clientHeight<80;
  const open=new Set([...c.querySelectorAll("details[open]")].map(d=>d.dataset.k));
  let h=`<div class="msg"><div class="who">compito</div><div class="bubble task">${esc(det.text)}</div></div>`;
  det.events.forEach((e,i)=>{
    const rv=e.review?" review":"";
    if(e.msg){const who=(e.picked||e.model||"modello")+(e.usage?` · ${fmt(e.usage.total_tokens)} token`:"")+(e.t?` · ${new Date(e.t*1000).toLocaleTimeString("it")}`:"")+(e.review?" · revisione":"");
      const txt=(e.msg.content||"").trim();
      const calls=(e.msg.tool_calls||[]).map(t=>t.function?t.function.name:"").filter(Boolean);
      if(txt)h+=`<div class="msg"><div class="who">${esc(who)}</div><div class="bubble${rv}">${esc(txt)}</div></div>`;
      else h+=`<div class="msg"><div class="who">${esc(who)} → ${esc(calls.join(", ")||"(nessun testo)")}</div></div>`;}
    else if(e.tool){h+=`<details class="tool" data-k="${i}" ${open.has(String(i))?"open":""}><summary><b>${esc(e.tool)}</b> ${esc((e.args||"").slice(0,160))}${e.review?" · revisione":""}</summary><pre>${esc(e.args)}\n\n${esc(e.result)}</pre></details>`}
    else if(e.nudge){h+=`<div class="note">runner: ${esc(e.nudge)}</div>`}
  });
  c.innerHTML=h;if(jump||atBottom){c.scrollTop=c.scrollHeight}jump=false;
}
function renderSide(){
  if(!det){$("side").innerHTML="";return}const s=det.summary;let h="";
  if(tab=="info"){h=`<div class="stats"><div class="stat"><b>${s.state}</b><span>stato</span></div>
    <div class="stat"><b>${s.steps}</b><span>passi</span></div><div class="stat"><b>${fmt(s.tokens)}</b><span>token</span></div>
    <div class="stat"><b>${dur(s.start,s.end)}</b><span>durata</span></div></div>
    <h4>Modelli</h4>${Object.entries(s.models).sort((a,b)=>b[1]-a[1]).map(([m,n])=>`<div>${esc(m)} <span style="color:var(--dim)">× ${n}</span></div>`).join("")||"—"}
    <h4>Inizio / fine</h4><div>${s.start?new Date(s.start*1000).toLocaleString("it"):"—"}<br>${s.end?new Date(s.end*1000).toLocaleString("it"):"—"}</div>
    <h4>Descrizione</h4><pre>${esc(det.text)}</pre>`}
  else if(tab=="rep"){h=det.reports.map(r=>`<h4>${esc(r.path)} ${r.discarded?'<span class="badge bad">scartato</span>':r.exists?'<span class="badge ok">presente</span>':'<span class="badge">mancante</span>'}</h4><pre>${esc(r.text||"(vuoto)")}</pre>`).join("")||"Nessun report atteso"}
  else if(tab=="rev"){const r=det.review;h=r.verdict?`<h4>${esc(r.verdict)}</h4><pre>${esc(r.text||"Revisione passata a Claude: la fa al prossimo controllo.")}</pre>`:"Nessuna revisione (i compiti prima della revisione automatica non ne hanno)."}
  else{h=`<pre>${esc(det.out||"(vuoto)")}</pre>`}
  $("side").innerHTML=h;
}
async function loadJobs(){try{const r=await fetch("api/jobs");const d=await r.json();jobs=d.jobs;
  $("top").textContent=`${jobs.length} compiti · ${d.running} in corso · ${d.queued} in coda · ${fmt(d.tpm)} token/min · coda ${d.queue?"attiva":"ferma"}`;
  renderList()}catch(e){$("top").textContent="server non raggiungibile"}}
async function loadDetail(){if(sel==null)return;try{const r=await fetch("api/job/"+sel);if(!r.ok)return;det=await r.json();
  $("sendb").disabled=false;renderHead();renderConv();renderSide()}catch(e){}}
$("fc").onsubmit=async e=>{e.preventDefault();const t=$("corr").value.trim();if(!t||sel==null)return;
  const r=await fetch("api/correct",{method:"POST",headers:pinHdr(),body:JSON.stringify({num:sel,text:t})});
  const d=await r.json();$("corr").value="";toast("Correzione inviata: "+(d.result||d.error));loadJobs();loadDetail()};
$("corr").onkeydown=e=>{if(e.key=="Enter"&&(e.ctrlKey||e.metaKey))$("fc").requestSubmit()};
$("fn").onsubmit=async e=>{if(e.submitter&&e.submitter.value!="ok")return;e.preventDefault();
  const r=await fetch("api/new",{method:"POST",headers:pinHdr(),body:JSON.stringify({title:$("nt").value,body:$("nb").value})});
  const d=await r.json();if(!r.ok){toast(d.error);return}$("dlg").close();$("nt").value=$("nb").value="";toast(`Compito ${d.num} creato: ${d.result}`);
  await loadJobs();sel=d.num;jump=true;renderList();loadDetail()};
loadJobs();setInterval(()=>{loadJobs();loadDetail()},3000);
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self.send(200, PAGE, "text/html")
        if self.path == "/api/jobs":
            j = all_jobs()
            return self.send(200, json.dumps({
                "jobs": j, "tpm": tpm_now(), "queue": queue_running(),
                "running": sum(x["state"] == "in corso" for x in j),
                "queued": sum(x["state"] == "in coda" for x in j)}))
        m = re.match(r"^/api/job/(\d+)$", self.path)
        if m:
            d = detail(int(m.group(1)))
            return self.send(200 if d else 404, json.dumps(d))
        self.send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        # same-origin only: the page's own fetch, not another site in the browser
        local = self.client_address[0] in ("127.0.0.1", "::1")
        if not local and (not PIN or self.headers.get("X-Pin", "") != PIN):
            return self.send(403, json.dumps({"error": "pin" if PIN else "read-only from other devices"}))
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        if origin and host and not origin.endswith("//" + host):
            return self.send(403, json.dumps({"error": "origin"}))
        try:
            n = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(min(n, 200000)) or b"{}")
        except ValueError:
            return self.send(400, json.dumps({"error": "bad json"}))
        if self.path == "/api/new":
            title, text = str(body.get("title", "")).strip(), str(body.get("body", "")).strip()
            if not title or not text:
                return self.send(400, json.dumps({"error": "servono titolo e istruzioni"}))
            num, res = new_task(title, text)
            return self.send(200, json.dumps({"num": num, "result": res}))
        if self.path == "/api/correct":
            text = str(body.get("text", "")).strip()
            if not text:
                return self.send(400, json.dumps({"error": "testo vuoto"}))
            return self.send(200, json.dumps({"result": correct(int(body.get("num", -1)), text)}))
        self.send(404, json.dumps({"error": "not found"}))


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    print(f"http://{HOST}:{port}", flush=True)
    ThreadingHTTPServer((HOST, port), H).serve_forever()
