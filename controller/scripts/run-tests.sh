#!/usr/bin/env bash
# Run Vapula's controller pytest suite, installing controller dependencies into an
# executable venv under /tmp when the current python lacks them (e.g. inside the
# compute pool's run-python container where /home/worker is mounted noexec, which
# prevents C-extension wheels like Pillow from loading out of ~/.local).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONTROLLER_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$CONTROLLER_DIR"

# Normalize any repo-root-relative test paths (e.g. controller/tests/foo.py)
# before invoking pytest from controller/. Default to `tests` when no test path
# is passed, and default to `-n 2` when -n / --numprocesses is not specified so
# multi-threaded server tests stay under the pool container's 256-PID limit.
HAS_WORKERS=0
HAS_PATH=0
ARGS=()
for arg in "$@"; do
    case "$arg" in
        -n|-n*|--numprocesses|--numprocesses=*)
            HAS_WORKERS=1
            ARGS+=("$arg")
            ;;
        controller/tests|controller/tests/*)
            HAS_PATH=1
            ARGS+=("${arg#controller/}")
            ;;
        tests|tests/*|*.py|*.py::*)
            HAS_PATH=1
            ARGS+=("$arg")
            ;;
        *)
            ARGS+=("$arg")
            ;;
    esac
done
EXTRA_ARGS=()
if [ "$HAS_PATH" -eq 0 ]; then
    EXTRA_ARGS+=(tests)
fi
if [ "$HAS_WORKERS" -eq 0 ]; then
    EXTRA_ARGS+=(-n 2)
fi

if ! command -v docker >/dev/null 2>&1; then
    echo "note: docker is not installed in this environment; docker-backed e2e tests (3) will be skipped" >&2
fi

if python3 -c "import httpx, yaml, pytest; from PIL import Image" >/dev/null 2>&1; then
    exec python3 -m pytest "${EXTRA_ARGS[@]}" "${ARGS[@]}"
fi

VENV="${VAPULA_TEST_VENV:-/tmp/vapula-test-venv}"
REQ_STAMP="$VENV/.requirements.sha256"
WANT_HASH="$(cat vapula-requirements.txt ci-requirements.txt | sha256sum | awk '{print $1}')"
HAVE_HASH="$(cat "$REQ_STAMP" 2>/dev/null || true)"

if [ ! -x "$VENV/bin/python" ] || [ "$HAVE_HASH" != "$WANT_HASH" ]; then
    rm -rf "$VENV"
    if command -v uv >/dev/null 2>&1; then
        uv venv "$VENV" >/dev/null
        uv pip install --python "$VENV/bin/python" -q \
            -r vapula-requirements.txt -r ci-requirements.txt
    else
        python3 -m venv "$VENV"
        "$VENV/bin/pip" install -q -r vapula-requirements.txt -r ci-requirements.txt
    fi
    printf '%s\n' "$WANT_HASH" > "$REQ_STAMP"
fi

exec "$VENV/bin/python" -m pytest "${EXTRA_ARGS[@]}" "${ARGS[@]}"
