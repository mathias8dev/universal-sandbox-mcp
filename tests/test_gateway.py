"""Run when gateway requirements are installed; exercises real MCP transport, not Keycloak."""
import importlib.util
from pathlib import Path
import pytest
from fastapi.testclient import TestClient


def test_gateway_protocol(monkeypatch):
    pytest.importorskip('mcp.server.fastmcp')
    for key,value in {'PUBLIC_BASE_URL':'https://sandbox.example.com','OIDC_ISSUER':'https://auth.example.com/realms/sandbox','OIDC_JWKS_URL':'http://keycloak/certs','ARTIFACT_SIGNING_KEY':'aa'*32,'RUNNER_TOKEN':'test-runner-token'}.items():
        monkeypatch.setenv(key,value)
    file=Path(__file__).resolve().parents[1]/'gateway/app.py'
    spec=importlib.util.spec_from_file_location('sandbox_gateway_test',file)
    module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    monkeypatch.setattr(module.VALIDATOR,'validate',lambda token:{'sub':'owner'})
    async def fake_call(operation,**args):return {'operation':operation,'command':args.get('command'),'stdout':{'data':'sandbox-ok'}}
    monkeypatch.setattr(module,'call',fake_call)
    with TestClient(module.app,base_url='https://sandbox.example.com') as client:
        init={'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'tests','version':'1'}}}
        headers={'Accept':'application/json, text/event-stream','MCP-Protocol-Version':'2025-06-18'}
        unauth=client.post('/mcp',json=init,headers=headers)
        assert unauth.status_code==401 and 'resource_metadata' in unauth.headers['www-authenticate']
        headers['Authorization']='Bearer mocked-test-token'
        response=client.post('/mcp',json=init,headers=headers)
        assert response.status_code==200 and 'result' in response.json(),response.text
        response=client.post('/mcp',json={'jsonrpc':'2.0','id':2,'method':'tools/list'},headers=headers)
        assert 'execute_command' in [t['name'] for t in response.json()['result']['tools']]
        response=client.post('/mcp',json={'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'execute_command','arguments':{'command':'printf sandbox-ok'}}},headers=headers)
        assert 'sandbox-ok' in response.text and not response.json()['result'].get('isError'),response.text
