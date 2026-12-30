import json
import uuid
from datetime import datetime, timedelta

from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from trips.bedrock import narrate_with_bedrock
from trips.gate import healthy, plan_trip, search_cities
from trips.models import Itinerary, Trip
from trips.narrative import narrate

# The four cities with sample fares and hotels. Any other city or town in India
# is typed by name and resolved by the gate (gate/internal/places).
CITIES = [
    ("DEL", "Delhi"),
    ("JAI", "Jaipur"),
    ("BOM", "Mumbai"),
    ("GOI", "Goa"),
]

# Suggestions the page lists before any search, so the form helps without
# JavaScript too. Each must resolve in the gate (tested in PlannerFlowTests).
SUGGESTED_CITIES = [
    "Delhi", "Mumbai", "Jaipur", "Goa", "Bengaluru, Karnataka", "Chennai, Tamil Nadu", "Kolkata, West Bengal",
    "Hyderabad, Telangana", "Pune, Maharashtra", "Ahmedabad, Gujarat", "Agra, Uttar Pradesh",
    "Varanasi, Uttar Pradesh", "Udaipur, Rajasthan", "Jodhpur, Rajasthan", "Amritsar, Punjab",
    "Chandigarh, Chandigarh", "Shimla, Himachal Pradesh", "Rishikesh, Uttarakhand", "Leh, Ladakh",
    "Srinagar, Jammu and Kashmir", "Kochi, Kerala", "Thiruvananthapuram, Kerala", "Mysuru, Karnataka",
    "Puducherry, Puducherry", "Madurai, Tamil Nadu", "Visakhapatnam, Andhra Pradesh", "Bhubaneswar, Odisha",
    "Guwahati, Assam", "Gangtok, Sikkim", "Darjeeling, West Bengal", "Port Blair, Andaman and Nicobar Islands",
    "Lucknow, Uttar Pradesh", "Bhopal, Madhya Pradesh", "Indore, Madhya Pradesh", "Patna, Bihar",
]

MAX_STOPS = 5
MAX_CITY_TEXT = 80

DEFAULTS = {
    "origin": "Delhi",
    "stop1_city": "Jaipur",
    "stop1_nights": "2",
    "stop2_city": "Mumbai",
    "stop2_nights": "2",
    "start_date": "2026-12-10",
    "travelers": "2",
    "budget": "80000",
}


def _form(data):
    form = dict(DEFAULTS)
    if not data:
        return form
    for key in form:
        if key in data:
            form[key] = data.get(key)
    return form


def _city(text):
    """A city as typed: a code (DEL), a name (Udaipur) or a label (Udaipur, Rajasthan).

    The gate decides what it means; this only bounds the text.
    """
    if not isinstance(text, str):
        raise TypeError("A city must be text.")
    text = " ".join(text.split())
    if len(text) > MAX_CITY_TEXT:
        raise ValueError(f"City names must be {MAX_CITY_TEXT} characters or fewer.")
    return text


def _stops(data):
    if not hasattr(data, "getlist") and data.get("stops"):
        if not isinstance(data["stops"], list):
            raise TypeError("stops must be a list.")
        if len(data["stops"]) > MAX_STOPS:
            raise ValueError("Plan at most five cities.")
        stops = [{"city": _city(stop["city"]), "nights": int(stop["nights"])} for stop in data["stops"]]
    else:
        # Without JavaScript the page posts stop1 and stop2; the page script adds
        # stop3 to stop5 when a traveller asks for more cities.
        stops = []
        for number in range(1, MAX_STOPS + 2):
            prefix = f"stop{number}"
            city = _city(data.get(f"{prefix}_city") or "")
            if not city:
                continue
            stops.append({"city": city, "nights": int(data.get(f"{prefix}_nights"))})
    if not stops:
        raise ValueError("Add at least one city.")
    if len(stops) > MAX_STOPS:
        raise ValueError("Plan at most five cities.")
    return stops


def _payload(data):
    start = datetime.strptime(data["start_date"], "%Y-%m-%d").date()
    stops = _stops(data)
    nights = sum(stop["nights"] for stop in stops)
    if nights < 1 or nights > 7:
        raise ValueError("Choose a trip of 1 to 7 nights.")
    end = start + timedelta(days=nights)
    origin = _city(data["origin"])
    if not origin:
        raise ValueError("Choose where the trip starts.")
    return {
        "origin": origin,
        "start_date": start.isoformat(),
        "travelers": int(data["travelers"]),
        "budget": int(data["budget"]),
        "stops": stops,
    }, start, end


