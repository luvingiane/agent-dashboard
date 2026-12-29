# Installazione sul server

Il server deve restare acceso e avere Docker Engine con Docker Compose v2. La sandbox usa bubblewrap con gli spazi utente e di rete del kernel. Sul server Linux verifica che i namespace utente non siano disattivati (`kernel.unprivileged_userns_clone=1`, se il kernel prevede questa opzione). Il container gira come utente non root, senza capability e con `no-new-privileges`; Compose disattiva il profilo seccomp predefinito perché blocca `unshare`, necessario a bubblewrap. Non esporre la porta direttamente su Internet: usa una rete privata o un proxy HTTPS.

## Proxmox: LXC nuova con un comando

`lxc.sh` (vedi README) fa tutto da solo. Dopo, nella LXC (`pct enter ID`):

- firewall: `/etc/agent-firewall.nft` (`lan` = chi apre la pagina, `casa_ok` = cosa raggiungono gli agenti nella rete di casa,
  per esempio i computer con le CLI via SSH), poi `systemctl restart agent-firewall`;
- aggiornare: `cd /srv/agents/agent-dashboard && runuser -u agent -- git pull --ff-only && ./install.sh --no-cosmos`.

## Installer automatico

```sh
sudo ./install.sh           # installa Docker se manca, prepara .env/secrets/, genera la
                            # sezione URL di Cosmos e avvia lo stack (progetto "agentdash")
sudo ./install.sh --server  # variante del server di casa (compose.server.yml: gateway
                            # e percorsi del proprio server)
```

Con le variabili d'ambiente `COSMOS_USER` e `COSMOS_PASS` l'installer crea anche la route in
Cosmos via API; senza credenziali scrive `cosmos-route-agent-dashboard.json` e stampa i
valori da incollare nella UI di Cosmos (`https://<server>/cosmos-ui/` → URL → nuova route:
Name `agent-dashboard`, Mode `PROXY`, UseHost con Host, Target `http://127.0.0.1:8765`).

## Primo avvio (manuale)

1. Copia il repository sul server e prepara la cartella dei repository che vuoi rendere disponibili.
2. Crea la configurazione e i file segreti:

   ```sh
   cp .env.example .env
   mkdir -p secrets workspace
   printf '%s' 'CHIAVE_GATEWAY' > secrets/llm_api_key
   chmod 0400 secrets/llm_api_key
   ```

   Modifica `.env`: imposta un PIN lungo, la porta, gli alias SSH ammessi, i percorsi dei repository e i percorsi dei file segreti. Imposta `AGENT_UID` e `AGENT_GID` ai numeri dell’utente proprietario dei repository e crea i file chiave SSH come leggibili solo da quell’utente (`chmod 0400`). `.env`, `secrets/` e `workspace/` non vanno aggiunti a Git.
3. Inserisci in `docker/known_hosts` le chiavi host verificate delle macchine CLI. Non usare `ssh-keyscan` come verifica: confronta l’impronta con quella mostrata direttamente sulla macchina remota. Completa `docker/ssh_config` se ti servono opzioni specifiche.
4. Avvia:

   ```sh
   docker compose up -d --build
   docker compose logs -f dashboard
   ```

   Apri `http://SERVER:PORT`. La coda resta in ascolto anche senza compiti; dashboard e coda vengono riavviate automaticamente.

## Collegare Codex o Claude via SSH

Le CLI a pagamento restano installate sulle loro macchine. Crea un utente SSH dedicato, autorizza la chiave pubblica del server e installa Python 3, Git e la CLI scelta. Copia `remote-worker.py` sul client in `/opt/agent-dashboard/remote-worker.py`; rendilo leggibile dall’utente SSH. Crea `/etc/agent-dashboard/remote-roots` con le radici dei repository che il worker può aprire, separate da `:`. Il percorso di lavoro che il server invia deve esistere anche sul client e ricadere in una di queste radici: usa repository e worktree condivisi/montati con lo stesso percorso assoluto sulle due macchine.

La chiave privata si trova solo nel file indicato da `AGENT_SSH_KEY_FILE`; la chiave pubblica va autorizzata sul client. Gli alias devono comparire sia in `AGENT_SSH_HOSTS` sia nelle impostazioni della dashboard (`Impostazioni → Alias SSH autorizzati`). Le chiavi host verificate sono in `docker/known_hosts`. Poi assegna a un compito l’esecutore `cli:codex@alias` o `cli:claude@alias`. Un client spento o non raggiungibile lascia il compito in pausa; la coda riprova al controllo successivo.

## Aggiornamenti, backup e migrazione

Per aggiornare, salva prima i dati, aggiorna il codice e ricrea il servizio:

```sh
docker compose down
docker compose up -d --build
```

Il volume `agent-data` contiene compiti, log, revisioni, `STATO.md`, impostazioni, JSON e worktree. Backup completo:

