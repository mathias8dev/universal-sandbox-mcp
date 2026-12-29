"""Execution engine. Runs in the dedicated execution container or virtual machine."""
from __future__ import annotations
import codecs, hashlib, logging
import base64, json, os, re, shutil, signal, subprocess, threading, time, uuid
from pathlib import Path

ROOT = Path(os.environ.get('SANDBOX_WORKSPACE', '/workspace')).resolve()
STATE = Path(os.environ.get('SANDBOX_STATE', '/var/lib/sandbox')).resolve()
JOBS = STATE / 'jobs'
for directory in (ROOT, JOBS): directory.mkdir(parents=True, exist_ok=True)
LOCK = threading.RLock()
PROCESSES: dict[str, subprocess.Popen] = {}
def setting(name: str, default: int = 0) -> int:
    value = int(os.environ.get(name, str(default)))
    if value < 0: raise ValueError(f'{name} must be >= 0')
    return value

MAX_RETURN = setting('MAX_TOOL_BYTES')
MAX_INITIAL_WAIT = setting('MAX_INITIAL_WAIT')
MAX_LIST_ITEMS = setting('MAX_LIST_ITEMS')
TMUX_HISTORY = setting('TMUX_HISTORY_LIMIT', 100000)
TMUX_TIMEOUT = setting('TMUX_TIMEOUT') or None

def bounded(value: int, maximum: int) -> int:
    """Zero requests all; a zero maximum disables the application ceiling."""
    if value < 0: raise ValueError('limit must be >= 0')
    return min(value, maximum) if value and maximum else value or maximum



def path_for(value: str = '.') -> Path:
    p = Path(value)
    p = (p if p.is_absolute() else ROOT / p).resolve()
    if not p.is_relative_to(ROOT):
        raise ValueError('File tools accept paths inside /workspace only; shell commands run inside the sandbox.')
    return p


def relative(p: Path) -> str:
    return str(p.relative_to(ROOT))


def cwd_for(value: str) -> Path:
    # The terminal may deliberately work anywhere inside the execution container.
    p = Path(value)
    p = (p if p.is_absolute() else ROOT / p).resolve()
    if not p.is_dir(): raise ValueError('Working directory does not exist')
    return p


def job_dir(job_id: str) -> Path:
    if not re.fullmatch(r'[0-9a-f]{32}', job_id): raise ValueError('Invalid job ID')
    d = JOBS / job_id
    if not d.is_dir(): raise FileNotFoundError(job_id)
    return d


