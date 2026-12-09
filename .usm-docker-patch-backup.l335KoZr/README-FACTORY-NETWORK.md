# Factory rootless networking and registry fixture repair

## Observed failures

1. Stable Audio image builds, then `podman run` exits 126 while Pasta cannot open `/run/universal-sandbox-factory/containers/networks/rootless-netns/rootless-netns-conn.pid`. The old Factory creates a named bridge per child. That path requires a shared rootless network namespace. The exact reason for the OS permission denial (DAC/SELinux/AppArmor) is not established by the log alone.
2. The real registry integration fixture assumes `structuredContent` is always populated. SDK 1.30.0 was observed returning a single JSON text block for a `-> dict` FastMCP tool instead. The fixture now checks the actual JSON object in either valid representation and still requires the child call to succeed. The production gateway preserves the original MCP `content` and `structuredContent`.

## Change

New child deployments use `--network=slirp4netns:allow_host_loopback=false` with Podman 4/5, or direct `pasta` with automatic container-to-host port forwarding disabled on Podman 6+ (slirp4netns removed). They no longer create named bridges. Existing deployed revisions and legacy named networks are preserved. The Factory starts a disposable rootless probe before building any new child, verifies a unique HTTP response over a published 127.0.0.1 port, and verifies NVIDIA visibility for GPU deployments. The host remains shared and no AppArmor/SELinux profile, permission on `/run`, driver, Docker socket or KVM setting is changed. The new network mode does not imply a complete LAN egress firewall.

## Apply to V3.3 with Registry source patch already applied

From the operator checkout, extract the corrective ZIP and run its `apply.sh CHECKOUT --enable`. It updates reviewed sources, then calls the registry setup. That runs the actual MCP fixture first and the actual rootless network probe before copying sources to the installed control plane. If either test fails, no new Factory code is activated. The Factory alone is restarted, with the existing rollback backup mechanism. Do not run during active maintenance jobs. No secrets, GPU policy, data volumes, previous child revisions, tunnel or KVM configuration are reset.

Re-run the checks independently:

```sh
mise run verify:registry
mise run verify:network
```

The explicit `verify:network` task additionally checks a small HTTPS request to the Stable Audio model repository. The network probe uses the dedicated `sandbox-deploy` user, `XDG_RUNTIME_DIR`, rootless Podman, and loopback port publication. It removes only its own random test container on exit. If a probe fails, inspect the detailed Podman error. Do not delete the whole runtime directory, use `chmod 777`, disable security profiles or reset Podman storage. Podman 4/5 requires `slirp4netns` installed (the existing installer already requests it). Podman 6+ uses direct Pasta; actual compatibility must be verified on the host. GPU visibility in this network probe complements the real CUDA memory test `mise run verify:gpu`, not a model inference test.

After both checks pass, refresh the Maintenance Sandbox actions in ChatGPT and redeploy Stable Audio with `gpu=true,persistent_data=true`. Its previous source bundle is retained in Universal Sandbox. The existing Stable Audio data volume is not removed. The previous failure happened before a successful child publication. The actual TensorRT build, CUDA generation and authenticated discovery still require successful deployment.
