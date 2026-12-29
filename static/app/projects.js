/* Projects: repositories, their tasks, documents, chat with the judge, Claude sessions. */
import {html,useState,useEffect,useRef,useLayoutEffect,usePoll,api,act,go,num,ago,when,clock,titleOf,cx,Icon,Btn,Pill,Md,Logo,Empty,Loaded,Tabs,Select,Dialog,efforts} from "./core.js";
import {NewTask} from "./tasks.js";

const Sync=({g})=>{const s=g.sync||{};return s.ahead===null||s.ahead===undefined?html`<${Pill}>Solo locale<//>`:!s.ahead&&!s.behind?html`<${Pill} kind="success" icon="check">Aggiornato<//>`
  :html`${s.ahead>0&&html`<${Pill} kind="warning" icon="up">${s.ahead} da inviare<//>`}${s.behind>0&&html`<${Pill} kind="warning" icon="down">${s.behind} da ricevere<//>`}`};

function Assign({onClose,reload}){	// tasks without a project, with the server's guess
  const p=usePoll("task-projects"),ps=usePoll("projects"),[pick,setPick]=useState({}),[busy,setBusy]=useState(false);
  return html`<${Dialog} title="Assegna i compiti ai progetti" wide onClose=${onClose}><${Loaded} p=${p} n=${6} h=${40}>${d=>{
    const names=(ps.data?.projects||[]).map(x=>x.name),rows=Object.entries(d.proposed).sort((a,b)=>b[0]-a[0]).map(([n,x])=>({num:n,project:pick[n]??(names.includes(x)?x:""),doubt:d.doubtful.includes(n)}));
    const save=async()=>{setBusy(true);const r=await act(()=>api("task-projects/apply",{rows:rows.filter(x=>x.project)}),"Compiti assegnati");setBusy(false);if(r){reload();onClose()}};
    return html`<p>Le proposte vengono dai titoli. Controlla quelle segnate come dubbie; chi resta su «Nessuno» non viene toccato.</p>
      <ul class="assign">${rows.map(r=>html`<li key=${r.num}><small>${r.num}</small><span>${titleOf({title:d.tasks[r.num]||"",name:r.num})}</span>${r.doubt&&r.project&&html`<${Pill} kind="warning">Dubbia<//>`}<${Select} aria-label=${"Progetto del compito "+r.num} value=${r.project} options=${[["","Nessuno"],...names.map(x=>[x,x])]} onChange=${v=>setPick({...pick,[r.num]:v})}/></li>`)}</ul>
      <footer><${Btn} onClick=${onClose}>Annulla<//><${Btn} kind="primary" disabled=${busy||!rows.some(r=>r.project)} onClick=${save}>Assegna ${rows.filter(r=>r.project).length}<//></footer>`}}<//><//>`}

function Home(){
  const p=usePoll("projects",30000),[assign,setAssign]=useState(false);
  return html`<header class="top"><h1>Progetti</h1><${Btn} icon="link" onClick=${()=>setAssign(true)}>Assegna i compiti<//></header>
    <${Loaded} p=${p} n=${4} h=${120}>${d=>d.projects.length?html`<ul class="cards">${d.projects.map(x=>{const run=x.tasks.filter(t=>t.state==="in corso").length;
      return html`<li key=${x.id}><a class="card proj" href=${"#/progetti/"+encodeURIComponent(x.id)}><header><${Icon} n=${x.pinned?"star":"folder"}/><h2>${x.name}</h2>${run>0&&html`<${Pill} kind="success">${run} in corso<//>`}</header>
        <p class="proj__c">${x.last_commit||"Nessun commit"}</p><p class="proj__m"><${Pill} icon="branch">${x.git.branch||"nessun ramo"}<//><${Sync} g=${x.git}/>${x.git.dirty>0&&html`<${Pill}>${x.git.dirty} file modificati<//>`}</p><small>${x.tasks.length} ${x.tasks.length===1?"compito":"compiti"} · ${ago(x.git.log?.[0]?.t)}</small></a></li>`})}</ul>`
      :html`<${Empty} icon="folder" title="Nessun progetto trovato">Indica nelle impostazioni le cartelle in cui cercare i repository.<br/><a class="btn" href="#/impostazioni">Apri le impostazioni</a><//>`}<//>
    ${assign&&html`<${Assign} onClose=${()=>setAssign(false)} reload=${p.reload}/>`}`}

const TaskList=({tasks})=>tasks.length?html`<ul class="group rows">${[...tasks].sort((a,b)=>b.num-a.num).map(t=>html`<li key=${t.num}><a href=${"#/compiti/"+t.num}><i class=${"dot dot--"+({"in corso":"run","in coda":"wait",fermo:"stop",fatto:"done"}[t.state])}></i><small>${t.num}</small><span>${titleOf(t)}</span>${t.category!=="nuovo"&&html`<${Pill}>${t.category}<//>`}<small>${ago(t.end)}</small></a></li>`)}</ul>`:html`<${Empty} icon="tasks" title="Nessun compito in questo progetto"/>`;
function Docs({list}){
  const [at,setAt]=useState(0),d=list[at];
  return d?html`<div class="docs"><${Select} class="field docs__pick" aria-label="Documento" value=${at} options=${list.map((x,i)=>[i,x.name])} onChange=${v=>setAt(+v)}/><article class="group doc"><${Md} text=${d.text}/></article></div>`:html`<${Empty} icon="file" title="Nessun documento"/>`}

function Bubbles({items}){	// {me, text, who, t}
  const ref=useRef();useLayoutEffect(()=>{ref.current.scrollTop=ref.current.scrollHeight},[items.length]);
  return html`<div class="talk talk--small" ref=${ref} tabindex="0" aria-label="Messaggi"><div class="talk__in">${items.map((x,i)=>x.line?html`<div class="line" key=${i}><${Icon} n=${x.icon}/><b>${x.who}</b><span class="line__w">${x.text.slice(0,240)}</span></div>`
    :html`<article key=${i} class=${cx("msg",x.me&&"msg--me")}><header>${!x.me&&html`<${Logo} m=${x.who}/>`}<b>${x.me?"Tu":x.who||"modello"}</b><span>${x.t||""}</span></header><${Md} text=${x.text}/></article>`)}${!items.length&&html`<p class="muted talk__none">Ancora nessun messaggio.</p>`}</div></div>`}
function Box({onSend,busy,placeholder,children}){
  const [v,setV]=useState(""),send=async()=>{if(v.trim()&&!busy&&await onSend(v))setV("")};
  return html`<form class="composer" onSubmit=${e=>{e.preventDefault();send()}}><textarea class="field" rows="2" placeholder=${placeholder} aria-label=${placeholder} value=${v} onInput=${e=>setV(e.target.value)} onKeyDown=${e=>{if(e.key==="Enter"&&(e.ctrlKey||e.metaKey)){e.preventDefault();send()}}}></textarea>${children}<button class="btn btn--primary btn--icon" data-icon="send" aria-label="Invia" title="Invia (Ctrl+Invio)" disabled=${busy||!v.trim()}></button></form>`}
/* follows a background answer until it ends */
async function follow(path,live){for(;;){const r=await api(path);live(r);if(!["queued","running"].includes(r.status))return r;await new Promise(k=>setTimeout(k,1200))}}

function Chat({path}){
  const p=usePoll("project/chat?path="+encodeURIComponent(path)),inv=usePoll("models"),[ex,setEx]=useState("auto"),[ef,setEf]=useState(""),[wait,setWait]=useState("");
  const send=async text=>{const r=await act(()=>api("project/chat",{project:path,prompt:text,executor:ex,effort:ef,confirm:true}));if(!r)return false;
    setWait(text);act(()=>follow("project/chat/"+r.run_id,()=>{})).then(d=>{setWait("");p.reload();if(d?.status==="error")act(()=>Promise.reject(new Error(d.error)))});return true};
  const items=[...(p.data?.messages||[]).map(m=>({me:m.role==="user",text:m.text||"",who:m.executor,t:clock(m.time)})),...(wait?[{me:true,text:wait},{line:true,icon:"think",who:"Il giudice sta rispondendo",text:""}]:[])];
  return html`<div class="chat group"><${Bubbles} items=${items}/><${Box} busy=${!!wait} onSend=${send} placeholder="Chiedi al giudice del progetto">
    <div class="composer__opts"><${Select} aria-label="Modello" value=${ex} options=${[["auto","Automatico"],...(inv.data?.models||[]).filter(m=>m.state==="disponibile"||m.id===ex).map(m=>[m.id,m.id])]} onChange=${v=>{setEx(v);setEf("")}}/>${efforts(ex).length>1&&html`<${Select} aria-label="Impegno" value=${ef} options=${efforts(ex)} onChange=${setEf}/>`}</div><//></div>`}

function Sessions({path}){
  const q="?project="+encodeURIComponent(path),p=usePoll("claude/sessions"+q),[id,setId]=useState("");
  if(id)return html`<${Session} id=${id} q=${q} path=${path} can=${p.data?.enabled} back=${()=>setId("")}/>`;
  return html`<${Loaded} p=${p} n=${4} h=${48}>${d=>d.sessions.length?html`<ul class="group rows">${d.sessions.map(s=>html`<li key=${s.id}><button type="button" onClick=${()=>setId(s.id)}><${Icon} n=${s.linked?"star":"chat"}/><span>${s.title}</span><small>${ago(s.mtime)}</small></button></li>`)}</ul>`:html`<${Empty} icon="chat" title="Nessuna sessione di Claude Code">Compaiono qui se Claude Code gira su questo server.<//>`}<//>`}
function Session({id,q,path,can,back}){
  const p=usePoll("claude/session/"+id+q),[run,setRun]=useState(null);
  const send=async text=>{const r=await act(()=>api("claude/send",{project:path,session:id,prompt:text,confirm:true}));if(!r)return false;setRun({id:r.run_id});act(()=>follow("runs/"+r.run_id,x=>setRun(x))).then(()=>{setRun(null);p.reload()});return true};
  return html`<div class="chat group"><header class="chat__head"><${Btn} icon="back" kind="flat" label="Torna alle sessioni" onClick=${back}/>${can&&html`<${Btn} disabled=${!!run} onClick=${()=>send("/compact")} title="Riassume la chat: i messaggi dopo costano meno">Riassumi<//>`}${run&&html`<${Btn} kind="danger" icon="stop" onClick=${()=>act(()=>api(`runs/${run.id}/stop`,{}),"Interruzione richiesta")}>Ferma<//>`}</header>
    <${Loaded} p=${p} n=${4} h=${60}>${d=>html`<${Bubbles} items=${[...d.events.filter(e=>e.text).map(e=>e.type==="message"?{me:e.role==="user",text:e.text,who:e.model||"claude"}:{line:true,icon:e.type==="tool"?"extension":"think",who:e.name||"Ragiona",text:e.text}),...(run?[{text:run.output||"…",who:"claude"}]:[])]}/>`}<//>
    ${can?html`<${Box} busy=${!!run} onSend=${send} placeholder="Continua la sessione"/>`:html`<p class="muted chat__off">Da qui si può solo leggere: l'invio si abilita dalle impostazioni, aprendo la dashboard sul server stesso.</p>`}</div>`}

function Project({id,conf,jobs}){
  const p=usePoll("project?path="+encodeURIComponent(id),20000),[tab,setTab]=useState("tasks"),[fresh,setFresh]=useState(false);
  return html`<${Loaded} p=${p} n=${4} h=${90}>${d=>html`<header class="top"><a class="btn btn--icon btn--flat" data-icon="back" href="#/progetti" aria-label="Torna ai progetti"></a><h1>${d.name||d.git.name}</h1><${Btn} kind="primary" icon="add" onClick=${()=>setFresh(true)}>Nuovo compito<//></header>
    <p class="proj__m"><${Pill} icon="branch">${d.git.branch||"nessun ramo"}<//><${Sync} g=${d.git}/>${d.git.dirty>0&&html`<${Pill}>${d.git.dirty} file modificati<//>`}${/^https?:/.test(d.git.remote||"")&&html`<a class="btn btn--flat" data-icon="link" href=${d.git.remote} target="_blank" rel="noopener">${d.git.provider}</a>`}</p>
    <${Tabs} label="Sezioni del progetto" value=${tab} onChange=${setTab} tabs=${[["tasks","Compiti",d.tasks.length],["docs","Documenti",d.readmes.length],["chat","Chat"],["claude","Claude Code"],["git","Commit"]]}/>
    <div class="proj__body" role="tabpanel">${tab==="tasks"?html`<${TaskList} tasks=${d.tasks}/>`:tab==="docs"?html`<${Docs} list=${d.readmes}/>`:tab==="chat"?html`<${Chat} path=${id}/>`:tab==="claude"?html`<${Sessions} path=${id}/>`
      :html`<ul class="group rows">${(d.git.log||[]).map(c=>html`<li key=${c.hash}><div><code>${c.hash}</code><span>${c.subject}</span><small>${c.author} · ${ago(c.t)}</small></div></li>`)}</ul>`}</div>
    ${fresh&&html`<${NewTask} conf=${conf.data} project=${d.name||id} onClose=${()=>setFresh(false)} onDone=${n=>{jobs.reload();go("compiti",n)}}/>`}`}<//>`}
export const Projects=({arg,conf,jobs})=>html`<div class="wrap">${arg?html`<${Project} key=${arg} id=${arg} conf=${conf} jobs=${jobs}/>`:html`<${Home}/>`}</div>`;
