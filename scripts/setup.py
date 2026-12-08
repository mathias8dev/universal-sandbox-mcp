#!/usr/bin/env python3
"""Generate private deployment configuration; never put the generated files in Git."""
import argparse, json, os, re, secrets
from pathlib import Path
from urllib.parse import urlparse
ROOT=Path(__file__).resolve().parents[1]

def host(value):
    value=value.strip().lower()
    if not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?',value) or '.' not in value or '..' in value:
        raise argparse.ArgumentTypeError('A public DNS hostname without scheme/path is required')
    return value

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mcp-host',required=True,type=host)
    p.add_argument('--auth-host',required=True,type=host)
    p.add_argument('--mcp-port',type=int,default=18765)
    p.add_argument('--auth-port',type=int,default=18766)
    p.add_argument('--redirect-uri',default='https://chatgpt.com/connector_platform_oauth_redirect')
    args=p.parse_args()
    if any(not 1024 <= p <= 65535 for p in (args.mcp_port,args.auth_port)) or args.mcp_port==args.auth_port: p.error('Choose distinct unprivileged ports')
    redirect=urlparse(args.redirect_uri)
    if args.mcp_host==args.auth_host or redirect.scheme!='https' or not redirect.netloc or redirect.fragment:
        p.error('Use two distinct hostnames and an exact HTTPS callback URI')
    env=ROOT/'.env'; realm_path=ROOT/'deploy/realm.generated.json'
    if env.exists() or realm_path.exists(): p.error('Configuration already exists; refusing to overwrite credentials.')
    values={
        'MCP_HOST':args.mcp_host,'AUTH_HOST':args.auth_host,'MCP_PORT':str(args.mcp_port),'AUTH_PORT':str(args.auth_port),'DB_PASSWORD':secrets.token_urlsafe(32),
        'ADMIN_PASSWORD':secrets.token_urlsafe(32),'OWNER_PASSWORD':secrets.token_urlsafe(32),
        'OIDC_CLIENT_SECRET':secrets.token_urlsafe(32),'ARTIFACT_SIGNING_KEY':secrets.token_hex(32),
        'TUNNEL_TOKEN':'','RUNNER_TOKEN':secrets.token_urlsafe(32),
        'RUNNER_MEMORY':'0','RUNNER_CPUS':'0','RUNNER_PIDS':'-1',
        'MAX_TOOL_BYTES':'0','MAX_IMAGE_BYTES':'0','MAX_INITIAL_WAIT':'0','MAX_LIST_ITEMS':'0',
        'TMUX_HISTORY_LIMIT':'100000','TMUX_TIMEOUT':'0','MAX_ARTIFACT_TTL':'86400',
        'GATEWAY_CALL_TIMEOUT':'0','GATEWAY_TRANSFER_TIMEOUT':'0','RUNNER_CONNECT_TIMEOUT':'10',
        'RUNNER_BASE':'ubuntu:24.04','KVM_CPUS':'auto','KVM_RAM_MB':'auto','KVM_DISK_GB':'100'}
    aud='https://'+args.mcp_host+'/mcp'
    # A single dedicated OAuth client with a single audience. PKCE S256 is required.
    realm={
        'realm':'sandbox','enabled':True,'sslRequired':'external','registrationAllowed':False,
        'resetPasswordAllowed':False,'rememberMe':False,'bruteForceProtected':True,
        'failureFactor':5,'waitIncrementSeconds':60,'maxFailureWaitSeconds':900,
        'accessTokenLifespan':300,'ssoSessionIdleTimeout':1800,'ssoSessionMaxLifespan':86400,
        'offlineSessionIdleTimeout':2592000,'revokeRefreshToken':True,'refreshTokenMaxReuse':1,
        'users':[{'username':'sandbox-owner','realmRoles':['offline_access'],'enabled':True,'emailVerified':True,'firstName':'Sandbox','lastName':'Owner',
                  'email':'sandbox-owner@example.invalid','credentials':[{'type':'password','value':values['OWNER_PASSWORD'],'temporary':False}]}],
        'clients':[{'clientId':'sandbox-chatgpt','name':'Universal Sandbox ChatGPT','enabled':True,
                    'protocol':'openid-connect','publicClient':False,'secret':values['OIDC_CLIENT_SECRET'],
                    'clientAuthenticatorType':'client-secret','standardFlowEnabled':True,'implicitFlowEnabled':False,
                    'directAccessGrantsEnabled':False,'serviceAccountsEnabled':False,'consentRequired':True,
                    'redirectUris':[args.redirect_uri],'webOrigins':[],'attributes':{'pkce.code.challenge.method':'S256'},
                    'defaultClientScopes':['profile','sandbox:execute'],'optionalClientScopes':['offline_access','email'],
                    'fullScopeAllowed':True,'protocolMappers':[{'name':'owner-username','protocol':'openid-connect','protocolMapper':'oidc-usermodel-property-mapper','config':{'user.attribute':'username','claim.name':'preferred_username','jsonType.label':'String','access.token.claim':'true','id.token.claim':'false','userinfo.token.claim':'false'}},{'name':'usm-subject','protocol':'openid-connect','protocolMapper':'oidc-sub-mapper','config':{'access.token.claim':'true','lightweight.claim':'true','introspection.token.claim':'true'}}]}],
        'scopeMappings':[{'client':'sandbox-chatgpt','roles':['offline_access']},{'clientScope':'offline_access','roles':['offline_access']}],
        'clientScopes':[{'name':'sandbox:execute','description':'Full access to the isolated execution container',
                         'protocol':'openid-connect','attributes':{'include.in.token.scope':'true','display.on.consent.screen':'true'},
                         'protocolMappers':[{'name':'sandbox-audience','protocol':'openid-connect','protocolMapper':'oidc-audience-mapper',
                                             'consentRequired':False,'config':{'included.custom.audience':aud,'id.token.claim':'false','access.token.claim':'true'}}]}]
    }
    # Realm import runs as UID 1000 in the official Keycloak container. A generated
    # plaintext password file must be readable by the container; keep the directory private.
    # Use placeholders rather than persisting the owner password/client secret twice.
    realm['users'][0]['credentials'][0]['value']='${OWNER_PASSWORD}'
    realm['clients'][0]['secret']='${OIDC_CLIENT_SECRET}'
    with os.fdopen(os.open(env,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as f:
        f.write('\n'.join(f'{k}={v}' for k,v in values.items())+'\n')
    realm_path.write_text(json.dumps(realm,indent=2)+'\n')
    print('Configuration generated. Secrets are stored in .env (mode 0600).')
    print('MCP URL: '+aud+'\nClient ID: sandbox-chatgpt\nUsername: sandbox-owner\nCallback: '+args.redirect_uri)
    print('Copy the OWNER_PASSWORD and OIDC_CLIENT_SECRET from .env when connecting.')
if __name__=='__main__': main()
