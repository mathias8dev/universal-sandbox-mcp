import hashlib,json,os,zipfile,stat,time
from pathlib import Path
import pytest
from maintenance.sources import SourceStore,profile,copy_hash,write_json,EXPORT_GRACE
from maintenance.factory import safe_extract,Factory

REV='a'*16
REV2='b'*16
BASE='https://maintenance.example.test'
IMAGE={'image_id':'b'*64,'os':'linux','architecture':'amd64','variant':''}

def sha(p):return hashlib.sha256(Path(p).read_bytes()).hexdigest()

def source_zip(p,bad=False):
    with zipfile.ZipFile(p,'w') as z:
        z.writestr('../escaped' if bad else 'Dockerfile','FROM scratch\n')
        z.writestr('mise.toml','[tools]\n')
    return p

@pytest.fixture
def rig(tmp_path):
    store=SourceStore(tmp_path/'sources',tmp_path/'exports')
    z=source_zip(tmp_path/'original.zip')
    m=store.capture('audio',REV,z,8000,True,False,lambda a:safe_extract(a,tmp_path/'build'))
    return store,z,m

def test_source_is_immutable_after_upload_removed(rig):
    s,z,m=rig;digest=sha(z);z.unlink()
    a,manifest=s.source('audio',REV)
    assert sha(a)==digest==manifest['sha256']==m['sha256']
    assert stat.S_IMODE(a.stat().st_mode)==0o600
    assert stat.S_IMODE(a.parent.stat().st_mode)==0o700
    assert manifest['deployment']==profile(8000,True,False)

def test_failures_preserved(rig):
    s,z,m=rig
    with pytest.raises(RuntimeError):
        with s.track('audio',REV):raise RuntimeError('failed')
    assert s.list('audio',{})[0]['status']=='failed'
    assert s.source('audio',REV)[1]==m

def test_zip_validation_precedes_commit(rig,tmp_path):
    s,z,m=rig
    with pytest.raises(ValueError):s.capture('audio',REV2,source_zip(tmp_path/'bad.zip',True),8000,False,False,lambda p:safe_extract(p,tmp_path/'bad-build'))
    assert len(s.list('audio',{}))==1
    assert not list(s.parent('audio').glob('.stage-*'))
    assert not (tmp_path/'escaped').exists()

def test_duplicate_revision_never_overwritten(rig,tmp_path):
    s,z,m=rig
    with pytest.raises(FileExistsError):s.capture('audio',REV,z,8000,True,False,lambda p:None)
    assert s.source('audio',REV)[1]==m

def test_corruption_rejected_even_same_size(rig):
    s,z,m=rig;a,_=s.source('audio',REV);raw=a.read_bytes();a.write_bytes(bytes([raw[0]^1])+raw[1:])
    with pytest.raises(ValueError,match='SHA-256'):s.export('audio',REV,'source',BASE)
    with pytest.raises(ValueError,match='SHA-256'):s.source('audio',REV)

@pytest.mark.parametrize('bad',['../audio','audio/..','/tmp','Audio','a'*41,'-audio'])
def test_invalid_names(rig,bad):
    s,_,_=rig
    with pytest.raises(ValueError):s.list(bad,{})

@pytest.mark.parametrize('bad',['../x','x','A'*16,'a'*17])
def test_invalid_revisions(rig,bad):
    s,_,_=rig
    with pytest.raises(ValueError):s.source('audio',bad)

def test_symlink_rejected(rig,tmp_path):
    s,_,_=rig;folder=s.folder('audio',REV);a=folder/'source.zip';a.unlink();a.symlink_to(tmp_path/'original.zip')
    with pytest.raises(ValueError,match='Unsafe'):s.source('audio',REV)

