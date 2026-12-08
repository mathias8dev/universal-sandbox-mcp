#!/usr/bin/env python3
"""Generate independent maintenance OAuth realm/config, never overwrite existing credentials."""
import argparse, json, os, re, secrets
from pathlib import Path
from urllib.parse import urlparse

def hostname(value):
    value=value.strip().lower()
    if len(value)>253 or '.' not in value or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',p) for p in value.split('.')): raise argparse.ArgumentTypeError('Expected DNS hostname')
    return value

def client(cid,secret,callback,scopes,audience=None):
    mappers=[{'name':'owner-username','protocol':'openid-connect','protocolMapper':'oidc-usermodel-property-mapper','config':{'user.attribute':'username','claim.name':'preferred_username','jsonType.label':'String','access.token.claim':'true','id.token.claim':'false','userinfo.token.claim':'false'}}]
    if audience: mappers.append({'name':'resource-audience','protocol':'openid-connect','protocolMapper':'oidc-audience-mapper','config':{'included.custom.audience':audience,'access.token.claim':'true','id.token.claim':'false'}})
    mappers.append({'name':'usm-subject','protocol':'openid-connect','protocolMapper':'oidc-sub-mapper','config':{'access.token.claim':'true','lightweight.claim':'true','introspection.token.claim':'true'}})
    return {'clientId':cid,'secret':secret,'protocol':'openid-connect','enabled':True,'publicClient':False,'clientAuthenticatorType':'client-secret','standardFlowEnabled':True,'directAccessGrantsEnabled':False,'implicitFlowEnabled':False,'serviceAccountsEnabled':False,'consentRequired':True,'redirectUris':[callback],'webOrigins':[],'attributes':{'pkce.code.challenge.method':'S256'},'defaultClientScopes':list(dict.fromkeys(scopes)),'optionalClientScopes':['offline_access'],'fullScopeAllowed':True,'protocolMappers':mappers}

def generate(root,maint,auth,zone,callback,maint_port=18775,auth_port=18776,kc_port=8786):
    if len({maint_port,auth_port,kc_port})!=3 or any(not 1024 <= p <= 65535 for p in (maint_port,auth_port,kc_port)): raise ValueError('Choose distinct unprivileged ports')
    root=Path(root); dest=root/'deploy'; dest.mkdir(parents=True,exist_ok=True)
    env=root/'.maintenance.env'; realmfile=dest/'maintenance-realm.generated.json'
    if env.exists() or realmfile.exists(): raise ValueError('Existing maintenance credentials/config; refusing overwrite')
    if maint==auth or any(h.startswith('mcp-') and h.endswith('.'+zone) for h in (maint,auth)): raise ValueError('Maintenance/auth hosts must be distinct and outside the reserved mcp-* prefix')
    if urlparse(callback).scheme!='https' or not urlparse(callback).hostname or urlparse(callback).fragment: raise ValueError('Exact HTTPS callback required')
    values={'MAINT_HOST':maint,'MAINT_AUTH_HOST':auth,'FACTORY_ZONE':zone,'MAINT_ISSUER':f'https://{auth}/realms/maintenance','MAINT_PORT':str(maint_port),'MAINT_AUTH_PORT':str(auth_port),'MAINT_KC_PORT':str(kc_port),'MAINT_KC_LOCAL':f'http://127.0.0.1:{kc_port}','CHATGPT_CALLBACK':callback,'MAINT_DB_PASSWORD':secrets.token_urlsafe(32),'MAINT_ADMIN_PASSWORD':secrets.token_urlsafe(32),'MAINT_OWNER_PASSWORD':secrets.token_urlsafe(32),'MAINT_OIDC_CLIENT_SECRET':secrets.token_urlsafe(32),'FACTORY_PROVISIONER_SECRET':secrets.token_urlsafe(32),'MAINT_TUNNEL_TOKEN':'','FACTORY_STATE':'/var/lib/universal-sandbox-factory','FACTORY_MAX_UPLOAD':'536870912','FACTORY_MAX_EXPANDED':'2147483648','FACTORY_MAX_FILES':'100000','FACTORY_MEMORY':'2g','FACTORY_CPUS':'2','FACTORY_PIDS':'512'}
    scopes=[{'name':s,'description':d,'protocol':'openid-connect','attributes':{'include.in.token.scope':'true','display.on.consent.screen':'true'}} for s,d in [('maintenance:admin','Manage the dedicated sandbox infrastructure and deploy child MCPs'),('factory:use','Use the selected child MCP')]]
    provisioner={'clientId':'factory-provisioner','secret':'${FACTORY_PROVISIONER_SECRET}','enabled':True,'protocol':'openid-connect','publicClient':False,'clientAuthenticatorType':'client-secret','standardFlowEnabled':False,'directAccessGrantsEnabled':False,'implicitFlowEnabled':False,'serviceAccountsEnabled':True,'fullScopeAllowed':True,'defaultClientScopes':['roles'],'protocolMappers':[{'name':'factory-realm-management-roles','protocol':'openid-connect','protocolMapper':'oidc-usermodel-client-role-mapper','config':{'usermodel.clientRoleMapping.clientId':'realm-management','claim.name':'resource_access.realm-management.roles','jsonType.label':'String','multivalued':'true','access.token.claim':'true','lightweight.claim':'true','id.token.claim':'false','userinfo.token.claim':'false'}}]}
    realm={'realm':'maintenance','enabled':True,'sslRequired':'external','registrationAllowed':False,'resetPasswordAllowed':False,'bruteForceProtected':True,'accessTokenLifespan':300,'revokeRefreshToken':True,'refreshTokenMaxReuse':1,'users':[{'username':'maintenance-owner','realmRoles':['offline_access'],'enabled':True,'emailVerified':True,'firstName':'Maintenance','lastName':'Owner','email':'maintenance-owner@example.invalid','credentials':[{'type':'password','value':'${MAINT_OWNER_PASSWORD}','temporary':False}]},{'username':'service-account-factory-provisioner','enabled':True,'serviceAccountClientId':'factory-provisioner','clientRoles':{'realm-management':['manage-clients','view-clients']}}],'clients':[client('maintenance-chatgpt','${MAINT_OIDC_CLIENT_SECRET}',callback,['profile','maintenance:admin'],'https://'+maint+'/mcp'),provisioner],'clientScopes':scopes,'scopeMappings':[{'client':'maintenance-chatgpt','roles':['offline_access']},{'clientScope':'offline_access','roles':['offline_access']}]}
    with os.fdopen(os.open(env,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as f: f.write('\n'.join(f'{k}={v}' for k,v in values.items())+'\n')
    realmfile.write_text(json.dumps(realm,indent=2)+'\n'); realmfile.chmod(0o644)
    return values

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('--root',type=Path,required=True); p.add_argument('--maintenance-host',type=hostname,required=True); p.add_argument('--auth-host',type=hostname,required=True); p.add_argument('--factory-zone',type=hostname,required=True); p.add_argument('--callback',default='https://chatgpt.com/connector_platform_oauth_redirect'); p.add_argument('--maint-port',type=int,default=18775); p.add_argument('--auth-port',type=int,default=18776); p.add_argument('--kc-port',type=int,default=8786); a=p.parse_args()
    generate(a.root,a.maintenance_host,a.auth_host,a.factory_zone,a.callback,a.maint_port,a.auth_port,a.kc_port)
    print('Independent maintenance configuration generated; secrets in .maintenance.env (0600).')
