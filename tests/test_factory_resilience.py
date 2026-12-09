"""Fault-injection regression tests for lifecycle operations. Podman state is modeled;
real volume, network, GPU and SDK checks remain operator tests on Genesis."""
import json
from pathlib import Path
import subprocess
import pytest
from maintenance import factory
from maintenance.factory import Factory,VOLUME_OWNER,FACTORY_LABEL
from test_maintenance import mocked_factory,archive

@pytest.fixture
def rig(tmp_path,monkeypatch):
    f,calls=mocked_factory(tmp_path,monkeypatch)
    return f,f.fake_podman,archive(tmp_path/'a.zip'),tmp_path/'build.log'

def deploy(rig,stateful=True,name='audio'):
    f,_,z,log=rig
    return f.deploy(name,z,8000,log,persistent_data=stateful)

def legacy(name='audio',**overrides):
    return {'Name':'usm-data-'+name,'Driver':'local','Scope':'local','Options':{},'Labels':{},'data':{'sentinel':'preserve me'},**overrides}

def test_first_attempt_reuses_volume_left_by_failed_attempt(rig):
    f,p,z,log=rig;p.volumes['usm-data-audio']=legacy()
    r=deploy(rig)
    assert r['published'] and r['active']['persistent_data']
    assert p.volumes['usm-data-audio']['data']=={'sentinel':'preserve me'}
    assert not any(c[:2]==['volume','create'] for c in p.calls)
    assert 'Reusing persistent volume usm-data-audio' in log.read_text()


def test_retry_after_run_failure_reuses_same_volume(rig):
    f,p,z,log=rig;p.fail(['run'],126)
    with pytest.raises(subprocess.CalledProcessError): deploy(rig)
    assert f.registry()=={} and not f.tx_path('audio').exists()
    vol=p.volumes['usm-data-audio'];vol['data']['sentinel']='preserve me'
    p.calls.clear();deploy(rig)
    assert p.volumes['usm-data-audio'] is vol
    assert not any(c[:2]==['volume','create'] for c in p.calls)
    assert not any(c[:2]==['volume','rm'] for c in p.calls)


def test_create_uses_ignore_and_labels(rig):
    f,p,z,log=rig;deploy(rig)
    create=next(c for c in p.calls if c[:2]==['volume','create'])
    assert '--ignore' in create and '--driver' in create
    assert p.volumes['usm-data-audio']['Labels']=={FACTORY_LABEL:'true',VOLUME_OWNER:'audio'}
    assert p.calls.index(create)<next(i for i,c in enumerate(p.calls) if c[0]=='build')


@pytest.mark.parametrize('bad',[{'Driver':'remote'},{'Scope':'global'},{'Options':{'device':'/some/path','o':'bind'}},{'Labels':{VOLUME_OWNER:'other'}},{'Labels':{FACTORY_LABEL:'false'}},{'Labels':{'foreign':'yes'}},{'Anonymous':True},{'Name':'not-the-expected-name'}])
def test_volume_collision_rejected_before_build(rig,bad):
    f,p,z,log=rig;p.volumes['usm-data-audio']=legacy(**bad)
    with pytest.raises(RuntimeError,match='Unsafe or unexpected persistent volume'):deploy(rig)
    assert not any(c[0] in ('build','run','rm','rmi') for c in p.calls)
    assert p.volumes['usm-data-audio']['data']['sentinel']=='preserve me'


def test_storage_error_is_not_treated_as_missing_volume(rig):
    f,p,z,log=rig;p.fail(['volume','exists'],125)
    with pytest.raises(RuntimeError,match='Cannot inspect Podman volume'):deploy(rig)
    assert not any(c[:2]==['volume','create'] or c[0]=='build' for c in p.calls)


def test_volume_create_failure_before_build(rig):
    f,p,z,log=rig;p.fail(['volume','create'],125)
    with pytest.raises(subprocess.CalledProcessError):deploy(rig)
    assert not any(c[0]=='build' for c in p.calls)


