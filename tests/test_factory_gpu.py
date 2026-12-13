"""GPU policy, rootless Podman argv and operator migration regression tests."""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from maintenance.gpu import device_args, gpu_info, policy_from, read_policy, QUERY_ARGS
from test_maintenance import mocked_factory, archive
from maintenance import factory

ROOT=Path(__file__).resolve().parents[1]
SPEC=importlib.util.spec_from_file_location('setup_factory_gpu',ROOT/'scripts/setup-factory-gpu.py')
setup=importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(setup)


def gpu_factory(tmp_path,monkeypatch,policy=None,fail_gpu=False):
    f,calls=mocked_factory(tmp_path,monkeypatch)
    f.gpu_policy=policy_from({'enabled':True,**(policy or {})})
    original=f.podman
    def run(args,log=None,check=True):
        if args[0]=='exec':
            calls.append(args)
            if fail_gpu: raise subprocess.CalledProcessError(1,args)
            return SimpleNamespace(stdout='NVIDIA GeForce RTX 4070, 8192\n',stderr='',returncode=0)
        return original(args,log,check)
    monkeypatch.setattr(f,'podman',run)
    return f,calls


def test_gpu_is_opt_in(tmp_path,monkeypatch):
    f,calls=mocked_factory(tmp_path,monkeypatch)
    with pytest.raises(RuntimeError,match='disabled'): f.deploy('audio',archive(tmp_path/'a.zip'),8000,tmp_path/'log',gpu=True)
    assert not calls
    result=f.deploy('audio',tmp_path/'a.zip',8000,tmp_path/'log')
    assert not result['active']['gpu']
    assert '--device' not in next(c for c in calls if c[0]=='run')


@pytest.mark.parametrize('bad',[{'enabled':'true'},{'device':'/dev/kvm'},{'device':'nvidia.com/gpu=all --privileged'},{'device':'--privileged'},{'extra':True},{'memory':'--privileged'},{'cpus':'-1'},{'pids':'abc'}])
def test_invalid_gpu_policies(bad):
    with pytest.raises(ValueError): policy_from(bad)


@pytest.mark.parametrize('device',['nvidia.com/gpu=all','nvidia.com/gpu=0','nvidia.com/gpu=GPU-abcdef01-2345-6789-abcd-ef0123456789'])
def test_cdi_selectors(device):
    assert device_args(policy_from({'enabled':True,'device':device}))==['--device',device,'--group-add','keep-groups']


def test_missing_policy_is_disabled(tmp_path):
    assert not read_policy(tmp_path/'missing.json')['enabled']


@pytest.mark.parametrize('output',['','NVIDIA 4070, [N/A]','NVIDIA 4070, 0','not a csv'])
def test_bad_gpu_probe(output):
    with pytest.raises(RuntimeError): gpu_info(output)


def test_gpu_run_and_no_gpu_during_build(tmp_path,monkeypatch):
    f,calls=gpu_factory(tmp_path,monkeypatch)
    r=f.deploy('audio',archive(tmp_path/'a.zip'),8000,tmp_path/'log',persistent_data=True,gpu=True)
    build=next(c for c in calls if c[0]=='build')
    run=next(c for c in calls if c[0]=='run')
    assert '--device' not in build and '--device' in run
    assert run[run.index('--device')+1]=='nvidia.com/gpu=all'
    assert run[run.index('--group-add')+1]=='keep-groups'
    assert '--privileged' not in run and '--security-opt=no-new-privileges' in run and '--cap-drop=ALL' in run
    assert run[run.index('--memory')+1]=='0' and run[run.index('--cpus')+1]=='0' and run[run.index('--pids-limit')+1]=='-1'
    assert run[run.index('--volume')+1]=='usm-data-audio:/data:U'
    assert any(c[0]=='exec' and c[2:]==QUERY_ARGS for c in calls)
    assert r['active']['gpu_device']=='nvidia.com/gpu=all'
    assert r['active']['gpu_probe']==[{'name':'NVIDIA GeForce RTX 4070','memory_mib':8192}]
    assert f.registry()['audio']['active']==r['active']


