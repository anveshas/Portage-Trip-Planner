"""Checks on what goes to the gate and what comes back.

Nothing from the gate is used until it has passed here, so a malformed reply is
ignored rather than crashing the run or being shown to the user.
"""

COST_NAMES = {"transport", "hotel", "hotel_tax", "meals", "local", "contingency"}
CHANGE_FIELDS = {
    "origin", "start_date", "travelers", "budget", "destinations", "city_order", "total_nights", "nights_per_city",
}


def _text(value):
    return isinstance(value, str)


def _flag(value):
    return isinstance(value, bool)


def _amount(value):
    """Whole rupees, zero or more. True and False are not amounts."""
    return type(value) is int and value >= 0


def _positive(value):
    return type(value) is int and value > 0


def _record(value, shape):
    return isinstance(value, dict) and all(key in value and test(value[key]) for key, test in shape.items())


def _records(value, shape):
    return isinstance(value, list) and bool(value) and all(_record(item, shape) for item in value)


_LEG = {"date": _text, "carrier": _text, "from_name": _text, "to_name": _text, "source": _text, "total": _amount}
_STAY = {
    "city": _text, "city_name": _text, "name": _text, "check_in": _text, "source": _text,
    "nights": _positive, "room_total": _amount,
}
_BOOKED = {
    "valid": _flag, "fits_budget": _flag, "total": _positive, "budget": _positive, "travelers": _positive,
    "origin_code": _text, "route": _text, "fare_notice": _text,
    "legs": lambda value: _records(value, _LEG),
    "stays": lambda value: _records(value, _STAY),
}
_UNBOOKED = {"adjustment": _text, "fare_notice": _text}


def booked_plan(plan):
    """A complete booked plan. Whether it passed the schedule checks is plan["valid"]."""
    return isinstance(plan, dict) and plan.get("booked") is True and _record(plan, _BOOKED)


def no_route(plan):
    """The gate's own well-formed answer that it could not book the trip."""
    return isinstance(plan, dict) and plan.get("booked") is False and _record(plan, _UNBOOKED)


def budget_check(check):
    """A complete check_budget reply for a booked trip, consistent with itself."""
    shape = {
        "fits_budget": _flag, "total": _positive, "over_by": _amount,
        "costs": lambda costs: isinstance(costs, dict) and set(costs) <= COST_NAMES and all(map(_amount, costs.values())),
    }
    return (
        isinstance(check, dict) and check.get("booked") is True and _record(check, shape)
        and check["fits_budget"] == (check["over_by"] == 0)
    )


def comparison(data):
    change = {"field": lambda field: _text(field) and field in CHANGE_FIELDS, "from": _text, "to": _text}
    return (
        _record(data, {"saves": _amount, "costs_more": _amount})
        and isinstance(data.get("changes"), list)
        and all(_record(item, change) for item in data["changes"])
    )


def outside_request(data):
    """Whether a compared trip starts elsewhere or visits a city the user did not ask for.

    Such a trip is a different holiday, not a version of this one. Fewer cities,
    other nights or another order are versions of it. The gate judges the names;
    if it does not say that nothing was added, the trip counts as outside.
    """
    if not comparison(data):
        return True
    changed = {change["field"] for change in data["changes"]}
    return "origin" in changed or ("destinations" in changed and data.get("adds_destinations") is not False)


# What the model sends.

_TRIP = {"origin": _text, "start_date": _text, "travelers": _positive, "budget": _positive}
_STOP = {"city": _text, "nights": _positive}


def allowed_arguments(name, arguments):
    """Only the fields a tool takes. Anything else, including "BUDGET", is dropped."""
    if name == "search_city":
        return {key: arguments[key] for key in ("query", "limit") if key in arguments}
    kept = {key: arguments[key] for key in (*_TRIP, "stops") if key in arguments}
    if isinstance(kept.get("stops"), list):
        kept["stops"] = [
            {key: stop[key] for key in _STOP if key in stop} if isinstance(stop, dict) else stop
            for stop in kept["stops"]
        ]
    return kept


def refusal(arguments, requirements):
    """Why a trip must not be priced, or "" when it may be.

    Only fields that are present are judged; the gate rejects missing ones.
    Travellers and the start date are never ways to save money, so a trip that
    changes them is not priced. City spellings can only be matched by the gate,
    so the origin and cities are judged after pricing (see outside_request).
    """
    for key, test in _TRIP.items():
        if key in arguments and not test(arguments[key]):
            return f"{key} has the wrong type or value"
    if "stops" in arguments and not _records(arguments["stops"], _STOP):
        return "each stop needs a city and a whole number of nights"
    if requirements is not None:
        for key, wanted in (("travelers", requirements.travelers), ("start_date", requirements.start_date)):
            if key in arguments and arguments[key] != wanted:
                return f"{key} is {arguments[key]} but the user requires {wanted}; keep it"
    return ""
