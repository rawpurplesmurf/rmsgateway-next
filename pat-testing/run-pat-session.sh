#!/usr/bin/env bash
# Isolated PAT RF test runner with synchronized client + gateway capture.
#
# All state is confined to pat-testing/ (never modifies ~/.config/pat or ~/.local/share/pat).
#
# Usage:
#   ./pat-testing/run-pat-session.sh connect [alias_or_uri]   # default: k7ngs-rf (ax25+agwpe:///K7NGS-5)
#   ./pat-testing/run-pat-session.sh send <to> <subject> <body> [alias]
#   ./pat-testing/run-pat-session.sh telnet                   # control baseline to cms.winlink.org
#   ./pat-testing/run-pat-session.sh http                     # start Pat Web UI on 127.0.0.1:8085
#   ./pat-testing/run-pat-session.sh cmd <pat args...>        # run arbitrary isolated pat subcommand
#
# Environment overrides:
#   GATEWAY_URL        (default: https://rms.microk8s.internal)
#   GATEWAY_NAMESPACE  (default: hamradio)
#   GATEWAY_DEPLOY     (default: deployment/rmsgateway-next)
#   CAPTURE_GATEWAY    (default: true; set to false to skip kubectl/curl gateway capture)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PAT_BIN="${SCRIPT_DIR}/bin/pat"
PAT_CFG="${SCRIPT_DIR}/config.json"
MAILBOX_DIR="${SCRIPT_DIR}/mailbox"
CAPTURES_DIR="${SCRIPT_DIR}/captures"
ROOT_CA="${REPO_ROOT}/certs/root_ca.crt"

GATEWAY_URL="${GATEWAY_URL:-https://rms.microk8s.internal}"
GATEWAY_NAMESPACE="${GATEWAY_NAMESPACE:-hamradio}"
GATEWAY_DEPLOY="${GATEWAY_DEPLOY:-deployment/rmsgateway-next}"
CAPTURE_GATEWAY="${CAPTURE_GATEWAY:-true}"

# Isolate XDG directories so Pat never touches the user's home directory
export XDG_CONFIG_HOME="${SCRIPT_DIR}/.xdg/config"
export XDG_DATA_HOME="${SCRIPT_DIR}/.xdg/data"
export XDG_STATE_HOME="${SCRIPT_DIR}/.xdg/state"
export AGWPE_DEBUG="${AGWPE_DEBUG:-1}"

