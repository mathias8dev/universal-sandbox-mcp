"""Private, typed Docker broker client; this process never receives docker.sock."""
from __future__ import annotations
import json
import os
import shutil
import socket
import subprocess
import tarfile
import tempfile
from pathlib import Path
from .factory import Factory, NETWORK_PROBE_IMAGE, NETWORK_PROBE_SERVER
from .cgroups import LIMIT_PROBE
from .gpu import QUERY_ARGS

SOCKET='/run/universal-sandbox-docker/broker.sock'
PROBE_EGRESS="import urllib.request; r=urllib.request.urlopen('https://huggingface.co/api/models/stabilityai/stable-audio-3-optimized',timeout=20); assert r.status==200; print('HTTPS PASS')"
HEADER_LIMIT=1024*1024

def copy_exact(src,dst,size):
    while size:
        b=src.read(min(size,1024*1024))
        if not b: raise EOFError('Docker broker stream interrupted')
        dst.write(b);size-=len(b)

class DockerClient:
    def __init__(self,path=SOCKET): self.path=str(path)
    def call(self,op,params=None,body=None,output=None,log=None,check=True):
        params=params or {}
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
            s.connect(self.path)
            with s.makefile('rwb',buffering=0) as f:
                # The only binary input is a tar build context; never a host path.
                size=0 if body is None else os.fstat(body.fileno()).st_size
                header=json.dumps({'op':op,'params':params,'size':size},separators=(',',':')).encode()+b'\n'
                if len(header)>HEADER_LIMIT:raise ValueError('Docker broker request header too large')
                s.sendall(header)
                if body is not None:
                    body.seek(0)
                    while b:=body.read(1024*1024):s.sendall(b)
                s.shutdown(socket.SHUT_WR)
                with s.makefile('rb') as reader:
                    raw=reader.readline(HEADER_LIMIT+1)
                    if not raw or len(raw)>HEADER_LIMIT:raise RuntimeError('Invalid Docker broker reply')
                    meta=json.loads(raw)
                    if set(meta)!={'returncode','stdout_bytes','stderr_bytes'} or any(type(meta[k]) is not int or meta[k]<0 for k in ('stdout_bytes','stderr_bytes')):
                        raise RuntimeError('Invalid Docker broker reply metadata')
                    rc=meta['returncode']
                    if type(rc) is not int:raise RuntimeError('Invalid Docker broker exit status')
                    out='';err=''
                    if output is not None:
                        if rc==0:copy_exact(reader,output,meta['stdout_bytes'])
                        else:
                            with tempfile.TemporaryFile() as discard:copy_exact(reader,discard,meta['stdout_bytes'])
                    elif log is not None:
                        with open(log,'ab') as dst:copy_exact(reader,dst,meta['stdout_bytes'])
                    else:
                        with tempfile.TemporaryFile() as dst:
                            copy_exact(reader,dst,meta['stdout_bytes']);dst.seek(0);out=dst.read().decode(errors='replace')
                    if log is not None:
                        with open(log,'ab') as dst:copy_exact(reader,dst,meta['stderr_bytes'])
                    else:
                        with tempfile.TemporaryFile() as dst:
                            copy_exact(reader,dst,meta['stderr_bytes']);dst.seek(0);err=dst.read().decode(errors='replace')
                    if reader.read(1):raise RuntimeError('Unexpected Docker broker trailing bytes')
        result=subprocess.CompletedProcess(['docker-broker',op],rc,out,err)
        if check and rc:
            raise RuntimeError(f'Docker broker {op} failed (exit {rc})'+(': '+err.strip()[-3000:] if err else '; inspect job log'))
        return result

