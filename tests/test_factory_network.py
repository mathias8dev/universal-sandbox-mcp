import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import subprocess
import httpx
import pytest
from maintenance.factory import Factory,network_mode,NETWORK_PROBE_IMAGE
from maintenance import factory
from test_maintenance import mocked_factory,archive

ROOT=Path(__file__).resolve().parents[1]

def load_script():
    spec=importlib.util.spec_from_file_location('fixture_network_registry',ROOT/'scripts/verify-registry.py')
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m

@pytest.mark.parametrize('version',['podman version 4.9.4','podman version 5.7.0','podman version 5.8.2-dev'])
def test_older_podman_uses_direct_slirp(version):
    assert network_mode(version)=='slirp4netns:allow_host_loopback=false'

@pytest.mark.parametrize('version',['podman version 6.0.0','podman version 7.0.0'])
def test_newer_podman_uses_direct_pasta(version):
    assert network_mode(version)=='pasta:-T,none,-U,none'

@pytest.mark.parametrize('version',['','podman version 3.4.4','docker version 29.0.0'])
def test_unsupported_version(version):
    with pytest.raises(RuntimeError):network_mode(version)


def test_failed_network_preflight_prevents_build(tmp_path,monkeypatch):
    f,calls=mocked_factory(tmp_path,monkeypatch)
    def fail(*a,**k): raise RuntimeError('network preflight failed')
    monkeypatch.setattr(f,'probe_network',fail)
    with pytest.raises(RuntimeError,match='preflight failed'):
        f.deploy('audio',archive(tmp_path/'a.zip'),8000,tmp_path/'build.log')
    assert not any(c[0] in ('build','run','stop','rm','rmi') for c in calls)
    assert f.registry()=={}


def test_legacy_named_network_cleanup_only_when_retiring_old_revision(tmp_path,monkeypatch):
    f,calls=mocked_factory(tmp_path,monkeypatch)
    z=archive(tmp_path/'a.zip');log=tmp_path/'build.log'
    a=f.deploy('audio',z,8000,log);f.deploy('audio',z,8000,log)
    data=f.registry();data['audio']['previous']['network']='usm-net-audio-legacy';f.fake_podman.networks.add('usm-net-audio-legacy');f.save(data)
    calls.clear();f.deploy('audio',z,8000,log)
    assert [c for c in calls if c[:2]==['network','rm']]==[['network','rm','usm-net-audio-legacy']]
    assert f.lookup('audio')['network'] is None


@pytest.mark.parametrize('gpu',[False,True])
def test_network_probe_exercises_loopback_and_gpu(tmp_path,monkeypatch,gpu):
    f=Factory(tmp_path/'state','example.test',None,gpu_policy={'enabled':True})
    calls=[];receipt={}
    def podman(args,log=None,check=True):
        calls.append(args)
        if args[0]=='info':out='true\n'
        elif args[0]=='run':receipt['nonce']=args[-1];out='container-id\n'
        elif args[0]=='port':out='127.0.0.1:49123\n'
        elif args[0]=='exec':out='NVIDIA RTX, 8192\n' if args[2]=='nvidia-smi' else 'HTTPS PASS\n'
        else:out=''
        return SimpleNamespace(stdout=out,stderr='',returncode=0)
    monkeypatch.setattr(f,'podman',podman)
    real_client=httpx.Client
    def reply(req):
        assert str(req.url)=='http://127.0.0.1:49123/'
        return httpx.Response(200,text=receipt['nonce'])
    monkeypatch.setattr(factory.httpx,'Client',lambda **kw:real_client(transport=httpx.MockTransport(reply),**kw))
    result=f.probe_network('slirp4netns:allow_host_loopback=false',gpu=gpu,egress=True)
    assert result['loopback_http'] and result['huggingface_https'] and result['rootless']
    run=next(c for c in calls if c[0]=='run')
    assert NETWORK_PROBE_IMAGE in run and '--network=slirp4netns:allow_host_loopback=false' in run
    assert '127.0.0.1::8000/tcp' in run and '--privileged' not in run and '--cap-drop=ALL' in run
    assert ('--device' in run)==gpu and ('gpu' in result)==gpu
    assert calls[-1]==['rm','-f',run[run.index('--name')+1]]


def test_failed_launch_only_removes_disposable_probe(tmp_path,monkeypatch):
    f=Factory(tmp_path/'state','example.test',None);calls=[]
    def podman(args,log=None,check=True):
        calls.append(args)
        if args[0]=='run':raise subprocess.CalledProcessError(126,args)
        return SimpleNamespace(stdout='true\n',stderr='',returncode=0)
    monkeypatch.setattr(f,'podman',podman)
    with pytest.raises(subprocess.CalledProcessError):f.probe_network('slirp4netns:allow_host_loopback=false')
    run=calls[1];assert calls[2]==['rm','-f',run[run.index('--name')+1]]


@pytest.mark.parametrize('structured',[True,False])
def test_fixture_result_accepts_real_mcp_representations(structured):
    decode=load_script().fixture_payload;expected={'message':'hello','counter':0}
    r={'ok':True,'isError':False,'structuredContent':expected if structured else None,
       'content':[{'type':'text','text':json.dumps(expected)}]}
    assert decode(r)==expected


@pytest.mark.parametrize('change',[{'ok':False},{'isError':True},{'structuredContent':[]},
    {'content':[]},{'content':[{'type':'image','data':'x'}]},
    {'content':[{'type':'text','text':'not JSON'}]},{'content':[{'type':'text','text':'[]'}]},
    {'content':[{'type':'text','text':'{}'},{'type':'text','text':'{}'}]}])
def test_fixture_result_still_rejects_errors_and_malformed_content(change):
    decode=load_script().fixture_payload
    with pytest.raises((AssertionError,ValueError)):
        decode({'ok':True,'isError':False,'structuredContent':None,'content':[{'type':'text','text':'{}'}],**change})
