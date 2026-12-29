/* The shell: navigation, status, PIN screen, search (Ctrl+K). */
import {html,render,useState,useEffect,useRef,useMemo,usePoll,useRoute,useFocus,go,gate,store,num,cx,titleOf,Icon,Btn,Overlays,Dialog,Empty} from "./core.js";
import {Tasks,NewTask} from "./tasks.js";
import {Devices,nameOf} from "./devices.js";
import {Projects} from "./projects.js";
import {Assistant} from "./assistant.js";
import {Models} from "./models.js";
import {Settings} from "./settings.js";

const PAGES=[["assistente","Assistente","chat"],["compiti","Compiti","tasks"],["dispositivi","Telefoni","phone"],["progetti","Progetti","folder"],["modelli","Modelli","chart"],["impostazioni","Impostazioni","settings"]];

function PinScreen(){
  const [q,setQ]=useState(null),[v,setV]=useState(""),field=useFocus(q);
  gate.show=(wrong,ok)=>{setV("");setQ({wrong,ok})};
  if(!q)return null;
  const send=e=>{e.preventDefault();if(v.trim()){q.ok(v.trim());setQ(null)}};
  return html`<div class="gate"><form class="card gate__card" onSubmit=${send}>
    <${Icon} n="lock"/><h1>Agent Dashboard</h1><p>${q.wrong?"Il PIN non è corretto. Riprova.":"Inserisci il PIN per entrare."}</p>
    <input class="field" type="password" autocomplete="current-password" aria-label="PIN" aria-invalid=${q.wrong?"true":undefined} ref=${field} value=${v} onInput=${e=>setV(e.target.value)}/>
    <button class="btn btn--primary" disabled=${!v.trim()}>Entra</button><small>Questo browser lo ricorda.</small></form></div>`}

function Search({jobs,devices,onClose}){
  const [q,setQ]=useState(""),[at,setAt]=useState(0),list=useRef();
  const hits=useMemo(()=>{
    const w=q.toLowerCase().split(/\s+/).filter(Boolean),ok=t=>w.every(x=>t.toLowerCase().includes(x));
    return [...PAGES.filter(p=>ok(p[1])).map(p=>({k:p[0],icon:p[2],t:p[1],s:"Pagina",f:()=>go(p[0])})),
      ...devices.filter(d=>ok(nameOf(d)+" "+d.label)).map(d=>({k:d.id,icon:"phone",t:nameOf(d),s:d.label,f:()=>go("dispositivi",d.id)})),
      ...(w.length?jobs.filter(j=>ok(j.num+" "+j.title)).slice(-60).reverse():[]).map(j=>({k:"t"+j.num,icon:"tasks",t:titleOf(j),s:`Compito ${j.num} · ${j.state}`,f:()=>go("compiti",j.num)}))]},[q,jobs,devices]);
  const pick=x=>{if(x){x.f();onClose()}};
  const key=e=>{const d={ArrowDown:1,ArrowUp:-1}[e.key];
    if(d&&hits.length){e.preventDefault();const n=(at+d+hits.length)%hits.length;setAt(n);list.current?.children[n]?.scrollIntoView({block:"nearest"})}
    else if(e.key==="Enter"){e.preventDefault();pick(hits[at])}};
  return html`<${Dialog} title="Cerca" onClose=${onClose} class="search">
    <input class="field" type="search" placeholder="Compito, dispositivo o pagina" aria-label="Cerca" role="combobox" aria-expanded="true" aria-controls="hits" aria-activedescendant=${hits[at]&&"hit"+at} autofocus value=${q} onKeyDown=${key} onInput=${e=>{setQ(e.target.value);setAt(0)}}/>
    <ul id="hits" role="listbox" ref=${list}>${hits.map((x,i)=>html`<li key=${x.k} id=${"hit"+i} role="option" aria-selected=${i===at?"true":"false"} onMouseMove=${()=>i!==at&&setAt(i)} onClick=${()=>pick(x)}><${Icon} n=${x.icon}/><span>${x.t}</span><small>${x.s}</small></li>`)}</ul>
    ${!hits.length&&html`<p class="muted">Nessun risultato.</p>`}<//>`}

