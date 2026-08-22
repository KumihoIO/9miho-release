ARG BASE_IMAGE=docker.io/runpod/pytorch:1.0.3-cu1300-torch290-ubuntu2404@sha256:8540e7b8e52d082784a58caff16ea0fa8c5dafe5aab191959f1b2facbf2a881c
FROM ${BASE_IMAGE}

ARG MIHO_RUNTIME_URL
ARG MIHO_RUNTIME_SHA256
ARG MIHO_RUNTIME_SIGNATURE_URL
ARG MIHO_MINISIGN_PUBLIC_KEY

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       ca-certificates curl ffmpeg git minisign python3 python3-venv unzip \
    && rm -rf /var/lib/apt/lists/*

RUN case "$MIHO_RUNTIME_URL" in \
      https://github.com/KumihoIO/9miho-release/releases/download/*/9miho-linux-x64.zip) ;; \
      *) echo "MIHO_RUNTIME_URL must be an immutable KumihoIO/9miho-release Linux asset" >&2; exit 2 ;; \
    esac \
    && case "$MIHO_RUNTIME_SIGNATURE_URL" in \
      "$MIHO_RUNTIME_URL.sig") ;; \
      *) echo "MIHO_RUNTIME_SIGNATURE_URL must match the immutable runtime asset" >&2; exit 2 ;; \
    esac \
    && echo "$MIHO_RUNTIME_SHA256" | grep -Eq '^[0-9a-f]{64}$' \
    && echo "$MIHO_MINISIGN_PUBLIC_KEY" | grep -Eq '^RWQ[A-Za-z0-9+/]{53}$' \
    && mkdir -p /opt/9miho-runtime \
    && curl -fL --retry 3 "$MIHO_RUNTIME_URL" -o /tmp/9miho-linux-x64.zip \
    && curl -fL --retry 3 "$MIHO_RUNTIME_SIGNATURE_URL" -o /tmp/9miho-linux-x64.zip.sig \
    && echo "$MIHO_RUNTIME_SHA256  /tmp/9miho-linux-x64.zip" | sha256sum -c - \
    && base64 -d /tmp/9miho-linux-x64.zip.sig \
       > /tmp/9miho-linux-x64.zip.minisig \
    && minisign -Vm /tmp/9miho-linux-x64.zip \
       -x /tmp/9miho-linux-x64.zip.minisig -P "$MIHO_MINISIGN_PUBLIC_KEY" \
    && unzip -q /tmp/9miho-linux-x64.zip -d /opt/9miho-runtime \
    && chmod 0755 /opt/9miho-runtime/9miho \
    && rm /tmp/9miho-linux-x64.zip /tmp/9miho-linux-x64.zip.sig \
       /tmp/9miho-linux-x64.zip.minisig

COPY cloud /opt/9miho-cloud
COPY LICENSE NOTICE /opt/9miho-cloud/
RUN chmod 0755 /opt/9miho-cloud/runpod/entrypoint.sh \
    /opt/9miho-cloud/runpod/controller.py

EXPOSE 9808
ENTRYPOINT ["/opt/9miho-cloud/runpod/entrypoint.sh"]
