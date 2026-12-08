#!/usr/bin/env python3
"""Reconcile only the two operator-owned OAuth clients and the maintenance provisioner.
Uses Keycloak's bundled Admin CLI and parses its JSON on the host. No awk in the container.
No passwords, secrets or access tokens are printed or passed as host command arguments.
"""
from __future__ import annotations
import json, os, subprocess, sys, time, uuid
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
CONTROL=Path('/opt/universal-sandbox/control')
MAPPER={'name':'factory-realm-management-roles','protocol':'openid-connect','protocolMapper':'oidc-usermodel-client-role-mapper','config':{'usermodel.clientRoleMapping.clientId':'realm-management','claim.name':'resource_access.realm-management.roles','jsonType.label':'String','multivalued':'true','access.token.claim':'true','lightweight.claim':'true','id.token.claim':'false','userinfo.token.claim':'false'}}

SUBJECT_MAPPER={'name':'usm-subject','protocol':'openid-connect','protocolMapper':'oidc-sub-mapper','config':{'access.token.claim':'true','lightweight.claim':'true','introspection.token.claim':'true'}}

class KC:
    def __init__(self,root,realm):
        self.realm=realm
        self.base=['docker','compose','--project-directory',str(root),'--env-file',str(root/('.env' if realm=='sandbox' else '.maintenance.env')),'-f',str(root/('compose.yml' if realm=='sandbox' else 'compose.maintenance-auth.yml')),'exec','-T','keycloak']
        self.dir='/tmp/usm-reconcile-'+uuid.uuid4().hex
        self.cfg=self.dir+'/kcadm.config'
        self.binary='/opt/keycloak/bin/kcadm.sh'
    def run(self,*args):
        p=subprocess.run(self.base+list(args),capture_output=True,text=True,timeout=60)
        if p.returncode:
            # Never include arbitrary server responses, CLI arguments or environment secrets.
            raise RuntimeError(f'{self.realm}: Keycloak CLI operation failed (exit {p.returncode})')
        return p.stdout
    def __enter__(self):
        self.run('/bin/sh','-c','umask 077; mkdir "$1"','sh',self.dir)
        try:
            self.run('/bin/sh','-c','exec "$1" config credentials --config "$2" --server http://127.0.0.1:8080 --realm master --user "$KC_BOOTSTRAP_ADMIN_USERNAME" --password "$KC_BOOTSTRAP_ADMIN_PASSWORD"','sh',self.binary,self.cfg)
        except Exception:
            self.__exit__(None,None,None); raise
        return self
    def __exit__(self,*args):
        self.run('/bin/sh','-c','rm -rf -- "$1"','sh',self.dir)
    def cli(self,verb,path,*args):
        try: return self.run(self.binary,verb,path,'--config',self.cfg,'-r',self.realm,*args)
        except RuntimeError as e: raise RuntimeError(f'{e}; operation: {verb} {path}') from e
    def get(self,path,*args):
        return json.loads(self.cli('get',path,*args))
    def put_empty(self,path):
        self.cli('update',path,'-n')
    def write(self,verb,path,body):
        fname=self.dir+'/payload.json'
        self.run('/bin/sh','-c','umask 077; printf "%s" "$2" > "$1"','sh',fname,json.dumps(body,separators=(',',':')))
        self.cli(verb,path,'-f',fname)
    def one(self,path,field,value):
        query='username' if field=='username' else 'clientId' if field=='clientId' else None
        result=self.get(path,*(['-q',f'{query}={value}','-q','exact=true'] if query else []))
        found=[x for x in result if x.get(field)==value]
        if len(found)!=1: raise RuntimeError(f'{self.realm}: expected exactly one {field}={value}')
        return found[0]


def ensure_roles(kc,path,roles):
    existing={r['name'] for r in kc.get(path)}
    missing=[r for r in roles if r['name'] not in existing]
    if missing: kc.write('create',path,missing)
    actual={r['name'] for r in kc.get(path)}
    if not {r['name'] for r in roles}<=actual: raise RuntimeError(f'{kc.realm}: role mapping not applied at {path}')

def attach_scope(kc,client,scope,kind='optional'):
    path=f'clients/{client["id"]}'
    default=kc.get(path+'/default-client-scopes')
    optional=kc.get(path+'/optional-client-scopes')
    # The offline scope may already be default; never remove existing mappings.
    existing=default+optional if kind=='optional' else default
    if not any(x['id']==scope['id'] for x in existing):
        kc.put_empty(f'{path}/{kind}-client-scopes/{scope["id"]}')
    final=kc.get(path+'/default-client-scopes')+(kc.get(path+'/optional-client-scopes') if kind=='optional' else [])
    if not any(x['id']==scope['id'] for x in final): raise RuntimeError(f'{kc.realm}: scope {scope["name"]} not attached')

