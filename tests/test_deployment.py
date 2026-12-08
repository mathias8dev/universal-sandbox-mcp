import json, os, shutil, subprocess, sys
from pathlib import Path
import pytest, yaml
BASE=Path(__file__).resolve().parents[1]

def test_configuration(tmp_path):
    (tmp_path/'scripts').mkdir(); (tmp_path/'deploy').mkdir()
    shutil.copy(BASE/'scripts/setup.py',tmp_path/'scripts/setup.py')
    args=[sys.executable,str(tmp_path/'scripts/setup.py'),'--mcp-host','sandbox.example.com','--auth-host','auth.example.com']
    subprocess.run(args,check=True,capture_output=True)
    env=tmp_path/'.env'; assert env.stat().st_mode & 0o777==0o600
    values=dict(line.split('=',1) for line in env.read_text().splitlines())
    assert len(bytes.fromhex(values['ARTIFACT_SIGNING_KEY']))==32
    realm=json.loads((tmp_path/'deploy/realm.generated.json').read_text())
    assert realm['clients'][0]['attributes']['pkce.code.challenge.method']=='S256'
    assert realm['clientScopes'][0]['protocolMappers'][0]['config']['included.custom.audience']=='https://sandbox.example.com/mcp'
    assert realm['users'][0]['credentials'][0]['value']=='${OWNER_PASSWORD}'
    assert 'offline_access' in realm['users'][0]['realmRoles']
    assert 'basic' not in realm['clients'][0]['defaultClientScopes']
    assert [m for m in realm['clients'][0]['protocolMappers'] if m['name']=='usm-subject']==[{'name':'usm-subject','protocol':'openid-connect','protocolMapper':'oidc-sub-mapper','config':{'access.token.claim':'true','lightweight.claim':'true','introspection.token.claim':'true'}}]
    assert values['MCP_PORT']=='18765'
    assert subprocess.run(args,capture_output=True).returncode!=0

def test_compose_security():
    compose=yaml.safe_load((BASE/'compose.yml').read_text()); services=compose['services']
    assert 'ports' not in services['runner'] and 'ports' not in services['keycloak']
    assert not services['runner'].get('privileged',False)
    assert not any('docker.sock' in x for x in services['runner']['volumes'])
    assert 'ARTIFACT_SIGNING_KEY' not in services['runner']['environment']
    assert compose['networks']['control']['internal']
    assert set(services['runner']['networks']).isdisjoint(services['keycloak']['networks'])
