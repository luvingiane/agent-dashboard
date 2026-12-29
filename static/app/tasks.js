/* Tasks: list, conversation, details. */
import {html,useState,useEffect,useLayoutEffect,useRef,useMemo,usePoll,api,act,toast,confirmIt,go,store,num,ago,clock,when,lasted,titleOf,cx,Icon,Btn,Pill,Md,Logo,Empty,Skeleton,Problem,Loaded,Tabs,Select,Dialog,executors,efforts,PRIO} from "./core.js";

const STATE={"in corso":["run","In corso"],"in coda":["wait","In coda"],fermo:["stop","Fermo"],fatto:["done","Fatto"]};
const VERDICT={OK:["ok","Verificato","checks"],CORRETTO:["ok","Corretto","checks"],SCARTATO:["bad","Scartato","close"]};
const SORTS={"num-desc":["Più recenti",(a,b)=>b.num-a.num],"num-asc":["Più vecchi",(a,b)=>a.num-b.num],"end-desc":["Ultima attività",(a,b)=>(b.end||0)-(a.end||0)],title:["Titolo",(a,b)=>titleOf(a).localeCompare(titleOf(b))]};
export const phoneName=d=>d.name||d.media?.title||d.model||"Telefono "+(d.serial||d.port);
const RANK={"in corso":0,"in coda":1};

