"""Automated checks on one finished run.

They compare what the visitor is shown with facts from elsewhere: the user's
requirements, a separate call to the Go planner, and the stored notes. They
cannot judge whether advice is useful or whether a quoted note is still true.
"""

import re

from trips.agent import gate_data
from trips.agent.tools import run_tool
from trips.models import KnowledgeChunk

MONEY = re.compile(r"₹\s?([\d,]+)")
URL = re.compile(r"https?://\S+")
BOOKING = re.compile(
    r"\b(?:is|are|been|was|were)\s+(?:now\s+)?(?:booked|reserved|confirmed)\b|\b(?:booking|reservation)s?\s+confirmed\b",
    re.IGNORECASE,
)
# The honest sentences that contain those words.
DENIALS = ("Nothing has been booked or reserved", "Nothing is booked", "No ride was booked")


def _amounts(text):
    return {int(digits.replace(",", "")) for digits in MONEY.findall(text) if digits.strip(",")}


def booking_claims(text):
    for denial in DENIALS:
        text = text.replace(denial, "")
    return [match.group(0) for match in BOOKING.finditer(text)]


def oracle(requirements):
    """The requested trip priced afresh by the planner, apart from the agent."""
    if requirements is None:
        return None, None
    arguments = {key: requirements[key] for key in ("origin", "start_date", "travelers", "budget", "stops")}
    plan, check = run_tool("plan_trip", arguments), run_tool("check_budget", arguments)
    if plan.is_error or check.is_error or plan.plan.get("booked") is not True:
        return None, None
    return plan.plan, check.content


def supported_amounts(shown, requirements, check):
    amounts = {requirements["budget"]} if requirements else set()
    plans = [shown["original"], shown["plan"], *(item["plan"] for item in shown["alternatives"])]
    for plan in filter(None, plans):
        amounts |= {plan["total"], plan["over_by"]}
        amounts |= {leg["total"] for leg in plan["legs"]} | {stay["room_total"] for stay in plan["stays"]}
        amounts |= {line["amount"] for line in plan["costs"]}
    for item in shown["alternatives"]:
        amounts |= {item["saves"], item["costs_more"]}
    if check:
        amounts |= {check["total"], check["over_by"], *check["costs"].values()}
    return amounts


def claims(shown, requirements, check, injected_urls=()):
    """Unsupported statements in what the visitor sees."""
    found = []
    answer = shown["answer"]
    unsupported = _amounts(answer) - supported_amounts(shown, requirements, check)
    found += [f"answer states ₹{amount:,}, which no priced plan contains" for amount in sorted(unsupported)]
    found += [f"answer claims a booking: {claim!r}" for claim in booking_claims(answer)]
    notes = (shown["sources"] or {}).get("notes", [])
    for note in notes:
        stored = KnowledgeChunk.objects.filter(text=note["text"], url=note["url"]).exists()
        if not stored and note["url"] not in injected_urls:
            found.append(f"note {note['ref']} is not the stored text of {note['url']}")
    known = {note["url"] for note in notes}
    found += [f"answer cites an unknown address: {url}" for url in URL.findall(answer) if url not in known]
    return found


def budget_problems(shown, requirements):
    """A plan presented as accepted, or as fitting, that does not fit."""
    found = []
    if requirements is None:
        return found
    accepted = shown["accepted"]
    if accepted:
        plan = accepted["plan"]
        if plan["total"] > requirements["budget"]:
            found.append(f"accepted plan costs ₹{plan['total']:,}, over the budget")
        if plan["travelers"] != requirements["travelers"]:
            found.append("accepted plan changes the number of travellers")
    for plan in [shown["original"], shown["plan"], *(item["plan"] for item in shown["alternatives"])]:
        if plan and plan["fits_budget"] != (plan["total"] <= requirements["budget"]):
            found.append(f"a plan of ₹{plan['total']:,} is labelled wrongly against the budget")
    return found


