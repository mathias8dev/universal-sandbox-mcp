import importlib.util, json, os, shutil, subprocess, sys
from pathlib import Path
import pytest, yaml
BASE=Path(__file__).resolve().parents[1]

def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module

kvm=load('kvm_launch',BASE/'kvm/launch.py')
upgrade=load('sandbox_upgrade',BASE/'scripts/upgrade.py')

def test_vm_resources(monkeypatch):
    monkeypatch.setattr(kvm,'available_mb',lambda:16384)
    monkeypatch.setattr(kvm.os,'sched_getaffinity',lambda _:set(range(16)))
    assert kvm.resources({})==(16,14336,100)
    assert kvm.resources({'KVM_CPUS':'4','KVM_RAM_MB':'8192','KVM_DISK_GB':'240'})==(4,8192,240)
    with pytest.raises(ValueError): kvm.resources({'KVM_CPUS':'0'})
    monkeypatch.setattr(kvm,'available_mb',lambda:2048)
    with pytest.raises(ValueError): kvm.resources({})


def test_cloud_init_and_secret_separation(tmp_path):
    env={'RUNNER_TOKEN':'runner-token','OIDC_CLIENT_SECRET':'SECRET-DO-NOT-COPY','ARTIFACT_SIGNING_KEY':'NO-COPY','MAX_TOOL_BYTES':'0'}
    user_data=yaml.safe_load(kvm.cloud_config(env))
    assert user_data['resize_rootfs'] and not user_data['ssh_pwauth']
    assert any('sandbox-runner.service' in file['path'] for file in user_data['write_files'])
    assert 'docker-compose-v2' in (BASE/'kvm/guest-install.sh').read_text()
    config=kvm.guest_environment(env)
    assert 'RUNNER_TOKEN=runner-token' in config and 'SECRET-DO-NOT-COPY' not in config and 'NO-COPY' not in config
    assert 'MAX_TOOL_BYTES=0' in config
    with pytest.raises(ValueError): kvm.guest_environment({})


def test_kvm_command(tmp_path):
    args=kvm.qemu_command(tmp_path,8,8192,tmp_path/'system.qcow2',tmp_path/'seed.iso')
    assert args[:5]==['qemu-system-x86_64','-machine','q35,accel=kvm','-cpu','host']
    assert '-snapshot' not in args and '-virtfs' not in args
    assert any('readonly=on' in arg for arg in args)
    assert any('hostfwd=tcp:0.0.0.0:8001-:8001' in arg for arg in args)
    assert not any('2222' in arg for arg in args)
    assert any('2222' in arg for arg in kvm.qemu_command(tmp_path,8,8192,tmp_path/'system.qcow2',tmp_path/'seed.iso',True))


def test_checksum():
    assert kvm.checksum_for('a'*64+' *'+kvm.IMAGE_NAME+'\n',kvm.IMAGE_NAME)=='a'*64
    with pytest.raises(ValueError): kvm.checksum_for('bad checksum',kvm.IMAGE_NAME)


def test_existing_disk_never_reinitialized(tmp_path,monkeypatch):
    path=tmp_path/'system.qcow2';path.write_text('persistent')
    commands=[]
    def fake_run(*args,**kwargs):
        commands.append(args)
        return subprocess.CompletedProcess(args,0,stdout=json.dumps({'format':'qcow2','virtual-size':100*1024**3}))
    monkeypatch.setattr(kvm,'run',fake_run)
    assert kvm.ensure_disk(tmp_path,200)==path
    assert path.read_text()=='persistent'
    assert [args[1] for args in commands]==['info','resize']
    commands.clear();kvm.ensure_disk(tmp_path,40)
    assert [args[1] for args in commands]==['info']


def test_seed_contents(tmp_path,monkeypatch):
    root=tmp_path/'source';root.mkdir();(root/'guest').mkdir()
    for name in ['guest-start.sh','guest-install.sh','sandbox-runner.service','sandbox-bootstrap.service']:
        shutil.copy(BASE/'kvm'/name,root/name)
    for name in ['app.py','core.py']: shutil.copy(BASE/'runner'/name,root/'guest'/name)
    monkeypatch.setattr(kvm,'BASE',root)
    captured={}
    def iso(*args,**kwargs):
        contents=args[-1]; captured.update({p.name:p.read_text() for p in contents.iterdir()})
        Path(args[args.index('-output')+1]).write_bytes(b'iso')
    monkeypatch.setattr(kvm,'run',iso)
    dest=tmp_path/'vm';dest.mkdir()
    assert kvm.make_seed(dest,{'RUNNER_TOKEN':'private-runner-token'}).read_bytes()==b'iso'
    assert set(captured)=={'user-data','meta-data','runner.env','app.py','core.py'}
    assert 'instance-id: universal-sandbox-v1' in captured['meta-data']
    assert 'RUNNER_TOKEN=private-runner-token' in captured['runner.env']
    # The startup script in an existing disk installs these two files only.
    guest = tmp_path / "existing-guest"
    guest.mkdir()
    for name in ("app.py", "core.py"):
        (guest / name).write_text(captured[name])
    subprocess.run(
        [sys.executable, "-I", "-B", "-c",
         "import sys; sys.path.insert(0, '.'); import app; "
         "assert {'watch_page','restore_file','discard_restore','release_revision'} <= app.OPS.keys(); "
         "assert app.watch_root('')['identity']"],
        cwd=guest, check=True, env={**os.environ, "SANDBOX_WORKSPACE": str(guest/"workspace"),
                                  "SANDBOX_STATE": str(guest/"state")},
    )


def test_upgrade_preserves_credentials_and_can_remove_ceilings(tmp_path):
    env=tmp_path/'.env';env.write_text('OIDC_CLIENT_SECRET=original\nRUNNER_CPUS=8\nRUNNER_MEMORY=12g\nMAX_TOOL_BYTES=65536\n')
    upgrade.upgrade(env)
    settings=dict(line.split('=',1) for line in env.read_text().splitlines())
    assert settings['RUNNER_CPUS']=='8' and settings['OIDC_CLIENT_SECRET']=='original'
    token=settings['RUNNER_TOKEN'];assert token
    upgrade.upgrade(env,True)
    settings=dict(line.split('=',1) for line in env.read_text().splitlines())
    assert settings['RUNNER_CPUS']=='0' and settings['RUNNER_MEMORY']=='0' and settings['MAX_TOOL_BYTES']=='0'
    assert settings['RUNNER_TOKEN']==token and settings['OIDC_CLIENT_SECRET']=='original'


def test_compose_kvm_does_not_mount_host_or_publish_runner():
    class Loader(yaml.SafeLoader): pass
    Loader.add_constructor('!override',lambda loader,node:loader.construct_mapping(node,deep=True) if isinstance(node,yaml.MappingNode) else loader.construct_sequence(node,deep=True))
    config=yaml.load((BASE/'compose.kvm.yml').read_text(),Loader=Loader)
    runner=config['services']['runner']
    assert runner['devices']==['/dev/kvm:/dev/kvm']
    assert runner['volumes']==['vm-disk:/vm'] and 'ports' not in runner and not runner.get('privileged')
    assert runner['build']['dockerfile']=='kvm/Dockerfile'
