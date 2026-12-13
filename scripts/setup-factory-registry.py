#!/usr/bin/env python3
"""Install reviewed registry sources, without restarting VM, identity or tunnels."""
from __future__ import annotations

import argparse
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
sys.path.insert(0,str(ROOT))
from maintenance.resources import migrate_legacy
from maintenance.cgroups import resource_limits
from maintenance.gpu import read_policy
# Reuse the existing reviewed rootless-Factory activation helpers. They preserve
# ownership, reject symlinks, and never invoke arbitrary user commands as root.
spec=importlib.util.spec_from_file_location('setup_gpu',ROOT/'scripts/setup-factory-gpu.py')
helpers=importlib.util.module_from_spec(spec);spec.loader.exec_module(helpers)
CONTROL=helpers.CONTROL;UNIT=helpers.UNIT;BACKUPS=helpers.BACKUPS
VENV=Path('/opt/universal-sandbox/maintenance-venv/bin/python')
FILES=(
    'maintenance/registry.py','maintenance/server.py','maintenance/requirements.txt','maintenance/factory.py','maintenance/sources.py','maintenance/cgroups.py','maintenance/resources.py','README-FACTORY-SOURCES.md','README-FACTORY-CGROUPS.md','README-FACTORY-RESOURCES.md',
    'scripts/verify-factory-lifecycle.py','README-FACTORY-RESILIENCE.md','scripts/verify-factory-network.py','README-FACTORY-NETWORK.md',
    'deploy/factory-registry.example.json','scripts/setup-factory-registry.py',
    'scripts/verify-registry.py','scripts/check-mcp-integration.py','scripts/reconcile-install.py','scripts/install-maintenance.sh',
    'scripts/setup-factory-gpu.py','scripts/check-mcp-integration.py','maintenance/setup.py','mise.toml','README-FACTORY-REGISTRY.md',
)


def current_health(port):
    with urllib.request.urlopen(f'http://127.0.0.1:{port}/health',timeout=3) as r:
        body=json.load(r)
    if body.get('ok') is not True or body.get('service')!='maintenance-factory':
        raise RuntimeError('Factory health check failed')
    return body


def wait_health(port,expected=None,expected_resources=None):
    for _ in range(20):
        try:
            h=current_health(port)
            if expected is None or (h.get('registry_version')==expected and h.get('factory_lifecycle_version')==2 and h.get('factory_cgroup_version')==1 and h.get('factory_cgroup_ready') is True and h.get('factory_sources_version')==1 and (expected_resources is None or (h.get('factory_resources_version')==1 and h.get('cpu_resource_policy')==expected_resources))): return
        except (OSError,ValueError,RuntimeError): pass
        time.sleep(1)
    raise RuntimeError('Factory failed health/cgroup readiness verification; inspect journalctl -u universal-sandbox-factory.service')


