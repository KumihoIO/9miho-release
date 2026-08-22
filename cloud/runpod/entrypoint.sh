#!/usr/bin/env bash
set -Eeuo pipefail

ROOT=/workspace/9miho
COMFY="$ROOT/ComfyUI"
VENV="$ROOT/comfy-venv"
MODELS="$ROOT/models"
MANIFEST=/opt/9miho-cloud/models/models.v1.json
RUNTIME_STATE="$ROOT/runtime-state"
LOGS="$ROOT/logs"
COMFY_PID=""
LOCALSVC_PID=""
HARD_STOP_PID=""

request_pod_stop() {
  python3 -c 'import os, urllib.request; pod=os.environ["RUNPOD_POD_ID"]; key=os.environ["RUNPOD_API_KEY"]; req=urllib.request.Request(f"https://rest.runpod.io/v1/pods/{pod}/stop", method="POST", headers={"Authorization": f"Bearer {key}"}); urllib.request.urlopen(req, timeout=30).read()'
}

request_pod_stop_until_confirmed() {
  while ! request_pod_stop; do
    echo "Automatic Pod stop is not confirmed; retrying in 30 seconds. Stop ${RUNPOD_POD_ID:-unknown} in the Runpod console now if this persists" >&2
    sleep 30
  done
}

cleanup() {
  [[ -z "$HARD_STOP_PID" ]] || kill "$HARD_STOP_PID" 2>/dev/null || true
  [[ -z "$LOCALSVC_PID" ]] || kill "$LOCALSVC_PID" 2>/dev/null || true
  [[ -z "$COMFY_PID" ]] || kill "$COMFY_PID" 2>/dev/null || true
}

stop_self_on_failure() {
  status=$?
  if [[ $status -eq 0 ]]; then return; fi
  echo "Runpod bootstrap failed; requesting a Pod stop to contain GPU cost" >&2
  if [[ -z "${RUNPOD_POD_ID:-}" || -z "${RUNPOD_API_KEY:-}" ]]; then
    echo "Runpod did not inject the Pod ID/API key, so automatic stop is impossible. Stop this Pod in the Runpod console now" >&2
    exit "$status"
  fi
  request_pod_stop_until_confirmed
  exit "$status"
}
trap stop_self_on_failure ERR
trap cleanup EXIT

for required in MIHO_CONTROLLER_TOKEN HF_TOKEN RUNPOD_POD_ID RUNPOD_API_KEY; do
  value="${!required:-}"
  if [[ -z "$value" || "$value" == *'{{ RUNPOD_SECRET_'* ]]; then
    echo "$required is missing; configure the named Runpod Secret" >&2
    false
  fi
done
if [[ "${MIHO_ACCEPTED_BUNDLES:-}" != "ltx23-hdr" ]]; then
  echo "MIHO_ACCEPTED_BUNDLES must record ltx23-hdr acceptance before model download" >&2
  false
fi
MAX_RUNTIME_SECONDS="${MIHO_MAX_RUNTIME_SECONDS:-21600}"
if [[ ! "$MAX_RUNTIME_SECONDS" =~ ^[0-9]+$ ]] ||
   (( MAX_RUNTIME_SECONDS < 1800 || MAX_RUNTIME_SECONDS > 86400 )); then
  echo "MIHO_MAX_RUNTIME_SECONDS must be an integer from 1800 through 86400" >&2
  false
fi
(
  sleep "$MAX_RUNTIME_SECONDS"
  echo "Runpod hard runtime limit reached; requesting a Pod stop" >&2
  request_pod_stop_until_confirmed
) &
HARD_STOP_PID=$!

read_manifest() {
  python3 - "$MANIFEST" "$1" <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
value = data
for part in sys.argv[2].split("."):
    value = value[int(part)] if isinstance(value, list) else value[part]
print(value)
PY
}

COMFY_COMMIT="$(read_manifest runtime.comfyui.revision)"
LTX_REPO="$(read_manifest runtime.custom_nodes.0.repository)"
LTX_COMMIT="$(read_manifest runtime.custom_nodes.0.revision)"
HF_VERSION="$(read_manifest runtime.python_packages.huggingface_hub)"
KORNIA_VERSION="$(read_manifest runtime.python_packages.kornia)"
TORCH_VERSION="$(read_manifest runtime.python_packages.torch)"
TORCHVISION_VERSION="$(read_manifest runtime.python_packages.torchvision)"
TORCHAUDIO_VERSION="$(read_manifest runtime.python_packages.torchaudio)"
EXPECTED_STATE="$COMFY_COMMIT:$LTX_COMMIT:$HF_VERSION:$KORNIA_VERSION:$TORCH_VERSION"

