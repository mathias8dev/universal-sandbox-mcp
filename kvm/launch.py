#!/usr/bin/env python3
"""QEMU/KVM supervisor. The guest has a dedicated persistent disk and no host mounts."""
from __future__ import annotations
import hashlib, json, os, re, shlex, shutil, signal, socket, subprocess, tempfile, time
from pathlib import Path
import yaml

BASE=Path(__file__).resolve().parent
VM=Path('/vm')
UID=10002
IMAGE_BASE='https://cloud-images.ubuntu.com/noble/current/'
IMAGE_NAME='noble-server-cloudimg-amd64.img'
GUEST_SETTINGS={'SANDBOX_WORKSPACE':'/workspace','SANDBOX_STATE':'/var/lib/sandbox',
                'MAX_TOOL_BYTES':'0','MAX_INITIAL_WAIT':'0','MAX_LIST_ITEMS':'0',
                'TMUX_HISTORY_LIMIT':'100000','TMUX_TIMEOUT':'0'}


def run(*args, **kwargs):
    return subprocess.run(list(map(str,args)),check=True,**kwargs)


def positive(value, name):
    try: number=int(value)
    except (TypeError,ValueError) as e: raise ValueError(f'{name} must be a positive integer or auto where supported') from e
    if number<1: raise ValueError(f'{name} must be positive')
    return number


def available_mb():
    meminfo=Path('/proc/meminfo').read_text()
    available=int(re.search(r'^MemAvailable:\s+(\d+)',meminfo,re.M)[1])*1024
    # Respect a finite cgroup v2 memory limit if an operator has set one.
    try:
        cap=Path('/sys/fs/cgroup/memory.max').read_text().strip()
        if cap!='max':
            used=int(Path('/sys/fs/cgroup/memory.current').read_text())
            available=min(available,max(0,int(cap)-used))
    except (OSError,ValueError): pass
    return available//(1024*1024)


def resources(env):
    cpus=env.get('KVM_CPUS','auto')
    ram=env.get('KVM_RAM_MB','auto')
    cpus=len(os.sched_getaffinity(0)) if cpus=='auto' else positive(cpus,'KVM_CPUS')
    if ram=='auto':
        ram=available_mb()-2048  # Leave RAM for the host, gateway and QEMU overhead.
        if ram<1024: raise ValueError('Not enough RAM for auto sizing; set KVM_RAM_MB explicitly or free RAM')
    else: ram=positive(ram,'KVM_RAM_MB')
    disk=positive(env.get('KVM_DISK_GB','100'),'KVM_DISK_GB')
    return cpus,ram,disk


def checksum_for(text, name):
    for line in text.splitlines():
        fields=line.split(maxsplit=1)
        if len(fields)==2 and fields[1].lstrip('* ') == name and re.fullmatch(r'[0-9a-fA-F]{64}',fields[0]):
            return fields[0].lower()
    raise ValueError(f'No SHA256 checksum for {name}')


def sha256(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''): h.update(chunk)
    return h.hexdigest()


def ensure_disk(vm, disk_gb):
    disk=vm/'system.qcow2'
    if not disk.exists():
        with tempfile.TemporaryDirectory(dir=vm,prefix='bootstrap-') as name:
            tmp=Path(name); image=tmp/IMAGE_NAME; sums=tmp/'SHA256SUMS'
            run('curl','--fail','--location','--retry','3','--output',sums,IMAGE_BASE+'SHA256SUMS')
            run('curl','--fail','--location','--retry','3','--output',image,IMAGE_BASE+IMAGE_NAME)
            if sha256(image)!=checksum_for(sums.read_text(),IMAGE_NAME):
                raise RuntimeError('Ubuntu image checksum mismatch; refusing to boot it')
            # Create an independent disk, no backing image dependency.
            run('qemu-img','convert','-f','qcow2','-O','qcow2',image,tmp/'system.qcow2')
            os.replace(tmp/'system.qcow2',disk)
    info=json.loads(run('qemu-img','info','--output=json',disk,capture_output=True,text=True).stdout)
    if info.get('format')!='qcow2' or info.get('backing-filename'):
        raise RuntimeError('Expected an independent QCOW2 disk')
    target=disk_gb*1024**3
    if target>info['virtual-size']: run('qemu-img','resize',disk,str(target))
    elif target<info['virtual-size']: print('Keeping existing larger disk; automatic shrink is disabled',flush=True)
    return disk


def cloud_config(env):
    # No gateway OAuth/signing credentials are copied to the guest.
    data={'disable_root':True,'ssh_pwauth':False,'package_update':False,
          'growpart':{'mode':'auto','devices':['/'],'ignore_growroot_disabled':False},
          'resize_rootfs':True,'write_files':[
              {'path':'/usr/local/sbin/sandbox-runner-start','permissions':'0755','content':(BASE/'guest-start.sh').read_text()},
              {'path':'/usr/local/sbin/sandbox-runner-install','permissions':'0755','content':(BASE/'guest-install.sh').read_text()},
              {'path':'/etc/systemd/system/sandbox-runner.service','permissions':'0644','content':(BASE/'sandbox-runner.service').read_text()},
              {'path':'/etc/systemd/system/sandbox-bootstrap.service','permissions':'0644','content':(BASE/'sandbox-bootstrap.service').read_text()}],
          'runcmd':[['systemctl','daemon-reload'],['systemctl','enable','--now','--no-block','sandbox-bootstrap.service']]}
    ssh=env.get('KVM_SSH_PUBLIC_KEY','').strip()
    if ssh: data['ssh_authorized_keys']=[ssh]
    return '#cloud-config\n'+yaml.safe_dump(data,sort_keys=False)


