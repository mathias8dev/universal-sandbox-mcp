#!/usr/bin/env python3
"""Operator-only disposable real Docker broker lifecycle check."""
import argparse,json,os,pwd,secrets,shutil,subprocess,sys,tempfile
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from maintenance.docker_broker import Broker,read_config,STATE
from maintenance.docker_backend import SOCKET
if __name__=='__main__':
    if os.geteuid()!=0:raise SystemExit('Run with sudo')
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--network-only',action='store_true');parser.add_argument('--egress',action='store_true');args=parser.parse_args()
    user=pwd.getpwnam('sandbox-deploy');cfg=read_config();b=Broker(cfg,STATE)
    if args.network_only:
        code='import tempfile,json;from types import SimpleNamespace;from maintenance.docker_backend import DockerFactory;from maintenance.gpu import read_policy;from pathlib import Path;cfg=json.loads(Path("/etc/universal-sandbox/docker-broker.json").read_text())'
        # Broker config is intentionally root-only; pass only reviewed non-secret settings.
        code='import tempfile,json,sys;from types import SimpleNamespace;from maintenance.docker_backend import DockerFactory;from maintenance.gpu import read_policy;cfg=json.loads(sys.argv[1]);policy=read_policy(cfg["gpu_policy"]);d=tempfile.TemporaryDirectory();f=DockerFactory(d.name,"fixture.invalid",SimpleNamespace(),cfg["settings"],policy);print(f.probe_network(f.network_mode(),gpu=policy["enabled"],egress=sys.argv[2]=="1"));d.cleanup()'
        subprocess.run(['runuser','-u','sandbox-deploy','--','env','PYTHONPATH=/opt/universal-sandbox/control',sys.executable,'-c',code,json.dumps(cfg),'1' if args.egress else '0'],cwd='/',check=True)
        return_code=0
        raise SystemExit(return_code)
    name='dockertest-'+secrets.token_hex(4)
    state=Path(tempfile.mkdtemp(prefix='usm-docker-fixture-',dir='/var/lib'));os.chown(state,user.pw_uid,user.pw_gid)
    settings=state/'settings.json';settings.write_text(json.dumps({'settings':cfg['settings']}));os.chown(settings,user.pw_uid,user.pw_gid);settings.chmod(0o600)
    try:
        # Installed root-owned sources are traversable by the service account.
        script=Path('/opt/universal-sandbox/control/scripts/verify-docker-lifecycle.py')
        subprocess.run(['runuser','-u','sandbox-deploy','--',sys.executable,'-u',str(script),'--socket',SOCKET,'--state',str(state),'--name',name,'--settings',str(settings)],cwd='/',check=True)
    finally:
        # Only the randomly generated, explicitly owned fixture objects.
        names=b.require(['ps','-a','--filter','label=io.universal-sandbox.factory=true','--format','{{.Names}}']).stdout.decode().splitlines()
        for n in names:
            if n.startswith('usm-'+name+'-'):b.remove_container(n)
        images=b.require(['image','ls','--format','{{.Repository}}:{{.Tag}}']).stdout.decode().splitlines()
        for tag in images:
            if tag.startswith('localhost/usm-'+name+'-') and b.own('image',tag,missing=True):b.require(['image','rm','--no-prune',tag])
        volume='usm-data-'+name
        if b.own('volume',volume,missing=True):b.require(['volume','rm',volume])
        shutil.rmtree(state)