mkdir -p "$ROOT" "$MODELS" "$LOGS" "$ROOT/runtime" "$ROOT/comfy-output"
if [[ ! -d "$COMFY/.git" ]]; then
  git clone https://github.com/Comfy-Org/ComfyUI.git "$COMFY"
fi
git -C "$COMFY" fetch --depth 1 origin "$COMFY_COMMIT"
git -C "$COMFY" reset --hard --quiet
git -C "$COMFY" checkout --detach "$COMFY_COMMIT"

LTX="$COMFY/custom_nodes/ComfyUI-LTXVideo"
if [[ ! -d "$LTX/.git" ]]; then git clone "$LTX_REPO" "$LTX"; fi
git -C "$LTX" fetch --depth 1 origin "$LTX_COMMIT"
git -C "$LTX" reset --hard --quiet
git -C "$LTX" checkout --detach "$LTX_COMMIT"
rm -rf -- "$COMFY/custom_nodes/miho_hdr"
cp -a /opt/9miho-cloud/comfy_nodes/miho_hdr "$COMFY/custom_nodes/miho_hdr"

CURRENT_STATE="$(cat "$RUNTIME_STATE" 2>/dev/null || true)"
if [[ "$CURRENT_STATE" != "$EXPECTED_STATE" || ! -x "$VENV/bin/python" ]]; then
  rm -rf -- "$VENV"
  python3 -m venv --system-site-packages "$VENV"
  "$VENV/bin/pip" install --upgrade pip
  "$VENV/bin/pip" install -r "$COMFY/requirements.txt"
  "$VENV/bin/pip" install -r "$LTX/requirements.txt"
  "$VENV/bin/pip" install -r "$COMFY/custom_nodes/miho_hdr/requirements.txt"
  "$VENV/bin/pip" install "huggingface_hub==$HF_VERSION" "kornia==$KORNIA_VERSION"
  "$VENV/bin/pip" install --upgrade --force-reinstall \
    "torch==$TORCH_VERSION" "torchvision==$TORCHVISION_VERSION" \
    "torchaudio==$TORCHAUDIO_VERSION" \
    --index-url https://download.pytorch.org/whl/cu130
  printf '%s' "$EXPECTED_STATE" > "$RUNTIME_STATE.tmp"
  mv "$RUNTIME_STATE.tmp" "$RUNTIME_STATE"
fi

export PATH="$VENV/bin:$PATH"
python /opt/9miho-cloud/scripts/install_models.py \
  --manifest "$MANIFEST" --models-root "$MODELS" \
  --bundle ltx23-hdr --accept-license ltx23-hdr

cat > "$ROOT/extra_model_paths.yaml.tmp" <<YAML
miho_runpod:
  base_path: $MODELS/ltx23
  checkpoints: .
  text_encoders: .
  loras: .
YAML
mv "$ROOT/extra_model_paths.yaml.tmp" "$ROOT/extra_model_paths.yaml"

export OPENCV_IO_ENABLE_OPENEXR=1
"$VENV/bin/python" "$COMFY/main.py" \
  --listen 127.0.0.1 --port 8188 \
  --extra-model-paths-config "$ROOT/extra_model_paths.yaml" \
  --output-directory "$ROOT/comfy-output" \
  >"$LOGS/comfyui.log" 2>&1 &
COMFY_PID=$!

for _ in $(seq 1 180); do
  curl -fsS http://127.0.0.1:8188/system_stats >/dev/null && break
  kill -0 "$COMFY_PID"
  sleep 5
done
curl -fsS http://127.0.0.1:8188/system_stats >/dev/null

/opt/9miho-runtime/9miho --localsvc \
  --host 127.0.0.1 --port 9807 --engine comfy \
  --comfy-url http://127.0.0.1:8188 \
  --models-dir "$MODELS/ltx23" --data-dir "$ROOT/runtime" \
  >"$LOGS/localsvc.log" 2>&1 &
LOCALSVC_PID=$!

for _ in $(seq 1 120); do
  curl -fsS http://127.0.0.1:9807/healthz >/dev/null && break
  kill -0 "$LOCALSVC_PID"
  sleep 5
done
curl -fsS http://127.0.0.1:9807/healthz >/dev/null
"$VENV/bin/python" /opt/9miho-cloud/scripts/verify_comfy_hdr.py \
  --kornia-version "$KORNIA_VERSION"

python3 /opt/9miho-cloud/runpod/controller.py
echo "Runpod controller exited unexpectedly; requesting a Pod stop" >&2
false
