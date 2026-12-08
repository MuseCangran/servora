#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ -f ../.dev/servora/activate.sh ]]; then
  source ../.dev/servora/activate.sh
elif [[ -f .venv/bin/activate ]]; then
  source .venv/bin/activate
fi
export NO_PROXY="${NO_PROXY:+$NO_PROXY,}127.0.0.1,localhost,::1"
export no_proxy="$NO_PROXY"
case "${1:-help}" in
  api)
    export SERVORA_ENABLED=1 SERVORA_PROFILE="${SERVORA_PROFILE:-demo}"
    exec python -m uvicorn api.main:app --host 127.0.0.1 --port "${SERVORA_PORT:-18081}" --workers 1 ;;
  frontend)
    export VITE_PYTHON_API_URL=http://127.0.0.1:18081 VITE_SERVORA_DEMO=1 CHOKIDAR_USEPOLLING=true CHOKIDAR_INTERVAL=750
    exec npm --prefix frontend run dev -- --host 127.0.0.1 --port 15174 --strictPort ;;
  test)
    unset SERVORA_ENABLED SERVORA_ALLOW_MODEL
    export SERVORA_PROVIDER=scripted ANTHROPIC_API_KEY=offline-test ANTHROPIC_BASE_URL=http://127.0.0.1:9
    python -m pytest tests -q
    npm --prefix frontend test
    npm --prefix frontend run build ;;
  demo) exec python -m scripts.servora_demo "${@:2}" ;;
  *) printf '%s\n' 'Usage: bash scripts/servora.sh {api|frontend|test|demo}' ;;
esac
