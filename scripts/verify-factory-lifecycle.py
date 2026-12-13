#!/usr/bin/env python3
"""Verify actual Podman storage semantics as the dedicated rootless Factory account.
Uses a random disposable volume and containers; never mounts an application's data.
The tiny MCP fixture exercises real builds and lifecycle operations over an isolated
loopback port, without a production route, GPU allocation or OAuth mutation.
"""
from __future__ import annotations
import argparse, hashlib, json, os, pwd, secrets, shutil, subprocess, sys, tempfile, zipfile
from types import SimpleNamespace
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from maintenance.factory import Factory, NETWORK_PROBE_IMAGE
from maintenance import factory as factory_module
from maintenance.cgroups import FIXTURE_UNIT, prepare_delegated_cgroup
from maintenance.gpu import read_policy
from maintenance.resources import resource_settings

ACCOUNT='sandbox-deploy'
RUNTIME=Path('/opt/universal-sandbox/factory-runtime')
RUNTIME_DIR='/run/universal-sandbox-factory'
VENV=Path('/opt/universal-sandbox/maintenance-venv/bin/python')
FACTORY_ENV=Path('/etc/universal-sandbox/factory.env')
STAGED_FILES=(
    'maintenance/__init__.py','maintenance/factory.py','maintenance/sources.py','maintenance/gpu.py',
    'maintenance/cgroups.py','maintenance/resources.py','scripts/verify-factory-lifecycle.py',
)
RESOURCE_KEYS=('FACTORY_MEMORY','FACTORY_CPUS','FACTORY_PIDS')


FIXTURE=r'''import json, os
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
assert Path('/data/marker.txt').is_file(), 'persistent data not mounted'
class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path!='/mcp': self.send_error(404); return
        req=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if req.get('method')=='notifications/initialized':
            self.send_response(202); self.send_header('Content-Length','0'); self.end_headers(); return
        if req.get('method')=='initialize':
            result={'protocolVersion':'2025-03-26','capabilities':{'tools':{}},'serverInfo':{'name':'factory-lifecycle-fixture','version':'1'}}
        elif req.get('method')=='tools/list':
            result={'tools':[{'name':'ping','description':'Disposable fixture','inputSchema':{'type':'object'}}]}
        else: self.send_error(400); return
        data=json.dumps({'jsonrpc':'2.0','id':req['id'],'result':result}).encode()
        self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
HTTPServer(('0.0.0.0',8000),Handler).serve_forever()
'''

def fixture_archive(path,broken=False,version=1):
    dockerfile=f'FROM {NETWORK_PROBE_IMAGE}\nRUN mkdir -p /data && chown 10001:10001 /data\nCOPY fixture.py /fixture.py\nUSER 10001:10001\n'
    dockerfile+=f'LABEL usm.fixture.version="{version}"\n'
    dockerfile+=('CMD ["python","-u","-c","print(\'intentional-failure-fixture\'); raise SystemExit(7)"]\n' if broken else 'CMD ["python","-u","/fixture.py"]\n')
    with zipfile.ZipFile(path,'w') as z:
        z.writestr('Dockerfile',dockerfile);z.writestr('fixture.py',FIXTURE)
    return path


