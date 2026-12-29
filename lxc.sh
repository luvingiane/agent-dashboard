#!/usr/bin/env bash
# lxc.sh — agent-dashboard in una LXC Proxmox nuova e chiusa, con un comando solo. Da lanciare sul server Proxmox, come root:
#
#   curl -fsSL https://raw.githubusercontent.com/luvingiane/agent-dashboard/main/lxc.sh | bash -s -- [opzioni]
#
#   --gateway URL     gateway LLM compatibile OpenAI, fino a /v1 (altrimenti quello di .env.example)
#   --chiave FILE     file con la chiave del gateway (altrimenti la chiede; vuota = la metti dopo dalla pagina)
#   --ca FILE         certificato della tua autorità, se il gateway ne usa una privata
#   --lan CIDR,...    chi può aprire la pagina (predefinito: la rete della LXC)
#   --telefoni        dà alla LXC i telefoni USB che si collegano da qui in poi
#   --id N  --nome H  --storage S  --bridge B  --ip CIDR,gw=IP  --disco GB  --core N  --ram MB
#   --ramo R          ramo da installare; --bundle FILE usa un "git bundle" invece di GitHub
#
# Chiusa vuol dire: LXC non privilegiata, senza password né SSH (si entra con "pct enter"), entra solo la porta della pagina
# e solo dalla tua rete, gli agenti non raggiungono la rete di casa tranne il gateway, PIN casuale, aggiornamenti automatici.
set -euo pipefail

main() {
ID="" NAME=agenti STORAGE="" BRIDGE=vmbr0 IP=dhcp DISK=32 CORES=4 RAM=4096 GATEWAY="" KEY="" CA="" LAN="" PHONES=0 BRANCH=main BUNDLE=""
REPO=https://github.com/luvingiane/agent-dashboard
die() { echo "lxc.sh: ERRORE: $*" >&2; exit 1; }
say() { printf '\n==> %s\n' "$*"; }
while [ $# -gt 0 ]; do
  [ "$1" = --telefoni ] && { PHONES=1; shift; continue; }
  [ $# -ge 2 ] || die "$1 senza valore o non riconosciuto"
  case "$1" in
    --id) ID=$2 ;; --nome) NAME=$2 ;; --storage) STORAGE=$2 ;; --bridge) BRIDGE=$2 ;; --ip) IP=$2 ;; --disco) DISK=$2 ;;
    --core) CORES=$2 ;; --ram) RAM=$2 ;; --gateway) GATEWAY=${2%/} ;; --chiave) KEY=$2 ;; --ca) CA=$2 ;; --lan) LAN=$2 ;;
    --ramo) BRANCH=$2 ;; --bundle) BUNDLE=$2 ;; *) die "opzione non riconosciuta: $1" ;;
  esac
  shift 2
done

