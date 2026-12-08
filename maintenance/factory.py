"""Rootless Podman factory. No host paths, Docker socket or credentials in child containers."""
from __future__ import annotations
import json, os, re, secrets, shutil, stat, subprocess, tempfile, time, zipfile
from pathlib import Path, PurePosixPath
from threading import RLock
import httpx
from .gpu import policy_from, device_args, gpu_info, QUERY_ARGS

SLUG=re.compile(r'[a-z][a-z0-9-]{0,38}[a-z0-9]|[a-z]')
def slug(value):
    if not isinstance(value,str) or not SLUG.fullmatch(value): raise ValueError('Name: 1–40 lowercase ASCII letters/digits/hyphens, beginning with a letter')
    return value

def atomic_json(path, value):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(dir=path.parent,prefix='.tmp-')
    try:
        with os.fdopen(fd,'w') as f: json.dump(value,f,indent=2); f.flush(); os.fsync(f.fileno())
        os.replace(name,path)
    finally: Path(name).unlink(missing_ok=True)

def safe_extract(archive, target, max_bytes=2*1024**3, max_files=100000):
    """Extract regular files/directories only. Never preserve archive ownership or special permissions."""
    target=Path(target)
    target.mkdir(mode=0o700,parents=True,exist_ok=False)
    try:
        with zipfile.ZipFile(archive) as z:
            entries=z.infolist()
            if max_files and len(entries)>max_files: raise ValueError('Too many ZIP entries')
            if max_bytes and sum(i.file_size for i in entries)>max_bytes: raise ValueError('Uncompressed ZIP exceeds configured limit')
            total=0; seen=set()
            for i in entries:
                p=PurePosixPath(i.filename)
                mode=(i.external_attr>>16)&0xffff
                kind=stat.S_IFMT(mode)
                if (not p.parts or p.is_absolute() or '..' in p.parts or '\\' in i.filename or '\x00' in i.filename or
                    kind not in (0,stat.S_IFREG,stat.S_IFDIR) or (kind==stat.S_IFDIR and not i.is_dir()) or (kind==stat.S_IFREG and i.is_dir())):
                    raise ValueError('Unsafe ZIP entry')
                dest=target.joinpath(*p.parts)
                if p in seen: raise ValueError('Duplicate ZIP entry')
                seen.add(p)
                if i.is_dir(): dest.mkdir(parents=True,exist_ok=True); continue
                dest.parent.mkdir(parents=True,exist_ok=True)
                with z.open(i) as src,dest.open('xb') as out:
                    while chunk:=src.read(1024*1024):
                        total+=len(chunk)
                        if max_bytes and total>max_bytes: raise ValueError('Expanded ZIP exceeds configured limit')
                        out.write(chunk)
                dest.chmod(0o755 if mode&0o111 else 0o644)
        if not (target/'Dockerfile').is_file(): raise ValueError('Dockerfile must be at the ZIP root')
    except BaseException:
        shutil.rmtree(target,ignore_errors=True); raise


def parse_rpc(response):
    response.raise_for_status()
    if 'application/json' in response.headers.get('content-type',''):
        return response.json()
    for line in response.text.splitlines():
        if line.startswith('data:'):
            obj=json.loads(line[5:].strip())
            if isinstance(obj,dict) and ('result' in obj or 'error' in obj): return obj
    raise ValueError('MCP server did not return JSON-RPC')


def probe(port, public_host, wait=90):
    """Test real streamable HTTP MCP initialization and tools/list before publication."""
    url=f'http://127.0.0.1:{port}/mcp'; deadline=time.monotonic()+wait; error='not ready'
    while True:
        try:
            with httpx.Client(timeout=8,trust_env=False) as c:
                headers={'Host':public_host,'Accept':'application/json, text/event-stream','Content-Type':'application/json'}
                r=c.post(url,headers=headers,json={'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-03-26','capabilities':{},'clientInfo':{'name':'factory-probe','version':'1.0'}}})
                obj=parse_rpc(r)
                if 'result' not in obj or 'protocolVersion' not in obj['result']: raise ValueError('MCP initialize failed')
                headers['MCP-Protocol-Version']=obj['result']['protocolVersion']
                if r.headers.get('mcp-session-id'): headers['Mcp-Session-Id']=r.headers['mcp-session-id']
                c.post(url,headers=headers,json={'jsonrpc':'2.0','method':'notifications/initialized'}).raise_for_status()
                tools=parse_rpc(c.post(url,headers=headers,json={'jsonrpc':'2.0','id':2,'method':'tools/list','params':{}}))
                items=tools.get('result',{}).get('tools')
                if not isinstance(items,list): raise ValueError('MCP tools/list failed')
                if headers.get('Mcp-Session-Id'):
                    try: c.delete(url,headers=headers)
                    except httpx.HTTPError: pass
                return {'tools':[str(x.get('name','')) for x in items if isinstance(x,dict)],'protocol':obj['result']['protocolVersion']}
        except (httpx.HTTPError,ValueError,KeyError,TypeError) as e: error=str(e)
        if time.monotonic()>=deadline: raise RuntimeError('MCP readiness failed: '+error)
        time.sleep(2)


