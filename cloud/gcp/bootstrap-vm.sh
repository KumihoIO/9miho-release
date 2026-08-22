#!/usr/bin/env bash
set -Eeuo pipefail
exec > >(tee -a /var/log/9miho-cloud-bootstrap.log) 2>&1

DEADLINE_UNIT="9miho-cloud-bootstrap-deadline-$(date +%s)"
FIRST_BOOT=false

power_off_on_error() {
  status="${1:-$?}"
  trap - ERR
  echo "9miho cloud bootstrap failed with status $status; powering off to stop compute billing"
  systemctl poweroff --no-block || shutdown -h now || true
  exit "$status"
}
trap power_off_on_error ERR

systemd-run --quiet --collect --unit="$DEADLINE_UNIT" \
  --on-active=120m /bin/systemctl poweroff

metadata() {
  curl -fsS -H 'Metadata-Flavor: Google' \
    "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"
}

DEVICE_NAME="$(metadata 9miho-model-device)"
FORMAT_NEW_MODEL_DISK="$(metadata 9miho-format-new-model-disk)"
HF_SECRET="$(metadata 9miho-hf-secret)"
CLOUD_KIT_REVISION="$(metadata 9miho-cloud-kit-revision)"
BUNDLES_CSV="$(metadata 9miho-model-bundles)"
LICENSE_BUNDLES_CSV="$(metadata 9miho-license-bundles)"
MAX_RUNTIME_MINUTES="$(metadata 9miho-max-runtime-minutes)"
DEVICE="/dev/disk/by-id/google-$DEVICE_NAME"
INSTALL_ROOT="/opt/9miho-cloud"
COMFY_ROOT="$INSTALL_ROOT/ComfyUI"
VENV="$INSTALL_ROOT/venv"
TOOLS_VENV="$INSTALL_ROOT/tools-venv"
KIT_ROOT="$INSTALL_ROOT/9miho-release"
MODELS_ROOT="/mnt/9miho-models"
MANIFEST="$INSTALL_ROOT/models.v1.json"
MODEL_INSTALLER="$INSTALL_ROOT/install_models.py"
VALIDATOR="$INSTALL_ROOT/validate_manifest.py"
HDR_VERIFIER="$INSTALL_ROOT/verify_comfy_hdr.py"
READY_MARKER="$INSTALL_ROOT/.ready"

if [[ ! "$CLOUD_KIT_REVISION" =~ ^[0-9a-f]{40}$ ]]; then
  echo "9miho-cloud-kit-revision must be an immutable 40-character commit"
  exit 2
fi
if [[ ! "$DEVICE_NAME" =~ ^[a-z][-a-z0-9]{0,62}$ ]]; then
  echo "invalid model disk device name"
  exit 2
fi
if [[ ! "$BUNDLES_CSV" =~ ^[a-z0-9][a-z0-9,-]*$ ]]; then
  echo "invalid model bundle list"
  exit 2
fi
if [[ "$LICENSE_BUNDLES_CSV" != "$BUNDLES_CSV" ]]; then
  echo "selected model bundles do not have matching recorded license acceptance"
  exit 2
fi
if [[ ! "$MAX_RUNTIME_MINUTES" =~ ^[0-9]+$ ]] || (( MAX_RUNTIME_MINUTES < 60 || MAX_RUNTIME_MINUTES > 1440 )); then
  echo "9miho-max-runtime-minutes must be between 60 and 1440"
  exit 2
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  ca-certificates curl ffmpeg git jq python3-venv rsync unzip

for _ in $(seq 1 60); do
  [[ -b "$DEVICE" ]] && break
  sleep 2
done
[[ -b "$DEVICE" ]] || { echo "model disk $DEVICE did not appear"; exit 3; }

mkdir -p "$MODELS_ROOT" "$INSTALL_ROOT"
if ! blkid "$DEVICE" >/dev/null 2>&1; then
  [[ "$FORMAT_NEW_MODEL_DISK" == "1" ]] || {
    echo "refusing to format a model disk without the new-disk authorization marker"
    exit 3
  }
  echo "Formatting new model disk $DEVICE as ext4"
  mkfs.ext4 -F -L 9miho-models "$DEVICE"
