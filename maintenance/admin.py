"""Privileged local-only supervisor; no remote shell, arbitrary compose arguments or host file APIs."""
from __future__ import annotations
import grp, json, os, re, socket, socketserver, subprocess, tempfile, time
from pathlib import Path
from threading import RLock

SERVICES={'runner','gateway','db','keycloak','auth-proxy','tunnel'}
NAME=re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}')

def valid_name(name):
    if not isinstance(name,str) or not NAME.fullmatch(name): raise ValueError('Invalid snapshot name')
    return name

class Admin:
    def __init__(self,stack,mode,backups):
        self.stack=Path(stack).resolve(); self.mode=mode; self.backups=Path(backups); self.backups.mkdir(parents=True,exist_ok=True,mode=0o700); self.lock=RLock(); self.failures={}; self.last_restart={}
        envfile=self.stack/'.env'
        settings=dict(line.split('=',1) for line in envfile.read_text().splitlines() if '=' in line and not line.startswith('#')) if envfile.is_file() else {}
        self.mcp_port=int(settings.get('MCP_PORT','18765'))
        if not 1024 <= self.mcp_port <= 65535: raise ValueError('Invalid MCP_PORT')
        if mode not in ('docker','gpu','kvm'): raise ValueError('Invalid STACK_MODE')
        self.base=['docker','compose','--project-directory',str(self.stack),'--env-file',str(self.stack/'.env'),'-f',str(self.stack/'compose.yml')]
        if mode!='docker': self.base+=['-f',str(self.stack/('compose.'+mode+'.yml'))]
        if os.environ.get('STACK_TUNNEL','0')=='1': self.base+=['--profile','tunnel']
    def run(self,args,check=True,timeout=600):
        # Fixed, operator-owned compose checkout. Ignore request-controlled env.
        env={'PATH':'/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin','HOME':'/root','LANG':'C.UTF-8'}
        p=subprocess.run(args,cwd=self.stack,env=env,capture_output=True,text=True,timeout=timeout)
        if check and p.returncode: raise RuntimeError((p.stderr or p.stdout or 'Command failed')[-8000:])
        return p
    def compose(self,*args,**kw): return self.run([*self.base,*args],**kw)
    def service(self,value):
        if value not in SERVICES: raise ValueError('Unknown managed service')
        return value
    def cid(self,service):
        ids=self.compose('ps','-a','-q',self.service(service)).stdout.strip().splitlines()
        if len(ids)!=1 or not re.fullmatch(r'[0-9a-f]{12,64}',ids[0]): raise RuntimeError('Expected exactly one managed container')
        return ids[0]
    def inspect(self,service):
        cid=self.cid(service); return json.loads(self.run(['docker','inspect',cid]).stdout)[0]

    def gateway_alive(self):
        for endpoint in ("live", "health"):
            result = self.run(
                [
                    "curl",
                    "-sS",
                    "--max-time",
                    "5",
                    "-o",
                    "/dev/null",
                    "-w",
                    "%{http_code}",
                    f"http://127.0.0.1:{self.mcp_port}/{endpoint}",
                ],
                check=False,
                timeout=10,
            )
            code = result.stdout.strip()
            if result.returncode:
                return False
            if endpoint == "live" and code == "404":
                continue
            return code == "200"
        return False

    def storage_status(self):
        try:
            result = self.run(
                ['curl', '-sS', '--max-time', '5', f'http://127.0.0.1:{self.mcp_port}/health'],
                check=False,
                timeout=10,
            )
            if result.returncode:
                return {'ok': False}
            status = json.loads(result.stdout)['storage']
            if not isinstance(status, dict) or any(
                type(status.get(key)) is not bool for key in ('ok', 'configured')
            ):
                return {'ok': False}
            return {
                key: status[key]
                for key in (
                    'ok',
                    'configured',
                    'scheduler_stalled',
                    'worker_alive',
                    'discovery_stalled',
                    'watch_errors',
                    'runner_compatible',
                    'history_ok',
                    'degraded',
                )
                if type(status.get(key)) is bool
            }
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
            return {'ok': False}

    def status(self, *, probe=True):
        result={}
        for name in sorted(SERVICES):
            try:
                x=self.inspect(name); state=x['State']; result[name]={'status':state['Status'],'health':state.get('Health',{}).get('Status'),'image_id':x['Image'],'restarts':x.get('RestartCount',0)}
            except Exception: result[name]={'status':'missing_or_unavailable'}
        if probe and result['gateway'].get('status')=='running':
            result['gateway']['storage'] = self.storage_status()
        return {'mode':self.mode,'services':result,'backups':sorted(p.name for p in self.backups.glob('*.qcow2'))}
    def wait(self,service,seconds=180):
        end=time.monotonic()+seconds
        while time.monotonic()<end:
            try:
                s=self.inspect(service)['State']
                if s['Running'] and s.get('Health',{}).get('Status','healthy')=='healthy':
                    if service=='gateway':
                        p=self.run(['curl','-fsS','--max-time','5',f'http://127.0.0.1:{self.mcp_port}/health'],check=False,timeout=10)
                        if p.returncode: time.sleep(2); continue
                    return
            except Exception: pass
            time.sleep(2)
        raise RuntimeError(service+' failed health check')
    def rebuild(self,service):
        if service not in ('runner','gateway'): raise ValueError('Only runner/gateway trusted-source rebuild supported')
        old=self.inspect(service); image=old['Config']['Image']; old_id=old['Image']
        backup_tag='localhost/usm-rollback-'+service+':'+str(int(time.time()))
        self.run(['docker','tag',old_id,backup_tag])
        try:
            self.compose('build',service,timeout=3600)
            self.compose('up','-d','--no-deps','--no-build','--force-recreate',service,timeout=600)
            self.wait(service,1800 if service=='runner' and self.mode=='kvm' else 180)
        except Exception as e:
            self.run(['docker','tag',backup_tag,image]); self.compose('up','-d','--no-deps','--no-build','--force-recreate',service)
            self.wait(service,1800 if service=='runner' and self.mode=='kvm' else 180)
            return {'ok':False,'rolled_back':True,'error':str(e),'image':old_id}
        return {'ok':True,'service':service,'image':self.inspect(service)['Image'],'rollback_tag':backup_tag}
    def disk(self):
        if self.mode!='kvm': raise ValueError('KVM mode required')
        mounts=[m for m in self.inspect('runner')['Mounts'] if m['Destination']=='/vm' and m['Type']=='volume']
        if len(mounts)!=1: raise RuntimeError('Expected dedicated KVM volume')
        source=Path(mounts[0]['Source']); p=source/'system.qcow2'
        if p.is_symlink() or not p.is_file(): raise RuntimeError('No regular KVM disk')
        return p
    def copy_disk(self,src,dst):
        if dst.exists() or dst.is_symlink(): raise ValueError('Destination already exists')
        # Only known dedicated VM files and root-owned backup directory.
        self.run(['cp','--reflink=auto','--sparse=always','--preserve=mode,ownership,timestamps',str(src),str(dst)],timeout=7200)
    def snapshot(self,name,restore=False):
        name=valid_name(name); disk=self.disk(); snap=self.backups/(name+'.qcow2')
        if restore and (snap.is_symlink() or not snap.is_file()): raise ValueError('Snapshot missing')
        if not restore and snap.exists(): raise ValueError('Snapshot already exists')
        self.compose('stop','-t','180','runner',timeout=240)
        try:
            if self.inspect('runner')['State']['Running']: raise RuntimeError('Refusing live disk copy')
            if restore:
                saved=self.backups/('before-restore-'+str(time.time_ns())+'.qcow2'); self.copy_disk(disk,saved)
                tmp=disk.with_name('restore-'+str(time.time_ns())+'.qcow2')
                try: self.copy_disk(snap,tmp); os.replace(tmp,disk)
                finally: tmp.unlink(missing_ok=True)
                return {'restored':name,'safety_backup':saved.name}
            tmp=self.backups/('.partial-'+str(time.time_ns()))
            try: self.copy_disk(disk,tmp); os.replace(tmp,snap)
            finally: tmp.unlink(missing_ok=True)
            return {'snapshot':name,'bytes':snap.stat().st_size}
        finally:
            self.compose('start','runner'); self.wait('runner',1800)
    def resize(self,cpus,ram_mb,disk_gb):
        if self.mode!='kvm': raise ValueError('KVM mode required')
        vals={'KVM_CPUS':cpus,'KVM_RAM_MB':ram_mb,'KVM_DISK_GB':disk_gb}
        for key,v in vals.items():
            if key!='KVM_DISK_GB' and v=='auto': continue
            if type(v) is not int or v<1: raise ValueError('Positive integer or auto (CPU/RAM only) required')
        file=self.stack/'.env'; before=file.read_text(); lines=before.splitlines()
        for key,v in vals.items():
            lines=[line for line in lines if line.partition('=')[0]!=key]; lines.append(f'{key}={v}')
        def save(data):
            fd,tmp=tempfile.mkstemp(dir=file.parent,prefix='.env.resize-')
            with os.fdopen(fd,'w') as f: f.write(data); f.flush(); os.fsync(f.fileno())
            os.replace(tmp,file)
        save('\n'.join(lines)+'\n')
        try:
            self.compose('up','-d','--no-deps','--no-build','--force-recreate','runner'); self.wait('runner',1800)
        except Exception:
            save(before); self.compose('up','-d','--no-deps','--no-build','--force-recreate','runner'); self.wait('runner',1800); raise
        return {'settings':vals,'note':'Disk only grows; capacity may not shrink on rollback.'}
    def dispatch(self,op,args):
        with self.lock:
            if op=='status': return self.status()
            if op=='logs':
                name=self.service(args['service']); lines=args.get('lines',100)
                if type(lines) is not int or not 1<=lines<=5000: raise ValueError('Invalid line count')
                p=self.compose('logs','--no-color','--tail',str(lines),name,check=False); return {'output':(p.stdout+p.stderr)[-200000:],'returncode':p.returncode}
            if op=='restart':
                s=self.service(args['service']); self.compose('restart','-t','180',s,timeout=300); self.wait(s,1800 if s=='runner' and self.mode=='kvm' else 180); return {'restarted':s}
            if op=='rebuild': return self.rebuild(args['service'])
            if op=='snapshot': return self.snapshot(args['name'])
            if op=='restore_snapshot': return self.snapshot(args['name'],True)
            if op=='resize_kvm': return self.resize(args['cpus'],args['ram_mb'],args['disk_gb'])
            if op=='watchdog':
                restarted=[]
                for name in ('runner','gateway'):
                    state=self.status(probe=False)['services'][name]
                    if state.get('status')!='running': self.failures[name]=0; continue
                    bad=state.get('health')=='unhealthy'
                    if name=='gateway': bad=not self.gateway_alive()
                    self.failures[name]=self.failures.get(name,0)+1 if bad else 0
                    if self.failures[name]>=3 and time.monotonic()-self.last_restart.get(name,-10000)>600:
                        self.last_restart[name]=time.monotonic(); self.failures[name]=0
                        self.compose('restart','-t','180',name,timeout=300); restarted.append(name)
                return {'restarted':restarted}
            if op=='repair':
                repaired=[]
                for name in ('runner','gateway'):
                    state=self.status(probe=False)['services'][name]
                    # Respect intentional stops. Recreate missing services only on explicit repair.
                    if state['status']=='missing_or_unavailable': self.compose('up','-d','--no-deps','--no-build',name); repaired.append(name)
                    elif state['health']=='unhealthy' or state['status'] in ('exited','dead'):
                        self.compose('restart','-t','180',name); repaired.append(name)
                    else: continue
                    self.wait(name,1800 if name=='runner' and self.mode=='kvm' else 180)
                return {'repaired':repaired,'status':self.status()}
            raise ValueError('Unknown supervisor operation')


