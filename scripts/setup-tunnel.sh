#!/usr/bin/env bash
# Provision or retry the named tunnels for an already-installed V3 deployment.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"
if [[ $EUID -eq 0 ]]; then PRIV=(); else PRIV=(sudo); fi
read_env() { "${PRIV[@]}" python3 - "$@" <<'PY'
import sys
from pathlib import Path
key=sys.argv[2]+'='
for line in Path(sys.argv[1]).read_text().splitlines():
    if line.startswith(key): print(line[len(key):]); break
else:
    if len(sys.argv)>3: print(sys.argv[3])
    else: sys.exit('Missing '+sys.argv[2]+' in '+sys.argv[1])
PY
}
main=$(read_env "$ROOT/.env" MCP_HOST)
auth=$(read_env "$ROOT/.env" AUTH_HOST)
maintcfg=/opt/universal-sandbox/control/.maintenance.env
maintenance=$(read_env "$maintcfg" MAINT_HOST)
maintenance_auth=$(read_env "$maintcfg" MAINT_AUTH_HOST)
zone=$(read_env "$maintcfg" FACTORY_ZONE)
args=(--main "$main" --auth "$auth" --maintenance "$maintenance" --maintenance-auth "$maintenance_auth" --zone "$zone" --ports "$(read_env "$ROOT/.env" MCP_PORT 18765)" "$(read_env "$ROOT/.env" AUTH_PORT 18766)" "$(read_env "$maintcfg" MAINT_PORT 18775)" "$(read_env "$maintcfg" MAINT_AUTH_PORT 18776)")
if [[ -z ${SETUP_TUNNEL_WILDCARD:-} ]]; then
  default=0
  if "${PRIV[@]}" grep -Fq '"hostname": "*.' /etc/universal-sandbox/tunnels/maintenance.yml 2>/dev/null; then default=1; fi
  if [[ -t 0 ]]; then
    read -r -p "Create/retain wildcard *.$zone (1=yes, 0=no) [$default]: " SETUP_TUNNEL_WILDCARD
  fi
  SETUP_TUNNEL_WILDCARD=${SETUP_TUNNEL_WILDCARD:-$default}
fi
case "$SETUP_TUNNEL_WILDCARD" in 0) ;; 1) args+=(--wildcard);; *) echo 'SETUP_TUNNEL_WILDCARD must be 0 or 1' >&2; exit 1;; esac
bash "$ROOT/scripts/ensure-cloudflared.sh"
python3 "$ROOT/scripts/setup-named-tunnels.py" "${args[@]}"
