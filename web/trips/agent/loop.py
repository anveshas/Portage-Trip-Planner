"""The agent loop: call the model, run the tools it asks for, repeat.

Converse message shapes the loop uses:

    user text    {"role": "user", "content": [{"text": "..."}]}
    model reply  response["output"]["message"], with response["stopReason"]
    tool request {"toolUse": {"toolUseId": "...", "name": "...", "input": {...}}}
    tool answer  {"toolResult": {"toolUseId": "...", "content": [{"json": {...}}],
                                 "status": "success" or "error"}}

Tool answers go back in one user message, after the model reply that asked.
"""

import logging
from dataclasses import dataclass, field

from trips.agent.tools import TOOL_CONFIG, ToolResult, run_tool
from trips.bedrock import response_text

logger = logging.getLogger(__name__)

# The most times one prompt may call the model, so a model that keeps asking
# for tools cannot run up cost without end.
MAX_MODEL_CALLS = 8

SYSTEM = (
    "You plan trips within India. Use the tools for every city, price and budget question. "
    "Never calculate or guess a rupee amount: quote only amounts a tool returned. "
    "Trains are not booked. If you are missing a detail you need, ask for it. "
    "Portage reserves nothing: booked true only means a trip could be put together. "
    "Sample and estimated fares and hotels are not confirmed tickets or rooms. "
    "Say so whenever you give a price, and pass on what fare_notice says."
)


class AgentError(RuntimeError):
    """The model stopped in a way that left no usable answer."""


@dataclass
class AgentResult:
    answer: str
    plan: dict | None = None  # full plan from the last plan_trip that returned booked true
    tool_calls: list = field(default_factory=list)  # tool names, in call order


def run_agent(prompt, model, run_tool=run_tool):
    """Answer prompt, running the tools the model asks for until it stops.

    stopReason "tool_use": run every requested tool and call the model again.
    stopReason "end_turn": return the model's text.
    Any other stopReason, an unreadable response, or more than MAX_MODEL_CALLS
    calls: raise AgentError.
    """
    messages = [{"role": "user", "content": [{"text": prompt}]}]
    plan = None
    tool_calls = []
    for call_number in range(1, MAX_MODEL_CALLS + 1):
        response = model.converse(messages, SYSTEM, TOOL_CONFIG)
        stop_reason, message, requests, answer = _read(response)
        if stop_reason == "end_turn":
            if not answer:
                raise AgentError("the model finished without an answer")
            return AgentResult(answer, plan, tool_calls)
        if stop_reason != "tool_use":
            raise AgentError(f"the model stopped with {stop_reason!r}")
        if not requests:
            raise AgentError("the model stopped to use a tool but named none")
        if call_number == MAX_MODEL_CALLS:
            break  # nothing could read the results, so don't run the tools

        results = []
        for request in requests:
            outcome = _run(run_tool, request["name"], request["input"])
            tool_calls.append(request["name"])
            # Only an explicit booked true replaces the plan. Anything else keeps the earlier one.
            if not outcome.is_error and isinstance(outcome.plan, dict) and outcome.plan.get("booked") is True:
                plan = outcome.plan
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


def _run(run_tool, name, arguments):
    """run_tool reports expected failures itself; this keeps an unexpected one from ending the run."""
    try:
        return run_tool(name, arguments)
    except Exception:
        logger.exception("tool %s failed", name)
        return ToolResult({"error": f"{name} failed unexpectedly"}, is_error=True)


def _result_block(tool_use_id, outcome):
    return {
        "toolResult": {
            "toolUseId": tool_use_id,
            "content": [{"json": outcome.content}],
            "status": "error" if outcome.is_error else "success",
        }
    }
