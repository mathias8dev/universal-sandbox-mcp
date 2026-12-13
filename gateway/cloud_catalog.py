"""Publish the recovery index outside the logical file catalog."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryFile

from mcp_storage import S3
from opendal import Operator
from opendal.exceptions import NotFound

RECOVERY_KEY = "_recovery/catalog.json"
BUFFER = 8 * 1024 * 1024


class CloudCatalog:
    def __init__(self, root: Path, provider: S3, namespace: str):
        self.root = root.resolve()
        self.namespace = namespace
        self.prefix = "/".join(filter(None, (provider.prefix, namespace)))
        self.objects = Operator(
            "s3",
            root=self.prefix,
            bucket=provider.bucket,
            region=provider.region,
            endpoint=provider.endpoint,
            access_key_id=provider.key_id,
            secret_access_key=provider.application_key,
            disable_config_load="true",
            disable_ec2_metadata="true",
        )

    def _published_files(self) -> dict[str, str]:
        try:
            previous = json.loads(self.objects.read(RECOVERY_KEY))
        except NotFound:
            return {}
        if previous["version"] != 1:
            raise ValueError("Unsupported B2 recovery catalog version")
        return {entry["path"]: entry["sha256"] for entry in previous["files"]}

    def publish(self) -> int:
        """Export committed B2 references from the pinned SDK's SQLite catalog."""
        remaining = self._published_files()
        database = (self.root / "catalog.sqlite3").as_uri() + "?mode=ro"
        count = 0
        with TemporaryFile(dir=self.root) as snapshot:
            snapshot.write(b'{"version":1,"files":[')
            with closing(sqlite3.connect(database, uri=True, timeout=30)) as connection:
                rows = connection.execute(
                    """SELECT f.path, b.key, b.codec, b.size, b.digest
                    FROM mcs_files f JOIN mcs_blobs b ON (f.space, f.digest) = (b.space, b.digest)
                    WHERE f.space = ? AND b.remote = 1 ORDER BY f.path""",
                    (self.namespace,),
                )
                for count, (path, key, codec, size, digest) in enumerate(rows, start=1):
                    if remaining.get(path) == digest:
                        del remaining[path]
                    if count > 1:
                        snapshot.write(b",")
                    snapshot.write(json.dumps({
                        "path": path, "object_key": f"{self.prefix}/{key}",
                        "codec": codec, "size": size, "sha256": digest,
                    }, ensure_ascii=False).encode())
            # A fresh or partially restored local volume must never erase the recovery index.
            if remaining:
                raise ValueError("The local catalog is missing files present in the B2 recovery catalog")
            snapshot.write(b"]}\n")
            snapshot.seek(0)
            with self.objects.open(RECOVERY_KEY, "wb", chunk=BUFFER) as remote:
                while block := snapshot.read(BUFFER):
                    if remote.write(block) != len(block):
                        raise OSError("Short recovery catalog write")
        return count