```sh
docker compose stop
docker run --rm -v NOME_CARTELLA_agent-data:/data:ro -v "$PWD":/backup alpine \
  tar czf /backup/agent-data-$(date +%F).tgz -C /data .
docker compose start
```

Per trovare il nome effettivo del volume: `docker volume ls`. Conserva la chiave del gateway, la chiave SSH e `.env` separatamente dal backup del volume.

Per migrare i dati del PC, ferma la vecchia coda, crea un archivio della cartella `~/oneplus2/gemini` e copiane il contenuto in `/data` del volume, preservando sottocartelle e permessi. Un modo pratico è avviare temporaneamente un container Alpine con il volume e l’archivio montati, poi estrarlo in `/data`. Copia i repository desiderati in `AGENT_REPOS_DIR` (montato come `/workspace`) e configura `AGENT_PROJECT_ROOTS` con i percorsi nel container. Aggiorna anche i percorsi dei progetti fissati nelle impostazioni se erano assoluti sul vecchio PC.

## Porta, PIN e log

Il PIN serve anche per leggere, non solo per modificare; gli agenti non lo ricevono. Se monti in `/workspace` la cartella che contiene `.env` e `secrets/`, coprili (vedi `compose.example.yml`): gli agenti leggono tutto `/workspace`. Per cambiare porta o PIN modifica `AGENT_PORT` e `AGENT_DASH_PIN` in `.env`, poi esegui `docker compose up -d`. I log si leggono con `docker compose logs -f dashboard`; i log applicativi dettagliati sono anche in `agent-data/logs` se hai configurato un bind mount, oppure con `docker run` sul volume `agent-data`.

Il container usa la chiave gateway dal file segreto e la chiave SSH dal secret montato in sola lettura. Non passare chiavi nei compiti o negli argomenti dei comandi: non vengono scritte nell’immagine.

## Router delle CLI remote (Mistral Vibe compreso)

I compiti `cli:<nome>@<host>` girano via SSH sul client: `cli-run.sh` spedisce il compito a
`python3 /opt/agent-dashboard/remote-worker.py` (stesso path su ogni client), che esegue la CLI
localmente. CLI supportate (`ALLOWED` di remote-worker.py): `claude`, `vibe` (Mistral Vibe, fork di
Claude Code: stessa forma `vibe -p --output-format stream-json`), `codex`, `gemini`. Se l'host non
risponde, il compito va in pausa (marker `logs/<task>.remote-paused`, exit 75) e la coda lo ritenta.
In locale: `cli:vibe` richiede solo `command -v vibe`. L'aggiornamento del worker sul client è:
`scp remote-worker.py <host>:/opt/agent-dashboard/`.

## Chiave FreeLLMAPI

La chiave del gateway (endpoint in abbonamento, es. `https://llm.example.lan/v1`) non si stampa mai e non
finisce nei compiti. Catena di lettura, in ordine di uso:

1. **Nel container**: secret Compose `llm_api_key` montato in `/run/secrets/llm_api_key`, con
   `AGENT_API_KEY_FILE=/run/secrets/llm_api_key` nell'ambiente (compose.yml). Il bind deve essere
   leggibile dall'utente del container (chown 1000:1000, 0400).
2. **Fuori container**: env `AGENT_API_KEY`, poi keyring `llm` (`~/.config/agent-keys/keys.json`,
   funzioni `api_secret()` di dashboard.py e `api_key()` di agent.py), poi
   `AGENT_API_KEY_FILE`/`AGENT_API_KEY_PATH`, infine `~/.config/agent-keys/llm.key`.

La pagina Impostazioni (campo "chiave FreeLLMAPI") salva nel keyring e ogni componente passa da
`api_secret()`/`api_key()`: nessuna copia separata. Se la dashboard nel container non vede la chiave,
controlla il secret (`docker exec <container> sh -c 'test -s /run/secrets/llm_api_key && echo ok'`)
e i permessi del bind mount, mai il contenuto.

## Banco dei telefoni (facoltativo)

`redev.py` gira sul server, fuori dal contenitore, con un utente proprio: è l'unico che può aprire i dispositivi USB e fa
solo letture. La dashboard gli parla con un socket. Un telefono appartiene al banco quando udev dà a quell'utente il
permesso di scrivere sul suo nodo in `/dev/bus/usb`.

```sh
useradd --system --create-home redev                       # servono anche adb, fastboot, usbutils
install -d -o redev -g redev -m 0755 /srv/redev && install -d -o redev -g agent -m 0750 /srv/redev/run
install -D -m 0755 -t /usr/local/lib/redev redev.py readings.py    # non dalla cartella che gli agenti possono modificare
install -m 0644 docker/redev.service /etc/systemd/system/ && systemctl enable --now redev
```

Poi monta `/srv/redev/run` in `/run/redev` (riga commentata in `compose.example.yml`).
