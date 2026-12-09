"""Rootless Podman factory. No host paths, Docker socket or credentials in child containers."""
from __future__ import annotations
import json, logging, os, re, secrets, shutil, stat, subprocess, tempfile, time, zipfile
from pathlib import Path, PurePosixPath
from threading import RLock
import httpx
from .gpu import policy_from, device_args, gpu_info, QUERY_ARGS
from .cgroups import resource_limits, verify_limits, LIMIT_PROBE
from .sources import SourceStore, origin_from, ttl, DEFAULT_TTL

LOG=logging.getLogger(__name__)
VOLUME_OWNER='io.universal-sandbox.volume-owner'
FACTORY_LABEL='io.universal-sandbox.factory'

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
        # Persist the directory entry as well as the contents across host crashes.
        dfd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY)
        try: os.fsync(dfd)
        finally: os.close(dfd)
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
    backend="podman"
    def __init__(self,state,zone,oidc,settings=None,gpu_policy=None):
        self.state=Path(state); self.state.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.zone=zone; self.oidc=oidc; self.settings=settings or {}; self.lock=RLock()
        self.gpu_policy=policy_from(gpu_policy or {})
        self.registry_path=self.state/'registry.json'; self.credentials=self.state/'credentials'; self.credentials.mkdir(mode=0o700,exist_ok=True); self.runtime_env=self.state/'runtime-env'; self.runtime_env.mkdir(mode=0o700,exist_ok=True)
        self.transactions=self.state/'transactions'; self.transactions.mkdir(mode=0o700,exist_ok=True)
        self.reserved_names=lambda: set()
        source_root=Path(self.settings.get('FACTORY_SOURCES_DIR') or self.state/'sources')
        self.sources=SourceStore(source_root,source_root/'.exports',self.settings.get('FACTORY_MAX_UPLOAD','536870912'))
        # Real services/fixtures supply the dedicated systemd delegation callback.
        # Unit tests can still exercise the Factory with a fake Podman.
        self.cgroup_delegate=None
        self._cgroup_parent=None
        self._cgroup_lock=RLock()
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
    def delegated_parent(self):
        if self.cgroup_delegate is None: return None
        with self._cgroup_lock:
            if self._cgroup_parent is None:
                self._cgroup_parent=self.cgroup_delegate()
            return self._cgroup_parent
    def podman(self,args,log=None,check=True):
        # Set up delegation BEFORE any Podman subprocess (even info/exists can
        # create a rootless pause process, which must not occupy the service root).
        self.delegated_parent()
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
    def runtime_args(self,gpu=False):
        args=device_args(self.gpu_policy) if gpu else []
        limits,expected=resource_limits(self.settings,self.gpu_policy,gpu)
        if self.cgroup_delegate is not None:
            # Leave conmon in the supervisor leaf; every payload receives its own
            # cgroup under the explicit parent, with a private cgroup namespace.
            args.extend(['--cgroups=no-conmon','--cgroupns=private','--cgroup-parent='+self.delegated_parent()])
        return [*args,*limits],expected
    def probe_network(self,mode,gpu=False,log=None,egress=False):
        """Actually start a disposable container with the chosen network + port.
        No global network configuration, host mounts or privileged containers.
        The caller holds the Factory deployment lock during a deploy.
        """
        if mode not in ('slirp4netns:allow_host_loopback=false','pasta:-T,none,-U,none','docker-isolated'):
            raise ValueError('Unsupported Factory network mode')
        if self.backend=='docker': self.delegated_parent()
        elif self.podman(['info','--format','{{.Host.Security.Rootless}}']).stdout.strip()!='true':
            raise RuntimeError('Factory network probe requires rootless Podman')
        ident='usm-network-probe-'+secrets.token_hex(8)
        nonce=secrets.token_hex(16)
        command=['run','-d','--name',ident,'--label','io.universal-sandbox.factory=true',
                 '--pull=missing','--security-opt=no-new-privileges','--cap-drop=ALL',
                 '--network='+mode,'--publish','127.0.0.1::8000/tcp','--user','10001:10001']
        runtime_args,expected_limits=self.runtime_args(gpu)
        command.extend(runtime_args)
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
            result={'network_mode':mode,'loopback_http':True,'rootless':self.backend=='podman'}
            if self.cgroup_delegate is not None or self.backend=='docker':
                output=self.podman(['exec',ident,'python','-c',LIMIT_PROBE]).stdout
                result['cgroup_limits']=verify_limits(expected_limits,json.loads(output))
                if log:
                    with open(log,'a') as f: f.write('Rootless cgroup preflight PASS: '+json.dumps(result['cgroup_limits'])+'\n')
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
    def check_activation_policy(self,record):
        if record.get('gpu',False):
            device_args(self.gpu_policy)
            if record.get('gpu_device')!=self.gpu_policy['device']:
                raise RuntimeError('GPU policy changed: redeploy this revision with the current device')
    def activate(self,record,name):
        self.check_activation_policy(record)
        if record.get('persistent_data'):
            volume=self.ensure_volume(name,required=True)
            self.assert_volume_writers(volume,allowed=(record['container'],))
        if not self.exists('container',record['container']): raise RuntimeError('Retained container missing; redeploy reviewed source: '+record['container'])
        if not self.running(record['container']):
            if record.get('cgroup_parent'):
                if self.cgroup_delegate is None or self.delegated_parent()!=record['cgroup_parent']:
                    raise RuntimeError('Retained revision requires its original delegated cgroup parent; redeploy reviewed source')
            self.podman(['start',record['container']])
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
    def exists(self,kind,name):
        """Podman exists: 0 = present, 1 = absent, 125 (etc.) = real failure."""
        if kind not in ('container','image','volume','network'):
            raise ValueError('Unsupported Podman resource kind')
        r=self.podman([kind,'exists',name],check=False)
        if r.returncode==0: return True
        if r.returncode==1: return False
        raise RuntimeError(f'Cannot inspect Podman {kind} {name} (exit {r.returncode})')

    def verify_volume(self,name):
        volume='usm-data-'+slug(name)
        raw=self.podman(['volume','inspect',volume]).stdout
        try:
            items=json.loads(raw)
            if not isinstance(items,list) or len(items)!=1 or not isinstance(items[0],dict): raise ValueError()
            v=items[0]
            labels=v.get('Labels') or {}; opts=v.get('Options') or {}
            if (v.get('Name')!=volume or v.get('Driver')!='local' or v.get('Scope','local')!='local'
                    or not isinstance(labels,dict) or not isinstance(opts,dict) or opts
                    or v.get('Anonymous',False)
                    or labels.get(VOLUME_OWNER,name)!=name
                    or labels.get(FACTORY_LABEL,'true')!='true'):
                raise ValueError()
            # Older Factory releases created unlabeled local volumes in the dedicated
            # rootless account. Accept exactly that legacy case, never adopt a bind
            # mount, plugin/remote volume, or differently owned labeled volume.
            if labels and VOLUME_OWNER not in labels and FACTORY_LABEL not in labels:
                raise ValueError()
        except (ValueError,TypeError,KeyError):
            raise RuntimeError('Unsafe or unexpected persistent volume '+volume) from None
        return volume

    def ensure_volume(self,name,required=False,log=None):
        volume='usm-data-'+slug(name)
        present=self.exists('volume',volume)
        if not present:
            if required:
                raise RuntimeError('Persistent volume missing: '+volume+'; refusing to create empty replacement; restore data first')
            # --ignore is idempotent on Podman 4/5/6 and also handles a create race.
            # Do NOT ignore any nonzero storage/permission failure.
            self.podman(['volume','create','--ignore','--driver','local','--label',FACTORY_LABEL+'=true',
                         '--label',VOLUME_OWNER+'='+name,volume],log)
        self.verify_volume(name)
        if log:
            with open(log,'a') as f: f.write(('Reusing' if present else 'Ensured')+' persistent volume '+volume+'\n')
        return volume

    def assert_volume_writers(self,volume,allowed=()):
        # Query ALL containers (including paused) and inspect exact running state.
        # Never stop an unknown container just because it has mounted our volume.
        names=self.podman(['ps','--all','--filter','volume='+volume,'--format','{{.Names}}']).stdout.splitlines()
        for name in names:
            name=name.strip()
            if name and name not in allowed and self.running(name):
                raise RuntimeError(f'Persistent volume {volume} is in use by another container: {name}')

    def running(self,container):
        if not self.exists('container',container): return False
        value=self.podman(['inspect','--format','{{.State.Running}}',container]).stdout.strip()
        if value not in ('true','false'): raise RuntimeError('Cannot determine container state: '+container)
        return value=='true'

    def stop_checked(self,container,log=None):
        if self.running(container):
            r=self.podman(['stop',container],log,check=False)
            # A nonzero stop result can race an already completed stop. Only
            # observed stopped state counts, never return code alone.
            if self.running(container): raise RuntimeError(f'Container still running after stop: {container} (exit {r.returncode})')

    def remove_checked(self,kind,name,log=None):
        if kind not in ('container','image','network'): raise ValueError('Refusing to remove persistent storage')
        if not self.exists(kind,name): return
        if kind=='image':
            # Reproducible builds can share one image ID across revisions. Removing
            # an image by ID (or forcing rmi) could destroy the retained revision.
            # Untag only our exact name when other tags refer to the same image.
            tags=json.loads(self.podman(['image','inspect','--format','{{json .RepoTags}}',name]).stdout) or []
            if not isinstance(tags,list) or name not in tags:
                raise RuntimeError('Cannot verify exact image tag for cleanup: '+name)
            command=['untag',name,name] if len(set(tags))>1 else ['rmi','--no-prune',name]
        else: command={'container':['rm','-f',name],'network':['network','rm',name]}[kind]
        r=self.podman(command,log,check=False)
        if self.exists(kind,name): raise RuntimeError(f'Cleanup failed for {kind} {name} (exit {r.returncode})')

    def cleanup_revision(self,record,log=None):
        self.remove_checked('container',record['container'],log)
        if record.get('network'): self.remove_checked('network',record['network'],log)
        self.remove_checked('image',record['image'],log)

    def tx_path(self,name): return self.transactions/(slug(name)+'.json')

    def tx_write(self,name,tx): atomic_json(self.tx_path(name),tx)

    def tx_clear(self,name):
        self.tx_path(name).unlink(missing_ok=True)
        dfd=os.open(self.transactions,os.O_RDONLY|os.O_DIRECTORY)
        try: os.fsync(dfd)
        finally: os.close(dfd)

    def recover_transaction(self,name,log=None):
        """Recover only the exact candidate and revisions in the durable journal.

        The atomic registry commit is the publication point. Before it, discard
        the uncommitted candidate and restore the old route; after it, retain the
        committed revision and finish retirement. A failure keeps the journal for
        a future recovery attempt. Never delete or recreate persistent data.
        """
        path=self.tx_path(name)
        if not path.exists(): return None
        tx=json.loads(path.read_text()); kind=tx['kind']; old=tx['old']; candidate=tx['candidate']
        if kind not in ('deploy','rollback'): raise RuntimeError('Unknown Factory transaction kind')
        data=self.registry(); current=data.get(name,{})
        previous_revision=(old.get('active') or {}).get('revision')
        active_revision=(current.get('active') or {}).get('revision')
        if active_revision==candidate['revision']:
            if old.get('active'): self.stop_checked(old['active']['container'],log)
            if kind=='deploy' and old.get('previous'): self.cleanup_revision(old['previous'],log)
            self.tx_clear(name)
            return 'committed'
        if active_revision!=previous_revision:
            raise RuntimeError('Registry changed during transaction; operator review required for '+name)
        # On an unsuccessful first deploy, there is no previous route. On an
        # unsuccessful rollback, the candidate is an existing retained revision.
        if kind=='deploy': self.cleanup_revision(candidate,log)
        else: self.stop_checked(candidate['container'],log)
        if old.get('active'):
            if old.get('published'):
                # Probe before republishing; if recovery fails leave it unpublished
                # instead of exposing a stale loopback port to another service.
                unchanged=(current.get('published') and self.running(old['active']['container'])
                           and self.port(old['active']['container'],old['active']['container_port'])==old['active']['local_port'])
                if not unchanged:
                    data[name]={**old,'published':False}; self.save(data)
                    old={**old,'active':self.activate(old['active'],name)}
            else: self.stop_checked(old['active']['container'],log)
            data[name]=old; self.save(data)
        else:
            data.pop(name,None)
            if current: self.save(data)
        self.tx_clear(name)
        return 'restored'

    def recover_before(self,name,log=None):
        try: return self.recover_transaction(name,log)
        except Exception as e:
            raise RuntimeError(f'Pending recovery for {name}; original transaction retained: {e}') from e

    def validate_deploy(self,name,port,persistent_data,gpu):
        name=slug(name)
        if type(port) is not int or not 1<=port<=65535: raise ValueError('Invalid container port')
        if type(gpu) is not bool or type(persistent_data) is not bool: raise ValueError('gpu and persistent_data must be boolean')
        if name in self.reserved_names(): raise ValueError('Name reserved for an external MCP')
        if gpu: device_args(self.gpu_policy)
        return name

    def image_user(self,image):
        return self.podman(['image','inspect','--format','{{.Config.User}}',image]).stdout.strip()

    def check_stateful_user(self,old,image):
        previous=old.get('active') or {}
        if previous.get('persistent_data') and self.image_user(previous['image'])!=self.image_user(image):
            raise RuntimeError('Stateful image USER changed; refusing recursive ownership change without an explicit data migration')

    def capture_candidate_logs(self,container,log):
        if not log: return
        try:
            if self.exists('container',container):
                with open(log,'a') as f: f.write('\nCandidate container logs before cleanup:\n')
                self.podman(['logs','--tail','200',container],log,check=False)
        except Exception as e:
            LOG.warning('Could not collect candidate logs for %s: %s',container,e)

    def deploy(self,name,archive,port,log,persistent_data=False,gpu=False,source_origin=None):
        name=self.validate_deploy(name,port,persistent_data,gpu)
        with self.lock:
            self.recover_before(name,log)
            self.validate_deploy(name,port,persistent_data,gpu)
            data=self.registry(); old=data.get(name,{}); rev=secrets.token_hex(8)
            container=f'usm-{name}-{rev}'; image='localhost/'+container+':release'
            if self.exists('container',container) or self.exists('image',image):
                raise RuntimeError('Generated revision already exists; retry with a fresh deployment')
            # Avoid silently discarding a formerly stateful service's mount when
            # the caller omits persistent_data on a redeploy.
            if (old.get('active') or {}).get('persistent_data') and not persistent_data:
                raise ValueError('Existing service uses persistent_data=true; redeploy with persistent_data=true')
            with tempfile.TemporaryDirectory(dir=self.state,prefix='build-') as tmp:
                src=Path(tmp)/'source'
                meta=self.sources.capture(name,rev,archive,port,persistent_data,gpu,
                    lambda archived:safe_extract(archived,src,int(self.settings.get('FACTORY_MAX_EXPANDED','2147483648')),int(self.settings.get('FACTORY_MAX_FILES','100000'))),origin=source_origin)
                with self.sources.track(name,rev):
                    mode=self.network_mode()
                    if log:
                        with open(log,'a') as f:f.write('Archived source '+rev+' SHA-256 '+meta['sha256']+'\n')
                    self.probe_network(mode,gpu=gpu,log=log)
                    volume=None
                    if persistent_data:
                        volume=self.ensure_volume(name,required=any((old.get(k) or {}).get('persistent_data') for k in ('active','previous')),log=log)
                        self.assert_volume_writers(volume,allowed=tuple((old.get(k) or {}).get('container') for k in ('active','previous')))
                    runtime=self.runtime_env/(name+'.env')
                    if runtime.is_symlink() or (runtime.exists() and not runtime.is_file()):
                        raise RuntimeError('Unsafe runtime environment file')
                    # Validate/provision dedicated OAuth before the costly build. This
                    # is idempotent and does not publish a route or change a client ID.
                    creds=self.oidc.provision(name,self.resource(name)); atomic_json(self.credentials/(name+'.json'),creds)
                    candidate={'container':container,'image':image,'revision':rev,'network':None}
                    self.tx_write(name,{'kind':'deploy','old':old,'candidate':candidate})
                    warnings=[]
                    try:
                        self.podman(['build','--force-rm','-t',image,str(src)],log)
                        image_id=self.podman(['image','inspect','--format','{{.Id}}',image]).stdout.strip().removeprefix('sha256:')
                        if not re.fullmatch(r'[a-f0-9]{64}',image_id):raise RuntimeError('Cannot identify the built image')
                        run=['run','-d','--name',container,'--label','io.universal-sandbox.factory=true','--security-opt=no-new-privileges','--cap-drop=ALL','--network='+mode,'--restart=unless-stopped','--publish',f'127.0.0.1::{port}/tcp','--env','PUBLIC_HOST='+self.host(name),'--env','PUBLIC_BASE_URL=https://'+self.host(name)]
                        runtime_args,_=self.runtime_args(gpu)
                        run.extend(runtime_args)
                        if runtime.is_symlink(): raise RuntimeError('Unsafe runtime environment symlink')
                        if runtime.is_file(): run.extend(['--env-file',str(runtime)])
                        if volume:
                            self.ensure_volume(name,required=True,log=log)
                            self.check_stateful_user(old,image)
                            run.extend(['--volume',volume+':/data:U'])
                        if old.get('active') and (persistent_data or old['active'].get('persistent_data')):
                            # Unpublish before releasing the loopback port; stop even if
                            # the old revision was previously unpublished but still running.
                            data[name]={**old,'published':False}; self.save(data)
                            self.stop_checked(old['active']['container'],log)
                        if volume:
                            if (old.get('previous') or {}).get('persistent_data'):
                                self.stop_checked(old['previous']['container'],log)
                            self.assert_volume_writers(volume)
                        self.podman([*run,image],log)
                        local=self.port(container,port); result=probe(local,self.host(name))
                        devices=self.check_gpu(container) if gpu else None
                        record={**candidate,'backend':self.backend,'source_sha256':meta['sha256'],'source_bytes':meta['bytes'],'image_id':image_id,'container_port':port,'local_port':local,'probe':result,'deployed_at':time.time(),'persistent_data':persistent_data,'network_mode':mode,'gpu':gpu}
                        if self.cgroup_delegate is not None: record['cgroup_parent']=next(x.split('=',1)[1] for x in runtime_args if x.startswith('--cgroup-parent='))
                        if gpu: record.update(gpu_device=self.gpu_policy['device'],gpu_probe=devices)
                        data[name]={'published':True,'active':record,'previous':old.get('active')}; self.save(data)
                    except BaseException as e:
                        self.capture_candidate_logs(container,log)
                        try: recovery=self.recover_transaction(name,log)
                        except Exception as recover:
                            if (self.registry().get(name,{}).get('active') or {}).get('revision')!=rev:
                                raise RuntimeError(f'Deploy failed: {e}; recovery pending: {recover}') from e
                            recovery='committed';warnings.append('Deployment committed; retirement pending: '+str(recover))
                        if recovery!='committed': raise
                        # save() may have committed the registry before a late I/O error.
                        LOG.warning('Deployment %s committed despite late error: %s',name,e)
                    try: self.recover_transaction(name,log)
                    except Exception as e:
                        # Route is already committed. Do not mark the successful
                        # deployment failed or remove the serving candidate.
                        warnings.append('Deployment committed; retirement pending: '+str(e))
                        LOG.warning('%s: %s',name,warnings[-1])
            try: check=self.public_check(name)
            except Exception as e: check={'verified':False,'error':str(e),'note':'Local route committed; external check failed'}
            return dict(self.public(name,self.registry()[name]),public_check=check,warnings=warnings)

    def source_revision(self,name,revision=None):
        name=slug(name)
        if revision is None:
            revision=(self.registry().get(name,{}).get('active') or {}).get('revision')
            if revision is None:raise ValueError('No active revision; specify an archived revision')
        self.sources.metadata(name,revision)
        return name,revision

    def list_source_versions(self,name):
        name=slug(name);registry=self.registry();versions=self.sources.list(name,registry)
        retained={r.get('revision') for r in (registry.get(name,{}).get('active'),registry.get(name,{}).get('previous')) if r}
        for item in versions:
            item['image_export_possible']=bool(item.get('source_available') and (item.get('image_archived') or item['revision'] in retained))
        return versions

    def export_source(self,name,revision,base,ttl_seconds=DEFAULT_TTL):
        name,revision=self.source_revision(name,revision)
        return self.sources.export(name,revision,'source',base,ttl_seconds)

    def export_bundle(self,name,revision,base,include_image=False,ttl_seconds=DEFAULT_TTL,log=None):
        ttl(ttl_seconds)
        with self.lock:
            name,revision=self.source_revision(name,revision)
            if include_image:
                if not self.sources.has_image(name,revision):
                    # No arbitrary caller-controlled image/tag. Old retired revisions can
                    # always rebuild from source, but exact binaries need a retained image.
                    entry=self.registry().get(name,{})
                    rec=next((r for r in (entry.get('active'),entry.get('previous')) if r and r.get('revision')==revision),None)
                    if not rec or not self.exists('image',rec['image']):raise ValueError('Exact image no longer retained; export sources or rebuild the revision')
                    inspection=json.loads(self.podman(['image','inspect',rec['image']]).stdout)
                    if len(inspection)!=1:raise RuntimeError('Expected exactly one Factory image')
                    i=inspection[0];info={'image_id':i['Id'].removeprefix('sha256:'),'os':i['Os'],'architecture':i['Architecture'],'variant':i.get('Variant') or ''}
                    if rec.get('image_id') and rec['image_id']!=info['image_id']:raise RuntimeError('Factory image identity differs from deployment record')
                    self.sources.capture_image(name,revision,info,lambda path:self.podman(['save','--format','oci-archive','--output',str(path),rec['image']],log))
                # Release deployment lock only once the immutable image archive exists.
        return self.sources.export(name,revision,'bundle-image' if include_image else 'bundle',base,ttl_seconds)

    def rebuild_source(self,name,revision,log):
        name=slug(name)
        with self.lock:
            archive,m=self.sources.source(name,revision);p=m['deployment']
            return self.deploy(name,archive,p['container_port'],log,p['persistent_data'],gpu=p['gpu'],source_origin=origin_from(m))

    def import_bundle(self,name,bundle,log):
        name=slug(name)
        with self.sources.imported(bundle) as (archive,m):
            # Imported metadata is not authority: normal target policy and
            # explicit owner action are still required, including GPU policy.
            if m['name']!=name:raise ValueError('Portable bundle name does not match target MCP')
            p=m['deployment']
            return self.deploy(name,archive,p['container_port'],log,p['persistent_data'],gpu=p['gpu'],source_origin=origin_from(m))

    def rollback(self,name):
        name=slug(name)
        with self.lock:
            self.recover_before(name)
            data=self.registry(); entry=data[name]; previous=entry.get('previous')
            if not previous: raise ValueError('No previous successful revision')
            current=entry['active']
            self.check_activation_policy(previous)
            if previous.get('persistent_data'):
                self.ensure_volume(name,required=True)
                if current.get('persistent_data') and self.image_user(current['image'])!=self.image_user(previous['image']):
                    raise RuntimeError('Stateful rollback USER changed; operator data migration required')
            # Record rollback before any stop/start; recovery does not remove a
            # retained previous image/container.
            self.tx_write(name,{'kind':'rollback','old':entry,'candidate':previous})
            warnings=[]
            try:
                if current.get('persistent_data') or previous.get('persistent_data'):
                    data[name]={**entry,'published':False}; self.save(data)
                    self.stop_checked(current['container'])
                candidate=self.activate(previous,name)
                data[name]={**entry,'active':candidate,'previous':current,'published':True,'desired_running':True}; self.save(data)
            except BaseException as e:
                try: recovery=self.recover_transaction(name)
                except Exception as recover:
                    if (self.registry().get(name,{}).get('active') or {}).get('revision')!=previous['revision']:
                        raise RuntimeError(f'Rollback failed: {e}; recovery pending: {recover}') from e
                    recovery='committed';warnings.append('Rollback committed; retirement pending: '+str(recover))
                if recovery!='committed': raise
            try:self.recover_transaction(name)
            except Exception as e:warnings.append('Rollback committed; retirement pending: '+str(e))
            return dict(self.public(name,self.registry()[name]),warnings=warnings)

    def stop(self,name):
        name=slug(name)
        with self.lock:
            self.recover_before(name)
            data=self.registry(); entry=data[name]; entry.update(published=False,desired_running=False); self.save(data)
            self.stop_checked(entry['active']['container'])
            return self.public(name,entry)

    def start(self,name):
        name=slug(name)
        with self.lock:
            self.recover_before(name)
            data=self.registry(); entry=data[name]; active=entry['active']
            self.check_activation_policy(active)
            # Persist desired state, but withhold publication until probing. If a
            # startup fails, reconciliation can retry without a stale public port.
            entry.update(published=False,desired_running=True); self.save(data)
            try: candidate=self.activate(active,name)
            except Exception:
                self.stop_checked(active['container'])
                raise
            entry.update(active=candidate,published=True,desired_running=True); self.save(data)
            return self.public(name,entry)

    def logs(self,name,lines=100):
        entry=self.registry()[slug(name)]
        if type(lines) is not int or not 1<=lines<=5000: raise ValueError('Invalid line count')
        r=self.podman(['logs','--tail',str(lines),entry['active']['container']],check=False); return {'stdout':r.stdout,'stderr':r.stderr,'returncode':r.returncode}

    def reconcile(self):
        try:self.sources.cleanup_exports()
        except Exception:LOG.exception('Source export cleanup failed')
        # Recover an interrupted transaction before ordinary start/stop repair.
        # Every error is visible to journalctl; no automatic deletion of volumes.
        with self.lock:
            pending=set()
            for path in self.transactions.glob('*.json'):
                name=path.stem
                try: self.recover_transaction(slug(name))
                except Exception as e:
                    pending.add(name); LOG.error('Factory recovery pending for %s: %s',name,e)
            for name,entry in self.registry().items():
                if name in pending: continue
                try:
                    active=entry['active']
                    if entry.get('desired_running',entry.get('published')):
                        if not entry.get('published') or not self.running(active['container']) or self.port(active['container'],active['container_port'])!=active['local_port']:
                            self.start(name)
                    else: self.stop_checked(active['container'])
                except Exception as e: LOG.error('Factory reconcile failed for %s: %s',name,e)
