"""What the user asked for, supplied by the caller and never taken from the model."""

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class Requirements:
    origin: str
    start_date: str  # YYYY-MM-DD
    travelers: int
    budget: int  # rupees, for the whole group
    stops: tuple  # (city, nights) pairs, in the order asked
    fixed_order: bool = False  # True when the cities must be visited in that order

    def arguments(self):
        """The trip as the gate's tools take it."""
        return {
            "origin": self.origin,
            "start_date": self.start_date,
            "travelers": self.travelers,
            "budget": self.budget,
            "stops": [{"city": city, "nights": nights} for city, nights in self.stops],
        }


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _count(value):
    return type(value) is int and value > 0


def _date(value):
    try:
        return _text(value) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def parse(data):
    """Return (requirements, []) or (None, what is missing or unreadable).

    Nothing is filled in. A constraint this module does not know is a problem
    too, reported as "unsupported:<name>", because ignoring it would break it
    silently. Limits such as the number of travelers are the gate's to enforce.
    """
    if isinstance(data, Requirements):
        data = {**data.arguments(), "fixed_order": data.fixed_order}
    if not isinstance(data, dict):
        data = {}
    stops = data.get("stops")
    checks = {
        "the city you start from": _text(data.get("origin")),
        "the start date (YYYY-MM-DD)": _date(data.get("start_date")),
        "the number of travellers": _count(data.get("travelers")),
        "the total budget in rupees": _count(data.get("budget")),
        "each city and how many nights there": isinstance(stops, (list, tuple)) and bool(stops) and all(
            isinstance(stop, dict) and set(stop) == {"city", "nights"}
            and _text(stop["city"]) and _count(stop["nights"])
            for stop in stops
        ),
        "whether the city order is fixed (true or false)": type(data.get("fixed_order", False)) is bool,
    }
    problems = [what for what, fine in checks.items() if not fine]
    known = {"origin", "start_date", "travelers", "budget", "stops", "fixed_order"}
    problems += [f"unsupported:{key}" for key in data if key not in known]
    if problems:
        return None, problems
    return Requirements(
        origin=data["origin"],
        start_date=data["start_date"],
        travelers=data["travelers"],
        budget=data["budget"],
        stops=tuple((stop["city"], stop["nights"]) for stop in stops),
        fixed_order=data.get("fixed_order", False),
    ), []
