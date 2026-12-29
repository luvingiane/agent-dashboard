/* The owner's chat with Claude, running on the server: it sees tasks and phones and gives work to the agents. */
import {Pending} from "./devices.js";
import {html,useState,useRef,useEffect,useLayoutEffect,usePoll,api,act,go,store,ago,clock,cx,Icon,Btn,Pill,Md,Logo,Empty,Loaded,Problem,Select} from "./core.js";

const IDEAS=["Come stanno andando i compiti?","Quali telefoni sono collegati e cosa sappiamo di loro?","Genera i compiti per il telefono collegato","Riassumi gli ultimi report e dimmi cosa conviene fare"];
const TOOL={list_tasks:["tasks","Guarda i compiti"],read_task:["read","Legge il compito"],create_task:["add","Crea un compito"],correct_task:["edit","Corregge il compito"],retry_task:["refresh","Rilancia il compito"],
  list_phones:["phone","Guarda i telefoni"],read_phone:["phone","Legge il telefono"],refresh_phone:["refresh","Rilegge il telefono"],generate_tasks:["think","Genera compiti"],run_on_phone:["warning","Chiede di modificare il telefono"],Read:["read","Legge"],Grep:["search","Cerca"],Glob:["search","Cerca file"],Skill:["star","Usa la skill"],WebSearch:["network","Cerca sul web"]};
function Step({s}){
  const k=s.tool.replace(/^mcp__[^_]+(?:-[^_]+)*__/,""),[icon,verb]=TOOL[k]||["extension",k];let a={};try{a=JSON.parse(s.args)}catch(e){}
  const what=a.title||a.query||a.num||a.phone||a.file_path||a.pattern||a.command||a.skill||"";
  return html`${s.before&&html`<${Md} text=${s.before} class="step__say"/>`}<div class="line"><${Icon} n=${icon}/><b>${verb}</b><span class="line__w">${String(what)}</span></div>`}
const Answer=({m,live})=>html`<article class=${cx("msg",live&&"msg--live")}><header><${Logo} m="claude"/><b>Claude</b><span>${live?(m.text?"sta scrivendo":"sta lavorando"):clock(m.t)}</span></header>
  ${(m.steps||[]).map((s,i)=>html`<${Step} key=${i} s=${s}/>`)}${m.text&&html`<${Md} text=${m.text}/>`}${m.error&&html`<${Problem} text=${m.error}/>`}</article>`;

function SignIn({s,reload}){
  const [code,setCode]=useState(""),[busy,setBusy]=useState(false),l=s.login;
  const start=()=>act(()=>api("assistant/login",{})).then(()=>setTimeout(reload,1500));
  const send=async e=>{e.preventDefault();setBusy(true);const r=await act(()=>api("assistant/code",{code:code.trim()}),"Accesso fatto");setBusy(false);setCode("");if(r)reload()};
  return html`<div class="card signin"><h2>Accedi a Claude</h2>${!s.installed?html`<p>Claude non è installato in questo contenitore: va ricostruita l'immagine.</p>`:html`<p>Serve una volta sola. Claude resta su questo server e usa il tuo abbonamento.</p>
    ${!l?html`<p><${Btn} kind="primary" onClick=${start}>Inizia<//></p>`:html`<ol><li>${l.url?html`<a class="btn btn--primary" href=${l.url} target="_blank" rel="noopener">Apri la pagina di accesso</a>`:html`<span class="spin"></span> Preparo il collegamento…`}</li>
      <li>Conferma con il tuo account e copia il codice che ti mostra.</li><li>Incollalo qui.<form onSubmit=${send}><input class="field" type="password" autocomplete="off" aria-label="Codice di accesso" value=${code} onInput=${e=>setCode(e.target.value)}/><button class="btn btn--primary" disabled=${busy||!code.trim()||!l.url}>${busy?"Verifico…":"Conferma"}</button></form></li></ol>
      <${Btn} kind="flat" onClick=${()=>act(()=>api("assistant/cancel",{})).then(reload)}>Annulla<//>`}`}</div>`}

