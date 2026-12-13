#!/usr/bin/env bash
# Run only from a reviewed/trusted source checkout on a dedicated Linux host.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo 'Run with sudo (host operator only)' >&2; exit 1; }
ROOT=$(cd "$(dirname "$0")/.." && pwd)
DEST=/opt/universal-sandbox/control
MODE=docker; TUNNEL=0; MAINT_PORT=18775; MAINT_AUTH_PORT=18776; MAINT_KC_PORT=8786; HOST=; AUTH=; ZONE=; CALLBACK=https://chatgpt.com/connector_platform_oauth_redirect
while (($#)); do
  case "$1" in
    --stack-mode) MODE=$2; shift 2;;
    --main-tunnel) TUNNEL=1; shift;;
    --maintenance-host) HOST=$2; shift 2;;
    --auth-host) AUTH=$2; shift 2;;
    --factory-zone) ZONE=$2; shift 2;;
    --callback) CALLBACK=$2; shift 2;;
    --maint-port) MAINT_PORT=$2; shift 2;;
    --auth-port) MAINT_AUTH_PORT=$2; shift 2;;
    --kc-port) MAINT_KC_PORT=$2; shift 2;;
    *) echo "Unknown argument: $1" >&2; exit 1;;
  esac
done
[[ $MODE =~ ^(docker|gpu|kvm)$ ]] && [[ -n $HOST && -n $AUTH && -n $ZONE ]] || { echo 'Specify --stack-mode docker|gpu|kvm --maintenance-host HOST --auth-host HOST --factory-zone ZONE' >&2; exit 1; }
[[ -f "$ROOT/.env" && -f "$ROOT/deploy/realm.generated.json" ]] || { echo 'Run main scripts/setup.py first or retain V2 .env and realm' >&2; exit 1; }
[[ ! -e "$DEST" ]] || { echo 'Existing control plane; refuse overwrite. See operator update instructions.' >&2; exit 1; }
command -v docker >/dev/null; docker compose version; docker buildx version
if ! python3 -c "import venv" 2>/dev/null; then
  apt-get update; apt-get install -y python3-venv curl
fi
id sandbox-deploy >/dev/null 2>&1 || useradd --create-home --user-group --shell /usr/sbin/nologin sandbox-deploy
# Never add this account to docker or sudo. Docker is accessed only through the typed root broker.
if id -nG sandbox-deploy | grep -Eq '(^| )(docker|sudo|wheel)( |$)'; then echo 'sandbox-deploy must not be a privileged account' >&2; exit 1; fi

install -d -m 0755 /opt/universal-sandbox "$DEST"
# Copy reviewed source only; never sync arbitrary sandbox-written paths into this checkout.
for dir in gateway runner kvm maintenance scripts tests; do cp -a -- "$ROOT/$dir" "$DEST/$dir"; done
install -d -m 0755 "$DEST/deploy"
for file in auth-proxy.conf maintenance-auth-proxy.conf realm.generated.json; do
  install -m 0644 "$ROOT/deploy/$file" "$DEST/deploy/$file"
done
for file in factory-gpu.example.json factory-registry.example.json; do
  install -m 0644 "$ROOT/deploy/$file" "$DEST/deploy/$file"
