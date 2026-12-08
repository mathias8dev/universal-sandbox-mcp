#!/usr/bin/env bash
# Entry point for the operator's reviewed checkout; never run it from an untrusted source.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"
usage() {
  cat <<'HELP'
Usage: mise run setup (or bash scripts/setup-all.sh)
Fresh installation or migration from a V2 checkout with .env and realm preserved.
Optional non-interactive environment variables (otherwise prompted):
  SETUP_MODE=docker|gpu|kvm
  SETUP_MCP_HOST, SETUP_AUTH_HOST (fresh installation only)
  SETUP_MAINT_HOST, SETUP_MAINT_AUTH_HOST, SETUP_FACTORY_ZONE
  SETUP_CALLBACK (default: ChatGPT OAuth callback)
  SETUP_TUNNEL_MODE=named|manual (interactive default named; noninteractive default manual)
  SETUP_INSTALL_CLOUDFLARED=1 (allow official APT installation if missing)
  SETUP_TUNNEL_WILDCARD=0|1 (explicit opt-in for *.factory-zone, required for automatic child publication)
  SETUP_MAIN_TUNNEL=0|1 (legacy manual mode; 1 requires existing TUNNEL_TOKEN in .env)
  SETUP_WATCHDOG=0|1 (default 1)
  SETUP_FACTORY_GPU=1 (verify and enable shared NVIDIA CDI after install)
  SETUP_MCP_PORT=18765 SETUP_AUTH_PORT=18766 SETUP_MAINT_PORT=18775
  SETUP_MAINT_AUTH_PORT=18776 SETUP_MAINT_KC_PORT=8786
Requires Docker Engine/Compose, Python 3, systemd and an operator with sudo or root.
Named mode uses browser authorization via cloudflared tunnel login, no pasted token.
Manual mode retains the external tunnel workflow.
HELP
}
if [[ ${1:-} == --help || ${1:-} == -h ]]; then usage; exit 0; fi
[[ $# == 0 ]] || { usage >&2; exit 2; }
fail(){ printf 'Setup: %s\n' "$*" >&2; exit 1; }
ask(){ local var=$1 label=$2 default=${3:-} value=${!1:-}; if [[ -z $value ]]; then
  if [[ -t 0 ]]; then read -r -p "$label${default:+ [$default]}: " value; value=${value:-$default}; else value=$default; fi
fi; [[ -n $value ]] || fail "Set $var (missing $label)"; printf -v "$var" '%s' "$value"; }
read_env(){ python3 - "$1" "$2" <<'PY'
import sys
from pathlib import Path
key=sys.argv[2]+'='
for line in Path(sys.argv[1]).read_text().splitlines():
    if line.startswith(key):
        print(line[len(key):]); break
PY
}
command -v python3 >/dev/null || fail 'Python 3 is required.'
command -v docker >/dev/null || fail 'Install Docker Engine and Compose v2 first.'
command -v systemctl >/dev/null || fail 'A Linux host with systemd is required.'
if [[ $EUID == 0 ]]; then PRIV=(); else command -v sudo >/dev/null || fail 'sudo is required.'; sudo -v; PRIV=(sudo); fi
DEST=/opt/universal-sandbox/control
if "${PRIV[@]}" test -e "$DEST"; then fail "Existing control plane at $DEST; this installer does not overwrite or migrate V3. Run mise run reconcile after reviewing the sources (see README)."; fi
ask SETUP_MODE 'Execution mode (docker/gpu/kvm)' docker
case "$SETUP_MODE" in docker|gpu) ;; kvm) [[ -c /dev/kvm ]] || fail '/dev/kvm is not available.';; *) fail 'Invalid execution mode.';; esac
SETUP_CALLBACK=${SETUP_CALLBACK:-https://chatgpt.com/connector_platform_oauth_redirect}
SETUP_MAIN_TUNNEL=${SETUP_MAIN_TUNNEL:-0}
SETUP_WATCHDOG=${SETUP_WATCHDOG:-1}
if [[ -t 0 ]]; then ask SETUP_TUNNEL_MODE 'Cloudflare mode (named/manual)' named; else SETUP_TUNNEL_MODE=${SETUP_TUNNEL_MODE:-manual}; fi
[[ $SETUP_TUNNEL_MODE =~ ^(named|manual)$ ]] || fail 'Invalid SETUP_TUNNEL_MODE.'
[[ $SETUP_TUNNEL_MODE != named || $SETUP_MAIN_TUNNEL == 0 ]] || fail 'Named mode cannot be combined with the legacy token profile.' 
[[ $SETUP_MAIN_TUNNEL =~ ^[01]$ && $SETUP_WATCHDOG =~ ^[01]$ ]] || fail 'SETUP_MAIN_TUNNEL and SETUP_WATCHDOG must be 0 or 1.'
if [[ -f .env && -f deploy/realm.generated.json ]]; then
  MCP_HOST=$(read_env .env MCP_HOST); AUTH_HOST=$(read_env .env AUTH_HOST)
  [[ -n $MCP_HOST && -n $AUTH_HOST && -n $(read_env .env RUNNER_TOKEN) ]] || fail 'Incomplete V2 configuration: inspect .env before continuing.'
  printf 'Preserving existing primary OAuth credentials for %s and %s.\n' "$MCP_HOST" "$AUTH_HOST"
elif [[ -e .env || -e deploy/realm.generated.json ]]; then
  fail 'Partial main configuration exists; restore the missing file before retrying.'
else
  ask SETUP_MCP_HOST 'Primary MCP hostname'
  MCP_HOST=$SETUP_MCP_HOST
  if [[ $SETUP_TUNNEL_MODE == named ]]; then SETUP_AUTH_HOST=${SETUP_AUTH_HOST:-auth-$MCP_HOST}; else ask SETUP_AUTH_HOST 'Primary OAuth hostname'; fi
  AUTH_HOST=$SETUP_AUTH_HOST
fi
if [[ $SETUP_TUNNEL_MODE == named ]]; then
  SETUP_MAINT_HOST=${SETUP_MAINT_HOST:-maintenance-$MCP_HOST}
  SETUP_MAINT_AUTH_HOST=${SETUP_MAINT_AUTH_HOST:-auth-$SETUP_MAINT_HOST}
  SETUP_FACTORY_ZONE=${SETUP_FACTORY_ZONE:-${MCP_HOST#*.}}
else
  ask SETUP_MAINT_HOST 'Maintenance MCP hostname'
  ask SETUP_MAINT_AUTH_HOST 'Maintenance OAuth hostname'
  ask SETUP_FACTORY_ZONE 'Cloudflare factory DNS zone'
fi
python3 - "$MCP_HOST" "$AUTH_HOST" "$SETUP_MAINT_HOST" "$SETUP_MAINT_AUTH_HOST" "$SETUP_FACTORY_ZONE" "$SETUP_CALLBACK" <<'PY'
import re,sys
from urllib.parse import urlparse
hosts=sys.argv[1:6]
for name in hosts:
    if name != name.lower() or len(name)>253 or '.' not in name or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',label) for label in name.split('.')):
        sys.exit('Invalid lowercase DNS hostname: '+name)
if len(set(hosts[:4]))!=4: sys.exit('Use four distinct service hostnames.')
if any(h.startswith('mcp-') and h.endswith('.'+hosts[4]) and '.' not in h[:-len(hosts[4])-1] for h in hosts[:4]): sys.exit('Reserve mcp-*.factory-zone for child MCPs.')
u=urlparse(sys.argv[6])
if u.scheme!='https' or not u.netloc or u.fragment: sys.exit('Expected an HTTPS OAuth callback without fragment.')
PY
SETUP_MCP_PORT=${SETUP_MCP_PORT:-18765}; SETUP_AUTH_PORT=${SETUP_AUTH_PORT:-18766}
SETUP_MAINT_PORT=${SETUP_MAINT_PORT:-18775}; SETUP_MAINT_AUTH_PORT=${SETUP_MAINT_AUTH_PORT:-18776}; SETUP_MAINT_KC_PORT=${SETUP_MAINT_KC_PORT:-8786}
if [[ -f .env ]]; then
  SETUP_MCP_PORT=$(read_env .env MCP_PORT); SETUP_MCP_PORT=${SETUP_MCP_PORT:-8765}
  SETUP_AUTH_PORT=$(read_env .env AUTH_PORT); SETUP_AUTH_PORT=${SETUP_AUTH_PORT:-8766}
fi
port_args=("$SETUP_MCP_PORT" "$SETUP_AUTH_PORT" "$SETUP_MAINT_PORT" "$SETUP_MAINT_AUTH_PORT" "$SETUP_MAINT_KC_PORT")
if [[ -f .env ]]; then port_args+=(--existing-main); fi
python3 scripts/check-ports.py "${port_args[@]}"
if [[ $SETUP_TUNNEL_MODE == named ]]; then
  printf '\nNamed tunnels will publish these hostnames:\n  %s\n  %s\n  %s\n  %s\n' "$MCP_HOST" "$AUTH_HOST" "$SETUP_MAINT_HOST" "$SETUP_MAINT_AUTH_HOST"
  if [[ -t 0 ]]; then
    ask SETUP_TUNNEL_WILDCARD "Create DNS wildcard *.$SETUP_FACTORY_ZONE for automatic child MCP publication? (1=yes, 0=no; affects otherwise unmatched subdomains)" 0
  else SETUP_TUNNEL_WILDCARD=${SETUP_TUNNEL_WILDCARD:-0}; fi
  [[ $SETUP_TUNNEL_WILDCARD =~ ^[01]$ ]] || fail 'SETUP_TUNNEL_WILDCARD must be 0 or 1.'
  # Browser authorization runs as the invoking operator, not as the privileged supervisor.
  bash scripts/ensure-cloudflared.sh
  tunnel_args=(--main "$MCP_HOST" --auth "$AUTH_HOST" --maintenance "$SETUP_MAINT_HOST" --maintenance-auth "$SETUP_MAINT_AUTH_HOST" --zone "$SETUP_FACTORY_ZONE" --ports "$SETUP_MCP_PORT" "$SETUP_AUTH_PORT" "$SETUP_MAINT_PORT" "$SETUP_MAINT_AUTH_PORT")
  if [[ $SETUP_TUNNEL_WILDCARD == 1 ]]; then tunnel_args+=(--wildcard); fi
  python3 scripts/setup-named-tunnels.py --login-only "${tunnel_args[@]}"
fi
if [[ $SETUP_MAIN_TUNNEL == 1 ]]; then
  [[ -f .env && -n $(read_env .env TUNNEL_TOKEN) ]] || fail 'The main tunnel profile needs a preconfigured TUNNEL_TOKEN in .env. For a fresh install use the host-managed tunnel (default).'
fi
"${PRIV[@]}" docker compose version
if [[ ! -f .env ]]; then
  python3 scripts/setup.py --mcp-host "$MCP_HOST" --auth-host "$AUTH_HOST" --redirect-uri "$SETUP_CALLBACK" --mcp-port "$SETUP_MCP_PORT" --auth-port "$SETUP_AUTH_PORT"
else
  python3 scripts/check-ports.py --persist-main .env "$SETUP_MCP_PORT" "$SETUP_AUTH_PORT"
fi
compose=(docker compose --project-directory "$ROOT" --env-file "$ROOT/.env" -f "$ROOT/compose.yml")
if [[ $SETUP_MODE != docker ]]; then compose+=(-f "$ROOT/compose.$SETUP_MODE.yml"); fi
installer=(bash "$ROOT/scripts/install-maintenance.sh" --stack-mode "$SETUP_MODE" --maintenance-host "$SETUP_MAINT_HOST" --auth-host "$SETUP_MAINT_AUTH_HOST" --factory-zone "$SETUP_FACTORY_ZONE" --callback "$SETUP_CALLBACK" --maint-port "$SETUP_MAINT_PORT" --auth-port "$SETUP_MAINT_AUTH_PORT" --kc-port "$SETUP_MAINT_KC_PORT")
if [[ $SETUP_MAIN_TUNNEL == 1 ]]; then compose+=(--profile tunnel); installer+=(--main-tunnel); fi
printf '\n[1/3] Starting primary stack (%s)...\n' "$SETUP_MODE"
"${PRIV[@]}" "${compose[@]}" up -d --build
printf '\n[2/3] Installing independent maintenance services and factory...\n'
"${PRIV[@]}" "${installer[@]}"
printf '\n[3/3] Checking local maintenance readiness...\n'
# Keycloak imports and service startup can take time. Fail visibly if not ready.
ready=0
for attempt in {1..20}; do
  if "${PRIV[@]}" python3 "$ROOT/scripts/reconcile-oauth.py" && "${PRIV[@]}" python3 "$ROOT/scripts/check-maintenance.py"; then ready=1; break; fi
  if [[ $attempt != 20 ]]; then sleep 10; fi
done
[[ $ready == 1 ]] || fail 'Local check did not pass; installation is retained. Inspect maintenance logs and README, then rerun the check. Do not delete volumes.'
if [[ ${SETUP_FACTORY_GPU:-0} == 1 ]] || python3 -c 'import json; import sys; sys.exit(0 if json.load(open("deploy/factory-gpu.json"))["enabled"] else 1)'; then
  "${PRIV[@]}" python3 "$ROOT/scripts/setup-factory-gpu.py"
fi
if [[ $SETUP_WATCHDOG == 1 ]]; then "${PRIV[@]}" systemctl enable --now universal-sandbox-watchdog.timer; fi
if [[ $SETUP_TUNNEL_MODE == named ]]; then
  printf '\nCreating named tunnels, configuring DNS and checking public OAuth...\n'
  python3 scripts/setup-named-tunnels.py "${tunnel_args[@]}"
  if [[ $SETUP_TUNNEL_WILDCARD == 0 ]]; then printf 'Wildcard not enabled. Child MCP hostnames require individual DNS routes or explicit wildcard setup.\n'; fi
else
  printf '\nLocal setup complete. External Cloudflare configuration still required if not already configured:\n' 
printf 'Main host-managed tunnel: %s -> http://127.0.0.1:%s; %s -> http://127.0.0.1:%s\n' "$MCP_HOST" "$SETUP_MCP_PORT" "$AUTH_HOST" "$SETUP_AUTH_PORT"
printf 'Independent maintenance tunnel: %s -> http://127.0.0.1:%s; %s -> http://127.0.0.1:%s; *.%s -> http://127.0.0.1:%s\n' "$SETUP_MAINT_HOST" "$SETUP_MAINT_PORT" "$SETUP_MAINT_AUTH_HOST" "$SETUP_MAINT_AUTH_PORT" "$SETUP_FACTORY_ZONE" "$SETUP_MAINT_PORT"
printf 'After configuring public routes: sudo python3 scripts/check-maintenance.py --public\n'
fi
printf 'Primary MCP: https://%s/mcp\nMaintenance MCP: https://%s/mcp\n' "$MCP_HOST" "$SETUP_MAINT_HOST"
printf 'OAuth credentials are stored locally; see README. Connect each MCP manually in ChatGPT.\n'
