#!/usr/bin/env python3
"""Operator-only activation of shared NVIDIA CDI for the existing Factory."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from maintenance.gpu import device_args, gpu_info, policy_from, read_policy, QUERY_ARGS

CONTROL = Path('/opt/universal-sandbox/control')
RUNTIME = Path('/opt/universal-sandbox/factory-runtime')
BACKUPS = Path('/var/lib/universal-sandbox-backups')
UNIT = 'universal-sandbox-factory.service'
POLICY = Path('deploy/factory-gpu.json')
PROBE_IMAGE = 'docker.io/library/python:3.12-slim-bookworm'
# No CUDA toolkit inside the probe image is required: CDI injects the host driver.
CUDA_PROBE = r'''
import ctypes as C
import glob
import json
import os
import platform
import shutil
import subprocess
import sys

def diagnostic():
    return json.dumps({'machine':platform.machine(),'uid':os.getuid(),
        'nvidia_smi_path':shutil.which('nvidia-smi'),
        'nvidia_devices':glob.glob('/dev/nvidia*'),
        'path':os.environ.get('PATH','')})
smi_path=shutil.which('nvidia-smi')
if not smi_path:
    smi_path=next((x for x in ('/usr/bin/nvidia-smi','/usr/local/nvidia/bin/nvidia-smi')
                   if os.path.isfile(x) and os.access(x,os.X_OK)),None)
if not smi_path:raise RuntimeError('NVIDIA utility not injected by CDI: '+diagnostic())
try:
    smi=subprocess.run([smi_path,'--query-gpu=name,memory.total','--format=csv,noheader,nounits'],
                       check=True,capture_output=True,text=True).stdout
except (OSError,subprocess.CalledProcessError) as exc:
    raise RuntimeError('nvidia-smi execution failed: '+str(exc)+' '+str(getattr(exc,'stderr',''))+' '+diagnostic()) from exc
try:
    lib = C.CDLL('libcuda.so.1')
except OSError as exc:
    raise RuntimeError('CUDA driver library not available: '+str(exc)+' '+diagnostic()) from exc
def bind(name, args):
    f=getattr(lib,name); f.argtypes=args; f.restype=C.c_int
    def call(*values):
        rc=f(*values)
        if rc: raise RuntimeError(f'{name} failed: CUDA error {rc}')
    return call
P=C.POINTER; I=C.c_int; U=C.c_uint; V=C.c_void_p; D=C.c_uint64; Z=C.c_size_t
bind('cuInit',[U])(0)
count=I(); bind('cuDeviceGetCount',[P(I)])(C.byref(count))
if count.value<1: raise RuntimeError('No CUDA device')
for ordinal in range(count.value):
    dev=I(); ctx=V(); ptr=D(); value=U()
    bind('cuDeviceGet',[P(I),I])(C.byref(dev),ordinal)
    bind('cuCtxCreate_v2',[P(V),U,I])(C.byref(ctx),0,dev)
    try:
        bind('cuMemAlloc_v2',[P(D),Z])(C.byref(ptr),4)
        try:
            bind('cuMemsetD32_v2',[D,U,Z])(ptr,0x1234abcd,1)
            bind('cuMemcpyDtoH_v2',[V,D,Z])(C.byref(value),ptr,4)
            if value.value!=0x1234abcd: raise RuntimeError('CUDA memory round trip mismatch')
        finally: bind('cuMemFree_v2',[D])(ptr)
    finally: bind('cuCtxDestroy_v2',[V])(ctx)
print(json.dumps({'nvidia_smi':smi,'cuda_devices':count.value,'cuda_memory_roundtrip':True}))
'''

# Only these reviewed source files are installed, not arbitrary host paths.
FILES = (
    'maintenance/gpu.py', 'maintenance/factory.py','maintenance/sources.py','README-FACTORY-SOURCES.md','maintenance/cgroups.py','maintenance/resources.py','README-FACTORY-CGROUPS.md','README-FACTORY-RESOURCES.md', 'maintenance/server.py',
    'scripts/verify-factory-lifecycle.py','README-FACTORY-RESILIENCE.md','scripts/verify-factory-network.py', 'README-FACTORY-NETWORK.md',
    'maintenance/registry.py', 'deploy/factory-registry.example.json', 'scripts/setup-factory-registry.py',
    'scripts/verify-registry.py', 'scripts/check-mcp-integration.py', 'README-FACTORY-REGISTRY.md',
    'scripts/setup-factory-gpu.py', 'scripts/reconcile-install.py',
    'scripts/setup-all.sh', 'scripts/install-maintenance.sh', 'mise.toml',
    'README-FACTORY-GPU.md',
)


def run(args, **kwargs):
    return subprocess.run(list(map(str, args)), check=True, **kwargs)


def rootless(args):
    # The same user, HOME, runtime directory and cgroup manager as the Factory.
    return run(['runuser','-u','sandbox-deploy','--','env','-i',
                'HOME=/home/sandbox-deploy','USER=sandbox-deploy','LOGNAME=sandbox-deploy',
                'XDG_RUNTIME_DIR=/run/universal-sandbox-factory',
                'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
                'podman','--cgroup-manager=cgroupfs',*args], cwd=RUNTIME,
               text=True,capture_output=True)


def env(path):
    return dict(line.split('=',1) for line in path.read_text().splitlines() if '=' in line and not line.startswith('#'))


def operator_config(relative):
    local = ROOT / relative
    installed = CONTROL / relative
    for path in (local, installed):
        if path.is_symlink():
            raise RuntimeError(f'Operator profile must be a regular file: {path}')
        if path.is_file():
            return path
    return local.with_suffix('.example.json')


def cdi_present(device):
    p = run(['nvidia-ctk','cdi','list'], text=True, capture_output=True)
    return device in {line.strip() for line in p.stdout.splitlines()}


def ensure_cdi(policy, *, configure=False, install_toolkit=False):
    if not shutil.which('nvidia-smi'):
        raise RuntimeError('nvidia-smi absent on Genesis: install/fix the host NVIDIA driver separately. No driver change attempted.')
    print(run(['nvidia-smi','-L'],text=True,capture_output=True).stdout.strip(),flush=True)
    if not shutil.which('nvidia-ctk'):
        if not install_toolkit:
            raise RuntimeError('NVIDIA Container Toolkit absent. Install it from NVIDIA’s official repository, or use --install-toolkit if the APT repository is already configured. See README-FACTORY-GPU.md.')
        if not configure or not shutil.which('apt-get'):
            raise RuntimeError('--install-toolkit requires activation on a host with APT and the official NVIDIA repository configured')
        # System-level driver integration is not a Mise language/runtime package.
        # Do not add repositories, install a driver or change existing Docker configuration.
        run(['apt-get','update'])
        run(['apt-get','install','-y','--no-install-recommends','nvidia-container-toolkit'])
    if cdi_present(policy['device']): return
    if not configure:
        raise RuntimeError('Selected NVIDIA CDI device not found; run mise run setup:gpu to configure CDI')
    service = subprocess.run(['systemctl','cat','nvidia-cdi-refresh.service'],capture_output=True)
    if service.returncode == 0:
        run(['systemctl','restart','nvidia-cdi-refresh.service'])
    else:
        # Legacy toolkit: only create a new standard CDI file. Do not overwrite another operator's specification.
        dest = Path('/etc/cdi/nvidia.yaml')
        if dest.exists() or dest.is_symlink():
            raise RuntimeError('Existing CDI specification lacks the selected device. Inspect/regenerate it with nvidia-ctk; no file overwritten.')
        dest.parent.mkdir(mode=0o755,parents=True,exist_ok=True)
        run(['nvidia-ctk','cdi','generate','--output='+str(dest)])
    if not cdi_present(policy['device']):
        raise RuntimeError('Selected NVIDIA CDI device still missing after generation')


def probe(policy):
    if rootless(['info','--format','{{.Host.Security.Rootless}}']).stdout.strip()!='true':
        raise RuntimeError('Refusing to test GPU with non-rootless Podman')
    print('Running NVIDIA/CUDA probe as sandbox-deploy, container UID 10001 ...',flush=True)
    p=rootless(['run','--rm','--pull=missing','--network=none','--security-opt=no-new-privileges',
                '--cap-drop=ALL','--user','10001:10001',*device_args(policy),PROBE_IMAGE,'python','-c',CUDA_PROBE])
    obj=json.loads(p.stdout)
    devices=gpu_info(obj['nvidia_smi'])
    if obj['cuda_devices']<1 or obj['cuda_memory_roundtrip'] is not True:
        raise RuntimeError('CUDA probe did not complete successfully')
    print(json.dumps({'gpu':devices,'cuda_devices':obj['cuda_devices'],'cuda_memory_roundtrip':'PASS'},ensure_ascii=False),flush=True)
    return devices


def active_jobs(state):
    jobs=Path(state)/'jobs'
    result=[]
    if jobs.exists():
        for path in jobs.glob('*.json'):
            # Never follow symbolic links from this unprivileged service directory.
            if path.is_symlink(): raise RuntimeError('Unexpected symlink in maintenance jobs directory')
            with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW)) as f: r=json.load(f)
            if r.get('status') in ('queued','running'): result.append(path.stem)
    return result


def atomic_write(path, data, *, mode=0o644, uid=0, gid=0):
    path=Path(path)
    if path.is_symlink(): raise RuntimeError('Refusing symlink target: '+str(path))
    fd,tmp=tempfile.mkstemp(prefix='.'+path.name+'-',dir=path.parent)
    try:
        os.fchmod(fd,mode); os.fchown(fd,uid,gid)
        with os.fdopen(fd,'wb') as f: f.write(data); f.flush(); os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def snapshot(path):
    if path.is_symlink(): raise RuntimeError('Refusing symlink: '+str(path))
    if not path.exists(): return None
    st=path.stat()
    if not stat.S_ISREG(st.st_mode): raise RuntimeError('Expected regular file: '+str(path))
    return (path.read_bytes(),stat.S_IMODE(st.st_mode),st.st_uid,st.st_gid)


def restore(path, previous):
    if previous is None: path.unlink(missing_ok=True)
    else:
        data,mode,uid,gid=previous
        atomic_write(path,data,mode=mode,uid=uid,gid=gid)


def health(port,enabled=None):
    with urllib.request.urlopen(f'http://127.0.0.1:{port}/health',timeout=3) as r: body=json.load(r)
    if body.get('ok') is not True or body.get('service')!='maintenance-factory': return False
    if enabled is None: return True  # rollback may restore a pre-cgroup version
    return body.get('shared_gpu_enabled') is enabled and body.get('factory_cgroup_version')==1 and body.get('factory_cgroup_ready') is True


def wait_health(port,enabled=None):
    for _ in range(20):
        try:
            if health(port,enabled): return
        except (OSError,ValueError): pass
        time.sleep(1)
    raise RuntimeError('Factory health check failed after restart')


def activate(policy, cfg):
    port=int(cfg['MAINT_PORT']); state=cfg.get('FACTORY_STATE','/var/lib/universal-sandbox-factory')
    if active_jobs(state): raise RuntimeError('Maintenance jobs are active. Finish them before restarting the Factory.')
    src_policy=ROOT/POLICY
    targets={CONTROL/rel:(ROOT/rel).read_bytes() for rel in FILES}
    registry = ROOT / 'deploy/factory-registry.json'
    if registry.is_file():
        targets[CONTROL/'deploy/factory-registry.json'] = registry.read_bytes()
    data=(json.dumps(policy,indent=2)+'\n').encode()
    targets[CONTROL/POLICY]=data
    previous={path:snapshot(path) for path in (*targets,src_policy)}
    if all(path.is_file() and path.read_bytes()==contents for path,contents in targets.items()) and (not src_policy.is_file() or src_policy.read_bytes()==data):
        try:
            if health(port,True):
                print('Shared GPU already enabled. No service restart needed.'); return
        except (OSError,ValueError): pass
    BACKUPS.mkdir(mode=0o700,parents=True,exist_ok=True)
    backup=Path(tempfile.mkdtemp(prefix='factory-gpu-',dir=BACKUPS)); backup.chmod(0o700)
    for path,old in previous.items():
        if old is not None:
            name=('checkout-policy.json' if path==src_policy else str(path.relative_to(CONTROL)))
            dest=backup/name; dest.parent.mkdir(parents=True,exist_ok=True); dest.write_bytes(old[0]); dest.chmod(0o600)
    print('Private rollback backup:',backup,flush=True)
    # Only the Factory restarts; not the main stack, KVM, Keycloak, or Cloudflare.
    run(['systemctl','stop',UNIT])
    try:
        for path,contents in targets.items():
            atomic_write(path,contents)
        old=previous[src_policy]
        if old is not None:
            atomic_write(src_policy,data,mode=old[1],uid=old[2],gid=old[3])
        run(['systemctl','start',UNIT]); wait_health(port,True)
    except BaseException:
        subprocess.run(['systemctl','stop',UNIT],check=False)
        for path,old in previous.items(): restore(path,old)
        run(['systemctl','start',UNIT]); wait_health(port)
        raise RuntimeError('GPU activation failed; previous Factory source and policy restored. Backup: '+str(backup))
    print('FACTORY SHARED GPU PASS — source and installed policy synchronized.',flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check',action='store_true',help='Only verify actual GPU visibility and CUDA memory access; no service or configuration changes')
    parser.add_argument('--install-toolkit',action='store_true',help='If missing, install NVIDIA Container Toolkit from an already configured official APT repository')
    args=parser.parse_args()
    if os.geteuid()!=0: raise RuntimeError('Run the reviewed operator source with sudo')
    if ROOT==CONTROL: raise RuntimeError('Run from your original operator checkout')
    if not CONTROL.is_dir() or not RUNTIME.is_dir(): raise RuntimeError('Install the Factory first')
    if args.check and args.install_toolkit: raise RuntimeError('--check never installs packages')
    cfg=env(CONTROL/'.maintenance.env')
    original=read_policy(operator_config(POLICY))
    policy=policy_from({**original,'enabled':True})
    if cfg.get('FACTORY_BACKEND')=='docker' or env(Path('/etc/universal-sandbox/factory.env')).get('FACTORY_BACKEND')=='docker':
        ensure_cdi(policy,configure=not args.check,install_toolkit=args.install_toolkit)
        code="import importlib.util,json,sys\nfrom pathlib import Path\nroot=Path.cwd()\nspec=importlib.util.spec_from_file_location('setup_docker',root/'scripts/setup-factory-docker.py')\nm=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)\npolicy=json.loads(sys.argv[1])\nif sys.argv[2]=='check':\n    m.gpu_preflight(m.Broker(m.read_config(),m.STATE),policy)\n    if m.health(int(m.helpers.env(m.FACTORY_ENV)['MAINT_PORT'])).get('shared_gpu_enabled') is not True:raise RuntimeError('Shared GPU not enabled in Factory')\nelse:m.install(gpu_policy=policy)\n"
        run(['/opt/universal-sandbox/maintenance-venv/bin/python','-c',code,json.dumps(policy),'check' if args.check else 'activate'],cwd=ROOT)
        if not args.check:
            old=snapshot(ROOT/POLICY)
            if old is not None:
                atomic_write(ROOT/POLICY,(json.dumps(policy,indent=2)+'\n').encode(),mode=old[1],uid=old[2],gid=old[3])
        return
    if not args.check and active_jobs(cfg.get('FACTORY_STATE','/var/lib/universal-sandbox-factory')):
        raise RuntimeError('Maintenance jobs are active; no changes made')
    ensure_cdi(policy,configure=not args.check,install_toolkit=args.install_toolkit)
    probe(policy)
    if args.check:
        live=read_policy(CONTROL/POLICY)
        if live!=original or not live['enabled'] or not health(int(cfg['MAINT_PORT']),True):
            raise RuntimeError('Hardware probe passed but Factory GPU activation/configuration is not synchronized')
        print('FACTORY SHARED GPU PASS',flush=True)
    else: activate(policy,cfg)


if __name__=='__main__':
    try: main()
    except subprocess.CalledProcessError as exc:
        # Output may explain an inaccessible device or OCI runtime incompatibility; no OAuth secrets are passed.
        if exc.stderr: print(exc.stderr.strip(),file=sys.stderr)
        print('GPU setup failed:',exc,file=sys.stderr); sys.exit(1)
    except (RuntimeError,ValueError,OSError,KeyError) as exc:
        print('GPU setup failed:',exc,file=sys.stderr); sys.exit(1)
