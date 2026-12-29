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
    assert 'offline_access' in realm['users'][0]['realmRoles']
    assert 'roles' in realm['clients'][1]['defaultClientScopes']
    assert 'basic' not in realm['clients'][0]['defaultClientScopes']
    assert [m for m in realm['clients'][0]['protocolMappers'] if m['name']=='usm-subject']==[{'name':'usm-subject','protocol':'openid-connect','protocolMapper':'oidc-sub-mapper','config':{'access.token.claim':'true','lightweight.claim':'true','introspection.token.claim':'true'}}]
    assert config['MAINT_PORT']=='18775'
    with pytest.raises(ValueError): generate(tmp_path,'maint.example.com','auth-maint.example.com','example.com','https://chatgpt.com/callback')
    compose=yaml.safe_load((BASE/'compose.maintenance-auth.yml').read_text()); assert compose['name']!='universal-sandbox'
    assert compose['services']['keycloak']['ports']==['127.0.0.1:${MAINT_KC_PORT:-8786}:8080']

class FakePodman:
    """Strict, stateful Podman double. No command silently succeeds for a missing object."""
    def __init__(self):
        self.calls=[]; self.images={}; self.containers={}; self.volumes={}; self.networks=set(); self.port_counter=45123
        self.failures=[]; self.shared_tags={}; self.default_user='10001'; self.exit_after=[]
    def fail(self,prefix,code=125,after=False,count=1):
        self.failures.append([tuple(prefix),code,after,count])
    def result(self,args,code=0,out='',check=True):
        if code and check: raise subprocess.CalledProcessError(code,args,output=out)
        return SimpleNamespace(stdout=out,stderr='' if not code else 'injected or invalid command',returncode=code)
    def __call__(self,args,log=None,check=True):
        self.calls.append(args)
        failure=next((x for x in self.failures if x[3]>0 and tuple(args[:len(x[0])])==x[0]),None)
        if failure:
            failure[3]-=1
            if not failure[2]: return self.result(args,failure[1],check=check)
        a=args; out=''; code=0
        stores={'container':self.containers,'image':self.images,'volume':self.volumes,'network':self.networks}
        if a[0]=='--version':out='podman version 5.7.0\n'
        elif len(a)>2 and a[0] in stores and a[1]=='exists':code=0 if a[2] in stores[a[0]] else 1
        elif a[:2]==['volume','create']:
            name=a[-1]; existing=name in self.volumes
            if existing and '--ignore' not in a:code=125
            elif not existing:self.volumes[name]={'Name':name,'Driver':'local','Scope':'local','Options':{},'Labels':{v.split('=',1)[0]:v.split('=',1)[1] for i,v in enumerate(a) if i and a[i-1]=='--label'},'data':{}}
            out=name+'\n'
        elif a[:2]==['volume','inspect']:
            v=self.volumes.get(a[-1]);code=0 if v else 125;out=json.dumps([v]) if v else ''
        elif a[0]=='build':self.images[a[a.index('-t')+1]]=self.default_user
        elif a[:2]==['image','inspect']:
            code=0 if a[-1] in self.images else 125
            out=(json.dumps(self.shared_tags.get(a[-1],[a[-1]])) if 'RepoTags' in a[3] else 'a'*64 if a[3]=='{{.Id}}' else self.images.get(a[-1],'')) if not code else ''
        elif a[0]=='run':
            name=a[a.index('--name')+1];image=a[-1]
            assert image in self.images
            if name in self.containers:code=125
            else:
                volume=a[a.index('--volume')+1].split(':')[0] if '--volume' in a else None
                if volume:
                    assert volume in self.volumes
                    assert not any(c['running'] and c['volume']==volume for c in self.containers.values()), 'concurrent writers'
                self.port_counter+=1
                self.containers[name]={'running':True,'image':image,'port':self.port_counter,'volume':volume}
        elif a[0]=='ps':
            vol=next(x.split('=',1)[1] for x in a if x.startswith('volume='));out=''.join(k+'\n' for k,v in self.containers.items() if v['volume']==vol)
        elif a[0]=='port':
            c=self.containers.get(a[1]);code=0 if c and c['running'] else 125;out=f"127.0.0.1:{c['port']}\n" if not code else ''
        elif a[0]=='inspect':
            c=self.containers.get(a[-1]);code=0 if c else 125;out=str(c['running']).lower()+'\n' if c else ''
        elif a[0]=='start':
            c=self.containers.get(a[-1]);code=0 if c else 125
            if c:
                assert not c['volume'] or not any(k!=a[-1] and x['running'] and x['volume']==c['volume'] for k,x in self.containers.items()), 'concurrent writers'
                c['running']=True
        elif a[0]=='stop':
            c=self.containers.get(a[-1]);code=0 if c else 125
            if c:c['running']=False
        elif a[0]=='rm':self.containers.pop(a[-1],None)
        elif a[0]=='untag':
            self.images.pop(a[-1],None)
            for k,v in list(self.shared_tags.items()): self.shared_tags[k]=[x for x in v if x!=a[-1]]
        elif a[0]=='rmi':
            if any(c['image']==a[-1] for c in self.containers.values()):code=125
            else:self.images.pop(a[-1],None)
        elif a[:2]==['network','rm']:self.networks.discard(a[-1])
        elif a[0]=='logs':out='fixture application log\n'
        else:raise AssertionError('Unexpected Podman command: '+repr(a))
        if failure and failure[2]:code=failure[1]
        if log and out:
            with open(log,'a') as f:f.write(out)
        return self.result(args,code,out,check)