def verify_full_lifecycle(f,name,marker,tmp,tracked_containers):
    # The fixture has no external route and uses only dummy OAuth information.
    f.oidc=SimpleNamespace(provision=lambda n,r:{'client_id':'fixture-'+n,'client_secret':'fixture-only'})
    f.public_check=lambda n:{'verified':False,'note':'isolated local fixture'}
    good=fixture_archive(Path(tmp)/'fixture.zip');good2=fixture_archive(Path(tmp)/'fixture2.zip',version=2);bad=fixture_archive(Path(tmp)/'broken.zip',broken=True)
    log=Path(tmp)/'fixture-build.log'
    real_probe=factory_module.probe
    # Keep deliberate failure quick; the production readiness deadline is unchanged.
    factory_module.probe=lambda port,host:real_probe(port,host,wait=8)
    # The operator installer already performed the real HTTP network probe. Reuse
    # a real result within this disposable fixture instead of four more launches.
    mode=f.network_mode(); network=f.probe_network(mode)
    actual_network=f.probe_network
    f.probe_network=lambda selected,**kwargs:network if selected==mode and not kwargs.get('gpu') else actual_network(selected,**kwargs)
    def read(record):
        out=f.podman(['exec',record['container'],'python','-c','from pathlib import Path; print(Path("/data/marker.txt").read_text())']).stdout.strip()
        if out!=marker: raise RuntimeError('Data changed or disappeared during deployment')
    try:
        first=f.deploy(name,good,8000,log,persistent_data=True);read(first['active'])
        second=f.deploy(name,good2,8000,log,persistent_data=True);read(second['active'])
        rev=second['active']['revision'];expected_id=second['active']['image_id']
        def digest(path):
            with Path(path).open('rb') as fsrc:return hashlib.file_digest(fsrc,'sha256').hexdigest()
        source_receipt=f.export_source(name,rev,'https://maintenance.fixture.invalid')
        source_path,_=f.sources.resolve_export(*source_receipt['url'].rsplit('/',2)[-2:])
        assert digest(source_path)==digest(good2)==source_receipt['sha256']
        good2.unlink()
        print('Exact source archived after original upload removed PASS',flush=True)
        bundle_receipt=f.export_bundle(name,rev,'https://maintenance.fixture.invalid',include_image=True,log=log)
        bundle_path,_=f.sources.resolve_export(*bundle_receipt['url'].rsplit('/',2)[-2:])
        assert digest(bundle_path)==bundle_receipt['sha256'] and bundle_receipt['image']['image_id']==expected_id
        assert bundle_receipt['image']['bytes']>0
        with zipfile.ZipFile(bundle_path) as z:
            assert set(z.namelist())=={'source.zip','manifest.json','image.oci.tar'}
        print('Exact source + OCI image portable archive PASS',flush=True)
        if second['previous']['revision']!=first['active']['revision']: raise RuntimeError('Previous revision not retained')
        before=set(tracked_containers)
        try: f.deploy(name,bad,8000,log,persistent_data=True)
        except Exception:
            if not tracked_containers-before or 'intentional-failure-fixture' not in log.read_text(errors='replace'):
                raise RuntimeError('Broken fixture failed before the expected runtime failure; inspect build log')
            if f.tx_path(name).exists():raise RuntimeError('Failed fixture deployment was not recovered')
            current=f.lookup(name)
            if current is None or current['revision']!=second['active']['revision']: raise RuntimeError('Failed fixture did not restore the previous route')
            read(current)
            failed=[x for x in f.list_source_versions(name) if x['status']=='failed']
            assert len(failed)==1 and failed[0]['sha256']==digest(bad)
        else: raise RuntimeError('Broken fixture incorrectly published')
        rolled=f.rollback(name);read(rolled['active'])
        if rolled['active']['revision']!=first['active']['revision']:raise RuntimeError('Wrong rollback revision')
        f.stop(name)
        if f.lookup(name) is not None or f.running(rolled['active']['container']):raise RuntimeError('Fixture stop not effective')
        restarted=f.start(name);read(restarted['active'])
        if not restarted['published']:raise RuntimeError('Fixture was not republished')
        imported=f.import_bundle(name,bundle_path,log);read(imported['active'])
        imported_rev=imported['active']['revision']
        assert f.sources.metadata(name,imported_rev,True)['origin']['revision']==rev
        assert imported['active']['source_sha256']==source_receipt['sha256']
        assert not f.exists('image',second['active']['image'])
        # Test exact binary restore after the original image/tag has been retired.
        image_path,image_meta=f.sources.image(name,rev)
        assert digest(image_path)==image_meta['sha256']
        f.podman(['load','--input',str(image_path)],log)
        restored=f.podman(['image','inspect','--format','{{.Id}}',second['active']['image']]).stdout.strip().removeprefix('sha256:')
        assert restored==expected_id
        args,_=f.runtime_args(False)
        output=f.podman(['run','--rm','--network=none','--security-opt=no-new-privileges','--cap-drop=ALL',*args,second['active']['image'],'python','-c','print("OCI ROUNDTRIP PASS")']).stdout.strip()
        assert output=='OCI ROUNDTRIP PASS'
        # Image is only a disposable fixture; all tracked names are removed in outer finally.
        again=f.export_bundle(name,rev,'https://maintenance.fixture.invalid',include_image=True,log=log)
        assert again['image']['sha256']==bundle_receipt['image']['sha256']
        rebuilt=f.rebuild_source(name,rev,log);read(rebuilt['active'])
        assert rebuilt['active']['source_sha256']==source_receipt['sha256']
        print('Source import/rebuild, retired exact OCI restore and persistent data PASS',flush=True)
        print('Real MCP fixture: build, deploy, redeploy, failed candidate recovery, rollback, stop/start and persisted data verified.',flush=True)
    except BaseException:
        if log.exists(): print('Fixture build log (tail):\n'+log.read_text(errors='replace')[-16000:],file=sys.stderr)
        raise
    finally:
        factory_module.probe=real_probe
        f.probe_network=actual_network


def settings_from(path):
    return resource_settings(Path(path).read_text())


