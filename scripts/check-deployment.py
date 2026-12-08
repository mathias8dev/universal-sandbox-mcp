#!/usr/bin/env python3
"""Check deployed HTTPS endpoints. Optional OAuth bearer token: MCP_ACCESS_TOKEN."""
import argparse,json,os,urllib.request,urllib.error
from urllib.parse import urlparse

def request(url,body=None,token=None):
    headers={'Accept':'application/json, text/event-stream'}
    if body is not None: headers.update({'Content-Type':'application/json','MCP-Protocol-Version':'2025-06-18'})
    if token: headers['Authorization']='Bearer '+token
    req=urllib.request.Request(url,data=json.dumps(body).encode() if body is not None else None,headers=headers)
    try:
        with urllib.request.urlopen(req,timeout=30) as r: return r.status,r.headers,r.read().decode()
    except urllib.error.HTTPError as e: return e.code,e.headers,e.read().decode()

def main():
    parser=argparse.ArgumentParser(description=__doc__); parser.add_argument('mcp_url'); parser.add_argument('--execute',action='store_true'); a=parser.parse_args()
    url=a.mcp_url.rstrip('/'); parsed=urlparse(url); base=f'{parsed.scheme}://{parsed.netloc}'
    assert parsed.scheme=='https' and parsed.path=='/mcp','Expected HTTPS /mcp URL'
    code,_,body=request(base+'/health'); assert code==200,body
    print('Health: OK')
    init={'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'sandbox-check','version':'1.0'}}}
    code,h,body=request(url,init); assert code==401 and 'resource_metadata' in h.get('WWW-Authenticate',''),body
    print('Anonymous MCP access rejected: OK')
    code,_,body=request(base+'/.well-known/oauth-protected-resource/mcp'); assert code==200,body
    metadata=json.loads(body); assert metadata['resource']==url,metadata
    issuer=metadata['authorization_servers'][0]
    i=urlparse(issuer)
    code,_,body=request(i.scheme+'://'+i.netloc+'/.well-known/oauth-authorization-server'+i.path); assert code==200,body
    auth=json.loads(body); assert auth['issuer']==issuer,auth
    assert 'S256' in auth['code_challenge_methods_supported'],auth
    print('OAuth discovery and PKCE: OK')
    token=os.environ.get('MCP_ACCESS_TOKEN')
    if not token:
        print('Authenticated MCP not tested: set MCP_ACCESS_TOKEN to a legitimate OAuth access token.'); return
    code,_,body=request(url,init,token); assert code==200 and 'result' in json.loads(body),body
    code,_,body=request(url,{'jsonrpc':'2.0','method':'notifications/initialized'},token); assert code in (200,202,204),body
    code,_,body=request(url,{'jsonrpc':'2.0','id':2,'method':'tools/list'},token); assert code==200,body
    tools={t['name'] for t in json.loads(body)['result']['tools']}; assert 'execute_command' in tools,tools
    print('Authenticated MCP tools:',len(tools))
    if a.execute:
        code,_,body=request(url,{'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'execute_command','arguments':{'command':'printf sandbox-ok'}}},token)
        assert code==200 and 'sandbox-ok' in body and not json.loads(body)['result'].get('isError'),body
        print('MCP command execution: OK')
if __name__=='__main__':main()