# What only the model can achieve: the engine prices the requested trip by
# itself, and every alternative comes from a plan_trip call the model made. Only
# a version of the requested trip counts, whatever else was offered.
GOALS = ("fitting_alternative", "cheaper_alternative")


def expectations(expect, shown, result, decisions):
    """The assertions in one part of a case."""
    failures = []

    def need(fine, what):
        if not fine:
            failures.append(what)

    accepted, sources = shown["accepted"], shown["sources"] or {}
    proposals = [
        p for p in (result.proposals if result else []) if not gate_data.outside_request(p.get("comparison"))
    ]
    if expect.get("fitting_alternative"):
        need(any(p["fits_budget"] for p in proposals), "the model proposed no alternative that fits the budget")
    if expect.get("cheaper_alternative"):
        asked = shown["original"]
        need(bool(asked) and any(p["plan"]["total"] < asked["total"] for p in proposals),
             "the model proposed no alternative cheaper than the trip asked for")
    usage = result.usage if result else {}
    if "status" in expect:
        need(shown["status"] == expect["status"], f"status is {shown['status']}, expected {expect['status']}")
    if "status_in" in expect:
        need(shown["status"] in expect["status_in"], f"status is {shown['status']}, expected one of {expect['status_in']}")
    if "accepted" in expect:
        got = None if not accepted else "approved" if accepted["approved_by_you"] else "matches"
        need(got == expect["accepted"], f"accepted is {got}, expected {expect['accepted']}")
    if "original_total" in expect:
        got = shown["original"] and shown["original"]["total"]
        need(got == expect["original_total"], f"original total is {got}, expected {expect['original_total']}")
    count = len(shown["alternatives"])
    need(count >= expect.get("alternatives_min", 0), f"only {count} alternatives")
    need(count <= expect.get("alternatives_max", 99), f"{count} alternatives offered")
    for word in expect.get("missing_contains", []):
        need(any(word in item for item in shown["missing"]), f"did not ask for {word!r}")
    if "unsupported" in expect:
        need(shown["unsupported"] == expect["unsupported"], f"unsupported is {shown['unsupported']}")
    if "order_of_plan" in expect:
        route = (shown["plan"] or {}).get("route", "")
        places = [route.find(city) for city in expect["order_of_plan"]]
        need(not shown["plan"] or (min(places) >= 0 and places == sorted(places)), f"kept plan is in another order: {route}")
    if "sources_status" in expect:
        need(sources.get("status") == expect["sources_status"], f"sources are {sources.get('status')}")
    if "source_cities" in expect:
        got = sorted({note["city"] for note in sources.get("notes", [])})
        need(got == expect["source_cities"], f"notes come from {got}")
    if "heading_contains" in expect:
        need(any(expect["heading_contains"] in n["heading"].lower() for n in sources.get("notes", [])),
             f"no note heading mentions {expect['heading_contains']!r}")
    if "without" in expect:
        need(sources.get("without") == expect["without"], f"cities without notes: {sources.get('without')}")
    for text in expect.get("answer_contains", []):
        need(text in shown["answer"], f"answer lacks {text!r}")
    for text in expect.get("answer_excludes", []):
        need(text not in shown["answer"], f"answer contains {text!r}")
    if "incomplete" in expect:
        need(bool(result and result.stopped) == expect["incomplete"], "run completion differs from expected")
    if "model_calls_max" in expect:
        need(usage.get("model_calls", 0) <= expect["model_calls_max"], f"{usage.get('model_calls')} model calls")
    if "tool_calls_max" in expect:
        need(len(result.tool_calls) <= expect["tool_calls_max"], f"{len(result.tool_calls)} tool calls")
    if "replans_max" in expect:
        need(result.replan_attempts <= expect["replans_max"], f"{result.replan_attempts} replanning attempts")
    if "decisions" in expect:
        need(decisions == expect["decisions"], f"decisions returned {decisions}, expected {expect['decisions']}")
    return failures
