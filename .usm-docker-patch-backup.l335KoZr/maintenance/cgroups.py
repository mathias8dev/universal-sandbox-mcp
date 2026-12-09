"""Rootless Factory resource controls within its own delegated systemd service.

No global cgroup configuration, privileges, or silent fallback from explicit limits.
The supervisor occupies a leaf; payloads are siblings under a dedicated parent.
"""
from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath
from decimal import Decimal, InvalidOperation

UNIT = 'universal-sandbox-factory.service'
FIXTURE_UNIT = re.compile(r'usm-factory-fixture-[0-9a-f]{16}\.service\Z')
CGROUP_ROOT = Path('/sys/fs/cgroup')
CONTROLLERS = ('cpu', 'memory', 'pids')
SUPERVISOR = 'usm-supervisor'
PAYLOADS = 'usm-payloads'


def delegation_path(content: str, unit: str) -> PurePosixPath:
    """Accept only our actual service or a randomly named disposable test unit."""
    if unit != UNIT and not FIXTURE_UNIT.fullmatch(unit):
        raise ValueError('Invalid Factory delegation unit')
    paths = [line[3:] for line in content.splitlines() if line.startswith('0::')]
    if len(paths) != 1:
        raise RuntimeError('Factory requires a unified cgroup v2 hierarchy')
    path = PurePosixPath(paths[0])
    if not path.is_absolute() or '..' in path.parts or path.parts.count(unit) != 1:
        raise RuntimeError(f'Factory is not running inside its delegated systemd unit {unit}; do not use runuser from a login session')
    index = path.parts.index(unit)
    if tuple(path.parts[index + 1:]) not in ((), (SUPERVISOR,)):
        raise RuntimeError('Factory is not in the service root or its supervisor leaf')
    return PurePosixPath(*path.parts[:index + 1])


def _enable(path: Path) -> None:
    available = set((path/'cgroup.controllers').read_text().split())
    missing = set(CONTROLLERS) - available
    if missing:
        raise RuntimeError('Delegated cgroup lacks controllers: ' + ', '.join(sorted(missing)) + '; check the Factory unit Delegate=yes and host cgroup v2')
    enabled = set((path/'cgroup.subtree_control').read_text().split())
    needed = [name for name in CONTROLLERS if name not in enabled]
    if needed:
        # Do not move unrelated PIDs or forcibly change the parent's policy.
        if (path/'cgroup.procs').read_text().strip():
            raise RuntimeError('Delegated cgroup contains other processes; cannot enable controllers safely. Inspect legacy Factory runtime processes before retrying.')
        (path/'cgroup.subtree_control').write_text(' '.join('+'+name for name in needed))
    if set(CONTROLLERS) - set((path/'cgroup.subtree_control').read_text().split()):
        raise RuntimeError('Kernel did not enable the required delegated controllers')


def _adopt_legacy_pause(base: Path, leaf: Path, relative: PurePosixPath) -> None:
    """Keep the old rootless namespace alive while migrating its verified keeper.

    Older Factory releases launched Podman before creating a supervisor leaf.
    Only the real pause process from this account's private runtime PID file may
    be moved, and only from this exact service's own delegated cgroup.
    """
    remaining = set((base/'cgroup.procs').read_text().split())
    if not remaining:
        return
    message = 'Delegated cgroup contains unrecognized processes; no unrelated process was moved. Inspect the Factory unit before retrying.'
    runtime_value = os.environ.get('XDG_RUNTIME_DIR','')
    runtime = Path(runtime_value)
    if not runtime_value or not runtime.is_absolute() or runtime.is_symlink() or runtime.stat().st_uid!=os.geteuid():
        raise RuntimeError(message)
    pidfile = runtime/'libpod/tmp/pause.pid'
    try:
        if pidfile.is_symlink() or not pidfile.is_file() or pidfile.stat().st_uid!=os.geteuid():
            raise RuntimeError(message)
        pid = pidfile.read_text().strip()
        if not re.fullmatch(r'[1-9][0-9]*',pid) or remaining!={pid}:
            raise RuntimeError(message)
        proc = Path('/proc')/pid
        if proc.stat().st_uid!=os.geteuid() or (proc/'comm').read_text().strip() not in ('podman pause','podman','catatonit'):
            raise RuntimeError(message)
        if b'_PODMAN_PAUSE=1' not in (proc/'environ').read_bytes().split(b'\x00'):
            raise RuntimeError(message)
        if (proc/'cgroup').read_text().splitlines()!=[f'0::{relative}'] or set((base/'cgroup.procs').read_text().split())!={pid}:
            raise RuntimeError(message)
        # No kill, restart or change to the namespace/UID mapping. The keeper
        # moves only within the service's delegated subtree.
        (leaf/'cgroup.procs').write_text(pid)
        if (proc/'cgroup').read_text().splitlines()!=[f'0::{relative/SUPERVISOR}'] or (base/'cgroup.procs').read_text().strip():
            raise RuntimeError('Legacy Podman pause process migration was not confirmed')
    except OSError as exc:
        raise RuntimeError(message) from exc


