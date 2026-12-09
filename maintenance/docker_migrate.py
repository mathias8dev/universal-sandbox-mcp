"""Operator-only migration of retained Factory revisions from Podman to Docker.
No Podman data, image or container is deleted. This module is NOT an MCP tool.
"""
from __future__ import annotations
import copy
import hashlib
import json
import os
import pwd
import re
import stat
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from .factory import probe, NETWORK_PROBE_IMAGE
from .docker_broker import Broker, CONTAINER, IMAGE, LABEL, OWNER, VOLUME_OWNER, image_name, container_name
from .sources import NAME, REV, write_json

ACCOUNT='sandbox-deploy'
RUNTIME='/run/universal-sandbox-factory'
def podman_cli(account=ACCOUNT,runtime=RUNTIME):
    user=pwd.getpwnam(account)
    prefix=['runuser','-u',account,'--','env','-i','HOME='+user.pw_dir,'USER='+account,'LOGNAME='+account,'XDG_RUNTIME_DIR='+runtime,
            'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin','podman','--cgroup-manager=cgroupfs']
    def call(args,stdout=None):
        cmd=[*prefix,*map(str,args)]
        # Never inherit the operator's private checkout as the working directory.
        # All migration arguments are object names or explicit absolute paths.
        def fail(rc,stderr):
            detail=stderr.decode(errors='replace').strip()
            raise RuntimeError(f'Legacy Podman {args[0]} failed (exit {rc}): {detail[-4000:] or "no stderr"}')
        if stdout is None:
            result=subprocess.run(cmd,cwd='/',stdout=subprocess.PIPE,stderr=subprocess.PIPE,check=False)
            if result.returncode:fail(result.returncode,result.stderr)
            return result
        # Some Podman versions reopen /dev/stdout. An inherited pipe remains
        # writable by the rootless account even when the archive file is root-owned.
        with tempfile.TemporaryFile() as err:
            with subprocess.Popen(cmd,cwd='/',stdout=subprocess.PIPE,stderr=err) as proc:
                shutil.copyfileobj(proc.stdout,stdout,1024*1024)
                rc=proc.wait();err.seek(0)
                if rc:fail(rc,err.read())
            return subprocess.CompletedProcess(cmd,rc,b'',b'')
    return call
def read_records(registry):
    if not isinstance(registry,dict):raise ValueError('Invalid legacy registry')
    records=[]
    for name,e in registry.items():
        if not isinstance(name,str) or not NAME.fullmatch(name) or not isinstance(e,dict) or not isinstance(e.get('active'),dict):raise ValueError('Invalid legacy app')
        for role in ('active','previous'):
            r=e.get(role)
            if r is None and role=='previous':continue
            if not isinstance(r,dict) or not isinstance(r.get('revision'),str) or not REV.fullmatch(r['revision']):raise ValueError('Invalid legacy revision')
            n='usm-'+name+'-'+r['revision']
            if r.get('container')!=n or r.get('image')!='localhost/'+n+':release' or r.get('backend','podman')!='podman':
                raise ValueError('Legacy record does not match Factory naming or engine')
            if type(r.get('container_port')) is not int or not 1<=r['container_port']<=65535 or type(r.get('persistent_data',False)) is not bool or type(r.get('gpu',False)) is not bool:
                raise ValueError('Invalid legacy deployment profile')
            records.append((name,role,r))
    if len({r['container'] for _,_,r in records})!=len(records):raise ValueError('Duplicate legacy container')
    return records
def inspect_podman(podman,kind,name):
    x=json.loads(podman([kind,'inspect',name]).stdout)
    if len(x)!=1:raise RuntimeError('Expected exactly one legacy object')
    return x[0]
def env_from(container):
    env={}
    for line in container['Config'].get('Env') or []:
        if '=' not in line:raise ValueError('Invalid original container environment')
        k,v=line.split('=',1);env[k]=v
    # Podman injects these runtime implementation details. Docker supplies its own.
    env.pop('container',None)
    env.pop('HOSTNAME',None)
    return env
def image_archive_validate(file,tag,source_id):
    file.seek(0)
    with tarfile.open(fileobj=file,mode='r:') as t:
        members=t.getmembers()
        names={m.name for m in members}
        if len(names)!=len(members):raise ValueError('Duplicate image archive path')
        for m in members:
            p=PurePosixPath(m.name)
            safe_layer_link=(m.issym() and re.fullmatch(r'[a-f0-9]{64}/layer\.tar',m.name)
                             and re.fullmatch(r'\.\./[a-f0-9]{64}\.tar',m.linkname)
                             and m.linkname[3:] in names and t.getmember(m.linkname[3:]).isreg())
            if p.is_absolute() or '..' in p.parts or not(m.isdir() or m.isreg() or safe_layer_link):raise ValueError('Unsafe legacy image archive')
        with t.extractfile('manifest.json') as f:manifest=json.load(f)
        if len(manifest)!=1 or manifest[0].get('RepoTags')!=[tag]:raise ValueError('Legacy image archive would load an unexpected tag')
        config=manifest[0]['Config']
        if not t.getmember(config).isreg():raise ValueError('Invalid image configuration')
        with t.extractfile(config) as f:
            if hashlib.file_digest(f,'sha256').hexdigest()!=source_id:raise ValueError('Legacy image config hash differs')
        if 'repositories' in names:
            with t.extractfile('repositories') as f:repos=json.load(f)
            repo,version=tag.rsplit(':',1)
            if set(repos)!={repo} or set(repos[repo])!={version}:raise ValueError('Unexpected legacy image repository aliases')
    file.seek(0)