def systemd_command(unit,script,network_only=False,egress=False):
    if not FIXTURE_UNIT.fullmatch(unit): raise ValueError('Invalid fixture unit name')
    # A *system service*, not a scope or sudo/runuser from the desktop session.
    # The fixture account receives a real delegated cgroup and the same Podman
    # storage/runtime configuration as production. Never pass factory.env secrets.
    command=['systemd-run','--system','--wait','--pipe','--collect','--service-type=exec',
        '--unit='+unit,'--property=User='+ACCOUNT,'--property=Group='+ACCOUNT,
        '--property=Delegate=yes','--property=KillMode=control-group',
        '--property=WorkingDirectory='+str(RUNTIME),'--property=UMask=0077',
        '--setenv=HOME=/home/'+ACCOUNT,'--setenv=USER='+ACCOUNT,
        '--setenv=LOGNAME='+ACCOUNT,'--setenv=XDG_RUNTIME_DIR='+RUNTIME_DIR,
        '--setenv=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
        str(VENV),'-u',str(script),'--worker-unit',unit]
    if network_only: command.append('--network-only')
    if egress: command.append('--egress')
    return command


def launch_delegated(network_only=False,egress=False,settings_file=None):
    if os.geteuid()!=0: raise RuntimeError('Run the reviewed operator checkout with sudo')
    if not RUNTIME.is_dir() or RUNTIME.is_symlink(): raise RuntimeError('Factory runtime missing or invalid')
    if not VENV.is_file(): raise RuntimeError('Installed Factory Python environment missing')
    account=pwd.getpwnam(ACCOUNT)
    if account.pw_uid==0: raise RuntimeError('Factory account must be non-root')
    unit='usm-factory-fixture-'+secrets.token_hex(8)+'.service'
    # Home checkouts may be private. Stage only reviewed source + non-secret
    # policy in a root-owned, read-only tree accessible to the service group.
    with tempfile.TemporaryDirectory(prefix='usm-delegated-fixture-',dir='/run') as tmp:
        stage=Path(tmp)
        os.chown(stage,0,account.pw_gid); stage.chmod(0o750)
        for rel in STAGED_FILES:
            src=ROOT/rel
            if src.is_symlink() or not src.is_file(): raise RuntimeError('Invalid reviewed fixture source '+rel)
            dst=stage/rel;dst.parent.mkdir(parents=True,exist_ok=True)
            os.chown(dst.parent,0,account.pw_gid);dst.parent.chmod(0o750)
            shutil.copyfile(src,dst);os.chown(dst,0,account.pw_gid);dst.chmod(0o640)
        policy_path=stage/'fixture-config.json'
        policy = Path('/opt/universal-sandbox/control/deploy/factory-gpu.json')
        cfg={'settings':settings_from(settings_file or FACTORY_ENV),'gpu_policy':read_policy(policy)}
        policy_path.write_text(json.dumps(cfg));os.chown(policy_path,0,account.pw_gid);policy_path.chmod(0o640)
        print('Running Factory verification in delegated systemd unit '+unit,flush=True)
        subprocess.run(systemd_command(unit,stage/'scripts/verify-factory-lifecycle.py',network_only,egress),check=True)


def verify_worker(unit,network_only=False,egress=False):
    if not FIXTURE_UNIT.fullmatch(unit): raise RuntimeError('Invalid fixture unit')
    if os.geteuid()!=pwd.getpwnam(ACCOUNT).pw_uid or os.geteuid()==0:
        raise RuntimeError('Fixture must run as the dedicated non-root Factory account')
    if os.environ.get('XDG_RUNTIME_DIR')!=RUNTIME_DIR:
        raise RuntimeError('Wrong Factory Podman runtime directory')
    if Path.cwd()!=RUNTIME: raise RuntimeError('Wrong Factory runtime working directory')
    cfg=json.loads((ROOT/'fixture-config.json').read_text())
    parent=prepare_delegated_cgroup(unit)
    print('Delegated cgroup payload parent:',parent,flush=True)
    with tempfile.TemporaryDirectory(prefix='usm-cgroup-network-') as tmp:
        f=Factory(Path(tmp)/'state','network-test.invalid',None,settings=cfg['settings'],gpu_policy=cfg['gpu_policy'])
        f.cgroup_delegate=lambda:prepare_delegated_cgroup(unit)
        mode=f.network_mode()
        # Test both production resource profiles: CPU always, GPU when enabled.
        for gpu in ([False,True] if f.gpu_policy['enabled'] else [False]):
            info=f.probe_network(mode,gpu=gpu,egress=egress)
            print('GPU profile' if gpu else 'CPU profile',json.dumps(info,ensure_ascii=False),flush=True)
    print('FACTORY ROOTLESS NETWORK PASS',flush=True)
    print('FACTORY DELEGATED CGROUPS PASS',flush=True)
    if network_only: return
    verify_storage(unit,cfg)