def install(migrate_defaults=False):
    if Path('/etc/universal-sandbox/factory.env').is_file() and helpers.env(Path('/etc/universal-sandbox/factory.env')).get('FACTORY_BACKEND')=='docker':
        if migrate_defaults:raise RuntimeError('Docker migration uses the configured default resource profile; review explicit custom settings')
        subprocess.run([str(VENV),str(ROOT/'scripts/setup-factory-docker.py')],check=True,cwd=ROOT)
        return
    if os.geteuid()!=0 or ROOT==CONTROL:
        raise RuntimeError('Run the reviewed operator checkout with sudo, not the installed control directory')
    cfg=helpers.env(CONTROL/'.maintenance.env'); port=int(cfg['MAINT_PORT'])
    state=cfg.get('FACTORY_STATE','/var/lib/universal-sandbox-factory')
    if helpers.active_jobs(state): raise RuntimeError('Maintenance jobs are still active; no changes made')
    # Fail before any expensive tests or service changes if an operator override
    # removed the actual unit delegation. No global user@.service changes.
    props=subprocess.run(['systemctl','show',UNIT,'-p','User','-p','Group','-p','Delegate'],check=True,capture_output=True,text=True).stdout
    actual=dict(line.split('=',1) for line in props.splitlines() if '=' in line)
    if actual.get('User')!='sandbox-deploy' or actual.get('Group')!='sandbox-deploy' or actual.get('Delegate') not in ('yes','true'):
        raise RuntimeError('Factory unit must run as sandbox-deploy with Delegate=yes; inspect systemctl cat '+UNIT)
    # Validate actual config and run real SDK fixture before touching live files.
    registry_config = helpers.operator_config('deploy/factory-registry.json')
    subprocess.run([str(VENV),'-c',
        'from maintenance.registry import config_from; import json, sys; from pathlib import Path; config_from(json.loads(Path(sys.argv[1]).read_text()))', str(registry_config)],cwd=ROOT,check=True)
    subprocess.run([str(VENV),str(ROOT/'scripts/verify-registry.py')],cwd=ROOT,check=True)
    # Prepare the exact candidate profile from both private env copies, and
    # exercise it in the real delegated fixture before touching live files.
    maint_path=CONTROL/'.maintenance.env'; factory_path=Path('/etc/universal-sandbox/factory.env')
    env_previous={p:helpers.snapshot(p) for p in (maint_path,factory_path)}
    if any(v is None for v in env_previous.values()): raise RuntimeError('Missing installed maintenance/factory environment')
    maint_text,factory_text,settings,note=migrate_legacy(
        env_previous[maint_path][0].decode(),env_previous[factory_path][0].decode(),enabled=migrate_defaults)
    expected_resources=resource_limits(settings,read_policy(CONTROL/'deploy/factory-gpu.json'),False)[1]
    print(note,flush=True)
    with tempfile.TemporaryDirectory(prefix='factory-resource-candidate-') as tmp:
        path=Path(tmp)/'resources.env'
        path.write_text(''.join(f'{k}={v}\n' for k,v in settings.items()));path.chmod(0o600)
        subprocess.run([str(VENV),str(ROOT/'scripts/verify-factory-lifecycle.py'),'--candidate-settings',str(path)],cwd=ROOT,check=True)
    if helpers.active_jobs(state): raise RuntimeError('Maintenance jobs started during preflight; no changes made')
    if any(helpers.snapshot(p)!=old for p,old in env_previous.items()):
        raise RuntimeError('Resource configuration changed during preflight; no changes made')
    changes={CONTROL/r:(ROOT/r).read_bytes() for r in FILES}
    changes[CONTROL/'deploy/factory-registry.json'] = registry_config.read_bytes()
    for p,new in ((maint_path,maint_text.encode()),(factory_path,factory_text.encode())):
        if new!=env_previous[p][0]: changes[p]=new
    previous={p:helpers.snapshot(p) for p in changes}
    if all(old is not None and old[0]==changes[p] for p,old in previous.items()):
        try:
            h=current_health(port)
            if h.get('registry_version')==1 and h.get('factory_lifecycle_version')==2 and h.get('factory_cgroup_version')==1 and h.get('factory_cgroup_ready') is True and h.get('factory_sources_version')==1 and h.get('factory_resources_version')==1 and h.get('cpu_resource_policy')==expected_resources:
                print('Registry source already synchronized; no service restart needed.');return
        except (OSError,ValueError,RuntimeError): pass
    # Persist a private rollback backup, not a backup of app databases or disks.
    BACKUPS.mkdir(mode=0o700,parents=True,exist_ok=True)
    backup=Path(tempfile.mkdtemp(prefix='factory-registry-',dir=BACKUPS));backup.chmod(0o700)
    for p,old in previous.items():
        if old is not None:
            dest=backup/(p.relative_to(CONTROL) if p.is_relative_to(CONTROL) else Path('system')/p.name);dest.parent.mkdir(parents=True,exist_ok=True)
            dest.write_bytes(old[0]);dest.chmod(0o600)
    print('Private rollback backup:',backup,flush=True)
    # The Factory service is a rootless process; only reviewed files are installed.
    # Prevent invoking newly deployed tools while this operator maintenance happens.
    subprocess.run(['systemctl','stop',UNIT],check=True)
    try:
        for p,data in changes.items():
            if p in env_previous:
                _,mode,uid,gid=env_previous[p]; helpers.atomic_write(p,data,mode=mode,uid=uid,gid=gid)
            else: helpers.atomic_write(p,data)
        subprocess.run(['systemctl','start',UNIT],check=True)
        wait_health(port,1,expected_resources)
    except BaseException:
        subprocess.run(['systemctl','stop',UNIT],check=False)
        for p,old in previous.items(): helpers.restore(p,old)
        subprocess.run(['systemctl','start',UNIT],check=True)
        wait_health(port)
        raise RuntimeError(f'Registry activation failed; previous Factory source restored. Backup: {backup}') from None
    print('FACTORY REGISTRY INSTALLED — reviewed source synchronized and local service healthy.',flush=True)
    print('Refresh Maintenance Sandbox tools in ChatGPT once. New registered MCPs do not require individual plugins.')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--migrate-legacy-defaults',action='store_true',help='Remove the exact old generated CPU quotas from both installed env copies; retain custom settings')
    args=parser.parse_args()
    try:install(args.migrate_legacy_defaults)
    except (RuntimeError,ValueError,OSError,KeyError,subprocess.SubprocessError) as e:
        print('Registry setup failed:',e,file=sys.stderr);sys.exit(1)