done
# Enable the checkout's GPU profile only after setup:gpu has probed the hardware.
install -m 0644 "$DEST/deploy/factory-gpu.example.json" "$DEST/deploy/factory-gpu.json"
registry="$ROOT/deploy/factory-registry.json"
[[ ! -L $registry ]] || { echo "Operator profile must be a regular file: $registry" >&2; exit 1; }
[[ -f $registry ]] || registry="$DEST/deploy/factory-registry.example.json"
install -m 0644 "$registry" "$DEST/deploy/factory-registry.json"
for file in compose.yml compose.gpu.yml compose.kvm.yml compose.kvm.ssh.yml compose.maintenance-auth.yml .dockerignore requirements-test.txt mise.toml README.md README-v2.md README-FACTORY-GPU.md README-FACTORY-REGISTRY.md README-FACTORY-NETWORK.md README-FACTORY-RESILIENCE.md README-FACTORY-CGROUPS.md README-FACTORY-RESOURCES.md README-FACTORY-SOURCES.md README-FACTORY-DOCKER.md; do install -m 0644 "$ROOT/$file" "$DEST/$file"; done
install -m 0600 "$ROOT/.env" "$DEST/.env"
chown -R root:root "$DEST"; chmod -R go-w "$DEST"; chmod 0600 "$DEST/.env"
# Ensure generated realm can be read by container's unprivileged user.
chmod 0644 "$DEST/deploy/realm.generated.json"
python3 "$DEST/maintenance/setup.py" --root "$DEST" --maintenance-host "$HOST" --auth-host "$AUTH" --factory-zone "$ZONE" --callback "$CALLBACK" --maint-port "$MAINT_PORT" --auth-port "$MAINT_AUTH_PORT" --kc-port "$MAINT_KC_PORT"
python3 -m venv /opt/universal-sandbox/maintenance-venv
/opt/universal-sandbox/maintenance-venv/bin/pip install -r "$DEST/maintenance/requirements.txt"
install -d -m 0700 /var/lib/universal-sandbox-backups
install -d -m 0700 -o sandbox-deploy -g sandbox-deploy /var/lib/universal-sandbox-factory
install -d -m 0755 /etc/universal-sandbox /opt/universal-sandbox/factory-runtime
cat > /etc/universal-sandbox/admin.env <<CFG
STACK_DIR=$DEST
STACK_MODE=$MODE
STACK_TUNNEL=$TUNNEL
BACKUP_DIR=/var/lib/universal-sandbox-backups
ADMIN_SOCKET=/run/universal-sandbox-admin/admin.sock
CFG
chmod 0600 /etc/universal-sandbox/admin.env
# The factory service does not receive database, owner or bootstrap admin passwords.
install -m 0600 /dev/null /etc/universal-sandbox/factory.env
grep -E '^(MAINT_HOST|MAINT_PORT|FACTORY_ZONE|MAINT_ISSUER|MAINT_KC_LOCAL|CHATGPT_CALLBACK|FACTORY_PROVISIONER_SECRET|FACTORY_STATE|FACTORY_SOURCES_DIR|FACTORY_MAX_UPLOAD|FACTORY_MAX_EXPANDED|FACTORY_MAX_FILES|FACTORY_MEMORY|FACTORY_CPUS|FACTORY_PIDS)=' "$DEST/.maintenance.env" > /etc/universal-sandbox/factory.env
install -m 0644 "$DEST/maintenance/universal-sandbox-admin.service" /etc/systemd/system/
install -m 0644 "$DEST/maintenance/universal-sandbox-factory.service" /etc/systemd/system/
install -m 0644 "$DEST/maintenance/universal-sandbox-docker-broker.service" /etc/systemd/system/
install -d -m 0755 /etc/systemd/system/universal-sandbox-factory.service.d
install -m 0644 "$DEST/maintenance/docker-factory.conf" /etc/systemd/system/universal-sandbox-factory.service.d/zz-docker-backend.conf
printf '\nFACTORY_BACKEND=docker\n' >> "$DEST/.maintenance.env"
printf '\nFACTORY_BACKEND=docker\n' >> /etc/universal-sandbox/factory.env
install -m 0600 /dev/null /etc/universal-sandbox/docker-broker.json
"$DEST/../maintenance-venv/bin/python" - <<'PYCFG'
import json
from pathlib import Path
p=Path('/etc/universal-sandbox/factory.env')
cfg=dict(x.split('=',1) for x in p.read_text().splitlines() if '=' in x and not x.startswith('#'))
settings={k:cfg[k] for k in ('FACTORY_CPUS','FACTORY_MEMORY','FACTORY_PIDS','FACTORY_MAX_EXPANDED','FACTORY_MAX_FILES') if k in cfg}
Path('/etc/universal-sandbox/docker-broker.json').write_text(json.dumps({'settings':settings,'gpu_policy':'/opt/universal-sandbox/control/deploy/factory-gpu.json'}))
PYCFG

install -m 0644 "$DEST/maintenance/universal-sandbox-watchdog.service" "$DEST/maintenance/universal-sandbox-watchdog.timer" /etc/systemd/system/
# Separate auth stack; never stop it when rebuilding main gateway or runner.
docker compose --env-file "$DEST/.maintenance.env" -f "$DEST/compose.maintenance-auth.yml" up -d
systemctl daemon-reload
systemctl enable --now universal-sandbox-admin.service universal-sandbox-docker-broker.service universal-sandbox-factory.service
printf '\nMaintenance endpoint: https://%s/mcp\n' "$HOST"
printf 'Configure Cloudflare routes: %s -> http://127.0.0.1:%s; %s -> http://127.0.0.1:%s; *.%s -> http://127.0.0.1:%s\n' "$HOST" "$MAINT_PORT" "$AUTH" "$MAINT_AUTH_PORT" "$ZONE" "$MAINT_PORT"
printf 'See %s/.maintenance.env for owner password and OAuth client secret. Main stack retains the same Compose project name.\n' "$DEST"
