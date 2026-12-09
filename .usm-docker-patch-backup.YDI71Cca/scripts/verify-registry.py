#!/usr/bin/env python3
"""Real SDK, real HTTP, real signed test JWT, isolated disposable MCP and Factory.
Does not use production OAuth, Podman, GPU, external services, or existing data.
"""
from __future__ import annotations
import asyncio
import contextlib
import hashlib
import zipfile
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import httpx
import jwt
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from maintenance.factory import atomic_json
from maintenance.registry import MCPRegistry


@contextlib.contextmanager
def running(app):
    sock=socket.socket();sock.bind(('127.0.0.1',0));sock.listen(128)
    port=sock.getsockname()[1]
    server=uvicorn.Server(uvicorn.Config(app,log_level='error',lifespan='on'))
    thread=threading.Thread(target=server.run,kwargs={'sockets':[sock]},daemon=True)
    thread.start()
    try:
        for _ in range(150):
            if server.started:break
            if not thread.is_alive():raise RuntimeError('Fixture server stopped during startup')
            time.sleep(.05)
        else:raise RuntimeError('Fixture server startup timeout')
        yield port
    finally:
        server.should_exit=True;thread.join(10);sock.close()
        if thread.is_alive():raise RuntimeError('Fixture server did not stop')


def token(key,issuer,audience,scope='maintenance:admin',client='maintenance-chatgpt'):
    now=int(time.time())
    return jwt.encode({'iss':issuer,'aud':audience,'sub':'fixture-user','iat':now,'exp':now+120,
        'typ':'Bearer','azp':client,'scope':scope,'preferred_username':'maintenance-owner'},key,
        algorithm='RS256',headers={'kid':'test-key'})


def fixture_payload(result):
    """Decode the fixture's JSON object in either valid MCP representation.
    Never treat a child error, malformed content or different payload as success.
    Fixture data is synthetic, so a failed assertion may safely display it.
    """
    assert result.get('ok') is True and result.get('isError') is False, ('child invocation failed',result)
    structured=result.get('structuredContent')
    if structured is not None:
        assert isinstance(structured,dict), ('invalid structuredContent',result)
        return structured
    content=result.get('content')
    assert isinstance(content,list) and len(content)==1, ('expected one fixture JSON object',result)
    assert isinstance(content[0],dict) and content[0].get('type')=='text', ('expected JSON text',result)
    payload=json.loads(content[0]['text'])
    assert isinstance(payload,dict), ('expected fixture JSON object',result)
    return payload


