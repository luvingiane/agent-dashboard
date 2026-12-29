/* Settings: preference rows in groups. Look and feel is saved at once in this browser, the rest with "Salva". */
import {html,useState,useEffect,api,act,store,cx,Icon,Btn,Pill,Loaded,Select} from "./core.js";

const PALETTES=["Predefinito","OLED","Yaru","Nord","Catppuccin","Catppuccin Mocha","Tokyo Night","Dracula","Gruvbox","Everforest","One Dark","Solarized","Kanagawa","Nightfox","Rosé Pine","Breeze Dark","Thorn"];
/* a palette saved by an older version may have another name */
if(!PALETTES.includes(document.documentElement.dataset.palette))document.documentElement.dataset.palette=PALETTES[0];
const Row=({t,d,children,stack})=>html`<label class=${cx("pref",stack&&"pref--stack")}><span><b>${t}</b>${d&&html`<small>${d}</small>`}</span>${children}</label>`;
const Group=({t,d,children})=>html`<section><h3>${t}</h3>${d&&html`<p class="muted">${d}</p>`}<div class="group">${children}</div></section>`;
const Switch=({on,...p})=>html`<input type="checkbox" role="switch" class="switch" checked=${!!on} ...${p}/>`;
function Order({value,all,onChange,label}){	// buttons, so it works with a finger and with the keyboard
  const left=all.filter(x=>!value.includes(x)),move=(i,d)=>{const v=[...value];[v[i],v[i+d]]=[v[i+d],v[i]];onChange(v)};
  return html`<div class="order"><ol aria-label=${label}>${value.map((x,i)=>html`<li key=${x}><small>${i+1}</small><span>${x}</span><${Btn} kind="flat" icon="up" label=${"Sposta su "+x} disabled=${!i} onClick=${()=>move(i,-1)}/><${Btn} kind="flat" icon="down" label=${"Sposta giù "+x} disabled=${i===value.length-1} onClick=${()=>move(i,1)}/><${Btn} kind="flat" icon="close" label=${"Togli "+x} onClick=${()=>onChange(value.filter(y=>y!==x))}/></li>`)}</ol>
    ${left.length>0&&html`<${Select} aria-label=${"Aggiungi: "+label} value="" options=${[["","Aggiungi…"],...left.map(x=>[x,x])]} onChange=${v=>v&&onChange([...value,v])}/>`}</div>`}
const lines=v=>v.split("\n").map(x=>x.trim()).filter(Boolean);

