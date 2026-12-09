#!/usr/bin/env python3
"""Verify rootless network and real cgroups in the dedicated delegated service.
The lifecycle fixture's network-only path shares exactly the same launch code.
"""
from __future__ import annotations
import argparse
import subprocess
import sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]


def verify(egress=False):
    cfg=Path('/etc/universal-sandbox/factory.env')
    script='verify-docker-host.py' if cfg.is_file() and 'FACTORY_BACKEND=docker' in cfg.read_text().splitlines() else 'verify-factory-lifecycle.py'
    args=[sys.executable,str(ROOT/'scripts'/script),'--network-only']
    if egress: args.append('--egress')
    subprocess.run(args,check=True)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--egress',action='store_true')
    try:verify(p.parse_args().egress)
    except (OSError,subprocess.SubprocessError) as e:
        print('Factory network verification failed:',e,file=sys.stderr);sys.exit(1)