fi
if ! findmnt -rn "$MODELS_ROOT" >/dev/null 2>&1; then
  mount "$DEVICE" "$MODELS_ROOT"
fi
if ! grep -Fq 'LABEL=9miho-models /mnt/9miho-models' /etc/fstab; then
  echo 'LABEL=9miho-models /mnt/9miho-models ext4 defaults,nofail 0 2' >> /etc/fstab
fi

if [[ -f "$READY_MARKER" ]] && \
   [[ "$(cat "$READY_MARKER")" == "$CLOUD_KIT_REVISION:$BUNDLES_CSV" ]] && \
   [[ -x "$VENV/bin/python" ]] && [[ -f /etc/systemd/system/9miho-comfyui.service ]]; then
  echo "Reusing provisioned ComfyUI for cloud kit $CLOUD_KIT_REVISION"
  systemctl stop "$DEADLINE_UNIT.timer" || true
  systemd-run --quiet --collect --unit="9miho-cloud-max-runtime-$(date +%s)" \
    --on-active="${MAX_RUNTIME_MINUTES}m" /bin/systemctl poweroff
  exit 0
fi
FIRST_BOOT=true

rm -rf -- "$KIT_ROOT.tmp"
git clone --filter=blob:none --no-checkout \
  https://github.com/KumihoIO/9miho-release.git "$KIT_ROOT.tmp"
git -C "$KIT_ROOT.tmp" checkout --detach "$CLOUD_KIT_REVISION"
rm -rf -- "$KIT_ROOT"
mv "$KIT_ROOT.tmp" "$KIT_ROOT"

cp "$KIT_ROOT/cloud/models/models.v1.json" "$MANIFEST"
cp "$KIT_ROOT/cloud/scripts/install_models.py" "$MODEL_INSTALLER"
cp "$KIT_ROOT/cloud/scripts/validate_manifest.py" "$VALIDATOR"
cp "$KIT_ROOT/cloud/scripts/verify_comfy_hdr.py" "$HDR_VERIFIER"
python3 "$VALIDATOR" "$MANIFEST"

COMFY_REPOSITORY="$(jq -er '.runtime.comfyui.repository' "$MANIFEST")"
COMFY_REVISION="$(jq -er '.runtime.comfyui.revision' "$MANIFEST")"
LTX_REPOSITORY="$(jq -er '.runtime.custom_nodes[] | select(.id == "comfyui-ltxvideo") | .repository' "$MANIFEST")"
LTX_REVISION="$(jq -er '.runtime.custom_nodes[] | select(.id == "comfyui-ltxvideo") | .revision' "$MANIFEST")"
HF_VERSION="$(jq -er '.runtime.python_packages.huggingface_hub' "$MANIFEST")"
KORNIA_VERSION="$(jq -er '.runtime.python_packages.kornia' "$MANIFEST")"
TORCH_VERSION="$(jq -er '.runtime.python_packages.torch' "$MANIFEST")"
TORCHAUDIO_VERSION="$(jq -er '.runtime.python_packages.torchaudio' "$MANIFEST")"
TORCHVISION_VERSION="$(jq -er '.runtime.python_packages.torchvision' "$MANIFEST")"

rm -rf -- "$COMFY_ROOT.tmp"
git clone --filter=blob:none --no-checkout "$COMFY_REPOSITORY" "$COMFY_ROOT.tmp"
git -C "$COMFY_ROOT.tmp" checkout --detach "$COMFY_REVISION"
rm -rf -- "$COMFY_ROOT"
mv "$COMFY_ROOT.tmp" "$COMFY_ROOT"

git clone --filter=blob:none --no-checkout "$LTX_REPOSITORY" \
  "$COMFY_ROOT/custom_nodes/ComfyUI-LTXVideo"
