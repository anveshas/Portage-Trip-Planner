#!/bin/sh
# Container entry point for the combined image (see Dockerfile):
#   1. start the Go planner on GATE_PORT (it reads PORT, so it gets its own);
#   2. wait until its /health self-check passes;
#   3. apply Django migrations;
#   4. optionally create the admin user from DJANGO_SUPERUSER_* variables;
#   5. run gunicorn on PORT, and stop everything if either process exits, so
#      the platform restarts the container instead of serving half an app.
set -eu

cd "${APP_DIR:-/app}"

: "${PORT:=8000}"
: "${GATE_PORT:=8080}"
: "${GATE_URL:=http://127.0.0.1:${GATE_PORT}}"
: "${GATE_WAIT_SECONDS:=30}"
export GATE_URL

log() { echo "portage-start: $*" >&2; }

gate_pid=""
web_pid=""

stop() {
    for pid in $web_pid $gate_pid; do
        kill -TERM "$pid" 2>/dev/null || true
    done
    wait 2>/dev/null || true
}

trap 'log "received stop signal"; stop; exit 0' TERM INT

PORT="$GATE_PORT" portage-gate &
gate_pid=$!

log "waiting up to ${GATE_WAIT_SECONDS}s for the planner at ${GATE_URL}/health"
if ! python - "$GATE_URL" "$GATE_WAIT_SECONDS" <<'PY'
import json
import sys
import time
import urllib.error
import urllib.request

url = sys.argv[1].rstrip("/") + "/health"
limit = float(sys.argv[2])
deadline = time.monotonic() + limit
last = "no answer"
while time.monotonic() < deadline:
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            body = json.load(response)
        if body.get("status") == "ok" and body.get("self_check") == "passed":
            print(f"portage-start: planner healthy, self-check total {body.get('self_check_total')}", file=sys.stderr)
            sys.exit(0)
        last = json.dumps(body)
    except urllib.error.HTTPError as exc:
        last = f"HTTP {exc.code} {exc.read()[:300].decode(errors='replace')}"
    except Exception as exc:
        last = str(exc)
    time.sleep(0.5)
print(f"portage-start: planner not healthy after {limit:g}s: {last}", file=sys.stderr)
sys.exit(1)
PY
then
    stop
    exit 1
fi

log "applying migrations"
if ! python manage.py migrate --noinput; then
    log "migrations failed"
    stop
    exit 1
fi

if [ -n "${DJANGO_SUPERUSER_USERNAME:-}" ] && [ -n "${DJANGO_SUPERUSER_PASSWORD:-}" ]; then
    # Creates the admin user once; on later starts it already exists and this
    # only logs. It never changes an existing user's password.
    python manage.py createsuperuser --noinput --email "${DJANGO_SUPERUSER_EMAIL:-}" \
        || log "admin user not created (it probably exists already)"
fi

gunicorn config.wsgi:application \
    --bind "0.0.0.0:${PORT}" \
    --workers "${WEB_CONCURRENCY:-2}" \
    --timeout "${GUNICORN_TIMEOUT:-60}" \
    --access-logfile - \
    --error-logfile - &
web_pid=$!
log "serving on port ${PORT}"

while kill -0 "$gate_pid" 2>/dev/null && kill -0 "$web_pid" 2>/dev/null; do
    sleep 2
done

if kill -0 "$gate_pid" 2>/dev/null; then
    log "gunicorn exited; stopping the planner"
else
    log "the planner exited; stopping gunicorn"
fi
stop
exit 1
