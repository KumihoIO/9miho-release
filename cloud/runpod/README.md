# Runpod implementation notes

Status: an alpha controller bridge, Canvas lifecycle adapter, and a guarded
Pod creation script are implemented locally. Durable request/result replay, a
publicly verified official 9miho Runpod image, and live GPU end-to-end
verification are still required
before this path is production-ready. Do not point 9miho directly at a raw
ComfyUI proxy URL.

`setup.ps1` requires an immutable registry digest in `-ImageName`; it does
not silently select an unreviewed community image or mutable tag. `-PlanOnly` validates and
prints the whole cost/security plan without reading a key or calling Runpod:

```powershell
pwsh ./cloud/runpod/setup.ps1 `
  -ImageName ghcr.io/kumihoio/9miho-runpod:1.0.0@sha256:<64-lowercase-hex> `
  -PlanOnly
```

Without `-PlanOnly`, the script asks for the Runpod API key as hidden input,
generates a separate random controller token, pauses while the operator creates
two named Runpod Secrets, then performs exactly one Pod-create request. An
unknown create outcome is never retried automatically. On success it puts the
versioned credential bundle on the clipboard for 9miho's OS-keyring-backed
profile editor; it never writes the bundle to a file. After the operator
confirms the paste, setup clears the unchanged clipboard.

## Maintainer image release

Only Kumiho's release workflow may publish runtime-containing images under the
project license. Operators consume the official digest-pinned
`ghcr.io/kumihoio/9miho-runpod` image; they must not rebuild and redistribute
the proprietary 9miho runtime.

The reviewed inputs live in `image-build.v1.json`: an exact 9miho runtime
release, SHA-256, Minisign key, and a Runpod base image pinned by OCI digest.
`validate_runpod_image_build.py` rejects moving URLs, mismatched versions,
unknown registries, and incomplete pins. The Docker build verifies both the
runtime SHA-256 and its Minisign signature before extraction. Release `.sig`
assets use Tauri's Base64-wrapped Minisign format, so the build decodes the
wrapper before asking Minisign to verify the archive.

Only `.github/workflows/runpod-image.yml` publishes the official image. It is
manual, main-only, refuses to overwrite an existing release tag, emits SBOM and
provenance attestations, and signs the resulting digest with GitHub OIDC. For
the current lock, a maintainer enters `PUBLISH 0.14.4-r1`. New GHCR packages
must then be made Public by a package administrator; `verify-public` with
`VERIFY 0.14.4-r1` proves anonymous resolution, the Sigstore workflow identity,
and GitHub provenance before the digest is offered to users.

If any signing, attestation, or visibility step fails after the registry push,
do not delete or overwrite that tag. Increase only the `-rN` image revision in
a reviewed manifest change and publish a new immutable tag.

Equivalent maintainer-only local build shape:

```bash
docker build -f cloud/runpod/Dockerfile . \
  --build-arg BASE_IMAGE=runpod/pytorch:<reviewed-tag>@sha256:<reviewed-base-digest> \
  --build-arg MIHO_RUNTIME_URL=https://github.com/KumihoIO/9miho-release/releases/download/9miho-vX.Y.Z/9miho-linux-x64.zip \
  --build-arg MIHO_RUNTIME_SHA256=<64-lowercase-hex> \
  --build-arg MIHO_RUNTIME_SIGNATURE_URL=https://github.com/KumihoIO/9miho-release/releases/download/9miho-vX.Y.Z/9miho-linux-x64.zip.sig \
  --build-arg MIHO_MINISIGN_PUBLIC_KEY='<9miho-public-key>' \
  -t ghcr.io/kumihoio/9miho-runpod:X.Y.Z
```

Consumers verify the final digest, never only the tag:

```bash
cosign verify \
  --certificate-identity 'https://github.com/KumihoIO/9miho-release/.github/workflows/runpod-image.yml@refs/heads/main' \
  --certificate-oidc-issuer 'https://token.actions.githubusercontent.com' \
  ghcr.io/kumihoio/9miho-runpod:<version>@sha256:<digest>

gh attestation verify \
  oci://ghcr.io/kumihoio/9miho-runpod@sha256:<digest> \
  --repo KumihoIO/9miho-release
```

