#!/usr/bin/env python3
"""Add missing runner settings to an existing .env without rotating existing credentials."""
import argparse, os, secrets, tempfile
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
DEFAULTS = {'RUNNER_MEMORY':'0','RUNNER_CPUS':'0','RUNNER_PIDS':'-1','MAX_TOOL_BYTES':'0',
            'MAX_IMAGE_BYTES':'0','MAX_INITIAL_WAIT':'0','MAX_LIST_ITEMS':'0','GATEWAY_CALL_TIMEOUT':'0',
            'GATEWAY_TRANSFER_TIMEOUT':'0','RUNNER_CONNECT_TIMEOUT':'10','TMUX_HISTORY_LIMIT':'100000',
            'TMUX_TIMEOUT':'0','MAX_ARTIFACT_TTL':'86400','KVM_CPUS':'auto','KVM_RAM_MB':'auto','KVM_DISK_GB':'100'}
LIMITS = ('RUNNER_MEMORY','RUNNER_CPUS','RUNNER_PIDS','MAX_TOOL_BYTES','MAX_IMAGE_BYTES','MAX_INITIAL_WAIT','MAX_LIST_ITEMS','GATEWAY_CALL_TIMEOUT','GATEWAY_TRANSFER_TIMEOUT','TMUX_TIMEOUT')

def upgrade(path: Path, remove_limits: bool=False):
    original=path.read_text(); lines=original.splitlines(); keys={}
    for i,line in enumerate(lines):
        key,sep,_=line.partition('=')
        if sep and key.strip() and not key.lstrip().startswith('#'): keys[key.strip()]=i
    settings=dict(DEFAULTS)
    if 'RUNNER_TOKEN' not in keys or not lines[keys['RUNNER_TOKEN']].split('=',1)[1].strip():
        settings['RUNNER_TOKEN']=secrets.token_urlsafe(32)
    for key,value in settings.items():
        if key not in keys: lines.append(f'{key}={value}')
        elif key=='RUNNER_TOKEN' or (remove_limits and key in LIMITS): lines[keys[key]]=f'{key}={value}'
    fd, name=tempfile.mkstemp(prefix='.env.upgrade-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as f: f.write('\n'.join(lines)+'\n')
        os.chmod(name,0o600); os.replace(name,path)
    finally: Path(name).unlink(missing_ok=True)

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remove-limits',action='store_true',help='Reset old resource and response ceilings to unlimited')
    args=parser.parse_args(); upgrade(ROOT/'.env',args.remove_limits)
    print('Existing credentials retained; runner configuration upgraded.')