def mocked_factory(tmp_path,monkeypatch):
    f=Factory(tmp_path/'state','example.com',SimpleNamespace(provision=lambda n,r:{'client_id':'factory-'+n,'client_secret':'test'}))
    podman=FakePodman();f.fake_podman=podman
    monkeypatch.setattr(f,'probe_network',lambda *args,**kwargs:{'loopback_http':True}); monkeypatch.setattr(f,'podman',podman); monkeypatch.setattr(f,'public_check',lambda n:{'verified':True}); monkeypatch.setattr(factory,'probe',lambda p,h:{'tools':['ping'],'protocol':'2025-03-26'})
    return f,podman.calls

def test_deploy_redeploy_and_rollback(tmp_path,monkeypatch):
    f,calls=mocked_factory(tmp_path,monkeypatch); z=archive(tmp_path/'source.zip'); log=tmp_path/'build.log'
    a=f.deploy('sample',z,8000,log); b=f.deploy('sample',z,8000,log)
    assert a['url']==b['url']=='https://mcp-sample.example.com/mcp'; assert b['public_check']['verified']; assert b['previous']==a['active']
    assert f.lookup('sample')['revision']==b['active']['revision']; assert 'client_secret' not in json.dumps(b)
    assert (f.credentials/'sample.json').stat().st_mode&0o777==0o600
    runs=[c for c in calls if c[0]=='run']; assert len(runs)==2
    for c in runs:
        assert '--privileged' not in c and '--volume' not in c and '127.0.0.1::8000/tcp' in c and '--cap-drop=ALL' in c
        assert '--network=slirp4netns:allow_host_loopback=false' in c
    assert not any(c[:2]==['network','create'] for c in calls)
    r=f.rollback('sample'); assert r['active']['revision']==a['active']['revision']
    assert not f.stop('sample')['published'] and f.lookup('sample') is None
    assert f.start('sample')['published']

def test_failed_candidate_preserves_route(tmp_path,monkeypatch):
    f,calls=mocked_factory(tmp_path,monkeypatch); z=archive(tmp_path/'source.zip'); log=tmp_path/'build.log'; old=f.deploy('sample',z,8000,log)
    def fail(*a): raise RuntimeError('probe failure')
    monkeypatch.setattr(factory,'probe',fail)
    with pytest.raises(RuntimeError,match='probe failure'): f.deploy('sample',z,8000,log)
    assert f.lookup('sample')==old['active']; assert any(c[0]=='rm' for c in calls) and any(c[0]=='rmi' for c in calls)
    assert not f.tx_path('sample').exists()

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

def test_child_oauth_provisioning_direct_subject(monkeypatch):
    import httpx
    real_client=httpx.Client
    seen=[]
    def handler(req):
        if req.url.path.endswith('/token'):
            return httpx.Response(200,json={'access_token':'test-only'})
        if req.method=='GET' and req.url.path.endswith('/clients'):
            return httpx.Response(200,json=[])
        if req.method=='POST' and req.url.path.endswith('/clients'):
            seen.append(json.loads(req.content))
            return httpx.Response(201)
        raise AssertionError('Unexpected mocked API request')
    monkeypatch.setattr(factory.httpx,'Client',lambda **kw:real_client(transport=httpx.MockTransport(handler),**kw))
    kc=Keycloak('http://127.0.0.1:8786','maintenance','test-only','https://chatgpt.com/callback')
    assert kc.provision('demo','https://mcp-demo.example.com/mcp')['client_id']=='factory-demo'
    assert seen[0]['defaultClientScopes']==['profile','factory:use']
    assert seen[0]['protocolMappers'][-1]=={'name':'usm-subject','protocol':'openid-connect','protocolMapper':'oidc-sub-mapper','config':{'access.token.claim':'true','lightweight.claim':'true','introspection.token.claim':'true'}}
    assert seen[0]['optionalClientScopes']==['offline_access']
    assert seen[0]['attributes']['pkce.code.challenge.method']=='S256'