class Keycloak:
    def __init__(self, base, realm, admin_secret, callback):
        self.base=base.rstrip('/'); self.realm=realm; self.secret=admin_secret; self.callback=callback
    def provision(self,name,resource):
        """Dedicated realm service account; only client management permissions, no master admin."""
        cid='factory-'+slug(name)
        subject={'name':'usm-subject','protocol':'openid-connect','protocolMapper':'oidc-sub-mapper','config':{'access.token.claim':'true','lightweight.claim':'true','introspection.token.claim':'true'}}
        with httpx.Client(timeout=20,trust_env=False) as c:
            r=c.post(f'{self.base}/realms/{self.realm}/protocol/openid-connect/token',data={'grant_type':'client_credentials','client_id':'factory-provisioner','client_secret':self.secret}); r.raise_for_status()
            headers={'Authorization':'Bearer '+r.json()['access_token']}
            root=f'{self.base}/admin/realms/{self.realm}/clients'
            r=c.get(root,params={'clientId':cid,'exact':'true'},headers=headers); r.raise_for_status()
            found=[x for x in r.json() if x.get('clientId')==cid]
            marker='Managed by Universal Sandbox Factory: '+resource
            if not found:
                secret=secrets.token_urlsafe(32)
                r=c.post(root,headers=headers,json={'clientId':cid,'description':marker,'enabled':True,'protocol':'openid-connect','publicClient':False,'secret':secret,'clientAuthenticatorType':'client-secret','standardFlowEnabled':True,'directAccessGrantsEnabled':False,'implicitFlowEnabled':False,'serviceAccountsEnabled':False,'consentRequired':True,'redirectUris':[self.callback],'webOrigins':[],'attributes':{'pkce.code.challenge.method':'S256'},'defaultClientScopes':['profile','factory:use'],'optionalClientScopes':['offline_access'],'protocolMappers':[{'name':'factory-resource','protocol':'openid-connect','protocolMapper':'oidc-audience-mapper','config':{'included.custom.audience':resource,'access.token.claim':'true','id.token.claim':'false'}},{'name':'owner-username','protocol':'openid-connect','protocolMapper':'oidc-usermodel-property-mapper','config':{'user.attribute':'username','claim.name':'preferred_username','jsonType.label':'String','access.token.claim':'true','id.token.claim':'false'}},subject]}); r.raise_for_status()
                return {'client_id':cid,'client_secret':secret}
            if len(found)!=1 or found[0].get('description')!=marker: raise RuntimeError('OAuth client name collision; operator must inspect Keycloak')
            endpoint=root+'/'+found[0]['id']+'/protocol-mappers/models'
            def lookup():
                response=c.get(endpoint,headers=headers); response.raise_for_status()
                matches=[m for m in response.json() if m.get('name')==subject['name']]
                if len(matches)>1 or (matches and (matches[0].get('protocolMapper')!=subject['protocolMapper'] or matches[0].get('protocol')!=subject['protocol'])):
                    raise RuntimeError('Dedicated Subject mapper collision; operator must inspect Keycloak')
                return matches[0] if matches else None
            def correct(m):
                return m is not None and all(m.get('config',{}).get(k)==v for k,v in subject['config'].items())
            mapper=lookup()
            if mapper is None:
                c.post(endpoint,headers=headers,json=subject).raise_for_status()
            elif not correct(mapper):
                c.put(endpoint+'/'+mapper['id'],headers=headers,json={**mapper,'config':{**mapper.get('config',{}),**subject['config']}}).raise_for_status()
            if not correct(lookup()): raise RuntimeError('Dedicated Subject mapper not persisted')
            r=c.get(root+'/'+found[0]['id']+'/client-secret',headers=headers); r.raise_for_status()
            return {'client_id':cid,'client_secret':r.json()['value']}

