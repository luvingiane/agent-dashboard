#!/usr/bin/env bash
# install.sh — installa agent-dashboard sul server: Docker + sezione URL di Cosmos.
#
# Uso (dalla cartella del repository):
#   sudo ./install.sh [--server] [--no-cosmos] [--hostname agents.example.lan] [--target 127.0.0.1] [--port 8765]
#                     [--cosmos-url https://127.0.0.1] [--cosmos-user UTENTE] [--cosmos-pass PASSWORD]
#
# Le stesse opzioni valgono come variabili d'ambiente: COSMOS_HOSTNAME, COSMOS_TARGET,
# AGENT_PORT, COSMOS_URL, COSMOS_USER, COSMOS_PASS (la password di Cosmos solo via
# COSMOS_PASS, mai come argomento). --server aggiunge compose.server.yml (variante
# del server di casa: gateway e percorsi propri).
#
# Cosa fa, in ordine:
#   1. installa Docker Engine e il plugin compose se mancano (Debian/Ubuntu/CasaOS);
#   2. prepara .env, secrets/ e workspace/ senza sovrascrivere ciò che esiste;
#   3. genera la sezione URL di Cosmos (cosmos-route-<nome>.json) e, se ha le
#      credenziali, la crea anche via API di Cosmos (idempotente);
#   4. avvia lo stack con docker compose (progetto "agentdash").
#
# Non scrive mai chiavi o password nei file: la chiave del gateway resta in
# secrets/llm_api_key (chmod 0400) e le credenziali di Cosmos restano in memoria.
set -euo pipefail

cd "$(dirname "$0")"

PROJECT=agentdash
ROUTE_NAME=agent-dashboard
HOSTNAME=${COSMOS_HOSTNAME:-agents.example.lan}
TARGET_HOST=${COSMOS_TARGET:-127.0.0.1}
PORT=${AGENT_PORT:-8765}
TARGET="http://${TARGET_HOST}:${PORT}"
COSMOS_URL=${COSMOS_URL:-https://127.0.0.1}
COSMOS_USER=${COSMOS_USER:-}
COSMOS_PASS=${COSMOS_PASS:-}
SERVER_MODE=0
COSMOS=1

log() { printf '\n==> %s\n' "$*"; }
die() { echo "install.sh: ERRORE: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --server) SERVER_MODE=1 ;;
    --no-cosmos) COSMOS=0 ;;
    --hostname) [ $# -ge 2 ] || die "--hostname senza valore"; HOSTNAME=$2; shift ;;
    --target) [ $# -ge 2 ] || die "--target senza valore"; TARGET_HOST=$2; shift ;;
    --port) [ $# -ge 2 ] || die "--port senza valore"; PORT=$2; shift ;;
    --cosmos-url) [ $# -ge 2 ] || die "--cosmos-url senza valore"; COSMOS_URL=$2; shift ;;
    --cosmos-user) [ $# -ge 2 ] || die "--cosmos-user senza valore"; COSMOS_USER=$2; shift ;;
    --cosmos-pass) [ $# -ge 2 ] || die "--cosmos-pass senza valore"; COSMOS_PASS=$2; shift ;;
    *) echo "install.sh: argomento non riconosciuto: $1 (uso: --server --hostname H --target IP --port P --cosmos-url U --cosmos-user U --cosmos-pass P)" >&2; exit 2 ;;
  esac
  shift
done
TARGET="http://${TARGET_HOST}:${PORT}"
ROUTE_FILE="cosmos-route-${ROUTE_NAME}.json"

