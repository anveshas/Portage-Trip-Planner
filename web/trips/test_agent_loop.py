"""Tests for trips/agent/loop.py.

They use a scripted model and stand-in tools: no AWS, no gate.
"""

from django.test import SimpleTestCase

from trips.agent.fake import FakeModel, answer, use_tools
from trips.agent.loop import MAX_MODEL_CALLS, SYSTEM, AgentError, run_agent
from trips.agent.tools import TOOL_CONFIG, ToolResult

WANTED = {
    "origin": "Delhi", "start_date": "2026-12-10", "travelers": 2, "budget": 60000,
    "stops": [{"city": "Jaipur", "nights": 2}],
}


def booked(total):
    """The smallest booked plan the agent will accept."""
    return {
        "booked": True, "valid": True, "total": total, "fits_budget": True, "budget": 60000, "travelers": 2,
        "origin_code": "DEL", "route": "DEL → JAI → DEL", "fare_notice": "",
        "legs": [{"date": "2026-12-10", "carrier": "AI", "from_name": "Delhi", "to_name": "Jaipur",
                  "source": "sample", "total": 100}],
        "stays": [{"city": "JAI", "city_name": "Jaipur", "name": "Hotel", "nights": 2, "check_in": "2026-12-10",
                   "room_total": 100, "source": "sample"}],
    }


def keep_plan(requirements, tools, *results):
    """Run one plan_trip per result against requirements every plan satisfies.

    The first result is the code's own pricing of the request.
    """
    priced = {}  # what was priced for each set of arguments, as a budget check would find it

    def run_tool(name, arguments):
        if name == "plan_trip":
            result = tools(name, arguments)
            priced[id(arguments)] = result.plan
            return result
        total = priced[id(arguments)]["total"]
        return ToolResult({"booked": True, "total": total, "fits_budget": True, "over_by": 0, "costs": {}})

    def compare(wanted, plan, original):
        return ToolResult({"changes": [], "saves": 0, "costs_more": 0})

    calls = [use_tools((f"t{n}", "plan_trip", {})) for n in range(len(results) - 1)]
    return run_agent("Plan it", FakeModel(*calls, answer("Done.")), run_tool, compare, requirements)


