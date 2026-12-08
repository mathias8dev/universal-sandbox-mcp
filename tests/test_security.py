import time
import jwt, pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from security import TokenValidator,issue_capability,check_capability,SCOPE

def test_capability():
    key=b'a'*32; token=issue_capability(key,'download','example.txt',60)
    assert check_capability(key,token,'download')=='example.txt'
    for bad in (token+'a','bogus'):
        with pytest.raises(ValueError): check_capability(key,bad,'download')
    with pytest.raises(ValueError): check_capability(key,token,'upload')
    with pytest.raises(ValueError): issue_capability(key,'download','file',0)


def test_token_validation(monkeypatch):
    private=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    validator=TokenValidator('https://auth.example.com/realms/sandbox','https://sandbox.example.com/mcp','sandbox-chatgpt','sandbox-owner','http://keycloak/certs')
    class Key: key=private.public_key()
    monkeypatch.setattr(validator.jwks,'get_signing_key_from_jwt',lambda token:Key())
    claims={'iss':validator.issuer,'aud':validator.audience,'sub':'owner','iat':int(time.time()),'exp':int(time.time())+60,'typ':'Bearer','azp':validator.client_id,'preferred_username':validator.owner,'scope':SCOPE}
    def token(**changes):return jwt.encode(dict(claims,**changes),private,algorithm='RS256')
    assert validator.validate(token())['sub']=='owner'
    for changes in ({'aud':'wrong'},{'iss':'wrong'},{'typ':'ID'},{'preferred_username':'intruder'},{'scope':'other'},{'azp':'other'},{'exp':0}):
        with pytest.raises(jwt.InvalidTokenError):validator.validate(token(**changes))


def test_configurable_link_expiration(monkeypatch):
    monkeypatch.setenv('MAX_ARTIFACT_TTL','10')
    with pytest.raises(ValueError): issue_capability(b'a'*32,'download','file',11)
    monkeypatch.setenv('MAX_ARTIFACT_TTL','0')
    token=issue_capability(b'a'*32,'download','file',864000)
    assert check_capability(b'a'*32,token,'download')=='file'

@pytest.mark.parametrize('missing',['sub','iat'])
def test_signed_real_shape_missing_required_claim(monkeypatch,missing):
    private=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    validator=TokenValidator('https://auth.example.com/realms/sandbox','https://sandbox.example.com/mcp','sandbox-chatgpt','sandbox-owner','http://keycloak/certs')
    class Key: key=private.public_key()
    monkeypatch.setattr(validator.jwks,'get_signing_key_from_jwt',lambda token:Key())
    claims={'iss':validator.issuer,'aud':validator.audience,'sub':'owner','iat':int(time.time()),'exp':int(time.time())+60,'typ':'Bearer','azp':validator.client_id,'preferred_username':validator.owner,'scope':SCOPE}
    valid=jwt.encode(claims,private,algorithm='RS256')
    assert validator.validate(valid)['sub']=='owner'
    claims.pop(missing)
    with pytest.raises(jwt.MissingRequiredClaimError) as exc:
        validator.validate(jwt.encode(claims,private,algorithm='RS256'))
    assert exc.value.claim==missing
