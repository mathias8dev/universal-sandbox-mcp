import importlib.util
import json
from pathlib import Path
import pytest

SPEC = importlib.util.spec_from_file_location('check_mcp_oauth', Path(__file__).resolve().parents[1] / 'scripts/check-mcp-oauth.py')
mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mod)


def test_endpoint_must_match_issuer():
    issuer = 'https://auth.example.com/realms/sandbox'
    assert mod.safe_url(issuer, issuer+'/protocol/openid-connect/token')
    for url in ('http://auth.example.com/realms/sandbox/token', 'https://example.net/realms/sandbox/token', 'https://auth.example.com/realms/other/token'):
        with pytest.raises(mod.CheckError):
            mod.safe_url(issuer, url)


def test_protocol_discovery(monkeypatch, capsys):
    calls=[]
    def fake_http(url, *, payload, headers):
        calls.append((payload, dict(headers)))
        h={'Content-Type':'application/json'}
        if payload['method']=='initialize':
            return 200,{**h,'MCP-Session-Id':'test-session'},json.dumps({'result':{'protocolVersion':'2025-06-18'}}).encode()
        if payload['method']=='notifications/initialized':
            return 202,h,b''
        if payload.get('params',{}).get('cursor')=='next':
            return 200,h,b'{"result":{"tools":[{"name":"system_info"}]}}'
        return 200,h,b'{"result":{"tools":[{"name":"list_files"}],"nextCursor":"next"}}'
    monkeypatch.setattr(mod,'http',fake_http)
    mod.protocol('https://sandbox.example.com/mcp','secret-test-token',label='Test',extra_headers={},expected_tool='system_info')
    assert [p['method'] for p,h in calls]==['initialize','notifications/initialized','tools/list','tools/list']
    assert calls[-1][1]['MCP-Session-Id']=='test-session'
    output=capsys.readouterr().out
    assert 'Tools discovered: 2' in output
    assert 'secret-test-token' not in output


def test_unauthorized_not_leak_body(capsys):
    with pytest.raises(mod.CheckError):
        mod.require_json(401,{},b'{"error":"invalid_token","detail":"sensitive"}','initialize')
    assert 'sensitive' not in capsys.readouterr().out


def test_sse():
    assert mod.parse_json(b'event: message\ndata: {"id":2,"result":{"tools":[]}}\n\n', {'Content-Type':'text/event-stream'})['id']==2


def test_callback_cleanup_even_if_exchange_fails(monkeypatch):
    class KC:
        uris=['https://chatgpt.com/callback']
        def one(self,*args): return {'id':'client','redirectUris':list(self.uris)}
        def get(self,*args): return {'redirectUris':list(self.uris)}
        def cli(self,verb,path,flag,value): self.uris=json.loads(value.split('=',1)[1])
    class Server:
        server_port=12345
        result={'code':'secret-code'}
        def __enter__(self): return self
        def __exit__(self,*args): pass
    kc=KC()
    monkeypatch.setattr(mod,'callback_server',lambda state:Server())
    monkeypatch.setattr(mod,'http',lambda *a,**k:(401,{},b'{"error":"invalid_client"}'))
    issuer='https://auth.example.com/realms/sandbox'
    with pytest.raises(mod.CheckError):
        mod.obtain_token(kc,{'authorization_endpoint':issuer+'/authorize','token_endpoint':issuer+'/token'},issuer=issuer,resource='https://sandbox.example.com/mcp',client_id='sandbox-chatgpt',scope='sandbox:execute',secret='secret',offline=False)
    assert kc.uris==['https://chatgpt.com/callback']

@pytest.mark.parametrize('missing',['sub','iat'])
def test_claim_diagnostic_distinguishes_subject_and_timestamp(missing,capsys):
    import time
    claims={'iss':'https://auth.example.com/realms/sandbox','aud':'https://sandbox.example.com/mcp','azp':'sandbox-chatgpt','preferred_username':'sandbox-owner','scope':'sandbox:execute','typ':'Bearer','exp':int(time.time())+60,'iat':int(time.time()),'sub':'owner'}
    del claims[missing]
    token='header.'+mod.b64(json.dumps(claims).encode())+'.signature'
    checks=mod.jwt_diagnostics(token,issuer=claims['iss'],resource=claims['aud'],client_id=claims['azp'],owner=claims['preferred_username'],scope=claims['scope'])
    assert checks[missing] is False and checks['sub' if missing=='iat' else 'iat'] is True
    out=capsys.readouterr().out
    assert missing+': MISMATCH' in out and token not in out