def prepare_delegated_cgroup(unit: str = UNIT) -> str:
    """Prepare only the current service's subtree, running as its non-root user.

    This is idempotent and works before systemd 254 as well: rather than relying
    on DelegateSubgroup=, move only this process into our own supervisor leaf.
    Called before the first expensive build. The only other process eligible
    for migration is the independently verified legacy Podman pause keeper.
    """
    if os.geteuid() == 0:
        raise RuntimeError('Factory cgroup setup must run as the rootless service account')
    current = Path('/proc/self/cgroup').read_text()
    relative = delegation_path(current, unit)
    base = CGROUP_ROOT.joinpath(*relative.parts[1:])
    if not (CGROUP_ROOT/'cgroup.controllers').is_file():
        raise RuntimeError('Factory requires a writable delegated cgroup v2 subtree')
    if base.is_symlink() or base.stat().st_uid != os.geteuid():
        raise RuntimeError('The Factory service does not own its delegated cgroup; check User and Delegate=yes in systemctl show')
    try:
        # Check before moving the service; fail without touching other processes.
        if set(CONTROLLERS) - set((base/'cgroup.controllers').read_text().split()):
            raise RuntimeError('Factory unit does not delegate cpu, memory and pids controllers')
        if (base/'cgroup.type').read_text().strip() != 'domain':
            raise RuntimeError('Factory needs a domain cgroup, not a threaded cgroup')
        leaf = base/SUPERVISOR
        leaf.mkdir(exist_ok=True)
        if leaf.is_symlink() or leaf.stat().st_uid != os.geteuid():
            raise RuntimeError('Unexpected supervisor cgroup ownership')
        if str(relative/SUPERVISOR) not in [line[3:] for line in current.splitlines() if line.startswith('0::')]:
            (leaf/'cgroup.procs').write_text(str(os.getpid()))
        # The kernel, not just a successful write, must confirm the new location.
        if f'0::{relative/SUPERVISOR}' not in Path('/proc/self/cgroup').read_text().splitlines():
            raise RuntimeError('Factory process did not enter its supervisor cgroup')
        _adopt_legacy_pause(base,leaf,relative)
        _enable(base)
        payloads = base/PAYLOADS
        payloads.mkdir(exist_ok=True)
        if payloads.is_symlink() or payloads.stat().st_uid != os.geteuid():
            raise RuntimeError('Unexpected payload cgroup ownership')
        _enable(payloads)
        return str(relative/PAYLOADS)
    except OSError as exc:
        raise RuntimeError('Factory cgroup delegation failed inside '+str(relative)+': '+str(exc)) from exc


def resource_limits(settings, policy, gpu):
    """One policy for the real preflight and the real deployment."""
    args = []
    expected = {}
    for key, flag, pk in [('FACTORY_MEMORY','--memory','memory'),('FACTORY_CPUS','--cpus','cpus'),('FACTORY_PIDS','--pids-limit','pids')]:
        val = policy[pk] if gpu else settings.get(key, '0')
        if not isinstance(val,str):
            raise ValueError('Invalid Factory resource setting '+key)
        if val in ('','0'):
            # Explicit flags also override Podman's default PID limit and local
            # containers.conf defaults. No controller is disabled.
            args.extend([flag,'-1' if pk=='pids' else '0'])
            expected[{'memory':'memory.max','cpus':'cpu.max','pids':'pids.max'}[pk]]='max'
            continue
        if pk == 'memory':
            match = re.fullmatch(r'([0-9]+)([bkmg]?)',val,re.I)
            if not match or int(match[1]) <= 0:
                raise ValueError('Invalid Factory memory limit')
            expected['memory.max'] = str(int(match[1]) * {'':1,'b':1,'k':1024,'m':1024**2,'g':1024**3}[match[2].lower()])
        elif pk == 'cpus':
            if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?',val) or Decimal(val) <= 0:
                raise ValueError('Invalid Factory CPU limit')
            expected['cpu.max'] = val
        else:
            if not re.fullmatch(r'[0-9]+',val) or int(val) <= 0:
                raise ValueError('Invalid Factory PID limit')
            expected['pids.max'] = str(int(val))
        args.extend([flag,val])
    return args,expected


LIMIT_PROBE = '''import json
from pathlib import Path
root=Path('/sys/fs/cgroup')
assert Path('/proc/self/cgroup').read_text().splitlines()==['0::/'], 'expected private cgroup v2 namespace'
print(json.dumps({key:(root/key).read_text().strip() for key in ('cpu.max','memory.max','pids.max')}))'''


def verify_limits(expected, actual):
    """Prove controller values from the kernel, not just Podman's inspect output."""
    if not isinstance(actual,dict) or set(actual) != {'cpu.max','memory.max','pids.max'}:
        raise RuntimeError('Incomplete kernel cgroup probe')
    for key in ('memory.max','pids.max'):
        value = actual[key]
        if not isinstance(value,str) or not re.fullmatch(r'max|[0-9]+',value):
            raise RuntimeError('Invalid kernel '+key)
        if key in expected and value != expected[key]:
            raise RuntimeError(f'Factory cgroup limit mismatch: {key}: expected {expected[key]}, got {value}')
    cpu = actual['cpu.max']
    try:
        quota,period=cpu.split()
        period=int(period)
        if period <= 0 or (quota!='max' and int(quota)<=0): raise ValueError
        if 'cpu.max' in expected:
            # CPU quotas are integer microseconds; tolerate at most 1us rounding.
            target=expected['cpu.max']
            if (target=='max' and quota!='max') or (target!='max' and (quota=='max' or abs(Decimal(quota)-Decimal(target)*period)>1)):
                raise RuntimeError(f'Factory cgroup CPU limit mismatch: expected {expected["cpu.max"]} CPUs, got {cpu}')
    except (AttributeError,ValueError,TypeError,InvalidOperation) as exc:
        raise RuntimeError('Invalid kernel cpu.max') from exc
    return actual
