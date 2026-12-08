"""OAuth resource-server validation and expiring capability URLs."""
from __future__ import annotations
import base64, hashlib, hmac, json, time, os
from dataclasses import dataclass
import jwt

SCOPE = 'sandbox:execute'

@dataclass
class TokenValidator:
    issuer: str
    audience: str
    client_id: str
    owner: str
    jwks_url: str

    def __post_init__(self):
        self.jwks = jwt.PyJWKClient(self.jwks_url, lifespan=300, timeout=5)

    def validate(self, token: str) -> dict:
        key = self.jwks.get_signing_key_from_jwt(token).key
        claims = jwt.decode(token,key,algorithms=['RS256'],issuer=self.issuer,audience=self.audience,
                            options={'require':['exp','iat','iss','aud','sub']},leeway=5)
        if claims.get('typ') != 'Bearer' or claims.get('azp') != self.client_id or claims.get('preferred_username') != self.owner:
            raise jwt.InvalidTokenError('Not an access token for the configured owner/client')
        if SCOPE not in claims.get('scope','').split(): raise jwt.InvalidTokenError('Missing scope')
        return claims


def b64(data:bytes)->str: return base64.urlsafe_b64encode(data).rstrip(b'=').decode()
def unb64(value:str)->bytes: return base64.urlsafe_b64decode(value+'='*(-len(value)%4))


def issue_capability(key:bytes, action:str, path:str, ttl:int=900)->str:
    maximum=int(os.environ.get('MAX_ARTIFACT_TTL','86400'))
    if maximum<0 or action not in ('download','upload') or ttl<1 or (maximum and ttl>maximum):
        raise ValueError('TTL must be positive and within configured MAX_ARTIFACT_TTL (0 disables maximum)')
    payload=b64(json.dumps({'v':1,'action':action,'path':path,'exp':int(time.time())+ttl},separators=(',',':')).encode())
    return payload+'.'+b64(hmac.digest(key,payload.encode(),hashlib.sha256))


def check_capability(key:bytes, token:str, action:str)->str:
    try:
        payload,sig=token.split('.',1)
        if not hmac.compare_digest(b64(hmac.digest(key,payload.encode(),hashlib.sha256)),sig): raise ValueError()
        data=json.loads(unb64(payload))
        if data['v']!=1 or data['action']!=action or data['exp']<=time.time() or not isinstance(data['path'],str): raise ValueError()
        return data['path']
    except (ValueError,TypeError,KeyError,UnicodeError) as e: raise ValueError('Invalid or expired link') from e
