#!/usr/bin/env python3
"""Operator-only migration to Genesis' existing default rootful Docker daemon."""
from __future__ import annotations
import argparse,fcntl,importlib.util,json,os,pwd,stat,subprocess,sys,tempfile,time,urllib.request
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from maintenance.docker_broker import Broker,CONFIG,STATE,read_config
from maintenance.docker_migrate import migrate,podman_cli
from maintenance.gpu import read_policy,gpu_info,QUERY_ARGS
from maintenance.factory import NETWORK_PROBE_IMAGE
from maintenance.registry import config_from
from maintenance.cgroups import resource_limits
from maintenance.sources import write_json
spec=importlib.util.spec_from_file_location('setup_gpu',ROOT/'scripts/setup-factory-gpu.py')
helpers=importlib.util.module_from_spec(spec);spec.loader.exec_module(helpers)
CONTROL=helpers.CONTROL;UNIT=helpers.UNIT;BACKUPS=helpers.BACKUPS
BROKER_UNIT='universal-sandbox-docker-broker.service'
UNIT_DIR=Path('/etc/systemd/system')
FACTORY_ENV=Path('/etc/universal-sandbox/factory.env')
DOCKER_DROPIN=UNIT_DIR/(UNIT+'.d')/'zz-docker-backend.conf'
VENV=Path('/opt/universal-sandbox/maintenance-venv/bin/python')
FILES=(
 'maintenance/docker_backend.py','maintenance/docker_broker.py','maintenance/docker_migrate.py',
 'maintenance/universal-sandbox-docker-broker.service','maintenance/docker-factory.conf',
 'maintenance/factory.py','maintenance/server.py','maintenance/sources.py','maintenance/cgroups.py',
 'maintenance/resources.py','maintenance/gpu.py','maintenance/registry.py','maintenance/requirements.txt',
 'scripts/setup-factory-docker.py','scripts/setup-factory-registry.py','scripts/setup-factory-gpu.py',
 'scripts/verify-registry.py','scripts/verify-factory-lifecycle.py','scripts/verify-factory-network.py',
 'scripts/verify-docker-lifecycle.py','scripts/verify-docker-host.py','scripts/check-maintenance.py',
 'scripts/check-mcp-integration.py','scripts/reconcile-install.py','scripts/install-maintenance.sh',
 'maintenance/setup.py','mise.toml','README-FACTORY-SOURCES.md','README-FACTORY-DOCKER.md',
 'README-FACTORY-REGISTRY.md','README-FACTORY-CGROUPS.md','README-FACTORY-RESILIENCE.md',
 'README-FACTORY-RESOURCES.md','README-FACTORY-NETWORK.md','README-FACTORY-GPU.md',
 'deploy/factory-gpu.example.json','deploy/factory-registry.example.json',
)
def run(*a,check=True,**kw):return subprocess.run(list(map(str,a)),check=check,**kw)
def get_prop(unit,key):return run('systemctl','show',unit,'-p',key,'--value',capture_output=True,text=True).stdout.strip()
def with_backend(data):
    lines=[x for x in data.decode().splitlines() if not x.startswith('FACTORY_BACKEND=')]
    return ('\n'.join([*lines,'FACTORY_BACKEND=docker'])+'\n').encode()
def health(port):
    with urllib.request.urlopen(f'http://127.0.0.1:{port}/health',timeout=3) as r:h=json.load(r)
    if h.get('service')!='maintenance-factory' or h.get('factory_backend')!='docker' or h.get('factory_docker_ready') is not True:raise RuntimeError('Factory Docker health not ready')
    return h
def wait_health(port):
    for _ in range(40):
        try:return health(port)
        except (OSError,ValueError,RuntimeError):time.sleep(.5)
    raise RuntimeError('Factory Docker API not healthy; inspect journalctl -u '+UNIT)
def wait_socket():
    from maintenance.docker_backend import DockerClient
    for _ in range(40):
        try:
            DockerClient().call('health');return
        except (OSError,RuntimeError,ValueError):time.sleep(.5)
    raise RuntimeError('Docker broker not healthy; inspect journalctl -u '+BROKER_UNIT)
def check_account():
    groups=run('id','-nG','sandbox-deploy',capture_output=True,text=True).stdout.split()
    if set(groups)&{'docker','sudo','wheel'}:raise RuntimeError('sandbox-deploy must not belong to docker/sudo/wheel')
    # Test the actual socket permission as the unprivileged user. A generic
    # failed Docker CLI invocation (e.g. private cwd) is not evidence of denial.
    code='import socket,sys; s=socket.socket(socket.AF_UNIX); s.connect("/var/run/docker.sock")'
    r=run('runuser','-u','sandbox-deploy','--',sys.executable,'-c',code,cwd='/',check=False,capture_output=True,text=True)
    if r.returncode==0:raise RuntimeError('sandbox-deploy unexpectedly has direct Docker socket access')
    if 'PermissionError: [Errno 13]' not in r.stderr:raise RuntimeError('Docker socket isolation check inconclusive: '+r.stderr.strip()[-2000:])