function Form({d,reload}){
  const s=d.settings,[f,setF]=useState({}),[look,setLook]=useState({scheme:document.documentElement.dataset.colorScheme,palette:document.documentElement.dataset.palette}),[test,setTest]=useState({}),[busy,setBusy]=useState(false);
  const v=k=>f[k]!==undefined?f[k]:s[k],set=(k,x)=>setF(o=>({...o,[k]:x})),dirty=Object.keys(f).length;
  const text=(k,p={})=>html`<input class="field" value=${v(k)??""} onInput=${e=>set(k,e.target.value)} ...${p}/>`,area=(k,p={})=>html`<textarea class="field mono" rows="3" value=${f[k]!==undefined?f[k]:(s[k]||[]).join("\n")} onInput=${e=>set(k,e.target.value)} ...${p}></textarea>`;
  useEffect(()=>{const w=e=>{if(dirty)e.preventDefault()};addEventListener("beforeunload",w);return()=>removeEventListener("beforeunload",w)},[dirty]);
  const paint=x=>{const n={...look,...x};if(n.palette==="OLED")n.scheme="dark";setLook(n);document.documentElement.dataset.colorScheme=n.scheme;document.documentElement.dataset.palette=n.palette;store.set("scheme",n.scheme);store.set("palette",n.palette);if(x.scheme)api("settings",{theme:x.scheme}).catch(()=>{})};
  const save=async()=>{const b={...f};
    for(const k of ["project_roots","work_roots","project_excludes"])if(b[k]!==undefined)b[k]=lines(b[k]);
    if(b.remote_hosts!==undefined)b.remote_hosts=b.remote_hosts.split(/[\s,]+/).filter(Boolean);
    if(b.pinned_projects!==undefined)b.pinned_projects=lines(b.pinned_projects).map(l=>{const [n,...p]=l.split("|");return{name:n.trim(),path:p.join("|").trim()}});
    if(b.model_tiers!==undefined)b.model_tiers=Object.fromEntries(lines(b.model_tiers).map(l=>l.split("=").map(x=>x.trim())));
    setBusy(true);const r=await act(()=>api("settings",b),"Impostazioni salvate");setBusy(false);if(r){setF({});reload()}};
  const af=v("api_fallback"),team=v("team")||{frontier:1,large:2,small:1},clis=Object.keys(d.cli).map(k=>"cli:"+k),lim=v("cli_limits")||{},cli=v("cli");
  const hosts=s.remote_hosts||[];
  return html`<${Group} t="Aspetto" d="Vale per questo browser.">
      <${Row} t="Tema"><${Select} value=${look.scheme} options=${[["dark","Scuro"],["light","Chiaro",look.palette==="OLED"]]} onChange=${x=>paint({scheme:x})}/><//>
      <div class="pref pref--stack"><span><b>Colori</b></span><div class="swatches" role="group" aria-label="Colori">${PALETTES.map(p=>html`<button key=${p} type="button" aria-pressed=${look.palette===p?"true":"false"} onClick=${()=>paint({palette:p})}><i data-theme="adwaita" data-color-scheme=${look.scheme} data-palette=${p}></i>${p==="Predefinito"?"Grafite":p}</button>`)}</div></div><//>
    <${Group} t="Generale"><${Row} t="Nome della dashboard">${text("title",{maxlength:60})}<//>
      <${Row} t="Aggiornamento" d="Secondi tra una lettura e l'altra">${text("refresh_s",{type:"number",min:1,max:60})}<//><//>
    <${Group} t="Coda"><${Row} t="Compiti insieme" d="Solo per i modelli API"><${Select} value=${v("parallel")} options=${[["max","Il massimo possibile"],...[1,2,3,4,5,6,8,10,12,16].map(n=>[n,n])]} onChange=${x=>set("parallel",x==="max"?x:+x)}/><//>
      <${Row} t="Modello giudice" d="Chi rivede i report"><${Select} value=${v("judge")} options=${[["","Il migliore disponibile"],...d.models.map(m=>[m,m]),...clis.map(c=>[c,c])]} onChange=${x=>set("judge",x)}/><//>
      <div class="pref"><span><b>Squadra per compito</b><small>Quanti modelli per classe</small></span><div class="trio">${[["frontier","Di punta"],["large","Grandi"],["small","Piccoli"]].map(([k,t])=>html`<label key=${k}><small>${t}</small><input class="field" type="number" min="0" max="6" value=${team[k]} onInput=${e=>set("team",{...team,[k]:+e.target.value})}/></label>`)}</div></div>
      <div class="pref pref--stack"><span><b>Ordine di preferenza dei modelli</b><small>I primi vengono scelti per primi</small></span><${Order} label="Preferenza dei modelli" value=${v("model_priority")||[]} all=${[...d.models,...clis]} onChange=${x=>set("model_priority",x)}/></div>
      <${Row} stack t="Classi dei modelli" d="Una riga per modello: nome = frontier, large o small"><textarea class="field mono" rows="4" value=${f.model_tiers??Object.entries(s.model_tiers||{}).map(([m,t])=>m+" = "+t).join("\n")} onInput=${e=>set("model_tiers",e.target.value)}></textarea><//><//>
    <${Group} t="Abbonamenti" d="Le CLI installate sul server. Il tetto ferma i compiti quando i token degli ultimi 7 giorni lo superano; 0 significa nessun tetto.">${Object.entries(d.cli).map(([k,c])=>html`<div class="pref" key=${k}><span><b>${c.label}</b><small>${c.path?c.version||c.path:"Non installata su questo server"}</small></span><div class="trio"><label><small>Tetto token</small><input class="field" type="number" min="0" step="100000" value=${lim[k]?.tokens||0} onInput=${e=>set("cli_limits",{...lim,[k]:{...lim[k],tokens:+e.target.value}})}/></label><${Switch} aria-label=${"Attiva "+c.label} on=${cli[k]?.enabled} onChange=${e=>set("cli",{...cli,[k]:{...cli[k],enabled:e.target.checked}})}/></div></div>`)}
      <div class="pref pref--stack"><span><b>Ripiego</b><small>Quale CLI usare quando una è al limite</small></span><${Order} label="Ripiego" value=${v("fallback")||[]} all=${clis} onChange=${x=>set("fallback",x)}/></div><//>
    <${Group} t="Passaggio dai modelli API alle CLI" d="Se i modelli API restano occupati troppo a lungo, il compito passa a una CLI."><${Row} t="Attivo"><${Switch} on=${af.enabled} onChange=${e=>set("api_fallback",{...af,enabled:e.target.checked})}/><//>
      <${Row} t="Attese prima del passaggio"><input class="field" type="number" min="1" max="120" value=${af.cooldowns} onInput=${e=>set("api_fallback",{...af,cooldowns:+e.target.value})}/><//>
      <div class="pref pref--stack"><span><b>Ordine</b></span><${Order} label="Ordine del passaggio" value=${af.order||[]} all=${clis} onChange=${x=>set("api_fallback",{...af,order:x})}/></div>
      <${Row} t="Cartella predefinita" d="Per i compiti che non ne hanno una">${text("cli_fallback_workdir",{placeholder:"/workspace/progetto"})}<//><//>
    <${Group} t="Gateway dei modelli"><${Row} t="Indirizzo" d="Vuoto: quello configurato sul server">${text("freellm_endpoint",{type:"url",placeholder:"https://gateway/v1"})}<//>
      <${Row} t="Chiave" d=${d.key.hint?"Salvata: "+d.key.hint:"Vuoto: resta quella configurata sul server"}><input class="field" type="password" autocomplete="off" value=${f.api_key||""} onInput=${e=>set("api_key",e.target.value)}/><//>
      <div class="pref"><span><b>Prova il collegamento</b>${test.gw&&html`<small>${test.gw}</small>`}</span><${Btn} onClick=${()=>act(async()=>{const r=await api("settings/freellm/test",{});setTest({...test,gw:r.updated?"Risponde ("+r.source+")":"Nessun dato d'uso da: "+r.source})})}>Prova<//></div><//>
    <${Group} t="Progetti"><${Row} stack t="Cartelle in cui cercare i repository" d="Una per riga; quelle inesistenti vengono scartate">${area("project_roots")}<//>
      <${Row} stack t="Progetti in evidenza" d="Una riga ciascuno: nome | cartella"><textarea class="field mono" rows="3" value=${f.pinned_projects??(s.pinned_projects||[]).map(p=>p.name+" | "+p.path).join("\n")} onInput=${e=>set("pinned_projects",e.target.value)}></textarea><//>
      <${Row} stack t="Altre cartelle leggibili dagli agenti">${area("work_roots")}<//>
      <${Row} stack t="Cartelle da saltare">${area("project_excludes")}<//>
      <${Row} t="Profondità di ricerca"><input class="field" type="number" min="1" max="12" value=${v("project_depth")||5} onInput=${e=>set("project_depth",+e.target.value)}/><//><${Row} t="Cartella principale">${text("workdir")}<//><${Row} t="Indirizzo di Forgejo">${text("forgejo_url",{type:"url",placeholder:"https://git.esempio.it"})}<//><//>
    <${Group} t="Computer collegati via SSH" d="Facoltativi: servono solo per usare CLI installate altrove."><${Row} t="Alias" d="Separati da virgola"><input class="field" value=${f.remote_hosts??hosts.join(", ")} onInput=${e=>set("remote_hosts",e.target.value)}/><//>
      ${hosts.map(h=>html`<div class="pref" key=${h}><span><b>${h}</b>${test[h]&&html`<small>${test[h]}</small>`}</span><${Btn} onClick=${()=>act(async()=>{setTest(t=>({...t,[h]:"Provo…"}));const r=await api("router-test",{host:h}).catch(e=>({error:e.message}));setTest(t=>({...t,[h]:r.ok?"Risponde: "+r.worker:"Non risponde: "+r.error}))})}>Prova<//></div>`)}<//>
    <${Group} t="Permessi" d="Si cambiano solo aprendo la dashboard sul server stesso."><${Row} t="Scrivere nelle sessioni di Claude Code"><${Switch} on=${v("claude_send_enabled")} disabled=${!["localhost","127.0.0.1"].includes(location.hostname)} onChange=${e=>set("claude_send_enabled",e.target.checked)}/><//>
      <${Row} t="Chat del progetto con le CLI in modo automatico"><${Switch} on=${v("judge_cli_enabled")} disabled=${!["localhost","127.0.0.1"].includes(location.hostname)} onChange=${e=>set("judge_cli_enabled",e.target.checked)}/><//><//>
    ${dirty>0&&html`<div class="savebar" role="region" aria-label="Modifiche non salvate"><span>Modifiche non salvate</span><${Btn} onClick=${()=>setF({})}>Annulla<//><${Btn} kind="primary" disabled=${busy} onClick=${save}>Salva<//></div>`}`}
export const Settings=({conf})=>html`<div class="wrap wrap--narrow"><header class="top"><h1>Impostazioni</h1></header><${Loaded} p=${conf} n=${5} h=${110}>${d=>html`<${Form} d=${d} reload=${conf.reload}/>`}<//></div>`;
