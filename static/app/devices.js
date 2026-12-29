/* Devices on the USB bench: state, card, readings. Nothing here writes to a phone. */
import {html,useState,useEffect,useRef,useFocus,usePoll,api,act,go,ago,clock,when,num,cx,Icon,Btn,Pill,Empty,Loaded,Problem,Dialog} from "./core.js";

const MODES=[["adb","Android"],["recovery","Recovery"],["fastboot","Fastboot"],["download","Download"],["gadget","Linux"],["crash","Crash"],["edl","EDL"]];
const BAD=["crash","edl","bootrom"],kind=d=>!d.present?"off":BAD.includes(d.state)?"bad":d.readable?"ok":"warn";
/* in fastboot or after a crash the USB name says nothing about the phone */
export const nameOf=d=>d.name||d.facts?.Modello||(!d.product||/^(android|qusb|qhsusb)/i.test(d.product)?"Telefono "+(d.serial||"sulla presa "+d.port):d.product);

function Card({d,on}){return html`<li><a class="dev" href=${"#/dispositivi/"+encodeURIComponent(d.id)} aria-current=${on?"true":undefined}><span class=${"dev__pic dev__pic--"+kind(d)}><${Icon} n="phone"/></span>
  <span class="dev__t"><b>${nameOf(d)}</b><small>${d.present?d.label:"Scollegato "+ago(d.since)}</small></span>${d.busy&&html`<span class="spin" aria-label="Lettura in corso"></span>`}</a></li>`}

function Name({d,reload}){
  const [edit,setEdit]=useState(false),[v,setV]=useState(""),field=useFocus(edit);
  const save=async e=>{e.preventDefault();if(await act(()=>api("device/name",{id:d.id,name:v}),"Nome salvato")){setEdit(false);reload()}};
  return edit?html`<form class="rename" onSubmit=${save}><input class="field" maxlength="40" aria-label="Nome del dispositivo" ref=${field} value=${v} onInput=${e=>setV(e.target.value)} onKeyDown=${e=>e.key==="Escape"&&setEdit(false)}/><button class="btn btn--primary">Salva</button></form>`
    :html`<h2>${nameOf(d)}<${Btn} kind="flat" icon="edit" label="Cambia nome" onClick=${()=>{setV(d.name);setEdit(true)}}/></h2>`}

function Reading({id,run,file,onClose}){
  const p=usePoll(`device/${id}/${run}/${file.name}`),[q,setQ]=useState("");
  const rows=(p.data?.text||"").split("\n"),hit=q?rows.filter(r=>r.toLowerCase().includes(q.toLowerCase())):rows;
  return html`<${Dialog} title=${file.label} wide onClose=${onClose}><div class="tools"><input class="field" type="search" placeholder="Filtra le righe" aria-label="Filtra le righe" value=${q} onInput=${e=>setQ(e.target.value)}/><small class="muted">${hit.length} righe</small></div>
    <${Loaded} p=${p} n=${5} h=${18}>${()=>html`<pre class="log log--tall" tabindex="0">${hit.join("\n")||"Nessuna riga."}</pre>`}<//><//>`}

