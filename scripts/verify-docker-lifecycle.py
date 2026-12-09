#!/usr/bin/env python3
"""Real default Docker lifecycle fixture, no production data, no OAuth changes."""
from __future__ import annotations
import argparse,hashlib,json,os,secrets,sys,tempfile,zipfile
from pathlib import Path
from types import SimpleNamespace
import httpx
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from maintenance.docker_backend import DockerFactory,SOCKET
from maintenance.factory import NETWORK_PROBE_IMAGE
from maintenance import factory as fm

APP=r'''import json
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
p=Path('/data/marker')
if not p.exists():p.write_text('persistent-fixture')
class H(BaseHTTPRequestHandler):
 def do_POST(self):
  if self.path!='/mcp': self.send_error(404);return
  r=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
  m=r['method']
  if m=='notifications/initialized':self.send_response(202);self.end_headers();return
  if m=='initialize':result={'protocolVersion':'2025-03-26','capabilities':{'tools':{}},'serverInfo':{'name':'docker-fixture','version':'1'}}
  elif m=='tools/list':result={'tools':[{'name':'read','description':'Read fixture state','inputSchema':{'type':'object'}}]}
  elif m=='tools/call':result={'content':[{'type':'text','text':p.read_text()}]}
  else:self.send_error(400);return
  b=json.dumps({'jsonrpc':'2.0','id':r['id'],'result':result}).encode()
  self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(b)));self.end_headers();self.wfile.write(b)
HTTPServer(('0.0.0.0',8000),H).serve_forever()
'''
def archive(path,version=1,broken=False):
    df=f'FROM {NETWORK_PROBE_IMAGE}\nRUN mkdir /data && chown 10001:10001 /data\nCOPY fixture.py /fixture.py\nUSER 10001:10001\nLABEL usm.fixture.version="{version}"\n'
    df+=('CMD ["python","-c","print(\'intentional-failure-fixture\'); raise SystemExit(7)"]\n' if broken else 'CMD ["python","-u","/fixture.py"]\n')
    with zipfile.ZipFile(path,'w') as z:z.writestr('Dockerfile',df);z.writestr('fixture.py',APP)
    return path
def read(record):
    r=httpx.post(f"http://127.0.0.1:{record['local_port']}/mcp",json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'read','arguments':{}}},timeout=5,trust_env=False)
    r.raise_for_status()
    return r.json()['result']['content'][0]['text']
def main():
    a=argparse.ArgumentParser(description=__doc__);a.add_argument('--socket',default=SOCKET);a.add_argument('--state',required=True);a.add_argument('--name',required=True);a.add_argument('--settings',required=True);args=a.parse_args()
    state=Path(args.state);cfg=json.loads(Path(args.settings).read_text())
    f=DockerFactory(state,'fixture.invalid',SimpleNamespace(provision=lambda n,r:{'client_id':'fixture-'+n,'client_secret':'fixture-only'}),cfg['settings'],broker_socket=args.socket)
    f.public_check=lambda n:{'verified':False,'note':'isolated fixture'}
    name=args.name
    print('Real Docker network & limits:',f.probe_network(f.network_mode()),flush=True)
    original=f.probe_network;result=original(f.network_mode())
    f.probe_network=lambda selected,**kw:result if not kw.get('gpu') else original(selected,**kw)
    real_probe=fm.probe;fm.probe=lambda p,h:real_probe(p,h,wait=6)
    with tempfile.TemporaryDirectory(dir=state) as d:
        d=Path(d);log=state/'fixture.log'
        a1=archive(d/'a.zip');a2=archive(d/'b.zip',2);bad=archive(d/'bad.zip',3,True)
        try:
            first=f.deploy(name,a1,8000,log,persistent_data=True)
            assert read(first['active'])=='persistent-fixture'
            second=f.deploy(name,a2,8000,log,persistent_data=True)
            assert read(second['active'])=='persistent-fixture'
            assert second['previous']['revision']==first['active']['revision']
            rev=second['active']['revision']
            receipt=f.export_bundle(name,rev,'https://maintenance.fixture.invalid',include_image=True,log=log)
            path,_=f.sources.resolve_export(*receipt['url'].rsplit('/',2)[-2:])
            with path.open('rb') as src:assert hashlib.file_digest(src,'sha256').hexdigest()==receipt['sha256']
            with zipfile.ZipFile(path) as z:assert set(z.namelist())=={'source.zip','manifest.json','image.oci.tar'}
            print('DOCKER SOURCE + OCI EXPORT PASS',flush=True)
            try:f.deploy(name,bad,8000,log,persistent_data=True)
            except Exception:
                assert 'intentional-failure-fixture' in log.read_text(errors='replace')
                assert read(f.lookup(name))=='persistent-fixture'
                assert f.lookup(name)['revision']==rev
                assert not f.tx_path(name).exists()
            else:raise AssertionError('Broken deployment published')
            rolled=f.rollback(name);assert rolled['active']['revision']==first['active']['revision'];assert read(rolled['active'])=='persistent-fixture'
            f.stop(name);assert not f.lookup(name)
            assert read(f.start(name)['active'])=='persistent-fixture'
            imported=f.import_bundle(name,path,log);assert read(imported['active'])=='persistent-fixture'
            rebuilt=f.rebuild_source(name,rev,log);assert read(rebuilt['active'])=='persistent-fixture'
            print('DOCKER DEPLOY, FAILED RECOVERY, ROLLBACK, STOP/START, IMPORT, REBUILD PASS',flush=True)
        except Exception:
            if log.exists():print(log.read_text(errors='replace')[-12000:],file=sys.stderr)
            raise
        finally:fm.probe=real_probe
    print(json.dumps({'name':name,'active':f.lookup(name)},indent=2),flush=True)
if __name__=='__main__':main()
