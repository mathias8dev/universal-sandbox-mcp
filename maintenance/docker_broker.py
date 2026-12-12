"""Privileged local broker for the existing default rootful Docker daemon.

No generic Docker API proxy, shell, caller-controlled host paths, bind mounts,
exec commands, network names, privileged flags or daemon endpoints.
The broker's source/configuration must be root-owned and reviewed.
"""
from __future__ import annotations
import json
import os
import pwd
import re
import shutil
import socket
import socketserver
import stat
import struct
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from .factory import NETWORK_PROBE_IMAGE, NETWORK_PROBE_SERVER
from .docker_backend import SOCKET, HEADER_LIMIT, PROBE_EGRESS, copy_exact
from .cgroups import LIMIT_PROBE, resource_limits
from .gpu import QUERY_ARGS, read_policy
from .sources import write_json

LABEL='io.universal-sandbox.factory'
OWNER=LABEL+'.owner'
VOLUME_OWNER='io.universal-sandbox.volume-owner'
SLUG=r'[a-z](?:[a-z0-9-]{0,38}[a-z0-9])?'
CONTAINER=re.compile(r'usm-('+SLUG+r')-([a-f0-9]{16})\Z')
PROBE=re.compile(r'usm-network-probe-[a-f0-9]{16}\Z')
IMAGE=re.compile(r'localhost/(usm-('+SLUG+r')-[a-f0-9]{16}):release\Z')
VOLUME=re.compile(r'usm-data-('+SLUG+r')\Z')
ENVKEY=re.compile(r'[a-zA-Z_][a-zA-Z0-9_]*\Z')
HEX=re.compile(r'[a-f0-9]{64}\Z')
CONFIG=Path('/etc/universal-sandbox/docker-broker.json')
STATE=Path('/var/lib/universal-sandbox-docker')
DOCKER=['/usr/bin/docker','--host','unix:///var/run/docker.sock']
# Explicit local socket, no inherited DOCKER_HOST/CONTEXT, no registry credentials.
def docker_env(state=STATE):
    return {'PATH':'/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
            'HOME':'/root','DOCKER_CONFIG':str(Path(state)/'docker-config'),
            'DOCKER_BUILDKIT':'1','LANG':'C.UTF-8'}

def checked(value,pattern,label):
    if not isinstance(value,str) or not pattern.fullmatch(value):raise ValueError('Invalid '+label)
    return value

def keys(p,*expected):
    if not isinstance(p,dict) or set(p)!=set(expected):raise ValueError('Invalid Docker broker parameters')

def container_name(n):
    return checked(n,CONTAINER,'Factory container') if not isinstance(n,str) or not PROBE.fullmatch(n) else n

def image_name(n):return checked(n,IMAGE,'Factory image')
def volume_name(n):return checked(n,VOLUME,'Factory volume')
def network_name(n):
    if not isinstance(n,str) or not n.startswith('usm-net-'):raise ValueError('Invalid Factory network')
    container_name(n[8:]);return n

def read_config(path=CONFIG):
    p=Path(path);s=p.lstat()
    if not stat.S_ISREG(s.st_mode) or s.st_uid!=0 or s.st_mode&0o022:raise ValueError('Docker broker config must be root-owned and non-writable')
    return json.loads(p.read_text())