def store(d: Path, data: dict) -> None:
    tmp = d / ('status-' + uuid.uuid4().hex + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    os.replace(tmp, d / 'status.json')


def status(d: Path) -> dict:
    return json.loads((d / 'status.json').read_text())


def saved_jobs():
    for d in JOBS.iterdir():
        if not (d / 'status.json').is_file():
            continue
        try:
            record = status(d)
            if (not isinstance(record,dict) or not isinstance(record.get('state','unknown'),str)
                    or not isinstance(record.get('started_at'), (int, float))):
                raise ValueError('Invalid job status')
        except (ValueError, RecursionError, OSError) as exc:
            logging.warning('Cannot read job %s (%s)',d.name,type(exc).__name__)
            continue
        yield d,record


def recover() -> None:
    # A container/service restart cannot resume previous subprocesses.
    for d, s in saved_jobs():
        if s.get('state') in ('running', 'cancelling'):
            s.update(state='interrupted', finished_at=time.time())
            store(d, s)


def _wait(d: Path, p: subprocess.Popen) -> None:
    rc = p.wait()
    with LOCK:
        s = status(d)
        s.update(state='cancelled' if s['state'] == 'cancelling' else ('succeeded' if rc == 0 else 'failed'), exit_code=rc, finished_at=time.time())
        store(d, s)
        PROCESSES.pop(d.name, None)


def start(command: str, cwd: str = '.', env: dict[str, str] | None = None) -> dict:
    if not command.strip(): raise ValueError('Command is empty')
    workdir = cwd_for(cwd)
    d = JOBS / uuid.uuid4().hex
    d.mkdir()
    s = dict(job_id=d.name, state='running', command=command, cwd=str(workdir), started_at=time.time(), exit_code=None)
    # No gateway credentials are injected into the execution container.
    child_env = dict(os.environ, TERM='xterm-256color', PYTHONUNBUFFERED='1')
    child_env.pop('RUNNER_TOKEN', None)
    child_env.update(env or {})
    with LOCK:
        with (d / 'stdout').open('wb') as out, (d / 'stderr').open('wb') as err:
            p = subprocess.Popen(['/bin/bash', '-c', command], cwd=workdir, env=child_env,
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True)
        PROCESSES[d.name] = p
        s['pid'] = p.pid
        store(d, s)
        threading.Thread(target=_wait, args=(d, p), daemon=True).start()
    return s


def read_chunk(p: Path, offset: int = 0, limit: int = 16384, encoding: str = 'text') -> dict:
    if offset < 0: raise ValueError('offset must be >= 0')
    limit = bounded(limit, MAX_RETURN)
    with p.open('rb') as f:
        f.seek(offset)
        raw = f.read(limit if limit else -1)
        size = os.fstat(f.fileno()).st_size
        if encoding == 'text' and offset+len(raw)<size:
            # Leave a split code point for the next page. If it is the first
            # character, finish it now so even a one-byte page makes progress.
            _, consumed = codecs.utf_8_decode(raw, 'replace', False)
            if consumed:
                raw = raw[:consumed]
            elif raw:
                for _ in range(4-len(raw)):
                    raw += f.read(1)
                    _, consumed=codecs.utf_8_decode(raw, 'replace', False)
                    if consumed:
                        raw=raw[:consumed]
                        break
    if encoding not in ('text', 'base64'): raise ValueError('Unsupported encoding')
    return dict(data=raw.decode('utf-8', errors='replace') if encoding == 'text' else base64.b64encode(raw).decode(),
                encoding=encoding, offset=offset, next_offset=offset+len(raw), size=size, eof=offset+len(raw)>=size)


def get(job_id: str, stdout_offset: int = 0, stderr_offset: int = 0, limit: int = 16384) -> dict:
    d = job_dir(job_id)
    return dict(status(d), stdout=read_chunk(d/'stdout', stdout_offset, limit), stderr=read_chunk(d/'stderr', stderr_offset, limit))


def execute(command: str, cwd: str = '.', wait_seconds: float = 5, env: dict | None = None) -> dict:
    s = start(command, cwd, env)
    wait = max(wait_seconds, 0)
    if MAX_INITIAL_WAIT: wait = min(wait, MAX_INITIAL_WAIT)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if status(job_dir(s['job_id']))['state'] != 'running': break
        time.sleep(.05)
    return get(s['job_id'])


def cancel(job_id: str) -> dict:
    d = job_dir(job_id)
    with LOCK:
        s = status(d)
        p = PROCESSES.get(job_id)
        if s['state'] != 'running' or p is None: return s
        if p.poll() is not None: return s
        s['state'] = 'cancelling'; store(d, s)
        try: os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError: pass
    def escalate():
        time.sleep(3)
        with LOCK:
            if PROCESSES.get(job_id) is p and p.poll() is None:
                try: os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError: pass
    threading.Thread(target=escalate, daemon=True).start()
    return s


def list_jobs(limit: int = 30, offset: int = 0) -> list[dict]:
    if offset < 0: raise ValueError('offset must be >= 0')
    count = bounded(limit, MAX_LIST_ITEMS)
    return sorted((s for _,s in saved_jobs()), key=lambda x:x['started_at'], reverse=True)[offset:offset+count if count else None]


def tmux(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(['tmux','-L','universal-sandbox', *args], capture_output=True, text=True, check=check, timeout=TMUX_TIMEOUT)


def terminal_id(value: str) -> str:
    if not re.fullmatch(r'sbx-[0-9a-f]{32}',value): raise ValueError('Invalid terminal ID')
    return value


def terminal_open(cwd: str = '.') -> dict:
    name = 'sbx-'+uuid.uuid4().hex
    tmux('start-server',';','set-option','-g','history-limit',str(TMUX_HISTORY),';','new-session','-d','-s',name,'-c',str(cwd_for(cwd)),'-x','120','-y','40','/bin/bash -i')
    return {'terminal_id':name}


def terminal_send(terminal_id_value: str, text: str, enter: bool = True) -> dict:
    name = terminal_id(terminal_id_value)
    # Use a buffer rather than interpreting user text as tmux key names.
    if text:
        buffer_name = 'b-'+uuid.uuid4().hex
        subprocess.run(['tmux','-L','universal-sandbox','load-buffer','-b',buffer_name,'-'],input=text.encode(),check=True,timeout=TMUX_TIMEOUT)
        tmux('paste-buffer','-p','-d','-b',buffer_name,'-t',name)
    if enter: tmux('send-keys','-t',name,'Enter')
    return {'terminal_id':name,'sent':True}


def terminal_key(terminal_id_value: str, key: str) -> dict:
    name = terminal_id(terminal_id_value)
    tmux('send-keys','-t',name,'--',key)
    return {'terminal_id':name,'sent':key}


def terminal_read(terminal_id_value: str, lines: int = 100, offset: int = 0, limit: int = 0) -> dict:
    name = terminal_id(terminal_id_value)
    if lines < 0 or offset < 0: raise ValueError('lines and offset must be >= 0')
    count = bounded(limit, MAX_RETURN)
    result = tmux('capture-pane','-p','-t',name,'-S',str(-lines) if lines else '-').stdout
    # Offsets are characters within this capture; the screen can change between calls.
    output = result[offset:offset+count if count else None]
    return {'terminal_id':name,'output':output,'offset':offset,'next_offset':offset+len(output),'total_chars':len(result),'truncated':offset+len(output)<len(result)}


def terminal_list() -> list[str]:
    result = tmux('list-sessions','-F','#{session_name}',check=False)
    return [s for s in result.stdout.splitlines() if s.startswith('sbx-')]


def terminal_close(terminal_id_value: str) -> dict:
    name = terminal_id(terminal_id_value)
    tmux('kill-session','-t',name)
    return {'closed':name}


def list_files(path: str = '.', offset: int = 0, limit: int = 200, revision: str | None = None) -> dict:
    p = path_for(path)
    def stamp():
        info = p.stat()
        return hashlib.sha256(repr((info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)).encode()).hexdigest()
    before = stamp()
    if revision is not None and revision != before:
        raise ValueError('Directory changed. Restart listing')
    entries = sorted(p.iterdir(),key=lambda x:x.name)
    if offset < 0: raise ValueError('offset must be >= 0')
    count = bounded(limit, MAX_LIST_ITEMS)
    selected = entries[offset:offset+count if count else None]
    result=[]
    for f in selected:
        st=f.lstat(); result.append({'name':f.name,'path':relative(f),'type':'symlink' if f.is_symlink() else 'directory' if f.is_dir() else 'file','size':st.st_size})
    if stamp() != before:
        raise ValueError('Directory changed. Restart listing')
    return {'revision':before,'entries':result,'total':len(entries),'next_offset':max(0,offset)+len(result)}


def write_file(path: str, data: str, encoding: str = 'text', append: bool = False) -> dict:
    p=path_for(path); p.parent.mkdir(parents=True,exist_ok=True)
    if encoding not in ('text','base64'): raise ValueError('Unsupported encoding')
    raw=data.encode() if encoding=='text' else base64.b64decode(data,validate=True)
    if append:
        with p.open('ab') as f: f.write(raw)
    else:
        tmp=p.parent/('.sbx-'+uuid.uuid4().hex)
        try: tmp.write_bytes(raw); os.replace(tmp,p)
        finally: tmp.unlink(missing_ok=True)
    return {'path':relative(p),'size':p.stat().st_size}


def remove_file(path: str, recursive: bool = False) -> dict:
    # Resolve parent, not the last component, so deleting a symlink removes the link.
    requested=Path(path); requested=requested if requested.is_absolute() else ROOT/requested
    p=path_for(str(requested.parent))/requested.name
    if p == ROOT or requested.name in ('','.','..'): raise ValueError('Cannot delete workspace root')
    if p.is_symlink() or p.is_file(): p.unlink()
    elif p.is_dir(): shutil.rmtree(p) if recursive else p.rmdir()
    else: raise FileNotFoundError(path)
    return {'removed':str(p.relative_to(ROOT))}


def create_workspace(name: str) -> dict:
    p=path_for(name); p.mkdir(parents=True,exist_ok=True)
    return {'path':str(p),'relative_path':relative(p),'isolation':'directory only'}
