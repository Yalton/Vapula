#!/usr/bin/env bash
# Run Vapula's controller pytest suite, installing controller dependencies into an
# executable venv under /tmp when the current python lacks them (e.g. inside the
# compute pool's run-python container where /home/worker is mounted noexec, which
# prevents C-extension wheels like Pillow from loading out of ~/.local).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONTROLLER_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$CONTROLLER_DIR"

# Default to `tests` when no test path is passed, and default to `-n 2` when the
# caller did not pass -n / --numprocesses so the controller's multi-threaded
# server tests stay under the compute pool's 256-PID container limit.
HAS_WORKERS=0
HAS_PATH=0
for arg in "$@"; do
    case "$arg" in
        -n|-n*|--numprocesses|--numprocesses=*) HAS_WORKERS=1 ;;
        tests|tests/*|*.py|*.py::*) HAS_PATH=1 ;;
    esac
done
EXTRA_ARGS=()
if [ "$HAS_PATH" -eq 0 ]; then
    EXTRA_ARGS+=(tests)
fi
if [ "$HAS_WORKERS" -eq 0 ]; then
    EXTRA_ARGS+=(-n 2)
fi

if python3 -c "import httpx, yaml, pytest; from PIL import Image" >/dev/null 2>&1; then
    exec python3 -m pytest "${EXTRA_ARGS[@]}" "$@"
fi

VENV="${VAPULA_TEST_VENV:-/tmp/vapula-test-venv}"
if [ ! -x "$VENV/bin/python" ]; then
    if command -v uv >/dev/null 2>&1; then
        uv venv "$VENV" >/dev/null
        uv pip install --python "$VENV/bin/python" -q \
            -r vapula-requirements.txt -r ci-requirements.txt
    else
        python3 -m venv "$VENV"
        "$VENV/bin/pip" install -q -r vapula-requirements.txt -r ci-requirements.txt
    fi
fi

exec "$VENV/bin/python" -m pytest "${EXTRA_ARGS[@]}" "$@"
