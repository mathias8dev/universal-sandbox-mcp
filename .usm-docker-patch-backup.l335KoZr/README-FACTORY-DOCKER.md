# Factory Docker default — migration and lifecycle separation

The existing local rootful Docker daemon at unix:///var/run/docker.sock is used.
There is no second Docker daemon and no global Docker/systemd configuration change.
The API continues as sandbox-deploy and never receives docker.sock or membership
in docker/sudo/wheel. A root-owned Unix-socket broker accepts only typed Factory
operations on validated names, labels and image identities. The broker never
accepts a host path, generic command, arbitrary Docker flags, host bind mount,
privileged container, arbitrary exec or arbitrary daemon endpoint. Build contexts
and exported image bytes cross the socket as streams. Builds use local BuildKit
and the default builder, without custom insecure entitlements. Treat operator-
approved Dockerfiles/images as trusted code; rootful Docker/BuildKit is not a VM
security boundary and the broker is privileged.

## Existing Genesis installation

Requires Linux Docker Engine >=28 with local default rootful context, cgroup v2,
Buildx plugin, and working NVIDIA CDI if the existing Factory GPU policy is
enabled. No Docker daemon, KVM, Keycloak, tunnel or unrelated Compose project is
restarted. Do not run the old Podman setup:registry preflight first.

    mise run setup:docker

The migration copies the exact retained active and previous images, verifies
their filesystem layers, stops the old writers, exports volumes in the original
user namespace, restores into fresh Docker volumes, and compares tar data and
metadata. It retains all original Podman images, volumes and stopped containers.
The operation has downtime and requires enough free disk for Docker images,
volumes and temporary tar exports. It rejects name collisions or unrecognized
running Podman workloads. Uncommitted legacy transactions require operator review.
Only after probing the new active MCPs does the installer commit the Docker
registry and enable the local broker and nondelegated API unit. It checks an API
restart preserves child PIDs. Old cgroups are cleaned only after Podman workloads
have stopped. It does not kill unrelated services.

Backups are private under /var/lib/universal-sandbox-backups/factory-docker-*.
An interrupted activation never automatically deletes committed Docker data or
rolls app data back to stale Podman volumes. Keep both stores until verified.
If migration reports collisions or a pending journal, inspect the backup before
retry; do not prune either engine. The original source ZIP is not recoverable
from a legacy image if it was never archived. Later source redeploy captures it.

## Lifecycle

    mise run setup:registry    # Docker-aware source synchronization
    mise run verify:docker    # disposable real Docker lifecycle fixture
    mise run setup:gpu        # retains the CDI policy, tests actual CUDA
    sudo systemctl restart universal-sandbox-factory.service

Docker owns payload scopes; API/broker restarts do not restart Docker containers.
Child URLs, OAuth client IDs, registry approvals (same service revision/schema),
source archives and runtime env are retained. The API still proxies public
requests; during API restart public routes briefly return unavailable while
the backend processes remain alive. An independent Docker bridge is allocated
per revision; only loopback TCP ports are published. Do not expose host services
on unrestricted interfaces. Persistent mounts are named volumes, not bind
mounts. No default Factory CPU/RAM/PID caps; custom policies are preserved.
With Docker's systemd driver, a per-container scope drop-in sets TasksMax=infinity
for an explicitly unlimited PID profile. Global DefaultTasksMax is untouched.
Existing daemon/slice/kernel hardware ceilings still apply. The image must
prepare /data with its intended user permissions; migration preserves actual
numeric ownership. No recursive ownership rewrite of an existing volume.

Sources + image export remains OCI archive plus manifest when supported by
Docker save; the broker validates that the emitted archive actually contains OCI
layout. Import/rebuild remains source-based (not arbitrary privileged image
loading from MCP uploads). The operator-only migration can import existing
Podman images. Docker's image store may use different manifest-based IDs; both
legacy and imported IDs are recorded and the filesystem layers verified.

The previous Podman runtime remains installed solely for migration/backup
recovery. Do not downgrade to Podman or blindly run old activation scripts after
the migration. The old volume is a point-in-time backup, not a live mirror.


## Native helper architecture (v2)

A shared Python tag can already refer to an ARM64 image on an AMD64 Docker
host. All Factory network/CUDA/volume-copy helpers now resolve the official
Python image index to an immutable digest for the Docker daemon's native
platform, validate that exact image and use an explicit platform with
`--pull never`. Existing shared image tags are not rewritten.
GPU application images must also be native. If CDI fails to provide the
NVIDIA utility or CUDA library, preflight prints the actual machine, UID,
device paths, and executable lookup rather than silently proceeding.

Run only the host/GPU preflight, without stopping services:

    mise run verify:docker:preflight

The preflight can pull/cache the native helper and inspect the GPU, but does
not migrate any app or change service configuration. GPU hardware validation
is still required on the real NVIDIA host.