def request(path,op,args=None):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
        s.settimeout(10800); s.connect(str(path)); f=s.makefile('rwb')
        f.write(json.dumps({'operation':op,'arguments':args or {}}).encode()+b'\n'); f.flush()
        response=json.loads(f.readline())
    if not response['ok']: raise RuntimeError(response['error'])
    return response['result']

def serve():
    admin=Admin(os.environ['STACK_DIR'],os.environ.get('STACK_MODE','docker'),os.environ['BACKUP_DIR'])
    sock=Path(os.environ.get('ADMIN_SOCKET','/run/universal-sandbox-admin/admin.sock')); sock.parent.mkdir(mode=0o750,parents=True,exist_ok=True)
    gid=grp.getgrnam('sandbox-deploy').gr_gid; os.chown(sock.parent,0,gid); os.chmod(sock.parent,0o750); sock.unlink(missing_ok=True)
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                req=json.loads(self.rfile.readline(65536)); args=req.get('arguments',{})
                if not isinstance(args,dict): raise ValueError('Invalid arguments')
                result={'ok':True,'result':admin.dispatch(req['operation'],args)}
            except Exception as e: result={'ok':False,'error':str(e)}
            self.wfile.write(json.dumps(result).encode()+b'\n')
    with socketserver.ThreadingUnixStreamServer(str(sock),Handler) as server:
        os.chown(sock,0,gid); os.chmod(sock,0o660); server.serve_forever()

if __name__=='__main__': serve()