def verify_volume_archive(file):
    file.seek(0)
    seen=set()
    with tarfile.open(fileobj=file,mode='r:') as t:
        for m in t:
            p=PurePosixPath(m.name)
            if p.is_absolute() or '..' in p.parts or p in seen or not(m.isdir() or m.isreg() or m.issym() or m.islnk()):
                raise ValueError('Unsupported volume archive member: '+m.name)
            if m.islnk() and (PurePosixPath(m.linkname).is_absolute() or '..' in PurePosixPath(m.linkname).parts):
                raise ValueError('Unsafe volume hard link')
            seen.add(p)
    file.seek(0)
def copy_volume(podman,broker,name,mountpoint,work):
    volume='usm-data-'+name
    # Source ownership is read in its original Podman user namespace, so UIDs
    # are container UIDs (e.g. 10001), never shifted host subordinate UIDs.
    with tempfile.TemporaryFile(dir=work) as tar:
        podman(['unshare','tar','--numeric-owner','--acls','--xattrs','--sparse','-cpf','-','-C',mountpoint,'.'],stdout=tar)
        verify_volume_archive(tar)
        # Extract and compare inside a disposable isolated helper, never into
        # a host path. Mount ONLY the newly created target volume.
        platform,helper=broker.native_helper_image()
        base=['run','--rm','-i','--platform',platform,'--pull','never','--network','none','--read-only','--security-opt','no-new-privileges=true','--cap-drop','ALL',
              '--cap-add','CHOWN','--cap-add','DAC_OVERRIDE','--cap-add','FOWNER','--cap-add','FSETID',
              '--user','0:0','--mount',f'type=volume,source={volume},target=/data,volume-nocopy',helper]
        broker.require([*base,'tar','--numeric-owner','--same-owner','--same-permissions','--acls','--xattrs','--sparse','-xpf','-','-C','/data'],stdin=tar)
        tar.seek(0)
        broker.require([*base,'tar','--numeric-owner','--acls','--xattrs','-dpf','-','-C','/data'],stdin=tar)
