/* Models: how well they work, what is available, how much of the plans is left. */
import {html,useState,useMemo,usePoll,num,when,ago,cx,Icon,Btn,Pill,Logo,Empty,Loaded,Tabs,Select} from "./core.js";

const COLS=[["quality","Qualità",m=>m.quality??-1],["tasks","Compiti",m=>m.tasks],["steps","Passi",m=>m.steps],["tokens","Token",m=>m.tokens],["tok_per_step","Token per passo",m=>m.tok_per_step],["SCARTATO","Scartati",m=>m.SCARTATO]];
function Results(){
  const p=usePoll("analytics"),[sort,setSort]=useState("quality");
  return html`<${Loaded} p=${p} n=${6} h=${44}>${a=>{
    if(!a.models.length)return html`<${Empty} icon="chart" title="Ancora nessun risultato">I numeri arrivano dopo i primi compiti.<//>`;
    const f=COLS.find(c=>c[0]===sort)[2],rows=[...a.models].sort((x,y)=>f(y)-f(x)),max=Math.max(1,...a.days.map(d=>d[1])),tot=a.models.reduce((s,m)=>s+m.tokens,0),steps=a.models.reduce((s,m)=>s+m.steps,0),best=a.models.find(m=>m.quality!=null&&m.judged>=2);
    return html`<dl class="facts facts--wide"><div><dt>Token usati</dt><dd>${num(tot)}</dd></div><div><dt>Passi</dt><dd>${num(steps)}</dd></div><div><dt>Modelli provati</dt><dd>${a.models.length}</dd></div>${best&&html`<div><dt>Il migliore</dt><dd class="facts__t">${best.model}</dd></div>`}</dl>
      ${a.days.length>1&&html`<h3>Token al giorno</h3><div class="days group" role="img" aria-label=${"Token al giorno: "+a.days.map(d=>d[0]+" "+num(d[1])).join(", ")}>${a.days.map(([d,v])=>html`<div key=${d} title=${num(v)+" token"}><small>${num(v)}</small><i style=${{height:Math.max(2,100*v/max)+"%"}}></i><span>${new Date(d).toLocaleDateString("it",{day:"numeric",month:"short"})}</span></div>`)}</div>`}
      <h3>Per modello</h3><div class="group scroll" tabindex="0" aria-label="Risultati per modello"><table class="table"><thead><tr><th>Modello</th>${COLS.map(([k,t])=>html`<th key=${k} aria-sort=${sort===k?"descending":undefined}><button type="button" onClick=${()=>setSort(k)}>${t}${sort===k&&html`<${Icon} n="down"/>`}</button></th>`)}</tr></thead>
      <tbody>${rows.map(m=>html`<tr key=${m.model}><td><span class="cell"><${Logo} m=${m.model}/>${m.model}</span></td><td>${m.quality==null?html`<span class="muted">non giudicato</span>`:html`<span class="meter"><i style=${{width:100*m.quality+"%"}} class=${m.quality<.5?"bad":m.quality<.8?"warn":""}></i></span>${Math.round(100*m.quality)}%`}</td><td>${m.tasks}</td><td>${num(m.steps)}</td><td>${num(m.tokens)}</td><td>${num(m.tok_per_step)}</td><td>${m.SCARTATO||""}</td></tr>`)}</tbody></table></div>
      <p class="muted">La qualità viene dalle revisioni: 100% verificato, 60% corretto, 0% scartato.</p>`}}<//>`}

const ST={disponibile:"success",chat:"",esclusa:"danger","al limite":"warning"};
function Available(){
  const p=usePoll("models",60000),[f,setF]=useState("disponibile"),[q,setQ]=useState("");
  return html`<${Loaded} p=${p} n=${8} h=${40}>${d=>{const c={};d.models.forEach(m=>c[m.state]=(c[m.state]||0)+1);const rows=d.models.filter(m=>(f==="tutti"||m.state===f)&&m.id.toLowerCase().includes(q.toLowerCase()));
    return html`<div class="tools"><input class="field" type="search" placeholder="Cerca un modello" aria-label="Cerca un modello" value=${q} onInput=${e=>setQ(e.target.value)}/><${Select} aria-label="Stato" value=${f} options=${[["tutti",`Tutti (${d.models.length})`],...Object.entries(c).map(([k,n])=>[k,`${k[0].toUpperCase()+k.slice(1)} (${n})`])]} onChange=${setF}/></div>
      ${rows.length?html`<ul class="group rows rows--models">${rows.map(m=>html`<li key=${m.id}><div><${Logo} m=${m.id}/><span>${m.id}</span><small>${m.reason}</small><${Pill} kind=${ST[m.state]||""}>${m.state}<//></div></li>`)}</ul>`:html`<${Empty} icon="model" title="Nessun modello con questo filtro"/>`}`}}<//>`}

export const Quota=({w})=>html`<div class="quota"><span>${w.label}<b>${w.pct}%</b></span><span class="meter meter--full"><i style=${{width:Math.min(100,w.pct)+"%"}} class=${w.pct>=90?"bad":w.pct>=70?"warn":""}></i></span>${w.resets&&html`<small>Si azzera ${new Date(w.resets).toLocaleString("it",{weekday:"short",hour:"2-digit",minute:"2-digit"})}</small>`}</div>`;
function Plans(){
  const p=usePoll("cli-clients",60000);
  return html`<${Loaded} p=${p} n=${4} h=${120}>${d=>html`<ul class="cards">${Object.entries(d.clients).map(([k,c])=>{const ok=c.locations.some(l=>l.path);
    return html`<li key=${k}><article class="card plan"><header><${Logo} m=${k}/><h2>${c.label}</h2>${c.limited_until?html`<${Pill} kind="warning">Al limite fino alle ${when(c.limited_until)}<//>`:html`<${Pill} kind=${ok?"success":""}>${ok?"Installata":"Non installata"}<//>`}</header>
      ${c.quota?c.quota.windows.map(w=>html`<${Quota} key=${w.label} w=${w}/>`):html`<p class="muted">Quota non disponibile.</p>`}
      <dl class="pairs"><dt>Token usati qui</dt><dd>${c.has_usage?num(c.tokens):"—"}</dd>${c.running.length>0&&html`<dt>Al lavoro su</dt><dd>${c.running.join(", ")}</dd>`}${c.locations.map(l=>html`<dt key=${l.host||"l"}>${l.host||"Questo server"}</dt><dd>${l.version||(l.where==="ssh"&&!l.reachable?"non raggiungibile":"assente")}</dd>`)}</dl></article></li>`})}</ul>`}<//>`}
export function Models(){
  const [tab,setTab]=useState("results");
  return html`<div class="wrap"><header class="top"><h1>Modelli</h1></header><${Tabs} label="Sezioni" value=${tab} onChange=${setTab} tabs=${[["results","Risultati"],["models","Disponibili"],["plans","Abbonamenti"]]}/><div role="tabpanel" class="proj__body">${tab==="results"?html`<${Results}/>`:tab==="models"?html`<${Available}/>`:html`<${Plans}/>`}</div></div>`}
