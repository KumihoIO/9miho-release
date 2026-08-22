from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
MANIFEST = ROOT / "models" / "models.v1.json"
IMAGE_BUILD = ROOT / "runpod" / "image-build.v1.json"
sys.path.insert(0, str(SCRIPTS))

from validate_manifest import ManifestError, load_manifest, validate_manifest  # noqa: E402
from validate_runpod_image_build import (  # noqa: E402
    ImageBuildError,
    load as load_image_build,
    validate as validate_image_build,
    verify_base_index,
)
from verify_comfy_hdr import REQUIRED_NODES, verify_object_info  # noqa: E402


class ManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.raw = json.loads(MANIFEST.read_text(encoding="utf-8"))

    def test_repository_manifest_is_valid_and_fully_pinned(self) -> None:
        manifest = load_manifest(MANIFEST)
        self.assertEqual(set(manifest["bundles"]), {"ltx23-hdr"})
        self.assertEqual(len(manifest["files"]), 4)
        self.assertEqual(
            manifest["bundles"]["ltx23-hdr"]["estimated_download_bytes"],
            sum(item["size"] for item in manifest["files"].values()),
        )
        for item in manifest["files"].values():
            self.assertEqual(len(item["source"]["revision"]), 40)
            self.assertEqual(len(item["sha256"]), 64)
            self.assertNotEqual(item["source"]["revision"], "main")

    def test_rejects_unpinned_revision(self) -> None:
        broken = copy.deepcopy(self.raw)
        broken["files"]["ltx23-dev"]["source"]["revision"] = "main"
        with self.assertRaisesRegex(ManifestError, "40-character commit"):
            validate_manifest(broken)

    def test_rejects_path_traversal(self) -> None:
        broken = copy.deepcopy(self.raw)
        broken["files"]["ltx23-dev"]["source"]["path"] = "../token"
        with self.assertRaisesRegex(ManifestError, "safe repository-relative"):
            validate_manifest(broken)

    def test_rejects_size_drift(self) -> None:
        broken = copy.deepcopy(self.raw)
        broken["files"]["ltx23-dev"]["size"] += 1
        with self.assertRaisesRegex(ManifestError, "estimated_download_bytes"):
            validate_manifest(broken)

    def test_rejects_orphaned_file(self) -> None:
        broken = copy.deepcopy(self.raw)
        broken["files"]["orphan"] = copy.deepcopy(broken["files"]["ltx23-dev"])
        broken["files"]["orphan"]["filename"] = "orphan.safetensors"
        with self.assertRaisesRegex(ManifestError, "not referenced"):
            validate_manifest(broken)


class InstallerTests(unittest.TestCase):
    def test_dry_run_does_not_need_hf_or_create_model_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            models = Path(temp) / "models"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "install_models.py"),
                    "--manifest",
                    str(MANIFEST),
                    "--models-root",
                    str(models),
                    "--bundle",
                    "ltx23-hdr",
                    "--accept-license",
                    "ltx23-hdr",
                    "--dry-run",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(completed.stdout.count("would download"), 4)
            self.assertFalse(models.exists())

    def test_gated_bundle_requires_explicit_acceptance(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            completed = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "install_models.py"),
                    "--manifest",
                    str(MANIFEST),
                    "--models-root",
                    str(Path(temp) / "models"),
                    "--bundle",
                    "ltx23-hdr",
                    "--dry-run",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(completed.returncode, 2)
            self.assertIn("--accept-license ltx23-hdr", completed.stderr)

    def test_hdr_verifier_rejects_a_missing_node(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "MihoSaveHDR"):
            verify_object_info({name: {} for name in REQUIRED_NODES - {"MihoSaveHDR"}})
        verify_object_info({name: {} for name in REQUIRED_NODES})


class RunpodImageBuildTests(unittest.TestCase):
    def setUp(self) -> None:
        self.raw = json.loads(IMAGE_BUILD.read_text(encoding="utf-8"))

    def test_repository_image_build_is_fully_pinned(self) -> None:
        manifest = load_image_build(IMAGE_BUILD)
        self.assertEqual(manifest["image"]["version"], "0.14.4-r1")
        self.assertIn("@sha256:", manifest["base"]["reference"])
        self.assertEqual(
            manifest["base"]["linux_amd64_manifest"],
            "sha256:393d78eef4ad2b5440f2545848a1257078494604e3c3df6b98b0631de4d5f7bb",
        )
        self.assertEqual(
            manifest["runtime"]["sha256"],
            "4873f87838e10e645d4b77a4241cf20f6ae4d9ae6686e46934ebbc8e1917b1f5",
        )
        self.assertNotIn("latest", json.dumps(manifest).lower())

    def test_rejects_a_moving_or_unofficial_base_image(self) -> None:
        broken = copy.deepcopy(self.raw)
        broken["base"]["reference"] = "runpod/pytorch:latest"
        with self.assertRaisesRegex(ImageBuildError, "pinned by sha256"):
            validate_image_build(broken)

    def test_rejects_runtime_and_image_version_drift(self) -> None:
        broken = copy.deepcopy(self.raw)
        broken["runtime"]["release_tag"] = "9miho-v0.14.2"
        with self.assertRaisesRegex(ImageBuildError, "must match"):
            validate_image_build(broken)

    def test_rejects_a_signature_from_another_release(self) -> None:
        broken = copy.deepcopy(self.raw)
        broken["runtime"]["signature_url"] = broken["runtime"][
            "signature_url"
        ].replace("9miho-v0.14.4", "9miho-v0.14.3")
        with self.assertRaisesRegex(ImageBuildError, "matching .sig"):
            validate_image_build(broken)

    def test_base_index_must_contain_the_pinned_linux_amd64_manifest(self) -> None:
        manifest = validate_image_build(copy.deepcopy(self.raw))
        digest = manifest["base"]["linux_amd64_manifest"]
        index = {
            "manifests": [
                {
                    "digest": digest,
                    "platform": {"os": "linux", "architecture": "amd64"},
                },
                {
                    "digest": "sha256:" + "f" * 64,
                    "platform": {"os": "unknown", "architecture": "unknown"},
                },
            ]
        }
        verify_base_index(manifest, index)
        index["manifests"][0]["platform"]["architecture"] = "arm64"
        with self.assertRaisesRegex(ImageBuildError, "linux/amd64"):
            verify_base_index(manifest, index)


