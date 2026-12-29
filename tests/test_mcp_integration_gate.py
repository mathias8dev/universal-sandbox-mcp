"""Unit coverage of the live gate; no claim that simulated results certify deployment."""
import ast
import importlib.util
import json
from pathlib import Path
import pytest

ROOT=Path(__file__).resolve().parents[1]
SPEC=importlib.util.spec_from_file_location('usm_gate',ROOT/'scripts/check-mcp-integration.py')
m=importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(m)


def tools(realm):
    return [{'name':name,'description':'Test tool', 'inputSchema':{'type':'object','properties':{}},'annotations':{'readOnlyHint':name in m.READ[realm]}} for name in sorted(m.READ[realm]|m.WRITE[realm])]

@pytest.mark.parametrize('realm,filename,count',[('sandbox','gateway/app.py',25),('maintenance','maintenance/server.py',33)])
def test_source_inventory_and_annotations(realm,filename,count):
    actual={}
    for node in ast.walk(ast.parse((ROOT/filename).read_text())):
        if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if isinstance(dec,ast.Call) and ast.unparse(dec.func)=='mcp.tool':
                    ann=next(k.value for k in dec.keywords if k.arg=='annotations')
                    actual[node.name]=ast.unparse(ann) in ('READ','REGISTRY_READ')
    assert len(actual)==count
    # The SDK registers the opener. test_gateway exercises its real tool inventory.
    sdk_tools = {'open_file_manager'} if realm == 'sandbox' else set()
    assert {k for k,v in actual.items() if v} == m.READ[realm] - sdk_tools
    assert {k for k,v in actual.items() if not v}==m.WRITE[realm]
    m.assert_inventory(tools(realm),realm)

@pytest.mark.parametrize('fault',['missing','duplicate','bad_schema','bad_annotation','no_description','malformed'])
def test_gate_rejects_bad_tool_inventory(fault):
    values=tools('sandbox')
    if fault=='missing': values.pop()
    elif fault=='duplicate': values.append(values[0])
    elif fault=='bad_schema': values[0]['inputSchema']['properties']=42
    elif fault=='bad_annotation': values[0]['annotations']['readOnlyHint']=not values[0]['annotations']['readOnlyHint']
    elif fault=='no_description': values[0]['description']=''
    else: values[0]['name']=[]
    with pytest.raises(m.CheckError): m.assert_inventory(values,'sandbox')


def test_optional_cloud_file_inventory():
    cloud = [
        {'name': name, 'description': 'Cloud file tool', 'inputSchema': {'type': 'object'},
         'annotations': {'readOnlyHint': name in m.SANDBOX_CLOUD_READ}}
        for name in sorted(m.SANDBOX_CLOUD_READ | m.SANDBOX_CLOUD_WRITE)
    ]
    inventory=tools("sandbox")+cloud
    for tool in inventory:
        fields={
            "storage_watch_folder":"provider policy delete_remote release_local interval_seconds exclude",
            "storage_update_watch":"watch policy delete_remote release_local",
            "storage_set_metadata":"expected_metadata expected_sha256",
            "storage_list_jobs":"after limit recent_first",
            "copy_workspace_file_to_cloud":"destination policy mode",
            "list_files":"revision offset limit",
        }.get(tool["name"],"").split()
        tool["inputSchema"].update(properties={field:{} for field in fields},additionalProperties=False)
    assert m.assert_inventory(inventory, 'sandbox', require_cloud=True)
    with pytest.raises(m.CheckError, match='Cloud tool inventory is missing'):
        m.assert_inventory(tools('sandbox'), 'sandbox', require_cloud=True)
    with pytest.raises(m.CheckError, match='Incomplete cloud'):
        m.assert_inventory(tools('sandbox') + cloud[:1], 'sandbox')


@pytest.mark.parametrize('cloud', [False, True])
def test_sandbox_read_gate_with_packaged_explorer(cloud):
    calls=[]
    class Session:
        def call(self, name, args):
            calls.append(name)
            return {
                'list_files': {'entries': [], 'total': 0},
                'open_file_manager': {'sources': [{
                    'id': 'local', 'kind': 'files', 'available': True, 'list_tool': 'list_files',
                    'read_tool': 'read_file', 'download_tool': 'publish_artifact',
                }, {'id': 'cloud', 'available': cloud}]},
                'storage_stats': {'files': 0, 'logical_bytes': 0, 'encoded_cloud_bytes': 0},
                'storage_health': {'catalog': True, 'cloud': True, 'provider': True},
                'system_info': {'job_id': 'test', 'state': 'succeeded', 'exit_code': 0,
                                'stdout': {'data': 'System info'}},
            }[name]

    m.check_read(Session(), 'sandbox', cloud=cloud)
    assert ('storage_stats' in calls) is cloud
    assert ('storage_health' in calls) is cloud


