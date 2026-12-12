#!/usr/bin/env bash
# Base setup INSIDE the container. Non-interactive and idempotent; safe to
# re-run. Interactive steps (Tailscale login, keys) live in xbm-configure.
#
# Layout
#   /opt/xbm/repo                 git checkout (source of truth)
#   /opt/xbm/releases/<sha>/venv  one immutable venv per commit
#   /opt/xbm/current -> releases/<sha>   atomic switch; rollback = repoint
#   /etc/xbm/xbm.env              config + secrets (0640 root:xbm)
#   /var/lib/xbm                  database, backups, model cache, OAuth state
set -euo pipefail
umask 022  # code/venvs must be readable by the service user; secrets get explicit modes
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin  # pct exec / lxc-attach give a minimal PATH
export DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8 LANG=C.UTF-8

REPO=/opt/xbm/repo
log() { printf '\033[1;32m[xbm-setup]\033[0m %s\n' "$*"; }

[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
[[ -d $REPO/.git ]] || { echo "missing $REPO" >&2; exit 1; }
SHA="$(git -C "$REPO" rev-parse --short=12 HEAD)"

log "OS packages"
apt-get -qq update
apt-get -qq install -y --no-install-recommends \
  python3 python3-venv sqlite3 git curl ca-certificates jq gnupg unattended-upgrades apt-listchanges >/dev/null
# security updates only, applied automatically; no automatic reboots
cat >/etc/apt/apt.conf.d/52xbm-unattended <<'EOF'
Unattended-Upgrade::Origins-Pattern { "origin=Debian,codename=${distro_codename}-security,label=Debian-Security"; };
Unattended-Upgrade::Automatic-Reboot "false";
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=200M\n' >/etc/systemd/journald.conf.d/xbm.conf
systemctl restart systemd-journald

log "service user and directories"
id xbm >/dev/null 2>&1 || useradd --system --home-dir /var/lib/xbm --shell /usr/sbin/nologin xbm
install -d -o xbm -g xbm -m 0750 /var/lib/xbm /var/lib/xbm/backups /var/lib/xbm/models /var/lib/xbm/fastmcp /var/lib/xbm/locks
install -d -o root -g xbm -m 0750 /etc/xbm
if [[ ! -f /etc/xbm/xbm.env ]]; then
  cat >/etc/xbm/xbm.env <<EOF
# xbm configuration. Managed by xbm-configure; safe to edit by hand.
# Values are single-quoted; restart with: systemctl restart xbm-server
XBM_DATA_DIR='/var/lib/xbm'
XBM_PUBLIC_URL='http://localhost:8765'
XBM_JWT_SIGNING_KEY='$(head -c 48 /dev/urandom | base64 | tr -d '/+=\n')'
EOF
  chown root:xbm /etc/xbm/xbm.env
  chmod 0640 /etc/xbm/xbm.env
fi

if ! grep -q '^XBM_SCOUT_FEED_KEY=' /etc/xbm/xbm.env; then
  printf "XBM_SCOUT_FEED_KEY='%s'\n" "$(head -c 32 /dev/urandom | base64 | tr -d '/+=\n')" >>/etc/xbm/xbm.env
fi

log "release $SHA"
REL=/opt/xbm/releases/$SHA
install -d -m 0755 /opt/xbm /opt/xbm/releases && chmod 0755 /opt/xbm /opt/xbm/releases
if [[ ! -f $REL/.ok ]]; then
  rm -rf "$REL"
  mkdir -p "$REL"
  python3 -m venv "$REL/venv"
  "$REL/venv/bin/pip" install --quiet --upgrade pip
  # hash-pinned: exactly the dependency set the tests ran against
  "$REL/venv/bin/pip" install --quiet --require-hashes -r "$REPO/deploy/requirements.lock"
  "$REL/venv/bin/pip" install --quiet --no-deps "$REPO"
  git -C "$REPO" rev-parse HEAD >"$REL/COMMIT"
  touch "$REL/.ok"
fi
chmod -R go+rX "$REL"  # repair releases built under a restrictive umask
PREV="$(readlink -f /opt/xbm/current 2>/dev/null || true)"
ln -sfn "$REL" /opt/xbm/current.new && mv -T /opt/xbm/current.new /opt/xbm/current
[[ -n "$PREV" && "$PREV" != "$REL" ]] && echo "$PREV" >/opt/xbm/previous

log "helper commands and systemd units"
install -m 0755 "$REPO/deploy/bin/xbm" /usr/local/bin/xbm
install -m 0750 "$REPO/deploy/bin/xbm-configure" "$REPO/deploy/bin/xbm-update" "$REPO/deploy/bin/xbm-healthwatch" /usr/local/sbin/
install -m 0644 "$REPO"/deploy/systemd/*.service "$REPO"/deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload

log "database + embedding model (first run downloads ~450 MB)"
xbm init >/dev/null
xbm prefetch-model

log "Tailscale"
if ! command -v tailscale >/dev/null; then
  curl -fsSL https://tailscale.com/install.sh | sh >/dev/null
fi
# Unprivileged LXC has no /dev/net/tun; userspace networking is enough for Funnel
# (inbound HTTPS proxied to localhost) and needs no host-side changes.
if ! grep -q 'userspace-networking' /etc/default/tailscaled 2>/dev/null; then
  sed -i 's/^FLAGS=.*/FLAGS="--tun=userspace-networking"/' /etc/default/tailscaled
  grep -q '^FLAGS=' /etc/default/tailscaled || echo 'FLAGS="--tun=userspace-networking"' >>/etc/default/tailscaled
  systemctl restart tailscaled
fi
systemctl enable --quiet tailscaled

# keep the newest 3 releases (plus whatever current/previous point at)
keep="$(readlink -f /opt/xbm/current) $(cat /opt/xbm/previous 2>/dev/null || true)"
ls -1dt /opt/xbm/releases/*/ 2>/dev/null | tail -n +4 | while read -r d; do
  d="${d%/}"; [[ " $keep " == *" $d "* ]] || rm -rf "$d"
done

if systemctl is-enabled --quiet xbm-server 2>/dev/null; then
  log "restarting running services on new release"
  systemctl restart xbm-server
fi
log "base setup complete ($SHA)"
