/* Phones on the USB bench: who they are, everything that can be read, their tasks. Nothing here writes to a phone. */
import {html,useState,useEffect,useMemo,useFocus,usePoll,usePicture,api,act,toast,confirmIt,go,ago,when,num,titleOf,cx,Icon,Btn,Pill,Empty,Loaded,Problem,Dialog,Tabs,Select} from "./core.js";
import {BRANDS} from "./brands.js";
import {NewTask,phoneName} from "./tasks.js";

const MODES=[["adb","Android"],["recovery","Recovery"],["fastboot","Fastboot"],["download","Download"],["gadget","Linux"],["crash","Crash"],["edl","EDL"]];
const BAD=["crash","edl","bootrom"],kind=d=>!d.present?"off":BAD.includes(d.state)?"bad":d.readable?"ok":"warn";
export const nameOf=phoneName;
const GOAL="Far funzionare tutto l'hardware con un kernel Linux recente (mainline), un componente alla volta.";

function Brand({d}){const k=Object.keys(BRANDS).find(b=>((d.brand||"")+" "+(d.media?.title||"")).toLowerCase().includes(b));
  return k?html`<svg class="brand" viewBox="0 0 24 24" role="img" aria-label=${k}><path d=${BRANDS[k]}/></svg>`:null}
/* a phone drawn from what we know of it: its proportions, a Home key where there was one, the maker's logo */
function Drawing({d}){
  const res=/(\d{3,4})\s*x\s*(\d{3,4})/.exec(d.facts?.Schermo?.["Risoluzione"]||d.facts?.Schermo?.["Pannello"]||""),dim=res?[+res[1],+res[2]].sort((a,b)=>a-b):[9,16];
  const ratio=Math.min(2.3,Math.max(1.4,dim[1]/dim[0])),old=ratio<1.9,w=52,sw=old?44:48,sh=sw*ratio,top=old?11:3,bot=old?13:3,h=sh+top+bot,x=(w-sw)/2,b=Object.keys(BRANDS).find(k=>((d.brand||"")+" "+(d.media?.title||"")+" "+(d.name||"")+" "+(d.maker==="Google"?"":d.maker||"")).toLowerCase().includes(k)),home=old&&(b==="samsung"||b==="oneplus");
  return html`<svg class="phone" viewBox=${`-1 -1 ${w+2} ${h+2}`} role="img" aria-label=${"Disegno di "+(d.media?.title||"un telefono")}><rect class="phone__body" width=${w} height=${h} rx=${old?7:9}/><rect class="phone__screen" x=${x} y=${top} width=${sw} height=${sh} rx=${old?1.5:6.5}/>
    ${b&&html`<svg x=${w/2-10} y=${top+sh/2-10} width="20" height="20" viewBox="0 0 24 24"><path class="phone__logo" d=${BRANDS[b]}/></svg>`}
    ${old?html`<rect class="phone__part" x=${w/2-5} y="5" width="10" height="1.6" rx=".8"/>${home&&html`<rect class="phone__key" x=${w/2-6} y=${top+sh+3.6} width="12" height="5.4" rx="2.4"/>`}`:html`<circle class="phone__part" cx=${w/2} cy="7" r="1.5"/>`}</svg>`}
function Pic({d,big}){const u=usePicture(d.media?.photo?"device-photo/"+d.media.photo:"");
  return html`<span class=${cx("dev__pic","dev__pic--"+kind(d),big&&"dev__pic--big",u&&"dev__pic--photo")}>${u?html`<img src=${u} alt=${"Foto di "+nameOf(d)}/>`:html`<${Drawing} d=${d}/>`}</span>`}
/* the photo is made small here, before it leaves the browser */
async function upload(d,file){
  const img=await createImageBitmap(file),k=Math.min(1,700/Math.max(img.width,img.height)),c=document.createElement("canvas");c.width=Math.round(img.width*k);c.height=Math.round(img.height*k);
  const g=c.getContext("2d");g.fillStyle="#fff";g.fillRect(0,0,c.width,c.height);g.drawImage(img,0,0,c.width,c.height);await api("device/photo",{id:d.id,data:c.toDataURL("image/jpeg",.8).split(",")[1]})}