@pytest.mark.parametrize('existing',[None,{'name':'usm-subject','id':'subject-id','protocol':'openid-connect','protocolMapper':'oidc-sub-mapper','config':{'access.token.claim':'false'}}])
def test_child_oauth_redeploy_reconciles_subject(monkeypatch,existing):
    import httpx
    real_client=httpx.Client
    resource='https://mcp-demo.example.com/mcp'
    maps=[] if existing is None else [existing.copy()]
    writes=[]
    def handler(req):
        path=req.url.path
        if path.endswith('/token'):
            return httpx.Response(200,json={'access_token':'test-only'})
        if req.method=='GET' and path.endswith('/clients'):
            return httpx.Response(200,json=[{'id':'child-id','clientId':'factory-demo','description':'Managed by Universal Sandbox Factory: '+resource}])
        if path.endswith('/protocol-mappers/models'):
            if req.method=='GET': return httpx.Response(200,json=maps)
            if req.method=='POST':
                maps.append({**json.loads(req.content),'id':'subject-id'}); writes.append('create')
                return httpx.Response(201)
        if req.method=='PUT' and path.endswith('/protocol-mappers/models/subject-id'):
            maps[:]=[json.loads(req.content)]; writes.append('update'); return httpx.Response(204)
        if req.method=='GET' and path.endswith('/client-secret'):
            return httpx.Response(200,json={'value':'old-secret'})
        raise AssertionError('Unexpected mocked API request')
    monkeypatch.setattr(factory.httpx,'Client',lambda **kw:real_client(transport=httpx.MockTransport(handler),**kw))
    kc=Keycloak('http://127.0.0.1:8786','maintenance','test-only','https://chatgpt.com/callback')
    for _ in range(2):
        assert kc.provision('demo',resource)=={'client_id':'factory-demo','client_secret':'old-secret'}
    assert writes==['create' if existing is None else 'update']
    assert maps[0]['config']=={'access.token.claim':'true','lightweight.claim':'true','introspection.token.claim':'true'}


def test_rollback_keeps_result_and_fails_job(tmp_path):
    jobs = Jobs(tmp_path)
    rollback = {"ok": False, "rolled_back": True}
    job = jobs.submit("rebuild", lambda log: rollback)
    jobs.pool.shutdown()
    status = jobs.get(job["job_id"])
    assert status["status"] == "failed"
    assert status["result"] == rollback
    assert "rolled back" in status["error"]


def test_watchdog_uses_liveness_and_status_reports_storage_without_payload(tmp_path, monkeypatch):
    admin = Admin(tmp_path, "docker", tmp_path / "backups")
    monkeypatch.setattr(admin, "inspect", lambda _: {"State": {"Status": "running"}, "Image": "test"})
    calls = []

    def run(args, **kw):
        calls.append(args[-1])
        if "%{http_code}" in args:
            return SimpleNamespace(returncode=0, stdout="200")
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {"storage": {"configured": True, "ok": False, "secret": "test", "workers": {"other": 5}}}
            ),
        )

    monkeypatch.setattr(admin, "run", run)
    assert admin.status()["services"]["gateway"]["storage"] == {"configured": True, "ok": False}
    assert calls[-1].endswith("/health")
    for _ in range(4):
        assert not admin.dispatch("watchdog", {})["restarted"]
    assert all(url.endswith("/live") for url in calls[1:])


def test_job_recovery_isolates_corrupt_record_and_unicode(tmp_path, caplog):
    from maintenance.jobs import Jobs

    invalid = tmp_path / ("a" * 32 + ".json")
    invalid.write_text("{")
    job = "b" * 32
    (tmp_path / (job + ".json")).write_text(json.dumps({"job_id": job, "status": "running"}))
    text = "🎬 terminé"
    (tmp_path / (job + ".log")).write_text(text)
    jobs = Jobs(tmp_path)
    assert caplog.records and invalid.read_text() == "{"
    offset = 0
    result = ""
    while offset < len(text.encode()):
        info = jobs.get(job, offset, 1)
        assert info["status"] == "interrupted" and info["next_offset"] > offset
        result += info["log"]
        offset = info["next_offset"]
    assert result == text


@pytest.mark.parametrize("status", [404, 503])
def test_watchdog_falls_back_only_for_legacy_gateway(tmp_path, monkeypatch, status):
    admin = Admin(tmp_path, "docker", tmp_path / "backups")
    monkeypatch.setattr(admin, "inspect", lambda _: {"State": {"Status": "running"}, "Image": "test"})
    calls = []

    def run(args, **kw):
        calls.append(args[-1])
        code = status if args[-1].endswith("/live") else 200
        return SimpleNamespace(returncode=0, stdout=str(code))

    monkeypatch.setattr(admin, "run", run)
    for _ in range(3):
        result = admin.dispatch("watchdog", {})
    assert result["restarted"] == (["gateway"] if status == 503 else [])
    assert sum(url.endswith("/health") for url in calls) == (3 if status == 404 else 0)


@pytest.mark.parametrize(
    "response", [None, [], {}, {"ok": 1}, {"ok": True}, {"ok": False, "configured": "yes"}]
)
def test_bad_storage_status_is_not_a_healthy_or_missing_check(tmp_path, monkeypatch, response):
    admin = Admin(tmp_path, "docker", tmp_path / "backups")
    result = SimpleNamespace(returncode=0, stdout=json.dumps({"storage": response}))
    monkeypatch.setattr(admin, "run", lambda *args, **kwargs: result)
    assert admin.storage_status() == {"ok": False}
