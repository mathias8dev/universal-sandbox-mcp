#!/usr/bin/env python3
"""Operator-only Cloudflare provisioning. Account cert is never copied to a service or sandbox."""
from __future__ import annotations
import argparse, hashlib, json, os, re, shutil, subprocess, sys, tempfile, time, urllib.error, urllib.request, uuid
from pathlib import Path

HOST_RE=re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$')
CONFIG=Path('/etc/universal-sandbox/tunnels')
UNIT=Path('/etc/systemd/system/universal-sandbox-tunnel@.service')

def hostname(value):
    if len(value)>253 or '.' not in value or any(not HOST_RE.fullmatch(s) for s in value.split('.')):
        raise ValueError(f'Invalid DNS name: {value}')
    return value

def route_plan(main,auth,maintenance,maintenance_auth,zone,wildcard):
    names=[hostname(h) for h in (main,auth,maintenance,maintenance_auth,zone)]
    if len(set(names[:4]))!=4: raise ValueError('Use distinct service hostnames')
    if any(not h.endswith('.'+zone) for h in names[:4]):
        raise ValueError('Automatic mode requires all four hostnames in the same Cloudflare DNS zone; otherwise use manual mode.')
    if any(h.startswith('mcp-') for h in names[:4]): raise ValueError('The mcp- prefix is reserved for children')
    plan={'primary':[(main,8765),(auth,8766)],'maintenance':[(maintenance,8775),(maintenance_auth,8776)]}
    if wildcard: plan['maintenance'].append(('*.'+zone,8775))
    return plan

def run(cmd, **kwargs):
    return subprocess.run([str(x) for x in cmd],check=True,text=True,**kwargs)

class Cloudflare:
    def __init__(self, binary, home=None):
        self.binary=binary; self.home=Path(home or Path.home())/'.cloudflared'
        self.cert=self.home/'cert.pem'
    def call(self,*args,**kwargs): return run([self.binary,'tunnel',*args],**kwargs)
    def login(self):
        if not self.cert.is_file():
            if not sys.stdin.isatty(): raise RuntimeError('No Cloudflare certificate. Run setup interactively as your normal user to authorize in your browser.')
            print('Authorize your Cloudflare zone in the browser. If it does not open, follow the URL printed below.',flush=True)
            self.call('login')
        if not self.cert.is_file(): raise RuntimeError('Cloudflare account certificate not found after login: '+str(self.cert))
    def tunnel(self,name):
        def lookup():
            records=json.loads(self.call('list','--name',name,'--output','json',capture_output=True).stdout)
            return [r for r in records if r.get('name')==name and r.get('deleted_at') in (None,'','0001-01-01T00:00:00Z',False)]
        records=lookup()
        if not records:
            self.call('create',name)
            records=lookup()
        if len(records)!=1: raise RuntimeError('Could not uniquely resolve tunnel '+name)
        ident=str(uuid.UUID(str(records[0]['id'])))
        secret=self.home/(ident+'.json')
        if not secret.is_file(): raise RuntimeError(f'Tunnel {name} exists but credentials are missing: {secret}. Recover the original credentials or use another installation hostname.')
        return ident,secret
    def dns(self,ident,host):
        # Never pass --overwrite-dns: a conflicting record is an operator decision.
        self.call('route','dns',ident,host)

def config_for(role,ident,routes):
    return {'tunnel':ident,'credentials-file':f'/run/credentials/universal-sandbox-tunnel@{role}.service/tunnel.json','ingress':[{'hostname':h,'service':f'http://127.0.0.1:{port}'} for h,port in routes]+[{'service':'http_status:404'}]}

def unit_for(binary):
    if not re.fullmatch(r'/[A-Za-z0-9_./+-]+',binary): raise ValueError('Unsupported cloudflared executable path')
    return f'''[Unit]
Description=Universal Sandbox Cloudflare Named Tunnel (%i)
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
DynamicUser=yes
LoadCredential=tunnel.json:{CONFIG}/%i.credentials.json
ExecStart={binary} tunnel --no-autoupdate --config {CONFIG}/%i.yml run
Restart=always
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
'''

