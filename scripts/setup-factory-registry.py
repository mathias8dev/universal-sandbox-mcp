#!/usr/bin/env python3
"""Install reviewed registry sources, without restarting VM, identity or tunnels."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
# Reuse the existing reviewed rootless-Factory activation helpers. They preserve
# ownership, reject symlinks, and never invoke arbitrary user commands as root.
spec=importlib.util.spec_from_file_location('setup_gpu',ROOT/'scripts/setup-factory-gpu.py')
helpers=importlib.util.module_from_spec(spec);spec.loader.exec_module(helpers)
CONTROL=helpers.CONTROL;UNIT=helpers.UNIT;BACKUPS=helpers.BACKUPS
VENV=Path('/opt/universal-sandbox/maintenance-venv/bin/python')
FILES=(
    'maintenance/registry.py','maintenance/server.py','maintenance/requirements.txt','maintenance/factory.py',
    'scripts/verify-factory-network.py','README-FACTORY-NETWORK.md',
    'deploy/factory-registry.json','scripts/setup-factory-registry.py',
    'scripts/verify-registry.py','scripts/reconcile-install.py','scripts/install-maintenance.sh',
    'scripts/setup-factory-gpu.py','scripts/check-mcp-integration.py','mise.toml','README-FACTORY-REGISTRY.md',
)


def current_health(port):
    with urllib.request.urlopen(f'http://127.0.0.1:{port}/health',timeout=3) as r:
        body=json.load(r)
    if body.get('ok') is not True or body.get('service')!='maintenance-factory':
        raise RuntimeError('Factory health check failed')
    return body


def wait_health(port,expected=None):
    for _ in range(20):
        try:
            h=current_health(port)
            if expected is None or h.get('registry_version')==expected: return
        except (OSError,ValueError,RuntimeError): pass
        time.sleep(1)
    raise RuntimeError('Factory failed health verification')


def install():
    if os.geteuid()!=0 or ROOT==CONTROL:
        raise RuntimeError('Run the reviewed operator checkout with sudo, not the installed control directory')
    cfg=helpers.env(CONTROL/'.maintenance.env'); port=int(cfg['MAINT_PORT'])
    state=cfg.get('FACTORY_STATE','/var/lib/universal-sandbox-factory')
    if helpers.active_jobs(state): raise RuntimeError('Maintenance jobs are still active; no changes made')
    # Validate actual config and run real SDK fixture before touching live files.
    subprocess.run([str(VENV),'-c',
        'from maintenance.registry import config_from; import json; from pathlib import Path; config_from(json.loads(Path("deploy/factory-registry.json").read_text()))'],cwd=ROOT,check=True)
    subprocess.run([str(VENV),str(ROOT/'scripts/verify-registry.py')],cwd=ROOT,check=True)
    subprocess.run([str(VENV),str(ROOT/'scripts/verify-factory-network.py')],cwd=ROOT,check=True)
    if helpers.active_jobs(state): raise RuntimeError('Maintenance jobs started during preflight; no changes made')
    changes={CONTROL/r:(ROOT/r).read_bytes() for r in FILES}
    previous={p:helpers.snapshot(p) for p in changes}
    if all(old is not None and old[0]==changes[p] for p,old in previous.items()):
        try:
            if current_health(port).get('registry_version')==1:
                print('Registry source already synchronized; no service restart needed.');return
        except (OSError,ValueError,RuntimeError): pass
    # Persist a private rollback backup, not a backup of app databases or disks.
    BACKUPS.mkdir(mode=0o700,parents=True,exist_ok=True)
    backup=Path(tempfile.mkdtemp(prefix='factory-registry-',dir=BACKUPS));backup.chmod(0o700)
    for p,old in previous.items():
        if old is not None:
            dest=backup/p.relative_to(CONTROL);dest.parent.mkdir(parents=True,exist_ok=True)
            dest.write_bytes(old[0]);dest.chmod(0o600)
    print('Private rollback backup:',backup,flush=True)
    # The Factory service is a rootless process; only reviewed files are installed.
    # Prevent invoking newly deployed tools while this operator maintenance happens.
    subprocess.run(['systemctl','stop',UNIT],check=True)
    try:
        for p,data in changes.items():
            helpers.atomic_write(p,data)
        subprocess.run(['systemctl','start',UNIT],check=True)
        wait_health(port,1)
    except BaseException:
        subprocess.run(['systemctl','stop',UNIT],check=False)
        for p,old in previous.items(): helpers.restore(p,old)
        subprocess.run(['systemctl','start',UNIT],check=True)
        wait_health(port)
        raise RuntimeError(f'Registry activation failed; previous Factory source restored. Backup: {backup}') from None
    print('FACTORY REGISTRY INSTALLED — reviewed source synchronized and local service healthy.',flush=True)
    print('Refresh Maintenance Sandbox tools in ChatGPT once. New registered MCPs do not require individual plugins.')


if __name__=='__main__':
    try:install()
    except (RuntimeError,ValueError,OSError,KeyError,subprocess.SubprocessError) as e:
        print('Registry setup failed:',e,file=sys.stderr);sys.exit(1)
