"""The tools the model may call, and how each call is run.

The Go gate does all pricing and input validation; this module only describes
the tools and passes calls through.
"""

from dataclasses import dataclass

from trips import gate


def _object(properties, required):
    return {"type": "object", "properties": properties, "required": required}


_TRIP = _object(
    {
        "origin": {"type": "string", "description": "City the trip starts and ends in, such as Delhi or DEL."},
        "start_date": {"type": "string", "description": "First day of the trip, YYYY-MM-DD."},
        "travelers": {"type": "integer", "minimum": 1, "maximum": 4},
        "budget": {"type": "integer", "minimum": 1, "description": "Total for the whole group in rupees."},
        "stops": {
            "type": "array",
            "minItems": 1,
            "maxItems": 5,
            "description": "Cities to stay in, in order. At most 7 nights in total. Do not end with the origin.",
            "items": _object(
                {"city": {"type": "string"}, "nights": {"type": "integer", "minimum": 1, "maximum": 4}},
                ["city", "nights"],
            ),
        },
    },
    ["origin", "start_date", "travelers", "budget", "stops"],
)

_SEARCH = _object(
    {
        "query": {"type": "string", "description": "At least two letters of a city name."},
        "limit": {"type": "integer", "minimum": 1, "maximum": 10},
    },
    ["query"],
)


def _spec(name, description, schema):
    return {"toolSpec": {"name": name, "description": description, "inputSchema": {"json": schema}}}


TOOL_CONFIG = {
    "tools": [
        _spec(
            "search_city",
            "Find Indian cities by name. Use it when a city is unclear or was rejected as unknown.",
            _SEARCH,
        ),
        _spec(
            "plan_trip",
            "Price the trip exactly as given: rides, hotels, meals and the total in rupees. "
            "It does not change the trip to fit the budget.",
            _TRIP,
        ),
        _spec(
            "check_budget",
            "Check whether a trip fits its budget. Returns the total, how far over or under it is, "
            "and the cost by category, without the itinerary.",
            _TRIP,
        ),
    ]
}

TOOL_NAMES = [tool["toolSpec"]["name"] for tool in TOOL_CONFIG["tools"]]  # the ones the gate runs

# The model cannot write to the user. It picks a topic, and code asks the question.
ASK_TOPICS = ("origin", "start_date", "travelers", "budget", "cities_and_nights", "city_in_region", "city_order")

TOOL_CONFIG["tools"].append(
    _spec(
        "ask_user",
        "Ask the user for something missing or unclear. Your own text is never shown to them.",
        _object({"topic": {"type": "string", "enum": list(ASK_TOPICS)}}, ["topic"]),
    )
)


@dataclass
class ToolResult:
    content: dict  # what the model is told
    is_error: bool = False
    plan: dict | None = None  # the gate's full plan, for plan_trip only
    internal: bool = False  # the error text is technical and not for the user


def _fields(item, *names):
    return {name: item.get(name) for name in names}


def summarize(plan):
    """The parts of a plan the model needs. Values are copied, never recalculated."""
    return {
        **_fields(plan, "booked", "fits_budget", "valid", "total", "budget", "route", "adjustment", "issues", "fare_notice"),
        "legs": [
            _fields(leg, "from_name", "to_name", "date", "mode", "carrier", "id", "total", "source")
            for leg in plan.get("legs") or []
        ],
        "stays": [
            _fields(stay, "city_name", "name", "nights", "room_total", "tax", "source")
            for stay in plan.get("stays") or []
        ],
        "lines": [_fields(line, "kind", "label", "amount") for line in plan.get("lines") or []],
    }


def compare_plans(requirements, plan, original=None):
    """What a plan changes from the requirements, worked out by the gate. Not a model tool."""
    arguments = {"requirements": requirements, "plan": plan, "original": original}
    try:
        return ToolResult(gate.call_tool("compare_plans", arguments))
    except (RuntimeError, OSError, ValueError) as exc:
        return ToolResult({"error": str(exc)}, is_error=True)


def run_tool(name, arguments):
    """Run one tool call. A bad call returns an error result so the model can correct it."""
    if name not in TOOL_NAMES:
        return ToolResult({"error": f"unknown tool {name}"}, is_error=True)
    try:
        result = gate.call_tool(name, arguments)
    except RuntimeError as exc:  # the gate's own explanation
        return ToolResult({"error": str(exc)}, is_error=True)
    except (OSError, ValueError) as exc:
        return ToolResult({"error": str(exc)}, is_error=True, internal=True)
    if name == "plan_trip":
        return ToolResult(summarize(result), plan=result)
    return ToolResult(result)
