#!/usr/bin/env python3
"""Local operator migration for a working V3.2 installation. No containers or volumes removed.
Persist actual published ports, reconcile generated realm templates and the live realms,
then refresh the reviewed control-plane files and systemd service. Does not recreate tunnels.
"""
from __future__ import annotations
import importlib.util, json, os, re, shutil, stat, subprocess, sys, tempfile, time
from pathlib import Path
from urllib.parse import urlparse
ROOT=Path(__file__).resolve().parents[1]
CONTROL=Path('/opt/universal-sandbox/control')
SYSTEM=Path('/etc/universal-sandbox')
UNITDIR=Path('/etc/systemd/system')
FACTORY='universal-sandbox-factory.service'
ADMIN='universal-sandbox-admin.service'
# Explicit operator-reviewed files only. No project .env, source-generated code or host mounts copied here.
FILES=('maintenance/docker_backend.py','maintenance/docker_broker.py','maintenance/docker_migrate.py','maintenance/universal-sandbox-docker-broker.service','maintenance/docker-factory.conf','scripts/setup-factory-docker.py','scripts/verify-docker-lifecycle.py','scripts/verify-docker-host.py','README-FACTORY-DOCKER.md','compose.yml','compose.maintenance-auth.yml','.env.example','mise.toml','README.md','scripts/setup.py','scripts/setup-all.sh','scripts/setup-tunnel.sh','scripts/setup-named-tunnels.py','scripts/install-maintenance.sh','scripts/check-maintenance.py','scripts/check-ports.py','scripts/reconcile-oauth.py','scripts/reconcile-install.py','maintenance/setup.py','maintenance/factory.py','maintenance/sources.py','maintenance/cgroups.py','maintenance/resources.py','README-FACTORY-SOURCES.md','README-FACTORY-CGROUPS.md','README-FACTORY-RESOURCES.md','scripts/verify-factory-lifecycle.py','README-FACTORY-RESILIENCE.md','scripts/verify-factory-network.py','README-FACTORY-NETWORK.md','maintenance/gpu.py','maintenance/registry.py','deploy/factory-registry.example.json','scripts/setup-factory-registry.py','scripts/verify-registry.py','README-FACTORY-REGISTRY.md','maintenance/server.py','deploy/factory-gpu.example.json','scripts/setup-factory-gpu.py','README-FACTORY-GPU.md','maintenance/admin.py','scripts/check-mcp-oauth.py','scripts/check-mcp-integration.py','maintenance/universal-sandbox-factory.service')
# Maintenance builds the gateway and the child template from the installed checkout.
FILES += (
    'gateway/Dockerfile', 'gateway/requirements.txt', 'gateway/app.py', 'gateway/security.py',
    'gateway/cloud_files.py', 'gateway/cloud_copy.py', 'gateway/cloud_catalog.py',
    'maintenance/template/Dockerfile', 'maintenance/template/requirements.txt', 'maintenance/template/app.py',
    'runner/app.py', 'runner/core.py', 'runner/Dockerfile',
    'maintenance/jobs.py', 'compose.kvm.yml', 'compose.kvm.ssh.yml', 'compose.gpu.yml',
    'kvm/Dockerfile', 'kvm/guest-install.sh', 'kvm/guest-start.sh', 'kvm/launch.py',
    'kvm/sandbox-bootstrap.service', 'kvm/sandbox-runner.service',
)
# The GPU policy is applied separately by setup:gpu after a hardware probe.
OPERATOR_CONFIG = ('deploy/factory-registry.json',)

def env(path):
    return dict(line.split('=',1) for line in path.read_text().splitlines() if '=' in line and not line.startswith('#'))

def update_env(path,changes):
    lines=path.read_text().splitlines(); output=[]; seen=set()
    for line in lines:
        k=line.split('=',1)[0] if '=' in line and not line.startswith('#') else None
        if k in changes:
            if k not in seen: output.append(f'{k}={changes[k]}'); seen.add(k)
        else: output.append(line)
    output.extend(f'{k}={v}' for k,v in changes.items() if k not in seen)
    data='\n'.join(output)+'\n'
    if path.read_text()!=data: write_preserving(path,data)

def write_preserving(path,data):
    st=path.stat(); fd,tmp=tempfile.mkstemp(dir=path.parent,prefix='.'+path.name+'.')
    try:
        os.fchmod(fd,stat.S_IMODE(st.st_mode)); os.fchown(fd,st.st_uid,st.st_gid)
        with os.fdopen(fd,'w') as f: f.write(data)
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)

def command(*args):
    return subprocess.run(list(map(str,args)),check=True,capture_output=True,text=True).stdout.strip()