# --- 1. Docker ---------------------------------------------------------------
log "controllo Docker"
if ! command -v docker >/dev/null 2>&1; then
  command -v apt-get >/dev/null 2>&1 || die "Docker non installato e apt-get non trovato: installa Docker a mano (https://docs.docker.com/engine/install/)"
  echo "installo docker.io e docker-compose-plugin via apt (può volerci qualche minuto)"
  apt-get update
  # Debian lo chiama docker-compose, Ubuntu docker-compose-v2, il repository di Docker docker-compose-plugin
  DEBIAN_FRONTEND=noninteractive apt-get install -y docker.io
  for p in docker-compose-plugin docker-compose-v2 docker-compose; do DEBIAN_FRONTEND=noninteractive apt-get install -y "$p" && break; done
  systemctl enable --now docker
fi
docker ps >/dev/null 2>&1 || die "Docker non raggiungibile: esegui lo script come root (sudo) o aggiungi l'utente al gruppo docker"
if ! docker compose version >/dev/null 2>&1; then
  command -v apt-get >/dev/null 2>&1 && DEBIAN_FRONTEND=noninteractive apt-get install -y docker-compose-plugin
  docker compose version >/dev/null 2>&1 || die "il plugin 'docker compose' non è disponibile: installalo a mano (docker-compose-plugin)"
fi
echo "Docker OK: $(docker compose version 2>/dev/null || docker --version)"

# --- 2. .env, secrets, workspace ---------------------------------------------
log "preparo .env, secrets/ e workspace/"
if [ ! -f .env ]; then
  cp .env.example .env
  echo "creato .env da .env.example"
fi
if grep -q '^AGENT_DASH_PIN=CAMBIA' .env; then
  sed -i "s/^AGENT_DASH_PIN=.*/AGENT_DASH_PIN=$(od -An -N9 -tx1 /dev/urandom | tr -d ' \n')/" .env
  echo "PIN casuale scritto in .env (AGENT_DASH_PIN)"
fi
chmod 0600 .env
[ -f compose.yml ] || cp compose.example.yml compose.yml
mkdir -p secrets workspace
touch docker/ssh_config docker/known_hosts secrets/llm_api_key
[ -f secrets/ssh_key ] || ssh-keygen -q -t ed25519 -N '' -C agent-dashboard -f secrets/ssh_key
if [ ! -s secrets/llm_api_key ]; then
  echo "ATTENZIONE: manca secrets/llm_api_key (chiave del gateway LLM)."
  echo "  Crea il file con:  printf '%s' 'LA_TUA_CHIAVE' > secrets/llm_api_key && chmod 0400 secrets/llm_api_key"
  echo "  Senza chiave la dashboard parte lo stesso, ma gli agenti API non possono chiamare il gateway."
fi
chmod 0400 secrets/llm_api_key secrets/ssh_key 2>/dev/null || true
ids=$(sed -n 's/^AGENT_UID=//p' .env):$(sed -n 's/^AGENT_GID=//p' .env)	# the container user reads the secrets
[ "$(id -u)" != 0 ] || chown "$ids" secrets/llm_api_key secrets/ssh_key

if [ "$COSMOS" = 1 ]; then
# --- 3. Sezione URL di Cosmos -------------------------------------------------
log "genero la sezione URL di Cosmos (${HOSTNAME} -> ${TARGET})"
cat > "$ROUTE_FILE" <<EOF
{
  "Name": "${ROUTE_NAME}",
  "Description": "agent-dashboard: dashboard e coda agenti (reverse engineering OnePlus 2)",
  "UseHost": true,
  "Host": "${HOSTNAME}",
  "Target": "${TARGET}",
  "Mode": "PROXY",
  "AuthEnabled": false,
  "HideFromDashboard": false,
  "SmartShield": { "Enabled": false }
}
EOF
echo "scritto ${ROUTE_FILE}"