def verify_storage(unit,cfg):
    name='probe-storage-'+secrets.token_hex(8)
    volume='usm-data-'+name
    containers=[f'usm-{name}-{n}' for n in ('write','read')]
    marker=secrets.token_hex(24)
    with tempfile.TemporaryDirectory(prefix='usm-lifecycle-fixture-') as tmp:
        f=Factory(Path(tmp)/'state','lifecycle-test.invalid',None,settings=cfg['settings'],gpu_policy=cfg['gpu_policy'])
        f.cgroup_delegate=lambda:prepare_delegated_cgroup(unit)
        real_podman=f.podman
        tracked_images=set();tracked_containers=set()
        def podman(args,log=None,check=True):
            if args[0]=='build':
                image=args[args.index('-t')+1]
                if not image.startswith('localhost/usm-'+name+'-'):raise RuntimeError('Unexpected fixture image name')
                tracked_images.add(image)
                context=Path(args[-1]).resolve();test_root=Path(tmp).resolve()
                if not context.is_relative_to(test_root):raise RuntimeError('Unexpected fixture build path')
                # The entire fixture already runs as sandbox-deploy; no chmod or
                # root-owned build paths are needed.
            elif args[0]=='run' and '--name' in args:
                container=args[args.index('--name')+1]
                if container.startswith('usm-'+name+'-'):tracked_containers.add(container)
            # Exercise the exact production Podman launcher, including the
            # cgroup bootstrap and scrubbed environment.
            return real_podman(args,log=log,check=check)
        f.podman=podman
        if f.podman(['info','--format','{{.Host.Security.Rootless}}']).stdout.strip()!='true':
            raise RuntimeError('Storage probe requires rootless Podman')
        if f.exists('volume',volume) or any(f.exists('container',c) for c in containers):
            raise RuntimeError('Disposable name collision; retry with new random names')
        attempted=False
        try:
            attempted=True
            assert f.ensure_volume(name)==volume
            # Test the exact native create primitive even if a race has already created it.
            f.podman(['volume','create','--ignore','--driver','local',volume])
            assert f.ensure_volume(name,required=True)==volume
            runtime_args,_=f.runtime_args(False)
            common=['run','--rm','--security-opt=no-new-privileges','--cap-drop=ALL',
                    '--network=none','--user','10001:10001','--pull=missing','--volume',volume+':/data:U',*runtime_args]
            f.podman([*common,'--name',containers[0],NETWORK_PROBE_IMAGE,'python','-c',
                      'from pathlib import Path; import sys; Path("/data/marker.txt").write_text(sys.argv[1])',marker])
            assert f.ensure_volume(name,required=True)==volume
            f.assert_volume_writers(volume)
            read=f.podman([*common,'--name',containers[1],NETWORK_PROBE_IMAGE,'python','-c',
                           'from pathlib import Path; print(Path("/data/marker.txt").read_text())']).stdout.strip()
            if read!=marker: raise RuntimeError('Persistent storage roundtrip failed')
            print('Rootless volume created, reused, and data verified as UID 10001.',flush=True)
            verify_full_lifecycle(f,name,marker,tmp,tracked_containers)
        finally:
            if attempted:
                for c in set(containers)|tracked_containers: f.remove_checked('container',c)
                for image in tracked_images: f.remove_checked('image',image)
                # This is the ONE disposable probe volume generated above. Never
                # apply this cleanup to a deployed service, or use volume prune.
                if f.exists('volume',volume):
                    f.verify_volume(name)
                    f.podman(['volume','rm',volume])
                    if f.exists('volume',volume): raise RuntimeError('Disposable volume cleanup failed')
    print('FACTORY PERSISTENT STORAGE PASS',flush=True)
    print('FACTORY REAL LIFECYCLE PASS',flush=True)
    print('FACTORY SOURCE AND OCI ARCHIVE PASS',flush=True)


if __name__=='__main__':
    if os.geteuid()==0 and len(sys.argv)==1 and FACTORY_ENV.is_file() and 'FACTORY_BACKEND=docker' in FACTORY_ENV.read_text().splitlines():
        raise SystemExit(subprocess.run([sys.executable,str(ROOT/'scripts/verify-docker-host.py')]).returncode)

    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--network-only',action='store_true')
    parser.add_argument('--egress',action='store_true')
    parser.add_argument('--worker-unit',help=argparse.SUPPRESS)
    parser.add_argument('--candidate-settings',type=Path,help=argparse.SUPPRESS)
    args=parser.parse_args()
    try:
        if args.worker_unit: verify_worker(args.worker_unit,args.network_only,args.egress)
        else: launch_delegated(args.network_only,args.egress,args.candidate_settings)
    except (OSError,ValueError,RuntimeError,AssertionError,subprocess.SubprocessError) as e:
        print('Factory lifecycle verification failed:',e,file=sys.stderr);sys.exit(1)