# --- controlli, prima di creare qualcosa
[ "$(id -u)" = 0 ] && command -v pct >/dev/null || die "va lanciato come root sul server Proxmox"
[ -n "$ID" ] || ID=$(pvesh get /cluster/nextid)
[[ $ID =~ ^[0-9]+$ ]] || die "--id non è un numero"
! pct status "$ID" >/dev/null 2>&1 && ! qm status "$ID" >/dev/null 2>&1 || die "l'id $ID è già usato: non tocco quello che esiste"
[[ -z $GATEWAY || $GATEWAY =~ ^https?://[A-Za-z0-9.:/_-]+$ ]] || die "--gateway non è un indirizzo valido"
[[ $LAN =~ ^[0-9./,]*$ ]] || die "--lan vuole reti come 192.168.1.0/24, separate da virgola"
for f in "$KEY" "$CA" "$BUNDLE"; do [ -z "$f" ] || [ -s "$f" ] || die "file mancante o vuoto: $f"; done
[ $PHONES = 0 ] || [ ! -e /etc/udev/rules.d/90-redev.rules ] || die "i telefoni USB sono già dati a un'altra LXC (/etc/udev/rules.d/90-redev.rules)"
[ -n "$STORAGE" ] || STORAGE=$(pvesm status --content rootdir | awk 'NR>1 && $3=="active"{print $1; exit}')
[ -n "$STORAGE" ] || die "nessuno storage per le LXC: indicalo con --storage"
TMP=$(mktemp -d); chmod 700 "$TMP"; trap 'rm -rf "$TMP"' EXIT
if [ -n "$KEY" ]; then tr -d '\r\n' < "$KEY" > "$TMP/key"
elif { : > /dev/tty; } 2>/dev/null; then read -rsp "Chiave del gateway LLM (Invio per metterla dopo): " k < /dev/tty; echo; printf %s "$k" > "$TMP/key"; unset k
else : > "$TMP/key"; fi

# --- la LXC
say "creo la LXC $ID ($NAME) su $STORAGE"
pveam update >/dev/null || true
TPL=$(pveam available --section system | awk '$2 ~ /^debian-13-standard_/{print $2}' | sort -V | tail -1)
TS=$(pvesm status --content vztmpl | awk 'NR>1 && $3=="active"{print $1; exit}')
[ -n "$TPL" ] && [ -n "$TS" ] || die "modello Debian 13 o storage per i modelli non trovato"
pveam list "$TS" | grep -q "$TPL" || pveam download "$TS" "$TPL" >/dev/null
NET="name=eth0,bridge=$BRIDGE,ip=$IP"
pct create "$ID" "$TS:vztmpl/$TPL" --hostname "$NAME" --unprivileged 1 --features nesting=1,keyctl=1 --rootfs "$STORAGE:$DISK" \
  --cores "$CORES" --memory "$RAM" --swap 1024 --net0 "$NET" --onboot 1 --ostype debian --tags agents >/dev/null
trap 'rc=$?; rm -rf "$TMP"; [ $rc = 0 ] || echo "lxc.sh: non finito. Per togliere la LXC a metà: pct stop $ID; pct destroy $ID" >&2' EXIT
[ $PHONES = 0 ] || phones_host
pct start "$ID"
for _ in $(seq 60); do pct exec "$ID" -- getent ahostsv4 deb.debian.org >/dev/null 2>&1 && break; sleep 1; done

# --- dentro
inside > "$TMP/inside.sh"
pct push "$ID" "$TMP/inside.sh" /root/inside.sh; pct push "$ID" "$TMP/key" /root/key --perms 0400
[ -z "$CA" ] || pct push "$ID" "$CA" /root/ca.pem
[ -z "$BUNDLE" ] || pct push "$ID" "$BUNDLE" /root/repo.bundle --perms 0644
pct exec "$ID" -- env LC_ALL=C.UTF-8 GATEWAY="$GATEWAY" LAN="$LAN" PHONES=$PHONES REPO="$REPO" BRANCH="$BRANCH" bash /root/inside.sh
ADDR=$(pct exec "$ID" -- hostname -I | awk '{print $1}')
cat <<END

Fatto. Pagina: http://$ADDR:8765
PIN:            pct exec $ID -- sed -n 's/^AGENT_DASH_PIN=//p' /srv/agents/agent-dashboard/.env
Entrare:        pct enter $ID
Per HTTPS mettile davanti il tuo proxy. Non aprire la porta su Internet.
END
}

# telefoni USB: solo quelli che si collegano dopo; ciò che è già attaccato al server, tastiere, mouse e hub restano fuori
phones_host() {
  local mine
  mine=$(cat /sys/bus/usb/devices/*/idVendor | sort -u | paste -sd'|')
  cat > /etc/udev/rules.d/90-redev.rules <<END
# agent-dashboard: i telefoni USB vanno alla LXC $ID, utente redev (1001 -> 101001). Esclusi i marchi già collegati al server.
SUBSYSTEM!="usb|tty|net", GOTO="redev_end"
ATTRS{idVendor}=="$mine", GOTO="redev_end"
SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{bDeviceClass}!="09", ENV{ID_USB_INTERFACES}!="*:03????:*", MODE="0660", RUN+="/bin/chown 101001:101001 \$devnode"
SUBSYSTEM=="tty", KERNEL=="ttyACM*|ttyUSB*", SUBSYSTEMS=="usb", RUN+="/usr/local/sbin/redev-tty"
SUBSYSTEM=="net", ACTION=="add", SUBSYSTEMS=="usb", RUN+="/usr/bin/systemctl --no-block start redev-net@\$name.service"
LABEL="redev_end"
END
  cat > /usr/local/sbin/redev-tty <<'END'
#!/bin/sh
n=/dev/redev/${DEVNAME##*/}
rm -f "$n"
[ "$ACTION" = remove ] && exit 0
mknod -m 0660 "$n" c "$MAJOR" "$MINOR" && chown 101001:101001 "$n"
END
  chmod 755 /usr/local/sbin/redev-tty
  cat > /etc/systemd/system/redev-net@.service <<END
[Unit]
Description=Sposta la rete USB %I nella LXC $ID

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'exec ip link set dev "%I" netns "\$(lxc-info -n $ID -pH)"'
END
  echo 'd /dev/redev 0755 root root' > /etc/tmpfiles.d/redev.conf; systemd-tmpfiles --create /etc/tmpfiles.d/redev.conf
  systemctl daemon-reload; udevadm control --reload
  cat >> "/etc/pve/lxc/$ID.conf" <<'END'
lxc.cgroup2.devices.allow: c 189:* rwm
lxc.cgroup2.devices.allow: c 166:* rwm
lxc.cgroup2.devices.allow: c 188:* rwm
lxc.mount.entry: /dev/bus/usb dev/bus/usb none bind,optional,create=dir 0 0
lxc.mount.entry: /dev/redev dev/redev none bind,optional,create=dir 0 0
END
}

inside() { cat <<'INSIDE'
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
say() { printf '\n==> %s\n' "$*"; }
D=/srv/agents/agent-dashboard

say "pacchetti"
T="apt-daily.timer apt-daily-upgrade.timer"
systemctl stop $T apt-daily.service apt-daily-upgrade.service 2>/dev/null || true	# at first boot they hold the apt lock
apt-get -qq update; apt-get -qq -y full-upgrade >/dev/null
apt-get -qq -y install docker.io docker-buildx docker-compose git nftables curl ca-certificates openssh-client unattended-upgrades python3 >/dev/null
printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' > /etc/apt/apt.conf.d/20auto-upgrades
passwd -ql root
systemctl disable -q --now ssh.service ssh.socket postfix.service 2>/dev/null || true

say "firewall"
[ -n "$LAN" ] || LAN=$(ip -4 route show dev eth0 proto kernel | awk '{print $1; exit}')
cat > /etc/agent-firewall.nft <<END
# chi apre la pagina: "lan". Cosa raggiungono gli agenti nella rete di casa: "casa_ok" (il gateway, aggiunto all'avvio;
# aggiungi qui i computer con le CLI via SSH, poi: systemctl restart agent-firewall)
table inet agenti
delete table inet agenti
table inet agenti {
	set lan { type ipv4_addr; flags interval; elements = { $LAN } }
	set casa { type ipv4_addr; flags interval; elements = { 10.0.0.0/8, 100.64.0.0/10, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16 } }
	set casa_ok { type ipv4_addr; }
	chain input {
		type filter hook input priority -10; policy drop;
		iifname "lo" accept
		ct state established,related accept
		meta l4proto { icmp, ipv6-icmp } accept
		udp sport 67 udp dport 68 accept
	}
	chain forward {
		type filter hook forward priority -10; policy drop;
		ct state established,related accept
		iifname "eth0" ip saddr @lan ct original proto-dst 8765 accept
		oifname "eth0" ip daddr @casa_ok accept
		oifname "eth0" meta l4proto { tcp, udp } th dport 53 accept
		oifname "eth0" ip daddr @casa drop
		oifname "eth0" meta nfproto ipv4 accept
	}
}
END
cat > /usr/local/sbin/agent-firewall <<'END'
#!/bin/sh
# prima le regole, poi il gateway: se il nome non si risolve resta tutto chiuso e systemd riprova
set -eu
nft -f /etc/agent-firewall.nft
h=$(sed -n 's#^AGENT_API_URL=https\{0,1\}://\([^/:]*\).*#\1#p' /srv/agents/agent-dashboard/.env)
ips=$(getent ahostsv4 "$h" | awk '{print $1}' | sort -u | paste -sd,)
[ -n "$ips" ]
nft add element inet agenti casa_ok "{ $ips }"
END
chmod 755 /usr/local/sbin/agent-firewall
cat > /etc/systemd/system/agent-firewall.service <<'END'
[Unit]
Description=Firewall della LXC degli agenti
Wants=network-online.target
After=network-online.target nftables.service
Before=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/agent-firewall
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
END

say "agent-dashboard"
useradd -m -u 1000 -s /bin/bash agent
install -d -o agent -g agent /srv/agents /srv/agents/workspace
src=$REPO; [ ! -f /root/repo.bundle ] || src=/root/repo.bundle
if [ "$src" = "$REPO" ]; then git clone -q --branch "$BRANCH" "$src" $D; else chmod 755 /root; git clone -q --branch "$BRANCH" "$src" $D; chmod 700 /root; git -C $D remote set-url origin "$REPO"; fi
cd $D
cp .env.example .env
sed -i -e "s#^AGENT_REPOS_DIR=.*#AGENT_REPOS_DIR=/srv/agents/workspace#" -e 's#^AGENT_SSH_HOSTS=.*#AGENT_SSH_HOSTS=#' .env
[ -z "$GATEWAY" ] || sed -i "s#^AGENT_API_URL=.*#AGENT_API_URL=${GATEWAY%/chat/completions}/chat/completions#" .env
install -d -m 700 secrets; mv /root/key secrets/llm_api_key
{ echo "services:"; echo "  dashboard:"
  [ ! -f /root/ca.pem ] || printf '    environment:\n      REQUESTS_CA_BUNDLE: /etc/agent-ca.pem\n      SSL_CERT_FILE: /etc/agent-ca.pem\n'
  printf '    pids_limit: 1024\n'
  if [ -f /root/ca.pem ] || [ "$PHONES" = 1 ]; then echo '    volumes:'; fi
  [ ! -f /root/ca.pem ] || echo '      - ./secrets/ca-bundle.pem:/etc/agent-ca.pem:ro'
  [ "$PHONES" = 0 ] || echo '      - /srv/redev/run:/run/redev'; } > compose.override.yml
[ ! -f /root/ca.pem ] || { cat /etc/ssl/certs/ca-certificates.crt /root/ca.pem > secrets/ca-bundle.pem; rm /root/ca.pem; }
systemctl daemon-reload; systemctl enable -q agent-firewall
systemctl start agent-firewall || echo "ATTENZIONE: il nome del gateway non si risolve; il firewall riprova ogni 10 secondi"

if [ "$PHONES" = 1 ]; then
  say "telefoni"
  apt-get -qq -y install adb fastboot usbutils >/dev/null
  useradd -u 1001 --create-home redev
  install -d -o redev -g redev -m 0755 /srv/redev; install -d -o redev -g agent -m 0750 /srv/redev/run
  install -D -m 0755 -t /usr/local/lib/redev redev.py readings.py
  install -m 0644 docker/redev.service /etc/systemd/system/
  # il cavo del telefono: solo il collegamento diretto con redev, mai rotte, DNS o la rete di casa
  cat > /etc/systemd/network/50-redev.network <<'END'
[Match]
Name=enx* enp* usb*

[Link]
RequiredForOnline=no

[Network]
DHCP=ipv4
IPv6AcceptRA=no

[DHCPv4]
UseRoutes=no
UseGateway=no
UseDNS=no
UseNTP=no
UseHostname=no
END
  systemctl daemon-reload; systemctl enable -q --now systemd-networkd redev; networkctl reload
  systemctl disable -q systemd-networkd-wait-online.service	# it would hold the boot for two minutes: networkd only has the phones
fi

systemctl enable -q --now docker
./install.sh --no-cosmos
chown -R agent:agent $D; git config --system --add safe.directory $D
rm -f /root/repo.bundle /root/inside.sh
systemctl start $T
for _ in $(seq 30); do curl -fs -o /dev/null http://127.0.0.1:8765/ && break; sleep 1; done
curl -fs -o /dev/null http://127.0.0.1:8765/ || { echo "la pagina non risponde: docker compose -p agentdash logs" >&2; exit 1; }
INSIDE
}

main "$@"