def migrate(registry,broker,podman,zone,work):
    """Stop only retained Podman containers and copy their exact binaries/data.
    Caller has stopped the old API and excludes concurrent operator actions.
    All targets must be absent on the default Docker daemon.
    """
    work=Path(work);work.mkdir(mode=0o700,parents=True,exist_ok=True)
    records=read_records(registry);plan=[];volumes={};created={'containers':[],'images':[],'volumes':[]}
    journal=work/'migration-resources.json'
    if journal.exists():raise RuntimeError('Migration journal already exists; inspect before retry')
    broker.health()
    broker.native_helper_image()
    original_tags=json.loads(broker.owners.read_text()) if broker.owners.exists() else {}
    for name,role,r in records:
        n,tag=r['container'],r['image']
        if broker.raw('container',n) is not None or broker.raw('image',tag) is not None or broker.raw('network','usm-net-'+n) is not None:
            raise RuntimeError('Docker name collision: '+n)
        c=inspect_podman(podman,'container',n)
        labels=c['Config'].get('Labels') or {}
        if labels.get(LABEL)!='true':raise RuntimeError('Legacy container not managed by Factory: '+n)
        i=inspect_podman(podman,'image',tag)
        source_id=i['Id'].removeprefix('sha256:')
        if r.get('image_id') and r['image_id']!=source_id:raise RuntimeError('Legacy image ID differs from registry')
        if c['Image'].removeprefix('sha256:')!=source_id:raise RuntimeError('Legacy container does not use retained image')
        plan.append((name,role,r,c,source_id,i['RootFS']['Layers']))
        if r.get('persistent_data'):
            volume='usm-data-'+name
            if volume not in volumes:
                if broker.raw('volume',volume) is not None:raise RuntimeError('Docker volume collision: '+volume)
                v=inspect_podman(podman,'volume',volume)
                labels=v.get('Labels') or {}
                if v.get('Driver')!='local' or v.get('Options') or labels.get(VOLUME_OWNER,name)!=name or labels.get(LABEL,'true')!='true':
                    raise RuntimeError('Unexpected legacy volume configuration')
                volumes[volume]=(name,v['Mountpoint'])
    managed={r['container'] for _,_,r in records}
    # The dedicated Podman account must contain no unrecognized running workloads.
    running=set(podman(['ps','--format','{{.Names}}']).stdout.decode().splitlines())
    if running-managed:raise RuntimeError('Unrecognized running legacy Podman containers; no changes made')
    write_json(journal,created)
    result=copy.deepcopy(registry)
    try:
        # First acquire all images while old data is still untouched.
        for name,role,r,c,source_id,layers in plan:
            tag=r['image']
            with tempfile.TemporaryFile(dir=work) as tar:
                podman(['save','--format','docker-archive',tag],stdout=tar)
                image_archive_validate(tar,tag,source_id)
                created['images'].append(tag);write_json(journal,created)
                broker.require(['image','load'],stdin=tar)
            obj=broker.raw('image',tag)
            if obj is None:raise RuntimeError('Docker did not load expected image')
            if obj.get('RootFS',{}).get('Layers')!=layers:raise RuntimeError('Imported Docker image filesystem layers differ from Podman')
            if r.get('gpu',False) and not broker.check_native_image(tag,broker.native_platform()):
                raise RuntimeError('Migrated GPU image is not native to the Docker host: '+tag)
            # The Podman and Docker image-store IDs can differ with manifest-based
            # stores; preserve both identities. docker load uses the exact archive.
            imported=json.loads(broker.owners.read_text()) if broker.owners.exists() else {}
            imported[tag]=obj['Id'];write_json(broker.owners,imported)
            print('Imported image',tag,flush=True)
        for n in sorted(running):
            podman(['stop','--time','30',n])
            if inspect_podman(podman,'container',n)['State']['Running']:raise RuntimeError('Legacy writer still running')
        for volume,(name,mp) in volumes.items():
            created['volumes'].append(volume);write_json(journal,created)
            broker.require(['volume','create','--driver','local','--label',LABEL+'=true','--label',VOLUME_OWNER+'='+name,volume])
            broker.own('volume',volume);copy_volume(podman,broker,name,mp,work)
            print('Volume copied and tar comparison passed:',volume,flush=True)
        # Retained previous revisions are created but not started. The desired
        # active revision alone gets a writable mount and a live loopback port.
        for name,role,r,c,source_id,layers in sorted(plan,key=lambda x:x[1]!='previous'):
            n=r['container'];tag=r['image']
            env=env_from(c)
            env['PUBLIC_HOST']='mcp-'+name+'.'+zone
            env['PUBLIC_BASE_URL']='https://'+env['PUBLIC_HOST']
            p={'name':n,'image':tag,'port':r['container_port'],'env':env,'gpu':r.get('gpu',False),
               'volume':'usm-data-'+name if r.get('persistent_data') else None,'probe':False,'nonce':None}
            created['containers'].append(n);write_json(journal,created)
            broker.create_container(p)
            new=result[name][role];new.pop('cgroup_parent',None);new['backend']='docker';new['network']=None;new['network_mode']='docker-isolated'
            new['legacy_image_id']=source_id;new['image_id']=broker.own('image',tag)['Id'].removeprefix('sha256:')
            # Previous/stopped records get a real port at the next start.
            new['local_port']=None
            desired=result[name].get('desired_running',result[name].get('published',False))
            if role=='active' and desired:
                broker.require(['start',n]);ports=broker.require(['port',n,f"{r['container_port']}/tcp"]).stdout.decode().splitlines()
                port=next((int(x.rsplit(':',1)[1]) for x in ports if x.startswith('127.0.0.1:')),None)
                if port is None:raise RuntimeError('No verified migrated loopback port')
                new['local_port']=port;new['probe']=probe(port,env['PUBLIC_HOST'])
                if p['gpu']:
                    from .gpu import QUERY_ARGS,gpu_info
                    new['gpu_probe']=gpu_info(broker.require(['exec',n,*QUERY_ARGS]).stdout.decode())
                    new['gpu_device']=broker.policy['device']
                result[name]['published']=True
            elif role=='active':result[name]['published']=False
        print('MIGRATION MCP PROBE PASS; original Podman assets retained',flush=True)
        write_json(work/'migrated-registry.json',result)
        return result
    except BaseException:
        # Original Podman containers/images/volumes are never removed. On
        # failure delete only objects created in this attempt, with exact labels.
        cleanup_created(broker,created)
        write_json(broker.owners,original_tags)
        raise
def cleanup_created(broker,created):
    for n in reversed(created['containers']):
        try:broker.remove_container(n)
        except Exception as e:print('Migration cleanup container:',n,str(e),flush=True)
    for tag in reversed(created['images']):
        try:
            if broker.own('image',tag,missing=True) is not None:broker.require(['image','rm','--no-prune',tag])
        except Exception as e:print('Migration cleanup image:',tag,str(e),flush=True)
    for v in reversed(created['volumes']):
        try:
            if broker.own('volume',v,missing=True) is not None:broker.require(['volume','rm',v])
        except Exception as e:print('Migration cleanup volume:',v,str(e),flush=True)