def test_gpu_optional_resource_limits(tmp_path,monkeypatch):
    f,calls=gpu_factory(tmp_path,monkeypatch,{'memory':'6g','cpus':'4.5','pids':'1024'})
    f.deploy('audio',archive(tmp_path/'a.zip'),8000,tmp_path/'log',gpu=True)
    run=next(c for c in calls if c[0]=='run')
    for flag,val in [('memory','6g'),('cpus','4.5'),('pids-limit','1024')]: assert run[run.index('--'+flag)+1]==val


def test_gpu_probe_failure_preserves_cpu_deployment(tmp_path,monkeypatch):
    f,calls=gpu_factory(tmp_path,monkeypatch,fail_gpu=True)
    z=archive(tmp_path/'a.zip'); log=tmp_path/'log'
    first=f.deploy('audio',z,8000,log)
    with pytest.raises(subprocess.CalledProcessError): f.deploy('audio',z,8000,log,gpu=True)
    assert f.lookup('audio')==first['active']
    assert any(c[0]=='rm' for c in calls)


def test_rollback_retains_gpu_config_and_reprobes(tmp_path,monkeypatch):
    f,calls=gpu_factory(tmp_path,monkeypatch)
    z=archive(tmp_path/'a.zip'); log=tmp_path/'log'
    first=f.deploy('audio',z,8000,log,gpu=True)
    f.deploy('audio',z,8000,log)
    calls.clear()
    rolled=f.rollback('audio')
    assert rolled['active']['gpu'] is True and rolled['active']['revision']==first['active']['revision']
    assert any(c[0]=='exec' for c in calls)
    calls.clear()
    f.stop('audio'); f.start('audio')
    assert any(c[0]=='exec' for c in calls)


def test_policy_change_does_not_start_old_gpu_device(tmp_path,monkeypatch):
    f,calls=gpu_factory(tmp_path,monkeypatch)
    f.deploy('audio',archive(tmp_path/'a.zip'),8000,tmp_path/'log',gpu=True)
    f.stop('audio'); calls.clear(); f.gpu_policy=policy_from({'enabled':True,'device':'nvidia.com/gpu=1'})
    with pytest.raises(RuntimeError,match='GPU policy changed'): f.start('audio')
    assert not any(c[0] in ('start','run') for c in calls)


def test_real_probe_checks_rootless_and_cuda_roundtrip(monkeypatch):
    calls=[]
    def run(args):
        calls.append(args)
        if args[0]=='info': return SimpleNamespace(stdout='true\n')
        return SimpleNamespace(stdout=json.dumps({'nvidia_smi':'NVIDIA RTX, 8192\n','cuda_devices':1,'cuda_memory_roundtrip':True}))
    monkeypatch.setattr(setup,'rootless',run)
    assert setup.probe(policy_from({'enabled':True}))[0]['memory_mib']==8192
    assert '--network=none' in calls[1] and '--privileged' not in calls[1]
    assert '10001:10001' in calls[1] and 'nvidia.com/gpu=all' in calls[1]
    assert 'cuMemcpyDtoH_v2' in calls[1][-1]


def test_nonrootless_probe_refused(monkeypatch):
    monkeypatch.setattr(setup,'rootless',lambda args:SimpleNamespace(stdout='false\n'))
    with pytest.raises(RuntimeError,match='non-rootless'): setup.probe(policy_from({'enabled':True}))


def test_no_active_maintenance_jobs(tmp_path):
    jobs=tmp_path/'jobs';jobs.mkdir()
    (jobs/'a.json').write_text('{"status":"succeeded"}')
    assert not setup.active_jobs(tmp_path)
    (jobs/'b.json').write_text('{"status":"queued"}')
    assert setup.active_jobs(tmp_path)==['b']
    (jobs/'c.json').symlink_to('/etc/passwd')
    with pytest.raises(RuntimeError,match='symlink'): setup.active_jobs(tmp_path)


