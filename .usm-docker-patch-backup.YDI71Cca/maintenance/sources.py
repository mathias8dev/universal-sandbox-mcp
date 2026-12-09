"""Private, revision-addressed source archive and optional OCI image backups.

The Factory provides the ZIP validator. Only validated source snapshots enter the
catalogue. Each capture is durable before the corresponding build may begin.
"""
from __future__ import annotations
import contextlib, hashlib, json, logging, os, re, secrets, shutil, stat, tempfile, time, zipfile
from pathlib import Path

LOG = logging.getLogger(__name__)
NAME = re.compile(r'[a-z][a-z0-9-]{0,38}[a-z0-9]|[a-z]')
REV = re.compile(r'[a-f0-9]{16}')
HEX = re.compile(r'[a-f0-9]{64}')
ID = re.compile(r'[a-f0-9]{32}')
MAX_MANIFEST = 64 * 1024
CHUNK = 1024 * 1024
FORMAT = 'usm-mcp-source-v1'
IMAGE_FORMAT = 'oci-archive'
MAX_TTL = 7 * 86400
DEFAULT_TTL = 86400
EXPORT_GRACE = 300

def check(value, pattern, label):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError('Invalid '+label)
    return value

def private_dir(path):
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    s = path.lstat()
    if not stat.S_ISDIR(s.st_mode) or s.st_uid != os.geteuid() or stat.S_IMODE(s.st_mode) & 0o077:
        raise ValueError('Source storage requires a private, owned directory (0700)')
    return path

def regular(path):
    # Files in a private owner-only tree cannot be replaced by child containers.
    s = Path(path).lstat()
    if not stat.S_ISREG(s.st_mode) or s.st_uid != os.geteuid() or stat.S_IMODE(s.st_mode) & 0o077:
        raise ValueError('Unsafe source archive file')
    return s

def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try: os.fsync(fd)
    finally: os.close(fd)

def write_json(path, data):
    fd, tmp = tempfile.mkstemp(prefix='.tmp-', dir=Path(path).parent)
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f, sort_keys=True, indent=2); f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path); sync_dir(Path(path).parent)
    finally: Path(tmp).unlink(missing_ok=True)

def copy_hash(src, dst=None, limit=0):
    sha = hashlib.sha256(); size = 0
    while block := src.read(CHUNK):
        size += len(block)
        if limit and size > limit: raise ValueError('Source exceeds configured upload size')
        sha.update(block)
        if dst is not None: dst.write(block)
    return sha.hexdigest(), size

def profile(port, persistent_data, gpu):
    if type(port) is not int or not 1 <= port <= 65535 or type(persistent_data) is not bool or type(gpu) is not bool:
        raise ValueError('Invalid source deployment profile')
    return {'container_port':port, 'persistent_data':persistent_data, 'gpu':gpu}

def manifest_from(data):
    required = {'format','name','revision','sha256','bytes','created_at','deployment','origin'}
    if not isinstance(data, dict) or set(data) != required or data['format'] != FORMAT:
        raise ValueError('Invalid portable source manifest')
    check(data['name'],NAME,'source name'); check(data['revision'],REV,'source revision'); check(data['sha256'],HEX,'source SHA-256')
    if type(data['bytes']) is not int or data['bytes'] <= 0 or type(data['created_at']) not in (int,float) or not 0 < data['created_at'] < 1e12:
        raise ValueError('Invalid source metadata')
    d=data['deployment']
    if not isinstance(d,dict) or set(d)!={'container_port','persistent_data','gpu'}: raise ValueError('Invalid source profile')
    profile(**{'port':d['container_port'],'persistent_data':d['persistent_data'],'gpu':d['gpu']})
    o=data['origin']
    if o is not None:
        if not isinstance(o,dict) or set(o)!={'name','revision','sha256'}: raise ValueError('Invalid source origin')
        check(o['name'],NAME,'origin name');check(o['revision'],REV,'origin revision');check(o['sha256'],HEX,'origin SHA-256')
        if o['sha256']!=data['sha256']:raise ValueError('Source origin hash differs')
    return data

def image_manifest(data):
    if not isinstance(data,dict) or set(data)!={'format','sha256','bytes','image_id','os','architecture','variant'} or data['format']!=IMAGE_FORMAT:
        raise ValueError('Invalid OCI image metadata')
    check(data['sha256'],HEX,'image archive SHA-256')
    check(data['image_id'],HEX,'image ID')
    if type(data['bytes']) is not int or data['bytes']<=0:raise ValueError('Invalid OCI image size')
    for key in ('os','architecture','variant'):
        if not isinstance(data[key],str) or not re.fullmatch(r'[a-zA-Z0-9._-]{0,80}',data[key]) or (key!='variant' and not data[key]):
            raise ValueError('Invalid OCI image platform')
    return data

