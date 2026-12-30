# agent-dashboard

[English](README.md)

Un piccolo sistema, con poche dipendenze, per far lavorare **tanti LLM economici come
agenti con strumenti** su una coda di compiti in Markdown, tenerli onesti e guardarli
lavorare dal browser.

![Un compito: i passi dell'agente, la risposta, la revisione](docs/img/task.webp)

![Un telefono: stato, riavvio, scheda e letture](docs/img/phone.webp)

*Dati di esempio.*

- `agent.py`: esegue un compito con qualsiasi API chat compatibile OpenAI. Il modello
  ha cinque strumenti: `list_dir`, `read_file`, `grep`, `write_file` (solo dentro la
  cartella dati) e `run` (un comando shell in una sandbox bubblewrap di sola lettura,
  senza rete).
- `queue.sh`: esegue tutti i compiti non ancora fatti, N alla volta, e avvia la dashboard.
- `dashboard.py`: una pagina web (computer e cellulare) con la lista dei compiti, la
  "conversazione" di ognuno (messaggi del modello, strumenti usati, richiami del
  runner, revisione), i report e una casella per mandare una correzione o creare un
  compito nuovo.
- `keyring/`: un posto unico per le chiavi API (`~/.config/agent-keys/keys.json`, permessi 600).

## Cosa tiene onesti gli agenti

- **Controllo della provenienza**: ogni valore in un report (indirizzi, `file:riga`,
  numeri esadecimali) deve comparire nell'output di qualche strumento di quella
  esecuzione; altrimenti il modello deve rileggere o scrivere "non verificato".
- **Revisione da un modello migliore**: alla fine di un compito, un modello più in alto
  nella lista (`model-limits.json` → `prefer`) di quello che ha fatto più passi
  ricontrolla il report sui sorgenti e scrive `review/<compito>.md` con
  `VERDETTO: OK / CORRETTO / SCARTATO`. Se il modello era già il migliore, la revisione
  resta a una persona (o a un assistente più forte) come `review/<compito>.claude.md`.
- **Budget di token**: un registro condiviso tiene tutti gli agenti insieme sotto un
  tetto di token al minuto (`AGENT_TPM_LIMIT`) e ogni modello sotto i suoi limiti
  (imparati dagli errori 429).

## Installazione su Proxmox, un comando

Sul server Proxmox, come root:

```bash
curl -fsSL https://raw.githubusercontent.com/luvingiane/agent-dashboard/main/lxc.sh | bash -s -- --gateway https://il-tuo-gateway/v1
```

Crea una LXC Debian 13 nuova con dashboard, coda e agenti, e non tocca quelle esistenti. La LXC è chiusa: non privilegiata,
root senza password, SSH spento, PIN casuale, aggiornamenti automatici. Dalla tua rete si apre solo la porta 8765; gli agenti
raggiungono Internet e il gateway, non la rete di casa. Con `--telefoni` riceve anche i telefoni USB. Le opzioni sono in cima a `lxc.sh`.

## Avvio rapido

```bash
export AGENT_API_URL=http://127.0.0.1:8080/v1/chat/completions   # il tuo gateway
python3 -c 'from keyring import keyring; keyring.set_key("llm", "LA-TUA-CHIAVE")'
export AGENT_WORKDIR=~/mio-progetto AGENT_DATA=~/mio-progetto/agents
mkdir -p $AGENT_DATA/tasks
cat > $AGENT_DATA/tasks/01-primo.md <<'EOF'
# Compito 1 — elenca i TODO, max 10 passi
Scrivi `~/mio-progetto/agents/todo-01.md`: ogni TODO in ~/mio-progetto con file:riga.
EOF
bash queue.sh 2          # 2 agenti alla volta; dashboard su http://127.0.0.1:8765
```

Facoltativo `AGENT_PROMPT` (o `$AGENT_DATA/prompt.md`): note sul progetto aggiunte al
prompt di sistema (sorgenti, regole, cosa non toccare).

## File nella cartella dati

| Percorso | Cosa |
|----------|------|
| `tasks/NN-nome.md` | un compito per file (il numero è l'id) |
| `STATO.md` | righe `FATTO NN`: compiti finiti |
| `logs/NN-nome.jsonl` | il log del runner: una riga per passo (ora, modello, token, messaggio, strumento) |
| `logs/NN-nome.out` | stdout/stderr dell'esecuzione |
| `review/` | revisioni |
| `logs/tokens.ledger` | budget di token condiviso |

## Requisiti

Python 3.10+, `requests`, `bubblewrap` (`bwrap`) e `ripgrep` (`rg`) per gli strumenti.
Linux.

## Licenza

GPL-3.0: `LICENSE`.
