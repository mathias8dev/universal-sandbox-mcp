import copy, importlib.util, json, os, socket, subprocess, sys
from pathlib import Path
import pytest
ROOT=Path(__file__).resolve().parents[1]
def load(name):
    spec=importlib.util.spec_from_file_location(name,ROOT/'scripts'/(name+'.py')); mod=importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); return mod
ro=load('reconcile-oauth'); ri=load('reconcile-install')

class MockKC:
    def __init__(self,realm,has_basic=False):
        self.realm=realm; self.writes=[]
        self.client={'id':'chat','clientId':realm+'-chatgpt'}
        self.provisioner={'id':'provisioner','clientId':'factory-provisioner'}
        self.offline={'id':'offline','name':'offline_access'}
        self.roles={'id':'roles','name':'roles'}
        self.basic={'id':'basic','name':'basic'}
        self.data={'client-scopes':[self.offline,self.roles]+([self.basic] if has_basic else []),'client-scopes/basic/protocol-mappers/models':[{'protocolMapper':'oidc-sub-mapper','config':{'access.token.claim':'true'}}],'roles/offline_access':{'id':'offrole','name':'offline_access'},'clients/provisioner/service-account-user':{'id':'service'},'clients/rm/roles/manage-clients':{'id':'manage','name':'manage-clients'},'clients/rm/roles/view-clients':{'id':'view','name':'view-clients'}}
    def one(self,path,field,value):
        if path=='client-scopes':
            found=[x for x in self.get(path) if x.get(field)==value]
            if len(found)!=1: raise RuntimeError(f'{self.realm}: expected exactly one {field}={value}')
            return found[0]
        return {'users':{'id':'owner'},'clients':self.client if value==self.realm+'-chatgpt' else self.provisioner if value=='factory-provisioner' else {'id':'rm'}}[path]
    def get(self,path): return self.data.setdefault(path,[])
    def write(self,verb,path,body):
        self.writes.append((verb,path))
        if verb=='create':
            self.get(path).extend(copy.deepcopy(body) if isinstance(body,list) else [copy.deepcopy(body)])
        elif verb=='update':
            parent,mid=path.rsplit('/',1)
            items=self.get(parent)
            i=next(i for i,x in enumerate(items) if x['id']==mid)
            items[i]=copy.deepcopy(body)
        else: raise AssertionError(verb)
    def put_empty(self,path):
        self.writes.append(('put',path)); parent,scope=path.rsplit('/',1); self.get(parent).append({'offline':self.offline,'roles':self.roles,'basic':self.basic}[scope])

@pytest.mark.parametrize('realm',['sandbox','maintenance'])
@pytest.mark.parametrize('has_basic',[False,True])
def test_reconcile_roles_idempotent(realm,has_basic):
    k=MockKC(realm,has_basic=has_basic); ro.reconcile(k); assert k.writes
    assert k.get('users/owner/role-mappings/realm')[0]['name']=='offline_access'
    assert k.get('clients/chat/optional-client-scopes')[0]['name']=='offline_access'
    assert k.get('clients/chat/protocol-mappers/models')==[ro.SUBJECT_MAPPER]
    assert not k.get('clients/chat/default-client-scopes')
    assert k.get('client-scopes/offline/scope-mappings/realm')[0]['name']=='offline_access'
    if realm=='maintenance':
        assert {x['name'] for x in k.get('users/service/role-mappings/clients/rm')}=={'manage-clients','view-clients'}
        assert k.get('clients/provisioner/protocol-mappers/models')[0]==ro.MAPPER
    count=len(k.writes); ro.reconcile(k); assert len(k.writes)==count

def test_template_preserves_values(tmp_path):
    path=tmp_path/'realm.json'; realm={'realm':'sandbox','users':[{'username':'sandbox-owner','credentials':[{'value':'${OWNER_PASSWORD}'}]}],'clients':[{'clientId':'sandbox-chatgpt','secret':'${OIDC_CLIENT_SECRET}','redirectUris':['https://chatgpt.com/exact-callback'],'optionalClientScopes':['email']}]}
    path.write_text(json.dumps(realm)); ri.update_template(path,'sandbox',ro.MAPPER,ro.SUBJECT_MAPPER)
    fixed=json.loads(path.read_text()); assert fixed['users'][0]['credentials']==realm['users'][0]['credentials']; assert fixed['clients'][0]['secret']==realm['clients'][0]['secret']; assert fixed['clients'][0]['redirectUris']==realm['clients'][0]['redirectUris']; assert fixed['clients'][0]['optionalClientScopes']==['email','offline_access']
    assert fixed['clients'][0]['protocolMappers']==[ro.SUBJECT_MAPPER]
    assert 'basic' not in fixed['clients'][0].get('defaultClientScopes',[])
    assert 'offline_access' in fixed['users'][0]['realmRoles']; before=path.read_bytes(); ri.update_template(path,'sandbox',ro.MAPPER,ro.SUBJECT_MAPPER); assert path.read_bytes()==before

