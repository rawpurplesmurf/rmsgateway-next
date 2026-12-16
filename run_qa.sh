#!/bin/bash
set -euo pipefail

# Ensure we are in the project root
cd "$(dirname "$0")"

# Resolve Python virtual environment if present
if [[ -x ".venv/bin/python" ]]; then
    VENV_BIN=".venv/bin"
elif [[ -x "venv/bin/python" ]]; then
    VENV_BIN="venv/bin"
elif [[ -x "../grid-buster/.venv/bin/python" ]]; then
    VENV_BIN="../grid-buster/.venv/bin"
else
    VENV_BIN=""
fi

run_tool() {
    local tool="$1"
    shift
    if [[ -n "$VENV_BIN" && -x "$VENV_BIN/$tool" ]]; then
        "$VENV_BIN/$tool" "$@"
    else
        "$tool" "$@"
    fi
}

echo "========================================================"
echo "  Running RMS Gateway Next Unified QA Verification Suite"
echo "========================================================"

echo ""
echo "[1/5] Running Ruff Linter & Format Check..."
run_tool ruff check src/ tests/
echo "Ruff check passed!"

echo ""
echo "[2/5] Running Mypy Static Type Analysis..."
PYTHONPATH=src run_tool mypy src/
echo "Mypy check passed!"

echo ""
echo "[3/5] Running YAML Lint Check..."
if command -v yamllint >/dev/null 2>&1 || [[ -n "$VENV_BIN" && -x "$VENV_BIN/yamllint" ]]; then
    run_tool yamllint -f parsable .
    echo "YAML lint check passed!"
else
    echo "yamllint not installed locally; skipping."
fi

echo ""
echo "[4/5] Running Pytest Unit Tests & Coverage Gate (>=80%)..."
PYTHONPATH=src run_tool pytest --cov=rmsgateway --cov-report=term-missing --cov-fail-under=80 tests/
echo "Unit tests and coverage gate passed!"

echo ""
echo "[5/5] Running Bandit Security Static Analysis (SAST)..."
run_tool bandit -r src/ -ll -q
echo "Bandit SAST check passed!"

echo ""
echo "========================================================"
echo "  ALL QA CHECKS PASSED SUCCESSFULLY!"
echo "========================================================"
exit 0