def guest_environment(env):
    settings={k:env.get(k,v) for k,v in GUEST_SETTINGS.items()}
    token=env.get('RUNNER_TOKEN','')
    if not token: raise ValueError('RUNNER_TOKEN is required')
    settings['RUNNER_TOKEN']=token
    return ''.join(f'{k}={shlex.quote(v)}\n' for k,v in settings.items())


def make_seed(vm, env):
    seed=vm/'seed.iso'
    with tempfile.TemporaryDirectory(dir=vm,prefix='seed-') as name:
        tmp=Path(name); contents=tmp/'contents'; contents.mkdir()
        (contents/'user-data').write_text(cloud_config(env))
        (contents/'meta-data').write_text('instance-id: universal-sandbox-v1\nlocal-hostname: universal-sandbox\n')
        (contents/'runner.env').write_text(guest_environment(env))
        for name in ('app.py','core.py'): shutil.copy(BASE/'guest'/name,contents/name)
        run('genisoimage','-quiet','-output',tmp/'seed.iso','-volid','cidata','-joliet','-rock',contents)
        os.replace(tmp/'seed.iso',seed)
    return seed


def qemu_command(vm,cpus,ram,disk,seed,ssh=False):
    # This port is inside the runner wrapper container, not published on the host.
    net='user,id=net0,hostfwd=tcp:0.0.0.0:8001-:8001'
    if ssh: net+=',hostfwd=tcp:0.0.0.0:2222-:22'
    return ['qemu-system-x86_64','-machine','q35,accel=kvm','-cpu','host',
            '-smp',str(cpus),'-m',str(ram),'-display','none','-monitor','none',
            '-drive',f'if=virtio,format=qcow2,file={disk}',
            '-drive',f'if=virtio,format=raw,readonly=on,file={seed}',
            '-netdev',net,'-device','virtio-net-pci,netdev=net0',
            '-qmp',f'unix:{vm}/qmp.sock,server=on,wait=off',
            '-chardev',f'socket,id=serial,path={vm}/console.sock,server=on,wait=off,logfile={vm}/serial.log,logappend=on',
            '-serial','chardev:serial','-device','virtio-rng-pci']


def powerdown(path):
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
        s.settimeout(4); s.connect(str(path))
        with s.makefile('rwb') as f:
            json.loads(f.readline())
            for command in ('qmp_capabilities','system_powerdown'):
                f.write(json.dumps({'execute':command}).encode()+b'\n'); f.flush()
                while True:
                    response=json.loads(f.readline())
                    if 'error' in response: raise RuntimeError(str(response['error']))
                    if 'return' in response: break


def main():
    os.umask(0o077)
    kvm=Path('/dev/kvm')
    if not kvm.exists(): raise SystemExit('KVM unavailable: enable VT-x/AMD-V and pass /dev/kvm')
    if not os.environ.get('RUNNER_TOKEN'): raise SystemExit('RUNNER_TOKEN required')
    VM.mkdir(parents=True,exist_ok=True)
    cpus,ram,disk_gb=resources(os.environ)
    disk=ensure_disk(VM,disk_gb); seed=make_seed(VM,os.environ)
    # Drop privileges before launching QEMU, keeping only access to the KVM device.
    gid=kvm.stat().st_gid
    for p in (VM,disk,seed,VM/'serial.log'):
        if p.exists(): os.chown(p,UID,gid)
    os.chmod(VM,0o700)
    for p in (VM/'qmp.sock',VM/'console.sock'): p.unlink(missing_ok=True)
    command=qemu_command(VM,cpus,ram,disk,seed,bool(os.environ.get('KVM_SSH_PUBLIC_KEY')))
    print(f'Booting KVM VM: {cpus} vCPU, {ram} MiB RAM, disk >= {disk_gb} GiB',flush=True)
    proc=subprocess.Popen(['setpriv',f'--reuid={UID}',f'--regid={gid}','--clear-groups','--inh-caps=-all','--ambient-caps=-all','--bounding-set=-all','--no-new-privs',*command])
    def stop(signum,frame):
        # Request graceful ACPI shutdown; Docker enforces the outer stop grace period.
        try: powerdown(VM/'qmp.sock')
        except (OSError,ValueError,RuntimeError) as e:
            print('Graceful guest shutdown request failed:',e,flush=True)
            proc.terminate()
    signal.signal(signal.SIGTERM,stop); signal.signal(signal.SIGINT,stop)
    return proc.wait()

if __name__=='__main__': raise SystemExit(main())