def validate_context(body,settings):
    # Validate tar headers without extracting them on the host. Dockerfile source
    # was already ZIP-validated by the unprivileged Factory. No hardlinks/devices.
    maximum=int(settings.get('FACTORY_MAX_EXPANDED','2147483648'))
    maxfiles=int(settings.get('FACTORY_MAX_FILES','100000'))
    seen=set();total=0;found=False
    body.seek(0)
    with tarfile.open(fileobj=body,mode='r:') as t:
        for i,m in enumerate(t,1):
            p=PurePosixPath(m.name)
            if ((not p.parts and not(m.isdir() and m.name in ('.','./'))) or p.is_absolute() or '..' in p.parts or '\\' in m.name or not(m.isdir() or m.isreg()) or p in seen):
                raise ValueError('Unsafe Docker context tar member')
            seen.add(p);total+=m.size
            if (maximum and total>maximum) or (maxfiles and i>maxfiles):raise ValueError('Docker context exceeds configured source policy')
            if p==PurePosixPath('Dockerfile') and m.isreg():
                found=True
                # Disallow arbitrary remote Dockerfile frontends and unsafe
                # build entitlements; normal Dockerfiles use the bundled frontend.
                with t.extractfile(m) as f:
                    for raw in f:
                        if re.match(rb'\s*#\s*syntax\s*=',raw,re.I):
                            if not re.fullmatch(rb'\s*#\s*syntax\s*=\s*(?:docker\.io/)?docker/dockerfile:1(?:\.[0-9]+){0,2}\s*',raw,re.I):
                                raise ValueError('Only standard Dockerfile frontend is allowed')
                        if re.search(rb'--security\s*=\s*insecure|--network\s*=\s*host|--device\s*=',raw,re.I):
                            raise ValueError('Privileged build entitlements are not allowed')
    if not found:raise ValueError('Dockerfile missing from build context')
    body.seek(0)

