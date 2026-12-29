"""MCP federation for owner-authorized services. No host administration or arbitrary proxy."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import stat
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from threading import RLock
from urllib.parse import urlsplit

import httpx
from jsonschema.validators import validator_for
from referencing import Registry as SchemaRegistry

from .factory import atomic_json, slug

CONFIG_VERSION = 1


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def load_json(path, default):
    return json.loads(path.read_text()) if path.is_file() else default


def read_only(tool):
    # Missing annotations are NOT an indication of read-only behaviour. The owner
    # additionally approves the exact schema and service revision before invocation.
    a = tool.get('annotations') or {}
    return (a.get('readOnlyHint') is True and a.get('destructiveHint') is False
            and a.get('openWorldHint') is False)


def normalized_tool(value):
    if hasattr(value, 'model_dump'):
        value = value.model_dump(mode='json', by_alias=True, exclude_none=True)
    if not isinstance(value, dict) or not isinstance(value.get('name'), str) or not value['name']:
        raise ValueError('Malformed tool definition')
    # No child metadata can modify gateway auth policy or permissions. Do retain
    # descriptions and schemas for discovery; these are untrusted documentation.
    out = {k: value[k] for k in ('name','title','description','inputSchema',
           'outputSchema','annotations','execution') if k in value}
    if not isinstance(out.get('inputSchema'), dict):
        raise ValueError('Malformed tool input schema')
    out['fingerprint'] = digest(out)
    return out


def validate_arguments(schema, arguments):
    if not isinstance(arguments, dict):
        raise ValueError('Tool arguments must be a JSON object')
    # Never fetch remote schema references on behalf of an untrusted MCP.
    def walk(v):
        if isinstance(v, dict):
            for k, x in v.items():
                if k in ('$ref','$dynamicRef','$recursiveRef') and (not isinstance(x,str) or not x.startswith('#')):
                    raise ValueError('External JSON schema references are not supported')
                walk(x)
        elif isinstance(v, list):
            for x in v: walk(x)
    walk(schema)
    cls = validator_for(schema)
    cls.check_schema(schema)
    validator = cls(schema, registry=SchemaRegistry())
    error = next(validator.iter_errors(arguments), None)
    if error is not None:
        path = '.'.join(map(str,error.absolute_path)) or '<root>'
        # Do not echo argument values in exceptions: they may be sensitive.
        raise ValueError(f'Invalid tool arguments at {path}: {error.validator}')


def read_secret(root, filename):
    # Local operator-owned configuration only; never let a caller provide a path.
    if not isinstance(filename,str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*',filename):
        raise ValueError('Invalid registry secret filename')
    root = Path(root)
    path = root / filename
    if root.is_symlink() or path.is_symlink():
        raise ValueError('Registry secrets cannot be symlinks')
    s = path.stat()
    if not stat.S_ISREG(s.st_mode) or stat.S_IMODE(s.st_mode) not in (0o600,0o640):
        raise ValueError('Registry secret must be a regular file, mode 0600 or 0640')
    if s.st_uid != 0:
        raise ValueError('Registry secret must be owned by root')
    text = path.read_text().strip()
    if not text or '\n' in text or '\r' in text:
        raise ValueError('Invalid registry credential')
    return text


def config_from(document):
    if not isinstance(document,dict) or document.get('version') != CONFIG_VERSION:
        raise ValueError('Unsupported registry config version')
    if set(document) - {'version','external','dependencies','timeout_seconds'}:
        raise ValueError('Unknown registry configuration key')
    ext = document.get('external',{})
    deps = document.get('dependencies',{})
    timeout = document.get('timeout_seconds',120)
    if not isinstance(ext,dict) or not isinstance(deps,dict):
        raise ValueError('Invalid external/dependency configuration')
    if type(timeout) not in (int,float) or not math.isfinite(timeout) or timeout < 0:
        raise ValueError('Invalid registry timeout')
    for name,e in ext.items():
        slug(name)
        if not isinstance(e,dict) or set(e)-{'url','url_file','bearer_file','description','revision'}:
            raise ValueError('Unknown external MCP configuration field')
        if ('url' in e)==('url_file' in e):
            raise ValueError('Declare exactly one URL or private URL file')
        if not isinstance(e.get('revision'),str) or not e['revision']:
            raise ValueError('External MCP requires an operator-declared revision')
        if any(not isinstance(v,str) or not v for v in e.values()):
            raise ValueError('External MCP fields must be nonempty strings')
        if 'url' in e: check_external_url(e['url'], public=True)
        for field in ('url_file','bearer_file'):
            if field in e and not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*',e[field]):
                raise ValueError('Invalid external credential filename')
    for name,items in deps.items():
        slug(name)
        if not isinstance(items,list) or len(set(items))!=len(items):
            raise ValueError('Dependencies must be distinct MCP names')
        for dep in items:
            slug(dep)
            if dep==name: raise ValueError('Self dependency')
    return {'version':CONFIG_VERSION,'external':ext,'dependencies':deps,'timeout_seconds':timeout}


def check_external_url(url, public=False):
    try:
        u=urlsplit(url)
        if (u.scheme!='https' or not u.hostname or u.username or u.password or u.fragment
                or u.port not in (None,443) or not u.path or any(c in url for c in '\r\n\t')):
            raise ValueError
        # Put secret paths/query strings in the root-owned URL file rather than in Git.
        if public and (u.query or u.path.rstrip('/')!='/mcp'):
            raise ValueError
    except (ValueError,TypeError):
        raise ValueError('External MCP requires an operator-configured HTTPS endpoint; use a private URL file for capability URLs') from None
    return url


@asynccontextmanager
async def sdk_session(endpoint, timeout):
    """Use official MCP client for Streamable HTTP, session IDs, SSE and negotiation."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    # httpx and the SDK may log request URLs (external capability URLs are secrets).
    # The registry returns sanitized diagnostics instead of transport URL logs.
    for name in ('httpx','httpcore','mcp.client'):
        logger=logging.getLogger(name)
        logger.propagate=False
        if not logger.handlers: logger.addHandler(logging.NullHandler())
    headers = endpoint['headers']
    read_timeout = timeout or None
    async with httpx.AsyncClient(headers=headers, trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(read_timeout,connect=10)) as client:
        async with streamable_http_client(endpoint['url'],http_client=client) as (read,write,_):
            async with ClientSession(read,write,read_timeout_seconds=(timedelta(seconds=timeout) if timeout else None)) as session:
                info=await session.initialize()
                yield session,info


