#!/usr/bin/env python3
"""Local operator test using the same rootless account and network as Factory.
Does not build application images or restart existing containers. The GPU-enabled
variant checks NVIDIA visibility while the probe's real HTTP port is reachable.
"""
from __future__ import annotations
import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from maintenance.factory import Factory
from maintenance.gpu import read_policy


def verify(egress=False):
    if os.geteuid()!=0:
        raise RuntimeError('Run the reviewed operator checkout with sudo')
    runtime=Path('/opt/universal-sandbox/factory-runtime')
    if not runtime.is_dir() or runtime.is_symlink():
        raise RuntimeError('Factory runtime missing or invalid')
    policy=read_policy(ROOT/'deploy/factory-gpu.json')
    # Explicit environment, no owner/admin/client secret propagation. The Factory
    # account is unprivileged; root merely delegates commands to it.
    argv=['runuser','-u','sandbox-deploy','--','env','-i',
          'HOME=/home/sandbox-deploy','USER=sandbox-deploy','LOGNAME=sandbox-deploy',
          'XDG_RUNTIME_DIR=/run/universal-sandbox-factory',
          'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
          'podman','--cgroup-manager=cgroupfs']
    with tempfile.TemporaryDirectory(prefix='usm-network-fixture-') as tmp:
        f=Factory(Path(tmp)/'state','network-test.invalid',None,gpu_policy=policy)
        def podman(args,log=None,check=True):
            result=subprocess.run([*argv,*args],cwd=runtime,text=True,capture_output=True,umask=0o077)
            if check and result.returncode:
                raise RuntimeError('Rootless Podman failed: '+(result.stderr or result.stdout).strip())
            return result
        f.podman=podman
        mode=f.network_mode()
        print('Factory network mode:',mode,flush=True)
        print(json.dumps(f.probe_network(mode,gpu=policy['enabled'],egress=egress),indent=2),flush=True)
    print('FACTORY ROOTLESS NETWORK PASS',flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--egress',action='store_true',help='Also verify outbound HTTPS to Stable Audio model repository')
    args=parser.parse_args()
    try: verify(args.egress)
    except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as e:
        print('Factory network verification failed:',e,file=sys.stderr)
        sys.exit(1)