The entrypoint keeps ComfyUI, its environment, model weights, generated jobs,
and controller state under `/workspace/9miho`, which is the retained Pod
volume. It exposes only port 9808. ComfyUI 8188 and localsvc 9807 bind to
loopback. A failed bootstrap requests a self-stop; an idle controller stops
only after persisted active jobs and HTTP transfers are both empty.

Runpod injects `RUNPOD_POD_ID` and a Pod-scoped `RUNPOD_API_KEY` into Pods.
The setup script intentionally does **not** copy the user's account API key
into Pod environment variables. The injected key is used only for self-stop;
the account key remains in the local 9miho keyring for start/stop control.

## Why Pods first

Runpod Serverless already scales workers to zero, but its `/run` and `/status`
job API is a different wire contract and very large video/model workflows need
a purpose-built worker image. Pods are closer to the proven GCP VM shape:

1. start a stopped GPU Pod;
2. wait for the authenticated 9miho controller to become ready;
3. submit once and poll the same job ID;
4. download the primary/companion artifacts; and
5. stop the Pod after the queue and leases are idle.

The Pod exposes the controller, not ComfyUI, through an HTTPS proxy port. The
controller follows the routes in
[`remote-controller-v1`](../contracts/remote-controller-v1.md) but not yet all
durability invariants, and forwards jobs to loopback ComfyUI through the
bundled 9miho local service.

## Cost choices

Runpod charges no GPU compute after an ordinary Pod is stopped, but storage is
not free:

| Storage | While running | While stopped | Lifecycle consequence |
|---|---:|---:|---|
| Container disk | $0.10/GB/month | not charged | erased when the Pod stops |
| Pod volume disk | $0.10/GB/month | $0.20/GB/month | preserves `/workspace`; Pod can stop/start |
| Network volume, first 1 TB | $0.07/GB/month | $0.07/GB/month | Pod cannot stop; terminate/recreate instead |

Prices are the official documentation values observed on 2026-08-23 and can
change. The v1 implementation uses a Pod volume because stop/start is
the simplest safe lifecycle. A 300 GB stopped volume is therefore a material
monthly cost, not “free while idle.” The v2 optimization will use a network
volume plus terminate/recreate when cold-start and datacenter constraints are
acceptable.

## Required Runpod configuration

- a Runpod API key stored only in the 9miho OS keyring;
- a separately generated controller access token stored as a Runpod Secret;
- the official digest-pinned Kumiho Pod image, not an unreviewed community
  template or user-redistributed runtime image;
- an exposed HTTPS controller port and no exposed raw ComfyUI port;
- persistent `/workspace` large enough for the selected manifest bundles;
- a CUDA/GPU choice with enough VRAM for those bundles; and
- an idle timeout plus a hard maximum runtime safety stop that starts before
  bootstrap and model installation.

The setup defaults to an ordinary on-demand Pod. `-Spot` is an explicit
experimental opt-in because the current public controller persists active job
IDs but does not yet durably replay request bodies and completed artifacts
after an interrupt. The hard runtime limit defaults to six hours and stops the
Pod even if a stuck job would otherwise keep the idle guard open.

Runpod's Pod REST API uses `Authorization: Bearer <Runpod API key>` and supports
create, start, stop, update, and delete. The public HTTP proxy URL is
`https://<pod-id>-<internal-port>.proxy.runpod.net`; Runpod explicitly states
that proxy ports are public and applications must implement authentication.

## Adapter boundary

Canvas nodes continue to select a named `comfy_local` profile. The existing
`on_demand` mode is being relabelled “Remote GPU controller” without changing
its stored mode ID or node manifests. A GCP profile stores a controller URL and
access token. A Runpod profile additionally needs lifecycle settings (Pod ID,
controller port, and idle policy) plus the Runpod control-plane credential.
Those values belong to the profile/keyring layer, never the Canvas node.

The first implementation will keep controller access and Runpod control-plane
credentials distinct. Reusing the account-level Runpod API key as the public
controller Bearer token would give any controller compromise authority over
the user's Runpod account and is not acceptable.