class Broker:
    def __init__(self,config,state=STATE):
        self.config=config;self.state=Path(state);self.state.mkdir(mode=0o700,parents=True,exist_ok=True)
        (self.state/'docker-config').mkdir(mode=0o700,exist_ok=True)
        self.settings=config.get('settings',{})
        self.policy=read_policy(config['gpu_policy'])
        self.owners=self.state/'imported-images.json'
    def command(self,args,*,stdin=None,stdout=None,stderr=None):
        return subprocess.run([*DOCKER,*map(str,args)],stdin=stdin,stdout=subprocess.PIPE if stdout is None else stdout,
                              stderr=subprocess.PIPE if stderr is None else stderr,env=docker_env(self.state),check=False)
    def require(self,args,**kw):
        r=self.command(args,**kw)
        if r.returncode:raise RuntimeError('Docker operation failed: '+(r.stderr or b'').decode(errors='replace')[-2500:])
        return r
    def raw(self,kind,name):
        if kind not in ('container','image','volume','network'):raise ValueError('Invalid object kind')
        r=self.command([kind,'inspect',name])
        if r.returncode:
            err=r.stderr.decode(errors='replace').lower()
            if 'no such ' in err or 'not found' in err:return None
            raise RuntimeError('Docker inspection failed: '+err[-1200:])
        items=json.loads(r.stdout)
        if len(items)!=1 or not isinstance(items[0],dict):raise RuntimeError('Expected exactly one Docker object')
        return items[0]
    def own(self,kind,name,missing=False):
        {'container':container_name,'image':image_name,'volume':volume_name,'network':network_name}[kind](name)
        obj=self.raw(kind,name)
        if obj is None:
            if missing:return None
            raise ValueError('Factory object not found')
        if kind in ('container','image'):labels=(obj.get('Config') or {}).get('Labels') or {}
        else:labels=obj.get('Labels') or {}
        if kind=='image':
            imported=json.loads(self.owners.read_text()) if self.owners.is_file() else {}
            ok=(labels.get(LABEL)=='true' and labels.get(OWNER)==IMAGE.fullmatch(name)[1]) or imported.get(name)==obj['Id']
        elif kind=='volume':
            ok=labels.get(LABEL)=='true' and labels.get(VOLUME_OWNER)==VOLUME.fullmatch(name)[1] and obj.get('Driver')=='local' and not obj.get('Options') and obj.get('Scope','local')=='local'
        else:
            expected=name[8:] if kind=='network' else name
            ok=labels.get(LABEL)=='true' and labels.get(OWNER)==expected
        if not ok:raise ValueError('Refusing object not owned by this Factory')
        return obj
    def health(self):
        info=json.loads(self.require(['info','--format','{{json .}}']).stdout)
        if any('rootless' in x for x in info.get('SecurityOptions',[])) or info.get('OSType')!='linux':
            raise RuntimeError('Expected local default rootful Linux Docker daemon')
        if info.get('CgroupVersion')!='2':raise RuntimeError('Factory Docker requires cgroup v2')
        if int(info['ServerVersion'].split('.')[0])<28:raise RuntimeError('Docker Engine >=28 required for secure loopback port binding')
        self.require(['buildx','inspect','default'])
        return {'engine':'docker','context':'default','version':info['ServerVersion'],'cgroup_driver':info['CgroupDriver']}
    def native_platform(self):
        """Use the daemon's architecture, not the CLI or a locally cached tag."""
        arch=self.require(['info','--format','{{.Architecture}}']).stdout.decode().strip()
        platforms={'x86_64':'linux/amd64','amd64':'linux/amd64',
                   'aarch64':'linux/arm64','arm64':'linux/arm64',
                   'armv7l':'linux/arm/v7','armv6l':'linux/arm/v6',
                   'ppc64le':'linux/ppc64le','s390x':'linux/s390x',
                   'riscv64':'linux/riscv64','386':'linux/386','i386':'linux/386'}
        if arch not in platforms:raise RuntimeError('Unsupported native Docker architecture: '+arch)
        return platforms[arch]
    def check_native_image(self,image,platform):
        """Inspect the requested image platform, including multi-platform stores."""
        r=self.command(['image','inspect','--platform',platform,image])
        if r.returncode:return False
        items=json.loads(r.stdout)
        if len(items)!=1:return False
        item=items[0];parts=platform.split('/')
        return (item.get('Os')==parts[0] and item.get('Architecture')==parts[1]
                and (len(parts)<3 or item.get('Variant')==parts[2]))
    def native_helper_image(self):
        """Resolve the official native manifest by digest; never change a shared tag.

        Docker can retain an ARM image under python:3.12-slim-bookworm even on
        x86. An explicit platform alone may still fail when that cached tag is
        wrong. Fetch the native manifest from the official index, cache only
        its digest, and always inspect the exact selected platform before use.
        """
        platform=self.native_platform()
        repo=NETWORK_PROBE_IMAGE.rsplit(':',1)[0]
        cache=self.state/('native-helper-'+platform.replace('/','-')+'.json')
        ref=None
        if cache.is_file() and not cache.is_symlink():
            record=json.loads(cache.read_text())
            if (record.get('tag')==NETWORK_PROBE_IMAGE and record.get('platform')==platform
                and re.fullmatch(r'sha256:[a-f0-9]{64}',record.get('digest',''))):
                ref=repo+'@'+record['digest']
        if ref is None:
            index=json.loads(self.require(['buildx','imagetools','inspect','--raw',NETWORK_PROBE_IMAGE]).stdout)
            parts=platform.split('/')
            matches=[]
            for item in index.get('manifests',[]):
                p=item.get('platform') or {}
                if p.get('os')!=parts[0] or p.get('architecture')!=parts[1]:continue
                variant=p.get('variant') or ''
                if len(parts)==3:
                    if variant!=parts[2]:continue
                elif variant not in ('','v1' if parts[1]=='amd64' else 'v8' if parts[1]=='arm64' else ''):continue
                digest=item.get('digest','')
                if re.fullmatch(r'sha256:[a-f0-9]{64}',digest):matches.append(digest)
            if len(set(matches))!=1:raise RuntimeError('Official Python helper index has no unique native manifest for '+platform)
            digest=matches[0];ref=repo+'@'+digest
            write_json(cache,{'tag':NETWORK_PROBE_IMAGE,'platform':platform,'digest':digest})
        if not self.check_native_image(ref,platform):
            self.require(['pull','--platform',platform,ref])
        if not self.check_native_image(ref,platform):
            raise RuntimeError('Native Docker helper image verification failed for '+platform)
        return platform,ref
    def ensure_network(self,name):
        n='usm-net-'+name
        old=self.own('network',n,missing=True)
        if old is None:
            self.require(['network','create','--driver','bridge','--label',LABEL+'=true','--label',OWNER+'='+name,n])
            self.own('network',n)
        return n
    def remove_network(self,name):
        n='usm-net-'+name
        if self.own('network',n,missing=True) is not None:self.require(['network','rm',n])
    def run_args(self,p,*,create=False):
        keys(p,'name','image','port','env','gpu','volume','probe','nonce')
        n=container_name(p['name'])
        if type(p['port']) is not int or not 1<=p['port']<=65535 or type(p['gpu']) is not bool or type(p['probe']) is not bool:
            raise ValueError('Invalid Docker deployment profile')
        env=p['env']
        if not isinstance(env,dict) or any(not isinstance(k,str) or not ENVKEY.fullmatch(k) or not isinstance(v,str) or any(c in v for c in ('\x00','\r','\n')) for k,v in env.items()):
            raise ValueError('Invalid container environment')
        if p['probe']:
            if not PROBE.fullmatch(n) or p['image']!=NETWORK_PROBE_IMAGE or p['volume'] is not None or env or not re.fullmatch(r'[a-f0-9]{32}',p['nonce'] or ''):
                raise ValueError('Invalid disposable probe')
        else:
            if not CONTAINER.fullmatch(n) or p['image']!='localhost/'+n+':release' or p['nonce'] is not None:
                raise ValueError('Image and revision container do not match')
            self.own('image',p['image'])
            if p['volume'] is not None:
                if p['volume']!='usm-data-'+CONTAINER.fullmatch(n)[1]:raise ValueError('Cross-application volume mount denied')
                self.own('volume',p['volume'])
        if p['gpu'] and not self.policy['enabled']:raise ValueError('GPU is disabled by the host operator')
        # Construct only the supported flags. Never forward caller argv.
        args=['create' if create else 'run']
        if not create:args+=['-d']
        args+=['--name',n,'--label',LABEL+'=true','--label',OWNER+'='+n,
               '--security-opt','no-new-privileges=true','--cap-drop','ALL',
               '--network','usm-net-'+n,'--restart','unless-stopped','--publish',f"127.0.0.1::{p['port']}/tcp",
               '--cgroupns','private','--pull','never']
        limits,_=resource_limits(self.settings,self.policy,p['gpu'])
        args+=limits
        if p['gpu']:args+=['--device',self.policy['device']]
        if p['volume'] is not None:args+=['--mount',f"type=volume,source={p['volume']},target=/data"]
        image=p['image']
        if p['probe']:
            platform,image=self.native_helper_image()
            args+=['--platform',platform,'--user','10001:10001']
        elif p['gpu']:
            platform=self.native_platform()
            if not self.check_native_image(image,platform):
                raise ValueError('GPU workload image is not native to '+platform+': '+image)
            args+=['--platform',platform]
        args+=[image]
        if p['probe']:args+=['python','-u','-c',NETWORK_PROBE_SERVER,p['nonce']]
        return args
    def scope_path(self,ident):
        checked(ident,HEX,'Docker container ID')
        return Path('/etc/systemd/system')/('docker-'+ident+'.scope.d')/'90-universal-sandbox-pids.conf'
    def configure_scope(self,ident,gpu):
        # Docker's systemd driver maps --pids-limit=-1 to the systemd default
        # (10473 in our VM). Preserve the requested max without modifying
        # DefaultTasksMax or any unrelated Docker scope. Write BEFORE start.
        info=self.health()
        if info['cgroup_driver']!='systemd':return
        _,expected=resource_limits(self.settings,self.policy,gpu)
        if expected['pids.max']!='max':return
        dest=self.scope_path(ident);dest.parent.mkdir(mode=0o755,exist_ok=True)
        if dest.parent.is_symlink() or dest.exists() or dest.is_symlink():
            raise ValueError('Unexpected existing Docker scope override')
        with dest.open('x') as f:f.write('[Scope]\nTasksMax=infinity\n')
        dest.chmod(0o644)
        subprocess.run(['/usr/bin/systemctl','daemon-reload'],check=True)
    def cleanup_scope(self,ident):
        dest=self.scope_path(ident)
        if dest.is_file() and not dest.is_symlink() and dest.read_text()=='[Scope]\nTasksMax=infinity\n':
            dest.unlink()
            try:dest.parent.rmdir()
            except OSError:pass
            subprocess.run(['/usr/bin/systemctl','daemon-reload'],check=True)
    def create_container(self,p):
        n=container_name(p['name'])
        if self.raw('container',n) is not None:raise ValueError('Container name already exists')
        args=self.run_args(p,create=True);self.ensure_network(n)
        # Runtime secret values are never in docker's argv or host environment.
        with tempfile.NamedTemporaryFile(mode='w',dir=self.state,prefix='env-') as envfile:
            for k,v in p['env'].items():envfile.write(k+'='+v+'\n')
            envfile.flush()
            if p['env']:args[1:1]=['--env-file',envfile.name]
            self.require(args)
        ident=self.own('container',n)['Id']
        self.configure_scope(ident,p['gpu'])
        return ident
    def remove_container(self,n):
        obj=self.own('container',n,missing=True)
        if obj is not None:
            self.require(['rm','-f',n]);self.cleanup_scope(obj['Id'])
        self.remove_network(n)
    def dispatch(self,op,p,body,out,err):
        def emit(s):out.write((s if isinstance(s,bytes) else s.encode()))
        def cmd(args,stdin=None):return self.command(args,stdin=stdin,stdout=out,stderr=err).returncode
        if op=='health':
            keys(p);emit(json.dumps(self.health())+'\n');return 0
        if op=='exists':
            keys(p,'kind','name');return 0 if self.own(p['kind'],p['name'],missing=True) is not None else 1
        if op=='inspect':
            keys(p,'kind','name','format');obj=self.own(p['kind'],p['name']);f=p['format']
            if p['kind']=='image':
                allowed={'{{.Id}}':obj['Id'],'{{.Config.User}}':obj['Config'].get('User') or '',
                         '{{json .RepoTags}}':json.dumps(obj.get('RepoTags') or []),
                         '':json.dumps([{k:obj.get(k) for k in ('Id','Os','Architecture','Variant','RepoTags')}])}
            elif p['kind']=='container':allowed={'{{.State.Running}}':json.dumps(obj['State']['Running'])}
            elif p['kind']=='volume':allowed={'':json.dumps([{k:obj.get(k) for k in ('Name','Driver','Scope','Labels','Options')}])}
            else:allowed={}
            if f not in allowed:raise ValueError('Unsupported inspect format')
            emit(allowed[f]+'\n');return 0
        if op=='build':
            keys(p,'image');tag=image_name(p['image'])
            if self.raw('image',tag) is not None:raise ValueError('Image tag already exists')
            validate_context(body,self.settings)
            return cmd(['buildx','build','--builder','default','--load','--progress','plain',
                        '--label',LABEL+'=true','--label',OWNER+'='+IMAGE.fullmatch(tag)[1],
                        '--tag',tag,'-'],body)
        if op=='save':
            keys(p,'image');self.own('image',p['image'])
            # Verify actual OCI layout rather than mislabeling a legacy tar.
            rc=cmd(['image','save',p['image']])
            if not rc:
                out.seek(0)
                with tarfile.open(fileobj=out,mode='r:') as t:
                    if not {'oci-layout','index.json'}.issubset(set(t.getnames())):raise RuntimeError('Docker daemon did not export OCI layout')
                out.seek(0,os.SEEK_END)
            return rc
        if op=='volume_create':
            keys(p,'name');n=volume_name(p['name'])
            if self.own('volume',n,missing=True) is not None:emit(n+'\n');return 0
            rc=cmd(['volume','create','--driver','local','--label',LABEL+'=true','--label',VOLUME_OWNER+'='+VOLUME.fullmatch(n)[1],n])
            if rc==0:self.own('volume',n)
            return rc
        if op=='volume_writers':
            keys(p,'name');self.own('volume',p['name'])
            # Do not expose names outside the Factory. Fail closed if a foreign
            # running container has been attached to this volume by an operator.
            r=self.require(['ps','--all','--filter','volume='+p['name'],'--format','{{.Names}}'])
            names=r.stdout.decode().splitlines()
            for n in names:self.own('container',n)
            emit(r.stdout);return 0
        if op=='run':
            n=container_name(p.get('name'))
            if self.raw('container',n) is not None:raise ValueError('Container name already exists')
            try:
                self.create_container(p)
                rc=cmd(['start',n])
                if rc:self.remove_container(n)
                return rc
            except BaseException:
                if self.own('container',n,missing=True) is not None:self.remove_container(n)
                else:self.remove_network(n)
                raise
        if op in ('start','stop'):
            keys(p,'name');self.own('container',p['name'])
            return cmd([op,p['name']])
        if op=='port':
            keys(p,'name','port');self.own('container',p['name'])
            if not re.fullmatch(r'[0-9]{1,5}/tcp',p['port']):raise ValueError('Invalid port')
            return cmd(['port',p['name'],p['port']])
        if op=='logs':
            keys(p,'name','lines');self.own('container',p['name'])
            if type(p['lines']) is not int or not 1<=p['lines']<=5000:raise ValueError('Invalid log count')
            return cmd(['logs','--tail',str(p['lines']),p['name']])
        if op=='probe':
            keys(p,'name','kind');self.own('container',p['name'])
            allowed={'gpu':QUERY_ARGS,'limits':['python','-c',LIMIT_PROBE],'egress':['python','-c',PROBE_EGRESS]}
            if p['kind'] not in allowed or p['kind']!='gpu' and not PROBE.fullmatch(p['name']):raise ValueError('Unsupported probe')
            return cmd(['exec',p['name'],*allowed[p['kind']]])
        if op=='remove':
            keys(p,'kind','name');kind,n=p['kind'],p['name']
            if kind not in ('container','image','network'):raise ValueError('Persistent volumes cannot be removed through broker')
            if self.own(kind,n,missing=True) is None:return 0
            if kind=='container':self.remove_container(n);return 0
            return cmd({'image':['image','rm','--no-prune',n],'network':['network','rm',n]}[kind])
        raise ValueError('Unsupported Docker broker operation')