def test_lost_stateful_volume_is_not_recreated(rig):
    f,p,z,log=rig;old=deploy(rig);p.volumes.pop('usm-data-audio');p.calls.clear()
    with pytest.raises(RuntimeError,match='restore data first'):deploy(rig)
    assert not any(c[:2]==['volume','create'] or c[0]=='build' for c in p.calls)
    assert f.lookup('audio')==old['active']
    f.stop('audio')
    with pytest.raises(RuntimeError,match='restore data first'):f.start('audio')
    assert not f.registry()['audio']['published'] and not p.volumes


def test_persistent_flag_omitted_does_not_detach_data(rig):
    f,p,z,log=rig;old=deploy(rig);p.calls.clear()
    with pytest.raises(ValueError,match='persistent_data=true'):deploy(rig,False)
    assert f.lookup('audio')==old['active'] and not any(c[0]=='build' for c in p.calls)


def test_stateful_user_change_refused_before_stop(rig):
    f,p,z,log=rig;old=deploy(rig);p.default_user='10002';p.calls.clear()
    with pytest.raises(RuntimeError,match='image USER changed'):deploy(rig)
    assert f.lookup('audio')==old['active'] and p.containers[old['active']['container']]['running']
    assert not any(c[0]=='stop' for c in p.calls)


def test_foreign_volume_writer_is_not_stopped(rig):
    f,p,z,log=rig;p.volumes['usm-data-audio']=legacy();p.containers['other-service']={'running':True,'image':'external','port':49999,'volume':'usm-data-audio'}
    with pytest.raises(RuntimeError,match='another container: other-service'):deploy(rig)
    assert p.containers['other-service']['running']
    assert not any(c[0] in ('build','run','stop','rm') for c in p.calls)


def test_reserved_external_name_rejected_before_any_podman_call(rig):
    f,p,z,log=rig;f.reserved_names=lambda:{'audio'}
    with pytest.raises(ValueError,match='reserved'):deploy(rig)
    assert not p.calls


def test_oauth_failure_precedes_build_and_does_not_remove_volume(rig):
    f,p,z,log=rig
    def fail(*a):raise RuntimeError('OAuth collision')
    f.oidc.provision=fail
    with pytest.raises(RuntimeError,match='OAuth collision'):deploy(rig)
    assert not any(c[0]=='build' for c in p.calls) and 'usm-data-audio' in p.volumes


@pytest.mark.parametrize('failure',[['build'],['run'],['port'],['image','inspect']])
def test_failed_stateful_update_restores_last_good_revision(rig,failure):
    f,p,z,log=rig;old=deploy(rig);p.volumes['usm-data-audio']['data']['sentinel']='survives'
    p.fail(failure,125)
    with pytest.raises(subprocess.CalledProcessError):deploy(rig)
    assert f.lookup('audio')['revision']==old['active']['revision']
    assert p.containers[old['active']['container']]['running']
    assert len(p.containers)==1 and len(p.images)==1
    assert p.volumes['usm-data-audio']['data']['sentinel']=='survives'
    assert not f.tx_path('audio').exists()


def test_candidate_log_retained_on_probe_failure(rig,monkeypatch):
    f,p,z,log=rig
    monkeypatch.setattr(factory,'probe',lambda *a:(_ for _ in ()).throw(RuntimeError('probe error')))
    with pytest.raises(RuntimeError,match='probe error'):deploy(rig)
    assert 'Candidate container logs before cleanup:' in log.read_text() and 'fixture application log' in log.read_text()
    assert not p.containers and not p.images and p.volumes


def test_stop_failure_does_not_start_second_volume_writer(rig):
    f,p,z,log=rig;old=deploy(rig);p.calls.clear();p.fail(['stop',old['active']['container']],125)
    with pytest.raises(RuntimeError,match='still running after stop'):deploy(rig)
    assert not any(c[0]=='run' for c in p.calls)
    assert f.lookup('audio')['revision']==old['active']['revision']
    assert p.containers[old['active']['container']]['running']


