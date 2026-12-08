import json, stat, time, zipfile, subprocess
from pathlib import Path
from types import SimpleNamespace
import pytest, yaml
from maintenance.factory import Factory, safe_extract, slug, Keycloak
from maintenance.setup import generate
from maintenance.admin import Admin, valid_name
from maintenance.jobs import Jobs
import maintenance.factory as factory

BASE=Path(__file__).resolve().parents[1]

def archive(path, entries=None):
    with zipfile.ZipFile(path,'w') as z:
        for name,value in (entries or {'Dockerfile':'FROM scratch','app.py':'pass'}).items(): z.writestr(name,value)
    return path

@pytest.mark.parametrize('bad',['../escape','/absolute','dir/../../escape','dir\\escape'])
def test_zip_traversal(tmp_path,bad):
    z=archive(tmp_path/'a.zip',{'Dockerfile':'FROM scratch',bad:'bad'})
    with pytest.raises(ValueError): safe_extract(z,tmp_path/'out')
    assert not (tmp_path/'out').exists()

def test_zip_symlink_and_limit(tmp_path):
    z=tmp_path/'a.zip'
    with zipfile.ZipFile(z,'w') as f:
        f.writestr('Dockerfile','FROM scratch'); i=zipfile.ZipInfo('link'); i.create_system=3; i.external_attr=(stat.S_IFLNK|0o777)<<16; f.writestr(i,'/etc/passwd')
    with pytest.raises(ValueError): safe_extract(z,tmp_path/'bad')
    z=archive(tmp_path/'b.zip');
    with pytest.raises(ValueError): safe_extract(z,tmp_path/'limited',1)
    safe_extract(z,tmp_path/'good'); assert (tmp_path/'good/app.py').stat().st_mode & 0o777==0o644

@pytest.mark.parametrize('bad',['../a','a.b','-option','a/other','UPPER','a'*41])
def test_names(bad):
    with pytest.raises(ValueError): slug(bad)

def test_maintenance_config(tmp_path):
    config=generate(tmp_path,'maint.example.com','auth-maint.example.com','example.com','https://chatgpt.com/connector_platform_oauth_redirect')
    assert (tmp_path/'.maintenance.env').stat().st_mode & 0o777==0o600
    realm=json.loads((tmp_path/'deploy/maintenance-realm.generated.json').read_text()); assert realm['realm']=='maintenance'
    assert realm['clients'][0]['protocolMappers'][1]['config']['included.custom.audience']=='https://maint.example.com/mcp'
    assert realm['users'][1]['clientRoles']['realm-management']==['manage-clients','view-clients']
    assert realm['clients'][1]['secret']=='${FACTORY_PROVISIONER_SECRET}'
    with pytest.raises(ValueError): generate(tmp_path,'maint.example.com','auth-maint.example.com','example.com','https://chatgpt.com/callback')
    compose=yaml.safe_load((BASE/'compose.maintenance-auth.yml').read_text()); assert compose['name']!='universal-sandbox'
    assert compose['services']['keycloak']['ports']==['127.0.0.1:8786:8080']

def mocked_factory(tmp_path,monkeypatch):
    f=Factory(tmp_path/'state','example.com',SimpleNamespace(provision=lambda n,r:{'client_id':'factory-'+n,'client_secret':'test'})); calls=[]
    def run(args,log=None,check=True):
        calls.append(args)
        if args[0]=='port': return SimpleNamespace(stdout='127.0.0.1:45123\n',stderr='',returncode=0)
        if args[0]=='inspect': return SimpleNamespace(stdout='false\n',stderr='',returncode=0)
        return SimpleNamespace(stdout='',stderr='',returncode=0)
    monkeypatch.setattr(f,'podman',run); monkeypatch.setattr(f,'public_check',lambda n:{'verified':True}); monkeypatch.setattr(factory,'probe',lambda p,h:{'tools':['ping'],'protocol':'2025-03-26'})
    return f,calls

def test_deploy_redeploy_and_rollback(tmp_path,monkeypatch):
    f,calls=mocked_factory(tmp_path,monkeypatch); z=archive(tmp_path/'source.zip'); log=tmp_path/'build.log'
    a=f.deploy('sample',z,8000,log); b=f.deploy('sample',z,8000,log)
    assert a['url']==b['url']=='https://mcp-sample.example.com/mcp'; assert b['public_check']['verified']; assert b['previous']==a['active']
    assert f.lookup('sample')['revision']==b['active']['revision']; assert 'client_secret' not in json.dumps(b)
    assert (f.credentials/'sample.json').stat().st_mode&0o777==0o600
    runs=[c for c in calls if c[0]=='run']; assert len(runs)==2
    for c in runs:
        assert '--privileged' not in c and '--volume' not in c and '127.0.0.1::8000/tcp' in c and '--cap-drop=ALL' in c
    r=f.rollback('sample'); assert r['active']['revision']==a['active']['revision']
    assert not f.stop('sample')['published'] and f.lookup('sample') is None
    assert f.start('sample')['published']

def test_failed_candidate_preserves_route(tmp_path,monkeypatch):
    f,calls=mocked_factory(tmp_path,monkeypatch); z=archive(tmp_path/'source.zip'); log=tmp_path/'build.log'; old=f.deploy('sample',z,8000,log)
    def fail(*a): raise RuntimeError('probe failure')
    monkeypatch.setattr(factory,'probe',fail)
    with pytest.raises(RuntimeError,match='probe failure'): f.deploy('sample',z,8000,log)
    assert f.lookup('sample')==old['active']; assert calls[-3][0]=='rm' and calls[-2][:2]==['network','rm'] and calls[-1][0]=='rmi'

def test_stateful_deployment_mount_is_dedicated(tmp_path,monkeypatch):
    f,calls=mocked_factory(tmp_path,monkeypatch); z=archive(tmp_path/'source.zip'); log=tmp_path/'build.log'
    first=f.deploy('sample',z,8000,log,True); calls.clear(); second=f.deploy('sample',z,8000,log,True)
    assert second['active']['persistent_data'] is True
    run=next(c for c in calls if c[0]=='run'); assert 'usm-data-sample:/data:U' in run
    stop=next(i for i,c in enumerate(calls) if c[0]=='stop'); assert stop<calls.index(run)

def test_admin_allowlist(tmp_path):
    a=Admin(tmp_path,'docker',tmp_path/'backups')
    with pytest.raises(ValueError): a.dispatch('execute_command',{'command':'id'})
    with pytest.raises(ValueError): a.dispatch('restart',{'service':'--privileged'})
    with pytest.raises(ValueError): a.dispatch('snapshot',{'name':'../x'})
    with pytest.raises(ValueError): a.dispatch('resize_kvm',{'cpus':1,'ram_mb':1024,'disk_gb':10})
    assert valid_name('backup-2026')=='backup-2026'

def test_background_jobs_and_logs(tmp_path):
    j=Jobs(tmp_path/'jobs'); r=j.submit('test',lambda log:(log.write_text('worked'),{'ok':True})[1]); deadline=time.monotonic()+3
    while time.monotonic()<deadline:
        result=j.get(r['job_id'])
        if result['status']=='succeeded': break
        time.sleep(.02)
    assert result['result']=={'ok':True} and result['log']=='worked'
    with pytest.raises(ValueError): j.get('../etc/passwd')
    j.pool.shutdown()
