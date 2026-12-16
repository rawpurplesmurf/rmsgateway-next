#!/usr/bin/env bash
# Launch tncd (AGWPE-to-KISS userspace AX.25 v2.2 bridge) with full frame + hex tracing.
#
# Usage:
#   ./pat-testing/run-tncd.sh              # default verbosity (-vvv -tt)
#   ./pat-testing/run-tncd.sh -vv          # custom extra tncd flags

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TNCD_BIN="${SCRIPT_DIR}/bin/tncd"
TNCD_CFG="${SCRIPT_DIR}/tncd.ini"
CAPTURES_DIR="${SCRIPT_DIR}/captures"

if [[ ! -x "${TNCD_BIN}" ]]; then
    printf '[run-tncd] ERROR: %s not found. Run ./pat-testing/setup.sh first.\n' "${TNCD_BIN}" >&2
    exit 1
fi

if [[ ! -f "${TNCD_CFG}" ]]; then
    printf '[run-tncd] ERROR: %s not found. Copy pat-testing/tncd.ini.example or run ./pat-testing/setup.sh.\n' "${TNCD_CFG}" >&2
    exit 1
fi

mkdir -p "${CAPTURES_DIR}"
TS="$(date +%Y%m%d-%H%M%S)"
LOG_FILE="${CAPTURES_DIR}/tncd-${TS}.log"
LATEST_LINK="${CAPTURES_DIR}/tncd-latest.log"
ln -sfn "${LOG_FILE}" "${LATEST_LINK}"

printf '[run-tncd] Validating %s...\n' "${TNCD_CFG}"
"${TNCD_BIN}" check -c "${TNCD_CFG}"

EXTRA_ARGS=(-vvv -tt --log-level debug)
if [[ $# -gt 0 ]]; then
    EXTRA_ARGS=("$@")
fi

printf '[run-tncd] Starting tncd (%s) — logging to %s\n' "${EXTRA_ARGS[*]}" "${LOG_FILE}"
printf '[run-tncd] Press Ctrl+C to stop.\n'

# Stream to both stdout and timestamped log file for side-by-side RF debugging.
exec > >(tee -a "${LOG_FILE}") 2>&1
exec "${TNCD_BIN}" -c "${TNCD_CFG}" "${EXTRA_ARGS[@]}"