def compose_port(root,realm,service,port):
    prefix=['docker','compose','--project-directory',str(root),'--env-file',str(root/('.env' if realm=='sandbox' else '.maintenance.env')),'-f',str(root/('compose.yml' if realm=='sandbox' else 'compose.maintenance-auth.yml'))]
    result=command(*prefix,'port',service,str(port))
    match=re.fullmatch(r'127\.0\.0\.1:(\d+)',result)
    if not match: raise RuntimeError(f'Cannot verify unique loopback port of {realm}/{service}: {result!r}')
    return int(match.group(1))

def current_factory_port(cfg):
    text=command('systemctl','show',FACTORY,'-p','ExecStart','--value')
    match=re.search(r'--port\s+(\d+)',text)
    if match: return int(match.group(1))
    if 'MAINT_PORT' in cfg: return int(cfg['MAINT_PORT'])
    raise RuntimeError('Cannot identify the running factory port; inspect systemctl show and set MAINT_PORT explicitly.')

def ensure_configured(cfg,key,actual):
    if key in cfg and int(cfg[key])!=actual: raise RuntimeError(f'{key}={cfg[key]} differs from live port {actual}; plan a separate port migration.')

def merge_list(obj,key,value):
    seq=obj.setdefault(key,[])
    if value not in seq: seq.append(value)

def update_template(path,realm,mapper,subject):
    document=json.loads(path.read_text()); assert document['realm']==realm
    user=next(u for u in document['users'] if u['username']==realm+'-owner')
    client=next(c for c in document['clients'] if c['clientId']==realm+'-chatgpt')
    # Remove only the undeclared reference added by the earlier audit patch.
    # Do not detach existing scopes from the running realm or delete a declared scope.
    if not any(scope.get('name')=='basic' for scope in document.get('clientScopes',[])):
        for key in ('defaultClientScopes','optionalClientScopes'):
            if key in client: client[key]=[name for name in client[key] if name!='basic']
    mappers=client.setdefault('protocolMappers',[])
    existing=[m for m in mappers if m.get('name')==subject['name']]
    if len(existing)>1 or (existing and (existing[0].get('protocolMapper')!=subject['protocolMapper'] or existing[0].get('protocol')!=subject['protocol'])):
        raise RuntimeError(f'{realm}: dedicated Subject mapper collision in template')
    if not existing: mappers.append(subject)
    else: existing[0]['config']={**existing[0].get('config',{}),**subject['config']}
    merge_list(user,'realmRoles','offline_access')
    if 'offline_access' not in client.get('defaultClientScopes',[]): merge_list(client,'optionalClientScopes','offline_access')
    for key,value in (('client',realm+'-chatgpt'),('clientScope','offline_access')):
        mappings=document.setdefault('scopeMappings',[])
        entry=next((m for m in mappings if m.get(key)==value),None)
        if entry is None: entry={key:value,'roles':[]}; mappings.append(entry)
        merge_list(entry,'roles','offline_access')
    if realm=='maintenance':
        c=next(c for c in document['clients'] if c['clientId']=='factory-provisioner')
        merge_list(c,'defaultClientScopes','roles')
        maps=c.setdefault('protocolMappers',[])
        old=next((m for m in maps if m['name']==mapper['name']),None)
        if old is None: maps.append(mapper)
        else: old.update(mapper)
        svc=next(u for u in document['users'] if u.get('serviceAccountClientId')=='factory-provisioner')
        for role in ('manage-clients','view-clients'): merge_list(svc.setdefault('clientRoles',{}),'realm-management',role)
    text=json.dumps(document,indent=2)+'\n'
    if path.read_text()!=text: write_preserving(path,text)


