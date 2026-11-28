#!/usr/bin/env bash
set -euo pipefail

usage() {
  printf '%s\n' 'Usage: sudo bash deploy/install.sh --admin-domain admin.example.org --brief-domain example.org'
}

fail() {
  printf 'AI-Signal: %s\n' "$*" >&2
  exit 1
}

admin_domain=
brief_domain=
while (($#)); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --admin-domain|--brief-domain)
      (($# >= 2)) && [[ -n "$2" && "$2" != --* ]] || fail "Missing value for $1."
      case "$1" in
        --admin-domain) [[ -z "$admin_domain" ]] || fail 'Specify --admin-domain once.'; admin_domain=${2,,} ;;
        --brief-domain) [[ -z "$brief_domain" ]] || fail 'Specify --brief-domain once.'; brief_domain=${2,,} ;;
      esac
      shift 2
      ;;
    *) fail "Unknown option: $1. Use --help for usage." ;;
  esac
done

export LC_ALL=C.UTF-8
domain_pattern='^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$'
for domain in "$admin_domain" "$brief_domain"; do
  [[ ${#domain} -le 253 && "$domain" =~ $domain_pattern ]] || fail 'Supply each domain as a DNS name without a scheme or port.'
done
[[ "$admin_domain" != "$brief_domain" ]] || fail 'Use different management and brief domains.'
((EUID == 0)) || fail 'Run this installer with sudo.'
[[ -d /run/systemd/system ]] || fail 'A running systemd instance is required.'
for command in python3 curl getent groupadd useradd runuser flock systemd-analyze systemd-tmpfiles systemctl timedatectl; do
  command -v "$command" >/dev/null || fail "Required command not found: $command."
done
python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 12))' || fail 'Python 3.12 or newer is required.'

project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
[[ "$project" == /opt/aisignal && -f "$project/backend/pyproject.toml" ]] || fail 'Place the source checkout at /opt/aisignal before running this installer.'
if [[ ! -x "$project/.venv/bin/python" || ! -f "$project/.venv/pyvenv.cfg" ]]; then
  python3 -c 'import ensurepip, venv' 2>/dev/null || fail 'Install your distribution’s Python venv package before retrying.'
fi

umask 077
exec 9>/run/aisignal-install.lock
flock -n 9 || fail 'Another AI-Signal installation is in progress.'

service=aisignal-workbench.service
unit=/etc/systemd/system/$service
tmpfiles=/etc/tmpfiles.d/aisignal-workbench.conf
config=/etc/aisignal
state=/var/lib/aisignal
auth_dir=$state/auth
auth_db=$auth_dir/auth.sqlite3
release=/srv/aisignal-release
socket_dir=/run/aisignal-workbench
python=$project/.venv/bin/python

scratch=$(mktemp -d)
trap 'rm -f -- "$scratch/$service" "$scratch/aisignal-workbench.conf" "$scratch/Caddyfile.host" "$scratch/Caddyfile.docker"; rmdir -- "$scratch"' EXIT
sed -e 's/\r$//' -e "s/manage\.example\.org/$admin_domain/g" "$project/deploy/$service" > "$scratch/$service"
printf '%s\n' "d $socket_dir 0750 aisignal aisignal-proxy -" > "$scratch/aisignal-workbench.conf"
sed -e 's/\r$//' -e "s/manage\.example\.org/$admin_domain/g" -e "s/brief\.example\.org/$brief_domain/g" \
  "$project/deploy/Caddyfile.example" > "$scratch/Caddyfile.docker"
sed "s|root \* /srv/aisignal-public|root * $release/aisignal-public|" "$scratch/Caddyfile.docker" > "$scratch/Caddyfile.host"

check_config() {
  local current=$1 expected=$2
  [[ ! -L "$current" ]] || fail "Existing configuration is a symbolic link: $current."
  if [[ -e "$current" ]]; then
    [[ -f "$current" ]] && cmp -s <(sed 's/\r$//' "$current") "$expected" \
      || fail "Existing configuration differs: $current. Keep it and use the maintenance steps in deploy/WORKBENCH_AUTH.md."
  fi
}

for directory in "$config" "$state" "$auth_dir" "$state/brief" "$release" "$release/aisignal-public" "$release/.aisignal-public-staging" "$socket_dir" "$project/.venv"; do
  [[ ! -L "$directory" ]] || fail "Installation path is a symbolic link: $directory."
done
check_config "$unit" "$scratch/$service"
check_config "$tmpfiles" "$scratch/aisignal-workbench.conf"
check_config "$config/Caddyfile.host" "$scratch/Caddyfile.host"
check_config "$config/Caddyfile.docker" "$scratch/Caddyfile.docker"
[[ ! -L "$auth_db" ]] || fail 'The authentication database is a symbolic link.'
if [[ ! -e "$auth_db" ]]; then
  [[ -t 0 && -t 1 ]] || fail 'First-time administrator setup requires an interactive terminal.'
  [[ "$(timedatectl show -p NTPSynchronized --value)" == yes ]] || fail 'Synchronize the server clock before enrolling the authenticator.'
fi

getent group aisignal-proxy >/dev/null || groupadd --system aisignal-proxy
if ! getent passwd aisignal >/dev/null; then
  useradd --system --gid aisignal-proxy --home-dir "$state" --no-create-home --shell /usr/sbin/nologin aisignal
fi
[[ "$(id -u aisignal)" != 0 && "$(id -gn aisignal)" == aisignal-proxy ]] || fail 'The aisignal account must use the aisignal-proxy group and a non-root UID.'
install -d -o aisignal -g aisignal-proxy -m 0700 "$state" "$auth_dir" "$state/brief"
install -d -o root -g root -m 0755 "$release" "$config"
install -d -o aisignal -g aisignal-proxy -m 0755 "$release/aisignal-public"
install -d -o aisignal -g aisignal-proxy -m 0700 "$release/.aisignal-public-staging"

cd -- "$project"
(
  umask 022
  if [[ ! -x "$python" || ! -f .venv/pyvenv.cfg ]]; then
    python3 -m venv .venv || fail 'Could not create the virtual environment. Install your distribution’s Python venv package and retry.'
  fi
  "$python" -m pip --version >/dev/null || "$python" -m ensurepip --upgrade
  "$python" -m pip install -e './backend[workbench]'
  "$python" -m pip check
)

runuser -u aisignal -- "$python" - "$auth_dir" <<'PY'
import base64
import os
import sys
from pathlib import Path

from cryptography.fernet import Fernet

from ai_signal.auth import Auth, AuthError, private_key

directory = Path(sys.argv[1])
auth_db = directory / "auth.sqlite3"
keys = [directory / name for name in ("totp.key", "session.key")]
if auth_db.exists() and any(not path.is_file() for path in keys):
    raise SystemExit("Authentication keys are missing. Restore both original keys before retrying.")

os.umask(0o077)
try:
    for path in keys:
        if not path.exists() and not path.is_symlink():
            with path.open("xb") as handle:
                handle.write(Fernet.generate_key())
        Fernet(private_key(path))
    seed_key, signing_key = (private_key(path) for path in keys)
    if base64.urlsafe_b64decode(seed_key) == base64.urlsafe_b64decode(signing_key):
        raise ValueError
    if auth_db.exists():
        Auth(auth_db, seed_key)
except (AuthError, OSError, ValueError):
    raise SystemExit("Authentication files are invalid or inaccessible. Check ownership, permissions and backups.")
PY
if [[ ! -e "$auth_db" ]]; then
  runuser -u aisignal -- "$python" -m ai_signal auth init --auth-db "$auth_db" --totp-key-file "$auth_dir/totp.key"
fi

for pair in "$unit:$scratch/$service" "$tmpfiles:$scratch/aisignal-workbench.conf" "$config/Caddyfile.host:$scratch/Caddyfile.host" "$config/Caddyfile.docker:$scratch/Caddyfile.docker"; do
  target=${pair%%:*}
  generated=${pair#*:}
  [[ -e "$target" ]] || install -o root -g root -m 0644 "$generated" "$target"
done
systemd-tmpfiles --create "$tmpfiles"
systemd-analyze verify "$unit"
systemctl daemon-reload
systemctl restart "$service"
ready=false
for attempt in {1..20}; do
  if curl --noproxy '*' --unix-socket "$socket_dir/workbench.sock" --fail --silent --max-time 2 \
      -H "Host: $admin_domain" -H 'X-Forwarded-Proto: https' -o /dev/null http://localhost/login; then
    ready=true
    break
  fi
  sleep 1
done
"$ready" || fail "Workbench failed its socket check. See journalctl -u $service."
systemctl enable "$service"

printf '\n%s\n' \
  "Workbench ready. Management: https://$admin_domain/" \
  "Public brief after the first publication: https://$brief_domain/" \
  "Caddy configuration: $config/Caddyfile.host (host) or $config/Caddyfile.docker (container)." \
  'Load the matching configuration in Caddy to open the HTTPS sites. See deploy/WORKBENCH_AUTH.md.'