async def test_parent(port,host,auth,bad_auth,registry_path):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    base=f'http://127.0.0.1:{port}/mcp'
    headers={'Host':host,'Authorization':'Bearer '+auth}
    async with httpx.AsyncClient(trust_env=False) as c:
        for value in (None,bad_auth):
            h={'Host':host}
            if value:h['Authorization']='Bearer '+value
            r=await c.post(base,headers=h,json={'jsonrpc':'2.0','id':1,'method':'initialize','params':{}})
            assert r.status_code==401,('invalid bearer accepted',r.status_code)
        print('PASS: unauthenticated and cross-audience requests rejected')
    async with httpx.AsyncClient(headers=headers,trust_env=False,follow_redirects=False) as c:
        async with streamable_http_client(base,http_client=c) as (read,write,_):
            async with ClientSession(read,write) as session:
                init=await session.initialize();print('Parent protocol:',init.protocolVersion)
                listing=await session.list_tools(); tools={x.name:x for x in listing.tools}
                expected={'search_mcps','discover_mcp_tools','describe_mcp_tool','check_mcp_health','refresh_mcp_registry',
                    'list_mcp_dependencies','register_external_mcp','unregister_external_mcp','authorize_mcp_tools',
                    'revoke_mcp_tools','invoke_mcp_read_tool','invoke_mcp_tool','list_mcp_versions','export_mcp_source','export_mcp_bundle','import_mcp_bundle','rebuild_mcp_source'}
                assert expected<=tools.keys(),expected-tools.keys()
                assert tools['invoke_mcp_tool'].annotations.readOnlyHint is False
                assert tools['authorize_mcp_tools'].annotations.readOnlyHint is False
                assert tools['invoke_mcp_read_tool'].annotations.readOnlyHint is True
                print('PASS: parent registry tools and separate action annotations')
                async def call(name,args,fail=False):
                    r=await session.call_tool(name,args)
                    if fail:
                        assert r.isError,(name,'expected rejection',r)
                        return None
                    assert not r.isError,(name,r)
                    return r.structuredContent if r.structuredContent is not None else json.loads(r.content[0].text)
                # Archived disposable fixture source, no production data or secrets.
                versions=await call('list_mcp_versions',{'name':'source-fixture'})
                assert len(versions['versions'])==1 and versions['versions'][0]['source_available']
                rev=versions['versions'][0]['revision']
                args={'name':'source-fixture','revision':rev}
                receipt=await call('export_mcp_source',args)
                path=receipt['url'].split(host,1)[1]
                # No OAuth token required for an authorized short-lived bearer link.
                async with httpx.AsyncClient(trust_env=False,headers={'Host':host}) as dl:
                    response=await dl.get(f'http://127.0.0.1:{port}'+path)
                    assert response.status_code==200 and response.headers['Cache-Control']=='private, no-store'
                    assert hashlib.sha256(response.content).hexdigest()==receipt['sha256']
                    assert response.headers['X-Content-SHA256']==receipt['sha256']
                    ranged=await dl.get(f'http://127.0.0.1:{port}'+path,headers={'Range':'bytes=0-31'})
                    assert ranged.status_code==206 and ranged.content==response.content[:32]
                    head=await dl.head(f'http://127.0.0.1:{port}'+path)
                    assert head.status_code==200 and int(head.headers['Content-Length'])==len(response.content)
                    invalid=await dl.get(f'http://127.0.0.1:{port}'+path.rsplit('/',1)[0]+'/'+'x'*43)
                    assert invalid.status_code==404
                    wronghost=await dl.get(f'http://127.0.0.1:{port}'+path,headers={'Host':'mcp-fixture.registry-test.invalid'})
                    assert wronghost.status_code==404
                    # An unexpired token from another audience cannot mint a download.
                    rpc={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'export_mcp_source','arguments':args}}
                    for h in ({'Host':host},{'Host':host,'Authorization':'Bearer '+bad_auth}):
                        assert (await dl.post(base,headers=h,json=rpc)).status_code==401
                    bundle_job=await call('export_mcp_bundle',{**args,'include_image':False})
                    for attempt in range(100):
                        result=await call('job_status',{'job_id':bundle_job['job_id']})
                        if result['status'] not in ('queued','running'):break
                        await asyncio.sleep(.1)
                    assert result['status']=='succeeded',result.get('error')
                    r=result['result'];bundle=await dl.get(f'http://127.0.0.1:{port}'+r['url'].split(host,1)[1])
                    assert bundle.status_code==200 and hashlib.sha256(bundle.content).hexdigest()==r['sha256']
                    import io
                    with zipfile.ZipFile(io.BytesIO(bundle.content)) as z:
                        assert set(z.namelist())=={'manifest.json','source.zip'}
                        assert z.read('source.zip')==response.content
                print('PASS: authenticated source/bundle export, HTTP download, SHA-256, range/HEAD, bad token/host rejection')
                result=await call('search_mcps',{'query':'fixture'})
                assert [x['name'] for x in result['mcps']]==['fixture']
                d=await call('discover_mcp_tools',{'name':'fixture'})
                defs={x['name']:x for x in d['tools']}; assert set(defs)=={'ping','increment'}
                assert all(x['approved_mode'] is None for x in defs.values())
                args={'name':'fixture','tool_name':'ping','arguments':{'message':'hello'}}
                await call('invoke_mcp_read_tool',args,True)
                wrong={'name':'fixture','revision':d['revision'],'approvals':[{
                    'tool_name':'increment','fingerprint':defs['increment']['fingerprint'],'mode':'read'}]}
                await call('authorize_mcp_tools',wrong,True)
                await call('authorize_mcp_tools',{'name':'fixture','revision':d['revision'],
                    'approvals':[{'tool_name':n,'fingerprint':defs[n]['fingerprint'],
                                  'mode':'read' if n=='ping' else 'action'} for n in defs]})
                print('PASS: deny by default, explicit per-tool grants, write cannot become read')
                # Fresh handshake/schema validation and actual tool invocation through parent.
                a=await call('invoke_mcp_read_tool',args)
                assert fixture_payload(a)=={'message':'hello','counter':0},a
                await call('invoke_mcp_read_tool',{'name':'fixture','tool_name':'increment','arguments':{'amount':1}},True)
                await call('invoke_mcp_tool',{'name':'fixture','tool_name':'increment','arguments':{'amount':'bad'}},True)
                b=await call('invoke_mcp_tool',{'name':'fixture','tool_name':'increment','arguments':{'amount':3}})
                assert fixture_payload(b)=={'counter':3},b
                a=await call('invoke_mcp_read_tool',args)
                assert fixture_payload(a)=={'message':'hello','counter':3},a
                print('PASS: genuine delegated read + action + argument validation')
                # Simulate reviewed deployment changing the active revision; no production service.
                reg=json.loads(registry_path.read_text());reg['fixture']['active']['revision']='second-test-revision'
                atomic_json(registry_path,reg)
                await call('invoke_mcp_read_tool',args,True)
                d=await call('discover_mcp_tools',{'name':'fixture'})
                assert all(x['approved_mode'] is None for x in d['tools'])
                await call('authorize_mcp_tools',{'name':'fixture','revision':d['revision'],'approvals':[{
                    'tool_name':'ping','fingerprint':next(x['fingerprint'] for x in d['tools'] if x['name']=='ping'),'mode':'read'}]})
                await call('revoke_mcp_tools',{'name':'fixture','tool_names':['ping']})
                await call('invoke_mcp_read_tool',args,True)
                print('PASS: revision changes invalidate grants; explicit revocation works')


