#!/bin/bash
# Runs inside the guest, not on the host. Runner software and configuration are
# refreshed from the read-only NoCloud ISO on every service start.
set -euo pipefail
umask 077
install -d /opt/runner /run/sandbox-config /workspace /var/lib/sandbox
# virtio device discovery may lag slightly on boot.
for attempt in $(seq 1 60); do
    device=$(blkid -L cidata 2>/dev/null || blkid -L CIDATA 2>/dev/null || true)
    if [ -n "$device" ]; then break; fi
    sleep 1
done
[ -n "$device" ] || { echo "NoCloud config disk missing" >&2; exit 1; }
mount -o ro,nosuid,nodev,noexec "$device" /run/sandbox-config
trap 'umount /run/sandbox-config' EXIT
install -m 0644 /run/sandbox-config/app.py /run/sandbox-config/core.py /opt/runner/
install -m 0600 /run/sandbox-config/runner.env /etc/sandbox-runner.env
umount /run/sandbox-config
trap - EXIT
set -a
source /etc/sandbox-runner.env
set +a
export HOME=/root PATH=/opt/sandbox-venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PYTHONUNBUFFERED=1 LANG=C.UTF-8
: "${RUNNER_TOKEN:?Runner authentication required}"
cd /workspace
exec /opt/runner-venv/bin/uvicorn app:app --app-dir /opt/runner --host 0.0.0.0 --port 8001 --workers 1 --no-access-log
