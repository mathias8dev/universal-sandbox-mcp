"""Check the legacy recovery export before handing the namespace to the SDK."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from mcp_storage import S3, IntegrityError
from opendal import Operator
from opendal.exceptions import NotFound

RECOVERY_KEY = "_recovery/catalog.json"
SDK_CHECKPOINT = "_mcs/v1/state.jsonl"


def check_legacy_catalog(root: Path, provider: S3, namespace: str) -> None:
    objects = Operator(
        "s3",
        root="/".join(filter(None, (provider.prefix, namespace))),
        bucket=provider.bucket,
        region=provider.region,
        endpoint=provider.endpoint,
        access_key_id=provider.key_id,
        secret_access_key=provider.application_key,
        disable_config_load="true",
        disable_ec2_metadata="true",
    )
    if objects.exists(SDK_CHECKPOINT):
        return
    try:
        manifest = json.loads(objects.read(RECOVERY_KEY))
    except NotFound:
        return
    if manifest["version"] != 1:
        raise IntegrityError("Unsupported legacy recovery catalog")
    remaining = {(item["path"], item["sha256"]) for item in manifest["files"]}
    if not remaining:
        # A previous gateway could publish this empty placeholder at startup.
        # The SDK requires an empty prefix to create an empty recovery catalog.
        if not any(
            item.path != RECOVERY_KEY and not item.path.endswith("/")
            for item in objects.list("/", recursive=True)
        ):
            objects.delete(RECOVERY_KEY)
        return
    database = (root.resolve() / "catalog.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(database, uri=True, timeout=30)) as connection:
        rows = connection.execute(
            """SELECT f.path, f.digest
            FROM mcs_files f JOIN mcs_blobs b ON (f.space, f.digest) = (b.space, b.digest)
            WHERE f.space = ? AND b.remote = 1""",
            (namespace,),
        )
        remaining.difference_update(rows)
    if remaining:
        raise IntegrityError("The local catalog is missing files present in the legacy recovery catalog")
