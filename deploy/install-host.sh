#!/usr/bin/env bash
# Run on the Proxmox HOST (node shell). Creates an unprivileged Debian 13 LXC
# for xbm and runs the in-container setup. Idempotent: re-running reuses the
# existing container (found by hostname) and just re-runs setup.
#
#   curl -fsSL https://raw.githubusercontent.com/<owner>/<repo>/main/deploy/install-host.sh | bash
#
# Overridable: XBM_REPO, XBM_REF, CT_STORAGE, CT_BRIDGE, CT_CORES, CT_MEM_MB, CT_DISK_GB
set -euo pipefail
export LC_ALL=C.UTF-8 LANG=C.UTF-8  # host locale vars leak into pct exec; the CT may lack them

XBM_REPO="${XBM_REPO:-https://github.com/jtreeder/x-bookmarks.git}"
XBM_REF="${XBM_REF:-main}"
CT_HOSTNAME="xbm"
CT_STORAGE="${CT_STORAGE:-local-lvm}"
CT_BRIDGE="${CT_BRIDGE:-vmbr0}"
CT_CORES="${CT_CORES:-2}"
CT_MEM_MB="${CT_MEM_MB:-3072}"
CT_DISK_GB="${CT_DISK_GB:-8}"

log() { printf '\033[1;36m[xbm-host]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[xbm-host] %s\033[0m\n' "$*" >&2; exit 1; }

command -v pct >/dev/null || die "run this on the Proxmox host"
pvesm status --storage "$CT_STORAGE" >/dev/null 2>&1 || die "storage '$CT_STORAGE' not found (set CT_STORAGE)"

# --- find or create the container -------------------------------------------
CTID="$(pct list | awk -v h="$CT_HOSTNAME" 'NR>1 && $NF==h {print $1; exit}')"
if [[ -z "$CTID" ]]; then
  log "updating template index"
  pveam update >/dev/null
  ARCH="$(dpkg --print-architecture)"  # amd64 on x86 hosts; never pick another arch's template
  TEMPLATE="$(pveam available --section system | awk -v a="_${ARCH}.tar" '/debian-13-standard/ && index($2, a) {print $2}' | sort -V | tail -1)"
  [[ -n "$TEMPLATE" ]] || die "no debian-13-standard template available"
  if ! pveam list local | grep -q "$TEMPLATE"; then
    log "downloading $TEMPLATE"
    pveam download local "$TEMPLATE"
  fi
  CTID="$(pvesh get /cluster/nextid)"
  log "creating CT $CTID ($CT_HOSTNAME): ${CT_CORES} cores, ${CT_MEM_MB} MB, ${CT_DISK_GB} GB on $CT_STORAGE"
  pct create "$CTID" "local:vztmpl/$TEMPLATE" \
    --hostname "$CT_HOSTNAME" \
    --unprivileged 1 \
    --features nesting=1 \
    --cores "$CT_CORES" --memory "$CT_MEM_MB" --swap 512 \
    --rootfs "$CT_STORAGE:$CT_DISK_GB" \
    --net0 "name=eth0,bridge=$CT_BRIDGE,ip=dhcp,firewall=0" \
    --onboot 1 --startup order=90,up=30 \
    --timezone host \
    --description "xbm: X bookmarks index + MCP server. Managed by install-host.sh. Repo: $XBM_REPO"
else
  log "reusing existing CT $CTID ($CT_HOSTNAME)"
fi

if [[ "$(pct status "$CTID" | awk '{print $2}')" != "running" ]]; then
  pct start "$CTID"
fi

log "waiting for network in CT $CTID"
for _ in $(seq 1 60); do
  if pct exec "$CTID" -- getent hosts deb.debian.org </dev/null >/dev/null 2>&1; then break; fi
  sleep 2
done
pct exec "$CTID" -- getent hosts deb.debian.org </dev/null >/dev/null || die "CT has no DNS/network"

# --- weekly vzdump of the whole CT (separate from the app's nightly DB backups)
if ! pvesh get /cluster/backup --output-format json 2>/dev/null | grep -q '"id":"xbm-weekly"'; then
  # prefer a backup store other than 'local' (same disk as the CT = little protection)
  BACKUP_STORAGE="$(pvesm status --content backup | awk 'NR>1 && $3=="active" && $1!="local" {print $1; exit}')"
  [[ -n "$BACKUP_STORAGE" ]] || BACKUP_STORAGE="$(pvesm status --content backup | awk 'NR>1 && $3=="active" {print $1; exit}')"
  if [[ -n "$BACKUP_STORAGE" ]]; then
    log "adding weekly vzdump job for CT $CTID -> $BACKUP_STORAGE (keep 4)"
    pvesh create /cluster/backup --id xbm-weekly --vmid "$CTID" --schedule "sun 04:30" \
      --storage "$BACKUP_STORAGE" --mode snapshot --compress zstd --prune-backups keep-last=4 \
      --enabled 1 --comment "xbm container" >/dev/null
  else
    log "no active backup storage found; skipping vzdump job (app still keeps nightly DB backups)"
  fi
fi

# --- in-container setup -------------------------------------------------------
# stdin is redirected from /dev/null for every pct exec: when this script is
# piped from curl, stdin is the rest of the script and must not be consumed.
log "fetching code into CT $CTID"
pct exec "$CTID" -- bash -c "apt-get -qq update && DEBIAN_FRONTEND=noninteractive apt-get -qq install -y git ca-certificates curl >/dev/null" </dev/null
pct exec "$CTID" -- bash -c "
  set -e
  if [ -d /opt/xbm/repo/.git ]; then
    git -C /opt/xbm/repo remote set-url origin '$XBM_REPO'
    git -C /opt/xbm/repo fetch --quiet --tags origin
  else
    mkdir -p /opt/xbm && git clone --quiet '$XBM_REPO' /opt/xbm/repo
  fi
  git -C /opt/xbm/repo checkout --quiet --detach 'origin/$XBM_REF' 2>/dev/null || git -C /opt/xbm/repo checkout --quiet --detach '$XBM_REF'
" </dev/null

log "running base setup inside CT $CTID (packages, venv, model download; a few minutes)"
pct exec "$CTID" -- bash /opt/xbm/repo/deploy/setup-ct.sh </dev/null

if [[ -t 1 && -r /dev/tty ]]; then
  log "starting interactive configuration (Tailscale, keys, X login)"
  lxc-attach -n "$CTID" -- /usr/local/sbin/xbm-configure </dev/tty >/dev/tty 2>&1 || true
else
  log "next: run  pct enter $CTID  and then  xbm-configure"
fi
log "container $CTID ready. Shell: pct enter $CTID   Status: pct exec $CTID -- xbm status"