class PublicCloudBoundaryTests(unittest.TestCase):
    def test_cloud_tree_contains_no_obvious_credentials_or_personal_email(self) -> None:
        forbidden = [
            r"hf_[A-Za-z0-9]{20,}",
            r"AIza[0-9A-Za-z_-]{20,}",
            r'"private_key"\s*:',
            r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
        ]
        import re

        for path in ROOT.rglob("*"):
            if not path.is_file() or path.suffix in {".pyc", ".zip"}:
                continue
            text = path.read_text(encoding="utf-8")
            for pattern in forbidden:
                self.assertIsNone(re.search(pattern, text), f"{path} matched {pattern}")

    def test_gcp_surface_is_private_and_uses_iap(self) -> None:
        setup = (ROOT / "gcp" / "setup.ps1").read_text(encoding="utf-8")
        bootstrap = (ROOT / "gcp" / "bootstrap-vm.sh").read_text(encoding="utf-8")
        tunnel = (ROOT / "gcp" / "open-tunnel.ps1").read_text(encoding="utf-8")
        self.assertIn("no-address", setup)
        self.assertIn("35.235.240.0/20", setup)
        self.assertIn("--tunnel-through-iap", tunnel)
        self.assertIn("--listen 127.0.0.1", bootstrap)
        self.assertNotIn("--listen 0.0.0.0", bootstrap)
        self.assertNotIn("HF_TOKEN=", setup)
        self.assertIn("will not reuse or mutate same-name resources", setup)
        for surface in (
            "service-accounts",
            "secrets",
            "networks",
            "subnets",
            "firewall-rules",
            "routers",
            "nats",
            "disks",
            "instances",
        ):
            self.assertIn(surface, setup)
        self.assertIn("^[a-z][-a-z0-9]{0,22}$", setup)
        self.assertIn('"--create-disk"', setup)
        self.assertNotIn("compute disks create", setup)
        self.assertIn("Removing only resources created by this invocation", setup)
        self.assertIn('$SetupId = [Guid]::NewGuid().ToString("N")', setup)
        self.assertIn("Get-GcloudJson", setup)
        self.assertIn("Test-OwnedDescription", setup)
        self.assertIn("Test-OwnedLabel", setup)
        self.assertLess(
            setup.index('Get-GcloudJson @("compute", "instances", "describe"'),
            setup.index('Invoke-GcloudCleanup "VM $InstanceName"'),
        )
        for cleanup_surface in (
            '"instances", "delete"',
            '"disks", "delete"',
            '"nats", "delete"',
            '"routers", "delete"',
            '"firewall-rules", "delete"',
            '"subnets", "delete"',
            '"networks", "delete"',
            '"secrets", "delete"',
            '"service-accounts", "delete"',
        ):
            self.assertIn(cleanup_surface, setup)
        self.assertIn("9miho-format-new-model-disk=1", setup)
        self.assertIn("new-disk authorization marker", bootstrap)
        self.assertNotIn("chmod -R a+rX", bootstrap)

    def test_native_hdr_assets_are_portable_json(self) -> None:
        for relative in (
            "comfy_nodes/miho_hdr/example_workflows/9miho_sdr_to_hdr.json",
            "comfy_nodes/miho_hdr/subgraphs/9miho_sdr_to_hdr.json",
        ):
            path = ROOT / relative
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict)
            serialized = json.dumps(data)
            self.assertNotIn("gs://", serialized)
            self.assertNotRegex(serialized, r"[A-Za-z]:\\")

    def test_runpod_setup_has_a_non_mutating_plan_and_separate_secrets(self) -> None:
        setup = (ROOT / "runpod" / "setup.ps1").read_text(encoding="utf-8")
        self.assertIn("PlanOnly: no Runpod API call", setup)
        self.assertIn("io.kumiho.9miho.runpod-credential/v1", setup)
        self.assertIn("runpod_api_key", setup)
        self.assertIn("controller_token", setup)
        self.assertIn('ports = @("9808/http")', setup)
        self.assertNotIn('"8188/http"', setup)
        self.assertIn("No automatic retry was attempted", setup)
        self.assertIn("exact-name Pod was reconciled and stopped", setup)
        self.assertIn("[string]$_.imageName -ceq $ImageName", setup)
        self.assertIn("Refusing to reuse it", setup)
        self.assertIn("@sha256:", setup)
        self.assertIn("Clipboard commands are unavailable", setup)
        self.assertIn('Set-Clipboard -Value ""', setup)
        self.assertIn("finally {", setup)
        self.assertNotIn("shown once", setup)
        self.assertIn("interruptible = $Spot.IsPresent", setup)
        self.assertNotIn("RUNPOD_API_KEY =", setup)
        self.assertIn("ghcr.io/kumihoio/9miho-runpod", setup)

    def test_runpod_controller_has_no_framework_or_cloud_sdk_dependency(self) -> None:
        controller = (ROOT / "runpod" / "controller.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('self.headers.get("Authorization"', controller)
        self.assertIn("HOP_HEADERS", controller)
        self.assertIn("active-jobs.json", controller)
        self.assertNotIn("fastapi", controller.lower())
        self.assertNotIn("boto", controller.lower())

    def test_runpod_image_exposes_only_the_authenticated_edge(self) -> None:
        dockerfile = (ROOT / "runpod" / "Dockerfile").read_text(encoding="utf-8")
        entrypoint = (ROOT / "runpod" / "entrypoint.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn("EXPOSE 9808", dockerfile)
        self.assertNotIn("EXPOSE 8188", dockerfile)
        self.assertIn("--listen 127.0.0.1 --port 8188", entrypoint)
        self.assertIn("--host 127.0.0.1 --port 9807", entrypoint)
        self.assertIn("--accept-license ltx23-hdr", entrypoint)
        self.assertIn("requesting a Pod stop", entrypoint)
        self.assertIn("Automatic Pod stop is not confirmed", entrypoint)
        self.assertIn("request_pod_stop_until_confirmed", entrypoint)
        self.assertIn("automatic stop is impossible", entrypoint)
        self.assertLess(
            entrypoint.index('sleep "$MAX_RUNTIME_SECONDS"'),
            entrypoint.index("git clone https://github.com/Comfy-Org/ComfyUI.git"),
        )
        runpod_setup = (ROOT / "runpod" / "setup.ps1").read_text(encoding="utf-8")
        self.assertIn("MIHO_MAX_RUNTIME_SECONDS", runpod_setup)

    def test_runpod_image_release_is_signed_attested_and_immutable(self) -> None:
        dockerfile = (ROOT / "runpod" / "Dockerfile").read_text(encoding="utf-8")
        workflow = (ROOT.parent / ".github" / "workflows" / "runpod-image.yml").read_text(
            encoding="utf-8"
        )
        image_build = load_image_build(IMAGE_BUILD)
        self.assertIn(f"ARG BASE_IMAGE={image_build['base']['reference']}", dockerfile)
        dockerignore = (ROOT.parent / ".dockerignore").read_text(encoding="utf-8")
        self.assertEqual(
            dockerignore.splitlines(), ["**", "!cloud/**", "!LICENSE", "!NOTICE"]
        )
        self.assertIn("COPY LICENSE NOTICE /opt/9miho-cloud/", dockerfile)
        self.assertIn("MIHO_RUNTIME_SIGNATURE_URL", dockerfile)
        self.assertIn("base64 -d", dockerfile)
        self.assertIn("minisign -Vm", dockerfile)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertNotIn("pull_request:", workflow)
        self.assertIn("github.ref == 'refs/heads/main'", workflow)
        self.assertIn("already exists; immutable release tags", workflow)
        self.assertIn("cosign sign --yes", workflow)
        self.assertIn("actions/attest@1e69f48", workflow)
        self.assertIn("verify-public", workflow)
        self.assertIn("gh attestation verify", workflow)
        self.assertNotRegex(workflow, r"uses:\s+[^\s]+@(v\d+|main|master)\s*$")

    def test_generated_python_is_ignored(self) -> None:
        ignore = (ROOT.parent / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("__pycache__/", ignore)
        self.assertIn("*.pyc", ignore)
        for path in ROOT.rglob("*.pyc"):
            ignored = subprocess.run(
                ["git", "check-ignore", "--quiet", str(path)], check=False
            )
            self.assertEqual(ignored.returncode, 0, str(path))

    def test_gcp_lifecycle_scripts_are_ownership_guarded(self) -> None:
        stop = (ROOT / "gcp" / "stop-vm.ps1").read_text(encoding="utf-8")
        teardown = (ROOT / "gcp" / "teardown.ps1").read_text(encoding="utf-8")
        for script in (stop, teardown):
            self.assertIn("managed-by", script)
            self.assertIn("9miho-public-kit", script)
        self.assertIn("Type '$InstanceName'", teardown)
        self.assertIn("Type '$DiskName'", teardown)


if __name__ == "__main__":
    unittest.main()