function Detail({id,list}){
  const p=usePoll("device/"+encodeURIComponent(id),2500),[open,setOpen]=useState(null);
  return html`<section class="device"><${Loaded} p=${p} n=${4} h=${90}>${({device:d,runs,history})=>{
    const facts=Object.entries(d.facts||{}),read=()=>act(()=>api("device/recon",{id:d.id}),"Lettura avviata").then(p.reload),k=kind(d);
    const mode=["non-autorizzato","adb-offline","senza-adb"].includes(d.state)?"adb":d.state;
    return html`<header class="device__head"><span class=${"dev__pic dev__pic--big dev__pic--"+k}><${Icon} n="phone"/></span><div><${Name} d=${d} reload=${()=>{p.reload();list.reload()}}/>
        <p><i class=${"dot dot--"+({ok:"done",bad:"stop",warn:"wait",off:"off"}[k])}></i>${d.present?d.label:"Scollegato"}<span>${d.present?"da "+(ago(d.since).replace(" fa","")||"poco").replace("adesso","pochi secondi"):ago(d.since)}</span>${d.inferred&&html`<${Pill} kind="warning" title="In questo stato il telefono non dice chi è: lo deduco dalla presa e dal momento del distacco">Identità dedotta<//>`}</p></div>
        <${Btn} kind="primary" icon="search" disabled=${!d.readable||!!d.busy} onClick=${read}>${d.busy?"Lettura in corso":"Leggi informazioni"}<//></header>
      <ol class="modes" aria-label="Stato del telefono">${MODES.map(([m,t])=>html`<li key=${m} class=${cx(m===mode&&d.present&&"on",BAD.includes(m)&&"alarm")} aria-current=${m===mode&&d.present?"step":undefined}><i></i>${t}</li>`)}</ol>
      ${d.busy&&html`<div class="progress" role="status"><span><b>${d.busy.label}</b>${d.busy.of>0&&html`<small>${d.busy.n} di ${d.busy.of}</small>`}</span><i style=${{width:d.busy.of?100*d.busy.n/d.busy.of+"%":"4%"}}></i></div>`}
      ${d.present&&(!d.readable||d.state==="senza-adb"||d.state==="bootrom")&&html`<${Problem} text=${d.hint}/>`}${d.state==="crash"&&html`<${Problem} text="Il telefono è andato in crash. Per farlo ripartire tieni premuto il tasto di accensione."/>`}
      <div class="device__cols"><div><h3>Scheda</h3>${facts.length?html`<dl class="sheet">${facts.map(([a,b])=>html`<div key=${a}><dt>${a}</dt><dd>${b}</dd></div>`)}</dl>`:html`<div class="group group--empty"><p>${d.readable?"Premi «Leggi informazioni» per compilare la scheda. È una sola lettura.":"La scheda si compila quando il telefono è collegato."}</p></div>`}
        <h3>Collegamento</h3><dl class="sheet">${[["Presa",d.port],["USB",d.usb],["Velocità",d.speed&&d.speed+" Mbit/s"],["Numero di serie",d.serial],["Seriale di sistema",(d.tty||[]).join(", ")],["Rete USB",(d.net||[]).join(", ")]].filter(x=>x[1]).map(([a,b])=>html`<div key=${a}><dt>${a}</dt><dd class="mono">${b}</dd></div>`)}</dl></div>
      <div><h3>Letture</h3>${runs.length?runs.map((r,i)=>html`<details class="group run" key=${r.run} open=${i===0}><summary><${Icon} n="chevron"/><b>${when(r.t)}</b><small>${r.complete?r.files.length+" file":"interrotta"}</small></summary><ul>${r.files.map(f=>html`<li key=${f.name}><button type="button" onClick=${()=>setOpen({run:r.run,file:f})}><${Icon} n=${f.ok?"file":"warning"} class=${!f.ok&&"warn"}/><span>${f.label}</span><small>${f.ok?num(f.size)+" byte":"non disponibile"}</small></button></li>`)}</ul></details>`):html`<div class="group group--empty"><p>Ancora nessuna lettura.</p></div>`}
        <h3>Cronologia</h3>${history.length?html`<ol class="time">${history.slice(0,14).map((h,i)=>html`<li key=${h.t+h.state} class=${cx(BAD.includes(h.state)&&"alarm",i===0&&"on")}><i></i><b>${h.label}</b><time>${when(h.t)}</time></li>`)}</ol>`:html`<p class="muted">Vuota.</p>`}</div></div>
      ${open&&html`<${Reading} id=${d.id} run=${open.run} file=${open.file} onClose=${()=>setOpen(null)}/>`}`}}<//></section>`}

export function Devices({list,arg}){
  const ds=list.data?.devices||[],id=ds.some(d=>d.id===arg)?arg:"",first=ds[0]?.id;
  const wide=innerWidth>768,shown=id||(wide?first:"");
  return html`<div class=${cx("devices",id&&"devices--open")}><header class="top"><a class="btn btn--icon btn--flat back" data-icon="back" href="#/dispositivi" aria-label="Torna ai dispositivi"></a><h1>Dispositivi</h1><${Pill} icon="lock" title="Da questa pagina nessun comando scrive sui telefoni">Sola lettura<//></header>
    <${Loaded} p=${list} n=${2} h=${72}>${d=>d.error?html`<${Problem} text=${d.error} retry=${list.reload}/>`:!ds.length?html`<${Empty} icon="usb" title="Nessun telefono collegato">Collegane uno alle prese USB del server: compare qui da solo.<//>`
      :html`<div class="bench"><ul class="bench__list">${ds.map(x=>html`<${Card} key=${x.id} d=${x} on=${x.id===shown}/>`)}</ul>${shown&&html`<${Detail} key=${shown} id=${shown} list=${list}/>`}</div>`}<//></div>`}
