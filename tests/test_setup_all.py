"""Exercise the unified setup flow with simulated host commands, never start real services."""
import json
import os
import shutil
import subprocess
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]

def checkout(tmp_path):
    root=tmp_path/'checkout'; scripts=root/'scripts'; scripts.mkdir(parents=True)
    (root/'deploy').mkdir()
    shutil.copy2(ROOT/'deploy/factory-gpu.json',root/'deploy/factory-gpu.json')
    (scripts/'setup-factory-gpu.py').write_text('import os\nwith open(os.environ["MOCK_LOG"],"a") as f: f.write("gpu-setup\\n")\n')
    for name in ('setup.py','setup-all.sh','ensure-cloudflared.sh','check-ports.py'):
        shutil.copy2(ROOT/'scripts'/name,scripts/name)
    # Replace the fixed system path ONLY in the test copy, so tests work even on an installed host.
    script=scripts/'setup-all.sh'
    script.write_text(script.read_text().replace('DEST=/opt/universal-sandbox/control',f'DEST={tmp_path}/mock-control'))
    for name in ('compose.yml','compose.gpu.yml','compose.kvm.yml'):
        (root/name).touch()
    (scripts/'install-maintenance.sh').write_text('#!/bin/bash\nprintf "install %s\\n" "$*" >> "$MOCK_LOG"\n')
    (scripts/'reconcile-oauth.py').write_text('print("mock OAuth reconciliation")\n')
    (scripts/'check-maintenance.py').write_text('import os\nwith open(os.environ["MOCK_LOG"],"a") as f: f.write("check\\n")\n')
    bindir=tmp_path/'bin'; bindir.mkdir()
    for name,body in {'docker':'printf "docker %s\\n" "$*" >> "$MOCK_LOG"', 'systemctl':'printf "systemctl %s\\n" "$*" >> "$MOCK_LOG"', 'sudo':'if [[ $1 == -v ]]; then exit 0; fi; exec "$@"'}.items():
        p=bindir/name; p.write_text('#!/bin/bash\n'+body+'\n'); p.chmod(0o755)
    env=dict(os.environ,PATH=str(bindir)+':'+os.environ['PATH'],MOCK_LOG=str(tmp_path/'commands.log'),SETUP_MODE='gpu',SETUP_MCP_HOST='sandbox.example.com',SETUP_AUTH_HOST='auth.example.com',SETUP_MAINT_HOST='maintenance.example.com',SETUP_MAINT_AUTH_HOST='auth-maintenance.example.com',SETUP_FACTORY_ZONE='example.com',SETUP_MAIN_TUNNEL='0',SETUP_WATCHDOG='1',SETUP_TUNNEL_MODE='manual',SETUP_MCP_PORT='28765',SETUP_AUTH_PORT='28766',SETUP_MAINT_PORT='28775',SETUP_MAINT_AUTH_PORT='28776',SETUP_MAINT_KC_PORT='28786')
    return root,env

def run(root,env):
    return subprocess.run(['bash','scripts/setup-all.sh'],cwd=root,env=env,stdin=subprocess.DEVNULL,capture_output=True,text=True)

def test_fresh_setup(tmp_path):
    root,env=checkout(tmp_path)
    result=run(root,env)
    assert result.returncode==0,result.stderr
    log=Path(env['MOCK_LOG']).read_text()
    assert 'compose.gpu.yml up -d --build' in log
    assert 'install --stack-mode gpu' in log
    assert log.index('up -d --build')<log.index('install --stack-mode')<log.index('check\n')<log.index('systemctl enable')
    assert 'gpu-setup\n' not in log
    assert (root/'.env').exists() and (root/'deploy/realm.generated.json').exists()

def test_v2_preserves_secrets(tmp_path):
    root,env=checkout(tmp_path)
    subprocess.run(['python3','scripts/setup.py','--mcp-host','old.example.com','--auth-host','old-auth.example.com'],cwd=root,check=True,capture_output=True)
    original=(root/'.env').read_bytes(); realm=(root/'deploy/realm.generated.json').read_bytes()
    result=run(root,env)
    assert result.returncode==0,result.stderr
    assert (root/'.env').read_bytes()==original and (root/'deploy/realm.generated.json').read_bytes()==realm
    assert 'https://old.example.com/mcp' in result.stdout

def test_reject_partial_configuration(tmp_path):
    root,env=checkout(tmp_path); (root/'.env').touch()
    result=run(root,env)
    assert result.returncode!=0 and 'Partial main configuration' in result.stderr
    assert not Path(env['MOCK_LOG']).exists()

def test_reject_existing_control(tmp_path):
    root,env=checkout(tmp_path); (tmp_path/'mock-control').mkdir()
    result=run(root,env)
    assert result.returncode!=0 and 'Existing control plane' in result.stderr
    assert not (root/'.env').exists()


def test_named_flow_defaults_and_sequence(tmp_path):
    root,env=checkout(tmp_path)
    for key in ('SETUP_AUTH_HOST','SETUP_MAINT_HOST','SETUP_MAINT_AUTH_HOST','SETUP_FACTORY_ZONE'):
        env.pop(key)
    env.update(SETUP_TUNNEL_MODE='named',SETUP_TUNNEL_WILDCARD='1')
    fake=tmp_path/'bin'/'cloudflared'; fake.write_text('#!/bin/bash\nexit 0\n'); fake.chmod(0o755)
    (root/'scripts'/'setup-named-tunnels.py').write_text('import os,sys\nwith open(os.environ["MOCK_LOG"],"a") as f: f.write("named "+" ".join(sys.argv[1:])+"\\n")\n')
    # The mock script uses a real newline for the order check.
    result=run(root,env)
    assert result.returncode==0,result.stderr
    log=Path(env['MOCK_LOG']).read_text()
    assert '--auth auth-sandbox.example.com --maintenance maintenance-sandbox.example.com --maintenance-auth auth-maintenance-sandbox.example.com --zone example.com --ports 28765 28766 28775 28776 --wildcard' in log
    assert log.index('named --login-only')<log.index('up -d --build')<log.index('named --main')
    assert 'https://maintenance-sandbox.example.com/mcp' in result.stdout


def test_shared_gpu_setup_is_independent_of_kvm(tmp_path):
    root,env=checkout(tmp_path)
    env['SETUP_MODE']='kvm'
    script=root/'scripts/setup-all.sh'
    script.write_text(script.read_text().replace('[[ -c /dev/kvm ]]', 'true'))
    env['SETUP_FACTORY_GPU']='1'
    result=run(root,env)
    assert result.returncode==0,result.stderr
    log=Path(env['MOCK_LOG']).read_text()
    assert 'install --stack-mode kvm' in log
    assert 'gpu-setup\n' in log
    assert log.index('check\n')<log.index('gpu-setup\n')<log.index('systemctl enable')


def test_cpu_setup_does_not_activate_the_versioned_gpu_profile(tmp_path):
    root,env=checkout(tmp_path)
    env['SETUP_MODE']='docker'
    assert json.loads((root/'deploy/factory-gpu.json').read_text())['enabled'] is True
    result=run(root,env)
    assert result.returncode==0,result.stderr
    assert 'gpu-setup\n' not in Path(env['MOCK_LOG']).read_text()