def mock_install(tmp_path,monkeypatch):
    source=tmp_path/'source'; control=tmp_path/'control'; backup=tmp_path/'backup'; state=tmp_path/'state'
    for root in (source,control):
        for rel in (*setup.FILES,str(setup.POLICY)):
            path=root/rel;path.parent.mkdir(parents=True,exist_ok=True)
            template = ROOT / rel
            if Path(rel) == setup.POLICY:
                template = template.with_suffix('.example.json')
            path.write_bytes(template.read_bytes() if root==source else b'old\n')
    monkeypatch.setattr(setup,'ROOT',source); monkeypatch.setattr(setup,'CONTROL',control);monkeypatch.setattr(setup,'BACKUPS',backup)
    # Unit tests run without host privileges; preserve actual test uid/gid.
    atomic=setup.atomic_write
    monkeypatch.setattr(setup,'atomic_write',lambda path,data,**kw:atomic(path,data,mode=kw.get('mode',0o644),uid=os.getuid(),gid=os.getgid()))
    calls=[]; monkeypatch.setattr(setup,'run',lambda args,**kw:calls.append(args));monkeypatch.setattr(setup.subprocess,'run',lambda args,**kw:calls.append(args))
    return source,control,backup,state,calls


def test_activation_sync_and_idempotence(tmp_path,monkeypatch):
    source,control,backup,state,calls=mock_install(tmp_path,monkeypatch)
    monkeypatch.setattr(setup,'wait_health',lambda *args:None)
    monkeypatch.setattr(setup,'health',lambda *args:True)
    cfg={'MAINT_PORT':'18775','FACTORY_STATE':str(state)}
    policy=policy_from({'enabled':True})
    setup.activate(policy,cfg)
    assert json.loads((source/setup.POLICY).read_text())==policy
    assert (source/setup.POLICY).read_bytes()==(control/setup.POLICY).read_bytes()
    for rel in setup.FILES: assert (source/rel).read_bytes()==(control/rel).read_bytes()
    assert calls==[['systemctl','stop',setup.UNIT],['systemctl','start',setup.UNIT]]
    calls.clear(); setup.activate(policy,cfg); assert not calls


def test_activation_failure_restores_previous_sources(tmp_path,monkeypatch):
    source,control,backup,state,calls=mock_install(tmp_path,monkeypatch)
    old=(source/setup.POLICY).read_bytes()
    def wait(port,enabled=None):
        if enabled is True: raise RuntimeError('failed')
    monkeypatch.setattr(setup,'wait_health',wait)
    with pytest.raises(RuntimeError,match='previous Factory source and policy restored'):
        setup.activate(policy_from({'enabled':True}),{'MAINT_PORT':'18775','FACTORY_STATE':str(state)})
    assert (source/setup.POLICY).read_bytes()==old
    for rel in (*setup.FILES,str(setup.POLICY)): assert (control/rel).read_bytes()==b'old\n'


def test_activation_without_local_policy_only_updates_installed_policy(tmp_path, monkeypatch):
    source, control, _, state, calls = mock_install(tmp_path, monkeypatch)
    (source / setup.POLICY).unlink()
    monkeypatch.setattr(setup, 'wait_health', lambda *args: None)
    monkeypatch.setattr(setup, 'health', lambda *args: True)
    policy = policy_from({'enabled': True})
    cfg = {'MAINT_PORT': '18775', 'FACTORY_STATE': str(state)}
    setup.activate(policy, cfg)
    assert not (source / setup.POLICY).exists()
    assert json.loads((control / setup.POLICY).read_text()) == policy
    assert setup.operator_config(setup.POLICY) == control / setup.POLICY
    calls.clear()
    setup.activate(policy, cfg)
    assert not calls


def test_maintenance_tool_schema_contains_optional_gpu():
    # Static regression test; real deployed schema is checked after activation.
    import ast
    tree=ast.parse((ROOT/'maintenance/server.py').read_text())
    func=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='deploy_mcp')
    assert func.args.args[-1].arg=='gpu' and func.args.defaults[-1].value is False
    assert any(isinstance(n,ast.keyword) and n.arg=='gpu' for n in ast.walk(func))