def _save(payload, start, end, plan):
    if settings.MODEL_PROVIDER == "bedrock":
        narrative, source = narrate_with_bedrock(plan)
    else:
        narrative, source = narrate(plan), "template"
    trip = Trip.objects.create(
        origin=payload["origin"],
        destination=payload["stops"][-1]["city"],
        start_date=start,
        end_date=end,
        travelers=payload["travelers"],
        budget=payload["budget"],
        pace="budget",
        interests=[],
        stops=payload["stops"],
    )
    Itinerary.objects.create(trip=trip, plan=plan, narrative=narrative, narrative_source=source)
    return trip


@require_http_methods(["GET", "POST"])
def home(request):
    error = ""
    trip = None
    form = _form(request.POST if request.method == "POST" else None)
    if request.method == "POST":
        try:
            payload, start, end = _payload(request.POST)
            plan = plan_trip(payload)
            trip = _save(payload, start, end, plan)
        except (ValueError, RuntimeError, KeyError, TypeError) as exc:
            error = str(exc)
    return render_page(request, form=form, error=error, trip=trip, posted=request.POST)


def render_page(request, form=None, error="", trip=None, agent=None, status=200, posted=None):
    """The planner page, for the form's own result or for an agent trip."""
    posted = form or {} if posted is None else posted
    values = dict(DEFAULTS)
    if form is not None:
        # An agent trip shows exactly what was sent, so an empty field stays empty.
        values = {key: form.get(key, "") for key in values} if agent or error else {**values, **form}
    return render(
        request,
        "trips/home.html",
        {
            "error": error, "trip": trip, "cities": CITIES, "form": values,
            "suggested_cities": SUGGESTED_CITIES, "extra_stops": _extra_stops(posted),
            "agent": agent, "agent_enabled": settings.AGENT_PROVIDER in ("bedrock", "demo"),
            "agent_demo": settings.AGENT_PROVIDER == "demo",
            # Lets the server recognise a form that was sent twice.
            "submission_id": uuid.uuid4().hex,
            "flexible_order": posted.get("flexible_order") == "on",
            "interests": posted.get("interests", ""),
        },
        status=status,
    )


def _extra_stops(data):
    """Stops 3 to 5 from a posted form, so the page can show them again after an error."""
    extra = []
    for number in range(3, MAX_STOPS + 1):
        city = (data.get(f"stop{number}_city") or "").strip()
        if city:
            extra.append({"number": number, "city": city[:MAX_CITY_TEXT], "nights": data.get(f"stop{number}_nights") or "1"})
    return extra


@require_http_methods(["GET"])
def city_search(request):
    query = request.GET.get("q") or ""
    if len(query) > MAX_CITY_TEXT:
        return JsonResponse({"error": "search text is too long", "results": []}, status=400)
    if len(query.strip()) < 2:
        return JsonResponse({"query": query.strip(), "results": []})
    try:
        body = search_cities(query)
    except (RuntimeError, OSError, ValueError) as exc:
        return JsonResponse({"error": f"city search is unavailable: {exc}", "results": []}, status=503)
    results = [
        {key: place.get(key) for key in ("code", "name", "label", "state", "state_kind", "population", "airport", "matched")}
        for place in body.get("results") or []
    ]
    response = JsonResponse({"query": body.get("query", ""), "results": results, "attribution": body.get("attribution", "")})
    response["Cache-Control"] = "public, max-age=3600"
    return response


@csrf_exempt
@require_http_methods(["POST"])
def plan_api(request):
    try:
        body = json.loads(request.body.decode() or "{}")
        payload, start, end = _payload(body)
        plan = plan_trip(payload)
        trip = _save(payload, start, end, plan)
    except (ValueError, RuntimeError, KeyError, TypeError, json.JSONDecodeError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse(
        {
            "trip_id": trip.id,
            "narrative": trip.itinerary.narrative,
            "plan": trip.itinerary.plan,
            "report": trip.itinerary.plan.get("report"),
        }
    )


def health(_request):
    return JsonResponse({"status": "ok"})


def ready(_request):
    try:
        if healthy():
            return JsonResponse({"status": "ok", "gate": "ok"})
    except Exception as exc:
        return JsonResponse({"status": "degraded", "gate": str(exc)}, status=503)
    return JsonResponse({"status": "degraded"}, status=503)