def gpu_preflight(broker,policy):
    if not policy['enabled']:return
    # Current CDI policy is retained; no daemon restart or driver reconfiguration.
    helpers.ensure_cdi(policy,configure=False)
    platform,helper=broker.native_helper_image()
    print('Testing Docker CUDA on '+platform+' using verified native image '+helper+' before stopping existing workloads ...',flush=True)
    args=['run','--rm','--platform',platform,'--pull','never','--network','none','--security-opt','no-new-privileges=true','--cap-drop','ALL','--user','10001:10001','--device',policy['device'],helper,'python','-c',helpers.CUDA_PROBE]
    try:
        obj=json.loads(broker.require(args).stdout)
    except (RuntimeError,ValueError) as exc:
        raise RuntimeError('Native CUDA preflight failed on '+platform+'; migration not started. Inspect the CDI injection/driver diagnostic below. '+str(exc)) from exc
    gpu_info(obj['nvidia_smi'])
    if obj['cuda_devices']<1 or obj['cuda_memory_roundtrip'] is not True:raise RuntimeError('Docker CUDA probe did not pass')
    print('DOCKER CUDA MEMORY ROUNDTRIP PASS',flush=True)
def verify_host(broker,policy):
    print('Default Docker preflight:',broker.health(),flush=True)
    platform,helper=broker.native_helper_image()
    print('Native helper verified:',platform,helper,flush=True)
    gpu_preflight(broker,policy)

def preflight_only():
    if os.geteuid()!=0 or ROOT==CONTROL:raise RuntimeError('Run the reviewed operator checkout with sudo')
    check_account()
    cfg=helpers.env(FACTORY_ENV)
    policy_path=CONTROL/'deploy/factory-gpu.json';policy=read_policy(policy_path)
    settings={k:cfg.get(k,v) for k,v in {'FACTORY_CPUS':'0','FACTORY_MEMORY':'0','FACTORY_PIDS':'0','FACTORY_MAX_EXPANDED':'2147483648','FACTORY_MAX_FILES':'100000'}.items()}
    b=Broker({'settings':settings,'gpu_policy':str(policy_path)},STATE)
    verify_host(b,policy)
    print('DOCKER HOST PREFLIGHT PASS; no Factory service, volume or workload changed.',flush=True)