# Use a private user-mode network per child rather than a named rootless
# bridge. The latter requires Podman's shared rootless-netns Pasta PID file,
# which some distribution security profiles reject in our custom runtime dir.
# slirp4netns is installed by our Podman 4/5 host installer. Podman 6 removed it.
NETWORK_PROBE_IMAGE = 'docker.io/library/python:3.12-slim-bookworm'
NETWORK_PROBE_SERVER = """
from http.server import BaseHTTPRequestHandler, HTTPServer
import sys
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        data=sys.argv[1].encode()
        self.send_response(200)
        self.send_header('Content-Length',str(len(data)))
        self.end_headers(); self.wfile.write(data)
HTTPServer(('0.0.0.0',8000),Handler).serve_forever()
"""


def network_mode(version):
    match = re.search(r'\bpodman version (\d+)\.', version, re.IGNORECASE)
    if not match or int(match.group(1)) < 4:
        raise RuntimeError('Expected Podman version 4 or newer')
    if int(match.group(1)) < 6:
        return 'slirp4netns:allow_host_loopback=false'
    # Direct Pasta (not a named bridge); no automatic outbound port forwarding
    # or explicit map-gw. Podman defaults to --no-map-gw.
    return 'pasta:-T,none,-U,none'


class Factory:
    def __init__(self,state,zone,oidc,settings=None,gpu_policy=None):
        self.state=Path(state); self.state.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.zone=zone; self.oidc=oidc; self.settings=settings or {}; self.lock=RLock()
        self.gpu_policy=policy_from(gpu_policy or {})
        self.registry_path=self.state/'registry.json'; self.credentials=self.state/'credentials'; self.credentials.mkdir(mode=0o700,exist_ok=True); self.runtime_env=self.state/'runtime-env'; self.runtime_env.mkdir(mode=0o700,exist_ok=True)
    def host(self,name): return 'mcp-'+slug(name)+'.'+self.zone
    def resource(self,name): return 'https://'+self.host(name)+'/mcp'
    def registry(self): return json.loads(self.registry_path.read_text()) if self.registry_path.exists() else {}
    def save(self,data): atomic_json(self.registry_path,data)
    def public(self,name,entry):
        return {'name':name,'url':self.resource(name),'client_id':'factory-'+name,'published':entry.get('published',False),'active':entry.get('active'),'previous':entry.get('previous')}
    def list(self): return [self.public(n,e) for n,e in self.registry().items()]
    def lookup(self,name):
        e=self.registry().get(slug(name))
        return e['active'] if e and e.get('published') else None
    def podman(self,args,log=None,check=True):
        # Never pass OAuth/admin/tunnel secrets to a Dockerfile or container.
        env={k:os.environ[k] for k in ('HOME','USER','LOGNAME','PATH','XDG_RUNTIME_DIR','LANG','TMPDIR') if k in os.environ}
        if log:
            with open(log,'ab') as out: return subprocess.run(['podman','--cgroup-manager=cgroupfs',*args],stdout=out,stderr=subprocess.STDOUT,check=check,env=env)
        return subprocess.run(['podman','--cgroup-manager=cgroupfs',*args],capture_output=True,text=True,check=check,env=env)
    def port(self,container,port):
        output=self.podman(['port',container,f'{port}/tcp']).stdout.strip().splitlines()
        for line in output:
            if line.startswith('127.0.0.1:'):
                n=int(line.rsplit(':',1)[1]);
                if 1<=n<=65535: return n
        raise RuntimeError('Expected loopback-only Podman port mapping')
    def network_mode(self):
        return network_mode(self.podman(['--version']).stdout)
    def probe_network(self,mode,gpu=False,log=None,egress=False):
        """Actually start a disposable container with the chosen network + port.
        No global network configuration, host mounts or privileged containers.
        The caller holds the Factory deployment lock during a deploy.
        """
        if mode not in ('slirp4netns:allow_host_loopback=false','pasta:-T,none,-U,none'):
            raise ValueError('Unsupported Factory network mode')
        if self.podman(['info','--format','{{.Host.Security.Rootless}}']).stdout.strip()!='true':
            raise RuntimeError('Factory network probe requires rootless Podman')
        ident='usm-network-probe-'+secrets.token_hex(8)
        nonce=secrets.token_hex(16)
        command=['run','-d','--name',ident,'--label','io.universal-sandbox.factory=true',
                 '--pull=missing','--security-opt=no-new-privileges','--cap-drop=ALL',
                 '--network='+mode,'--publish','127.0.0.1::8000/tcp','--user','10001:10001']
        if gpu: command.extend(device_args(self.gpu_policy))
        if log:
            with open(log,'a') as f: f.write('\nRootless network preflight: '+mode+'\n')
        created=False
        try:
            self.podman([*command,NETWORK_PROBE_IMAGE,'python','-u','-c',NETWORK_PROBE_SERVER,nonce],log)
            created=True
            port=self.port(ident,8000)
            deadline=time.monotonic()+30
            with httpx.Client(timeout=3,trust_env=False,follow_redirects=False) as c:
                while True:
                    try:
                        r=c.get(f'http://127.0.0.1:{port}/')
                        if r.status_code==200 and r.text==nonce: break
                    except httpx.HTTPError: pass
                    if time.monotonic()>=deadline:
                        raise RuntimeError('Factory network probe: no verified response on published loopback port')
                    time.sleep(.25)
            result={'network_mode':mode,'loopback_http':True,'rootless':True}
            if gpu: result['gpu']=self.check_gpu(ident)
            if egress:
                # Explicit test of the actual public dependency of Stable Audio.
                code="import urllib.request; r=urllib.request.urlopen('https://huggingface.co/api/models/stabilityai/stable-audio-3-optimized',timeout=20); assert r.status==200; print('HTTPS PASS')"
                out=self.podman(['exec',ident,'python','-c',code])
                if 'HTTPS PASS' not in out.stdout: raise RuntimeError('Factory outbound HTTPS verification failed')
                result['huggingface_https']=True
            if log:
                with open(log,'a') as f: f.write('Rootless network preflight PASS\n')
            return result
        finally:
            # Clean up only the random disposable probe, never user containers,
            # networks, persistent volumes or all Podman state.
            cleanup=self.podman(['rm','-f',ident],log,check=False)
            if created and cleanup.returncode!=0:
                raise RuntimeError('Factory network probe cleanup failed; inspect the disposable probe '+ident)
    def check_gpu(self,container):
        result=self.podman(['exec',container,*QUERY_ARGS])
        return gpu_info(result.stdout)
    def activate(self,record,name):
        if record.get('gpu',False):
            device_args(self.gpu_policy)
            if record.get('gpu_device')!=self.gpu_policy['device']:
                raise RuntimeError('GPU policy changed: redeploy this revision with the current device')
        r=self.podman(['inspect','--format','{{.State.Running}}',record['container']]);
        if r.stdout.strip()!='true': self.podman(['start',record['container']])
        record=dict(record)
        record['local_port']=self.port(record['container'],record['container_port'])
        record['probe']=probe(record['local_port'],self.host(name))
        if record.get('gpu',False): record['gpu_probe']=self.check_gpu(record['container'])
        return record
    def public_check(self,name):
        """Verify actual external DNS/TLS/tunnel and resource metadata, without sending credentials."""
        base='https://'+self.host(name)
        try:
            with httpx.Client(timeout=8,trust_env=False,follow_redirects=False) as c:
                md=c.get(base+'/.well-known/oauth-protected-resource/mcp'); md.raise_for_status()
                if md.json().get('resource')!=self.resource(name): raise ValueError('Incorrect public resource metadata')
                auth=c.post(base+'/mcp',json={'jsonrpc':'2.0','id':1,'method':'initialize','params':{}})
                if auth.status_code!=401 or 'resource_metadata=' not in auth.headers.get('www-authenticate',''): raise ValueError('Expected public OAuth challenge')
            return {'verified':True}
        except (httpx.HTTPError,ValueError) as e:
            return {'verified':False,'error':str(e),'note':'Local build and route installed; check DNS, TLS and tunnel.'}
    def deploy(self,name,archive,port,log,persistent_data=False,gpu=False):
        name=slug(name)
        if type(port) is not int or not 1<=port<=65535: raise ValueError('Invalid container port')
        if type(gpu) is not bool: raise ValueError('gpu must be boolean')
        gpu_args=device_args(self.gpu_policy) if gpu else []
        with self.lock:
            data=self.registry(); old=data.get(name,{}); rev=secrets.token_hex(8)
            container=f'usm-{name}-{rev}'; image='localhost/'+container+':release'; old_stopped=False
            mode=self.network_mode()
            with tempfile.TemporaryDirectory(dir=self.state,prefix='build-') as tmp:
                src=Path(tmp)/'source'
                safe_extract(archive,src,int(self.settings.get('FACTORY_MAX_EXPANDED','2147483648')),int(self.settings.get('FACTORY_MAX_FILES','100000')))
                self.probe_network(mode,gpu=gpu,log=log)
                try:
                    self.podman(['build','--force-rm','-t',image,str(src)],log)
                    run=['run','-d','--name',container,'--label','io.universal-sandbox.factory=true','--security-opt=no-new-privileges','--cap-drop=ALL','--network='+mode,'--restart=unless-stopped','--publish',f'127.0.0.1::{port}/tcp','--env','PUBLIC_HOST='+self.host(name),'--env','PUBLIC_BASE_URL=https://'+self.host(name)]
                    run.extend(gpu_args)
                    for key,flag,default,policy_key in [('FACTORY_MEMORY','--memory','2g','memory'),('FACTORY_CPUS','--cpus','2','cpus'),('FACTORY_PIDS','--pids-limit','512','pids')]:
                        v=self.gpu_policy[policy_key] if gpu else self.settings.get(key,default)
                        if v not in ('','0'): run.extend([flag,v])
                        elif gpu and policy_key=='pids': run.extend([flag,'-1'])
                    runtime=self.runtime_env/(name+'.env')
                    if runtime.is_file() and not runtime.is_symlink(): run.extend(['--env-file',str(runtime)])
                    if persistent_data:
                        self.podman(['volume','create','usm-data-'+name],log)
                        run.extend(['--volume','usm-data-'+name+':/data:U'])
                    if old.get('active') and old.get('published') and (persistent_data or old['active'].get('persistent_data')):
                        self.podman(['stop',old['active']['container']],log); old_stopped=True
                    self.podman([*run,image],log)
                    local=self.port(container,port); result=probe(local,self.host(name))
                    devices=self.check_gpu(container) if gpu else None
                    creds=self.oidc.provision(name,self.resource(name)); atomic_json(self.credentials/(name+'.json'),creds)
                    record={'container':container,'image':image,'container_port':port,'local_port':local,'revision':rev,'probe':result,'deployed_at':time.time(),'persistent_data':bool(persistent_data),'network':None,'network_mode':mode}
                    record.update(gpu=gpu)
                    if gpu: record.update(gpu_device=self.gpu_policy['device'],gpu_probe=devices)
                    data[name]={'published':True,'active':record,'previous':old.get('active')}; self.save(data)
                except BaseException:
                    self.podman(['rm','-f',container],log,check=False); self.podman(['rmi',image],log,check=False)
                    if old_stopped:
                        old['active']=self.activate(old['active'],name); data[name]=old; self.save(data)
                    raise
            # Only change the public route after the candidate passes the MCP probe and OAuth provisioning.
            if old.get('active'): self.podman(['stop',old['active']['container']],log,check=False)
            if old.get('previous'):
                self.podman(['rm','-f',old['previous']['container']],log,check=False)
                if old['previous'].get('network'): self.podman(['network','rm',old['previous']['network']],log,check=False)
                self.podman(['rmi',old['previous']['image']],log,check=False)
            return dict(self.public(name,data[name]),public_check=self.public_check(name))
    def rollback(self,name):
        with self.lock:
            data=self.registry(); entry=data[slug(name)]; old=entry.get('previous')
            if not old: raise ValueError('No previous successful revision')
            current=entry['active']
            stopped=False
            if entry.get('published') and (current.get('persistent_data') or old.get('persistent_data')):
                self.podman(['stop',current['container']]); stopped=True
            try: candidate=self.activate(old,name)
            except BaseException:
                self.podman(['stop',old['container']],check=False)
                if stopped:
                    entry['active']=self.activate(current,name); self.save(data)
                raise
            entry.update(active=candidate,previous=current,published=True); self.save(data)
            self.podman(['stop',current['container']],check=False)
            return self.public(name,entry)
    def stop(self,name):
        with self.lock:
            data=self.registry(); entry=data[slug(name)]; entry['published']=False; self.save(data)
            self.podman(['stop',entry['active']['container']],check=False)
            return self.public(name,entry)
    def start(self,name):
        with self.lock:
            data=self.registry(); entry=data[slug(name)]; entry['active']=self.activate(entry['active'],name); entry['published']=True; self.save(data); return self.public(name,entry)
    def logs(self,name,lines=100):
        entry=self.registry()[slug(name)]
        if type(lines) is not int or not 1<=lines<=5000: raise ValueError('Invalid line count')
        r=self.podman(['logs','--tail',str(lines),entry['active']['container']],check=False); return {'stdout':r.stdout,'stderr':r.stderr,'returncode':r.returncode}
    def reconcile(self):
        # Repair published child processes only; do not publish or start intentionally stopped apps.
        with self.lock:
            for name,entry in self.registry().items():
                if entry.get('published'):
                    try:
                        active=entry['active']; running=self.podman(['inspect','--format','{{.State.Running}}',active['container']]).stdout.strip()=='true'
                        if not running or self.port(active['container'],active['container_port'])!=active['local_port']:
                            self.start(name)
                    except Exception: pass