def test_stop_error_after_actual_stop_is_safe(rig):
    f,p,z,log=rig;old=deploy(rig);p.fail(['stop',old['active']['container']],125,after=True)
    new=deploy(rig);assert new['active']['revision']!=old['active']['revision']
    assert not p.containers[old['active']['container']]['running']


def test_cleanup_failure_keeps_journal_and_reconcile_recovers(rig,monkeypatch):
    f,p,z,log=rig;old=deploy(rig);good=factory.probe
    def fail_candidate(port,host):
        if port!=old['active']['local_port']:raise RuntimeError('bad candidate')
        return good(port,host)
    monkeypatch.setattr(factory,'probe',fail_candidate)
    p.fail(['rm','-f'],125)
    with pytest.raises(RuntimeError,match='recovery pending'):deploy(rig)
    assert f.tx_path('audio').exists() and not f.registry()['audio']['published']
    f.reconcile()
    assert f.lookup('audio')['revision']==old['active']['revision']
    assert not f.tx_path('audio').exists() and len(p.containers)==1
    assert p.containers[old['active']['container']]['running']


def test_recovery_after_restart_before_registry_commit(rig):
    f,p,z,log=rig;old=deploy(rig);entry=f.registry()['audio'];rev='interrupted';candidate={'revision':rev,'container':'usm-audio-'+rev,'image':'localhost/usm-audio-'+rev+':release','network':None}
    f.tx_write('audio',{'kind':'deploy','old':entry,'candidate':candidate})
    f.save({'audio':{**entry,'published':False}});p.containers[entry['active']['container']]['running']=False
    p.images[candidate['image']]='10001';p.containers[candidate['container']]={'running':True,'image':candidate['image'],'port':49999,'volume':'usm-data-audio'}
    # New Factory object simulates process restart; no in-memory state needed.
    new=Factory(f.state,f.zone,f.oidc);new.podman=p;new.reconcile()
    assert new.lookup('audio')['revision']==old['active']['revision']
    assert candidate['container'] not in p.containers and candidate['image'] not in p.images
    assert not new.tx_path('audio').exists()


def test_postcommit_cleanup_failure_is_warning_not_failed_deployment(rig):
    f,p,z,log=rig;first=deploy(rig);second=deploy(rig)
    p.fail(['rm','-f',first['active']['container']],125)
    third=deploy(rig)
    assert third['published'] and third['warnings'] and f.tx_path('audio').exists()
    assert f.lookup('audio')['revision']==third['active']['revision']
    assert third['previous']['revision']==second['active']['revision']
    f.reconcile();assert not f.tx_path('audio').exists()
    assert first['active']['container'] not in p.containers
    assert third['active']['container'] in p.containers


def test_atomic_save_failure_before_commit_restores_old(rig,monkeypatch):
    f,p,z,log=rig;old=deploy(rig);real=f.save;failed=False
    def save(data):
        nonlocal failed
        a=data['audio']['active']
        if a['revision']!=old['active']['revision'] and not failed:
            failed=True;raise OSError('disk write failed')
        return real(data)
    monkeypatch.setattr(f,'save',save)
    with pytest.raises(OSError,match='disk write failed'):deploy(rig)
    assert f.lookup('audio')['revision']==old['active']['revision'] and not f.tx_path('audio').exists()


def test_save_committed_then_io_error_preserves_candidate(rig,monkeypatch):
    f,p,z,log=rig;old=deploy(rig);real=f.save;failed=False
    def save(data):
        nonlocal failed
        result=real(data)
        if data['audio']['active']['revision']!=old['active']['revision'] and not failed:
            failed=True;raise OSError('late fsync error')
        return result
    monkeypatch.setattr(f,'save',save)
    new=deploy(rig);assert new['published'] and new['active']['revision']!=old['active']['revision']
    assert p.containers[new['active']['container']]['running']
    assert not f.tx_path('audio').exists()


def test_stop_start_reconcile_intentionally_stopped(rig):
    f,p,z,log=rig;a=deploy(rig)['active'];p.fail(['stop',a['container']],125)
    with pytest.raises(RuntimeError,match='still running'):f.stop('audio')
    assert f.lookup('audio') is None
    f.reconcile();assert not p.containers[a['container']]['running']
    p.fail(['start',a['container']],125)
    with pytest.raises(subprocess.CalledProcessError):f.start('audio')
    assert f.lookup('audio') is None and f.registry()['audio']['desired_running']
    f.reconcile();assert f.lookup('audio')['revision']==a['revision']