def ttl(value):
    if type(value) is not int or not 1<=value<=MAX_TTL:raise ValueError('Download validity must be between 1 second and 7 days')
    return value

def origin_from(manifest): return {k:manifest[k] for k in ('name','revision','sha256')}

def json_file(path):
    if regular(path).st_size > MAX_MANIFEST: raise ValueError('Oversized source metadata')
    return json.loads(Path(path).read_text())

class SourceStore:
    def __init__(self,root,export_state,max_upload=536870912):
        self.root=Path(root); self.exports=Path(export_state); self.max_upload=int(max_upload)
        if not self.root.is_absolute() or not self.exports.is_absolute() or self.max_upload<0: raise ValueError('Invalid source storage configuration')
        # Do not create the optional external storage until its first use. A
        # temporarily unavailable archive drive must not hide existing MCPs.
    def ready(self):
        private_dir(self.root);private_dir(self.exports)
        return True
    def parent(self,name,create=False):
        check(name,NAME,'MCP name');private_dir(self.root)
        base=self.root/name
        if create: private_dir(base);private_dir(base/'revisions');sync_dir(self.root);sync_dir(base)
        else:
            if not base.exists():raise FileNotFoundError('No archived sources for MCP')
            private_dir(base)
            if not (base/'revisions').exists():raise FileNotFoundError('No archived revisions for MCP')
            private_dir(base/'revisions')
        return base/'revisions'
    def folder(self,name,revision):
        check(revision,REV,'source revision');p=self.parent(name)/revision
        if not p.exists(): raise FileNotFoundError('Source revision not archived')
        return private_dir(p)
    def capture(self,name,revision,archive,port,persistent_data,gpu,validate,origin=None):
        check(revision,REV,'source revision');parent=self.parent(name,True);target=parent/revision
        if target.exists() or target.is_symlink():raise FileExistsError('Source revision already archived')
        # Copy into our private filesystem, then validate AND build that copy,
        # not a mutable upload. Publish the entire revision atomically.
        stage=Path(tempfile.mkdtemp(prefix='.stage-',dir=parent))
        try:
            with Path(archive).open('rb') as src, os.fdopen(os.open(stage/'source.zip',os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as dst:
                digest,size=copy_hash(src,dst,self.max_upload);dst.flush();os.fsync(dst.fileno())
            meta=manifest_from({'format':FORMAT,'name':name,'revision':revision,'sha256':digest,'bytes':size,'created_at':time.time(),'deployment':profile(port,persistent_data,gpu),'origin':origin})
            validate(stage/'source.zip')
            write_json(stage/'manifest.json',meta)
            write_json(stage/'outcome.json',{'status':'archived','updated_at':time.time()})
            sync_dir(stage)
            if target.exists() or target.is_symlink():raise FileExistsError('Source revision already archived')
            os.rename(stage,target);sync_dir(parent)
            return meta
        finally:
            if stage.exists():shutil.rmtree(stage)
    def metadata(self,name,revision,verify=False):
        p=self.folder(name,revision); m=manifest_from(json_file(p/'manifest.json'))
        if m['name']!=name or m['revision']!=revision:raise ValueError('Source manifest does not match revision')
        a=p/'source.zip'; s=regular(a)
        if s.st_size!=m['bytes']:raise ValueError('Archived source size differs from manifest')
        if verify:
            with a.open('rb') as f: digest,size=copy_hash(f)
            if digest!=m['sha256'] or size!=m['bytes']:raise ValueError('Archived source SHA-256 mismatch')
        return m
    def outcome(self,name,revision,status):
        if status not in ('archived','failed','deployed'):raise ValueError('Invalid archive outcome')
        write_json(self.folder(name,revision)/'outcome.json',{'status':status,'updated_at':time.time()})
    @contextlib.contextmanager
    def track(self,name,revision):
        # Auxiliary status must never turn a committed deployment into failure.
        status='failed'
        try:
            yield
            status='deployed'
        finally:
            try:self.outcome(name,revision,status)
            except Exception:LOG.exception('Unable to update source outcome for %s/%s',name,revision)
    def list(self,name,registry):
        check(name,NAME,'MCP name');items=[];entry=registry.get(name,{})
        active=(entry.get('active') or {}).get('revision');previous=(entry.get('previous') or {}).get('revision')
        try: parent=self.parent(name)
        except FileNotFoundError: parent=None
        if parent:
            for path in parent.iterdir():
                if not REV.fullmatch(path.name):continue
                try:
                    m=self.metadata(name,path.name)
                    outcome=json_file(path/'outcome.json')
                    if outcome.get('status') not in ('archived','failed','deployed'):raise ValueError('Invalid outcome')
                    items.append({**m,'status':('deployed' if path.name in (active,previous) else outcome['status']),'role':'active' if path.name==active else 'previous' if path.name==previous else 'retained','source_available':True,'image_archived':self.has_image(name,path.name)})
                except (OSError,ValueError,TypeError,KeyError):
                    items.append({'name':name,'revision':path.name,'source_available':False,'status':'invalid_archive'})
        known={i['revision'] for i in items}
        for role,rev in [('active',active),('previous',previous)]:
            if rev and rev not in known:items.append({'name':name,'revision':rev,'role':role,'source_available':False,'image_archived':False,'status':'not_archived'})
        return sorted(items,key=lambda i:(i.get('created_at',0),i['revision']),reverse=True)
    def source(self,name,revision):
        m=self.metadata(name,revision,verify=True)
        return self.folder(name,revision)/'source.zip',m
    def image(self,name,revision,verify=True):
        p=self.folder(name,revision)/'image'
        if not p.exists():raise FileNotFoundError('No archived OCI image for this revision')
        private_dir(p);m=image_manifest(json_file(p/'manifest.json'));a=p/'image.oci.tar'
        if regular(a).st_size!=m['bytes']:raise ValueError('Archived OCI image size mismatch')
        if verify:
            with a.open('rb') as f:digest,size=copy_hash(f)
            if digest!=m['sha256'] or size!=m['bytes']:raise ValueError('Archived OCI image SHA-256 mismatch')
        return a,m
    def has_image(self,name,revision):
        try:self.image(name,revision,verify=False);return True
        except (OSError,ValueError,TypeError,KeyError):return False
    def capture_image(self,name,revision,metadata,save):
        # Only images resolved by the Factory registry are eligible. No caller path/tag.
        self.metadata(name,revision,verify=True)
        folder=self.folder(name,revision);target=folder/'image'
        if target.exists():return self.image(name,revision)[1]
        stage=Path(tempfile.mkdtemp(prefix='.image-stage-',dir=folder))
        try:
            archive=stage/'image.oci.tar'
            save(archive)
            archive.chmod(0o600);regular(archive)
            with archive.open('rb') as f:
                digest,size=copy_hash(f);os.fsync(f.fileno())
            m=image_manifest({'format':IMAGE_FORMAT,'sha256':digest,'bytes':size,**metadata})
            write_json(stage/'manifest.json',m);sync_dir(stage)
            os.rename(stage,target);sync_dir(folder)
            return m
        finally:
            if stage.exists():shutil.rmtree(stage)
    def bundle(self,name,revision,dest,include_image=False):
        source,m=self.source(name,revision)
        image=None
        if include_image:
            image,info=self.image(name,revision);m={**m,'image':info}
        # STORE avoids recompressing large image and source archives, and supports ZIP64.
        with zipfile.ZipFile(dest,'w',compression=zipfile.ZIP_STORED,allowZip64=True) as z:
            z.writestr('manifest.json',json.dumps(m,sort_keys=True));z.write(source,'source.zip')
            if image is not None:z.write(image,'image.oci.tar')
        return m
    @contextlib.contextmanager
    def imported(self,archive):
        """Verify optional OCI payload but rebuild from source by design. Never load arbitrary image tags."""
        with tempfile.TemporaryDirectory(prefix='usm-source-import-') as tmp, zipfile.ZipFile(archive) as z:
            entries=z.infolist();names={x.filename for x in entries}
            if len(entries)!=len(names) or names not in ({'manifest.json','source.zip'},{'manifest.json','source.zip','image.oci.tar'}):raise ValueError('Invalid portable bundle entries')
            for x in entries:
                if x.is_dir() or stat.S_IFMT(x.external_attr>>16) not in (0,stat.S_IFREG):raise ValueError('Unsafe portable bundle entry')
                # Image bundles generated here use STORE. Reject compressed image bombs.
                if x.filename=='image.oci.tar' and x.compress_type!=zipfile.ZIP_STORED:raise ValueError('OCI entry must be stored uncompressed')
            info=z.getinfo('manifest.json')
            if info.file_size>MAX_MANIFEST:raise ValueError('Oversized manifest')
            with z.open(info) as f:m=json.loads(f.read(MAX_MANIFEST+1))
            if not isinstance(m,dict):raise ValueError('Invalid portable manifest')
            image=m.pop('image',None);m=manifest_from(m)
            if ('image.oci.tar' in names)!=(image is not None):raise ValueError('OCI manifest does not match bundle')
            if image is not None:
                image=image_manifest(image);info=z.getinfo('image.oci.tar')
                if info.file_size!=image['bytes']:raise ValueError('Portable OCI size mismatch')
                with z.open(info) as f:digest,size=copy_hash(f,limit=image['bytes'])
                if digest!=image['sha256'] or size!=image['bytes']:raise ValueError('Portable OCI hash mismatch')
            info=z.getinfo('source.zip')
            if info.file_size!=m['bytes'] or self.max_upload and info.file_size>self.max_upload:raise ValueError('Portable source size invalid')
            target=Path(tmp)/'source.zip'
            with z.open(info) as f, target.open('xb') as out:digest,size=copy_hash(f,out,self.max_upload)
            if digest!=m['sha256'] or size!=m['bytes']:raise ValueError('Portable source hash mismatch')
            yield target,m
    def export(self,name,revision,kind,base,ttl_seconds=DEFAULT_TTL):
        if kind not in ('source','bundle','bundle-image'):raise ValueError('Invalid export kind')
        ttl_seconds=ttl(ttl_seconds);self.ready();self.cleanup_exports()
        _,m=self.source(name,revision)
        ident=secrets.token_hex(16);token=secrets.token_urlsafe(32)
        stage=Path(tempfile.mkdtemp(prefix='.export-',dir=self.exports));target=self.exports/ident
        try:
            if kind=='source':
                digest,size=m['sha256'],m['bytes']; image=None
            else:
                combined=self.bundle(name,revision,stage/'download.zip',include_image=kind=='bundle-image')
                image=combined.get('image');a=stage/'download.zip';a.chmod(0o600)
                with a.open('rb') as f:digest,size=copy_hash(f);os.fsync(f.fileno())
            expires=time.time()+ttl_seconds
            write_json(stage/'grant.json',{'name':name,'revision':revision,'kind':kind,'sha256':digest,'bytes':size,'source_sha256':m['sha256'],'token_hash':hashlib.sha256(token.encode()).hexdigest(),'expires':expires})
            sync_dir(stage);os.rename(stage,target);sync_dir(self.exports)
            return {'name':name,'revision':revision,'sha256':digest,'bytes':size,'source_sha256':m['sha256'],'source_bytes':m['bytes'],'deployment':m['deployment'],'url':base+'/factory-source-export/'+ident+'/'+token,'expires_in':ttl_seconds,'expires_at':expires,'kind':kind,**({'image':image} if image else {})}
        finally:
            if stage.exists():shutil.rmtree(stage)
    def resolve_export(self,ident,token):
        check(ident,ID,'export ID');private_dir(self.exports)
        if not isinstance(token,str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}',token):raise ValueError('Invalid export token')
        folder=private_dir(self.exports/ident) if (self.exports/ident).is_dir() else None
        if folder is None:raise FileNotFoundError('Export unavailable')
        r=json_file(folder/'grant.json')
        if r['expires']<=time.time() or not secrets.compare_digest(r['token_hash'],hashlib.sha256(token.encode()).hexdigest()):raise ValueError('Invalid or expired export')
        if r['kind']=='source':
            a,m=self.source(r['name'],r['revision'])
            if r['source_sha256']!=m['sha256'] or r['sha256']!=m['sha256']:raise ValueError('Export no longer valid')
        elif r['kind'] in ('bundle','bundle-image'):
            a=folder/'download.zip'
            # This immutable owner-private file was hashed during creation. Check size
            # on every range request; clients verify the complete downloaded digest.
            if regular(a).st_size!=r['bytes']:raise ValueError('Export size mismatch')
        else:raise ValueError('Invalid export kind')
        return a,r
    def cleanup_exports(self):
        if not self.exports.exists():return
        private_dir(self.exports)
        for p in self.exports.iterdir():
            if not ID.fullmatch(p.name):continue
            try:
                private_dir(p)
                if json_file(p/'grant.json')['expires']+EXPORT_GRACE<=time.time():shutil.rmtree(p)
            except (OSError,ValueError,KeyError,TypeError):LOG.warning('Unable to read export grant %s',p.name)