function List({jobs,sel,onNew,devices}){
  const [q,setQ]=useState(""),[f,setF]=useState(store.get("filter","tutti")),[sort,setSort]=useState(store.get("sort2","num-desc")),[dev,setDev]=useState(store.get("device",""));
  const all=jobs.data?.jobs||[],count=useMemo(()=>{const c={};all.forEach(j=>c[j.state]=(c[j.state]||0)+1);return c},[all]);
  const shown=useMemo(()=>{const w=q.toLowerCase().split(/\s+/).filter(Boolean),by=(SORTS[sort]||SORTS["num-desc"])[1];
    return all.filter(j=>(f==="tutti"||j.state===f)&&(!dev||(j.device||"-")===dev)&&w.every(x=>(j.num+" "+j.title).toLowerCase().includes(x)))
      .sort((a,b)=>(RANK[a.state]??2)-(RANK[b.state]??2)||(a.state==="in coda"&&b.state==="in coda"?b.prio-a.prio:0)||by(a,b))},[all,q,f,sort,dev]);
  const pick=v=>{setF(v);store.set("filter",v)};
  return html`<section class="list" aria-label="Elenco dei compiti">
    <header class="list__head"><h1>Compiti</h1><${Btn} icon="add" kind="primary" onClick=${onNew}>Nuovo<//></header>
    <div class="list__tools"><input class="field" type="search" placeholder="Filtra per titolo o numero" aria-label="Filtra i compiti" value=${q} onInput=${e=>setQ(e.target.value)}/>
      <${Select} value=${sort} aria-label="Ordine" options=${Object.entries(SORTS).map(([k,v])=>[k,v[0]])} onChange=${v=>{setSort(v);store.set("sort2",v)}}/>
      ${devices.length>0&&html`<${Select} value=${dev} aria-label="Telefono" options=${[["","Tutti i telefoni"],...devices.map(d=>[d.id,phoneName(d)]),["-","Senza telefono"]]} onChange=${v=>{setDev(v);store.set("device",v)}}/>`}</div>
    <div class="chips" role="group" aria-label="Stato">${["tutti",...Object.keys(STATE)].map(k=>html`<button key=${k} type="button" aria-pressed=${f===k?"true":"false"} onClick=${()=>pick(k)}>${k==="tutti"?"Tutti":STATE[k][1]}<small>${k==="tutti"?all.length:count[k]||0}</small></button>`)}</div>
    <div class="list__body"><${Loaded} p=${jobs} n=${8} h=${58}>${()=>shown.length?html`<ul>${shown.map(j=>html`<${Row} key=${j.num} j=${j} on=${j.num===sel}/>`)}</ul>`
      :html`<${Empty} icon="tasks" title=${all.length?"Nessun compito con questo filtro":"Ancora nessun compito"}>${all.length?html`<${Btn} onClick=${()=>{setQ("");pick("tutti");setDev("");store.set("device","")}}>Mostra tutti<//>`:html`<${Btn} kind="primary" icon="add" onClick=${onNew}>Crea il primo<//>`}<//>`}<//></div></section>`}

function Row({j,on}){
  const v=VERDICT[j.kind],m=j.last_model||Object.entries(j.models).sort((a,b)=>b[1]-a[1])[0]?.[0]||(j.exec!=="auto"?j.exec:"");
  return html`<li><a class="row" href=${"#/compiti/"+j.num} aria-current=${on?"true":undefined}>
    <i class=${"dot dot--"+STATE[j.state][0]} title=${STATE[j.state][1]}></i>
    <span class="row__t">${titleOf(j)}</span>
    <span class="row__m"><b>${j.num}</b>${j.prio===2&&html`<${Icon} n="up" class="bad" title="Priorità alta"/>`}${j.prio===0&&html`<${Icon} n="down" title="Priorità bassa"/>`}
      ${j.reviewing?html`<span>In revisione</span>`:v?html`<span class=${v[0]}><${Icon} n=${v[2]}/>${v[1]}</span>`:j.state==="in corso"?html`<span>${num(j.steps)} passi</span>`:j.state!=="fatto"&&html`<span>${j.why||STATE[j.state][1]}</span>`}
      ${j.repeated&&html`<${Icon} n="refresh" title="Rilanciato"/>`}<span class="row__end">${m&&html`<${Logo} m=${m}/>`}${ago(j.end)}</span></span></a></li>`}

/* --- conversation --- */
const cut=(s,n=150)=>{s=String(s??"").replace(/\s+/g," ").trim();return s.length>n?s.slice(0,n)+"…":s};
function told(tool,args){	// a tool call in words: [icon, verb, object]
  let a={};try{a=JSON.parse(args||"{}")}catch(e){a={cmd:args}}
  const lines=a.start?` · righe ${a.start}–${a.end||a.start+149}`:"";
  return {read_file:["read","Legge",a.path+lines],grep:["search","Cerca",`${a.pattern}${a.path?"  in  "+a.path:""}`],list_dir:["folder","Guarda",a.path],
    write_file:["edit","Scrive",a.path],edit_file:["edit","Modifica",a.path],run:["terminal","Esegue",a.cmd||a.command],device:["phone","Telefono",Object.values(a).join(" ")]}[tool]||["extension",tool,Object.values(a).map(x=>cut(x,60)).join(" · ")]}
const ERR=/error|exception|failed|429|50[234]|timeout|troppi errori/i;
/* the runner's events and the CLI's plain output become one list of messages and small lines */
function thread(det){
  const out=[],ev=det.events||[],real=ev.reduce((a,x,i)=>x.msg||x.tool||x.review?i:a,-1);
  ev.forEach((e,i)=>{
    const last=out[out.length-1],t=e.t;
    if(e.stream){if(i>real)out.push({k:"msg",id:"s",m:e.model,text:e.stream,live:true})}
    else if(e.msg){const text=(typeof e.msg.content==="string"?e.msg.content:JSON.stringify(e.msg.content??"")).trim();
      if(text&&text!=='""')out.push({k:"msg",id:i,m:e.picked||e.model,text,t,tok:e.usage?.total_tokens,review:e.review})}
    else if(e.tool){const [icon,verb,what]=told(e.tool,e.args);out.push({k:"line",id:i,icon,verb,what,more:e.result,t,bad:/^(exit [1-9]|errore|error|RIFIUTATO|timeout)/i.test(e.result||"")})}
    else if(e.nudge)out.push({k:"line",id:i,icon:"info",verb:"Richiamo",what:String(e.nudge),t,warn:true});
    else if(e.step==="cd"){if(last?.k==="line"&&last.cd){last.cd++;last.what=`${last.cd} attese, l'ultima alle ${clock(t)}`}
      else out.push({k:"line",id:i,icon:"clock",verb:"Modelli occupati",what:`riprova tra ${e.wait??"?"} s`,t,cd:1,warn:true})}
    else if(e.step==="fallback")out.push({k:"line",id:i,icon:"share",verb:e.to?"Passa a":"Resta sui modelli API",what:e.to?`${e.to} dopo ${e.cooldowns??"?"} attese`:e.note||"",t,warn:true})});
  const cds=ev.some(e=>e.step==="cd"),rows=String(det.out||"").split(/\r?\n/).filter(x=>x&&!(cds&&x.includes("api wait:"))),beat=/^(\[[^\]]+\]\s*)?vivo da \d+ min/;
  const lastBeat=rows.reduce((a,x,i)=>beat.test(x)?i:a,-1);
  rows.forEach((raw,i)=>{const s=raw.replace(/^\[[^\]]+\]\s*/,"");let m;
    if(/^callback$/i.test(s)||/^Reading API keys/.test(s)||beat.test(raw)&&i!==lastBeat)return;
    if((m=s.match(/^(risposta|pensa):\s*([\s\S]*)$/))){out.push({k:m[1]==="pensa"?"think":"msg",id:"o"+i,m:"cli:vibe",text:m[2]});return}
    if((m=s.match(/^([\s\S]*?)\s*\[(completed|failed|running|cancelled|skipped|pending)\]\s*$/))){
      const b=m[1],icon=/^(bash|running|starting|run)\b/i.test(b)?"terminal":/^read/i.test(b)?"read":/^(writ|edit|creat)/i.test(b)?"edit":/^(search|grep|glob|find)/i.test(b)?"search":"extension";
      out.push({k:"line",id:"o"+i,icon,verb:"",what:b,bad:m[2]==="failed"});return}
    out.push({k:"line",id:"o"+i,icon:beat.test(raw)?"activity":"terminal",verb:"",what:s,more:s.length>150?s:"",bad:ERR.test(s)})});
  return out}

