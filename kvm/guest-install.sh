#!/bin/bash
# Initial provisioning inside the VM only.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get -o Acquire::Retries=3 update
apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
    python3 python3-pip python3-venv python3-dev git curl wget ca-certificates \
    bash tmux build-essential cmake pkg-config ffmpeg zip unzip jq procps iproute2 \
    default-jdk-headless nodejs npm nano less docker.io docker-compose-v2
python3 -m venv /opt/runner-venv
/opt/runner-venv/bin/pip install --no-cache-dir 'fastapi>=0.115,<1' 'uvicorn>=0.34,<1'
if [ ! -d /opt/sandbox-venv ]; then python3 -m venv /opt/sandbox-venv; fi
mkdir -p /workspace /var/lib/sandbox
systemctl daemon-reload
systemctl enable --now docker.service
systemctl enable --now sandbox-runner.service
touch /var/lib/sandbox/bootstrap-complete
