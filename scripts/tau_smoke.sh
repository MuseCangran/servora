#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ -f ../.dev/servora/activate.sh ]]; then source ../.dev/servora/activate.sh; fi
: "${SERVORA_TAU_PYTHON:?Set SERVORA_TAU_PYTHON to the tau test venv python}"
export SERVORA_TAU_ROOT="${SERVORA_TAU_ROOT:-$PWD/../.dev/servora/tau2-bench}"
export TAU2_DATA_DIR="$SERVORA_TAU_ROOT/data"
export PYTHONPATH="$SERVORA_TAU_ROOT/src:$PWD"
export CUDA_VISIBLE_DEVICES=''
export SERVORA_PROVIDER=scripted
unset SERVORA_ALLOW_MODEL
if [[ "${1:-smoke}" == test ]]; then
  exec "$SERVORA_TAU_PYTHON" -m pytest tests/tau -q
fi
exec "$SERVORA_TAU_PYTHON" -m evaluation.tau_smoke --output "${1:-.runtime/phase02-tau-smoke}"