def test_protocol_real_gate_pagination_and_call(monkeypatch):
    methods=[]
    def http(url,*,payload,headers):
        method=payload['method']; methods.append(method)
        assert headers['Authorization']=='Bearer test-token'
        assert headers['Origin']=='https://chatgpt.com'
        h={'Content-Type':'application/json'}
        if method=='initialize':
            value={'serverInfo':{'name':'test'},'capabilities':{'tools':{}},'protocolVersion':'2025-06-18'}
            h['MCP-Session-Id']='session'
        elif method=='notifications/initialized': return 202,h,b''
        elif method=='tools/list':
            assert headers['MCP-Session-Id']=='session'
            assert headers['MCP-Protocol-Version']=='2025-06-18'
            values=tools('sandbox')
            value={'tools':values[1:]} if payload['params'].get('cursor')=='next' else {'tools':values[:1],'nextCursor':'next'}
        else: value={'content':[], 'structuredContent':{'entries':[],'total':0},'isError':False}
        return 200,h,json.dumps({'jsonrpc':'2.0','id':payload['id'],'result':value}).encode()
    monkeypatch.setattr(m.oauth,'http',http)
    s=m.Session('https://sandbox.example.com/mcp',{},'test-token');s.initialize();m.assert_inventory(s.list_tools(),'sandbox')
    assert s.call('list_files',{})=={'entries':[],'total':0}
    assert methods==['initialize','notifications/initialized','tools/list','tools/list','tools/call']


def test_rejects_protocol_error(monkeypatch):
    monkeypatch.setattr(m.oauth,'http',lambda *a,**k:(200,{},b'{"jsonrpc":"2.0","id":1,"error":{"code":-32603}}'))
    with pytest.raises(m.CheckError): m.Session('url',{},'test').initialize()


def test_missing_or_invalid_token_must_be_denied(monkeypatch):
    resource='https://sandbox.example.com/mcp'
    monkeypatch.setattr(m.oauth,'http',lambda *a,**k:(401,{'WWW-Authenticate':'Bearer resource_metadata="https://sandbox.example.com/.well-known/oauth-protected-resource/mcp"'},b''))
    m.expect_denied(resource,{},resource)
    monkeypatch.setattr(m.oauth,'http',lambda *a,**k:(200,{},b''))
    with pytest.raises(m.CheckError):m.expect_denied(resource,{},resource,'invalid')


@pytest.mark.parametrize('fail_read',[False,True])
def test_fixed_execution_and_cleanup(fail_read):
    class Session:
        marker=None; path=None; removed=False
        def call(self,name,args):
            if name=='execute_command':
                self.marker=args['command'].split()[-1];return {'job_id':'test','state':'succeeded','exit_code':0,'stdout':{'data':self.marker}}
            if name=='write_file':
                self.path=args['path'];assert self.path.startswith('.usm-e2e-');assert args['data']==self.marker
                return {'size':len(self.marker)}
            if name=='read_file':return {'data':'wrong' if fail_read else self.marker}
            if name=='remove_file':
                assert args['path']==self.path and args['recursive'] is False
                self.removed=True;return {'removed':self.path}
            pytest.fail('Unexpected tool '+name)
    s=Session()
    if fail_read:
        with pytest.raises(m.CheckError):m.check_execution(s)
    else:m.check_execution(s)
    assert s.removed


def test_refresh_and_offline_required(monkeypatch):
    resource='https://sandbox.example.com/mcp'; issuer='https://auth.example.com/realms/sandbox'; tokenurl=issuer+'/token'
    monkeypatch.setattr(m.oauth,'env',lambda path:{'MCP_HOST':'sandbox.example.com','AUTH_HOST':'auth.example.com','OIDC_CLIENT_SECRET':'secret'})
    class KC:
        def __init__(self,*args): pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
    monkeypatch.setattr(m.oauth,'load_kc',lambda:KC)
    def obtain(*args,**kwargs):
        assert kwargs['offline'] and kwargs['return_tokens']; return {'access_token':'initial','refresh_token':'refresh'}
    monkeypatch.setattr(m.oauth,'obtain_token',obtain)
    monkeypatch.setattr(m.oauth,'jwt_diagnostics',lambda *a,**k:{'sub':True,'iat':True})
    def http(url,**kwargs):
        if url==tokenurl:
            assert kwargs['form']['grant_type']=='refresh_token' and kwargs['form']['refresh_token']=='refresh'
            body={'access_token':'renewed'}
        elif url.startswith(issuer): body={'issuer':issuer,'code_challenge_methods_supported':['S256'],'scopes_supported':['offline_access'],'token_endpoint':tokenurl}
        else: body={'resource':resource,'authorization_servers':[issuer],'scopes_supported':['sandbox:execute']}
        return 200,{},json.dumps(body).encode()
    monkeypatch.setattr(m.oauth,'http',http)
    assert m.authorize('sandbox')[-2:]==('initial','renewed')

@pytest.mark.parametrize('bad',[{'sub':False,'iat':True},{'sub':True,'iat':False},{'sub':False,'iat':False},None])
def test_invalid_claims_stop_before_protocol(bad,monkeypatch):
    monkeypatch.setattr(m.oauth,'jwt_diagnostics',lambda *a,**kw:bad)
    if bad is None: expected='Unable to decode'
    else: expected='JWT claims missing/invalid: '+', '.join(k for k,v in bad.items() if not v)
    with pytest.raises(m.CheckError,match=expected):
        m.require_token_claims('not-printed',issuer='example',resource='example',client_id='test',owner='test',scope='test')


