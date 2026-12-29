#!/usr/bin/env python3
"""Real integration gate for a deployed Universal Sandbox V3.3; no mocked tokens.
Only fixed, harmless calls; never change server security or existing ChatGPT grants.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import secrets
import sys
import time
from pathlib import Path

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

SPEC = importlib.util.spec_from_file_location('usm_oauth', Path(__file__).with_name('check-mcp-oauth.py'))
oauth = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(oauth)
CheckError = oauth.CheckError

READ = {
    'sandbox': set('get_job_status list_jobs read_terminal list_terminals list_files read_file file_info system_info read_image open_file_manager'.split()),
    'maintenance': set('infrastructure_status infrastructure_logs list_mcps mcp_logs job_status search_mcps discover_mcp_tools describe_mcp_tool check_mcp_health refresh_mcp_registry list_mcp_dependencies invoke_mcp_read_tool list_mcp_versions'.split()),
}
WRITE = {
    'sandbox': set('execute_command execute_python start_job cancel_job open_terminal send_terminal terminal_key close_terminal create_workspace write_file remove_file download_file http_request browser_execute publish_artifact create_upload_url'.split()),
    'maintenance': set('restart_service repair_infrastructure rebuild_service create_kvm_snapshot restore_kvm_snapshot resize_kvm prepare_mcp_upload deploy_mcp rollback_mcp stop_mcp start_mcp register_external_mcp unregister_external_mcp authorize_mcp_tools revoke_mcp_tools invoke_mcp_tool export_mcp_source export_mcp_bundle import_mcp_bundle rebuild_mcp_source'.split()),
}
SANDBOX_CLOUD_READ = {
    'cloud_copy_status', 'storage_analyze_usage', 'storage_backup_status', 'storage_directory_size',
    'storage_download_file', 'storage_exists', 'storage_file_info', 'storage_find_duplicates',
    'storage_get_quota', 'storage_health', 'storage_job_status', 'storage_list_files',
    'storage_list_jobs', 'storage_list_trash', 'storage_list_versions', 'storage_read_text',
    'storage_stats', 'storage_transfer_diagnostics', 'storage_transfer_status', 'storage_tree',
    'storage_verify_integrity', 'storage_watch_status', 'storage_list_watches',
}
SANDBOX_CLOUD_WRITE = {
    'storage_watch_folder', 'storage_update_watch', 'storage_pause_watch', 'storage_resume_watch',
    'release_workspace_file', 'restore_cloud_file_to_workspace',
    'copy_workspace_file_to_cloud', 'storage_abort_upload', 'storage_append_file',
    'storage_archive_file', 'storage_audit_recovery', 'storage_batch_operations', 'storage_cancel_job',
    'storage_cleanup', 'storage_clear_cache', 'storage_collect_garbage', 'storage_complete_upload',
    'storage_compress_file', 'storage_copy_directory', 'storage_copy_file', 'storage_create_directory',
    'storage_delete_directory', 'storage_delete_file', 'storage_discard_job_work',
    'storage_empty_trash', 'storage_evict_file', 'storage_evict_files', 'storage_export_file',
    'storage_hydrate_file', 'storage_move_directory', 'storage_offload_file', 'storage_prepare_upload',
    'storage_rename_file', 'storage_repair_file', 'storage_restore_file', 'storage_restore_trash',
    'storage_restore_version', 'storage_retry_job', 'storage_revoke_share', 'storage_run_pending_jobs',
    'storage_run_pending_watches', 'storage_save_file', 'storage_scan_watch', 'storage_set_metadata',
    'storage_set_quota', 'storage_share_file', 'storage_sign_upload_part', 'storage_trash_file',
    'storage_unwatch', 'storage_update_file', 'storage_upload_part', 'storage_write_text',
}
VERSION = '2025-06-18'
INIT = {'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':VERSION,'capabilities':{},'clientInfo':{'name':'usm-integration-test','version':'1.0'}}}


def require(condition, message):
    if not condition:
        raise CheckError(message)


def assert_inventory(tools, realm, *, require_cloud=False, encrypted=False):
    names = [t.get('name') for t in tools if isinstance(t, dict)]
    require(len(names) == len(tools) and all(isinstance(n,str) for n in names) and len(names) == len(set(names)), 'Malformed or duplicate tool name')
    cloud_tools = SANDBOX_CLOUD_READ | SANDBOX_CLOUD_WRITE
    if encrypted:
        cloud_tools = cloud_tools - {"storage_export_file", "storage_sign_upload_part", "storage_share_file", "storage_revoke_share"}
    cloud = cloud_tools & set(names) if realm == 'sandbox' else set()
    require(not require_cloud or cloud, 'Cloud tool inventory is missing')
    require(not cloud or cloud == cloud_tools, 'Incomplete cloud file tool inventory')
    readonly = READ[realm] | (cloud & SANDBOX_CLOUD_READ)
    write = WRITE[realm] | (cloud & SANDBOX_CLOUD_WRITE)
    expected = readonly | write
    missing, extra = expected - set(names), set(names) - expected
    require(not missing and not extra, 'Tool inventory mismatch: missing='+','.join(sorted(missing))+'; unexpected='+','.join(sorted(extra)))
    contracts = {
        "storage_watch_folder":{"policy","provider","delete_remote","release_local","exclude","interval_seconds"},
        "storage_update_watch":{"policy","watch","delete_remote","release_local"},
        "storage_set_metadata":{"expected_metadata","expected_sha256"},
        "storage_list_jobs":{"recent_first","after","limit"},
        "copy_workspace_file_to_cloud":{"policy","mode","destination"},
        "list_files":{"revision","offset","limit"},
    }
    for t in tools:
        name = t['name']
        schema = t.get('inputSchema')
        require(isinstance(schema, dict) and schema.get('type')=='object', name+': missing object inputSchema')
        if cloud and name in contracts:
            require(contracts[name]<=set(schema.get("properties",{})) and schema.get("additionalProperties") is False,
                    name+": storage contract is out of date")
        try:
            Draft202012Validator.check_schema(schema)
            if 'outputSchema' in t:
                Draft202012Validator.check_schema(t['outputSchema'])
        except SchemaError:
            raise CheckError(name+': invalid JSON Schema') from None
        require(isinstance(t.get('description'),str) and bool(t['description'].strip()),name+': missing description')
        ann = t.get('annotations',{})
        require(isinstance(ann,dict) and ann.get('readOnlyHint') is (name in readonly),name+': incorrect readOnlyHint')
    print(f'Inventory: {len(tools)} tools; {len(readonly)} read-only, {len(write)} write/action; schemas and annotations OK', flush=True)
    return bool(cloud)


def init_headers(extra, token=None):
    h={'Accept':'application/json, text/event-stream','Origin':'https://chatgpt.com',**extra}
    if token is not None:
        h['Authorization']='Bearer '+token
    return h


def expect_denied(url, extra, resource, token=None):
    status, h, _ = oauth.http(url, payload=INIT, headers=init_headers(extra, token))
    expected = resource.removesuffix('/mcp')+'/.well-known/oauth-protected-resource/mcp'
    require(status==401 and expected in h.get('WWW-Authenticate',''),f'Expected OAuth 401 challenge, got {status}')


class Session:
    def __init__(self,url,extra,token):
        self.url=url; self.headers=init_headers(extra,token); self.id=0
    def rpc(self,method,params=None):
        self.id+=1
        payload={'jsonrpc':'2.0','id':self.id,'method':method}
        if params is not None: payload['params']=params
        status,h,raw=oauth.http(self.url,payload=payload,headers=self.headers)
        response=oauth.require_json(status,h,raw,method)
        require(response.get('jsonrpc')=='2.0' and response.get('id')==self.id and 'error' not in response and isinstance(response.get('result'),dict), method+': invalid JSON-RPC response')
        if h.get('MCP-Session-Id'): self.headers['MCP-Session-Id']=h['MCP-Session-Id']
        return response['result']
    def initialize(self):
        result=self.rpc('initialize',INIT['params'])
        require(isinstance(result.get('serverInfo'),dict) and 'tools' in result.get('capabilities',{}),'Server did not advertise tools capability')
        require(isinstance(result.get('protocolVersion'),str) and bool(result['protocolVersion']),'Missing negotiated protocol version')
        self.headers['MCP-Protocol-Version']=result['protocolVersion']
        status,_,_=oauth.http(self.url,payload={'jsonrpc':'2.0','method':'notifications/initialized'},headers=self.headers)
        require(status in (200,202,204),'initialized notification failed')
    def list_tools(self):
        cursor=None; seen=set(); tools=[]
        while True:
            result=self.rpc('tools/list',{'cursor':cursor} if cursor else {})
            require(isinstance(result.get('tools'),list),'tools/list missing tools array')
            tools.extend(result['tools']); cursor=result.get('nextCursor')
            if not cursor: return tools
            require(isinstance(cursor,str) and cursor not in seen,'Invalid/repeated pagination cursor')
            seen.add(cursor)
    def call(self,name,args):
        result=self.rpc('tools/call',{'name':name,'arguments':args})
        return decode_tool_result(name,result)


def decode_tool_result(name,result):
    """Decode the SDK's structured and legacy text-block representations.

    list_mcps has a bare `list` return annotation. Some MCP SDK versions
    serialize that as zero or more TextContent blocks (one per item), not
    a single JSON array. Do not generalize this exception to other tools.
    """
    require(result.get('isError',False) is False,name+': server returned tool error')
    blocks=result.get('content')
    require(isinstance(blocks,list),name+': missing or invalid content array')
    if 'structuredContent' in result:
        value=result['structuredContent']
        require(isinstance(value,dict),name+': structuredContent must be an object')
        if set(value)=={'result'}:
            value=value['result']
    else:
        require(all(isinstance(block,dict) and block.get('type')=='text'
                    and isinstance(block.get('text'),str) for block in blocks),
                name+': expected JSON text blocks')
        try:
            values=[json.loads(block['text']) for block in blocks]
        except ValueError:
            raise CheckError(name+': result is not JSON') from None
        if name=='list_mcps':
            # [] is the valid representation of an empty child registry.
            if len(values)==1 and isinstance(values[0],list):
                value=values[0]
            elif len(values)==1 and isinstance(values[0],dict) and set(values[0])=={'result'}:
                value=values[0]['result']
            else:
                value=values
        else:
            require(len(values)==1,name+': expected one JSON result')
            value=values[0]
            if isinstance(value,dict) and set(value)=={'result'}:
                value=value['result']
    if name=='list_mcps':
        # Validate actual public records, not just the list container. Never
        # print record contents, which may contain deployment metadata.
        require(isinstance(value,list),name+': expected list')
        require(all(isinstance(entry,dict)
                    and isinstance(entry.get('name'),str) and bool(entry['name'])
                    and isinstance(entry.get('url'),str) and entry['url'].startswith('https://')
                    and isinstance(entry.get('client_id'),str) and bool(entry['client_id'])
                    and type(entry.get('published')) is bool
                    and 'active' in entry and 'previous' in entry
                    for entry in value),name+': invalid child MCP record')
    return value


def check_read(session,realm,*,cloud=False):
    if realm=='sandbox':
        value=session.call('list_files',{'path':'.','limit':1})
        require(isinstance(value,dict) and isinstance(value.get('entries'),list) and isinstance(value.get('total'),int),'list_files: unexpected result')
        explorer=session.call('open_file_manager',{})
        sources = explorer.get('sources') if isinstance(explorer, dict) else None
        require(isinstance(sources, list) and any(
            isinstance(source, dict) and source.get('id') == 'local'
            and source.get('kind') == 'files' and source.get('available') is True
            and source.get('list_tool') == 'list_files'
            and source.get('read_tool') == 'read_file'
            and source.get('download_tool') == 'publish_artifact'
            for source in sources),
                'open_file_manager: unexpected workspace tools')
        require(any(isinstance(source,dict) and source.get('id')=='cloud'
                    and source.get('available') is cloud for source in sources),
                'open_file_manager: Cloud source does not match the tool inventory')
        if cloud:
            stats=session.call('storage_stats',{})
            require(isinstance(stats,dict) and all(type(stats.get(key)) is int and stats[key]>=0
                    for key in ('files','logical_bytes','encoded_cloud_bytes')), 'storage_stats: invalid counters')
            health=session.call('storage_health',{})
            require(isinstance(health,dict) and all(health.get(key) is True for key in ('catalog','cloud','provider')) and all(item is True for item in health.values()),
                    'storage_health: catalog or provider unavailable')
            print('Cloud owner statistics and provider health: OK',flush=True)
        info=session.call('system_info',{})
        require(isinstance(info,dict) and bool(info.get('job_id')),'system_info: runner did not return a job')
        info=wait_job(session,info)
        require(info.get('state')=='succeeded' and info.get('exit_code')==0 and bool(info.get('stdout',{}).get('data')),'system_info: runner failed')
    else:
        value=session.call('infrastructure_status',{})
        require(isinstance(value,dict) and isinstance(value.get('services'),dict) and value.get('mode') in ('docker','gpu','kvm'),'infrastructure_status: unexpected result')
        for name in ('runner','gateway','keycloak','db'):
            item=value['services'].get(name,{})
            require(item.get('status')=='running' and item.get('health') in (None,'healthy'),name+': service is not running/healthy')
        storage=value["services"]["gateway"].get("storage",{})
        if cloud:
            require(isinstance(storage, dict) and storage.get("configured") is True
                    and storage.get("degraded") is False,
                    "Gateway storage must confirm a configured, healthy Cloud provider")
        if storage:
            require(isinstance(storage, dict), "Invalid gateway storage status")
            require(storage.get("ok") is True and not storage.get("degraded")
                    and (not storage.get("configured") or storage.get("runner_compatible") is True),
                    "Gateway storage or runner bridge is unavailable")
        value=session.call('list_mcps',{})
        require(isinstance(value,list),'list_mcps: expected list')
        print(f'Child MCP registry: OK ({len(value)} entries)',flush=True)
    print('Read-only tools: OK',flush=True)


def wait_job(session,job):
    require(isinstance(job,dict) and isinstance(job.get('job_id'),str),'Expected runner job ID')
    deadline=time.monotonic()+60
    while job.get('state') in ('running','cancelling') and time.monotonic()<deadline:
        time.sleep(0.5)
        job=session.call('get_job_status',{'job_id':job['job_id']})
    return job


def check_execution(session):
    marker='USM_E2E_'+secrets.token_hex(12)
    job=wait_job(session,session.call('execute_command',{'command':"printf '%s' "+marker,'cwd':'.','wait_seconds':5}))
    require(job.get('state')=='succeeded' and job.get('exit_code')==0 and job.get('stdout',{}).get('data')==marker,'execute_command: fixed smoke command failed')
    path='.usm-e2e-'+secrets.token_hex(16)+'.txt'
    written=False
    try:
        result=session.call('write_file',{'path':path,'data':marker})
        written=True
        require(isinstance(result,dict) and result.get('size')==len(marker),'write_file: wrong size')
        result=session.call('read_file',{'path':path})
        require(isinstance(result,dict) and result.get('data')==marker,'read_file: content mismatch')
    finally:
        if written:
            result=session.call('remove_file',{'path':path,'recursive':False})
            require(isinstance(result,dict) and result.get('removed')==path,'Temporary test file cleanup failed')
    print('Execution + temporary file round trip: OK (job logs retained)',flush=True)


def require_token_claims(token, **expected):
    checks=oauth.jwt_diagnostics(token,**expected)
    require(isinstance(checks,dict) and bool(checks),'Unable to decode access JWT for claim diagnostics')
    failed=[name for name,ok in checks.items() if not ok]
    require(not failed,'JWT claims missing/invalid: '+', '.join(failed))


def authorize(realm):
    root=oauth.ROOT if realm=='sandbox' else oauth.CONTROL
    cfg=oauth.env(root/('.env' if realm=='sandbox' else '.maintenance.env'))
    host=cfg['MCP_HOST' if realm=='sandbox' else 'MAINT_HOST']
    issuer='https://'+cfg['AUTH_HOST']+'/realms/sandbox' if realm=='sandbox' else cfg['MAINT_ISSUER']
    resource='https://'+host+'/mcp'
    scope='sandbox:execute' if realm=='sandbox' else 'maintenance:admin'
    client=realm+'-chatgpt'; owner=realm+'-owner'
    secret=cfg['OIDC_CLIENT_SECRET' if realm=='sandbox' else 'MAINT_OIDC_CLIENT_SECRET']
    port=int(cfg.get('MCP_PORT' if realm=='sandbox' else 'MAINT_PORT','18765' if realm=='sandbox' else '18775'))
    md=oauth.require_json(*oauth.http('https://'+host+'/.well-known/oauth-protected-resource/mcp'),'Protected resource metadata')
    require(md.get('resource')==resource and issuer in md.get('authorization_servers',[]) and scope in md.get('scopes_supported',[]),'OAuth protected-resource metadata mismatch')
    md=oauth.require_json(*oauth.http(issuer+'/.well-known/openid-configuration'),'OIDC metadata')
    require(md.get('issuer')==issuer and 'S256' in md.get('code_challenge_methods_supported',[]) and 'offline_access' in md.get('scopes_supported',[]),'OIDC metadata mismatch or offline_access missing')
    with oauth.load_kc()(root,realm) as kc:
        tokens=oauth.obtain_token(kc,md,issuer=issuer,resource=resource,client_id=client,scope=scope,secret=secret,offline=True,return_tokens=True)
    token=tokens['access_token']
    require_token_claims(token,issuer=issuer,resource=resource,client_id=client,owner=owner,scope=scope)
    endpoint=oauth.safe_url(issuer,md['token_endpoint'])
    refreshed=oauth.require_json(*oauth.http(endpoint,form={'grant_type':'refresh_token','refresh_token':tokens['refresh_token'],'client_id':client,'client_secret':secret}), 'OAuth refresh exchange')
    require(isinstance(refreshed.get('access_token'),str) and bool(refreshed['access_token']),'Refresh failed to return access token')
    print('Refreshed access token claims:',flush=True)
    require_token_claims(refreshed['access_token'],issuer=issuer,resource=resource,client_id=client,owner=owner,scope=scope)
    return resource, f'http://127.0.0.1:{port}/mcp', {'Host':host}, token, refreshed['access_token']


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--realm',choices=['both','sandbox','maintenance'],default='both')
    p.add_argument('--read-only',action='store_true',help='Skip fixed sandbox command and temporary file round trip; does not certify write actions')
    p.add_argument('--require-cloud',action='store_true',help='Require all Cloud tools during sandbox verification')
    p.add_argument('--encrypted',action='store_true',help='Require the protected Cloud profile without signed data links')
    args=p.parse_args()
    settings = Path("/opt/universal-sandbox/control/.env")
    config = settings.read_text().splitlines() if settings.is_file() else []
    configured = {line.partition("=")[0] for line in config if line.partition("=")[2].strip()}
    encrypted = args.encrypted or bool(configured & {"UNIVERSAL_SANDBOX_STORAGE_KEYRING","UNIVERSAL_SANDBOX_STORAGE_KEYRING_FILE"})
    cloud_expected = args.require_cloud or encrypted or any(key.startswith("UNIVERSAL_SANDBOX_B2_") for key in configured)
    require(os.geteuid()==0,'Run using the operator task with sudo')
    realms=['sandbox','maintenance'] if args.realm=='both' else [args.realm]
    contexts={}; failures=[]
    for realm in realms:
        print('\n=== REAL OAUTH '+realm+' ===',flush=True)
        try:
            contexts[realm]=authorize(realm)
            resource,local,headers,token,refreshed=contexts[realm]
            for label,url,extra in [('local',local,headers),('public',resource,{})]:
                print(f'\n=== {realm}: {label} ===',flush=True)
                expect_denied(url,extra,resource)
                expect_denied(url,extra,resource,'invalid-test-token')
                print('Missing / invalid token rejected: OK')
                require_cloud=cloud_expected and realm=='sandbox'
                session=Session(url,extra,token); session.initialize()
                cloud=assert_inventory(session.list_tools(),realm,require_cloud=require_cloud, encrypted=encrypted)
                check_read(session,realm,cloud=cloud or cloud_expected)
                renewed=Session(url,extra,refreshed); renewed.initialize()
                assert_inventory(renewed.list_tools(),realm,require_cloud=cloud or require_cloud,encrypted=encrypted)
                print('Refreshed token accepted: OK')
                if realm=='sandbox' and label=='public' and not args.read_only:
                    check_execution(renewed)
        except (CheckError, RuntimeError, OSError, ValueError, KeyError) as e:
            failures.append(realm)
            print('FAILED:',str(e) if isinstance(e,CheckError) else type(e).__name__,flush=True)
    if set(contexts)=={'sandbox','maintenance'}:
        try:
            for realm,other in [('sandbox','maintenance'),('maintenance','sandbox')]:
                resource,local,headers,_,_=contexts[realm]
                for url,extra in [(resource,{}),(local,headers)]: expect_denied(url,extra,resource,contexts[other][3])
            print('Cross-realm token rejection: OK')
        except CheckError as e:
            failures.append('cross-realm'); print('FAILED:',e)
    require(not failures,'Integration gate FAILED: '+', '.join(failures))
    print('\nSERVER INTEGRATION PASS ('+args.realm+(' / read-only' if args.read_only else '')+')')
    print('CHATGPT TOOL IMPORT / ACTUAL IN-CHAT ACTION: NOT TESTED. Account restrictions apply.')
    print('No child build/deploy, snapshots, destructive maintenance or rollback exercised.')


if __name__=='__main__':
    try: main()
    except (CheckError,RuntimeError,KeyError,ValueError,OSError,KeyboardInterrupt) as e:
        print('Check failed:',str(e) if isinstance(e,CheckError) else type(e).__name__,file=sys.stderr)
        sys.exit(1)