def clear_legacy_unit(cgroup):
    # The migration has already stopped every known Podman workload. Only the
    # abandoned processes in this exact old Factory unit may be terminated.
    if not cgroup:cgroup='/system.slice/'+UNIT
    rel=Path(cgroup)
    if not rel.is_absolute() or rel.name!=UNIT or '..' in rel.parts:raise RuntimeError('Unexpected legacy cgroup location')
    base=Path('/sys/fs/cgroup').joinpath(*rel.parts[1:])
    if not base.exists():return
    # No Docker child is below this path. Kill only the obsolete delegated unit.
    def populated():
        try:return 'populated 1' in (base/'cgroup.events').read_text().splitlines()
        except FileNotFoundError:return False
    if populated():
        print('Stopping remaining legacy Podman runtime processes in the old Factory unit',flush=True)
        for sig in ('SIGTERM','SIGKILL'):
            run('systemctl','kill','--kill-whom=all','--signal='+sig,UNIT,check=False,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            for _ in range(25):
                if not populated():break
                time.sleep(.2)
            if not populated():break
    if populated():raise RuntimeError('Old Factory cgroup remains populated; no unrelated process was killed')
    # Remove only empty old subgroups, and disable the controllers on the now
    # empty old unit. Nothing global or outside this exact legacy unit is changed.
    if base.exists():
        for d in sorted((p for p in base.rglob('*') if p.is_dir()),key=lambda p:len(p.parts),reverse=True):
            try:d.rmdir()
            except FileNotFoundError:pass
        if base.exists():
            ctr=base/'cgroup.subtree_control';names=ctr.read_text().split()
            if names:ctr.write_text(' '.join('-'+n for n in names))
    print('Legacy delegated cgroup cleared',flush=True)
def snapshot_targets(targets,backup):
    previous={p:helpers.snapshot(p) for p in targets}
    manifest=[]
    for i,(p,old) in enumerate(previous.items()):
        row={'path':str(p),'file':None}
        if old is not None:
            data,mode,uid,gid=old;dest=backup/(f'file-{i:03d}');dest.write_bytes(data);dest.chmod(0o600)
            row.update(file=dest.name,mode=mode,uid=uid,gid=gid)
        manifest.append(row)
    write_json(backup/'files.json',manifest)
    return previous
def install(gpu_policy=None):
    if os.geteuid()!=0 or ROOT==CONTROL:raise RuntimeError('Run the reviewed operator checkout with sudo')
    check_account()
    if not FACTORY_ENV.is_file() or not (CONTROL/'.maintenance.env').is_file():raise RuntimeError('Install the existing Universal Sandbox first')
    cfg=helpers.env(FACTORY_ENV);maint=CONTROL/'.maintenance.env';port=int(cfg['MAINT_PORT'])
    state=Path(cfg.get('FACTORY_STATE','/var/lib/universal-sandbox-factory'))
    if state.is_symlink() or not state.is_dir():raise RuntimeError('Unexpected Factory state directory')
    registry_path=state/'registry.json';registry=json.loads(registry_path.read_text()) if registry_path.exists() else {}
    installed_docker=cfg.get('FACTORY_BACKEND')=='docker'
    migrated_registry=bool(registry) and all((e.get('active') or {}).get('backend')=='docker' for e in registry.values())
    if installed_docker:
        if any((e.get('active') or {}).get('backend')!='docker' for e in registry.values()):
            raise RuntimeError('Mixed registry backends; review migration journal before proceeding')
    if helpers.active_jobs(state):raise RuntimeError('Maintenance jobs still active; no changes made')
    if not installed_docker and list((state/'transactions').glob('*.json')):raise RuntimeError('Pending legacy transactions require operator recovery before migration')
    # Use the installed operator GPU policy unless explicitly enabling/changing it.
    policy_path=CONTROL/'deploy/factory-gpu.json';policy=read_policy(policy_path) if gpu_policy is None else gpu_policy
    settings={k:cfg.get(k,v) for k,v in {'FACTORY_CPUS':'0','FACTORY_MEMORY':'0','FACTORY_PIDS':'0','FACTORY_MAX_EXPANDED':'2147483648','FACTORY_MAX_FILES':'100000'}.items()}
    resource_limits(settings,policy,False);resource_limits(settings,policy,True)
    registry_config=helpers.operator_config('deploy/factory-registry.json').read_bytes()
    config_from(json.loads(registry_config))
    live_registry_config=CONTROL/'deploy/factory-registry.json'
    if not installed_docker and live_registry_config.is_file():
        live=live_registry_config.read_bytes();config_from(json.loads(live))
        if json.loads(live)!=json.loads(registry_config):
            print('Preserving the installed registry configuration for this migration; use setup:registry afterwards to apply pending checkout changes.',flush=True)
            registry_config=live
    broker_cfg={'settings':settings,'gpu_policy':str(policy_path)}
    # Preflight uses a private candidate policy file; no production config change.
    BACKUPS.mkdir(mode=0o700,parents=True,exist_ok=True)
    backup=Path(tempfile.mkdtemp(prefix='factory-docker-',dir=BACKUPS));backup.chmod(0o700)
    candidate=backup/'gpu-policy.json';candidate.write_text(json.dumps(policy));candidate.chmod(0o600)
    b=Broker({'settings':settings,'gpu_policy':str(candidate)},STATE)
    verify_host(b,policy)
    # Test the real SDK/registry contract before copying reviewed files.
    e=dict(os.environ);e.pop('FACTORY_BACKEND',None)
    run(VENV,ROOT/'scripts/verify-registry.py',cwd=ROOT,env=e)
    if helpers.active_jobs(state):raise RuntimeError('Maintenance job started during preflight; no changes made')
    old_cgroup=get_prop(UNIT,'ControlGroup')
    targets={CONTROL/f:(ROOT/f).read_bytes() for f in FILES}
    targets[CONTROL/'deploy/factory-registry.json']=registry_config
    targets[policy_path]=(json.dumps(policy,indent=2)+'\n').encode()
    targets[FACTORY_ENV]=with_backend(FACTORY_ENV.read_bytes());targets[maint]=with_backend(maint.read_bytes())
    targets[CONFIG]=(json.dumps(broker_cfg,indent=2)+'\n').encode()
    targets[UNIT_DIR/BROKER_UNIT]=(ROOT/'maintenance/universal-sandbox-docker-broker.service').read_bytes()
    DOCKER_DROPIN.parent.mkdir(mode=0o755,exist_ok=True)
    targets[DOCKER_DROPIN]=(ROOT/'maintenance/docker-factory.conf').read_bytes()
    # Do not replace the operator's base API unit or unrelated drop-ins.
    previous=snapshot_targets([*targets,registry_path],backup)
    print('Private migration backup:',backup,flush=True)
    run('systemctl','stop',UNIT)
    if helpers.active_jobs(state):raise RuntimeError('Unexpected active job after stopping API')
    # Re-read registry after stopping API; refuse a concurrent publication.
    if (json.loads(registry_path.read_text()) if registry_path.exists() else {})!=registry:
        raise RuntimeError('Registry changed during preflight; rerun after reviewing backup')
    try:
        # Legacy migration is intentionally one-time. Docker children stay
        # running during subsequent API/broker updates.
        if not installed_docker:
            if migrated_registry:
                new=registry
                print('Resuming an already migrated Docker registry; no data copied again.',flush=True)
            elif registry:
                new=migrate(registry,b,podman_cli(),cfg['FACTORY_ZONE'],backup/'migration')
            else:new={}
            user=pwd.getpwnam('sandbox-deploy')
            helpers.atomic_write(registry_path,json.dumps(new,indent=2).encode(),mode=0o600,uid=user.pw_uid,gid=user.pw_gid)
            clear_legacy_unit(old_cgroup)
        else:new=registry
        # After migration commit keep the new Docker volumes even if API
        # activation fails. The original Podman volume is retained as a backup.
        write_json(backup/'migration-committed.json',{'backend':'docker','time':time.time()})
        run('systemctl','stop',BROKER_UNIT,check=False,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        for p,data in targets.items():
            p.parent.mkdir(mode=0o755,parents=True,exist_ok=True)
            old=previous[p]
            if p in (FACTORY_ENV,maint):
                _,mode,uid,gid=old;helpers.atomic_write(p,data,mode=mode,uid=uid,gid=gid)
            else:helpers.atomic_write(p,data,mode=0o600 if p==CONFIG else 0o644)
        run('systemctl','daemon-reload')
        if get_prop(UNIT,'Delegate') not in ('no','false') or get_prop(UNIT,'KillMode')!='control-group' or get_prop(UNIT,'User')!='sandbox-deploy':
            raise RuntimeError('Effective Factory unit overrides conflict with Docker separation; inspect systemctl cat '+UNIT)
        run('systemctl','enable','--now',BROKER_UNIT);wait_socket()
        run('systemctl','reset-failed',UNIT,check=False)
        run('systemctl','start',UNIT);h=wait_health(port)
        if h.get('factory_sources_version')!=1:raise RuntimeError('Source archive support not active')
        # A second start is the original regression: Docker workloads must
        # remain alive with unchanged PIDs across a real API restart.
        before={r['container']:b.own('container',r['container'])['State']['Pid'] for e in new.values() if e.get('published') for r in [e['active']]}
        run('systemctl','restart',UNIT);wait_health(port)
        for n,pid in before.items():
            if not pid or b.own('container',n)['State']['Pid']!=pid:raise RuntimeError('Docker child did not survive API restart: '+n)
        print('FACTORY DOCKER DEFAULT MIGRATION PASS; independent API restart verified.',flush=True)
        print('Original Podman containers, images and volumes retained (stopped). Backup:',backup,flush=True)
    except BaseException:
        print('Activation incomplete. Do not delete Docker/Podman data. Private backup:',backup,file=sys.stderr,flush=True)
        # When already using Docker and no migration was performed, restore the
        # preceding reviewed control-plane files. Never restore stale app data.
        if installed_docker:
            run('systemctl','stop',UNIT,BROKER_UNIT,check=False)
            for p,old in previous.items():
                if p!=registry_path:helpers.restore(p,old)
            run('systemctl','daemon-reload')
            run('systemctl','start',BROKER_UNIT,UNIT,check=False)
        raise
def main():
    a=argparse.ArgumentParser(description=__doc__)
    mode=a.add_mutually_exclusive_group()
    mode.add_argument('--check',action='store_true',help='Check the already migrated Factory')
    mode.add_argument('--preflight',action='store_true',help='Verify native image and actual configured CUDA without migrating or stopping workloads')
    args=a.parse_args()
    if args.preflight:return preflight_only()
    if args.check:
        cfg=helpers.env(FACTORY_ENV)
        if cfg.get('FACTORY_BACKEND')!='docker':raise RuntimeError('Factory still uses legacy Podman')
        check_account();b=Broker(read_config(),STATE);print(b.health());print(health(int(cfg['MAINT_PORT'])));return
    # Exclude two simultaneous operator migrations.
    BACKUPS.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (BACKUPS/'factory-docker.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB);install()
if __name__=='__main__':
    try:main()
    except (RuntimeError,ValueError,OSError,KeyError,subprocess.SubprocessError) as e:
        print('Factory Docker setup failed:',e,file=sys.stderr);sys.exit(1)
