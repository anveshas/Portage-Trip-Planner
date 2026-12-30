#!/bin/sh
# Builds the single-container image (./Dockerfile) and checks it with SQLite and
# with PostgreSQL: it starts, runs as a non-root user, saves a trip through the
# web server and finishes one assistant run through the worker (demo mode, no AWS).
# Everything it starts is removed at the end; the database lives in memory.
set -eu
cd "$(dirname "$0")/.."

image=portage-verify-image
net="portage-verify-$$"
pg="$net-pg"
app="$net-app"

cleanup() {
    docker rm -f "$app" "$pg" >/dev/null 2>&1 || true
    docker network rm "$net" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

docker build -q -t "$image" . >/dev/null
docker network create "$net" >/dev/null

check() {
    label=$1
    shift
    docker run -d --name "$app" --network "$net" \
        -e DJANGO_SECRET_KEY=image-check-only-0000000000000000000000000000000000 \
        -e DJANGO_ALLOWED_HOSTS='*' -e AGENT_PROVIDER=demo -e AGENT_DEMO_DELAY=0 "$@" "$image" >/dev/null
    if ! docker exec -i "$app" python - <<'PY'
import http.cookiejar, json, os, time, urllib.request
from datetime import date, timedelta

base = "http://127.0.0.1:8000"
jar = http.cookiejar.CookieJar()
web = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

def call(path, body=None, headers={}):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(base + path, data, {"Content-Type": "application/json", **headers})
    with web.open(request, timeout=10) as response:
        return json.load(response)

for _ in range(60):
    try:
        if call("/health/ready")["status"] == "ok":
            break
    except OSError:
        time.sleep(1)
else:
    raise SystemExit("the app never became ready")

assert os.getuid() != 0, "running as root"
trip = {"origin": "Delhi", "start_date": (date.today() + timedelta(days=30)).isoformat(), "travelers": 2,
        "budget": 80000, "stops": [{"city": "Jaipur", "nights": 2}, {"city": "Mumbai", "nights": 2}]}
saved = call("/api/v1/plan", trip)
assert saved["plan"]["total"] == 50540, saved["plan"]["total"]

token = call("/api/v1/agent/csrf")["csrf_token"]
queued = call("/api/v1/agent/requests", {"requirements": {**trip, "budget": 40000}}, {"X-CSRFToken": token})
for _ in range(60):
    state = call(f"/api/v1/agent/requests/{queued['request_id']}/status")["state"]
    if state in ("completed", "failed"):
        break
    time.sleep(1)
assert state == "completed", state
print(f"uid {os.getuid()}, trip {saved['trip_id']} saved, assistant run {state}")
PY
    then
        echo "FAILED: $label" >&2
        docker logs "$app" 2>&1 | tail -30 >&2
        exit 1
    fi
    echo "ok: $label"
    docker rm -f "$app" >/dev/null
}

check "SQLite" -e DJANGO_ALLOW_SQLITE=1

docker run -d --name "$pg" --network "$net" --tmpfs /var/lib/postgresql/data \
    -e POSTGRES_USER=portage -e POSTGRES_PASSWORD=portage -e POSTGRES_DB=portage pgvector/pgvector:pg16 >/dev/null
# -h makes this wait for the real server, not the temporary one that initialises the data.
tries=0
until docker exec "$pg" pg_isready -h 127.0.0.1 -U portage >/dev/null 2>&1; do
    tries=$((tries + 1))
    [ "$tries" -lt 60 ] || { echo "PostgreSQL never became ready" >&2; exit 1; }
    sleep 1
done
check "PostgreSQL with pgvector" -e "DATABASE_URL=postgres://portage:portage@$pg:5432/portage"
