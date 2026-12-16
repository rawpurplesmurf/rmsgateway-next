#!/usr/bin/env bash
# Bootstrap the PAT + tncd + Mobilinkd RF debug harness from official upstream Go sources.
#
# Clones (into git-ignored pat-testing/src/):
#   - https://github.com/la5nta/pat.git
#   - https://github.com/la5nta/wl2k-go.git (checked out to the version pinned in pat/go.mod)
#   - https://github.com/ben-kuhn/tncd.git
#
# Builds (into git-ignored pat-testing/bin/):
#   - pat-testing/bin/pat
#   - pat-testing/bin/tncd
#
# Usage:
#   ./pat-testing/setup.sh           # initial install / rebuild
#   ./pat-testing/setup.sh --update  # pull latest upstream commits before rebuilding

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="${SCRIPT_DIR}/src"
BIN_DIR="${SCRIPT_DIR}/bin"
MAILBOX_DIR="${SCRIPT_DIR}/mailbox"
CAPTURES_DIR="${SCRIPT_DIR}/captures"

PAT_REPO="https://github.com/la5nta/pat.git"
WL2K_REPO="https://github.com/la5nta/wl2k-go.git"
TNCD_REPO="https://github.com/ben-kuhn/tncd.git"

UPDATE=false
if [[ "${1:-}" == "--update" ]]; then
    UPDATE=true
fi

log() {
    printf '[pat-testing/setup] %s\n' "$*"
}

warn() {
    printf '[pat-testing/setup] WARNING: %s\n' "$*" >&2
}

require_cmd() {
    if ! command -v "$1" >/dev/null 2>&1; then
        printf '[pat-testing/setup] ERROR: required command not found: %s\n' "$1" >&2
        exit 1
    fi
}

clone_or_update() {
    local url="$1"
    local dest="$2"
    local name="$3"

    if [[ -d "${dest}/.git" ]]; then
        if [[ "${UPDATE}" == "true" ]]; then
            log "Updating ${name} in ${dest}..."
            git -C "${dest}" fetch --tags --prune origin
            git -C "${dest}" pull --ff-only || warn "Could not fast-forward ${name} (detached HEAD or local edits)."
        else
            log "${name} already cloned at ${dest} (pass --update to refresh)."
        fi
    else
        log "Cloning ${name} from ${url}..."
        git clone "${url}" "${dest}"
    fi
}

