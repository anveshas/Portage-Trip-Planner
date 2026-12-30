import json
import urllib.error
import urllib.parse
import urllib.request

from django.conf import settings


def _post(path, payload, rejected):
    request = urllib.request.Request(
        settings.GATE_URL.rstrip("/") + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        detail = json.loads(exc.read().decode() or "{}")
        raise RuntimeError(detail.get("error") or rejected) from exc


def plan_trip(payload):
    return _post("/v1/plan", payload, "the planner rejected the trip")


def call_tool(name, arguments):
    """Run one of the gate's agent tools: plan_trip, search_city or check_budget."""
    return _post(f"/v1/tools/{name}", arguments, f"the planner rejected {name}")


def healthy():
    with urllib.request.urlopen(settings.GATE_URL.rstrip("/") + "/health", timeout=2) as response:
        if response.status != 200:
            return False
        body = json.load(response)
        return body.get("status") == "ok" and body.get("self_check") == "passed"


def search_cities(query, limit=10):
    url = settings.GATE_URL.rstrip("/") + "/v1/cities?" + urllib.parse.urlencode({"q": query, "limit": limit})
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        detail = json.loads(exc.read().decode() or "{}")
        raise RuntimeError(detail.get("error") or "the planner rejected the search") from exc


def resolve_city(name):
    """The planner's record for a typed city name, or None if it has no single answer."""
    url = settings.GATE_URL.rstrip("/") + "/v1/cities/resolve?" + urllib.parse.urlencode({"name": name})
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return json.load(response)["place"]
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404):
            return None
        raise