usage() {
    cat <<'EOF'
Usage: ./pat-testing/run-pat-session.sh <mode> [args...]

Modes:
  connect [target]                     Connect via Pat (default target: k7ngs-rf -> ax25+agwpe:///K7NGS-5)
  send <to> <subject> <body> [target]  Compose a test message in pat-testing/mailbox and connect over RF
  telnet                               Connect to Winlink CMS via telnet (B2F baseline comparison)
  http                                 Launch Pat Web UI on http://127.0.0.1:8085
  cmd <pat args...>                    Run any Pat CLI command inside the isolated pat-testing environment

Environment:
  AGWPE_DEBUG=1                        Enable AGWPE frame tracing in Pat (enabled by default)
  CAPTURE_GATEWAY=true|false           Capture kubectl gateway logs and /frames + /sessions snapshots
  GATEWAY_URL=https://rms.microk8s.internal
EOF
}

require_harness() {
    if [[ ! -x "${PAT_BIN}" ]]; then
        printf '[run-pat] ERROR: %s not found. Run ./pat-testing/setup.sh first.\n' "${PAT_BIN}" >&2
        exit 1
    fi
    if [[ ! -f "${PAT_CFG}" ]]; then
        printf '[run-pat] ERROR: %s not found. Run ./pat-testing/setup.sh first.\n' "${PAT_CFG}" >&2
        exit 1
    fi
    mkdir -p "${MAILBOX_DIR}" "${CAPTURES_DIR}" "${XDG_CONFIG_HOME}" "${XDG_DATA_HOME}" "${XDG_STATE_HOME}"
}

check_tncd_listening() {
    if ! python3 -c "import socket; s=socket.create_connection(('127.0.0.1', 8000), timeout=1); s.close()" 2>/dev/null; then
        printf '[run-pat] WARNING: AGWPE server not reachable on 127.0.0.1:8000.\n' >&2
        printf '[run-pat] Start ./pat-testing/run-tncd.sh in another terminal before running RF connects.\n' >&2
    fi
}

pat_base_args() {
    local session_dir="$1"
    printf '%s\n' \
        --config "${PAT_CFG}" \
        --mbox "${MAILBOX_DIR}" \
        --log "${session_dir}/pat-internal.log" \
        --event-log "${session_dir}/pat-events.json"
}

fetch_gateway_endpoint() {
    local path="$1"
    local out_file="$2"
    if ! command -v curl >/dev/null 2>&1; then
        return
    fi
    local curl_args=(-fsS --max-time 5)
    if [[ -f "${ROOT_CA}" ]]; then
        curl_args+=(--cacert "${ROOT_CA}")
    fi
    if curl "${curl_args[@]}" "${GATEWAY_URL}${path}" > "${out_file}" 2>/dev/null; then
        printf '[run-pat] Saved %s -> %s\n' "${GATEWAY_URL}${path}" "${out_file}"
    else
        printf '[run-pat] Note: could not fetch %s%s (continuing).\n' "${GATEWAY_URL}" "${path}" >&2
        rm -f "${out_file}"
    fi
}

run_with_capture() {
    local target="$1"
    local ts
    ts="$(date +%Y%m%d-%H%M%S)"
    local start_iso
    start_iso="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    local session_dir="${CAPTURES_DIR}/${ts}"
    mkdir -p "${session_dir}"

    local tncd_latest="${CAPTURES_DIR}/tncd-latest.log"
    local tncd_start_line=0
    if [[ -f "${tncd_latest}" ]]; then
        tncd_start_line="$(wc -l < "${tncd_latest}")"
    fi

    local gw_log_pid=""
    local gw_stream_ok=false
    cleanup() {
        if [[ -n "${gw_log_pid}" ]]; then
            if kill -0 "${gw_log_pid}" 2>/dev/null; then
                kill "${gw_log_pid}" 2>/dev/null || true
            fi
            wait "${gw_log_pid}" 2>/dev/null || true
            gw_log_pid=""
        fi
    }
    trap cleanup EXIT

    if [[ "${CAPTURE_GATEWAY}" == "true" ]] && command -v kubectl >/dev/null 2>&1; then
        printf '[run-pat] Capturing gateway logs (%s/%s since %s) -> %s/gateway.log\n' \
            "${GATEWAY_NAMESPACE}" "${GATEWAY_DEPLOY}" "${start_iso}" "${session_dir}"
        kubectl -n "${GATEWAY_NAMESPACE}" logs -f --since-time="${start_iso}" "${GATEWAY_DEPLOY}" \
            > "${session_dir}/gateway.log" 2>&1 &
        gw_log_pid=$!

        # Allow kubectl to establish the log stream before Pat starts transmitting.
        sleep 1
        if kill -0 "${gw_log_pid}" 2>/dev/null; then
            gw_stream_ok=true
        else
            printf '[run-pat] WARNING: live kubectl log stream exited early; will capture deterministic post-session snapshot.\n' >&2
            wait "${gw_log_pid}" 2>/dev/null || true
            gw_log_pid=""
        fi
    fi

    local -a base_args=()
    mapfile -t base_args < <(pat_base_args "${session_dir}")

    printf '[run-pat] Connecting Pat to "%s" (AGWPE_DEBUG=%s)...\n' "${target}" "${AGWPE_DEBUG}"
    printf '[run-pat] Capture directory: %s\n' "${session_dir}"

    local pat_rc=0
    "${PAT_BIN}" "${base_args[@]}" connect "${target}" 2>&1 | tee "${session_dir}/pat-stdout.log" || pat_rc=$?

    # Allow trailing gateway logs and frame buffers to flush
    sleep 2
    cleanup
    trap - EXIT

    # Deterministic fallback/backfill: if live streaming missed startup or failed to attach,
    # fetch all gateway logs since start_iso directly from Kubernetes.
    if [[ "${CAPTURE_GATEWAY}" == "true" ]] && command -v kubectl >/dev/null 2>&1; then
        if [[ "${gw_stream_ok}" != "true" || ! -s "${session_dir}/gateway.log" ]]; then
            kubectl -n "${GATEWAY_NAMESPACE}" logs --since-time="${start_iso}" "${GATEWAY_DEPLOY}" \
                > "${session_dir}/gateway.log" 2>&1 || true
        fi
    fi

    if [[ -f "${tncd_latest}" ]]; then
        tail -n "+$((tncd_start_line + 1))" "${tncd_latest}" > "${session_dir}/tncd-session.log" || true
        printf '[run-pat] Saved tncd session slice -> %s/tncd-session.log\n' "${session_dir}"
    fi

    if [[ "${CAPTURE_GATEWAY}" == "true" ]]; then
        fetch_gateway_endpoint "/frames?limit=200" "${session_dir}/gateway-frames.json"
        fetch_gateway_endpoint "/sessions" "${session_dir}/gateway-sessions.json"
    fi

    printf '[run-pat] Session complete (pat exit=%d). Artifacts in %s:\n' "${pat_rc}" "${session_dir}"
    ls -lh "${session_dir}"
    return "${pat_rc}"
}

main() {
    if [[ $# -lt 1 ]]; then
        usage
        exit 1
    fi

    local mode="$1"
    shift

    require_harness

    case "${mode}" in
        connect)
            local target="${1:-k7ngs-rf}"
            if [[ "${target}" != "telnet" && "${target}" != telnet://* ]]; then
                check_tncd_listening
            fi
            run_with_capture "${target}"
            ;;
        send)
            if [[ $# -lt 3 ]]; then
                printf 'Usage: %s send <to> <subject> <body> [target]\n' "$0" >&2
                exit 1
            fi
            local to_addr="$1"
            local subject="$2"
            local body="$3"
            local target="${4:-k7ngs-rf}"

            local compose_dir="${CAPTURES_DIR}/compose-$(date +%Y%m%d-%H%M%S)"
            mkdir -p "${compose_dir}"
            local -a base_args=()
            mapfile -t base_args < <(pat_base_args "${compose_dir}")

            printf '[run-pat] Composing test message to "%s" (subject: "%s")...\n' "${to_addr}" "${subject}"
            printf '%s\n' "${body}" | "${PAT_BIN}" "${base_args[@]}" compose --subject "${subject}" "${to_addr}"

            if [[ "${target}" != "telnet" && "${target}" != telnet://* ]]; then
                check_tncd_listening
            fi
            run_with_capture "${target}"
            ;;
        telnet)
            run_with_capture "telnet"
            ;;
        http)
            check_tncd_listening
            local http_dir="${CAPTURES_DIR}/http-$(date +%Y%m%d-%H%M%S)"
            mkdir -p "${http_dir}"
            local -a base_args=()
            mapfile -t base_args < <(pat_base_args "${http_dir}")
            printf '[run-pat] Starting Pat Web UI (AGWPE_DEBUG=%s)...\n' "${AGWPE_DEBUG}"
            exec "${PAT_BIN}" "${base_args[@]}" http
            ;;
        cmd)
            local cmd_dir="${CAPTURES_DIR}/cmd-$(date +%Y%m%d-%H%M%S)"
            mkdir -p "${cmd_dir}"
            local -a base_args=()
            mapfile -t base_args < <(pat_base_args "${cmd_dir}")
            exec "${PAT_BIN}" "${base_args[@]}" "$@"
            ;;
        -h|--help|help)
            usage
            ;;
        *)
            printf '[run-pat] Unknown mode: %s\n\n' "${mode}" >&2
            usage >&2
            exit 1
            ;;
    esac
}

main "$@"
