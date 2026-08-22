# 9miho public cloud kit

This directory is the public, auditable boundary for installing ComfyUI on a
rented GPU. It does not contain 9miho application source, model weights, user
credentials, or the state of any Kumiho-operated deployment.

## What it installs

The GCP entry point provisions a private Spot GPU VM, a persistent model disk,
a dedicated service account, Cloud NAT for outbound downloads, and an IAP-only
SSH path. The VM installs a pinned ComfyUI build and only the model bundles the
operator selects. Stopping the VM stops GPU/CPU billing, but persistent disks,
snapshots, network egress, and other retained resources can still cost money.

Run:

```powershell
.\cloud\gcp\setup.ps1
```

The script is intentionally interactive. It shows the active Google account,
project, zone, resource names, APIs, estimated storage footprint, and every
write it is about to make before asking for confirmation. Authentication opens
the official `gcloud auth login` and `hf auth login` flows; tokens are not
accepted as command-line arguments and are never written to this checkout.

After the VM reports ready, open a local tunnel:

```powershell
.\cloud\gcp\open-tunnel.ps1 -ProjectId YOUR_PROJECT_ID -Zone YOUR_ZONE
```

Then browse to `http://127.0.0.1:8188`.

Every post-provisioning boot has a six-hour hard stop by default. Stop it as
soon as work completes rather than waiting for that ceiling:

```powershell
.\cloud\gcp\stop-vm.ps1 -ProjectId YOUR_PROJECT_ID -Zone YOUR_ZONE
```

## Required accounts, permissions, and APIs

You need:

- a Google Cloud project with billing enabled;
- permission to enable services and create Compute Engine, IAM, Secret
  Manager, VPC, disk, and IAP tunnel resources;
- sufficient regional quota and actual capacity for the selected GPU; and
- a Hugging Face account with read access to every selected gated model.

The GCP script enables only these services for the standalone ComfyUI layer:

- `compute.googleapis.com`
- `cloudbilling.googleapis.com`
- `cloudresourcemanager.googleapis.com`
- `iam.googleapis.com`
- `iap.googleapis.com`
- `secretmanager.googleapis.com`
- `serviceusage.googleapis.com`

The future 9miho on-demand controller adds its own control-plane APIs. They are
not enabled merely to run ComfyUI.

## Secrets and trust boundary

The Hugging Face read token is stored in a project Secret Manager secret. The
VM service account receives access to that one secret, not project-wide secret
access. The token is fetched only while installing selected models and is not
placed in instance metadata, a startup-script command line, this repository,
or a checked-in environment file.

ComfyUI listens on `127.0.0.1:8188`. Do not change it to `0.0.0.0` or add a
public firewall rule unless you also deploy a reviewed authenticated gateway.
ComfyUI's native HTTP API is not an Internet authentication boundary.

## Model manifest lifecycle

[`models/models.v1.json`](models/models.v1.json) is the source of truth. Each
downloaded file has:

- an immutable Hugging Face repository revision and repository-relative path;
- exact byte size and SHA-256;
- its ComfyUI loader category and destination family;
- gated/license metadata; and
- one or more named bundles.

Update the manifest in a pull request, run the validator/tests, and review the
publisher license before changing a revision. Never replace a digest merely to
make a failed download pass.

```powershell
python .\cloud\scripts\validate_manifest.py .\cloud\models\models.v1.json
python -m unittest discover -s .\cloud\tests -v
```

## Cost lifecycle

- **Running VM:** GPU, vCPU, RAM, disks, and network usage are billable.
- **Stopped VM:** compute is released; persistent disk and stored artifacts are
  still billable.
- **Deleted VM, retained model disk:** only retained resources continue to
  cost money and can be attached to a replacement VM.
- **Deleted model disk:** model data is gone unless a snapshot or other copy
  exists.

The setup script never attaches or formats a same-named existing model disk.
Teardown is a separate, ownership-label-checked command so a one-click install
cannot also become an accidental data deletion path:

```powershell
.\cloud\gcp\teardown.ps1 -ProjectId YOUR_PROJECT_ID -Zone YOUR_ZONE -PlanOnly
```

Without `-DeleteModelDisk`, teardown retains the billable model disk and the
script does not re-import it automatically. Network, IAM, Secret Manager, and
API configuration are also retained for explicit review.
