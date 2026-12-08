import os, time, shutil, subprocess
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
import core

@pytest.fixture(autouse=True)
def workspace(tmp_path,monkeypatch):
    root=tmp_path/'workspace'; root.mkdir(); jobs=tmp_path/'jobs'; jobs.mkdir()
    monkeypatch.setattr(core,'ROOT',root); monkeypatch.setattr(core,'JOBS',jobs)
    yield root


def await_job(job_id):
    for _ in range(150):
        s=core.get(job_id)
        if s['state'] not in ('running','cancelling'): return s
        time.sleep(.04)
    pytest.fail('Job did not finish')


def test_execution(workspace):
    result=core.execute('printf hello; printf problem >&2; exit 7')
    assert result['state']=='failed' and result['exit_code']==7
    assert result['stdout']['data']=='hello' and result['stderr']['data']=='problem'


def test_background_and_offsets(workspace):
    s=core.start('sleep 0.1; printf 123456789')
    assert await_job(s['job_id'])['state']=='succeeded'
    result=core.get(s['job_id'],limit=4)
    assert result['stdout']['data']=='1234'
    assert core.get(s['job_id'],stdout_offset=4)['stdout']['data']=='56789'


def test_cancel(workspace):
    s=core.start('sleep 60'); core.cancel(s['job_id'])
    assert await_job(s['job_id'])['state']=='cancelled'


def test_files(workspace):
    core.create_workspace('project')
    core.write_file('project/hello.txt','bonjour')
    core.write_file('project/hello.txt','!',append=True)
    assert core.read_chunk(core.path_for('project/hello.txt'))['data']=='bonjour!'
    core.write_file('b.bin','AAEC/w==',encoding='base64')
    assert core.read_chunk(core.path_for('b.bin'),encoding='base64')['data']=='AAEC/w=='
    assert core.list_files('project')['total']==1
    core.remove_file('project',recursive=True)
    assert not (workspace/'project').exists()


def test_path_escape(workspace,tmp_path):
    outside=tmp_path/'secret'; outside.write_text('secret'); (workspace/'link').symlink_to(outside)
    with pytest.raises(ValueError): core.path_for('../secret')
    with pytest.raises(ValueError): core.path_for('link')
    core.remove_file('link'); assert outside.exists()
    with pytest.raises(ValueError): core.remove_file('.')


def test_runner_http(workspace,monkeypatch):
    import app as runner_app
    monkeypatch.setattr(runner_app,'RUNNER_TOKEN','test-runner-token')
    with TestClient(runner_app.app,headers={'Authorization':'Bearer test-runner-token'}) as client:
        assert client.get('/file',params={'path':'test.bin'},headers={'Authorization':'Bearer wrong'}).status_code==401
        assert client.get('/health').json()['ok']
        result=client.put('/file',params={'path':'test.bin'},content=b'\x00\x01\xff')
        assert result.status_code==200
        assert client.get('/file',params={'path':'test.bin'}).content==b'\x00\x01\xff'
        assert client.get('/file',params={'path':'../secret'}).status_code==404
        assert client.post('/call',json={'operation':'nope'}).status_code==404
        result=client.post('/call',json={'operation':'execute_command','arguments':{'command':'printf works'}})
        assert result.json()['stdout']['data']=='works'

@pytest.mark.skipif(not shutil.which('tmux'),reason='tmux not installed in test runtime')
def test_terminal(workspace):
    name=core.terminal_open()['terminal_id']
    try:
        core.terminal_send(name,'export TESTVAR=42'); time.sleep(.2)
        core.terminal_send(name,'printf "PERSIST-%s\\n" "$TESTVAR"'); time.sleep(.2)
        assert 'PERSIST-42' in core.terminal_read(name)['output']
    finally: core.terminal_close(name)


def test_disable_response_ceiling_and_paginate(workspace,monkeypatch):
    monkeypatch.setattr(core,'MAX_RETURN',0)
    payload='x'*100000
    core.write_file('large.txt',payload)
    result=core.read_chunk(core.path_for('large.txt'),limit=0)
    assert result['data']==payload and result['eof']
    assert core.read_chunk(core.path_for('large.txt'),limit=100000)['size']==100000
    monkeypatch.setattr(core,'MAX_RETURN',1024)
    assert len(core.read_chunk(core.path_for('large.txt'),limit=0)['data'])==1024
    monkeypatch.setattr(core,'MAX_LIST_ITEMS',0)
    for i in range(1001): (workspace/f'{i:04d}').touch()
    result=core.list_files(limit=0)
    assert result['total']==1002 and len(result['entries'])==1002
    monkeypatch.setattr(core,'MAX_LIST_ITEMS',10)
    assert len(core.list_files(limit=0)['entries'])==10


def test_list_jobs_pagination(workspace,monkeypatch):
    monkeypatch.setattr(core,'MAX_LIST_ITEMS',0)
    for i in range(3):
        d=core.JOBS/str(i);d.mkdir();core.store(d,{'started_at':i,'job_id':str(i)})
    assert [s['job_id'] for s in core.list_jobs(limit=0)]==['2','1','0']
    assert [s['job_id'] for s in core.list_jobs(limit=1,offset=1)]==['1']
