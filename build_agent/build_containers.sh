#!/bin/bash
set -euo pipefail

# Parse options
BRANCH="${BRANCH:-}"
TAG="${TAG:-}"
TEST_MODE="${TEST_MODE:-false}"
PUSH="${PUSH_IMAGE:-}"
NO_CACHE="${NO_CACHE:-false}"
TARGETS=()

while [[ $# -gt 0 ]]; do
    case "$1" in
        -test|--test)
            TEST_MODE="true"
            PUSH="false"
            shift
            ;;
        -push|--push)
            PUSH="true"
            TEST_MODE="false"
            shift
            ;;
        -branch|--branch)
            BRANCH="$2"
            shift 2
            ;;
        -tag|--tag)
            TAG="$2"
            shift 2
            ;;
        --no-cache)
            NO_CACHE="true"
            shift
            ;;
        -target|--target)
            TARGETS+=("$2")
            shift 2
            ;;
        -*)
            echo "Unknown argument: $1"
            exit 1
            ;;
        *)
            TARGETS+=("$1")
            shift
            ;;
    esac
done

# Ensure we are in the project root
cd "$(dirname "$0")/.."

# Detect git branch if not set
if [[ -z "${BRANCH:-}" ]]; then
    BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo "main")"
fi

# Sanitize branch for container tag (replace / with -, strip invalid chars)
SANITIZED_BRANCH="$(echo "$BRANCH" | tr '/' '-' | tr -cd 'a-zA-Z0-9_.-')"

# Determine default tag and push behavior
if [[ "$BRANCH" == "main" || "$BRANCH" == "master" ]]; then
    TAG="${TAG:-latest}"
    if [[ "$TEST_MODE" == "true" ]]; then
        PUSH="${PUSH:-false}"
    else
        PUSH="${PUSH:-true}"
    fi
else
    TAG="${TAG:-$SANITIZED_BRANCH}"
    if [[ "$PUSH" != "true" ]]; then
        PUSH="false"
        TEST_MODE="true"
    fi
fi

# Configuration
REGISTRY="${REGISTRY:-nexus.microk8s.internal:7235}"
REGISTRY_USER="${REGISTRY_USER:-admin}"
REGISTRY_NAMESPACE="${REGISTRY_NAMESPACE:-dk-docker}"
REGISTRY_PASSWORD="${REGISTRY_PASSWORD:-}"
# Leave REGISTRY_TLS_VERIFY unset to enforce Podman's default TLS verification
# while honoring host/builder /etc/containers/registries.conf.d/ policy for
# pre-authorized internal HTTP registry connectors (e.g. nexus.microk8s.internal:7235).
# Set REGISTRY_TLS_VERIFY=true (and optionally REGISTRY_CERT_DIR) to force strict TLS.
REGISTRY_TLS_VERIFY="${REGISTRY_TLS_VERIFY:-}"
REGISTRY_CERT_DIR="${REGISTRY_CERT_DIR:-}"

IMAGE="rmsgateway-next"
DOCKERFILE="Dockerfile"

BUILD_ARGS=()
if [[ "$NO_CACHE" == "true" ]]; then
    BUILD_ARGS+=("--no-cache")
fi

PODMAN_TLS_ARGS=()
if [[ -n "$REGISTRY_TLS_VERIFY" ]]; then
    case "$REGISTRY_TLS_VERIFY" in
        true|false)
            PODMAN_TLS_ARGS+=("--tls-verify=$REGISTRY_TLS_VERIFY")
            ;;
        *)
            echo "[ERROR] REGISTRY_TLS_VERIFY must be 'true' or 'false' (got '$REGISTRY_TLS_VERIFY')."
            exit 1
            ;;
    esac
fi
if [[ -n "$REGISTRY_CERT_DIR" ]]; then
    PODMAN_TLS_ARGS+=("--cert-dir" "$REGISTRY_CERT_DIR")
fi

echo "========== Building RMS Gateway Next Container =========="
echo "Registry:  $REGISTRY"
echo "Image:     $IMAGE"
echo "Branch:    $BRANCH"
echo "Tag:       $TAG"
echo "Push:      $PUSH"
echo "Test Mode: $TEST_MODE"
echo ""

if [[ "$PUSH" == "true" ]]; then
    echo "[1/4] Verifying container registry authentication"
    if [[ -n "$REGISTRY_PASSWORD" ]]; then
        if ! echo "$REGISTRY_PASSWORD" | podman login \
            --username "$REGISTRY_USER" \
            --password-stdin \
            ${PODMAN_TLS_ARGS[@]+"${PODMAN_TLS_ARGS[@]}"} \
            "$REGISTRY"; then
            echo "[ERROR] Podman login failed."
            exit 1
        fi
    elif ! podman login --get-login "$REGISTRY" >/dev/null 2>&1; then
        echo "[ERROR] REGISTRY_PASSWORD is not set and no active podman session found for $REGISTRY."
        exit 1
    fi

    echo "[2/4] Building the container image from $DOCKERFILE"
    if ! podman build ${BUILD_ARGS[@]+"${BUILD_ARGS[@]}"} -f "$DOCKERFILE" -t "$IMAGE:$TAG" .; then
        echo "[ERROR] Podman build failed for $IMAGE."
        exit 1
    fi

    echo "[3/4] Tagging the image for the remote registry"
    if ! podman tag "$IMAGE:$TAG" "$REGISTRY/$REGISTRY_NAMESPACE/$IMAGE:$TAG"; then
        echo "[ERROR] Podman tag failed for $IMAGE."
        exit 1
    fi

    echo "[4/4] Pushing the image to the remote registry"
    if ! podman push ${PODMAN_TLS_ARGS[@]+"${PODMAN_TLS_ARGS[@]}"} "$REGISTRY/$REGISTRY_NAMESPACE/$IMAGE:$TAG"; then
        echo "[ERROR] Podman push failed for $IMAGE."
        exit 1
    fi

    echo ""
    echo "========== BUILD AND PUSH SUCCESS =========="
    echo "Image: $REGISTRY/$REGISTRY_NAMESPACE/$IMAGE:$TAG"
else
    echo "========== [TEST MODE] Building container without registry push =========="
    echo "[1/2] Building the container image from $DOCKERFILE"
    if ! podman build ${BUILD_ARGS[@]+"${BUILD_ARGS[@]}"} -f "$DOCKERFILE" -t "$IMAGE:$TAG" .; then
        echo "[ERROR] Podman build test failed for $IMAGE."
        exit 1
    fi

    echo "[2/2] Cleaning up test image from local storage"
    podman rmi "$IMAGE:$TAG" || true

    echo ""
    echo "========== [TEST MODE] BUILD TEST SUCCESS & CLEANUP COMPLETED =========="
fi
