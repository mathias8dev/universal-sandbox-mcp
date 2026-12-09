#!/usr/bin/env python3
"""Run locally as root after install; checks OAuth client manager, rootless engine, routes. Never prints secrets."""
import argparse, base64, json, os, subprocess, sys, urllib.parse, urllib.request, urllib.error
from pathlib import Path

def call(url,data=None,headers=None):
    req=urllib.request.Request(url,data=data,headers={'User-Agent':'Universal-Sandbox-Check/3.3',**(headers or {})})
    with urllib.request.urlopen(req,timeout=12) as r: return json.load(r)

def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('--public',action='store_true'); a=p.parse_args()
    root=Path('/opt/universal-sandbox/control'); cfg=dict(line.split('=',1) for line in (root/'.maintenance.env').read_text().splitlines() if '=' in line and not line.startswith('#'))
    for unit in ('universal-sandbox-admin','universal-sandbox-factory'):
        subprocess.run(['systemctl','is-active','--quiet',unit],check=True); print(unit+': active')
    gateway=call('http://127.0.0.1:'+str(int(cfg.get('MAINT_PORT','18775')))+'/health'); print('Local gateway:',gateway)
    kc=cfg['MAINT_KC_LOCAL']; token=call(kc+'/realms/maintenance/protocol/openid-connect/token',urllib.parse.urlencode({'grant_type':'client_credentials','client_id':'factory-provisioner','client_secret':cfg['FACTORY_PROVISIONER_SECRET']}).encode())['access_token']
    # Token directly received from local Keycloak; inspect role claim as diagnostic only.
    raw=token.split('.')[1]; roles=json.loads(base64.urlsafe_b64decode(raw+'='*(-len(raw)%4))).get('resource_access',{}).get('realm-management',{}).get('roles',[])
    if 'manage-clients' not in roles: raise RuntimeError('Missing realm-management/manage-clients on factory-provisioner service account. See README.')
    call(kc+'/admin/realms/maintenance/clients?clientId=maintenance-chatgpt',headers={'Authorization':'Bearer '+token}); print('Keycloak client provisioning credentials: OK')
    if gateway.get('factory_backend')=='docker':
        subprocess.run(['systemctl','is-active','--quiet','universal-sandbox-docker-broker'],check=True)
        if gateway.get('factory_docker_ready') is not True:raise RuntimeError('Docker broker not ready')
        print('Default Docker broker: OK')
    else:
        result=subprocess.run(['runuser','-u','sandbox-deploy','--','env','HOME=/home/sandbox-deploy','XDG_RUNTIME_DIR=/run/universal-sandbox-factory','podman','--cgroup-manager=cgroupfs','info','--format','{{.Host.Security.Rootless}}'],check=True,cwd='/opt/universal-sandbox/factory-runtime',capture_output=True,text=True)
        if result.stdout.strip()!='true': raise RuntimeError('Podman is not rootless: '+result.stdout.strip())
        if result.stderr: print(result.stderr.strip(),file=sys.stderr)
        print('Rootless Podman info: OK')
    if a.public:
        base='https://'+cfg['MAINT_HOST']; md=call(base+'/.well-known/oauth-protected-resource/mcp'); assert md['resource']==base+'/mcp'
        try: call(base+'/mcp',b'{}',{'Content-Type':'application/json'})
        except urllib.error.HTTPError as e:
            if e.code!=401: raise
        else: raise RuntimeError('Expected OAuth challenge')
        call(cfg['MAINT_ISSUER']+'/.well-known/openid-configuration'); print('Public HTTPS routes and OAuth challenge: OK')
    print('Next: deploy maintenance/template through MCP and connect its OAuth client.')

if __name__=='__main__':
    try: main()
    except Exception as exc: print('Check failed:',str(exc),file=sys.stderr); sys.exit(1)