git -C "$COMFY_ROOT/custom_nodes/ComfyUI-LTXVideo" checkout --detach "$LTX_REVISION"
cp -a "$KIT_ROOT/cloud/comfy_nodes/miho_hdr" "$COMFY_ROOT/custom_nodes/miho_hdr"

rm -rf -- "$VENV" "$TOOLS_VENV"
python3 -m venv "$VENV"
python3 -m venv "$TOOLS_VENV"
"$VENV/bin/pip" install --upgrade pip
"$VENV/bin/pip" install -r "$COMFY_ROOT/requirements.txt"
"$VENV/bin/pip" install -r "$COMFY_ROOT/custom_nodes/ComfyUI-LTXVideo/requirements.txt"
"$VENV/bin/pip" install -r "$COMFY_ROOT/custom_nodes/miho_hdr/requirements.txt"
"$VENV/bin/pip" install "kornia==$KORNIA_VERSION"
"$VENV/bin/pip" install --upgrade --force-reinstall \
  "torch==$TORCH_VERSION" "torchvision==$TORCHVISION_VERSION" \
  "torchaudio==$TORCHAUDIO_VERSION" \
  --index-url https://download.pytorch.org/whl/cu130
"$TOOLS_VENV/bin/pip" install --upgrade pip "huggingface_hub==$HF_VERSION"

ln -sf "$TOOLS_VENV/bin/hf" /usr/local/bin/hf
HF_TOKEN="$(gcloud secrets versions access latest --secret "$HF_SECRET")"
export HF_TOKEN
IFS=',' read -r -a BUNDLES <<< "$BUNDLES_CSV"
INSTALL_ARGS=(--manifest "$MANIFEST" --models-root "$MODELS_ROOT")
for bundle in "${BUNDLES[@]}"; do
  INSTALL_ARGS+=(--bundle "$bundle" --accept-license "$bundle")
done
"$TOOLS_VENV/bin/python" "$MODEL_INSTALLER" "${INSTALL_ARGS[@]}"
unset HF_TOKEN

cat > "$COMFY_ROOT/extra_model_paths.9miho-cloud.yaml" <<EOF
9miho_ltx23:
  base_path: $MODELS_ROOT/ltx23
  checkpoints: .
  diffusion_models: .
  text_encoders: .
  loras: .
  vae: .
EOF

cat > /etc/systemd/system/9miho-comfyui.service <<EOF
[Unit]
Description=9miho private ComfyUI service
After=network-online.target
Wants=network-online.target
RequiresMountsFor=$MODELS_ROOT

[Service]
Type=simple
User=9miho-comfy
Group=9miho-comfy
WorkingDirectory=$COMFY_ROOT
Environment=OPENCV_IO_ENABLE_OPENEXR=1
ExecStart=$VENV/bin/python main.py --listen 127.0.0.1 --port 8188 --extra-model-paths-config $COMFY_ROOT/extra_model_paths.9miho-cloud.yaml
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

if ! id 9miho-comfy >/dev/null 2>&1; then
  useradd --system --home-dir /nonexistent --shell /usr/sbin/nologin 9miho-comfy
fi
chown -R 9miho-comfy:9miho-comfy "$COMFY_ROOT"
chgrp -R 9miho-comfy "$MODELS_ROOT"
chmod -R u=rwX,g=rX,o= "$MODELS_ROOT"
systemctl daemon-reload
systemctl enable --now 9miho-comfyui.service
for _ in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:8188/object_info >/dev/null; then
    break
  fi
  sleep 5
done
curl -fsS http://127.0.0.1:8188/object_info >/dev/null
nvidia-smi
"$VENV/bin/python" "$HDR_VERIFIER" --kornia-version "$KORNIA_VERSION"

printf '%s' "$CLOUD_KIT_REVISION:$BUNDLES_CSV" > "$READY_MARKER.tmp"
mv "$READY_MARKER.tmp" "$READY_MARKER"
systemctl stop "$DEADLINE_UNIT.timer" || true

if [[ "$FIRST_BOOT" == true ]]; then
  echo "Initial provisioning completed; powering off to stop compute billing"
  systemctl poweroff --no-block
fi
