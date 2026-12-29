import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from threading import Thread, Event
from pathlib import Path
import pytest
from maintenance.factory import Factory
from maintenance.registry import MCPRegistry, config_from, normalized_tool, validate_arguments, read_only, all_tools

READ={'readOnlyHint':True,'destructiveHint':False,'openWorldHint':False}
WRITE={'readOnlyHint':False,'destructiveHint':True,'openWorldHint':False}

def tool(name='ping',annotations=READ):
    return {'name':name,'description':'Fixture tool','inputSchema':{'type':'object','properties':{'message':{'type':'string'}},'required':['message'],'additionalProperties':False},'annotations':dict(annotations)}

@pytest.fixture
def rig(tmp_path):
    f=Factory(tmp_path/'state','example.test',None)
    f.save({'audio':{'published':True,'active':{'revision':'rev1','local_port':56789,'probe':{'tools':['ping','mutate']}}},
            'stopped':{'published':False,'active':{'revision':'old','local_port':56788}}})
    cfg=tmp_path/'config.json';cfg.write_text(json.dumps({'version':1,'dependencies':{'audio':['stopped']}}))
    state={'defs':[tool(),tool('mutate',WRITE)],'calls':[],'endpoints':[],'failure':None,'result':{'content':[{'type':'text','text':'fixture'}],'structuredContent':{'ok':True},'isError':False,'_meta':{'secret':'never forward'}}}
    class Session:
        async def list_tools(self,cursor=None):
            assert cursor in (None,'page2')
            return SimpleNamespace(tools=state['defs'][:1] if cursor is None else state['defs'][1:],nextCursor='page2' if cursor is None else None)
        async def call_tool(self,name,args):
            state['calls'].append((name,args))
            if state['failure']: raise state['failure']
            return state['result']
    @asynccontextmanager
    async def connector(endpoint,timeout):
        state['endpoints'].append(endpoint)
        yield Session(),SimpleNamespace(protocolVersion='2025-11-25',serverInfo=SimpleNamespace(name='Fixture'))
    r=MCPRegistry(f,cfg,tmp_path/'secrets',connector)
    return r,f,state,cfg

def grant(r,name='audio',which='ping',mode='read'):
    d=r.discover(name);t=next(t for t in d['tools'] if t['name']==which)
    return r.authorize(name,d['revision'],[{'tool_name':which,'fingerprint':t['fingerprint'],'mode':mode}])

def test_catalog_and_all_pages(rig):
    r,f,s,cfg=rig
    assert r.names()==['audio']
    assert r.search('mutate')[0]['name']=='audio'
    d=r.discover('audio');assert len(d['tools'])==2
    assert all(t['approved_mode'] is None for t in d['tools'])
    assert r.search('fixture tool')[0]['name']=='audio'
    assert s['endpoints'][0]['url']=='http://127.0.0.1:56789/mcp'
    assert s['endpoints'][0]['headers']=={'Host':'mcp-audio.example.test'}
    assert r.dependencies('audio')['dependencies']==[{'name':'stopped','registered':False}]
    assert r.health('audio')['tool_count']==2
    assert r.refresh()[0]['ok']

def test_default_denial_and_wrong_mode(rig):
    r,f,s,cfg=rig
    with pytest.raises(PermissionError):r.invoke('audio','ping',{'message':'test'},'read')
    grant(r,which='mutate',mode='action')
    with pytest.raises(PermissionError):r.invoke('audio','mutate',{'message':'test'},'read')
    assert not s['calls']

def test_approved_calls_and_metadata(rig):
    r,f,s,cfg=rig
    grant(r);grant(r,which='mutate',mode='action')
    assert r.invoke('audio','ping',{'message':'test'},'read')['structuredContent']=={'ok':True}
    result=r.invoke('audio','mutate',{'message':'other'},'action')
    assert result['ok'] and '_meta' not in result and len(s['calls'])==2
    assert r.grants.stat().st_mode & 0o777==0o600

def test_reject_schema_drift_and_bad_args(rig):
    r,f,s,cfg=rig;grant(r)
    with pytest.raises(ValueError,match='Invalid tool arguments'):r.invoke('audio','ping',{'message':123},'read')
    s['defs'][0]['description']='new definition'
    with pytest.raises(PermissionError):r.invoke('audio','ping',{'message':'test'},'read')
    assert not s['calls'] and r.describe('audio','ping')['approved_mode'] is None

def test_revision_change_revocation_and_stop(rig):
    r,f,s,cfg=rig;grant(r)
    reg=f.registry();reg['audio']['active']['revision']='rev2';f.save(reg)
    with pytest.raises(PermissionError):r.invoke('audio','ping',{'message':'x'},'read')
    grant(r);r.revoke('audio',['ping'])
    with pytest.raises(PermissionError):r.invoke('audio','ping',{'message':'x'},'read')
    reg['audio']['published']=False;f.save(reg)
    assert r.names()==[]
    with pytest.raises(ValueError,match='not published'):r.discover('audio')

def test_no_write_as_read(rig):
    r,f,s,cfg=rig
    with pytest.raises(ValueError,match='not explicitly read-only'):grant(r,which='mutate')
    assert not r.grants.exists()

