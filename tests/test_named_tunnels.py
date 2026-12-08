import importlib.util, json, subprocess, uuid
from pathlib import Path
import pytest
spec=importlib.util.spec_from_file_location('setup_named_tunnels',Path(__file__).resolve().parents[1]/'scripts/setup-named-tunnels.py')
cf=importlib.util.module_from_spec(spec); spec.loader.exec_module(cf)

HOSTS=('sandbox.example.com','auth-sandbox.example.com','maintenance-sandbox.example.com','auth-maintenance-sandbox.example.com','example.com')

def test_plan_and_ingress():
    plan=cf.route_plan(*HOSTS,True)
    assert plan['primary']==[(HOSTS[0],18765),(HOSTS[1],18766)]
    assert plan['maintenance'][-1]==('*.example.com',18775)
    config=cf.config_for('maintenance',str(uuid.uuid4()),plan['maintenance'])
    assert config['ingress'][-1]=={'service':'http_status:404'}
    assert config['ingress'][-2]['hostname']=='*.example.com'
    assert '/run/credentials/' in config['credentials-file']
    assert 'cert.pem' not in json.dumps(config)
    assert all(not host.startswith('*') for host,_ in cf.route_plan(*HOSTS,False)['maintenance'])

def test_wrong_zone_and_duplicate():
    with pytest.raises(ValueError): cf.route_plan(*HOSTS[:-1],'other.com',False)
    with pytest.raises(ValueError): cf.route_plan(HOSTS[0],HOSTS[0],*HOSTS[2:],False)

def test_list_create_and_reuse(tmp_path,monkeypatch):
    tunnel=cf.Cloudflare('/usr/bin/cloudflared',home=tmp_path); tunnel.home.mkdir()
    tunnel.cert.touch(); ident=str(uuid.uuid4()); name='test-tunnel'; calls=[]; records=[]
    def fake(*args,**kw):
        calls.append(args)
        if args[0]=='list': return subprocess.CompletedProcess(args,0,stdout=json.dumps(records or None))
        if args[0]=='create':
            records.append({'id':ident,'name':name,'deleted_at':None}); (tunnel.home/(ident+'.json')).write_text('{}')
        return subprocess.CompletedProcess(args,0)
    monkeypatch.setattr(tunnel,'call',fake)
    tunnel.login(); result=tunnel.tunnel(name)
    assert result[0]==ident
    assert tunnel.tunnel(name)==result
    assert calls.count(('create',name))==1
    tunnel.dns(ident,'*.example.com')
    assert calls[-1]==('route','dns',ident,'*.example.com')
    assert not any('--overwrite-dns' in command for command in calls)

def test_missing_credentials_is_not_recreated(tmp_path,monkeypatch):
    tunnel=cf.Cloudflare('/usr/bin/cloudflared',home=tmp_path); tunnel.home.mkdir()
    calls=[]
    def fake(*args,**kw):
        calls.append(args)
        return subprocess.CompletedProcess(args,0,stdout=json.dumps([{'name':'existing','id':str(uuid.uuid4())}]))
    monkeypatch.setattr(tunnel,'call',fake)
    with pytest.raises(RuntimeError,match='credentials are missing'): tunnel.tunnel('existing')
    assert len(calls)==1 and calls[0][0]=='list'

def test_unit_never_uses_account_cert():
    unit=cf.unit_for('/usr/bin/cloudflared')
    assert 'DynamicUser=yes' in unit and 'LoadCredential=tunnel.json:' in unit
    assert 'cert.pem' not in unit
    with pytest.raises(ValueError): cf.unit_for('/tmp/invalid\npath')


def test_custom_ports():
    plan=cf.route_plan(*HOSTS,True,(20001,20002,20003,20004))
    assert plan['primary'][0][1]==20001 and plan['maintenance'][-1][1]==20003
    with pytest.raises(ValueError): cf.route_plan(*HOSTS,True,(20001,20002,20001,20004))