class DockerFactory(Factory):
    backend='docker'
    def __init__(self,*args,broker_socket=SOCKET,**kw):
        super().__init__(*args,**kw);self.docker=DockerClient(broker_socket)
    def delegated_parent(self):
        # Docker owns the container cgroups; no descendants of the API service.
        if self._cgroup_parent is None:
            self.docker.call('health')
            self._cgroup_parent='docker-daemon'
        return self._cgroup_parent
    def network_mode(self):return 'docker-isolated'
    def runtime_args(self,gpu=False):
        from .cgroups import resource_limits
        args,expected=resource_limits(self.settings,self.gpu_policy,gpu)
        if gpu:args=['--device',self.gpu_policy['device'],*args]
        return args,expected
    def podman(self,args,log=None,check=True):
        # Internal compatibility adapter for the existing transaction engine.
        # The privileged broker independently reconstructs/validates every call.
        a=list(map(str,args));op=a[0];params={}
        if op=='build':
            if len(a)!=5 or a[1:3]!=['--force-rm','-t']:raise ValueError('Invalid build operation')
            path=Path(a[4])
            with tempfile.TemporaryFile() as body:
                with tarfile.open(fileobj=body,mode='w',format=tarfile.GNU_FORMAT,dereference=True) as tar:
                    tar.add(path,arcname='.')
                body.flush()
                return self.docker.call('build',{'image':a[3]},body=body,log=log,check=check)
        if op=='save':
            if len(a)!=6 or a[1:4]!=['--format','oci-archive','--output']:raise ValueError('Invalid save operation')
            with open(a[4],'wb') as out:return self.docker.call('save',{'image':a[5]},output=out,log=log,check=check)
        if len(a)==3 and a[1]=='exists':op='exists';params={'kind':a[0],'name':a[2]}
        elif a[:2] in (['image','inspect'],['volume','inspect']):
            op='inspect';params={'kind':a[0],'name':a[-1],'format':a[3] if len(a)==5 and a[2]=='--format' else ''}
            if len(a) not in (3,5):raise ValueError('Invalid inspect operation')
        elif op=='inspect' and len(a)==4 and a[1]=='--format':
            params={'kind':'container','name':a[3],'format':a[2]}
        elif a[:2]==['volume','create'] and len(a)==10:
            op='volume_create';params={'name':a[-1]}
        elif op=='ps' and len(a)==5 and a[1]=='--all' and a[2].startswith('--filter=volume=') and a[3:]==['--format','{{.Names}}']:
            op='volume_writers';params={'name':a[2].split('=',2)[2]}
        elif op=='ps' and len(a)==6 and a[1:3]==['--all','--filter'] and a[3].startswith('volume=') and a[4:]==['--format','{{.Names}}']:
            op='volume_writers';params={'name':a[3][7:]}
        elif op=='port' and len(a)==3:params={'name':a[1],'port':a[2]}
        elif op in ('start','stop') and len(a)==2:params={'name':a[1]}
        elif op=='rm' and len(a)==3 and a[1]=='-f':op='remove';params={'kind':'container','name':a[2]}
        elif op=='rmi' and len(a)==3 and a[1]=='--no-prune':op='remove';params={'kind':'image','name':a[2]}
        elif op=='untag' and len(a)==3 and a[1]==a[2]:op='remove';params={'kind':'image','name':a[1]}
        elif a[:2]==['network','rm'] and len(a)==3:op='remove';params={'kind':'network','name':a[2]}
        elif op=='logs' and len(a)==4 and a[1]=='--tail':params={'name':a[3],'lines':int(a[2])}
        elif op=='exec':
            command=a[2:]
            if command==QUERY_ARGS:kind='gpu'
            elif command==['python','-c',LIMIT_PROBE]:kind='limits'
            elif command==['python','-c',PROBE_EGRESS]:kind='egress'
            else:raise ValueError('Factory Docker exec is limited to fixed verification probes')
            op='probe';params={'name':a[1],'kind':kind}
        elif op=='run':params=self.run_request(a);op='run'
        elif a==['info','--format','{{.Host.Security.Rootless}}']:
            self.docker.call('health',check=check)
            return subprocess.CompletedProcess(a,0,'false\n','')
        else:raise ValueError('Unsupported internal Docker operation: '+op)
        return self.docker.call(op,params,log=log,check=check)
    def run_request(self,a):
        p={'env':{},'gpu':False,'volume':None,'probe':False,'nonce':None}
        i=2
        while i<len(a) and a[i].startswith('--'):
            flag=a[i];i+=1
            if flag in ('--name','--label','--publish','--user','--env','--env-file','--device','--memory','--cpus','--pids-limit','--volume'):
                if i>=len(a):raise ValueError('Missing Docker run value')
                val=a[i];i+=1
                if flag=='--name':p['name']=val
                elif flag=='--publish':
                    import re
                    m=re.fullmatch(r'127\.0\.0\.1::([0-9]+)/tcp',val)
                    if not m:raise ValueError('Only loopback port publication is allowed')
                    p['port']=int(m[1])
                elif flag=='--device':p['gpu']=True
                elif flag=='--volume':
                    if not val.endswith(':/data:U'):raise ValueError('Invalid persistent mount')
                    p['volume']=val.removesuffix(':/data:U')
                elif flag=='--env':
                    k,v=val.split('=',1);p['env'][k]=v
                elif flag=='--env-file':
                    # Read only as the unprivileged Factory, never by the broker.
                    expected=self.runtime_env/(p['name'][4:-17]+'.env')
                    if Path(val)!=expected or expected.is_symlink():raise ValueError('Invalid runtime environment path')
                    for line in expected.read_text().splitlines():
                        if line and not line.startswith('#'):
                            k,v=line.split('=',1);p['env'][k]=v
                # Fixed labels/security/resource flags are reconstructed by broker.
            elif flag not in ('--pull=missing','--security-opt=no-new-privileges','--cap-drop=ALL','--network=docker-isolated','--restart=unless-stopped'):
                raise ValueError('Unsupported internal Docker run flag: '+flag)
        if a[1]!='-d' and a[1]!='--detach':raise ValueError('Expected detached run')
        # The adapter's input comes from Factory's fixed argv. Accept -d at index 1.
        p['image']=a[i];tail=a[i+1:]
        if tail:
            if len(tail)!=5 or tail[:4]!=['python','-u','-c',NETWORK_PROBE_SERVER]:raise ValueError('Invalid probe command')
            p['probe']=True;p['nonce']=tail[4]
        return p
