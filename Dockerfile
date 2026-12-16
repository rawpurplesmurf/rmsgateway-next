# ── Build stage ────────────────────────────────────────────────────────────────
# Pinned to Python 3.12.16 (Debian Trixie) OCI index digest for reproducible builds
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS builder

WORKDIR /build

# ── Local proxy mirrors & internal Root CA ─────────────────────────────────────
ENV PIP_INDEX_URL=https://nexus.internal/repository/pypi-mirror/simple \
    PIP_TRUSTED_HOST=nexus.internal \
    PIP_CERT=/etc/ssl/certs/ca-certificates.crt \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN sed -i \
    -e 's|http://deb.debian.org|http://apt-cacher.microk8s.internal/deb.debian.org|g' \
    -e 's|http://security.debian.org|http://apt-cacher.microk8s.internal/security.debian.org|g' \
    /etc/apt/sources.list.d/debian.sources /etc/apt/sources.list 2>/dev/null || true

COPY certs/root_ca.crt /usr/local/share/ca-certificates/root_ca.crt
RUN apt-get update && \
    apt-get upgrade -y && \
    apt-get install -y --no-install-recommends ca-certificates && \
    update-ca-certificates && \
    rm -rf /var/lib/apt/lists/*

# Install runtime dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt


# ── Runtime stage ──────────────────────────────────────────────────────────────
# Keep digest synchronized with the builder stage above
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

LABEL org.opencontainers.image.title="rmsgateway-next" \
      org.opencontainers.image.description="Winlink RMS packet gateway — Direwolf KISS to CMS B2F proxy" \
      org.opencontainers.image.licenses="MIT"

RUN sed -i \
    -e 's|http://deb.debian.org|http://apt-cacher.microk8s.internal/deb.debian.org|g' \
    -e 's|http://security.debian.org|http://apt-cacher.microk8s.internal/security.debian.org|g' \
    /etc/apt/sources.list.d/debian.sources /etc/apt/sources.list 2>/dev/null || true

COPY certs/root_ca.crt /usr/local/share/ca-certificates/root_ca.crt
RUN apt-get update && \
    apt-get upgrade -y && \
    apt-get install -y --no-install-recommends ca-certificates && \
    update-ca-certificates && \
    rm -rf /var/lib/apt/lists/*

# Non-root user for runtime (UID 10001)
RUN groupadd -g 10001 rmsgateway && \
    useradd --system --uid 10001 --gid 10001 --no-create-home --shell /sbin/nologin rmsgateway

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt

# Copy installed packages from build stage and application source
COPY --from=builder /install /usr/local
COPY --chown=rmsgateway:rmsgateway src/ /app/src/

# No .env file baked in — all config comes from Kubernetes ConfigMap/Secret or --env-file at runtime
EXPOSE 8080

USER rmsgateway

# Health check — verifies the web dashboard /healthz endpoint is responding
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/healthz')" || exit 1

ENTRYPOINT ["python", "-m", "rmsgateway.main"]