def ensure_subject_mapper(kc,client):
    """Repair the dedicated client, even if the realm has no built-in basic scope.

    Never change realm-wide scopes or weaken the JWT validator. Preserve the
    client's other mappers, callbacks, roles and credentials.
    """
    path=f'clients/{client["id"]}/protocol-mappers/models'
    def lookup():
        found=[m for m in kc.get(path) if m.get('name')==SUBJECT_MAPPER['name']]
        if len(found)>1: raise RuntimeError(f'{kc.realm}: duplicate dedicated Subject mapper')
        if found and (found[0].get('protocolMapper')!=SUBJECT_MAPPER['protocolMapper'] or found[0].get('protocol')!=SUBJECT_MAPPER['protocol']):
            raise RuntimeError(f'{kc.realm}: dedicated Subject mapper name collision')
        return found[0] if found else None
    def matches(m):
        return m is not None and all(m.get('config',{}).get(k)==v for k,v in SUBJECT_MAPPER['config'].items())
    found=lookup()
    if found is None:
        kc.write('create',path,SUBJECT_MAPPER)
    elif not matches(found):
        kc.write('update',path+'/'+found['id'],{**found,'config':{**found.get('config',{}),**SUBJECT_MAPPER['config']}})
    if not matches(lookup()): raise RuntimeError(f'{kc.realm}: dedicated Subject mapper not persisted')


def reconcile(kc):
    realm=kc.realm
    owner=kc.one('users','username',realm+'-owner')
    client=kc.one('clients','clientId',realm+'-chatgpt')
    ensure_subject_mapper(kc,client)
    print(f'{realm}: dedicated Subject mapper OK (no basic scope dependency)',flush=True)
    role=kc.get('roles/offline_access')
    offline=kc.one('client-scopes','name','offline_access')
    ensure_roles(kc,f'users/{owner["id"]}/role-mappings/realm',[role])
    ensure_roles(kc,f'clients/{client["id"]}/scope-mappings/realm',[role])
    ensure_roles(kc,f'client-scopes/{offline["id"]}/scope-mappings/realm',[role])
    attach_scope(kc,client,offline)
    print(f'{realm}: offline_access role, client scope and scope mapping OK',flush=True)
    if realm!='maintenance': return
    provisioner=kc.one('clients','clientId','factory-provisioner')
    rm=kc.one('clients','clientId','realm-management')
    service=kc.get(f'clients/{provisioner["id"]}/service-account-user')
    roles=[kc.get(f'clients/{rm["id"]}/roles/{name}') for name in ('manage-clients','view-clients')]
    ensure_roles(kc,f'users/{service["id"]}/role-mappings/clients/{rm["id"]}',roles)
    ensure_roles(kc,f'clients/{provisioner["id"]}/scope-mappings/clients/{rm["id"]}',roles)
    # Built-in roles scope is normally present. If a custom realm omitted it,
    # the explicit dedicated mapper below still supplies the required JWT claim.
    roles_scope=next((x for x in kc.get('client-scopes') if x.get('name')=='roles'),None)
    if roles_scope is not None: attach_scope(kc,provisioner,roles_scope,'default')
    path=f'clients/{provisioner["id"]}/protocol-mappers/models'
    found=[m for m in kc.get(path) if m['name']==MAPPER['name']]
    if len(found)>1: raise RuntimeError('Duplicate factory role mapper; inspect Keycloak')
    if not found: kc.write('create',path,MAPPER)
    elif found[0].get('protocolMapper')!=MAPPER['protocolMapper'] or any(found[0].get('config',{}).get(k)!=v for k,v in MAPPER['config'].items()):
        kc.write('update',path+'/'+found[0]['id'],{**found[0],**MAPPER})
    print('maintenance: provisioner roles, scope and JWT mapper configured',flush=True)


def main():
    if os.geteuid()!=0: raise SystemExit('Run as local operator with sudo.')
    for root,realm in ((ROOT,'sandbox'),(CONTROL,'maintenance')):
        with KC(root,realm) as kc: reconcile(kc)
    print('OAuth reconciliation complete. Reconnect ChatGPT to request a new token.')

if __name__=='__main__':
    try: main()
    except (RuntimeError, subprocess.SubprocessError, OSError, ValueError, KeyError) as e:
        print('OAuth reconciliation failed:',e,file=sys.stderr); sys.exit(1)