function PhotoButton({d,reload}){
  return html`<span class="photo"><label class="btn btn--flat" data-icon="camera">${d.media?.photo?"Cambia foto":"Metti una tua foto"}<input type="file" accept="image/*" onChange=${e=>{const f=e.target.files[0];if(f)act(()=>upload(d,f),"Foto salvata").then(reload);e.target.value=""}}/></label>${d.media?.photo&&html`<${Btn} kind="flat" onClick=${()=>act(()=>api("device/photo",{id:d.id,data:""}),"Torna il disegno").then(reload)}>Usa il disegno<//>`}</span>`}

function Card({d,on}){return html`<li><a class="dev" href=${"#/dispositivi/"+encodeURIComponent(d.id)} aria-current=${on?"true":undefined}><${Pic} d=${d}/>
  <span class="dev__t"><b>${nameOf(d)}</b><small>${d.present?d.label:"Scollegato "+ago(d.since)}</small></span>${d.busy&&html`<span class="spin" aria-label="Lettura in corso"></span>`}</a></li>`}

function Name({d,reload}){
  const [edit,setEdit]=useState(false),[v,setV]=useState(""),field=useFocus(edit);
  const save=async e=>{e.preventDefault();if(await act(()=>api("device/name",{id:d.id,name:v}),"Nome salvato")){setEdit(false);reload()}};
  return edit?html`<form class="rename" onSubmit=${save}><input class="field" maxlength="40" aria-label="Nome del telefono" ref=${field} value=${v} onInput=${e=>setV(e.target.value)} onKeyDown=${e=>e.key==="Escape"&&setEdit(false)}/><button class="btn btn--primary">Salva</button></form>`
    :html`<h2>${nameOf(d)}<${Btn} kind="flat" icon="edit" label="Cambia nome" onClick=${()=>{setV(d.name);setEdit(true)}}/></h2>`}

function Reading({id,run,file,onClose}){
  const p=usePoll(`device/${id}/${run}/${file.name}`),[q,setQ]=useState("");
  const rows=(p.data?.text||"").split("\n"),hit=q?rows.filter(r=>r.toLowerCase().includes(q.toLowerCase())):rows;
  return html`<${Dialog} title=${file.label} wide onClose=${onClose}><div class="tools"><input class="field" type="search" placeholder="Filtra le righe" aria-label="Filtra le righe" value=${q} onInput=${e=>setQ(e.target.value)}/><small class="muted">${hit.length} righe</small></div>
    <${Loaded} p=${p} n=${5} h=${18}>${()=>html`<pre class="log log--tall" tabindex="0">${hit.slice(0,6000).join("\n")||"Nessuna riga."}</pre>`}<//><//>`}

const Sheet=({title,rows,children})=>html`<section class="sheetbox"><h3>${title}</h3><dl class="sheet">${rows.map(([a,b])=>html`<div key=${a}><dt>${a}</dt><dd>${b}</dd></div>`)}${children}</dl></section>`;
function Private({id}){
  const [v,setV]=useState(null);
  if(!v)return html`<section class="sheetbox"><h3>Codici del telefono</h3><div class="group group--empty private"><span>Seriale, IMEI e indirizzi. Gli agenti non li vedono.</span><${Btn} icon="lock" onClick=${()=>act(async()=>setV((await api("device/private",{id})).private))}>Mostra<//></div></section>`;
  const rows=Object.entries(v);
  return html`<${Sheet} title="Codici del telefono" rows=${rows}>${!rows.length&&html`<div><dt>Nessun codice letto finora</dt></div>`}<div><${Btn} kind="flat" onClick=${()=>setV(null)}>Nascondi<//></div><//>`}
function Facts({d}){
  const [q,setQ]=useState(""),w=q.toLowerCase();
  const link=[["Stato",d.present?d.label:"Scollegato"],["Presa",d.port],["USB",d.usb],["Velocità",d.speed&&d.speed+" Mbit/s"],["Seriale di sistema",(d.tty||[]).join(", ")],["Rete USB",(d.net||[]).join(", ")],["Visto la prima volta",when(d.first)],["Ultima lettura",d.read?when(d.read):"mai"]].filter(x=>x[1]);
  const all=[...Object.entries(d.facts||{}).map(([s,v])=>[s,Object.entries(v)]),["Collegamento",link]].map(([s,r])=>[s,w?r.filter(([a,b])=>(s+" "+a+" "+b).toLowerCase().includes(w)):r]).filter(x=>x[1].length);
  return html`<div class="tools"><input class="field" type="search" placeholder="Cerca nella scheda: batteria, driver, kernel…" aria-label="Cerca nella scheda" value=${q} onInput=${e=>setQ(e.target.value)}/></div>
    <div class="sheets">${all.map(([s,r])=>html`<${Sheet} key=${s} title=${s} rows=${r}/>`)}${!w&&html`<${Private} id=${d.id}/>`}</div>
    ${!all.length&&html`<p class="muted">Niente con «${q}».</p>`}`}

function Readings({id,runs}){
  const [at,setAt]=useState(0),[open,setOpen]=useState(null),r=runs[at];
  if(!r)return html`<${Empty} icon="file" title="Ancora nessuna lettura">La prima parte da sola quando il telefono è collegato e fermo da qualche secondo.<//>`;
  const by={};r.files.forEach(f=>(by[f.section||"Altro"]=by[f.section||"Altro"]||[]).push(f));
  return html`${runs.length>1&&html`<div class="tools"><${Select} aria-label="Lettura" value=${at} options=${runs.map((x,i)=>[i,`${when(x.t)} · ${x.files.length} parti${x.complete?"":" · interrotta"}`])} onChange=${v=>setAt(+v)}/></div>`}
    <div class="sheets">${Object.entries(by).map(([s,fs])=>html`<section class="sheetbox run" key=${s}><h3>${s}</h3><ul class="group">${fs.map(f=>html`<li key=${f.name}><button type="button" disabled=${!f.ok} onClick=${()=>setOpen(f)}><${Icon} n=${f.ok?"file":"close"}/><span>${f.label}</span><small>${f.ok?num(f.size)+" byte":"non disponibile"}</small></button></li>`)}</ul></section>`)}</div>
    ${open&&html`<${Reading} id=${id} run=${r.run} file=${open} onClose=${()=>setOpen(null)}/>`}`}

function Jobs({d,jobs,onNew,onGen,busy}){
  const mine=(jobs.data?.jobs||[]).filter(j=>j.device===d.id).sort((a,b)=>b.num-a.num),run=mine.filter(j=>j.state==="in corso").length;
  return mine.length?html`<p class="muted">${mine.length} compiti, ${run} in corso.</p><ul class="group rows">${mine.map(t=>html`<li key=${t.num}><a href=${"#/compiti/"+t.num}><i class=${"dot dot--"+({"in corso":"run","in coda":"wait",fermo:"stop",fatto:"done"}[t.state])}></i><small>${t.num}</small><span>${titleOf(t)}</span>${t.category!=="nuovo"&&html`<${Pill}>${t.category}<//>`}<small>${t.state==="in corso"?num(t.steps)+" passi":ago(t.end)||t.state}</small></a></li>`)}</ul>`
    :html`<${Empty} icon="tasks" title="Nessun compito per questo telefono">L'IA può prepararli da sola partendo da quello che ha letto.<br/><${Btn} kind="primary" icon="think" disabled=${busy} onClick=${onGen}>Genera compiti<//> <${Btn} onClick=${onNew}>Scrivine uno<//><//>`}

const DST={attivo:["success","check","Attivo"],parziale:["warning","warning","Da completare"],manca:["danger","close","Manca"]};
/* one component at a time: the AI writes that task only, from this phone's readings */
function Drivers({d,jobs,busy,reload}){
  const [f,setF]=useState(""),ds=d.drivers||[],n=k=>ds.filter(x=>x.state===k).length,mine=(jobs.data?.jobs||[]).filter(j=>j.device===d.id&&["in corso","in coda"].includes(j.state));
  if(!ds.length)return html`<${Empty} icon="extension" title="Stato dei driver non ancora noto">Serve una lettura con il telefono avviato, in Android o in Linux. In fastboot e Download i driver non si vedono.<//>`;
  const gen=x=>act(()=>api("device/generate",{id:d.id,max:1,goal:`Un solo compito, solo sul componente «${x.name}» (${x.state}). Situazione letta dal telefono: ${x.why}. ${x.state==="attivo"?"Verificare che il driver sia completo e proporre i miglioramenti.":"Capire che chip è, cosa manca e scrivere il driver o le modifiche al device tree per farlo funzionare."}`}),"Preparo il compito: "+x.name).then(reload);
  return html`<div class="chips chips--in" role="group" aria-label="Stato">${[["","Tutti",ds.length],...Object.entries(DST).map(([k,v])=>[k,v[2],n(k)])].map(([k,t,c])=>html`<button key=${k} type="button" aria-pressed=${f===k?"true":"false"} onClick=${()=>setF(k)}>${t}<small>${c}</small></button>`)}</div>
    <ul class="group drv">${ds.filter(x=>!f||x.state===f).sort((a,b)=>["manca","parziale","attivo"].indexOf(a.state)-["manca","parziale","attivo"].indexOf(b.state)).map(x=>{const s=DST[x.state],on=mine.find(j=>j.category===x.key||j.title.toLowerCase().includes(x.name.toLowerCase()));
      return html`<li key=${x.key}><div><b>${x.name}</b><small>${x.why}</small></div><${Pill} kind=${s[0]} icon=${s[1]}>${s[2]}<//>${on?html`<a class="btn" href=${"#/compiti/"+on.num}>Compito ${on.num}</a>`:html`<${Btn} icon="think" disabled=${busy} onClick=${()=>gen(x)}>Genera compito<//>`}</li>`})}</ul>
    <p class="muted">«Attivo» vuol dire che il driver è agganciato e il sistema lo vede. Se funziona bene lo può dire solo chi ha il telefono in mano.</p>`}
const GO={sistema:["play","Sistema"],fastboot:["terminal","Fastboot"],recovery:["refresh","Recovery"],download:["download","Download"]};
function Power({d,reload}){	// plain commands: no AI, no tokens
  if(!d.targets?.length)return null;
  const goTo=async t=>{if(await confirmIt({title:`Riavviare in ${GO[t][1]}?`,text:`${nameOf(d)} si riavvia subito. Quello che è aperto e non salvato si perde.`,yes:"Riavvia"}))await act(()=>api("device/reboot",{id:d.id,name:t}),"Riavvio in corso").then(reload)};
  return html`<div class="power" role="group" aria-label="Riavvia in"><span>Riavvia in</span>${d.targets.map(t=>html`<${Btn} key=${t} icon=${GO[t][0]} disabled=${!!d.running||!!d.busy} onClick=${()=>goTo(t)}>${GO[t][1]}<//>`)}</div>`}
function Builds({d,list,reload}){
  const boot=async b=>{if(await confirmIt({title:"Avviare questa build?",text:`${nameOf(d)} ${d.state==="fastboot"?"avvia":"si riavvia in fastboot e poi avvia"} ${b.name} dalla RAM. Non viene installata: al riavvio torna il sistema di prima.`,yes:"Avvia"}))await act(()=>api("device/boot",{id:d.id,name:b.name}),"Avvio in corso").then(reload)};
  if(!list.length)return html`<${Empty} icon="download" title="Nessuna build per questo telefono">Le immagini di avvio compaiono qui quando vengono preparate sul server.<//>`;
  const can=(d.state==="fastboot"&&!d.inferred)||d.targets?.includes("fastboot");
  return html`${!can&&html`<div class="notice"><${Icon} n="info"/><span>${d.present?"Da questo stato non posso portarlo in fastboot: usa i tasti del telefono.":"Collega il telefono per avviarne una."}</span></div>`}
    <ul class="group drv">${list.map(b=>html`<li key=${b.name}><div><b>${b.name}</b><small>${b.note||"Nessuna nota"}</small><small>${(b.size/1e6).toFixed(1)} MB · ${when(b.t)}</small>${b.cmdline&&html`<details><summary>Riga di avvio</summary><code>${b.cmdline}</code></details>`}</div>${!b.valid&&html`<${Pill} kind="danger">Non valida<//>`}<${Btn} icon="play" disabled=${!b.valid||!can||!!d.running} onClick=${()=>boot(b)}>Avvia dalla RAM<//></li>`)}</ul>`}

function Generate({d,onClose,reload}){
  const [goal,setGoal]=useState(GOAL),[max,setMax]=useState(8);
  const send=async e=>{e.preventDefault();if(await act(()=>api("device/generate",{id:d.id,goal,max:+max}),"Generazione avviata")){onClose();reload()}};
  return html`<${Dialog} title="Genera compiti" onClose=${onClose}><form onSubmit=${send}><p>L'IA legge la scheda, scarica i sorgenti di questo modello e divide il lavoro, un componente alla volta. I compiti partono subito.</p>
    <label class="form">Obiettivo<textarea class="field" rows="3" required value=${goal} onInput=${e=>setGoal(e.target.value)}></textarea></label>
    <label class="form">Numero massimo di compiti<input class="field" type="number" min="1" max="15" value=${max} onInput=${e=>setMax(e.target.value)}/></label>
    ${!d.read&&html`<${Problem} text="Non ho ancora letto questo telefono: i compiti sarebbero generici."/>`}
    <p class="muted">Gli agenti lavorano sui sorgenti. Nessuno scrive sul telefono senza la tua conferma.</p>
    <footer><${Btn} onClick=${onClose}>Annulla<//><button class="btn btn--primary">Genera e avvia</button></footer></form><//>`}

function Join({d,list,reload}){	// the same phone seen without its serial gets a second card
  const [v,setV]=useState(""),others=list.filter(x=>x.id!==d.id&&!(x.present&&d.present));
  if(!others.length)return null;
  return html`<div class="notice"><${Icon} n="link"/><span>In questo stato il telefono non dice chi è. È uno di questi?</span><${Select} aria-label="Telefono" value=${v} options=${[["","Scegli…"],...others.map(x=>[x.id,nameOf(x)])]} onChange=${setV}/><${Btn} disabled=${!v} onClick=${async()=>{if(await act(()=>api("device/join",{id:d.id,into:v}),"Schede unite")){reload();go("dispositivi",v)}}}>Unisci<//></div>`}

/* Claude asks, the owner decides: the exact command, on which phone, what it changes */
export function Pending({devices,reload}){
  const [busy,setBusy]=useState(false),answer=async(d,ok)=>{setBusy(true);await act(()=>api("device/decide",{id:d.id,n:d.pending.n,ok}),ok?"Comando confermato":"Comando rifiutato");setBusy(false);reload()};
  return devices.filter(d=>d.pending||d.running).map(d=>d.running?html`<div class="notice" key=${d.id}><span class="spin"></span><span>${nameOf(d)}: ${d.running}…</span></div>`
    :html`<section class="card ask" key=${d.id} role="alertdialog" aria-label="Conferma un comando"><header><${Icon} n="warning"/><h2>Claude chiede di modificare ${nameOf(d)}</h2></header><p>${d.pending.why}</p><pre>${d.pending.cmd}</pre>
      <footer><small>Vale una volta sola, per 15 minuti.</small><${Btn} disabled=${busy} onClick=${()=>answer(d,false)}>Rifiuta<//><${Btn} kind="danger" disabled=${busy} onClick=${()=>answer(d,true)}>Conferma ed esegui<//></footer></section>`)}

function KeyNotice({pub}){
  const copy=()=>navigator.clipboard?navigator.clipboard.writeText(pub).then(()=>toast("Chiave copiata")):toast("Selezionala e copiala a mano: la copia automatica richiede HTTPS",true);
  return html`<div class="notice keybox"><${Icon} n="lock"/><div><b>Per leggere tutto serve il tuo permesso sul telefono</b><p>È avviato con Linux e accetta solo chiavi autorizzate. Aggiungi questa riga a <code>/root/.ssh/authorized_keys</code> del telefono, poi premi «Leggi tutto».</p><code class="pubkey">${pub}</code></div><${Btn} icon="copy" onClick=${copy}>Copia<//></div>`}

function Detail({id,list,jobs,conf}){
  const p=usePoll("device/"+encodeURIComponent(id),2500),[tab,setTab]=useState("facts"),[gen,setGen]=useState(false),[fresh,setFresh]=useState(false);
  const g=p.data?.gen;
  useEffect(()=>{if(g&&g.state!=="lavora"&&g.tasks?.length){jobs.reload();setTab("tasks")}},[g?.state]);
  return html`<section class="device"><${Loaded} p=${p} n=${4} h=${90}>${({device:d,runs,history,key:pub,writes=[],builds=[]})=>{
    const reload=()=>{p.reload();list.reload()},read=()=>act(()=>api("device/recon",{id:d.id}),"Lettura avviata").then(p.reload),k=kind(d),work=g?.state==="lavora";
    const mode=["non-autorizzato","adb-offline","senza-adb"].includes(d.state)?"adb":d.state,mine=(jobs.data?.jobs||[]).filter(j=>j.device===d.id).length;
    return html`<header class="device__head"><${Pic} d=${d} big/><div><${Name} d=${d} reload=${reload}/>
        <p><${Brand} d=${d}/><span>${[d.media?.title!==nameOf(d)&&d.media?.title,d.model,d.codename].filter(Boolean).join(" · ")}</span></p>
        <p><i class=${"dot dot--"+({ok:"done",bad:"stop",warn:"wait",off:"off"}[k])}></i>${d.present?d.label:"Scollegato"}<span>${d.present?"da "+(ago(d.since).replace(" fa","")||"poco").replace("adesso","pochi secondi"):ago(d.since)}</span>${d.inferred&&html`<${Pill} kind="warning" title="In questo stato il telefono non dice chi è: lo deduco dalla presa e dal momento del distacco">Identità dedotta<//>`}</p></div>
        <div class="device__do"><${Btn} icon="search" disabled=${!d.readable||!!d.busy} onClick=${read}>${d.busy?"Leggo…":"Leggi tutto"}<//><${Btn} kind="primary" icon="think" disabled=${work||!!d.busy} onClick=${()=>setGen(true)}>${work?"Genero…":"Genera compiti"}<//></div></header>
      <ol class="modes" aria-label="Stato del telefono">${MODES.map(([m,t])=>html`<li key=${m} class=${cx(m===mode&&d.present&&"on",BAD.includes(m)&&"alarm")} aria-current=${m===mode&&d.present?"step":undefined}><i></i>${t}</li>`)}</ol>
      <${Power} d=${d} reload=${reload}/>
      ${d.busy&&html`<div class="progress" role="status"><span><b>${d.busy.label}</b>${d.busy.of>0&&html`<small>${d.busy.n} di ${d.busy.of}</small>`}</span><i style=${{width:d.busy.of?100*d.busy.n/d.busy.of+"%":"4%"}}></i></div>`}
      ${work&&html`<div class="progress" role="status"><span><b>${g.text}</b><small>${g.tasks.length?g.tasks.length+" creati":"può richiedere qualche minuto"}</small></span></div>`}
      ${g?.state==="errore"&&html`<${Problem} text=${"Compiti non generati: "+g.text} retry=${()=>setGen(true)}/>`}
      ${d.present&&(!d.readable||d.state==="senza-adb"||d.state==="bootrom")&&html`<${Problem} text=${d.hint}/>`}${d.state==="crash"&&html`<${Problem} text="Il telefono è andato in crash. Per farlo ripartire tieni premuto il tasto di accensione."/>`}
      ${pub&&d.present&&html`<${KeyNotice} pub=${pub}/>`}${d.inferred&&html`<${Join} d=${d} list=${list.data?.devices||[]} reload=${reload}/>`}
      <${Tabs} label="Sezioni del telefono" value=${tab} onChange=${setTab} tabs=${[["facts","Scheda"],["drivers","Driver",(d.drivers||[]).filter(x=>x.state!=="attivo").length||undefined],["builds","Build",builds.length],["tasks","Compiti",mine],["reads","Letture",runs[0]?.files.length||0],["writes","Modifiche",writes.length],["time","Cronologia"]]}/>
      <div class="proj__body" role="tabpanel">${tab==="facts"?html`<${Facts} d=${d}/><${PhotoButton} d=${d} reload=${reload}/>`:tab==="tasks"?html`${mine>0&&html`<div class="tools tools--end"><${Btn} icon="add" onClick=${()=>setFresh(true)}>Nuovo compito<//></div>`}<${Jobs} d=${d} jobs=${jobs} busy=${work} onGen=${()=>setGen(true)} onNew=${()=>setFresh(true)}/>`
        :tab==="drivers"?html`<${Drivers} d=${d} jobs=${jobs} busy=${work||!!d.busy} reload=${p.reload}/>`:tab==="builds"?html`<${Builds} d=${d} list=${builds} reload=${reload}/>`:tab==="writes"?(writes.length?writes.map(w=>html`<details class="group run" key=${w.n}><summary><${Icon} n=${!w.ok?"close":w.code===0?"check":"warning"}/><b>${w.why.slice(0,90)||w.cmd.slice(0,90)}</b><small>${w.ok?(w.code===0?"eseguito":"errore "+w.code):"rifiutato"} · ${when(w.t)}</small></summary><pre class="log">${"$ "+w.cmd+"\n\n"+w.out}</pre></details>`):html`<${Empty} icon="lock" title="Nessuna modifica">Gli agenti non possono toccare i telefoni. Solo Claude può chiederlo, e parte se confermi tu.<//>`)
        :tab==="reads"?html`<${Readings} id=${d.id} runs=${runs}/>`:html`<ol class="time">${history.map((h,i)=>html`<li key=${h.t+h.state} class=${cx(BAD.includes(h.state)&&"alarm",i===0&&"on")}><i></i><b>${h.label}</b><span class="muted">presa ${h.port}</span><time>${when(h.t)}</time></li>`)}</ol>`}</div>
      ${gen&&html`<${Generate} d=${d} onClose=${()=>setGen(false)} reload=${p.reload}/>`}
      ${fresh&&html`<${NewTask} conf=${conf.data} device=${d.id} devices=${list.data?.devices||[]} onClose=${()=>setFresh(false)} onDone=${n=>{jobs.reload();go("compiti",n)}}/>`}`}}<//></section>`}

function Add({list,onClose}){	// nothing to fill in: it follows what the server sees
  const [from]=useState(Date.now()/1000-90),ds=(list.data?.devices||[]).filter(d=>d.present&&d.since>from);
  const Step=({ok,run,t})=>html`<li class=${ok?"ok":""}>${run?html`<span class="spin"></span>`:html`<${Icon} n=${ok?"check":"clock"}/>`}${t}</li>`;
  return html`<${Dialog} title="Aggiungi un telefono" onClose=${onClose}><p>Collega il cavo a una presa USB del server. Riconoscimento, scheda e rete partono da soli.</p>
    ${ds.length?ds.map(d=>html`<article class="group adding" key=${d.id}><${Pic} d=${d}/><div><b>${nameOf(d)}</b><ul><${Step} ok t=${"Rilevato: "+d.label}/><${Step} ok=${!d.inferred} t=${d.inferred?"Non dice chi è: potrai unirlo a un telefono già noto":"Riconosciuto"}/>
        ${d.readable?html`<${Step} ok=${!!d.read&&!d.busy} run=${!!d.busy||!d.read} t=${d.busy?`Leggo: ${d.busy.label}`:d.read?"Scheda compilata":"Tra poco inizio a leggere"}/>`:html`<${Step} t=${d.hint}/>`}${d.net?.length>0&&html`<${Step} ok t="Rete USB collegata"/>`}</ul></div><${Btn} onClick=${()=>{go("dispositivi",d.id);onClose()}}>Apri<//></article>`)
      :html`<div class="waiting"><span class="spin"></span><b>In attesa del telefono…</b></div><ul class="tips"><li>Usa un cavo che passa i dati, su una presa diretta e non su un hub.</li><li>In Android attiva «Debug USB» nelle opzioni sviluppatore e accetta la richiesta sullo schermo.</li><li>Vanno bene anche recovery, fastboot e Download di Samsung.</li></ul>`}<//>`}

export function Devices({list,arg,jobs,conf}){
  const ds=list.data?.devices||[],id=ds.some(d=>d.id===arg)?arg:"",shown=id||(innerWidth>768?ds[0]?.id:""),[add,setAdd]=useState(false);
  return html`<div class=${cx("devices",id&&"devices--open")}><header class="top"><a class="btn btn--icon btn--flat back" data-icon="back" href="#/dispositivi" aria-label="Torna ai telefoni"></a><h1>Telefoni</h1><${Pill} icon="lock" title="Gli agenti non toccano i telefoni. Claude può chiedere una modifica: parte solo se la confermi">Protetti<//><${Btn} icon="add" onClick=${()=>setAdd(true)}>Aggiungi<//></header>
    <${Pending} devices=${ds} reload=${list.reload}/>
    <${Loaded} p=${list} n=${2} h=${72}>${d=>d.error?html`<${Problem} text=${d.error} retry=${list.reload}/>`:!ds.length?html`<${Empty} icon="usb" title="Nessun telefono collegato">Collegane uno alle prese USB del server: compare qui da solo.<//>`
      :html`<div class="bench"><ul class="bench__list">${ds.map(x=>html`<${Card} key=${x.id} d=${x} on=${x.id===shown}/>`)}</ul>${shown&&html`<${Detail} key=${shown} id=${shown} list=${list} jobs=${jobs} conf=${conf}/>`}</div>`}<//>
    ${add&&html`<${Add} list=${list} onClose=${()=>setAdd(false)}/>`}</div>`}
