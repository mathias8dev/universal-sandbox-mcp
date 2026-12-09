"""Regression tests for the real delegated service, quota parity and legacy migration."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import subprocess
import httpx
import pytest
from maintenance import cgroups, factory
from maintenance.cgroups import delegation_path,resource_limits,verify_limits,UNIT,SUPERVISOR,PAYLOADS
from maintenance.factory import Factory
from maintenance.gpu import policy_from
from test_maintenance import mocked_factory,archive

ROOT=Path(__file__).resolve().parents[1]
TEST_UNIT='usm-factory-fixture-0123456789abcdef.service'
PARENT='/system.slice/'+UNIT+'/'+PAYLOADS

@pytest.mark.parametrize('unit',[UNIT,TEST_UNIT])
@pytest.mark.parametrize('suffix',['','/'+SUPERVISOR])
def test_own_delegated_subtree(unit,suffix):
    p=delegation_path('0::/system.slice/'+unit+suffix+'\n',unit)
    assert str(p)=='/system.slice/'+unit

@pytest.mark.parametrize('path',[
    '0::/user.slice/user-1000.slice/user@1000.service/app.slice/session.scope\n',
    '1:memory:/system.slice/'+UNIT+'\n',
    '0::/system.slice/'+UNIT+'/unrelated\n',
    '0::/system.slice/../'+UNIT+'\n',
    '0::/system.slice/'+UNIT+'/'+UNIT+'\n',
    '0::/\n','0::/system.slice/'+UNIT+'\n0::/system.slice/'+UNIT+'\n',
])
def test_refuses_wrong_or_legacy_hierarchy(path):
    with pytest.raises(RuntimeError):delegation_path(path,UNIT)

@pytest.mark.parametrize('unit',['ssh.service','foo.service','../'+UNIT,'usm-factory-fixture-1.service'])
def test_refuses_unrelated_unit(unit):
    with pytest.raises(ValueError):delegation_path('0::/system.slice/'+unit+'\n',unit)


def test_default_limits_and_no_gpu_caps():
    policy=policy_from({'enabled':True})
    args,expected=resource_limits({},policy,False)
    assert args==['--memory','0','--cpus','0','--pids-limit','-1']
    assert expected=={'memory.max':'max','cpu.max':'max','pids.max':'max'}
    args,expected=resource_limits({},policy,True)
    assert args==['--memory','0','--cpus','0','--pids-limit','-1'] and expected=={'memory.max':'max','cpu.max':'max','pids.max':'max'}


def test_configured_limits():
    args,expected=resource_limits({'FACTORY_MEMORY':'1536m','FACTORY_CPUS':'1.5','FACTORY_PIDS':'1024'},policy_from({}),False)
    assert args==['--memory','1536m','--cpus','1.5','--pids-limit','1024']
    assert expected=={'memory.max':str(1536*1024**2),'cpu.max':'1.5','pids.max':'1024'}
    assert resource_limits({},policy_from({'enabled':True,'memory':'6g','cpus':'4.5','pids':'768'}),True)[1]=={'memory.max':str(6*1024**3),'cpu.max':'4.5','pids.max':'768'}

@pytest.mark.parametrize('key,value',[('FACTORY_MEMORY','-1'),('FACTORY_MEMORY','--privileged'),('FACTORY_CPUS','nan'),('FACTORY_CPUS','0.0'),('FACTORY_PIDS','-1'),('FACTORY_PIDS','1e3'),('FACTORY_PIDS',100)])
def test_invalid_policy_rejected_before_launch(key,value):
    with pytest.raises(ValueError):resource_limits({key:value},policy_from({}),False)


def test_kernel_limits_are_read_and_checked():
    expected=resource_limits({'FACTORY_MEMORY':'2g','FACTORY_CPUS':'2','FACTORY_PIDS':'512'},policy_from({}),False)[1]
    actual={'cpu.max':'200000 100000','memory.max':'2147483648','pids.max':'512'}
    assert verify_limits(expected,actual)==actual
    assert verify_limits({'cpu.max':'1.33333'},{**actual,'cpu.max':'133333 100000'})
    assert verify_limits({'pids.max':'max'},{**actual,'pids.max':'max'})

@pytest.mark.parametrize('change',[{'cpu.max':'max 100000'},{'cpu.max':'100000 100000'},{'cpu.max':'invalid'},{'memory.max':'max'},{'memory.max':'2147483647'},{'pids.max':'max'},{'pids.max':'513'},{'pids.max':512}])
def test_silent_quota_loss_fails(change):
    expected=resource_limits({'FACTORY_MEMORY':'2g','FACTORY_CPUS':'2','FACTORY_PIDS':'512'},policy_from({}),False)[1]
    with pytest.raises(RuntimeError):verify_limits(expected,{'cpu.max':'200000 100000','memory.max':'2147483648','pids.max':'512',**change})


def test_kernel_controller_enable_refuses_other_processes(tmp_path):
    (tmp_path/'cgroup.controllers').write_text('cpu memory pids')
    (tmp_path/'cgroup.subtree_control').write_text('')
    (tmp_path/'cgroup.procs').write_text('123\n')
    with pytest.raises(RuntimeError,match='other processes'):cgroups._enable(tmp_path)
    assert (tmp_path/'cgroup.subtree_control').read_text()==''


def test_missing_controller_fails(tmp_path):
    (tmp_path/'cgroup.controllers').write_text('memory pids')
    with pytest.raises(RuntimeError,match='cpu'):cgroups._enable(tmp_path)


def test_already_enabled_is_idempotent(tmp_path):
    (tmp_path/'cgroup.controllers').write_text('cpu memory pids io')
    (tmp_path/'cgroup.subtree_control').write_text('cpu memory pids io')
    cgroups._enable(tmp_path); cgroups._enable(tmp_path)
    assert (tmp_path/'cgroup.subtree_control').read_text()=='cpu memory pids io'


def test_legacy_pause_with_unknown_process_refused(tmp_path,monkeypatch):
    base=tmp_path/'base';base.mkdir();leaf=base/'leaf';leaf.mkdir()
    runtime=tmp_path/'run';pidfile=runtime/'libpod/tmp/pause.pid';pidfile.parent.mkdir(parents=True);pidfile.write_text('123')
    (base/'cgroup.procs').write_text('123\n456\n')
    monkeypatch.setenv('XDG_RUNTIME_DIR',str(runtime))
    with pytest.raises(RuntimeError,match='unrecognized'):cgroups._adopt_legacy_pause(base,leaf,Path('/system.slice/'+UNIT))
    assert not (leaf/'cgroup.procs').exists()


def test_actual_podman_prepares_once_before_subprocess(tmp_path,monkeypatch):
    f=Factory(tmp_path/'state','example.test',None);calls=[]
    def prepare():calls.append('prepare');return PARENT
    f.cgroup_delegate=prepare
    def run(*a,**kw):calls.append(a[0]);return SimpleNamespace(stdout='ok',returncode=0)
    monkeypatch.setattr(factory.subprocess,'run',run)
    f.podman(['info']);f.podman(['ps']);f.runtime_args()
    assert calls==['prepare',['podman','--cgroup-manager=cgroupfs','info'],['podman','--cgroup-manager=cgroupfs','ps']]


def test_no_build_when_delegation_fails(tmp_path,monkeypatch):
    f,calls=mocked_factory(tmp_path,monkeypatch)
    def fail():raise RuntimeError('No cgroup delegation')
    f.cgroup_delegate=fail
    # The mocked factory preflight bypasses real Podman. Restore a preflight
    # checking the actual runtime flags instead of pretending it succeeded.
    f.probe_network=lambda *a,**k:f.runtime_args()
    with pytest.raises(RuntimeError,match='No cgroup'):f.deploy('audio',archive(tmp_path/'a.zip'),8000,tmp_path/'log')
    assert not any(c[0] in ('build','run') for c in calls)


def test_deploy_uses_same_runtime_arguments(tmp_path,monkeypatch):
    f,calls=mocked_factory(tmp_path,monkeypatch);f.cgroup_delegate=lambda:PARENT
    seen=[]
    f.probe_network=lambda *a,**k:seen.extend(f.runtime_args(k['gpu'])[0])
    r=f.deploy('audio',archive(tmp_path/'a.zip'),8000,tmp_path/'log')
    run=next(c for c in calls if c[0]=='run')
    assert run[run.index('--cgroups=no-conmon'):run.index('--cgroups=no-conmon')+len(seen)]==seen
    assert '--cgroups=disabled' not in run
    assert r['active']['cgroup_parent']==PARENT
    assert '--memory' in run and '--cpus' in run and '--pids-limit' in run


def test_network_probe_rejects_bad_real_limits(tmp_path,monkeypatch):
    f=Factory(tmp_path/'state','example.test',None);f.cgroup_delegate=lambda:PARENT
    calls=[];receipt={}
    def podman(args,log=None,check=True):
        calls.append(args)
        if args[0]=='info':out='true\n'
        elif args[0]=='run':receipt['nonce']=args[-1];out='container-id\n'
        elif args[0]=='port':out='127.0.0.1:49123\n'
        elif args[0]=='exec':out=json.dumps({'cpu.max':'max 100000','memory.max':'max','pids.max':'512'})
        else:out=''
        return SimpleNamespace(stdout=out,stderr='',returncode=0)
    monkeypatch.setattr(f,'podman',podman)
    real_client=httpx.Client
    monkeypatch.setattr(factory.httpx,'Client',lambda **kw:real_client(transport=httpx.MockTransport(lambda req:httpx.Response(200,text=receipt['nonce'])),**kw))
    with pytest.raises(RuntimeError,match='limit mismatch'):f.probe_network('slirp4netns:allow_host_loopback=false')
    run=next(c for c in calls if c[0]=='run')
    assert '--cgroup-parent='+PARENT in run and '--memory' in run
    assert calls[-1]==['rm','-f',run[run.index('--name')+1]]


def load_fixture():
    spec=importlib.util.spec_from_file_location('delegated_fixture',ROOT/'scripts/verify-factory-lifecycle.py')
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def test_fixture_runs_system_service_not_caller_session():
    m=load_fixture();args=m.systemd_command(TEST_UNIT,'/run/test/verify.py',True,True)
    assert args[:5]==['systemd-run','--system','--wait','--pipe','--collect']
    assert '--property=Delegate=yes' in args and '--property=User=sandbox-deploy' in args
    assert '--property=KillMode=control-group' in args and '--property=Group=sandbox-deploy' in args
    assert 'runuser' not in args and '--scope' not in args
    assert '--setenv=XDG_RUNTIME_DIR=/run/universal-sandbox-factory' in args
    assert args[-4:]==['--worker-unit',TEST_UNIT,'--network-only','--egress']
    with pytest.raises(ValueError):m.systemd_command('ssh.service','/tmp/x')


def test_fixture_copies_only_nonsensitive_settings(tmp_path):
    m=load_fixture();p=tmp_path/'factory.env';p.write_text('FACTORY_PROVISIONER_SECRET=secret\nFACTORY_CPUS=3\nFACTORY_MEMORY=4g\nMAINT_OWNER_PASSWORD=secret\nFACTORY_PIDS=768\n')
    assert m.settings_from(p)=={'FACTORY_CPUS':'3','FACTORY_MEMORY':'4g','FACTORY_PIDS':'768'}
    assert not any('env' in name or 'realm' in name or 'credentials' in name for name in m.STAGED_FILES)


def test_activation_requires_live_cgroup_readiness(monkeypatch):
    import io
    spec=importlib.util.spec_from_file_location('setup_cgroup_registry',ROOT/'scripts/setup-factory-registry.py')
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
    base={'ok':True,'service':'maintenance-factory','registry_version':1,'factory_lifecycle_version':2,'factory_sources_version':1,'factory_cgroup_version':1}
    monkeypatch.setattr(mod.time,'sleep',lambda n:None)
    monkeypatch.setattr(mod,'current_health',lambda p:{**base,'factory_cgroup_ready':False})
    with pytest.raises(RuntimeError,match='cgroup readiness'):mod.wait_health(18775,1)
    monkeypatch.setattr(mod,'current_health',lambda p:{**base,'factory_cgroup_ready':True})
    mod.wait_health(18775,1)
    # GPU activation cannot silently bypass the same readiness gate.
    monkeypatch.setattr(mod.helpers.urllib.request,'urlopen',lambda *a,**k:io.StringIO(json.dumps({**base,'shared_gpu_enabled':True,'factory_cgroup_ready':False})))
    assert mod.helpers.health(18775,True) is False
    monkeypatch.setattr(mod.helpers.urllib.request,'urlopen',lambda *a,**k:io.StringIO(json.dumps({**base,'shared_gpu_enabled':True,'factory_cgroup_ready':True})))
    assert mod.helpers.health(18775,True) is True