def main():
    import importlib.metadata
    from mcp.server.fastmcp import FastMCP
    from mcp.server.transport_security import TransportSecuritySettings
    from mcp.types import ToolAnnotations
    print('MCP SDK:',importlib.metadata.version('mcp'),flush=True)
    key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    jwk=json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()));jwk['kid']='test-key';jwk['alg']='RS256';jwk['use']='sig'
    identity=FastAPI()
    @identity.get('/realms/maintenance/protocol/openid-connect/certs')
    def jwks():return {'keys':[jwk]}
    host='maintenance.registry-test.invalid';child_host='mcp-fixture.registry-test.invalid'
    issuer='https://auth.registry-test.invalid/realms/maintenance'
    child=FastMCP('Fixture',stateless_http=True,json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
            allowed_hosts=[child_host],allowed_origins=[]))
    state={'counter':0}
    @child.tool(annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False))
    def ping(message:str)->dict:return {'message':message,'counter':state['counter']}
    @child.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=True,openWorldHint=False))
    def increment(amount:int)->dict:
        state['counter']+=amount;return {'counter':state['counter']}
    child_app=child.streamable_http_app()
    with tempfile.TemporaryDirectory(prefix='usm-registry-fixture-') as tmp,running(identity) as ip,running(child_app) as cp:
        data=Path(tmp);config=data/'config.json';config.write_text('{"version":1,"external":{},"dependencies":{}}')
        os.environ.update(MAINT_HOST=host,FACTORY_ZONE='registry-test.invalid',MAINT_ISSUER=issuer,
            MAINT_KC_LOCAL=f'http://127.0.0.1:{ip}',FACTORY_STATE=str(data/'state'),
            FACTORY_PROVISIONER_SECRET='fixture-not-a-secret',CHATGPT_CALLBACK='https://chatgpt.com/connector_platform_oauth_redirect')
        # Do not let FastMCP discover the operator checkout's private .env.
        os.chdir(data)
        from maintenance import server
        # No Podman, production auth, secret, or existing app is used.
        server.FACTORY.reconcile=lambda:None
        server.FACTORY.cgroup_delegate=None
        # Operator fixture explicitly supplies a real source ZIP to the same SourceStore.
        from maintenance.factory import safe_extract
        archive=data/'source.zip'
        with zipfile.ZipFile(archive,'w') as z:z.writestr('Dockerfile','FROM scratch\n')
        server.FACTORY.sources.capture('source-fixture','a'*16,archive,8000,False,False,
            lambda a:safe_extract(a,data/'build-fixture'))
        server.FACTORY.save({'fixture':{'published':True,'active':{'revision':'first-test-revision','local_port':cp,
            'probe':{'tools':['ping','increment']}}}})
        server.REGISTRY=MCPRegistry(server.FACTORY,config)
        with running(server.app) as pp:
            asyncio.run(test_parent(pp,host,token(key,issuer,'https://'+host+'/mcp'),
                token(key,issuer,'https://wrong.registry-test.invalid/mcp'),server.FACTORY.registry_path))
    print('REGISTRY REAL MCP FIXTURE PASS')

if __name__=='__main__':main()
