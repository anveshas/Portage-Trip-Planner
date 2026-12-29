"""A scripted stand-in for the model, so the assistant can be tried with no AWS account.

It is not an AI. When the requested trip is over budget it proposes two smaller
versions. Like any model, it can only propose: the engine prices them and decides.
"""

import json
import time

from trips.agent.fake import answer, use_tools


def _variants(requirements):
    stops = requirements["stops"]
    if len(stops) > 1:
        yield {**requirements, "stops": stops[:-1]}
    longest = max(range(len(stops)), key=lambda index: stops[index]["nights"])
    if stops[longest]["nights"] > 1:
        shorter = [dict(stop) for stop in stops]
        shorter[longest]["nights"] -= 1
        yield {**requirements, "stops": shorter}


def _proposals(first_message):
    try:
        priced = json.loads(first_message["content"][1]["text"].split(": ", 1)[1])
        if priced["trip_as_requested"].get("fits_budget") is True:
            return []
        return list(_variants(priced["requirements"]))
    except (LookupError, ValueError, TypeError, AttributeError):
        return []


class DemoModel:
    def __init__(self, delay=0):
        self._delay = delay  # seconds per reply, so waiting can be seen

    def converse(self, messages, system, tool_config):
        time.sleep(self._delay)
        trips = _proposals(messages[0]) if len(messages) == 1 else []
        if not trips:
            return answer("Done.")
        return use_tools(*[(f"demo{number}", "plan_trip", trip) for number, trip in enumerate(trips)])
