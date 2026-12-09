"""No silent Podman defaults; explicit profiles and cautious migration."""
import importlib.util
from pathlib import Path
import pytest
from maintenance.resources import LEGACY,UNLIMITED,migrate_legacy,resource_settings
from maintenance.cgroups import resource_limits,verify_limits
from maintenance.gpu import policy_from


def env(profile):return "# preserve comment\nSECRET=dummy-value\n"+"".join(f"{k}={v}\n" for k,v in profile.items())

def test_exact_legacy_migration():
    m,f,settings,_=migrate_legacy(env(LEGACY),env(LEGACY),enabled=True)
    assert m==f==env(UNLIMITED) and settings==UNLIMITED
    assert migrate_legacy(m,f,enabled=True)[:3]==(m,f,settings)

@pytest.mark.parametrize('profile',[{}, {'FACTORY_CPUS':'4'}, {**LEGACY,'FACTORY_MEMORY':'6g'},UNLIMITED])
def test_explicit_and_partial_profiles_preserved(profile):
    text=env(profile)
    assert migrate_legacy(env(LEGACY),text,enabled=True)[:3]==(env(LEGACY),text,profile)
    assert migrate_legacy(text,env(LEGACY),enabled=True)[:3]==(text,env(LEGACY),LEGACY)

def test_migration_requires_explicit_request():
    text=env(LEGACY);assert migrate_legacy(text,text,enabled=False)[:3]==(text,text,LEGACY)

def test_duplicate_settings_refused():
    with pytest.raises(ValueError):resource_settings(env(LEGACY)+'FACTORY_CPUS=0\n')

def test_preserve_line_endings_and_private_content():
    raw=env(LEGACY).replace('\n','\r\n').rstrip('\r\n')
    m,f,_,_=migrate_legacy(raw,raw,enabled=True)
    assert m==f==env(UNLIMITED).replace('\n','\r\n').rstrip('\r\n')

@pytest.mark.parametrize('gpu',[True,False])
def test_no_limits_explicitly_checked(gpu):
    flags,expected=resource_limits({},policy_from({}),gpu)
    assert flags==['--memory','0','--cpus','0','--pids-limit','-1']
    assert expected=={'cpu.max':'max','memory.max':'max','pids.max':'max'}
    assert verify_limits(expected,{'cpu.max':'max 100000','memory.max':'max','pids.max':'max'})
    for key,value in [('cpu.max','200000 100000'),('memory.max','2147483648'),('pids.max','512')]:
        with pytest.raises(RuntimeError,match='limit mismatch'):
            verify_limits(expected,{'cpu.max':'max 100000','memory.max':'max','pids.max':'max',key:value})


def test_explicit_mixed_profile():
    flags,expected=resource_limits({'FACTORY_CPUS':'2.5','FACTORY_MEMORY':'0','FACTORY_PIDS':'300'},policy_from({}),False)
    assert flags==['--memory','0','--cpus','2.5','--pids-limit','300']
    assert verify_limits(expected,{'cpu.max':'250000 100000','memory.max':'max','pids.max':'300'})


def test_activated_health_has_exact_candidate_policy(monkeypatch):
    root=Path(__file__).resolve().parents[1]
    spec=importlib.util.spec_from_file_location('setup_resources',root/'scripts/setup-factory-registry.py')
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
    monkeypatch.setattr(mod.time,'sleep',lambda n:None)
    health={'ok':True,'service':'maintenance-factory','registry_version':1,'factory_lifecycle_version':2,'factory_sources_version':1,'factory_cgroup_version':1,'factory_cgroup_ready':True,'factory_resources_version':1,'cpu_resource_policy':{'cpu.max':'2','memory.max':'2147483648','pids.max':'512'}}
    expected=resource_limits({},policy_from({}),False)[1]
    monkeypatch.setattr(mod,'current_health',lambda p:health)
    with pytest.raises(RuntimeError):mod.wait_health(18775,1,expected)
    health['cpu_resource_policy']=expected
    mod.wait_health(18775,1,expected)