def main():

    if os.geteuid()!=0: raise SystemExit('Run this reviewed local source with sudo (mise run reconcile).')
    if ROOT==CONTROL: raise SystemExit('Run from your original operator checkout, not the installed control directory.')
    mainenv=ROOT/'.env'; controlenv=CONTROL/'.env'; maintenv=CONTROL/'.maintenance.env'; factoryenv=SYSTEM/'factory.env'
    source=env(mainenv); installed=env(controlenv); maint=env(maintenv); fenv=env(factoryenv)
    for k in ('MCP_HOST','AUTH_HOST','OIDC_CLIENT_SECRET','RUNNER_TOKEN'):
        if not source.get(k) or source[k]!=installed.get(k): raise RuntimeError('Main checkout and installed control configuration disagree on '+k+'; refusing to guess.')
    for k in ('MAINT_HOST','FACTORY_ZONE','FACTORY_PROVISIONER_SECRET'):
        if not maint.get(k) or maint[k]!=fenv.get(k): raise RuntimeError('Maintenance configuration differs from installed factory environment: '+k)
    # Inspect the existing running stack. Never allocate a new port or stop unrelated services during this migration.
    ports={'MCP_PORT':compose_port(ROOT,'sandbox','gateway',8000),'AUTH_PORT':compose_port(ROOT,'sandbox','auth-proxy',8080),
           'MAINT_PORT':current_factory_port(maint),'MAINT_AUTH_PORT':compose_port(CONTROL,'maintenance','auth-proxy',8080),'MAINT_KC_PORT':compose_port(CONTROL,'maintenance','keycloak',8080)}
    if len(set(ports.values()))!=5 or any(not 1024<=p<=65535 for p in ports.values()): raise RuntimeError('Invalid or overlapping live ports')
    for k,p in ports.items():
        for cfg in (source,installed) if k in ('MCP_PORT','AUTH_PORT') else (maint,fenv): ensure_configured(cfg,k,p)
    expected_local='http://127.0.0.1:'+str(ports['MAINT_KC_PORT'])
    if maint['MAINT_KC_LOCAL'].rstrip('/')!=expected_local or fenv['MAINT_KC_LOCAL'].rstrip('/')!=expected_local: raise RuntimeError('Internal Keycloak address differs from live port')
    print('Preserving live ports: '+', '.join(f'{k}={v}' for k,v in ports.items()),flush=True)
    # Save the previous operator-owned configuration privately; this is not a full database/VM backup.
    backup=Path(tempfile.mkdtemp(prefix='v3.3-',dir='/var/lib/universal-sandbox-backups')); backup.chmod(0o700)
    for prefix,root,paths in (('checkout',ROOT,('.env','deploy/realm.generated.json')),('control',CONTROL,('.env','.maintenance.env','deploy/realm.generated.json','deploy/maintenance-realm.generated.json','deploy/factory-gpu.json',*FILES,*OPERATOR_CONFIG)),('system',SYSTEM,('factory.env',)),('units',UNITDIR,(FACTORY,FACTORY+'.d/override.conf'))):
        for rel in paths:
            src=root/rel
            if src.is_file():
                dst=backup/prefix/rel; dst.parent.mkdir(parents=True,exist_ok=True); shutil.copy2(src,dst)
    print('Private configuration backup:',backup,flush=True)
    for path in (mainenv,controlenv): update_env(path,{k:str(ports[k]) for k in ('MCP_PORT','AUTH_PORT')})
    update_env(maintenv,{k:str(ports[k]) for k in ('MAINT_PORT','MAINT_AUTH_PORT','MAINT_KC_PORT')})
    update_env(factoryenv,{'MAINT_PORT':str(ports['MAINT_PORT'])})
    # Existing generated realm imports are updated as well as generators. Preserve passwords, client IDs, callbacks and custom mappings.
    spec=importlib.util.spec_from_file_location('reconcile_oauth',ROOT/'scripts/reconcile-oauth.py'); mod=importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    for path,realm in ((ROOT/'deploy/realm.generated.json','sandbox'),(CONTROL/'deploy/realm.generated.json','sandbox'),(CONTROL/'deploy/maintenance-realm.generated.json','maintenance')): update_template(path,realm,mod.MAPPER,mod.SUBJECT_MAPPER)
    # Run live Keycloak reconciliation before restarting any maintenance service.
    subprocess.run([sys.executable,str(ROOT/'scripts/reconcile-oauth.py')],check=True,cwd=ROOT)
    for rel in (*FILES, *OPERATOR_CONFIG):
        src=ROOT/rel; dst=CONTROL/rel
        if rel in OPERATOR_CONFIG and src.is_symlink():
            raise RuntimeError('Operator profile must be a regular file: '+str(src))
        if src.is_file():
            dst.parent.mkdir(parents=True,exist_ok=True)
            if dst.is_symlink(): raise RuntimeError('Refusing to overwrite symlink: '+str(dst))
            if not dst.is_file() or dst.read_bytes()!=src.read_bytes():
                shutil.copyfile(src,dst); os.chown(dst,0,0); dst.chmod(0o644)
    # Working directory contains no .env; keep the factory rootless and all secrets root-only.
    runtime=Path('/opt/universal-sandbox/factory-runtime'); runtime.mkdir(mode=0o755,exist_ok=True)
    if runtime.is_symlink() or (runtime/'.env').exists(): raise RuntimeError('Factory runtime must be a dedicated directory without .env')
    shutil.copyfile(CONTROL/'maintenance'/FACTORY,UNITDIR/FACTORY); (UNITDIR/FACTORY).chmod(0o644)
    # Keep any operator override; the previously supplied working-directory override is compatible.
    subprocess.run(['systemctl','daemon-reload'],check=True)
    subprocess.run(['systemctl','restart',ADMIN,FACTORY],check=True)
    for attempt in range(12):
        if subprocess.run([sys.executable,str(ROOT/'scripts/check-maintenance.py')],cwd=runtime).returncode==0: break
        if attempt<11: time.sleep(5)
    else: raise RuntimeError('Services restarted but local verification failed; inspect journalctl. Backup retained at '+str(backup))
    print('Source reconciliation complete. Rebuild the runner before the gateway to activate storage changes. Rebuilding the KVM runner restarts the VM.')

if __name__=='__main__':
    try: main()
    except (RuntimeError, subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
        print('Reconciliation failed:',e,file=sys.stderr); sys.exit(1)