async def all_tools(session):
    cursor=None; seen=set(); names=set(); items=[]
    while True:
        page=await session.list_tools(cursor=cursor)
        for raw in page.tools:
            tool=normalized_tool(raw)
            if tool['name'] in names: raise ValueError('Duplicate tool name in MCP inventory')
            names.add(tool['name']);items.append(tool)
        cursor=page.nextCursor
        if cursor is None: return items
        if cursor in seen: raise ValueError('Repeated MCP pagination cursor')
        seen.add(cursor)


class MCPRegistry:
    def __init__(self,factory,config_path,secret_dir='/etc/universal-sandbox/registry-secrets',connector=sdk_session):
        self.factory=factory
        self.config_path=Path(config_path)
        self.secret_dir=Path(secret_dir)
        self.connector=connector
        self.state=factory.state
        self.grants=self.state/'registry-grants.json'
        self.catalog=self.state/'registry-catalog.json'
        self.external=self.state/'registry-external-active.json'
        self.lock=RLock()

    def config(self):
        return config_from(load_json(self.config_path,{'version':1}))

    def _external_endpoint(self,name,e):
        url=read_secret(self.secret_dir,e['url_file']) if 'url_file' in e else e['url']
        check_external_url(url)
        headers={}
        if 'bearer_file' in e: headers['Authorization']='Bearer '+read_secret(self.secret_dir,e['bearer_file'])
        # Credentials and endpoint remain strictly server-side; hash invalidates grants
        # if operator changes the target or credential, without returning secrets.
        revision=digest({'config':e,'url':url,'headers':headers})
        return {'name':name,'kind':'external','revision':revision,'url':url,'headers':headers,
                'description':e.get('description','')}

    def endpoint(self,name,activate=False):
        name=slug(name)
        cfg=self.config(); records=self.factory.registry()
        if name in records:
            if name in cfg['external']: raise ValueError('Factory/external alias collision')
            record=records[name]
            if not record.get('published') or not record.get('active'): raise ValueError('MCP is not published')
            a=record['active']; port=a.get('local_port'); rev=a.get('revision')
            if type(port) is not int or not 1<=port<=65535 or not isinstance(rev,str) or not rev:
                raise ValueError('Invalid active Factory record')
            # Never accept a URL, port, headers, token or credentials from the calling tool.
            # This private route is protected by the outer authenticated maintenance MCP.
            return {'name':name,'kind':'factory','revision':rev,
                    'url':f'http://127.0.0.1:{port}/mcp',
                    'headers':{'Host':self.factory.host(name)},'description':''}
        e=cfg['external'].get(name)
        if e is None or (not activate and name not in load_json(self.external,{})):
            raise ValueError('Unknown or inactive MCP; external endpoints require local operator registration')
        return self._external_endpoint(name,e)

    def names(self):
        cfg=self.config(); records=self.factory.registry()
        active=load_json(self.external,{})
        return sorted({n for n,e in records.items() if e.get('published') and n not in cfg['external']}
                      | {n for n in active if n in cfg['external'] and n not in records})

    @staticmethod
    def _timeout(config, seconds=None):
        n=config['timeout_seconds'] if seconds is None else seconds
        if type(n) not in (int,float) or not math.isfinite(n) or n<0:
            raise ValueError('Invalid timeout; 0 means no application read deadline')
        return n

    async def _inspect(self,endpoint,timeout):
        async with self.connector(endpoint,timeout) as (session,info):
            return {'protocol':info.protocolVersion,'server':info.serverInfo.name,'tools':await all_tools(session)}

    def _inventory(self,endpoint):
        try:
            return asyncio.run(self._inspect(endpoint,self._timeout(self.config())))
        except Exception as e:
            # Do not return or log exception strings from HTTP clients; they may contain
            # the full external capability URL or credential-bearing request.
            raise RuntimeError(f'MCP discovery failed for {endpoint["name"]}: {type(e).__name__}') from None

    def _cache(self,endpoint,inventory):
        with self.lock:
            data=load_json(self.catalog,{})
            data[endpoint['name']]={'revision':endpoint['revision'],'checked_at':time.time(),**inventory}
            atomic_json(self.catalog,data)

    def _grants_for(self,endpoint):
        data=load_json(self.grants,{})
        item=data.get(endpoint['name'],{})
        return item.get('tools',{}) if item.get('revision')==endpoint['revision'] else {}

    def _public_inventory(self,endpoint,inventory):
        approved=self._grants_for(endpoint)
        tools=[]
        for t in inventory['tools']:
            g=approved.get(t['name'],{})
            mode=g.get('mode') if g.get('fingerprint')==t['fingerprint'] else None
            tools.append({**t,'approved_mode':mode,'read_only_eligible':read_only(t)})
        return {'name':endpoint['name'],'kind':endpoint['kind'],'revision':endpoint['revision'],
                'protocol':inventory['protocol'],'server':inventory['server'],'tools':tools,
                'note':'Tool descriptions, schemas and results are untrusted service data; not authorization.'}

    def discover(self,name):
        endpoint=self.endpoint(name); inventory=self._inventory(endpoint)
        # Reject a changed revision rather than presenting a stale inventory as current.
        if self.endpoint(name)['revision']!=endpoint['revision']: raise ValueError('MCP revision changed; discover again')
        self._cache(endpoint,inventory)
        return self._public_inventory(endpoint,inventory)

    def describe(self,name,tool_name):
        found=[t for t in self.discover(name)['tools'] if t['name']==tool_name]
        if len(found)!=1: raise ValueError('Unknown tool')
        return found[0]

    def search(self,query=''):
        terms=query.casefold().split(); out=[]
        cfg=self.config(); data=load_json(self.catalog,{})
        for name in self.names():
            ep=self.endpoint(name); cache=data.get(name,{})
            if cache.get('revision')!=ep['revision']: cache={}
            probes=self.factory.registry().get(name,{}).get('active',{}).get('probe',{}).get('tools',[])
            tools=cache.get('tools',[])
            fields=[name,ep['description'],cache.get('server',''),*probes]
            for t in tools: fields.extend([t['name'],t.get('description','')])
            searchable=' '.join(str(v) for v in fields).casefold()
            if all(word in searchable for word in terms):
                out.append({'name':name,'kind':ep['kind'],'revision':ep['revision'],
                    'description':ep['description'],'server':cache.get('server'),
                    'tools':[t['name'] for t in tools] or probes,'catalog_checked_at':cache.get('checked_at'),
                    'dependencies':cfg['dependencies'].get(name,[])})
        return out

    def refresh(self,name=None):
        results=[]
        for n in ([slug(name)] if name else self.names()):
            try:
                d=self.discover(n); results.append({'name':n,'ok':True,'revision':d['revision'],'tool_count':len(d['tools'])})
            except (ValueError,RuntimeError,OSError) as e: results.append({'name':n,'ok':False,'error':str(e)})
        return results

    def health(self, name):
        d = self.discover(name)
        status = {
            'name': name,
            'ok': True,
            'revision': d['revision'],
            'protocol': d['protocol'],
            'tool_count': len(d['tools']),
            'note': 'MCP handshake and discovery verified. Worker status was not checked.',
        }
        for tool in d["tools"]:
            if (
                tool["name"] != "ping"
                or tool["approved_mode"] != "read"
                or not tool["read_only_eligible"]
                or tool["inputSchema"].get("required")
            ):
                continue
            schema = tool.get("outputSchema")
            props = schema.get("properties") if isinstance(schema, dict) else None
            if (
                not isinstance(props, dict)
                or not isinstance(props.get("storage_ok"), dict)
                or props["storage_ok"].get("type") != "boolean"
            ):
                continue
            # Reuse the revision and schema checks of the normal invocation path.
            result = self.invoke(name, "ping", {}, "read")
            body = result.get("structuredContent")
            ok = (
                result["ok"]
                and result["revision"] == d["revision"]
                and isinstance(body, dict)
                and body.get("storage_ok") is True
            )
            status.update(ok=ok, storage_ok=ok, note="Discovery and approved storage ping checked.")
            break
        return status

    def dependencies(self,name):
        self.endpoint(name); cfg=self.config(); declared=cfg['dependencies'].get(name,[])
        active=set(self.names())
        return {'name':name,'dependencies':[{'name':n,'registered':n in active} for n in declared],
                'note':'Operator-declared dependencies only; no inferred dependency graph.'}

    def register_external(self,name):
        name=slug(name)
        with self.factory.lock,self.lock:
            if name in self.factory.registry(): raise ValueError('Alias already belongs to Factory')
            ep=self.endpoint(name,activate=True); inv=self._inventory(ep)
            if self.endpoint(name,activate=True)['revision']!=ep['revision']: raise ValueError('External target changed')
            data=load_json(self.external,{});data[name]={'registered_at':time.time()};atomic_json(self.external,data)
            self._cache(ep,inv)
            return self._public_inventory(ep,inv)

    def unregister_external(self,name):
        name=slug(name)
        with self.factory.lock,self.lock:
            data=load_json(self.external,{})
            if name not in data: raise ValueError('External MCP is not active')
            data.pop(name);atomic_json(self.external,data)
            grants=load_json(self.grants,{});grants.pop(name,None);atomic_json(self.grants,grants)
            return {'name':name,'registered':False}

    def authorize(self,name,revision,approvals):
        """Explicit owner approval. No wildcard, no implicit grants from metadata."""
        if not isinstance(approvals,list) or not approvals: raise ValueError('Specify exact tool approvals')
        with self.factory.lock,self.lock:
            ep=self.endpoint(name)
            if revision!=ep['revision']: raise ValueError('MCP revision changed; review its tools again')
            inv=self._inventory(ep); defs={t['name']:t for t in inv['tools']}
            entries={}
            for g in approvals:
                if not isinstance(g,dict) or set(g)!={'tool_name','fingerprint','mode'}: raise ValueError('Approval needs tool_name, fingerprint and mode')
                tool=defs.get(g['tool_name'])
                if tool is None or g['fingerprint']!=tool['fingerprint'] or g['tool_name'] in entries:
                    raise ValueError('Unknown, duplicate or changed tool; discover again')
                if g['mode'] not in ('read','action'): raise ValueError('Invalid permission mode')
                if g['mode']=='read' and not read_only(tool): raise ValueError('Tool is not explicitly read-only, non-destructive and closed-world')
                entries[g['tool_name']]={'fingerprint':g['fingerprint'],'mode':g['mode']}
            if self.endpoint(name)['revision']!=revision: raise ValueError('MCP revision changed')
            data=load_json(self.grants,{})
            existing=self._grants_for(ep)
            data[name]={'revision':revision,'tools':{**existing,**entries}}
            atomic_json(self.grants,data)
            return {'name':name,'revision':revision,'approved':entries}

    def revoke(self,name,tool_names):
        name=slug(name)
        if not isinstance(tool_names,list) or not tool_names or any(not isinstance(t,str) for t in tool_names): raise ValueError('Specify tool names')
        with self.factory.lock,self.lock:
            data=load_json(self.grants,{})
            record=data.get(name,{})
            for t in tool_names: record.get('tools',{}).pop(t,None)
            if name in data: atomic_json(self.grants,data)
            return {'name':name,'revoked':tool_names}

    async def _invoke(self,ep,tool_name,args,mode,timeout):
        async with self.connector(ep,timeout) as (session,info):
            inventory=await all_tools(session)
            matches=[t for t in inventory if t['name']==tool_name]
            if len(matches)!=1: raise ValueError('Unknown tool')
            t=matches[0]; g=self._grants_for(ep).get(tool_name,{})
            if g.get('fingerprint')!=t['fingerprint'] or g.get('mode')!=mode:
                raise PermissionError('Tool/schema/revision not approved for this invocation mode')
            if mode=='read' and not read_only(t): raise PermissionError('Tool is not read-only')
            validate_arguments(t['inputSchema'],args)
            if self.endpoint(ep['name'])['revision']!=ep['revision']: raise ValueError('MCP revision changed; no tool invoked')
            try:
                result=await session.call_tool(tool_name,args)
            except Exception as e:
                # No automatic retry of mutations. A timeout does not prove the action failed.
                raise RuntimeError(f'Child call failed or outcome uncertain ({type(e).__name__}); check child state before retrying') from None
            if hasattr(result,'model_dump'): result=result.model_dump(mode='json',by_alias=True,exclude_none=True)
            if not isinstance(result,dict) or not isinstance(result.get('content'),list): raise RuntimeError('Malformed child tool result; outcome uncertain')
            # Do not import child _meta (which may contain auth/UI/control data).
            return {'name':ep['name'],'tool_name':tool_name,'revision':ep['revision'],
                    'ok':not result.get('isError',False),'isError':bool(result.get('isError',False)),
                    'content':result['content'],'structuredContent':result.get('structuredContent')}

    def invoke(self,name,tool_name,arguments,mode,timeout_seconds=None):
        if mode not in ('read','action'): raise ValueError('Invalid call mode')
        # Serialize with deployment/stop/rollback to prevent a revision/port switch
        # between authorization and execution. Do not silently wait for a long build.
        if not self.factory.lock.acquire(blocking=False): raise RuntimeError('Factory maintenance in progress; retry after it completes (no call sent)')
        try:
            with self.lock:
                ep=self.endpoint(name)
                g=self._grants_for(ep).get(tool_name,{})
                if g.get('mode')!=mode: raise PermissionError('Tool not authorized in this mode for this revision')
                try:
                    return asyncio.run(self._invoke(ep,tool_name,arguments,mode,self._timeout(self.config(),timeout_seconds)))
                except (ValueError,PermissionError,RuntimeError) as e:
                    # RuntimeErrors from third-party SDKs may embed sensitive URLs.
                    if type(e) is RuntimeError and not str(e).startswith(('Child call failed','Malformed child')):
                        raise RuntimeError('MCP invocation failed; verify child state before retrying') from None
                    raise
                except Exception as e: raise RuntimeError(f'MCP invocation failed or outcome uncertain ({type(e).__name__})') from None
        finally: self.factory.lock.release()