def test_preserve_env_and_permissions(tmp_path):
    path=tmp_path/'.env'; path.write_text('SECRET=my-test-value\n# original comment\n'); path.chmod(0o600)
    ri.update_env(path,{'MCP_PORT':'18765'}); assert path.read_text()=='SECRET=my-test-value\n# original comment\nMCP_PORT=18765\n'; assert path.stat().st_mode & 0o777==0o600
    old=path.read_bytes(); ri.update_env(path,{'MCP_PORT':'18765'}); assert path.read_bytes()==old

def test_occupied_port_rejected():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0)); port=sock.getsockname()[1]
        res=subprocess.run([sys.executable,str(ROOT/'scripts/check-ports.py'),str(port)],capture_output=True,text=True)
        assert res.returncode and f'Port {port} unavailable' in res.stderr

def test_service_does_not_read_root_env():
    text=(ROOT/'maintenance/universal-sandbox-factory.service').read_text()
    assert 'User=sandbox-deploy' in text and 'WorkingDirectory=/opt/universal-sandbox/factory-runtime' in text and 'Environment=PYTHONPATH=/opt/universal-sandbox/control' in text
    assert '--port ${MAINT_PORT}' in text

@pytest.mark.parametrize('has_basic',[False,True])
def test_repairs_disabled_direct_subject_without_touching_realm_scope(has_basic):
    k=MockKC('sandbox',has_basic=has_basic)
    path='clients/chat/protocol-mappers/models'
    k.data[path]=[{**copy.deepcopy(ro.SUBJECT_MAPPER),'id':'subject-id','config':{'access.token.claim':'false','custom':'retained'}},{'name':'other','id':'other-id'}]
    original=copy.deepcopy(k.get('client-scopes'))
    ro.ensure_subject_mapper(k,k.client)
    assert k.get(path)[0]['config']=={**ro.SUBJECT_MAPPER['config'],'custom':'retained'}
    assert k.get(path)[1]=={'name':'other','id':'other-id'}
    assert k.get('client-scopes')==original
    assert k.writes==[('update',path+'/subject-id')]
    ro.ensure_subject_mapper(k,k.client)
    assert len(k.writes)==1

@pytest.mark.parametrize('existing',[
    [{'name':'usm-subject','protocol':'openid-connect','protocolMapper':'oidc-hardcoded-claim-mapper'}],
    [ro.SUBJECT_MAPPER,ro.SUBJECT_MAPPER],
])
def test_subject_collision_fails_closed(existing):
    k=MockKC('sandbox')
    k.data['clients/chat/protocol-mappers/models']=copy.deepcopy(existing)
    with pytest.raises(RuntimeError,match='Subject mapper'):
        ro.reconcile(k)
    assert not k.writes

def test_readback_detects_unpersisted_mapper(monkeypatch):
    k=MockKC('maintenance')
    monkeypatch.setattr(k,'write',lambda *args:None)
    with pytest.raises(RuntimeError,match='not persisted'):
        ro.ensure_subject_mapper(k,k.client)

@pytest.mark.parametrize('declared_basic',[False,True])
def test_template_repairs_previous_audit_patch(tmp_path,declared_basic):
    path=tmp_path/'realm.json'
    document={'realm':'sandbox','clientScopes':[{'name':'basic'}] if declared_basic else [],'users':[{'username':'sandbox-owner'}],'clients':[{'clientId':'sandbox-chatgpt','defaultClientScopes':['basic','profile','sandbox:execute'],'optionalClientScopes':['email'],'protocolMappers':[{'name':'owner-username'}]}]}
    path.write_text(json.dumps(document))
    ri.update_template(path,'sandbox',ro.MAPPER,ro.SUBJECT_MAPPER)
    updated=json.loads(path.read_text())
    client=updated['clients'][0]
    assert ('basic' in client['defaultClientScopes']) is declared_basic
    assert client['protocolMappers']==[{'name':'owner-username'},ro.SUBJECT_MAPPER]
    assert updated['clientScopes']==document['clientScopes']
    before=path.read_bytes()
    ri.update_template(path,'sandbox',ro.MAPPER,ro.SUBJECT_MAPPER)
    assert before==path.read_bytes()
