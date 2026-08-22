ARG BASE_IMAGE
FROM ${BASE_IMAGE}

ARG MIHO_RUNTIME_URL
ARG MIHO_RUNTIME_SHA256

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
       ca-certificates curl ffmpeg git python3 python3-venv unzip \
    && rm -rf /var/lib/apt/lists/*

RUN case "$MIHO_RUNTIME_URL" in \
      https://github.com/KumihoIO/9miho-release/releases/download/*/9miho-linux-x64.zip) ;; \
      *) echo "MIHO_RUNTIME_URL must be an immutable KumihoIO/9miho-release Linux asset" >&2; exit 2 ;; \
    esac \
    && echo "$MIHO_RUNTIME_SHA256" | grep -Eq '^[0-9a-f]{64}$' \
    && mkdir -p /opt/9miho-runtime \
    && curl -fL --retry 3 "$MIHO_RUNTIME_URL" -o /tmp/9miho-linux-x64.zip \
    && echo "$MIHO_RUNTIME_SHA256  /tmp/9miho-linux-x64.zip" | sha256sum -c - \
    && unzip -q /tmp/9miho-linux-x64.zip -d /opt/9miho-runtime \
    && chmod 0755 /opt/9miho-runtime/9miho \
    && rm /tmp/9miho-linux-x64.zip

COPY cloud /opt/9miho-cloud
RUN chmod 0755 /opt/9miho-cloud/runpod/entrypoint.sh \
    /opt/9miho-cloud/runpod/controller.py

EXPOSE 9808
ENTRYPOINT ["/opt/9miho-cloud/runpod/entrypoint.sh"]
