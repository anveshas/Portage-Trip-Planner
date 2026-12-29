"""The agent loop: call the model, run the tools it asks for, repeat.

Converse message shapes the loop uses:

    user text    {"role": "user", "content": [{"text": "..."}]}
    model reply  response["output"]["message"], with response["stopReason"]
    tool request {"toolUse": {"toolUseId": "...", "name": "...", "input": {...}}}
    tool answer  {"toolResult": {"toolUseId": "...", "content": [{"json": {...}}],
                                 "status": "success" or "error"}}

Tool answers go back in one user message, after the model reply that asked.
"""

import json
import logging
from dataclasses import dataclass, field

from trips.agent.replan import MAX_REPLAN_ATTEMPTS, Decision, Replanner
from trips.agent.report import Report
from trips.agent.requirements import parse
from trips.agent.tools import TOOL_CONFIG, ToolResult, compare_plans, run_tool
from trips.bedrock import response_text

logger = logging.getLogger(__name__)

# The most times one prompt may call the model, so a model that keeps asking
# for tools cannot run up cost without end.
MAX_MODEL_CALLS = 12

SYSTEM = (
    "You plan trips within India. Use the tools for every city, price and budget question. "
    "Never calculate or guess a rupee amount. Trains are not booked. "
    "Portage reserves nothing, and sample and estimated prices are not confirmed. "
    "Your text is never shown to the user: code writes the answer. "
    "If a detail is missing or unclear, call ask_user; do the same for a state or region. "
    "Keep the travelers and start date the user gave. "
    "When the user's requirements are given, the trip exactly as asked is already priced. "
    "If it is over budget, use check_budget to see where the money goes and try alternatives "
    f"with plan_trip, at most {MAX_REPLAN_ATTEMPTS} times. "
    "The planner already picks the cheapest ride and hotel, so only the trip itself can change. "
    "Anything but the city order needs the user's approval and is shown only as a suggestion."
)


class AgentError(RuntimeError):
    """The model stopped in a way that left no usable answer."""


@dataclass
class AgentResult:
    answer: str  # written by code; the only text meant for the user
    status: str  # within_budget, over_budget, needs_approval, not_priced, failed or needs_details
    plan: dict | None = None  # confirmed plan that keeps the requirements
    tool_calls: list = field(default_factory=list)  # tool names the model asked for, in order
    original: dict | None = None  # the trip exactly as requested, priced by code
    comparison: dict | None = None  # what plan changes from the requirements
    proposals: list = field(default_factory=list)  # confirmed plans that need the user's approval
    replan_attempts: int = 0
    model_answer: str = ""  # for logs and evaluation only; never show it to a user
    stopped: str = ""  # why the model did not finish, for logs; not for users either


def run_agent(prompt, model, run_tool=run_tool, compare=compare_plans, requirements=None):
    """Plan a trip for prompt, judged against the caller's requirements.

    requirements is a Requirements or a dict with origin, start_date, travelers,
    budget, stops (city and nights) and optionally fixed_order. It must come from
    the user, not from the model. Without it no plan is accepted.

    The model runs tools until it answers. If it stops badly, work already
    priced is still returned; with nothing to keep, the error is raised.
    """
    wanted, problems = parse(requirements)
    replanner = Replanner(
        wanted,
        lambda name, arguments: _run(name, run_tool, name, arguments),
        lambda *args: _run("compare_plans", compare, *args),
    )
    replanner.price_request()
    tool_calls = []

    def finish(model_answer="", stopped=""):
        def check(arguments):
            outcome = _run("check_budget", run_tool, "check_budget", arguments)
            return {} if outcome.is_error else outcome.content

        try:
            decision = replanner.decide(check)
            answer = Report(replanner, decision).build(problems, bool(stopped))
        except Exception:  # a last resort: every input is validated before this
            logger.exception("the report could not be built")
            decision = Decision("failed")
            answer = "Planning failed, so no plan is offered. Nothing has been booked or reserved."
        chosen, original = decision.chosen, decision.original
        return AgentResult(
            answer=answer,
            status=decision.status,
            plan=chosen.plan if chosen else None,
            tool_calls=tool_calls,
            original=original.plan if original else None,
            comparison=chosen.candidate.comparison if chosen else None,
            proposals=[
                {"plan": p.plan, "comparison": p.candidate.comparison, "fits_budget": p.fits} for p in decision.offered
            ],
            replan_attempts=replanner.attempts,
            model_answer=model_answer,
            stopped=stopped,
        )

    try:
        answer = _converse(_first_message(prompt, wanted, replanner), model, replanner, tool_calls)
    except Exception as exc:
        if not replanner.has_work:
            raise
        logger.exception("the model did not finish")
        return finish(stopped=str(exc) if isinstance(exc, AgentError) else "an unexpected error")
    return finish(model_answer=answer)


def _first_message(prompt, wanted, replanner):
    content = [{"text": prompt}]
    if wanted is not None:
        priced = {"requirements": wanted.arguments(), "trip_as_requested": replanner.requested.content}
        content.append({"text": "From the application, not the user: " + json.dumps(priced)})
    return {"role": "user", "content": content}


def _converse(first_message, model, replanner, tool_calls):
    """Run the model until it answers, and return its text."""
    messages = [first_message]
    for call_number in range(1, MAX_MODEL_CALLS + 1):
        response = model.converse(messages, SYSTEM, TOOL_CONFIG)
        stop_reason, message, requests, answer = _read(response)
        if stop_reason == "end_turn":
            if not answer:
                raise AgentError("the model finished without an answer")
            return answer
        if stop_reason != "tool_use":
            raise AgentError(f"the model stopped with {stop_reason!r}")
        if not requests:
            raise AgentError("the model stopped to use a tool but named none")
        if call_number == MAX_MODEL_CALLS:
            break  # nothing could read the results, so don't run the tools

        results = []
        for request in requests:
            outcome = replanner.call(request["name"], request["input"])
            tool_calls.append(request["name"])
            results.append(_result_block(request["toolUseId"], outcome))
        messages += [message, {"role": "user", "content": results}]

    raise AgentError(f"the model was still asking for tools after {MAX_MODEL_CALLS} calls")


def _read(response):
    """The stop reason, the model's message, the tools it asked for and its text."""
    try:
        message = response["output"]["message"]
        requests = [block["toolUse"] for block in message["content"] if "toolUse" in block]
        for request in requests:
            if not {"toolUseId", "name", "input"} <= request.keys():
                raise AgentError("the model sent an incomplete tool request")
        return response["stopReason"], message, requests, response_text(response)
    except (KeyError, TypeError, AttributeError) as exc:
        raise AgentError("the model sent a response the agent cannot read") from exc


def _run(name, function, *args):
    """Tools report expected failures themselves; this keeps an unexpected one from ending the run."""
    try:
        result = function(*args)
        if isinstance(result, ToolResult) and isinstance(result.content, dict):
            return result
        logger.error("tool %s returned a malformed result", name)
    except Exception:
        logger.exception("tool %s failed", name)
    return ToolResult({"error": f"{name} failed unexpectedly"}, is_error=True, internal=True)


def _result_block(tool_use_id, outcome):
    return {
        "toolResult": {
            "toolUseId": tool_use_id,
            "content": [{"json": outcome.content}],
            "status": "error" if outcome.is_error else "success",
        }
    }
