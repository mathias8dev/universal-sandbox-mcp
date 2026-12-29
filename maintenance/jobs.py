from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import codecs, logging
import time, secrets, json, threading
from .factory import atomic_json

class Jobs:
    def __init__(self,state):
        self.state=Path(state); self.state.mkdir(mode=0o700,parents=True,exist_ok=True); self.lock=threading.RLock()
        self.pool=ThreadPoolExecutor(max_workers=2)
        for p in self.state.glob('*.json'):
            try:
                r=json.loads(p.read_text())
                if not isinstance(r,dict) or not isinstance(r.get('status'),str):
                    raise ValueError("Invalid job status")
            except (ValueError,RecursionError,OSError) as exc:
                logging.warning("Cannot read maintenance job %s (%s)",p.stem,type(exc).__name__)
                continue
            if r.get('status') in ('queued','running'): r.update(status='interrupted',error='Maintenance service restarted'); atomic_json(p,r)
    def submit(self,kind,fn):
        job=secrets.token_hex(16); p=self.state/(job+'.json'); log=self.state/(job+'.log')
        r={'job_id':job,'kind':kind,'status':'queued','created_at':time.time()}; atomic_json(p,r); log.touch(mode=0o600)
        def run():
            r.update(status='running',started_at=time.time()); atomic_json(p,r)
            try:
                result = fn(log)
                if isinstance(result, dict) and result.get("ok") is False:
                    reason = "Operation failed and was rolled back" if result.get("rolled_back") else "Operation failed"
                    r.update(status="failed", result=result, error=reason)
                else:
                    r.update(status="succeeded", result=result)
            except Exception as e: r.update(status='failed',error=str(e))
            finally: r['finished_at']=time.time(); atomic_json(p,r)
        self.pool.submit(run); return {'job_id':job,'status':'queued'}
    def get(self,job,offset=0,limit=65536):
        if not isinstance(job,str) or len(job)!=32 or any(c not in '0123456789abcdef' for c in job): raise ValueError('Invalid job ID')
        if type(offset) is not int or offset<0 or type(limit) is not int or not 1<=limit<=1048576: raise ValueError('Invalid log pagination')
        r=json.loads((self.state/(job+'.json')).read_text())
        with (self.state/(job+'.log')).open('rb') as f:
            f.seek(offset)
            data=f.read(limit)
            _, consumed=codecs.utf_8_decode(data, 'replace', False)
            if data and not consumed:
                for _ in range(4-len(data)):
                    data+=f.read(1)
                    _, consumed=codecs.utf_8_decode(data, 'replace', False)
                    if consumed:
                        break
            size=f.seek(0,2)
            if offset+len(data)<size and consumed:
                data=data[:consumed]
            r.update(log=data.decode(errors='replace'),next_offset=offset+len(data),log_size=size)
        return r