class FakeTools:
    """Returns the queued results in order and records what was asked."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, name, arguments):
        self.calls.append((name, arguments))
        return self.results.pop(0)


def result_block(use_id, content, status="success"):
    return {"toolResult": {"toolUseId": use_id, "content": [{"json": content}], "status": status}}


class AgentLoopTests(SimpleTestCase):
    def test_answers_without_tools(self):
        model, tools = FakeModel(answer("Where do you want to start?")), FakeTools()
        result = run_agent("Plan me a trip", model, tools)
        self.assertEqual((result.model_answer, result.plan, result.tool_calls), ("Where do you want to start?", None, []))
        self.assertNotIn("Where do you want to start?", result.answer)
        self.assertEqual(model.calls, [{
            "messages": [{"role": "user", "content": [{"text": "Plan me a trip"}]}],
            "system": SYSTEM,
            "tool_config": TOOL_CONFIG,
        }])

    def test_runs_a_tool_and_sends_the_result_back(self):
        request = use_tools(("t1", "search_city", {"query": "udai"}))
        model = FakeModel(request, answer("Udaipur it is."))
        tools = FakeTools(ToolResult({"results": ["Udaipur"]}))
        result = run_agent("Somewhere like udai", model, tools)
        self.assertEqual(tools.calls, [("search_city", {"query": "udai"})])
        self.assertEqual((result.model_answer, result.tool_calls), ("Udaipur it is.", ["search_city"]))
        self.assertEqual(model.calls[1]["messages"], [
            {"role": "user", "content": [{"text": "Somewhere like udai"}]},
            request["output"]["message"],
            {"role": "user", "content": [result_block("t1", {"results": ["Udaipur"]})]},
        ])

    def test_answers_every_tool_request_in_one_message(self):
        model = FakeModel(
            use_tools(("t1", "search_city", {"query": "jai"}), ("t2", "search_city", {"query": "goa"})),
            answer("Done."),
        )
        tools = FakeTools(ToolResult({"n": 1}), ToolResult({"n": 2}))
        run_agent("Jaipur and Goa", model, tools)
        self.assertEqual(
            model.calls[1]["messages"][-1],
            {"role": "user", "content": [result_block("t1", {"n": 1}), result_block("t2", {"n": 2})]},
        )

    def test_tells_the_model_when_a_tool_fails(self):
        model = FakeModel(use_tools(("t1", "plan_trip", {})), answer("Which dates?"))
        tools = FakeTools(ToolResult({"error": "start_date must be YYYY-MM-DD"}, is_error=True))
        result = run_agent("Plan it", model, tools)
        self.assertNotIn("Which dates?", result.answer)
        self.assertEqual(
            model.calls[1]["messages"][-1]["content"],
            [result_block("t1", {"error": "start_date must be YYYY-MM-DD"}, status="error")],
        )

    def test_keeps_the_last_successful_plan(self):
        results = [ToolResult({}, plan=booked(1)), ToolResult({}, plan=booked(2)),
                   ToolResult({"error": "no"}, is_error=True)]
        result = keep_plan(WANTED, FakeTools(*results), *results)
        self.assertEqual(result.plan, booked(2))
        self.assertEqual(result.tool_calls, ["plan_trip"] * 2)

    # Results that must never become the plan.
    NOT_PLANS = {
        "unroutable": ToolResult({}, plan={**booked(0), "booked": False}),
        "booked is missing": ToolResult({}, plan={"valid": True, "total": 1, "fits_budget": True}),
        "booked is null": ToolResult({}, plan={**booked(1), "booked": None}),
        "booked is text": ToolResult({}, plan={**booked(1), "booked": "true"}),
        "booked is a number": ToolResult({}, plan={**booked(1), "booked": 1}),
        "failed validation": ToolResult({}, plan={**booked(1), "valid": False}),
        "total is missing": ToolResult({}, plan={"booked": True, "valid": True, "fits_budget": True}),
        "plan is not an object": ToolResult({}, plan=["booked"]),
        "failed call": ToolResult({"error": "no"}, is_error=True),
        "failed call with a plan": ToolResult({"error": "no"}, is_error=True, plan=booked(1)),
    }

    def test_only_a_booked_result_replaces_a_booked_plan(self):
        for label, later in self.NOT_PLANS.items():
            with self.subTest(label):
                results = [ToolResult({}, plan=booked(50540)), later]
                self.assertEqual(keep_plan(WANTED, FakeTools(*results), *results).plan, booked(50540))

    def test_has_no_plan_when_nothing_was_booked(self):
        for label, only in self.NOT_PLANS.items():
            with self.subTest(label):
                results = [only, only]
                self.assertIsNone(keep_plan(WANTED, FakeTools(*results), *results).plan)

    def test_keeps_the_whole_history_across_tool_rounds(self):
        first = use_tools(("t1", "search_city", {"query": "udai"}))
        second = use_tools(("t2", "plan_trip", {"n": 1}))
        model = FakeModel(first, second, answer("Done."))
        tools = FakeTools(ToolResult({"n": 1}), ToolResult({"n": 2}))
        result = run_agent("Plan it", model, tools)
        self.assertEqual(result.tool_calls, ["search_city", "plan_trip"])
        self.assertEqual(model.calls[2]["messages"], [
            {"role": "user", "content": [{"text": "Plan it"}]},
            first["output"]["message"],
            {"role": "user", "content": [result_block("t1", {"n": 1})]},
            second["output"]["message"],
            {"role": "user", "content": [result_block("t2", {"n": 2})]},
        ])

    def test_a_cut_off_reply_is_not_an_answer(self):
        with self.assertRaises(AgentError):
            run_agent("Plan it", FakeModel(answer("The total is ₹5", "max_tokens")), FakeTools())

    def test_gives_up_when_the_model_keeps_asking_for_tools(self):
        request = use_tools(("t1", "search_city", {"query": "goa"}))
        model = FakeModel(*[request] * MAX_MODEL_CALLS)
        tools = FakeTools(*[ToolResult({})] * MAX_MODEL_CALLS)
        with self.assertRaisesMessage(AgentError, "still asking for tools"):
            run_agent("Plan it", model, tools)
        self.assertEqual(len(model.calls), MAX_MODEL_CALLS)
        # The last request is not run: there is no call left to read its result.
        self.assertEqual(len(tools.calls), MAX_MODEL_CALLS - 1)

    def test_may_answer_on_the_last_allowed_call(self):
        request = use_tools(("t1", "search_city", {"query": "goa"}))
        model = FakeModel(*[request] * (MAX_MODEL_CALLS - 1), answer("Done."))
        tools = FakeTools(*[ToolResult({})] * (MAX_MODEL_CALLS - 1))
        self.assertEqual(run_agent("Plan it", model, tools).model_answer, "Done.")

    def test_an_unexpected_tool_exception_becomes_an_error_result(self):
        def broken_tool(name, arguments):
            raise KeyError("internal detail")

        model = FakeModel(use_tools(("t1", "plan_trip", {})), answer("Sorry."))
        with self.assertLogs("trips.agent.loop", level="ERROR"):
            result = run_agent("Plan it", model, broken_tool)
        self.assertEqual((result.model_answer, result.plan, result.tool_calls), ("Sorry.", None, ["plan_trip"]))
        # The model is told the tool failed, not what was inside the exception.
        self.assertEqual(
            model.calls[1]["messages"][-1]["content"],
            [result_block("t1", {"error": "plan_trip failed unexpectedly"}, status="error")],
        )

    def test_a_malformed_response_raises_agent_error(self):
        def reply(content, stop_reason="end_turn"):
            return {"output": {"message": {"role": "assistant", "content": content}}, "stopReason": stop_reason}

        cases = {
            "not a dict": None,
            "empty": {},
            "no message": {"output": {}, "stopReason": "end_turn"},
            "no stop reason": {"output": {"message": {"content": [{"text": "hi"}]}}},
            "no content": {"output": {"message": {}}, "stopReason": "end_turn"},
            "content is null": reply(None),
            "content is text": reply("hi"),
            "block is text": reply(["hi"]),
            "text is a number": reply([{"text": 5}]),
            "answer is blank": reply([{"text": "  "}]),
            "no tool named": reply([{"text": "hm"}], "tool_use"),
            "tool request is incomplete": reply([{"toolUse": {"name": "plan_trip"}}], "tool_use"),
            "tool request is null": reply([{"toolUse": None}], "tool_use"),
        }
        for label, response in cases.items():
            with self.subTest(label), self.assertRaises(AgentError):
                run_agent("Plan it", FakeModel(response), FakeTools())
