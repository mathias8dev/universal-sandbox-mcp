#!/usr/bin/env python3
"""Operator-run, browser-based OAuth and MCP discovery check for Universal Sandbox V3.3.
Uses the existing client, PKCE S256 and one temporary exact loopback redirect URI.
Never prints credentials/tokens and does not call any MCP tools.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import importlib.util
import json
import os
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
CONTROL = Path('/opt/universal-sandbox/control')


class CheckError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = build_opener(NoRedirect())


def http(url, *, form=None, payload=None, headers=None):
    h = {'User-Agent': 'Universal-Sandbox-OAuth-Check/1.0', **(headers or {})}
    data = None
    if form is not None:
        data = urlencode(form).encode()
        h['Content-Type'] = 'application/x-www-form-urlencoded'
    elif payload is not None:
        data = json.dumps(payload).encode()
        h['Content-Type'] = 'application/json'
    try:
        with OPENER.open(Request(url, data=data, headers=h), timeout=30) as r:
            return r.status, r.headers, r.read(4 * 1024 * 1024)
    except HTTPError as e:
        return e.code, e.headers, e.read(8192)
    except (URLError, TimeoutError, OSError) as e:
        raise CheckError(f'HTTP transport failure: {type(e).__name__}') from None


def parse_json(raw, headers):
    if 'text/event-stream' in headers.get('Content-Type', ''):
        for event in raw.decode().split('\n\n'):
            values = [line[5:].lstrip() for line in event.splitlines() if line.startswith('data:')]
            if values:
                value = json.loads('\n'.join(values))
                if 'id' in value:
                    return value
        raise CheckError('No JSON-RPC response in event stream')
    return json.loads(raw)


def require_json(status, headers, raw, stage):
    print(f'{stage}: HTTP {status}', flush=True)
    if status != 200:
        # Only known non-sensitive error identifiers, never response bodies or tokens.
        try:
            error = json.loads(raw).get('error')
        except (ValueError, AttributeError):
            error = None
        if error in ('invalid_token', 'invalid_grant', 'invalid_client', 'invalid_scope', 'not_allowed', 'unauthorized_client', 'invalid_request', 'access_denied'):
            print('  OAuth error:', error, flush=True)
        raise CheckError(f'{stage} returned HTTP {status}')
    try:
        obj = parse_json(raw, headers)
    except (ValueError, UnicodeError) as e:
        raise CheckError(f'{stage}: response is not valid JSON/JSON-RPC') from None
    if not isinstance(obj, dict):
        raise CheckError(f'{stage}: expected JSON object')
    return obj


def env(path):
    return dict(line.split('=', 1) for line in path.read_text().splitlines() if '=' in line and not line.startswith('#'))


def load_kc():
    path = ROOT / 'scripts/reconcile-oauth.py'
    spec = importlib.util.spec_from_file_location('usm_reconcile_oauth', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.KC


def safe_url(issuer, endpoint):
    a, b = urlsplit(issuer), urlsplit(endpoint)
    if b.scheme != 'https' or a.netloc != b.netloc or b.username or b.password or b.fragment or not b.path.startswith(a.path.rstrip('/') + '/'):
        raise CheckError('OAuth endpoint outside the configured HTTPS issuer; refusing to send credentials')
    return endpoint


def b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def jwt_diagnostics(token, *, issuer, resource, client_id, owner, scope):
    try:
        part = token.split('.')[1]
        claims = json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))
    except (ValueError, IndexError, UnicodeError):
        print('Token is not a readable JWT; gateway will determine validity.')
        return
    aud = claims.get('aud', [])
    if isinstance(aud, str):
        aud = [aud]
    checks = {
        'iss': claims.get('iss') == issuer,
        'aud': isinstance(aud, list) and resource in aud,
        'azp': claims.get('azp') == client_id,
        'preferred_username': claims.get('preferred_username') == owner,
        'scope': scope in str(claims.get('scope', '')).split(),
        'typ': claims.get('typ') == 'Bearer',
        'exp': isinstance(claims.get('exp'), (int, float)) and claims['exp'] > time.time(),
        'iat': type(claims.get('iat')) in (int,float) and claims['iat'] <= time.time()+5,
        'sub': isinstance(claims.get('sub'),str) and bool(claims['sub'].strip()),
    }
    print('JWT claims (diagnostic only; signature validated by the gateway):')
    for key, value in checks.items():
        print(f'  {key}: {"OK" if value else "MISMATCH"}')
    # Do not print any actual claims or tokens.
    return checks


def callback_server(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # The query string contains the authorization code.

        def do_GET(self):
            parsed = urlsplit(self.path)
            if parsed.path != '/usm-oauth-check':
                self.send_error(404)
                return
            q = parse_qs(parsed.query)
            if not hmac.compare_digest(q.get('state', [''])[0], state):
                self.send_error(400, 'Invalid state')
                return
            code = q.get('code', [''])[0]
            if code:
                self.server.result = {'code': code}
                msg = b'OAuth response received. Return to your terminal.'
                status = 200
            else:
                self.server.result = {'error': True}
                msg = b'OAuth authorization failed. Return to your terminal.'
                status = 400
            self.send_response(status)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            self.wfile.write(msg)
    server = HTTPServer(('127.0.0.1', 0), Handler)
    server.timeout = 1
    server.result = None
    return server


def obtain_token(kc, metadata, *, issuer, resource, client_id, scope, secret, offline, return_tokens=False):
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    challenge = b64(hashlib.sha256(verifier.encode()).digest())
    authorize = safe_url(issuer, metadata['authorization_endpoint'])
    endpoint = safe_url(issuer, metadata['token_endpoint'])
    scopes = 'openid ' + scope + (' offline_access' if offline else '')
    client = kc.one('clients', 'clientId', client_id)
    path = 'clients/' + client['id']
    with callback_server(state) as server:
        callback = f'http://127.0.0.1:{server.server_port}/usm-oauth-check'
        original = list(client.get('redirectUris', []))
        if callback in original:
            raise CheckError('Unexpected existing diagnostic callback')
        print('Registering one temporary loopback redirect URI:', callback, flush=True)
        # Only change redirectUris. Keep all existing ChatGPT callbacks and other settings.
        try:
            kc.cli('update', path, '-s', 'redirectUris=' + json.dumps(original + [callback]))
            if callback not in kc.get(path).get('redirectUris', []):
                raise CheckError('Temporary callback not registered')
            params = {'client_id': client_id, 'response_type': 'code', 'redirect_uri': callback, 'scope': scopes,
                      'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256', 'resource': resource}
            print('\nOpen this URL in your local browser (do not share it in chat):\n' + authorize + '?' + urlencode(params) + '\n', flush=True)
            deadline = time.monotonic() + 300
            while server.result is None and time.monotonic() < deadline:
                server.handle_request()
            if not server.result or not server.result.get('code'):
                raise CheckError('No successful browser OAuth callback')
            code = server.result['code']
            server.result = None
            status, headers, raw = http(endpoint, form={'grant_type': 'authorization_code', 'code': code,
                'redirect_uri': callback, 'client_id': client_id, 'client_secret': secret,
                'code_verifier': verifier, 'resource': resource})
            tokens = require_json(status, headers, raw, 'OAuth code exchange')
            token = tokens.get('access_token')
            if not isinstance(token, str) or not token:
                raise CheckError('OAuth response lacks access_token')
            print('Refresh token returned:', 'yes' if tokens.get('refresh_token') else 'no')
            if offline and not tokens.get('refresh_token'):
                raise CheckError('offline_access requested but refresh token missing')
            if offline:
                print('Note: an offline grant may remain in Keycloak. No refresh token is stored by this script.')
            return tokens if return_tokens else token
        finally:
            try:
                # Preserve any concurrent legitimate additions/removals; remove only our exact URI.
                live = kc.get(path).get('redirectUris', [])
                if callback in live:
                    kc.cli('update', path, '-s', 'redirectUris=' + json.dumps([uri for uri in live if uri != callback]))
                if callback in kc.get(path).get('redirectUris', []):
                    raise CheckError('Temporary redirect URI still registered')
                print('Temporary callback removed.', flush=True)
            except Exception:
                print('WARNING: verify the temporary redirect URI was removed in Keycloak:', callback, file=sys.stderr, flush=True)
                raise


def protocol(url, token, *, label, extra_headers, expected_tool):
    print('\n=== ' + label + ' ===')
    headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json, text/event-stream', **extra_headers}
    version = '2025-06-18'
    init = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': version, 'capabilities': {}, 'clientInfo': {'name': 'usm-oauth-check', 'version': '1.0'}}}
    status, rh, raw = http(url, payload=init, headers=headers)
    response = require_json(status, rh, raw, 'initialize')
    if not isinstance(response.get('result'), dict):
        raise CheckError('initialize: JSON-RPC error or missing result')
    headers['MCP-Protocol-Version'] = response['result'].get('protocolVersion', version)
    if rh.get('MCP-Session-Id'):
        headers['MCP-Session-Id'] = rh['MCP-Session-Id']
    status, _, _ = http(url, payload={'jsonrpc': '2.0', 'method': 'notifications/initialized'}, headers=headers)
    print('notifications/initialized: HTTP', status)
    if status not in (200, 202, 204):
        raise CheckError('Initialized notification failed')
    tools, cursor, seen = [], None, set()
    while True:
        payload = {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}
        if cursor:
            payload['params'] = {'cursor': cursor}
        status, rh, raw = http(url, payload=payload, headers=headers)
        response = require_json(status, rh, raw, 'tools/list')
        result = response.get('result')
        if not isinstance(result, dict) or not isinstance(result.get('tools'), list):
            raise CheckError('tools/list: JSON-RPC error or missing tools array')
        tools.extend(result['tools'])
        cursor = result.get('nextCursor')
        if not cursor:
            break
        if cursor in seen:
            raise CheckError('Repeated pagination cursor')
        seen.add(cursor)
    names = [t.get('name') for t in tools if isinstance(t, dict)]
    print(f'Tools discovered: {len(names)}')
    for name in names:
        print('  -', name)
    if expected_tool not in names:
        raise CheckError('Expected tool missing: ' + expected_tool)
    print(label + ': OK')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('realm', nargs='?', choices=['sandbox', 'maintenance'], default='sandbox')
    p.add_argument('--offline', action='store_true', help='Also request offline_access; may leave an offline grant in Keycloak')
    a = p.parse_args()
    if os.geteuid() != 0:
        raise CheckError('Run from the operator checkout with sudo.')
    realm = a.realm
    root = ROOT if realm == 'sandbox' else CONTROL
    cfg = env(root / ('.env' if realm == 'sandbox' else '.maintenance.env'))
    host = cfg['MCP_HOST'] if realm == 'sandbox' else cfg['MAINT_HOST']
    issuer = ('https://' + cfg['AUTH_HOST'] + '/realms/sandbox') if realm == 'sandbox' else cfg['MAINT_ISSUER']
    resource = 'https://' + host + '/mcp'
    scope = 'sandbox:execute' if realm == 'sandbox' else 'maintenance:admin'
    client_id, owner = realm + '-chatgpt', realm + '-owner'
    secret = cfg['OIDC_CLIENT_SECRET' if realm == 'sandbox' else 'MAINT_OIDC_CLIENT_SECRET']
    port = int(cfg.get('MCP_PORT' if realm == 'sandbox' else 'MAINT_PORT', '18765' if realm == 'sandbox' else '18775'))
    expected_tool = 'system_info' if realm == 'sandbox' else 'infrastructure_status'
    md = require_json(*http('https://' + host + '/.well-known/oauth-protected-resource/mcp'), 'Protected resource metadata')
    if md.get('resource') != resource or issuer not in md.get('authorization_servers', []) or scope not in md.get('scopes_supported', []):
        raise CheckError('Protected resource metadata does not match local configuration')
    metadata = require_json(*http(issuer + '/.well-known/openid-configuration'), 'OIDC metadata')
    if metadata.get('issuer') != issuer or 'S256' not in metadata.get('code_challenge_methods_supported', []):
        raise CheckError('OIDC issuer or PKCE metadata mismatch')
    print('offline_access advertised:', 'yes' if 'offline_access' in metadata.get('scopes_supported', []) else 'no')
    with load_kc()(root, realm) as kc:
        token = obtain_token(kc, metadata, issuer=issuer, resource=resource, client_id=client_id, scope=scope, secret=secret, offline=a.offline)
    jwt_diagnostics(token, issuer=issuer, resource=resource, client_id=client_id, owner=owner, scope=scope)
    failures = []
    for label, url, headers in [('Local gateway', f'http://127.0.0.1:{port}/mcp', {'Host': host}), ('Public HTTPS', resource, {})]:
        try:
            protocol(url, token, label=label, extra_headers=headers, expected_tool=expected_tool)
        except CheckError as e:
            failures.append(label)
            print(f'{label}: FAILED: {e}', flush=True)
    if failures:
        raise CheckError('Failed stages: ' + ', '.join(failures))
    print('\nAuthenticated MCP discovery successful locally and over HTTPS. No tool was executed.')


if __name__ == '__main__':
    try:
        main()
    except (CheckError, RuntimeError, KeyError, OSError, ValueError, KeyboardInterrupt) as e:
        # Avoid dumping raw HTTP responses, secret environment values or authorization codes.
        print('Check failed:', str(e) if isinstance(e, CheckError) else type(e).__name__, file=sys.stderr)
        sys.exit(1)
