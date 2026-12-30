"""Turns what a user submitted into requirements for the agent.

Nothing is filled in: a field the user left empty stays absent, so the agent asks
for it. A field that is present but unreadable is refused here. The one default
is that the city order is fixed, so no reorder happens without the user's say.
"""

from datetime import date

from trips import dates
from trips.agent.requirements import parse

MAX_STOPS = 5
MAX_NIGHTS = 7
MAX_CITY_TEXT = 80
MAX_INTERESTS = 200
MAX_NUMBER = 10**9
MAX_EXTRA_KEYS = 10
MAX_KEY_TEXT = 40
_KNOWN = ("origin", "start_date", "travelers", "budget", "stops", "fixed_order")


class InvalidInput(ValueError):
    """The message is written for the user."""


def _blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _city(value, what):
    if not isinstance(value, str):
        raise InvalidInput(f"{what} must be text.")
    value = " ".join(value.split())
    if len(value) > MAX_CITY_TEXT:
        raise InvalidInput(f"{what} must be {MAX_CITY_TEXT} characters or fewer.")
    return value


def _number(value, what):
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit() and len(value.strip()) <= 10:
        value = int(value)
    if type(value) is not int or not 0 < value <= MAX_NUMBER:
        raise InvalidInput(f"{what} must be a whole number above zero.")
    return value


def _date(value):
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except (TypeError, ValueError):
        pass
    raise InvalidInput("The start date must be a real date written YYYY-MM-DD.")


def refuse_past(requirements):
    """For new requests from visitors. A stored or evaluated trip keeps the date it has."""
    start = requirements.get("start_date")
    if start and date.fromisoformat(start) < dates.today():
        raise InvalidInput(dates.PAST)


def _stops(value):
    if not isinstance(value, list) or len(value) > MAX_STOPS:
        raise InvalidInput(f"Give up to {MAX_STOPS} cities, as a list.")
    stops = []
    for item in value:
        if not isinstance(item, dict):
            raise InvalidInput("Each city needs a name and a number of nights.")
        _extra(item, ())  # bounds the key names
        stop = {key: item[key] for key in item if key not in ("city", "nights")}
        if not _blank(item.get("city")):
            stop["city"] = _city(item["city"], "A city")
        if not _blank(item.get("nights")):
            stop["nights"] = _number(item["nights"], "Nights")
        stops.append(stop)
    if sum(stop.get("nights", 0) for stop in stops) > MAX_NIGHTS:
        raise InvalidInput(f"Choose a trip of 1 to {MAX_NIGHTS} nights.")
    return stops


def _extra(data, known):
    extra = [key for key in data if key not in known]
    if len(extra) > MAX_EXTRA_KEYS or any(len(key) > MAX_KEY_TEXT or not key.isprintable() for key in extra):
        raise InvalidInput("The request has fields that are not understood.")
    return extra


def interests(value):
    """What the visitor wants to read about. It only picks destination notes, so it is not a requirement."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InvalidInput("Interests must be text.")
    value = " ".join(value.split())
    if len(value) > MAX_INTERESTS:
        raise InvalidInput(f"Interests must be {MAX_INTERESTS} characters or fewer.")
    return value


def from_data(data):
    """Return (engine requirements, missing field descriptions) from a requirements object."""
    if not isinstance(data, dict):
        raise InvalidInput("Send the trip details as an object.")
    wanted = {key: None for key in _extra(data, _KNOWN)}  # reported by parse as unsupported
    if not _blank(data.get("origin")):
        wanted["origin"] = _city(data["origin"], "The starting city")
    if not _blank(data.get("start_date")):
        wanted["start_date"] = _date(data["start_date"])
    for key, what in (("travelers", "Travelers"), ("budget", "The budget")):
        if not _blank(data.get(key)):
            wanted[key] = _number(data[key], what)
    if data.get("stops"):
        wanted["stops"] = _stops(data["stops"])
    fixed = data.get("fixed_order", True)
    if type(fixed) is not bool:
        raise InvalidInput("fixed_order must be true or false.")
    wanted["fixed_order"] = fixed
    return wanted, parse(wanted)[1]


def from_form(post):
    """The same, from the planner page's fields.

    A later row with no city is not a stop. The first row is always one, so a
    blank first city is asked for rather than skipped.
    """
    if any((post.get(f"stop{n}_city") or "").strip() for n in range(MAX_STOPS + 1, MAX_STOPS + 4)):
        raise InvalidInput(f"Give up to {MAX_STOPS} cities.")
    stops = [
        {"city": post.get(f"stop{n}_city"), "nights": post.get(f"stop{n}_nights")}
        for n in range(1, MAX_STOPS + 1)
        if n == 1 or (post.get(f"stop{n}_city") or "").strip()
    ]
    data = {key: post.get(key) for key in ("origin", "start_date", "travelers", "budget")}
    data["stops"] = stops
    data["fixed_order"] = post.get("flexible_order") != "on"
    return from_data(data)