class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        broker=self.server.broker
        uid=struct.unpack('3i',self.request.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))[1]
        if uid not in (0,self.server.allowed_uid):return
        with tempfile.TemporaryFile(dir=broker.state, buffering=0) as body,tempfile.TemporaryFile(dir=broker.state) as out,tempfile.TemporaryFile(dir=broker.state) as err:
            rc=125
            try:
                raw=self.rfile.readline(HEADER_LIMIT+1)
                if not raw or len(raw)>HEADER_LIMIT:raise ValueError('Invalid broker header')
                q=json.loads(raw);keys(q,'op','params','size')
                size=q['size']
                if type(size) is not int or size<0 or (q['op']!='build' and size):raise ValueError('Invalid body length')
                # Same expanded-source policy as Factory, plus tar header overhead.
                lim=int(broker.settings.get('FACTORY_MAX_EXPANDED','2147483648'))
                files=int(broker.settings.get('FACTORY_MAX_FILES','100000'))
                if lim and files and size>lim+files*8192+10240:raise ValueError('Build context exceeds configured upload policy')
                copy_exact(self.rfile,body,size);body.seek(0)
                if self.rfile.read(1):raise ValueError('Unexpected trailing request bytes')
                rc=broker.dispatch(q['op'],q['params'],body,out,err)
            except Exception as e:
                err.write((type(e).__name__+': '+str(e)+'\n').encode())
            try:
                nout=out.tell();nerr=err.tell()
                self.wfile.write(json.dumps({'returncode':max(0,rc) if rc>=0 else 128-rc,'stdout_bytes':nout,'stderr_bytes':nerr}).encode()+b'\n')
                out.seek(0);err.seek(0);shutil.copyfileobj(out,self.wfile,1024*1024);shutil.copyfileobj(err,self.wfile,1024*1024)
            except (BrokenPipeError,ConnectionResetError):pass

def serve(path=SOCKET,config=CONFIG,state=STATE,account='sandbox-deploy'):
    user=pwd.getpwnam(account);p=Path(path)
    if os.geteuid()!=0:raise RuntimeError('Docker broker must be an operator-managed root service')
    p.parent.mkdir(mode=0o750,parents=True,exist_ok=True);os.chown(p.parent,0,user.pw_gid);p.parent.chmod(0o750)
    if p.exists() or p.is_symlink():
        if not stat.S_ISSOCK(p.lstat().st_mode) or p.lstat().st_uid!=0:raise RuntimeError('Unexpected broker socket path')
        p.unlink()
    broker=Broker(read_config(config),state);broker.health()
    # Sequential privileged operations: one build/deployment mutation at a time.
    with socketserver.UnixStreamServer(str(p),Handler) as server:
        server.broker=broker;server.allowed_uid=user.pw_uid
        os.chown(p,0,user.pw_gid);p.chmod(0o660)
        server.serve_forever()
if __name__=='__main__':serve()