def test_rollback_failure_restores_current_stateful_revision(rig,monkeypatch):
    f,p,z,log=rig;first=deploy(rig);second=deploy(rig);good=factory.probe
    def bad(port,host):
        if port==first['active']['local_port']:raise RuntimeError('previous not ready')
        return good(port,host)
    monkeypatch.setattr(factory,'probe',bad)
    with pytest.raises(RuntimeError,match='previous not ready'):f.rollback('audio')
    assert f.lookup('audio')['revision']==second['active']['revision']
    assert p.containers[second['active']['container']]['running'] and not p.containers[first['active']['container']]['running']
    assert not f.tx_path('audio').exists()


def test_public_check_failure_does_not_destroy_committed_deployment(rig,monkeypatch):
    f,p,z,log=rig;monkeypatch.setattr(f,'public_check',lambda n:(_ for _ in ()).throw(RuntimeError('TLS failure')))
    r=deploy(rig);assert r['published'] and not r['public_check']['verified']
    assert p.containers[r['active']['container']]['running']


def test_create_race_uses_existing_volume_without_replacing_data(rig,monkeypatch):
    f,p,z,log=rig;original=f.podman
    def run(args,*a,**kw):
        if args[:2]==['volume','create']:
            p.volumes.setdefault('usm-data-audio',legacy())
        return original(args,*a,**kw)
    monkeypatch.setattr(f,'podman',run)
    deploy(rig)
    assert p.volumes['usm-data-audio']['data']['sentinel']=='preserve me'


def test_run_error_after_container_created_removes_only_candidate(rig):
    f,p,z,log=rig;old=deploy(rig);p.fail(['run'],126,after=True)
    with pytest.raises(subprocess.CalledProcessError):deploy(rig)
    assert set(p.containers)=={old['active']['container']}
    assert f.lookup('audio')['revision']==old['active']['revision']


def test_shared_image_id_untags_only_retired_revision(rig):
    f,p,z,log=rig;first=deploy(rig);second=deploy(rig)
    a,b=first['active']['image'],second['active']['image']
    p.shared_tags[a]=[a,b];p.shared_tags[b]=[a,b]
    third=deploy(rig)
    assert ['untag',a,a] in p.calls and b in p.images and a not in p.images
    assert third['previous']['image']==b
    assert not any(c[0]=='rmi' and '-f' in c for c in p.calls)


def test_unreadable_runtime_file_fails_before_build(rig):
    f,p,z,log=rig;(f.runtime_env/'audio.env').symlink_to('/etc/passwd')
    with pytest.raises(RuntimeError,match='Unsafe runtime environment file'):deploy(rig)
    assert not any(c[0]=='build' for c in p.calls)


def test_recovery_of_interrupted_rollback(rig):
    f,p,z,log=rig;first=deploy(rig);second=deploy(rig);entry=f.registry()['audio']
    f.tx_write('audio',{'kind':'rollback','old':entry,'candidate':entry['previous']})
    f.save({'audio':{**entry,'published':False}})
    p.containers[second['active']['container']]['running']=False
    p.containers[first['active']['container']]['running']=True
    f.reconcile()
    assert f.lookup('audio')['revision']==second['active']['revision']
    assert not p.containers[first['active']['container']]['running'] and not f.tx_path('audio').exists()


def test_revision_collision_does_not_remove_existing_container(rig,monkeypatch):
    f,p,z,log=rig;first=deploy(rig);rev=first['active']['revision'];p.calls.clear()
    monkeypatch.setattr(factory.secrets,'token_hex',lambda n:rev)
    with pytest.raises(RuntimeError,match='revision already exists'):deploy(rig)
    assert not any(c[0] in ('rm','rmi','build','run') for c in p.calls)
    assert f.lookup('audio')==first['active']
