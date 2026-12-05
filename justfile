# Install the Python app and browser automation dependencies.
setup:
    cd python && uv sync --extra browser

# Start the report API and price scheduler; control is opt-in.
run:
    #!/usr/bin/env bash
    set -euo pipefail
    cd python
    chromium=${CHROMIUM:-chromium}
    profile=${SOLAX_BROWSER_PROFILE:-"$PWD/state/chromium"}
    cdp_port=${SOLAX_CDP_PORT:-9222}
    port=${PORT:-8001}
    export SOLAX_CONTROL_ENABLED="${SOLAX_CONTROL_ENABLED:-0}"
    case "$SOLAX_CONTROL_ENABLED" in
      0) ;;
      1) : "${SOLAX_SERIAL:?Set SOLAX_SERIAL explicitly to enable inverter control}" ;;
      *) echo "SOLAX_CONTROL_ENABLED must be 0 or 1" >&2; exit 1 ;;
    esac
    export UV_CACHE_DIR="${UV_CACHE_DIR:-$PWD/state/uv-cache}"
    command -v uv >/dev/null || { echo "uv is required; run just setup" >&2; exit 1; }
    if [ "$SOLAX_CONTROL_ENABLED" = 1 ]; then
      command -v "$chromium" >/dev/null || { echo "Chromium not found: $chromium" >&2; exit 1; }
    fi
    mkdir -p state
    browser_pid=
    api_pid=
    scheduler_pid=
    cleanup() {
      for pid in "$scheduler_pid" "$api_pid" "$browser_pid"; do
        [ -z "$pid" ] || kill "$pid" 2>/dev/null || true
      done
      wait 2>/dev/null || true
    }
    trap cleanup EXIT INT TERM
    if [ "$SOLAX_CONTROL_ENABLED" = 1 ]; then
      mkdir -p "$profile"
      chmod 700 "$profile"
      "$chromium" --no-first-run --no-default-browser-check \
        --remote-debugging-address=127.0.0.1 --remote-debugging-port="$cdp_port" \
        --user-data-dir="$profile" https://solaxcloud.com/user-center/ &
      browser_pid=$!
    fi
    uv run --extra browser uvicorn solax_optimizer.api:app --host 127.0.0.1 --port "$port" &
    api_pid=$!
    SOLAX_CDP_URL="${SOLAX_CDP_URL:-http://127.0.0.1:$cdp_port}" \
      uv run --extra browser python -m solax_optimizer.scheduler &
    scheduler_pid=$!
    echo "Report: http://127.0.0.1:$port/"
    if [ -n "$browser_pid" ]; then
      echo "SolaX login: Chromium; CDP: http://127.0.0.1:$cdp_port"
      wait -n "$browser_pid" "$api_pid" "$scheduler_pid"
    else
      echo "Report only: inverter control disabled; Chromium is not started"
      wait -n "$api_pid" "$scheduler_pid"
    fi