def test_no_blanket_grants(rig):
    r,f,s,cfg=rig
    with pytest.raises(ValueError):r.authorize('audio','rev1',[{'tool_name':'*','mode':'read','fingerprint':'*'}])
    with pytest.raises(ValueError):r.authorize('audio','not-current',[{'tool_name':'ping','mode':'read','fingerprint':'*'}])

def test_timeout_or_error_no_retry(rig):
    r,f,s,cfg=rig;grant(r,which='mutate',mode='action')
    s['failure']=RuntimeError('token-should-not-leak')
    with pytest.raises(RuntimeError,match='outcome uncertain') as exc:r.invoke('audio','mutate',{'message':'x'},'action')
    assert 'token-should-not-leak' not in str(exc.value) and len(s['calls'])==1
    s['failure']=None;s['result']['isError']=True
    result=r.invoke('audio','mutate',{'message':'y'},'action')
    assert not result['ok'] and result['isError']

def test_busy_factory_no_action_sent(rig):
    r,f,s,cfg=rig;grant(r)
    held=Event();release=Event()
    def work():
        with f.lock:held.set();release.wait(5)
    t=Thread(target=work);t.start()
    try:
        assert held.wait(2)
        with pytest.raises(RuntimeError,match='no call sent'):r.invoke('audio','ping',{'message':'x'},'read')
    finally:release.set();t.join()
    assert not s['calls']

@pytest.mark.parametrize('bad',[{'url':'http://localhost/mcp','revision':'1'},{'url':'https://user:pass@example.com/mcp','revision':'1'}, {'url':'https://example.com/mcp?token=secret','revision':'1'},{'url':'https://example.com/mcp/private-token','revision':'1'},{'url_file':'../secret','revision':'1'},{'url':'https://example.com/mcp'}])
def test_external_config_rejects_bad_endpoints(bad):
    with pytest.raises(ValueError):config_from({'version':1,'external':{'external':bad}})

def test_external_activated_only_from_reviewed_config(rig):
    r,f,s,cfg=rig
    with pytest.raises(ValueError):r.register_external('unknown')
    cfg.write_text(json.dumps({'version':1,'external':{'studio':{'url':'https://studio.example.com/mcp','revision':'1','description':'video'}}}))
    assert 'studio' not in r.names()
    d=r.register_external('studio');assert d['kind']=='external' and 'studio' in r.names()
    assert s['endpoints'][-1]['url']=='https://studio.example.com/mcp'
    grant(r,'studio');assert r.invoke('studio','ping',{'message':'hello'},'read')['ok']
    cfg.write_text(json.dumps({'version':1,'external':{'studio':{'url':'https://studio.example.com/mcp','revision':'2','description':'video'}}}))
    with pytest.raises(PermissionError):r.invoke('studio','ping',{'message':'hello'},'read')
    r.unregister_external('studio');assert 'studio' not in r.names()

def test_secret_url_not_returned(rig,monkeypatch):
    r,f,s,cfg=rig
    cfg.write_text(json.dumps({'version':1,'external':{'studio':{'url_file':'studio.url','revision':'1','bearer_file':'studio.token'}}}))
    monkeypatch.setattr('maintenance.registry.read_secret',lambda root,name:'https://studio.example.com/mcp/very-secret' if name.endswith('.url') else 'secret-bearer')
    d=r.register_external('studio')
    assert 'very-secret' not in json.dumps(d) and 'secret-bearer' not in json.dumps(d)
    assert s['endpoints'][-1]['headers']=={'Authorization':'Bearer secret-bearer'}
    assert 'very-secret' not in json.dumps(r.search())

def test_remote_schema_refs_rejected():
    with pytest.raises(ValueError,match='External JSON schema'):validate_arguments({'$ref':'https://example.com/remote.json'},{})
    validate_arguments({'type':'object','$defs':{'s':{'type':'string'}},'properties':{'x':{'$ref':'#/$defs/s'}}},{'x':'ok'})

@pytest.mark.parametrize('a',[{}, {'readOnlyHint':True}, {'readOnlyHint':True,'destructiveHint':False,'openWorldHint':True}, {'readOnlyHint':True,'destructiveHint':True,'openWorldHint':False}])
def test_incomplete_annotations_never_read(a):assert not read_only({'annotations':a})

def test_tool_fingerprint_ignores_private_meta():
    a=tool();b={**a,'_meta':{'authorization':'secret'}}
    assert normalized_tool(a)==normalized_tool(b)

def test_duplicate_inventory_rejected():
    class Session:
        async def list_tools(self,cursor=None):return SimpleNamespace(tools=[tool()],nextCursor='repeat')
    with pytest.raises(ValueError,match='Duplicate tool'):asyncio.run(all_tools(Session()))


def test_only_approved_storage_ping_contributes_to_health(rig):
    r, f, state, _ = rig
    state["defs"][0]["inputSchema"]["required"] = []
    state["defs"][0]["outputSchema"] = {"type": "object", "properties": {"storage_ok": {"type": "boolean"}}}
    state["result"]["structuredContent"] = {"storage_ok": False, "extra": "private"}
    assert r.health("audio")["ok"]
    assert not state["calls"]
    grant(r)
    health = r.health("audio")
    assert health["ok"] is False and health["storage_ok"] is False
    assert "private" not in str(health)
