/* Shared by every page: API with PIN, polling, route, small components. */
import {h,html,render,useState,useEffect,useLayoutEffect,useRef,useMemo,useCallback} from "./vendor.js";
import {logoOf,markdown} from "./text.js";
export {h,html,render,useState,useEffect,useLayoutEffect,useRef,useMemo,useCallback};

export const store={get(k,d){try{return localStorage.getItem(k)??d}catch(e){return d}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};

/* --- API. The server refuses without the PIN: all the waiting requests share one question --- */
let pin=store.get("agentPin",""),asking=null;
export const gate={show:null};	// set by the PIN screen
function askPin(wrong){
  if(!asking)asking=new Promise(ok=>gate.show(wrong,p=>{pin=p;store.set("agentPin",p);asking=null;ok()}));
  return asking}
export async function api(path,body){
  for(;;){
    const sent=pin,opt={headers:{"X-Pin":encodeURIComponent(sent)===sent?sent:"","X-Page":"1"}};
    if(body!==undefined){opt.method="POST";opt.body=JSON.stringify(body);opt.headers["Content-Type"]="application/json"}
    let r;try{r=await fetch("/api/"+path,opt)}catch(e){throw new Error("Il server non risponde")}
    const d=await r.json().catch(()=>({error:"Risposta non valida dal server"}));
    if(r.status===403&&d.error==="pin"){if(sent===pin)await askPin(!!sent);continue}
    if(!r.ok||(d&&d.error&&body!==undefined))throw new Error(d.error||"Errore "+r.status);
    return d}}
/* a picture behind the PIN: <img> cannot send it, so it is fetched and shown from memory */
const pics=new Map();
export function usePicture(path){
  const [u,set]=useState(pics.get(path)||"");
  useEffect(()=>{if(!path)return set("");if(pics.has(path))return set(pics.get(path));let live=true;
    fetch("/api/"+path,{headers:{"X-Pin":pin}}).then(r=>r.ok?r.blob():null).then(b=>{if(b){pics.set(path,URL.createObjectURL(b));if(live)set(pics.get(path))}}).catch(()=>{});return()=>{live=false}},[path]);
  return u}
/* Reads a path again every `every` ms (after the answer, never overlapping); keeps the last good data on errors. */
export function usePoll(path,every){
  const [s,set]=useState({data:null,error:"",path:null}),again=useRef(()=>{});
  useEffect(()=>{
    if(!path)return;let live=true,t;
    const go=async()=>{clearTimeout(t);
      if(!document.hidden||!every){
        try{const data=await api(path);if(live)set({data,error:"",path})}
        catch(e){if(live)set(o=>({data:o.path===path?o.data:null,error:e.message,path}))}}
      if(live&&every)t=setTimeout(go,every)};
    const wake=()=>{if(!document.hidden)go()};
    again.current=go;go();if(every)document.addEventListener("visibilitychange",wake);
    return()=>{live=false;clearTimeout(t);document.removeEventListener("visibilitychange",wake)}},[path,every]);
  const fresh=s.path===path;	// never show the previous task while the new one loads
  return {data:fresh?s.data:null,error:fresh?s.error:"",loading:!!path&&(!fresh||(!s.data&&!s.error)),reload:()=>again.current()}}

/* --- route: #/page/argument --- */
export const go=(page,arg)=>{location.hash="#/"+page+(arg!==undefined&&arg!==""?"/"+encodeURIComponent(arg):"")};
export function useRoute(){
  const read=()=>{const [,p,a]=location.hash.split("/");let arg="";try{arg=decodeURIComponent(a||"")}catch(e){}return{page:p||"compiti",arg}};
  const [r,set]=useState(read);
  useEffect(()=>{const f=()=>set(read());addEventListener("hashchange",f);return()=>removeEventListener("hashchange",f)},[]);
  return r}

/* --- words and numbers --- */
export const num=n=>{n=+n||0;return n>=1e6?(n/1e6).toFixed(1).replace(".",",")+" M":n>=1e4?Math.round(n/1e3)+"k":n>=1e3?(n/1e3).toFixed(1).replace(".",",")+"k":String(n)};
export const ago=t=>{if(!t)return"";const d=Date.now()/1000-t;if(d<60)return"adesso";if(d<3600)return Math.floor(d/60)+" min fa";if(d<86400)return Math.floor(d/3600)+" h fa";if(d<604800)return Math.floor(d/86400)+" g fa";
  return new Date(t*1000).toLocaleDateString("it",{day:"numeric",month:"short",year:d>2e7?"numeric":undefined})};
export const clock=t=>t?new Date(t*1000).toLocaleTimeString("it",{hour:"2-digit",minute:"2-digit"}):"";
export const when=t=>t?new Date(t*1000).toLocaleString("it",{day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"}):"—";
export const lasted=(a,b)=>{if(!a||!b)return"—";const s=Math.round(b-a);return s<60?s+" s":s<3600?Math.round(s/60)+" min":Math.floor(s/3600)+" h "+Math.round(s%3600/60)+" min"};
export const titleOf=j=>j.title.replace(/^Compito\s*\d+\s*[—–-]\s*/i,"").replace(/^\d+\s*[-–—]\s*/,"")||j.name;

/* the cursor goes there when the field appears (after it is in the page) */
export function useFocus(when=true){const ref=useRef();useEffect(()=>{if(when)ref.current?.focus()},[when]);return ref}

/* --- components --- */
export const cx=(...a)=>a.filter(Boolean).join(" ");
export const Icon=({n,class:c,title})=>html`<i class=${cx("icon",c)} data-icon=${n} title=${title} aria-hidden=${title?undefined:"true"}></i>`;
export const Btn=({icon,label,kind,class:c,children,...p})=>html`<button type="button" class=${cx("btn",kind&&"btn--"+kind,!children&&"btn--icon",c)} data-icon=${icon} title=${label} aria-label=${!children?label:undefined} ...${p}>${children}</button>`;
export const Pill=({kind,icon,children,title})=>html`<span class=${cx("pill",kind&&"pill--"+kind)} title=${title}>${icon&&html`<${Icon} n=${icon}/>`}${children}</span>`;
export const Md=({text,class:c})=>html`<div class=${cx("md",c)} dangerouslySetInnerHTML=${{__html:markdown(text)}}></div>`;
export function Logo({m}){const d=logoOf(m);return html`<span class="logo" title=${m||"modello"} aria-hidden="true">${d?html`<svg viewBox="0 0 24 24"><path d=${d}/></svg>`:(String(m||"?").replace(/^.*[/:]/,"")[0]||"?").toUpperCase()}</span>`}
export const Empty=({icon,title,children})=>html`<div class="empty"><${Icon} n=${icon}/><h3>${title}</h3>${children&&html`<div>${children}</div>`}</div>`;
export const Skeleton=({n=4,h:height=52})=>html`<div class="skeletons" aria-busy="true" aria-label="Carico">${Array.from({length:n},(_,i)=>html`<span key=${i} style=${{height:height+"px"}}></span>`)}</div>`;
export const Problem=({text,retry})=>html`<div class="notice notice--bad" role="alert"><${Icon} n="warning"/><span>${text}</span>${retry&&html`<${Btn} onClick=${retry}>Riprova<//>`}</div>`;
/* what a poll is showing: skeleton, error or the page (with the error on top if there is older data) */
export function Loaded({p,n,h:height,children}){
  if(p.loading)return html`<${Skeleton} n=${n} h=${height}/>`;
  if(!p.data)return html`<${Problem} text=${p.error||"Dati non disponibili"} retry=${p.reload}/>`;
  return html`${p.error&&html`<${Problem} text=${p.error+": questi dati sono di prima"}/>`}${children(p.data)}`}
export function Tabs({tabs,value,onChange,label}){
  const key=e=>{const d={ArrowRight:1,ArrowLeft:-1}[e.key];if(!d)return;const i=tabs.findIndex(t=>t[0]===value),n=tabs[(i+d+tabs.length)%tabs.length];e.preventDefault();onChange(n[0]);
    const box=e.currentTarget;setTimeout(()=>box.querySelector("[aria-selected=true]")?.focus())};
  return html`<div class="tabs" role="tablist" aria-label=${label} onKeyDown=${key}>${tabs.map(([k,t,c])=>html`<button key=${k} type="button" role="tab" aria-selected=${k===value?"true":"false"} tabindex=${k===value?0:-1} onClick=${()=>onChange(k)}>${t}${c!==undefined&&html`<small>${c}</small>`}</button>`)}</div>`}
export const Select=({value,options,onChange,...p})=>html`<select class="field" value=${value} onChange=${e=>onChange(e.target.value)} ...${p}>${options.map(([v,t,off])=>html`<option key=${v} value=${v} selected=${String(v)===String(value)} disabled=${!!off}>${t}</option>`)}</select>`;
export function Dialog({title,onClose,children,wide,class:c}){
  const ref=useRef();
  useLayoutEffect(()=>{const d=ref.current;d.showModal();return()=>d.close()},[]);
  return html`<dialog ref=${ref} class=${cx("dialog",wide&&"dialog--wide",c)} aria-label=${title} onCancel=${e=>{e.preventDefault();onClose()}} onMouseDown=${e=>{if(e.target===ref.current)onClose()}}>
    <div class="dialog__in"><header><h2>${title}</h2><${Btn} icon="close" label="Chiudi" kind="flat" onClick=${onClose}/></header>${children}</div></dialog>`}

/* toasts and the "are you sure" question: callable from anywhere, drawn by <Overlays> */
const bus={toast:()=>{},ask:()=>Promise.resolve(false)};
export const toast=(text,bad)=>bus.toast(text,bad);
export const confirmIt=q=>bus.ask(q);
/* runs an action and tells how it went */
export async function act(fn,ok){try{const r=await fn();const t=typeof ok==="function"?ok(r):ok;if(t)toast(t);return r}catch(e){toast(e.message,true);return null}}
export function Overlays(){
  const [ts,setTs]=useState([]),[q,setQ]=useState(null);
  bus.toast=(text,bad)=>{const id=Math.random();setTs(t=>[...t.slice(-2),{id,text,bad}]);setTimeout(()=>setTs(t=>t.filter(x=>x.id!==id)),bad?7000:3500)};
  bus.ask=q=>new Promise(ok=>setQ({...q,ok}));
  const end=v=>{q.ok(v);setQ(null)};
  return html`<div class="toasts" role="status" aria-live="polite">${ts.map(t=>html`<div key=${t.id} class=${cx("toast",t.bad&&"toast--bad")}><${Icon} n=${t.bad?"warning":"check"}/>${t.text}</div>`)}</div>
    ${q&&html`<${Dialog} title=${q.title} onClose=${()=>end(false)}><p>${q.text}</p><footer><${Btn} onClick=${()=>end(false)}>Annulla<//><${Btn} kind=${q.danger?"danger":"primary"} autofocus onClick=${()=>end(true)}>${q.yes}<//></footer><//>`}`}

/* --- who can run a task --- */
export function executors(conf,cur){
  const o=[["auto","Automatico (modelli API)"]],s=conf?.settings||{};
  Object.entries(conf?.cli||{}).forEach(([k,v])=>{if(v.enabled&&v.path)o.push(["cli:"+k,v.label+" (abbonamento)"])});
  (s.remote_hosts||[]).forEach(x=>Object.entries(conf?.cli||{}).forEach(([k,v])=>o.push([`cli:${k}@${x}`,`${v.label} su ${x}`])));
  (conf?.models||[]).forEach(m=>o.push([m,m]));
  if(cur&&!o.some(x=>x[0]===cur))o.push([cur,cur]);
  return o}
const LEVELS={"":"Predefinito",low:"Basso",medium:"Medio",high:"Alto",xhigh:"Molto alto",max:"Massimo"};
export const efforts=m=>Object.entries(LEVELS).filter(([v])=>!v||m==="cli:claude"||["low","medium","high"].includes(v)&&(m==="cli:codex"||!m.startsWith("cli:")&&m!=="auto"&&/gpt|o1|o3|o4|reasoning/i.test(m)));
export const PRIO=[[2,"Alta"],[1,"Normale"],[0,"Bassa"]];