checkout_pinned_wl2k() {
    local pat_dir="${SRC_DIR}/pat"
    local pat_gomod="${pat_dir}/go.mod"
    local wl2k_dir="${SRC_DIR}/wl2k-go"

    if [[ ! -f "${pat_gomod}" ]]; then
        warn "pat/go.mod not found; leaving wl2k-go on default branch."
        return
    fi

    # Prefer the Go toolchain module parser; fall back to grep/awk if offline or uninitialized.
    local mod_ver=""
    mod_ver="$(cd "${pat_dir}" && go list -m -f '{{.Version}}' github.com/la5nta/wl2k-go 2>/dev/null || true)"
    if [[ -z "${mod_ver}" ]]; then
        local mod_line
        mod_line="$(grep -E '^[[:space:]]*github\.com/la5nta/wl2k-go[[:space:]]+' "${pat_gomod}" | head -n 1 || true)"
        if [[ -n "${mod_line}" ]]; then
            mod_ver="$(awk '{print $2}' <<< "${mod_line}")"
        fi
    fi

    if [[ -z "${mod_ver}" ]]; then
        warn "Could not resolve github.com/la5nta/wl2k-go version from pat/go.mod; leaving wl2k-go on current HEAD."
        return
    fi

    # Strip optional +incompatible suffix and extract commit hash from Go pseudo-versions
    # (e.g. v0.0.0-20260101120000-abcdef123456 or v1.0.2-0.20260101120000-abcdef123456).
    local clean_ver="${mod_ver%%+*}"
    local target_ref="${clean_ver}"
    if [[ "${clean_ver}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+-.*([0-9]{14})-([0-9a-f]{12,40})$ ]]; then
        target_ref="${BASH_REMATCH[2]}"
    fi

    log "Checking out wl2k-go pinned ref '${target_ref}' (from pat/go.mod: ${mod_ver})..."
    if git -C "${wl2k_dir}" rev-parse --verify "${target_ref}^{commit}" >/dev/null 2>&1; then
        git -C "${wl2k_dir}" checkout --quiet "${target_ref}"
    else
        warn "Ref '${target_ref}' not found locally in wl2k-go; fetching tags/commits and retrying..."
        git -C "${wl2k_dir}" fetch --tags origin >/dev/null 2>&1 || true
        if git -C "${wl2k_dir}" rev-parse --verify "${target_ref}^{commit}" >/dev/null 2>&1; then
            git -C "${wl2k_dir}" checkout --quiet "${target_ref}"
        else
            warn "Ref '${target_ref}' still not found in wl2k-go after fetch; staying on current HEAD."
        fi
    fi
}

main() {
    require_cmd git
    require_cmd go

    log "Go toolchain: $(go version)"
    mkdir -p "${SRC_DIR}" "${BIN_DIR}" "${MAILBOX_DIR}" "${CAPTURES_DIR}"

    clone_or_update "${PAT_REPO}" "${SRC_DIR}/pat" "la5nta/pat"
    clone_or_update "${WL2K_REPO}" "${SRC_DIR}/wl2k-go" "la5nta/wl2k-go"
    checkout_pinned_wl2k
    clone_or_update "${TNCD_REPO}" "${SRC_DIR}/tncd" "ben-kuhn/tncd"

    log "Building pat -> ${BIN_DIR}/pat..."
    if ! (cd "${SRC_DIR}/pat" && go build -trimpath -o "${BIN_DIR}/pat" .); then
        printf '[pat-testing/setup] ERROR: failed to build pat from %s/pat\n' "${SRC_DIR}" >&2
        exit 1
    fi

    log "Building tncd -> ${BIN_DIR}/tncd..."
    if ! (
        cd "${SRC_DIR}/tncd"
        if [[ -d "./cmd/tncd" ]]; then
            go build -trimpath -o "${BIN_DIR}/tncd" ./cmd/tncd
        else
            go build -trimpath -o "${BIN_DIR}/tncd" .
        fi
    ); then
        printf '[pat-testing/setup] ERROR: failed to build tncd from %s/tncd\n' "${SRC_DIR}" >&2
        exit 1
    fi

    if [[ -f "${SCRIPT_DIR}/config.json.example" && ! -f "${SCRIPT_DIR}/config.json" ]]; then
        cp "${SCRIPT_DIR}/config.json.example" "${SCRIPT_DIR}/config.json"
        chmod 600 "${SCRIPT_DIR}/config.json"
        log "Created pat-testing/config.json (chmod 600) — set secure_login_password before running RF tests."
    fi

    if [[ -f "${SCRIPT_DIR}/tncd.ini.example" && ! -f "${SCRIPT_DIR}/tncd.ini" ]]; then
        cp "${SCRIPT_DIR}/tncd.ini.example" "${SCRIPT_DIR}/tncd.ini"
        log "Created pat-testing/tncd.ini from template."
    fi

    log "Checking local Mobilinkd RFCOMM device..."
    if [[ -e /dev/rfcomm0 ]]; then
        ls -la /dev/rfcomm0
        if [[ ! -r /dev/rfcomm0 || ! -w /dev/rfcomm0 ]]; then
            warn "/dev/rfcomm0 is not readable/writable by user '$(id -un)'."
            warn "Add yourself to the dialout group (sudo usermod -aG dialout $(id -un)) and re-login, or adjust device permissions."
        else
            log "/dev/rfcomm0 is readable and writable."
        fi
    else
        warn "/dev/rfcomm0 not found. Pair/bind your Mobilinkd TNC or configure type = bluetooth in pat-testing/tncd.ini."
    fi

    log "Installed binaries:"
    XDG_CONFIG_HOME="${SCRIPT_DIR}/.xdg/config" \
        XDG_DATA_HOME="${SCRIPT_DIR}/.xdg/data" \
        XDG_STATE_HOME="${SCRIPT_DIR}/.xdg/state" \
        "${BIN_DIR}/pat" version || true
    log "tncd binary: ${BIN_DIR}/tncd"
    log "Bootstrap complete!"
}

main "$@"
