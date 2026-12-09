# Factory source and OCI image archive

The host Factory now archives the **exact validated source ZIP** before any network/GPU preflight or Podman build. This is independent of the KVM guest and of the application's persistent volume. Failed build and startup attempts retain their source archives. An invalid ZIP is rejected without creating a valid archive record. No change to a child MCP's source is required.

## Storage

Default (on the host):

```
/var/lib/universal-sandbox-factory/sources/<name>/revisions/<revision>/
  source.zip
  manifest.json
  outcome.json
  image/                 # only after the first image export
    image.oci.tar
    manifest.json
```

The manifest contains the source digest, byte count, creation time, original container port, persistent-data and GPU flags, and optional source provenance. The source copy is fsynced and validated before the build. Archive files and directories are private to the dedicated `sandbox-deploy` account (0600 / 0700). Archive write failure prevents a new build, never deletes existing deployments. No automatic pruning of source revisions or archived images. Back up this directory to a separate disk/NAS; it does not back up application data, the guest, or OAuth credentials.

A different storage disk can be configured by the host operator with `FACTORY_SOURCES_DIR=/absolute/private/path` in BOTH `/opt/universal-sandbox/control/.maintenance.env` and `/etc/universal-sandbox/factory.env`. Create the directory with `sudo install -d -o sandbox-deploy -g sandbox-deploy -m 0700 /absolute/private/path`, copy existing archives preserving owner/mode with Factory stopped, and restart/reconcile the reviewed configuration. Mount the disk reliably before starting the service; do not point to a missing/unmounted disk. No automatic relocation is attempted. The default uses `FACTORY_STATE/sources`. The temporary export bundles live under `.exports/` on the same configured source disk.

## MCP tools

- `list_mcp_versions(name)` returns archived revisions, outcomes, active/previous roles, `source_available`, `image_archived`, and `image_export_possible` (the latter indicates eligibility, not a live check of Podman storage).
- `export_mcp_source(name, revision=null, ttl_seconds=86400)` returns a download URL and SHA-256 for the exact original ZIP. Null revision selects the active revision; specify a revision for a failed or retired deployment.
- `export_mcp_bundle(name, revision=null, include_image=false, ttl_seconds=86400)` creates a job. Poll `job_status` to get its result containing a download URL, byte count and SHA-256. With `include_image=true`, Podman saves the exact retained image as OCI archive, not a running container filesystem. The first export keeps that archive permanently in the revision directory, so later exports work even if the image is retired. A source-only portable bundle includes `manifest.json` and `source.zip`; an image bundle additionally includes `image.oci.tar` with its independent hash, platform and image ID in the manifest.
- `rebuild_mcp_source(name, revision)` creates a new deployment with the original profile, subject to current host policy. The active/previous deployment and volume semantics remain unchanged.
- `prepare_mcp_upload(name)` then `import_mcp_bundle(name, upload_id_value)` accepts a portable bundle with matching name, verifies both digests if an image is included, and rebuilds the source with the original profile and current host policy. It **does not automatically load the imported binary image**, to avoid uncontrolled image tags overwriting another service. The regular `deploy_mcp` still accepts the original source ZIP.

Links are bearer capabilities minted only by the owner-authenticated Maintenance MCP, default 24h, configurable between 1 second and 7 days. The server stores only the capability hash in its private grants; the job result necessarily contains the actual link. Do not send these links to third parties. Downloads support HEAD/Range and attachment names; the complete SHA-256 is returned by the tool. A download must begin before expiry, and can be resumed while the link is valid. Expired bundle files are reclaimed after a 5-minute grace period during reconciliation; permanent archives remain. Generating image bundles needs sufficient disk for the OCI archive and the temporary ZIP. Archive generation is asynchronous, so no HTTP request waits for the build/export to complete.

### Move to another machine

1. Download your source-only ZIP or portable ZIP bundle. Verify its digest against the tool receipt (`sha256sum`). For large bundles, use `curl --fail -L -C - -o backup.zip "$DOWNLOAD_URL"` and keep the link private. The source ZIP is deployable on a compatible Factory as usual.
2. For a portable bundle, extract only its known files to a private directory. Verify `source.zip` and `image.oci.tar` (if present) against `manifest.json`. Upload `source.zip` to the destination Factory and pass the recorded port, persistent_data and gpu options, or import the entire bundle using the upload/import tools where upload size limits permit. Large image bundles may exceed the existing Factory/Cloudflare upload limits. The source ZIP is much smaller; transfer image archives separately offline.
3. To restore the exact binary offline, an operator on the destination machine can use `podman load -i image.oci.tar` for a **trusted, verified bundle** in an isolated Podman account, then check its image ID and platform. This restores the image, not the Factory registration or its OAuth settings. To manage it through Factory, use the normal source deployment/import path. No automatic foreign-image execution is introduced.
4. Separately restore data volumes and supply runtime environment/credentials through the destination's authorized configuration. GPU drivers/CDI and architecture must be compatible. Source builds are reproducible to the extent dependencies and base-image digests were pinned by their authors; image backups capture an exact built artifact, not an assurance of cross-architecture execution.

No runtime environment file, OAuth secret, container writable layer or mounted data is added by the exporter. Source ZIPs and built images may nevertheless already contain sensitive content if their author put it there. Export only approved artifacts. Older deployments (and external MCPs like Content Creation Studio) are not magically backfilled: redeploy from known sources to archive them. Failed or retired revisions without a retained/saved OCI image remain source-exportable; the exact binary cannot be recovered from a deleted tag.

## Install and verify

Apply the source archive patch to the last validated Factory checkout, then `mise run setup:registry` (or use `apply.sh CHECKOUT --enable`). It uses the existing transactional installer, checks active jobs before restart and preserves the existing quotas. `mise run verify:registry` now checks owner-authenticated export capabilities. `mise run verify:factory-storage` tests real rootless builds, source archive retention, source/binary export, import and rollback. Refresh the Maintenance Sandbox plugin once to expose the five new tools. Do not restart the Factory while an active Stable Audio deployment/export is running.