if [ -n "$COSMOS_USER" ] && [ -n "$COSMOS_PASS" ]; then
  log "creo la route in Cosmos via API (${COSMOS_URL})"
  JAR=$(mktemp)
  trap 'rm -f "$JAR"' EXIT
  LOGIN=$(curl -sk -m 15 -c "$JAR" -X POST "${COSMOS_URL}/cosmos/api/login" \
    -H 'Content-Type: application/json' \
    -d "{\"nickname\":\"${COSMOS_USER}\",\"password\":\"${COSMOS_PASS}\"}" || true)
  TOKEN=$(printf '%s' "$LOGIN" | python3 -c 'import json,sys
try: print(json.load(sys.stdin).get("token","") or "")
except Exception: print("")' 2>/dev/null || true)
  AUTH=(-b "$JAR")
  [ -n "$TOKEN" ] && AUTH+=(-H "Authorization: Bearer ${TOKEN}")
  if printf '%s' "$LOGIN" | grep -q '"status":"OK"'; then
    LIST=$(curl -sk -m 15 "${COSMOS_URL}/cosmos/api/routes" "${AUTH[@]}" || true)
    if printf '%s' "$LIST" | grep -q "\"Name\":\"${ROUTE_NAME}\""; then
      echo "la route '${ROUTE_NAME}' esiste già in Cosmos: non la ricreo"
    else
      RES=$(curl -sk -m 15 -X POST "${COSMOS_URL}/cosmos/api/routes" "${AUTH[@]}" \
        -H 'Content-Type: application/json' --data-binary "@${ROUTE_FILE}" || true)
      if printf '%s' "$RES" | grep -q '"status":"OK"'; then
        echo "route '${ROUTE_NAME}' creata in Cosmos: https://${HOSTNAME}/"
      else
        echo "creazione via API non riuscita: ${RES:-nessuna risposta}"
        echo "aggiungi la route a mano (vedi sotto)"
      fi
    fi
  else
    echo "login a Cosmos non riuscito: ${LOGIN:-nessuna risposta}"
    echo "aggiungi la route a mano (vedi sotto)"
  fi
  unset COSMOS_PASS
else
  echo "niente credenziali di Cosmos (COSMOS_USER/COSMOS_PASS): la route non viene creata via API."
fi

cat <<EOF

Sezione URL di Cosmos da aggiungere (file: ${ROUTE_FILE}):
  apri ${COSMOS_URL}/cosmos-ui/ , fai login, vai su "URL" (route) -> nuova route:
    Name:        ${ROUTE_NAME}
    Mode:        PROXY
    UseHost:     sì, Host: ${HOSTNAME}
    Target:      ${TARGET}
  (SmartShield spento: la dashboard fa polling dalla LAN e non deve essere limitata.)
  Con la route attiva la dashboard risponde su https://${HOSTNAME}/
EOF

fi

# --- 4. Avvio dello stack ------------------------------------------------------
COMPOSE_ARGS=(compose -p "$PROJECT" -f compose.yml)
[ ! -f compose.override.yml ] || COMPOSE_ARGS+=(-f compose.override.yml)
if [ "$SERVER_MODE" = 1 ]; then
  [ -f compose.server.yml ] || die "--server richiesto ma compose.server.yml non è in questa cartella"
  COMPOSE_ARGS+=(-f compose.server.yml)
fi
log "avvio lo stack (docker ${COMPOSE_ARGS[*]} up -d --build)"
docker "${COMPOSE_ARGS[@]}" up -d --build
docker "${COMPOSE_ARGS[@]}" ps

log "fatto"
LAN_IP=$(hostname -I 2>/dev/null | awk '{print $1}' || true)
[ -n "$LAN_IP" ] || LAN_IP=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}' || true)
[ -n "$LAN_IP" ] || LAN_IP=127.0.0.1
cat <<EOF

  Dashboard:      http://${LAN_IP}:${PORT}/
  Con la route:   https://${HOSTNAME}/
  Healthcheck:    curl -s http://127.0.0.1:${PORT}/api/pin
  Log:            docker ${COMPOSE_ARGS[*]} logs -f dashboard
  Dati (volume):  docker volume inspect ${PROJECT}_agent-data

  .env, secrets/ e workspace/ non vanno committati (sono in .dockerignore e .gitignore).
EOF