function Line({x,live}){
  const body=html`<${Icon} n=${x.icon}/>${x.verb&&html`<b>${x.verb}</b>`}<span class="line__w">${cut(x.what,240)}</span>${x.t&&html`<time>${clock(x.t)}</time>`}`,c=cx("line",x.bad&&"line--bad",x.warn&&"line--warn",live&&"line--live");
  return x.more?html`<details class=${c}><summary>${body}</summary><pre>${x.more}</pre></details>`:html`<div class=${c}>${body}</div>`}

function Conversation({det,running}){
  const box=useRef(),stick=useRef(true),[far,setFar]=useState(false),[whole,setWhole]=useState(false);
  const items=useMemo(()=>thread(det),[det]),brief=(det.text||"").replace(/^[ \t]*#[^\n]*\n+/,"");
  useLayoutEffect(()=>{const b=box.current;if(stick.current)b.scrollTop=b.scrollHeight},[items]);
  const scroll=()=>{const b=box.current,d=b.scrollHeight-b.scrollTop-b.clientHeight;stick.current=d<90;setFar(d>500)};
  const end=items.length-1;
  return html`<div class="talk" ref=${box} onScroll=${scroll} tabindex="0" aria-label="Conversazione"><div class="talk__in">
    <article class="brief"><h3><${Icon} n="tasks"/>Istruzioni</h3><div class=${cx(brief.length>900&&!whole&&"brief__cut")}><${Md} text=${brief}/></div>
      ${brief.length>900&&html`<${Btn} kind="flat" onClick=${()=>setWhole(!whole)} aria-expanded=${whole?"true":"false"}>${whole?"Riduci":"Mostra tutto"}<//>`}</article>
    ${items.map((x,i)=>x.k==="line"?html`<${Line} key=${x.id} x=${x} live=${running&&i===end}/>`
      :x.k==="think"?html`<details key=${x.id} class="line"><summary><${Icon} n="think"/><b>Ragiona</b><span class="line__w">${cut(x.text,240)}</span></summary><${Md} text=${x.text}/></details>`
      :html`<article key=${x.id} class=${cx("msg",x.review&&"msg--review",x.live&&"msg--live")}><header><${Logo} m=${x.m}/><b>${x.m||"modello"}</b>${x.review&&html`<${Pill}>revisione<//>`}<span>${x.live?"sta scrivendo":[clock(x.t),x.tok&&num(x.tok)+" token"].filter(Boolean).join(" · ")}</span></header><${Md} text=${x.text}/></article>`)}
    ${!items.length&&html`<p class="muted talk__none">${running?"L'agente è partito: tra poco compare la prima risposta.":"Nessuna attività finora."}</p>`}
    </div>${far&&html`<${Btn} class="talk__down" icon="down" label="Vai in fondo" onClick=${()=>{box.current.scrollTo({top:1e9,behavior:"smooth"})}}/>`}</div>`}

function Composer({num:n,reload}){
  const key="draft"+n,[v,setV]=useState(store.get(key,"")),[busy,setBusy]=useState(false),area=useRef();
  useLayoutEffect(()=>{const a=area.current;a.style.height="auto";a.style.height=Math.min(200,a.scrollHeight+2)+"px"},[v]);
  const type=x=>{setV(x);store.set(key,x)};
  const send=async()=>{if(!v.trim()||busy)return;setBusy(true);const r=await act(()=>api("correct",{num:n,text:v}),"Correzione inviata: il compito riparte");setBusy(false);if(r){type("");reload()}};
  return html`<form class="composer" onSubmit=${e=>{e.preventDefault();send()}}><textarea ref=${area} rows="1" class="field" placeholder="Scrivi una correzione: il compito riparte da qui" aria-label="Correzione per l'agente" value=${v}
      onInput=${e=>type(e.target.value)} onKeyDown=${e=>{if(e.key==="Enter"&&(e.ctrlKey||e.metaKey)){e.preventDefault();send()}}}></textarea>
    <button class="btn btn--primary btn--icon" data-icon="send" title="Invia (Ctrl+Invio)" aria-label="Invia la correzione" disabled=${!v.trim()||busy}></button></form>`}

/* --- details --- */
function Info({det,conf,reload,devices}){
  const s=det.summary,run=s.state==="in corso",[again,setAgain]=useState(false),[projects,setProjects]=useState(null);
  const set=(body,ok)=>act(()=>api("task",{num:s.num,...body}),ok).then(reload);
  const models=Object.entries(s.models).sort((a,b)=>b[1]-a[1]),max=models[0]?.[1]||1;
  const kill=async()=>{if(await confirmIt({title:"Eliminare il compito?",text:`Il compito ${s.num} ${run?"viene interrotto e ":""}finisce nel cestino della dashboard. I report già scritti restano.`,yes:"Elimina",danger:true})){
    const r=await act(()=>api("kill",{num:s.num}),"Compito spostato nel cestino");if(r){go("compiti");reload()}}};
  const restart=async()=>{if(await confirmIt({title:"Riavviare il compito?",text:"L'agente viene interrotto e il compito torna in coda. Il lavoro del giro in corso può andare perso.",yes:"Riavvia",danger:true}))await act(()=>api("forcerestart",{num:s.num}),"Compito rimesso in coda").then(reload)};
  return html`<dl class="facts"><div><dt>Passi</dt><dd>${num(s.steps)}</dd></div><div><dt>Token</dt><dd>${num(s.tokens)}</dd></div><div><dt>Durata</dt><dd>${lasted(s.start,s.end)}</dd></div><div><dt>Ultimo passo</dt><dd>${ago(s.end)||"—"}</dd></div></dl>
    <div class="group"><label class="opt"><span>Priorità</span><${Select} value=${s.prio} options=${PRIO} onChange=${v=>set({prio:+v},"Priorità salvata")}/></label>
      <label class="opt"><span>Esecutore</span><${Select} value=${s.exec} options=${executors(conf,s.exec)} onChange=${v=>set({exec:v,effort:""},"Esecutore salvato")}/></label>
      ${efforts(s.exec).length>1&&html`<label class="opt"><span>Impegno</span><${Select} value=${s.effort} options=${efforts(s.exec)} onChange=${v=>set({exec:s.exec,effort:v},"Impegno salvato")}/></label>`}
      <label class="opt"><span>Telefono</span><${Select} value=${s.device} options=${[["","Nessuno"],...devices.map(d=>[d.id,phoneName(d)])]} onChange=${v=>act(()=>api("task-device",{num:s.num,device:v}),"Telefono salvato").then(reload)}/></label>
      <div class="opt"><span>Progetto</span>${projects?html`<${Select} aria-label="Progetto" value=${det.project?.name||""} options=${[["","Nessuno"],...projects.map(p=>[p.name,p.name])]} onChange=${v=>act(()=>api("task-project",{num:s.num,project:v}),"Progetto salvato").then(reload)}/>`
        :html`<${Btn} kind="flat" onClick=${()=>act(async()=>setProjects((await api("projects")).projects))}>${det.project?.name||"Assegna"}<//>`}</div></div>
    <div class="actions">${run?html`<${Btn} icon="refresh" onClick=${restart}>Riavvia<//>`:html`<${Btn} icon="refresh" onClick=${()=>setAgain(true)}>Riprova<//>`}<${Btn} icon="trash" kind="danger" onClick=${kill}>Elimina<//></div>
    ${models.length>0&&html`<h3>Modelli usati</h3><ul class="bars">${models.map(([m,n])=>html`<li key=${m}><${Logo} m=${m}/><span>${m}</span><small>${n}</small><i style=${{width:100*n/max+"%"}}></i></li>`)}</ul>`}
    <h3>Tempi</h3><dl class="pairs"><dt>Inizio</dt><dd>${when(s.start)}</dd><dt>Fine</dt><dd>${run?"in corso":when(s.end)}</dd><dt>Passi massimi</dt><dd>${s.max_steps}</dd></dl>
    ${again&&html`<${Retry} s=${s} conf=${conf} onClose=${()=>setAgain(false)} reload=${reload}/>`}`}
function Retry({s,conf,onClose,reload}){
  const [ex,setEx]=useState(s.exec),[st,setSt]=useState(s.max_steps);
  const send=async e=>{e.preventDefault();if(await act(()=>api("retry",{num:s.num,exec:ex,steps:+st}),r=>"Riprova: "+r.result)){onClose();reload()}};
  return html`<${Dialog} title=${"Riprova il compito "+s.num} onClose=${onClose}><form onSubmit=${send}><p>Riparte dalle stesse istruzioni. Per aggiungerne, scrivi una correzione sotto la conversazione.</p>
    <label class="form">Esecutore<${Select} value=${ex} options=${executors(conf,s.exec)} onChange=${setEx}/></label>
    <label class="form">Passi massimi<input class="field" type="number" min="5" max="80" required value=${st} onInput=${e=>setSt(e.target.value)}/></label>
    <footer><${Btn} onClick=${onClose}>Annulla<//><button class="btn btn--primary">Rimetti in coda</button></footer></form><//>`}
const Reports=({list})=>list.length?list.map(r=>html`<article class="doc" key=${r.path}><header><code>${r.path.split("/").pop()}</code><${Pill} kind=${r.discarded?"danger":r.exists?"success":""}>${r.discarded?"Scartato":r.exists?"Presente":"Mancante"}<//></header>${r.text&&html`<${Md} text=${r.text}/>`}</article>`):html`<${Empty} icon="file" title="Nessun report previsto"/>`;
const Review=({r})=>r.verdict?html`<article class="doc"><header><b>${r.verdict.replace(/^VERDETTO:\s*/,"")}</b></header>${r.text?html`<${Md} text=${r.text.split("\n").slice(1).join("\n")}/>`:html`<p class="muted">La revisione è passata al giudice.</p>`}</article>`:html`<${Empty} icon="checks" title="Nessuna revisione"/>`;
function Logs({n,running}){
  const p=usePoll(`job/${n}/logs`,running?5000:0),[q,setQ]=useState(""),[bad,setBad]=useState(false);
  const rows=useMemo(()=>[...(p.data?.events||[]).map(e=>{const r=e.tool?`${e.tool} ${e.args||""} → ${e.result||""}`:e.msg?(typeof e.msg.content==="string"?e.msg.content:JSON.stringify(e.msg.content)):e.nudge?"richiamo: "+e.nudge:JSON.stringify(e);return `${e.t?new Date(e.t*1000).toLocaleTimeString("it")+"  ":""}${r}`}),
    ...String(p.data?.out||"").split(/\r?\n/).filter(Boolean)].map(t=>({t,bad:ERR.test(t)})),[p.data]);
  const hit=rows.filter(r=>(!bad||r.bad)&&(!q||r.t.toLowerCase().includes(q.toLowerCase()))),text=()=>hit.map(r=>r.t).join("\n");
  const save=()=>{const a=document.createElement("a"),u=URL.createObjectURL(new Blob([text()],{type:"text/plain"}));a.href=u;a.download=`compito-${n}.log`;a.click();setTimeout(()=>URL.revokeObjectURL(u),1000)};
  const copy=()=>navigator.clipboard?navigator.clipboard.writeText(text()).then(()=>toast("Log copiato")):toast("Il browser permette la copia solo in HTTPS: usa Scarica",true);
  return html`<div class="tools"><input class="field" type="search" placeholder="Cerca nel log" aria-label="Cerca nel log" value=${q} onInput=${e=>setQ(e.target.value)}/><${Btn} icon="warning" label="Solo errori" aria-pressed=${bad?"true":"false"} onClick=${()=>setBad(!bad)}/><${Btn} icon="copy" label="Copia" onClick=${copy}/><${Btn} icon="download" label="Scarica" onClick=${save}/></div>
    <${Loaded} p=${p} n=${6} h=${18}>${()=>html`<div class="log" tabindex="0" aria-label="Log">${hit.slice(-2000).map((r,i)=>html`<div key=${i} class=${r.bad&&"bad"}>${r.t.slice(0,3000)}</div>`)}${!hit.length&&"Nessuna riga."}</div>${hit.length>2000&&html`<p class="muted">Ultime 2000 righe su ${hit.length}. Scarica per averle tutte.</p>`}`}<//>`}

function Detail({n,conf,every,jobs,devices}){
  const live=jobs.data?.jobs.find(j=>j.num===n),busy=live&&["in corso","in coda"].includes(live.state);
  const p=usePoll("job/"+n,busy?every:15000),[side,setSide]=useState(store.get("side","1")==="1"&&innerWidth>1180),[tab,setTab]=useState("info");
  const seen=useRef();useEffect(()=>{if(live&&seen.current&&seen.current!==live.state)p.reload();seen.current=live?.state},[live?.state]);
  const reload=()=>{p.reload();jobs.reload()},det=p.data,s=det?.summary,show=v=>{setSide(v);if(innerWidth>1180)store.set("side",v?"1":"0")};
  if(!det)return html`<section class="work"><header class="work__head"><a class="btn btn--icon btn--flat back" data-icon="back" href="#/compiti" aria-label="Torna all'elenco"></a></header>${p.loading?html`<div class="talk"><div class="talk__in"><${Skeleton} n=${5} h=${70}/></div></div>`:html`<${Empty} icon="search" title="Compito non disponibile">${p.error==="Errore 404"?"Il compito "+n+" non esiste più.":p.error}<//>`}</section>`;
  const v=VERDICT[s.kind],st=STATE[s.state];
  return html`<section class="work"><header class="work__head"><a class="btn btn--icon btn--flat back" data-icon="back" href="#/compiti" aria-label="Torna all'elenco"></a>
      <div><h2>${titleOf(s)}</h2><p><i class=${"dot dot--"+st[0]}></i>${st[1]}<span>Compito ${s.num}</span>${s.device&&devices.some(d=>d.id===s.device)&&html`<a class="pill" href=${"#/dispositivi/"+s.device}><${Icon} n="phone"/>${phoneName(devices.find(d=>d.id===s.device))}</a>`}${v&&html`<${Pill} kind=${v[0]==="bad"?"danger":"success"} icon=${v[2]}>${v[1]}<//>`}${s.reviewing&&html`<${Pill}>In revisione<//>`}
        ${s.wait&&html`<${Pill} kind="warning" icon="clock">${s.wait.model} libero alle ${clock(s.wait.until)}<//>`}${s.parked&&html`<${Pill} kind="danger">Fermato dopo troppi tentativi<//>`}${s.stale&&html`<${Pill} kind="danger">Senza attività da ${ago(s.end).replace(" fa","")}<//>`}</p></div>
      <${Btn} icon="panel" label=${side?"Nascondi i dettagli":"Mostra i dettagli"} aria-pressed=${side?"true":"false"} onClick=${()=>show(!side)}/></header>
    ${p.error&&html`<${Problem} text=${p.error} retry=${p.reload}/>`}
    <${Conversation} key=${n} det=${det} running=${s.state==="in corso"}/><${Composer} key=${"c"+n} num=${n} reload=${reload}/></section>
    ${side&&html`<div class="veil" onClick=${()=>show(false)}></div><aside class="side" aria-label="Dettagli del compito"><div class="side__top"><${Tabs} label="Dettagli" value=${tab} onChange=${setTab} tabs=${[["info","Dettagli"],["report","Report",det.reports.length],["review","Revisione"],["log","Log"]]}/><${Btn} class="side__x" kind="flat" icon="close" label="Chiudi" onClick=${()=>show(false)}/></div>
      <div class="side__body" role="tabpanel">${tab==="info"?html`<${Info} det=${det} conf=${conf.data} reload=${reload} devices=${devices}/>`:tab==="report"?html`<${Reports} list=${det.reports}/>`:tab==="review"?html`<${Review} r=${det.review}/>`:html`<${Logs} n=${n} running=${s.state==="in corso"}/>`}</div></aside>`}`}

export function Tasks({jobs,conf,arg,every,onNew,devices}){
  const n=+arg||0;
  return html`<div class=${cx("tasks",n&&"tasks--open")}><${List} jobs=${jobs} sel=${n} onNew=${onNew} devices=${devices}/>${n?html`<${Detail} key=${n} n=${n} conf=${conf} every=${every} jobs=${jobs} devices=${devices}/>`:html`<section class="work work--none"><${Empty} icon="chat" title="Scegli un compito">Qui trovi la conversazione con l'agente, i report e la revisione.<//></section>`}</div>`}

export function NewTask({conf,onClose,onDone,project,device,devices=[]}){
  const [f,setF]=useState({title:"",body:"",cat:"",prio:1,exec:"auto",project:project||"",device:device||devices.find(d=>d.present)?.id||""}),[ps,setPs]=useState([]),[busy,setBusy]=useState(false),up=k=>e=>{const v=e?.target?e.target.value:e;setF(o=>({...o,[k]:v}))};
  useEffect(()=>{if(!project)api("projects").then(d=>setPs(d.projects)).catch(()=>{})},[]);
  const send=async e=>{e.preventDefault();setBusy(true);const r=await act(()=>api("new",{title:f.title,body:(f.cat.trim()?"Categoria: "+f.cat.trim()+"\n\n":"")+f.body,prio:+f.prio,exec:f.exec,project:f.project,device:f.device}),r=>`Compito ${r.num} creato`);setBusy(false);if(r)onDone(r.num)};
  return html`<${Dialog} title="Nuovo compito" wide onClose=${onClose}><form onSubmit=${send}>
    <label class="form">Titolo<input class="field" required maxlength="160" autofocus value=${f.title} onInput=${up("title")}/></label>
    <label class="form">Istruzioni<textarea class="field" rows="9" required value=${f.body} onInput=${up("body")} placeholder="Cosa deve fare l'agente, con quali fonti e quale report deve scrivere"></textarea></label>
    <div class="two">${devices.length>0&&html`<label class="form">Telefono<${Select} value=${f.device} options=${[["","Nessuno"],...devices.map(d=>[d.id,phoneName(d)])]} onChange=${up("device")}/></label>`}${!project&&!device&&html`<label class="form">Progetto<${Select} value=${f.project} options=${[["","Nessuno"],...ps.map(p=>[p.name,p.name])]} onChange=${up("project")}/></label>`}
      <label class="form">Categoria (facoltativa)<input class="field" value=${f.cat} onInput=${up("cat")}/></label>
      <label class="form">Esecutore<${Select} value=${f.exec} options=${executors(conf)} onChange=${up("exec")}/></label><label class="form">Priorità<${Select} value=${f.prio} options=${PRIO} onChange=${up("prio")}/></label></div>
    <footer><${Btn} onClick=${onClose}>Annulla<//><button class="btn btn--primary" disabled=${busy}>Crea e metti in coda</button></footer></form><//>`}