function Chat({id,reload}){
  const [fast,setFast]=useState(false),p=usePoll(id?"assistant/"+id:null,fast?900:6000),box=useRef(),stick=useRef(true),area=useRef();
  const [v,setV]=useState(store.get("ask",""),),[model,setModel]=useState(store.get("askModel","")),[busy,setBusy]=useState(false);
  const live=p.data?.live,ms=p.data?.messages||[];
  useEffect(()=>{setFast(!!live);if(!live)reload()},[!!live]);
  useLayoutEffect(()=>{const b=box.current;if(b&&stick.current)b.scrollTop=b.scrollHeight},[p.data]);
  useLayoutEffect(()=>{const a=area.current;a.style.height="auto";a.style.height=Math.min(220,a.scrollHeight+2)+"px"},[v]);
  const type=x=>{setV(x);store.set("ask",x)};
  const send=async t=>{if(!t.trim()||busy||live)return;setBusy(true);stick.current=true;const r=await act(()=>api("assistant/send",{chat:id,text:t,model}));setBusy(false);if(!r)return;type("");setFast(true);if(id)p.reload();else go("assistente",r.chat);reload()};
  return html`<div class="talk" ref=${box} tabindex="0" aria-label="Conversazione con Claude" onScroll=${()=>{const b=box.current;stick.current=b.scrollHeight-b.scrollTop-b.clientHeight<90}}><div class="talk__in">
      ${!ms.length&&!p.loading&&html`<${Empty} icon="chat" title="Chiedi qualcosa a Claude">Vede i compiti e i telefoni, e può mandare il lavoro agli agenti.<div class="ideas">${IDEAS.map(t=>html`<${Btn} key=${t} onClick=${()=>send(t)}>${t}<//>`)}</div><//>`}
      ${p.error&&html`<${Problem} text=${p.error} retry=${p.reload}/>`}
      ${ms.map((m,i)=>m.role==="user"?html`<article key=${i} class="msg msg--me"><header><b>Tu</b><span>${clock(m.t)}</span></header><${Md} text=${m.text}/></article>`:html`<${Answer} key=${i} m=${m}/>`)}
      ${live&&html`<${Answer} m=${live} live/>`}</div></div>
    <form class="composer" onSubmit=${e=>{e.preventDefault();send(v)}}><textarea ref=${area} class="field" rows="1" placeholder="Scrivi a Claude" aria-label="Messaggio per Claude" value=${v} onInput=${e=>type(e.target.value)}
        onKeyDown=${e=>{if(e.key==="Enter"&&!e.shiftKey&&innerWidth>768){e.preventDefault();send(v)}}}></textarea>
      <${Select} aria-label="Modello" value=${model} options=${[["","Automatico"],["opus","Opus"],["sonnet","Sonnet"],["haiku","Haiku"]]} onChange=${x=>{setModel(x);store.set("askModel",x)}}/>
      ${live?html`<${Btn} kind="danger" icon="stop" label="Ferma" onClick=${()=>act(()=>api("assistant/stop",{chat:id}),"Fermato").then(p.reload)}/>`:html`<button class="btn btn--primary btn--icon" data-icon="send" aria-label="Invia" title="Invia" disabled=${!v.trim()||busy}></button>`}</form>`}

export function Assistant({arg,devs}){
  const s=usePoll("assistant",5000),chats=s.data?.chats||[];
  return html`<${Loaded} p=${s} n=${3} h=${80}>${d=>!d.logged?html`<div class="wrap"><${SignIn} s=${d} reload=${s.reload}/></div>`:html`<div class="help">
    <aside class="help__list" aria-label="Chat"><header class="list__head"><h1>Assistente</h1><${Btn} icon="add" kind="primary" onClick=${()=>go("assistente")}>Nuova<//></header>
      <ul>${chats.map(c=>html`<li key=${c.id}><a href=${"#/assistente/"+c.id} aria-current=${c.id===arg?"true":undefined}><b>${c.title}</b><small>${c.busy?"sta rispondendo":ago(c.t)}</small></a></li>`)}</ul></aside>
    <section class="help__chat"><div class="help__pick"><${Select} aria-label="Chat" value=${arg} options=${[["","Nuova chat"],...chats.map(c=>[c.id,c.title])]} onChange=${v=>go("assistente",v)}/><${Btn} icon="add" label="Nuova chat" onClick=${()=>go("assistente")}/></div>
      <${Pending} devices=${devs.data?.devices||[]} reload=${devs.reload}/>
      <${Chat} key=${arg||"new"} id=${arg} reload=${s.reload}/></section></div>`}<//>`}