def test_export_link_expiry_and_token_hash(rig,monkeypatch):
    s,z,m=rig;grant=s.export('audio',REV,'source',BASE,60);ident,token=grant['url'].rsplit('/',2)[-2:]
    path,meta=s.resolve_export(ident,token)
    assert path.read_bytes()==z.read_bytes() and grant['sha256']==m['sha256']
    assert token not in (s.exports/ident/'grant.json').read_text()
    with pytest.raises(ValueError):s.resolve_export(ident,'x'*43)
    monkeypatch.setattr('maintenance.sources.time.time',lambda:grant['expires_at']+1)
    with pytest.raises(ValueError):s.resolve_export(ident,token)
    monkeypatch.setattr('maintenance.sources.time.time',lambda:grant['expires_at']+EXPORT_GRACE+1)
    s.cleanup_exports();assert not (s.exports/ident).exists();assert s.source('audio',REV)[0].exists()

def test_list_legacy(rig):
    s,z,m=rig
    entries=s.list('audio',{'audio':{'active':{'revision':REV2},'previous':{'revision':REV}}})
    assert {e['revision']:e['source_available'] for e in entries}=={REV:True,REV2:False}
    assert next(e for e in entries if e['revision']==REV)['role']=='previous'

@pytest.mark.parametrize('with_image',[False,True])
def test_portable_bundle_roundtrip(rig,with_image):
    s,z,m=rig
    if with_image:
        i=s.capture_image('audio',REV,IMAGE,lambda a:a.write_bytes(b'oci-fixture'))
        assert i['sha256']==hashlib.sha256(b'oci-fixture').hexdigest()
    grant=s.export('audio',REV,'bundle-image' if with_image else 'bundle',BASE)
    ident,token=grant['url'].rsplit('/',2)[-2:];bundle,_=s.resolve_export(ident,token)
    assert sha(bundle)==grant['sha256'];assert grant['source_sha256']==m['sha256']
    with s.imported(bundle) as (a,meta):assert a.read_bytes()==z.read_bytes() and meta==m
    with zipfile.ZipFile(bundle) as f:
        assert set(f.namelist())==({'manifest.json','source.zip','image.oci.tar'} if with_image else {'manifest.json','source.zip'})

@pytest.mark.parametrize('which',['source.zip','image.oci.tar','extra','duplicate','bad-manifest','traversal'])
def test_import_tamper(rig,tmp_path,which):
    s,z,m=rig;s.capture_image('audio',REV,IMAGE,lambda a:a.write_bytes(b'oci-fixture'))
    good=tmp_path/'good.zip';s.bundle('audio',REV,good,True);bad=tmp_path/'tampered.zip'
    with zipfile.ZipFile(good) as a, zipfile.ZipFile(bad,'w') as b:
        for name in a.namelist():
            value=a.read(name)
            if name==which:value=b'X'+value[1:]
            if which=='bad-manifest' and name=='manifest.json':value=b'{}'
            b.writestr(name,value)
        if which=='extra':b.writestr('secret.env','secret')
        if which=='duplicate':b.writestr('source.zip',b'other')
        if which=='traversal':b.writestr('../evil','bad')
    with pytest.raises(ValueError):
        with s.imported(bad):pytest.fail('Tampered archive accepted')

def test_image_save_failure_no_archive(rig):
    s,z,m=rig
    def fail(p):p.write_bytes(b'partial');raise OSError('disk full')
    with pytest.raises(OSError):s.capture_image('audio',REV,IMAGE,fail)
    assert not s.has_image('audio',REV)
    assert not list(s.folder('audio',REV).glob('.image-stage-*'))
    assert s.source('audio',REV)[1]==m

def test_archived_image_not_saved_again(rig):
    s,z,m=rig;a=s.capture_image('audio',REV,IMAGE,lambda a:a.write_bytes(b'oci-fixture'))
    b=s.capture_image('audio',REV,IMAGE,lambda a:pytest.fail('Already saved image'))
    assert a==b

def test_distinct_archive_root(rig,tmp_path):
    f=Factory(tmp_path/'factory','example.test',None,settings={'FACTORY_SOURCES_DIR':str(tmp_path/'archive-disk')})
    assert f.sources.root==tmp_path/'archive-disk'
    assert not f.sources.root.exists()
    f.sources.ready();assert f.sources.root.is_dir()

def test_unsafe_archive_root(tmp_path):
    root=tmp_path/'public';root.mkdir(mode=0o755);root.chmod(0o755)
    with pytest.raises(ValueError):SourceStore(root,tmp_path/'exports').ready()