def install_services(binary,configs):
    sudo=[] if os.geteuid()==0 else ['sudo']
    # The account certificate remains in the operator's home, outside this directory.
    run(sudo+['install','-d','-m','0755',CONFIG])
    with tempfile.TemporaryDirectory(prefix='sandbox-tunnels-') as tmp:
        root=Path(tmp)
        unit=root/'unit'; unit.write_text(unit_for(binary))
        run(sudo+['install','-m','0644',unit,UNIT])
        for role,(ident,secret,routes) in configs.items():
            # JSON is a valid YAML representation; no hand-interpolated hostnames.
            config=root/(role+'.yml'); config.write_text(json.dumps(config_for(role,ident,routes),indent=2)+'\n')
            run(sudo+['install','-m','0600',secret,CONFIG/(role+'.credentials.json')])
            run(sudo+['install','-m','0644',config,CONFIG/(role+'.yml')])
    run(sudo+['systemctl','daemon-reload'])
    for role in configs:
        service=f'universal-sandbox-tunnel@{role}.service'
        run(sudo+['systemctl','enable',service]); run(sudo+['systemctl','restart',service]); run(sudo+['systemctl','is-active','--quiet',service])

def check_public(main,maintenance,auth,maintenance_auth,wildcard_zone=None):
    def read(url):
        with urllib.request.urlopen(url,timeout=10) as r: return json.load(r)
    for host in (main,maintenance):
        base='https://'+host
        doc=read(base+'/.well-known/oauth-protected-resource/mcp')
        if doc.get('resource')!=base+'/mcp': raise RuntimeError('Wrong public MCP metadata at '+host)
        try: urllib.request.urlopen(urllib.request.Request(base+'/mcp',data=b'{}',headers={'Content-Type':'application/json'}),timeout=10).close()
        except urllib.error.HTTPError as e:
            if e.code!=401: raise
        else: raise RuntimeError('Expected OAuth challenge at '+host)
    for host,realm in ((auth,'sandbox'),(maintenance_auth,'maintenance')):
        issuer=f'https://{host}/realms/{realm}'
        if read(issuer+'/.well-known/openid-configuration').get('issuer')!=issuer: raise RuntimeError('Wrong public issuer: '+issuer)
    if wildcard_zone:
        # Unknown child must not become an unauthenticated service. This does not deploy a child.
        url=f'https://mcp-probe-{uuid.uuid4().hex[:12]}.{wildcard_zone}/mcp'
        try: urllib.request.urlopen(url,timeout=10).close()
        except urllib.error.HTTPError as e:
            if e.code!=404: raise
        else: raise RuntimeError('Expected unknown child to return 404')

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--login-only',action='store_true'); p.add_argument('--main'); p.add_argument('--auth'); p.add_argument('--maintenance'); p.add_argument('--maintenance-auth'); p.add_argument('--zone'); p.add_argument('--wildcard',action='store_true'); a=p.parse_args()
    binary=shutil.which('cloudflared')
    if not binary: raise RuntimeError('cloudflared is required on the host. See the official package instructions in README.')
    cf=Cloudflare(str(Path(binary).resolve()))
    fields=(a.main,a.auth,a.maintenance,a.maintenance_auth,a.zone)
    if not a.login_only or any(fields):
        if not all(fields): p.error('All four hostnames and --zone required')
        plan=route_plan(*fields,a.wildcard)
    cf.login()
    if a.login_only: return
    stem='universal-sandbox-'+hashlib.sha256(a.main.encode()).hexdigest()[:12]
    configs={}
    for role,routes in plan.items():
        ident,secret=cf.tunnel(stem+'-'+role); configs[role]=(ident,secret,routes)
        for h,_ in routes: cf.dns(ident,h)
    install_services(cf.binary,configs)
    print('Named tunnels started; waiting for public HTTPS/OAuth verification.',flush=True)
    for attempt in range(12):
        try:
            check_public(a.main,a.maintenance,a.auth,a.maintenance_auth,a.zone if a.wildcard else None)
            print('Public MCP, OAuth and selected DNS routes verified.'); return
        except Exception as e:
            print(f'Public check {attempt+1}/12: {e}',file=sys.stderr,flush=True)
            if attempt<11: time.sleep(10)
    raise RuntimeError('Public verification not yet successful; tunnels/configuration retained. Inspect DNS, TLS and service logs; retry setup:tunnel.')

if __name__=='__main__':
    try: main()
    except (ValueError,RuntimeError,subprocess.CalledProcessError,OSError) as exc:
        print('Named tunnel setup:',exc,file=sys.stderr); sys.exit(1)