def child_record(name):
    return {'name':name,'url':f'https://mcp-{name}.example.com/mcp',
            'client_id':f'factory-{name}','published':True,'active':{},'previous':None}


def text_block(value):
    return {'type':'text','text':json.dumps(value)}


@pytest.mark.parametrize('count',[0,1,3])
@pytest.mark.parametrize('encoding',['blocks','json-array','structured','text-wrapper'])
def test_list_mcps_legacy_and_structured_results(count,encoding):
    expected=[child_record(f'test-{i}') for i in range(count)]
    if encoding=='blocks': result={'content':[text_block(x) for x in expected]}
    elif encoding=='json-array': result={'content':[text_block(expected)]}
    elif encoding=='text-wrapper': result={'content':[text_block({'result':expected})]}
    else: result={'content':[text_block(x) for x in expected], 'structuredContent':{'result':expected}}
    assert m.decode_tool_result('list_mcps',result)==expected


@pytest.mark.parametrize('result',[
    {}, {'content':None}, {'content':{}}, {'content':[], 'isError':True},
    {'content':[], 'isError':'false'},
    {'content':[{'type':'text','text':'not JSON'}]},
    {'content':[{'type':'image','data':'x','mimeType':'image/png'}]},
    {'content':[text_block({'error':'denied'})]},
    {'content':[text_block(child_record('good')),text_block({'error':'denied'})]},
    {'content':[text_block([1])]}, {'content':[text_block(None)]},
    {'content':[text_block({'result':None})]},
    {'content':[], 'structuredContent':{'result':[{}]}},
    {'content':[], 'structuredContent':{'result':{}}},
    {'content':[], 'structuredContent':[]},
])
def test_list_mcps_rejects_bad_wire_results(result):
    with pytest.raises(m.CheckError): m.decode_tool_result('list_mcps',result)


@pytest.mark.parametrize('blocks',[[],[text_block({}),text_block({})],
    [{'type':'image','data':'x','mimeType':'image/png'}]])
def test_other_tools_still_require_one_json_result(blocks):
    with pytest.raises(m.CheckError):m.decode_tool_result('infrastructure_status',{'content':blocks})


def test_maintenance_read_gate_with_empty_registry(monkeypatch):
    def rpc(method,params):
        assert method=='tools/call'
        if params['name']=='list_mcps': return {'content':[], 'isError':False}
        return {'content':[text_block({'mode':'kvm','services':{
            name:{'status':'running','health':'healthy'}
            for name in ('runner','gateway','keycloak','db')}})]}
    s=m.Session('url',{},'test'); monkeypatch.setattr(s,'rpc',rpc)
    m.check_read(s,'maintenance')


def test_real_sdk_list_result_formats(monkeypatch):
    """Use the real installed SDK, not a hand-crafted serialization fixture."""
    pytest.importorskip('mcp.server.fastmcp')
    from mcp.server.fastmcp import FastMCP
    from starlette.testclient import TestClient

    sdk=FastMCP('list serialization regression',stateless_http=True,json_response=True)
    records=[]
    @sdk.tool()
    def list_mcps()->list:
        """Return the child MCP registry, like the production tool."""
        return records

    with TestClient(sdk.streamable_http_app(),base_url='http://127.0.0.1:8765') as client:
        def http(url,*,payload,headers):
            # This independent, in-process SDK fixture has no auth middleware.
            # Remove the ChatGPT Origin header for its localhost-only server.
            headers={k:v for k,v in headers.items() if k not in ('Origin','Authorization')}
            r=client.post('/mcp',json=payload,headers=headers)
            return r.status_code,r.headers,r.content
        monkeypatch.setattr(m.oauth,'http',http)
        session=m.Session('http://127.0.0.1:8765/mcp',{},'fixture-only'); session.initialize()
        for count in (0,1,3):
            records[:]=[child_record(f'test-{i}') for i in range(count)]
            assert session.call('list_mcps',{})==records


def test_gate_rejects_pre_upgrade_schemas_despite_complete_names():
    cloud = [
        {
            "name": name,
            "description": "Cloud file tool",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": name in m.SANDBOX_CLOUD_READ},
        }
        for name in sorted(m.SANDBOX_CLOUD_READ | m.SANDBOX_CLOUD_WRITE)
    ]
    with pytest.raises(m.CheckError, match="contract"):
        m.assert_inventory(tools("sandbox") + cloud, "sandbox", require_cloud=True)


def test_maintenance_gate_rejects_incompatible_bridge_with_healthy_containers():
    class Session:
        def call(self, name, args):
            if name == "list_mcps":
                return []
            services = {
                s: {"status": "running", "health": "healthy"} for s in ("runner", "gateway", "keycloak", "db")
            }
            services["gateway"]["storage"] = {"ok": False, "configured": True, "runner_compatible": False}
            return {"mode": "kvm", "services": services}

    with pytest.raises(m.CheckError, match="storage"):
        m.check_read(Session(), "maintenance")