function App(){
  const {page,arg}=useRoute(),[find,setFind]=useState(false),[fresh,setFresh]=useState(false);
  const conf=usePoll("settings"),every=(conf.data?.settings.refresh_s||3)*1000;
  const jobs=usePoll("jobs",every),devs=usePoll("devices",3000);
  const s=conf.data?.settings,list=jobs.data?.jobs||[],devices=devs.data?.devices||[];
  useEffect(()=>{	// the server keeps light/dark; this browser may have its own choice
    if(s&&!store.get("scheme",""))document.documentElement.dataset.colorScheme=s.theme==="light"?"light":"dark"},[s?.theme]);
  useEffect(()=>{document.title=(PAGES.find(p=>p[0]===page)?.[1]||"Dashboard")+" · "+(s?.title||"Agent Dashboard")},[page,s?.title]);
  useEffect(()=>{const f=e=>{if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==="k"){e.preventDefault();setFind(true)}};addEventListener("keydown",f);return()=>removeEventListener("keydown",f)},[]);
  const on=devices.filter(d=>d.present).length,d=jobs.data;
  const badge={compiti:d&&(d.running+d.queued)||0,dispositivi:on};
  const view={assistente:()=>html`<${Assistant} arg=${arg} devs=${devs}/>`,
    compiti:()=>html`<${Tasks} jobs=${jobs} conf=${conf} arg=${arg} devices=${devices} every=${every} onNew=${()=>setFresh(true)}/>`,
    dispositivi:()=>html`<${Devices} list=${devs} arg=${arg} jobs=${jobs} conf=${conf}/>`,progetti:()=>html`<${Projects} arg=${arg} conf=${conf} jobs=${jobs}/>`,
    modelli:()=>html`<${Models}/>`,impostazioni:()=>html`<${Settings} conf=${conf}/>`}[page];
  return html`<div class="shell">
    <a class="skip" href="#main" onClick=${e=>{e.preventDefault();document.getElementById("main").focus()}}>Vai al contenuto</a>
    <nav class="nav" aria-label="Sezioni">
      <div class="nav__brand"><${Icon} n="terminal"/><span>${s?.title||"Agent Dashboard"}</span></div>
      ${PAGES.map(([k,t,i])=>html`<a key=${k} href=${"#/"+k} aria-current=${page===k?"page":undefined} title=${t}><${Icon} n=${i}/><span>${t}</span>${badge[k]?html`<b aria-label=${badge[k]+(k==="compiti"?" attivi":" collegati")}>${badge[k]}</b>`:""}</a>`)}
      <div class="nav__foot">
        <button type="button" class="nav__find" onClick=${()=>setFind(true)}><${Icon} n="search"/><span>Cerca</span><kbd>Ctrl K</kbd></button>
        ${jobs.error?html`<div class="status status--bad" title=${jobs.error}><i></i><span>Server non raggiungibile</span></div>`
          :d&&html`<div class=${cx("status",!d.queue&&"status--warn")} title=${d.queue?"La coda è attiva":"La coda è ferma: i nuovi compiti la riavviano"}><i></i><span>${d.queue?"Coda attiva":"Coda ferma"}</span><small>${num(d.tpm)} token/min</small></div>`}
      </div>
    </nav>
    <main id="main" tabindex="-1" class=${"page page--"+page}>${view?view():html`<${Empty} icon="search" title="Pagina inesistente"><a href="#/compiti">Vai ai compiti</a><//>`}</main>
    ${find&&html`<${Search} jobs=${list} devices=${devices} onClose=${()=>setFind(false)}/>`}
    ${fresh&&html`<${NewTask} conf=${conf.data} devices=${devices} onClose=${()=>setFresh(false)} onDone=${n=>{setFresh(false);jobs.reload();go("compiti",n)}}/>`}
    <${PinScreen}/><${Overlays}/></div>`}
render(html`<${App}/>`,document.getElementById("app"));
