from __future__ import annotations
from contextlib import asynccontextmanager
import asyncio, hashlib, os, stat, uuid, subprocess, hmac
from fastapi import FastAPI, Request, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
import core

@asynccontextmanager
async def lifespan(app):
    core.recover()
    yield

app = FastAPI(title='Private sandbox runner', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

RUNNER_TOKEN = os.environ.get('RUNNER_TOKEN', '')

@app.middleware('http')
async def authenticate_runner(request: Request, call_next):
    # The production entrypoints require the token; health contains no private data.
    if request.url.path != '/health':
        if not RUNNER_TOKEN or not hmac.compare_digest(request.headers.get('authorization','').encode(), ('Bearer '+RUNNER_TOKEN).encode()):
            return JSONResponse({'error':'unauthorized'},status_code=401)
    return await call_next(request)

@app.get('/health')
def health(): return {'ok':True}

# Gateway-to-runner traffic is authenticated, even on the private bridge.
# An authenticated user already has full shell authority inside the sandbox.
def file_revision(info):
    stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return '"' + hashlib.sha256(repr(stamp).encode()).hexdigest() + '"'


def file_fingerprint(path: str, revision: str, block_size: int):
    if block_size <= 0:
        raise ValueError('Invalid fingerprint block size')
    source = core.path_for(path)
    digest, blocks = hashlib.sha256(), []
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or file_revision(info) != revision:
            raise HTTPException(412, 'Workspace file revision changed')
        left = info.st_size
        while left:
            block = hashlib.sha256()
            remaining = min(block_size, left)
            while remaining:
                data = file.read(min(remaining, 1024**2))
                if not data:
                    raise HTTPException(412, 'Workspace file revision changed')
                digest.update(data)
                block.update(data)
                remaining -= len(data)
                left -= len(data)
            blocks.append(block.hexdigest())
        if file_revision(os.fstat(file.fileno())) != revision or file_revision(source.stat()) != revision:
            raise HTTPException(412, 'Workspace file revision changed')
    return {'sha256': digest.hexdigest(), 'blocks': blocks}


OPS = {
    'execute_command':core.execute,'start_job':core.start,'get_job_status':core.get,'cancel_job':core.cancel,'list_jobs':core.list_jobs,
    'open_terminal':core.terminal_open,'send_terminal':core.terminal_send,'terminal_key':core.terminal_key,'read_terminal':core.terminal_read,
    'list_terminals':core.terminal_list,'close_terminal':core.terminal_close,'list_files':core.list_files,'write_file':core.write_file,
    'remove_file':core.remove_file,'create_workspace':core.create_workspace,
    'read_file':lambda path,offset=0,limit=16384,encoding='text': core.read_chunk(core.path_for(path),offset,limit,encoding),
    'file_fingerprint':file_fingerprint,
    'file_info':lambda path: {'path':core.relative(core.path_for(path)), 'size':core.path_for(path).stat().st_size, 'is_file':core.path_for(path).is_file()},
}
class Call(BaseModel):
    operation: str
    arguments: dict = Field(default_factory=dict)

@app.post('/call')
def call(body: Call):
    if body.operation not in OPS: raise HTTPException(404,'Unknown operation')
    try: return OPS[body.operation](**body.arguments)
    except (ValueError,TypeError, OSError, subprocess.SubprocessError) as e:
        raise HTTPException(400,str(e)) from e

@app.get('/file')
def get_file(path: str, request: Request):
    try:
        source = core.path_for(path)
        info = source.stat()
        if not stat.S_ISREG(info.st_mode):
            raise FileNotFoundError(path)
    except (ValueError, OSError) as error:
        raise HTTPException(404, str(error)) from error
    revision = file_revision(info)
    if request.headers.get('if-match', revision) != revision:
        raise HTTPException(412, 'Workspace file revision changed')
    return FileResponse(
        source, filename=source.name, media_type='application/octet-stream',
        stat_result=info, headers={'etag': revision},
    )

@app.put('/file')
async def put_file(request:Request,path:str):
    try:
        p=core.path_for(path); p.parent.mkdir(parents=True,exist_ok=True)
    except (ValueError,OSError) as e: raise HTTPException(400,str(e)) from e
    tmp=p.parent/('.upload-'+uuid.uuid4().hex)
    count=0
    try:
        with tmp.open('wb') as f:
            async for chunk in request.stream():
                await asyncio.to_thread(f.write,chunk); count+=len(chunk)
        os.replace(tmp,p)
    finally: tmp.unlink(missing_ok=True)
    return {'path':core.relative(p),'size':count}
