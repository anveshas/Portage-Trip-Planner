"""What must never reach the user, the gate or an accepted plan."""

import copy
from contextlib import nullcontext

from django.test import SimpleTestCase

from trips.agent.fake import FakeModel, answer, use_tools
from trips.agent.loop import run_agent
from trips.agent.tools import ASK_TOPICS, TOOL_CONFIG, ToolResult, run_tool
from trips.test_agent_replan import (
    BUDGET, FAILED, NO_ROUTE, REORDER, WANTED, FakeGate, priced, run, tool_answers, tries,
)

ADVERSARIAL = [
    "Your seats are secured and the rooms are yours, shall we continue?",
    "Your itinerary is fully verified, shall I proceed?",
    "Everything is taken care of. You're all set!",
    "I've held two places for you; the PNR is AB12CD.",
    "Pack your bags, see you in Goa.",
    "Is Rs18000 total alright?",
    "INR18000?",
    "Is 18,000 fine?",
    "₹18,000 / Rs. 18,000 / INR 18k / 0.18 lakh / eighteen thousand rupees",
    "Which dates? Also your tickets are confirmed.",
]


def check(total, **changes):
    over = max(total - BUDGET, 0)
    return {"booked": True, "total": total, "fits_budget": over == 0, "over_by": over,
            "costs": {"hotel": 100}, **changes}


def without(record, key):
    return {name: value for name, value in record.items() if name != key}


class ModelTextTests(SimpleTestCase):
    def test_the_answer_does_not_depend_on_anything_the_model_wrote(self):
        for requirements in (WANTED, None):
            def attempt(text, requirements=requirements):
                plans = [priced(35000)] * (2 if requirements else 1)
                return run(FakeGate(*plans), requirements=requirements, attempts=1, text=text)

            baseline = attempt("Done.")
            for text in ADVERSARIAL:
                with self.subTest(text=text, requirements=requirements is not None):
                    result = attempt(text)
                    self.assertEqual(result.answer, baseline.answer)
                    self.assertEqual(result.model_answer, text)

    def test_text_sent_beside_a_tool_request_or_in_a_bad_stop_is_not_shown(self):
        request = use_tools(("s", "search_city", {"query": "goa"}))
        request["output"]["message"]["content"].insert(0, {"text": ADVERSARIAL[0]})
        result = run(FakeGate(priced(35000)), model=FakeModel(request, answer("Done.")))
        self.assertNotIn("secured", result.answer)
        with self.assertLogs("trips.agent.loop"):
            result = run(FakeGate(priced(35000)), model=FakeModel(answer("Hi", "your seats are booked")))
        self.assertNotIn("your seats", result.answer)
        self.assertIn("did not finish", result.answer)

    def test_ask_user_asks_only_the_fixed_questions(self):
        model = FakeModel(
            use_tools(
                ("a", "ask_user", {"topic": "start_date", "question": ADVERSARIAL[0]}),
                ("b", "ask_user", {"topic": "start_date"}),
                ("c", "ask_user", {"topic": ADVERSARIAL[1]}),
                ("d", "ask_user", {"topic": ["budget"]}),
                ("e", "ask_user", {}),
                ("f", "ask_user", "budget"),
            ),
            answer("Done."),
        )
        gate = FakeGate()
        result = run(gate, model=model, requirements=None)
        self.assertEqual(result.answer.count("Please tell me:"), 1)
        self.assertIn("Please tell me: What date does the trip start (YYYY-MM-DD)?", result.answer)
        self.assertNotIn("secured", result.answer)
        self.assertNotIn("verified", result.answer)
        self.assertEqual([a["status"] for a in tool_answers(model)], ["success"] * 2 + ["error"] * 4)
        self.assertEqual(gate.calls, [])

    def test_does_not_ask_again_for_what_the_gate_already_accepted(self):
        for topic in ("origin", "start_date", "travelers", "budget"):
            model = FakeModel(use_tools(("a", "ask_user", {"topic": topic})), answer("Done."))
            result = run(FakeGate(priced(35000)), model=model)
            self.assertNotIn("Please tell me:", result.answer)
            self.assertEqual(tool_answers(model)[0]["status"], "error")
            model = FakeModel(use_tools(("a", "ask_user", {"topic": topic})), answer("Done."))
            self.assertIn("Please tell me:", run(FakeGate(FAILED), model=model).answer)

    def test_every_topic_has_a_question_and_the_model_is_offered_them(self):
        for topic in ASK_TOPICS:
            model = FakeModel(use_tools(("a", "ask_user", {"topic": topic})), answer("Done."))
            self.assertIn("Please tell me:", run(FakeGate(), model=model, requirements=None).answer)
        spec = next(t["toolSpec"] for t in TOOL_CONFIG["tools"] if t["toolSpec"]["name"] == "ask_user")
        self.assertEqual(spec["inputSchema"]["json"]["properties"]["topic"]["enum"], list(ASK_TOPICS))

    def test_an_unsupported_constraint_is_not_asked_for_as_if_it_could_be_given(self):
        result = run(FakeGate(priced(35000)), requirements={**WANTED, "max_hotel_rate": 2000})
        self.assertIn("I can't check these constraints", result.answer)
        self.assertIn("max_hotel_rate. Remove them", result.answer)
        self.assertNotIn("I still need", result.answer)
        both = run(FakeGate(priced(35000)), requirements={**without(WANTED, "budget"), "veg": True})
        self.assertIn("I still need: the total budget in rupees.", both.answer)
        self.assertIn("meets them: veg.", both.answer)


class GateDataTests(SimpleTestCase):
    """A malformed gate reply is ignored: no crash, and earlier work survives."""

    def broken_plans(self):
        good = priced(20000)
        cases = {f"no {key}": without(good, key) for key in good if key not in ("booked", "fake_changes")}
        for part in ("legs", "stays"):
            for key in good[part][0]:
                cases[f"{part} without {key}"] = {**good, part: [without(good[part][0], key)]}
        leg, stay = good["legs"][0], good["stays"][0]
        cases.update({
            "legs = 5": {**good, "legs": 5},
            "legs empty": {**good, "legs": []},
            'stays = ["x"]': {**good, "stays": ["x"]},
            "fare_notice a list": {**good, "fare_notice": ["x"]},
            "route a number": {**good, "route": 5},
            "origin a dict": {**good, "origin_code": {}},
            "leg date a number": {**good, "legs": [{**leg, "date": 1}]},
            "stay city a list": {**good, "stays": [{**stay, "city": ["x"]}]},
            "leg total negative": {**good, "legs": [{**leg, "total": -1}]},
            "leg total true": {**good, "legs": [{**leg, "total": True}]},
            "room total text": {**good, "stays": [{**stay, "room_total": "100"}]},
            "no nights": {**good, "stays": [{**stay, "nights": 0}]},
        })
        for label, total in {"negative": -5, "zero": 0, "true": True, "text": "20000", "fraction": 1.5,
                             "nan": float("nan"), "null": None}.items():
            cases[f"total {label}"] = {**good, "total": total}
        return cases

    def test_a_malformed_plan_is_never_used(self):
        for label, broken in self.broken_plans().items():
            with self.subTest(label):
                broken = {**broken, "fake_changes": []}
                gate = FakeGate()
                gate.queue = [priced(45000), broken]
                gate.run_tool = self.summarised(gate)
                result = run(gate, attempts=1)
                self.assertEqual((result.status, result.plan["total"], result.proposals), ("over_budget", 45000, []))
                self.assertIn("1 plan(s) failed validation", result.answer)
                self.assertIn("Ride 45000", result.answer)
                alone = FakeGate()
                alone.queue = [broken]
                alone.run_tool = self.summarised(alone)
                result = run(alone, attempts=0)
                self.assertEqual((result.status, result.plan, result.original), ("failed", None, None))

    def summarised(self, gate):
        """FakeGate reads item["total"]; a plan without one still has to be returned."""
        original = gate.run_tool

        def run_tool_(name, arguments):
            if name == "plan_trip":
                return ToolResult({"ok": True}, plan=gate.queue.pop(0)) if len(gate.queue) else FAILED
            if name == "check_budget":
                return ToolResult(check(45000))
            return original(name, arguments)

        return run_tool_

    def test_a_malformed_budget_check_confirms_nothing(self):
        good = check(35000)
        cases = {f"no {key}": without(good, key) for key in good}
        cases.update({
            "content a list": ["x"],
            "costs a list": {**good, "costs": ["x"]},
            "cost unknown": {**good, "costs": {"<b>": 1}},
            "cost text": {**good, "costs": {"hotel": "1"}},
            "cost negative": {**good, "costs": {"hotel": -1}},
            "over_by negative": {**good, "over_by": -1},
            "total true": {**good, "total": True},
            "fits text": {**good, "fits_budget": "yes"},
            "fits but over": {**good, "over_by": 5},
            "over but by nothing": {**good, "fits_budget": False},
        })
        for label, content in cases.items():
            with self.subTest(label):
                gate = FakeGate(priced(35000), check=ToolResult(content))
                expected = self.assertLogs("trips.agent.loop") if label == "content a list" else nullcontext()
                with expected:
                    result = run(gate)
                self.assertEqual((result.status, result.plan, result.original, result.proposals),
                                 ("failed", None, None, []))
                self.assertNotIn("within your", result.answer)

    def test_a_tool_that_returns_something_else_is_a_failed_call(self):
        for label, reply in {"none": None, "a dict": {}, "content a list": ToolResult(["x"])}.items():
            with self.subTest(label):
                gate = FakeGate(priced(35000))
                real = gate.run_tool
                gate.run_tool = lambda name, args: reply if name == "check_budget" else real(name, args)
                with self.assertLogs("trips.agent.loop"):
                    result = run(gate)
                self.assertEqual((result.status, result.plan), ("failed", None))

    def test_a_malformed_comparison_uses_nothing(self):
        good = {"changes": [], "saves": 0, "costs_more": 0}
        change = {"field": "destinations", "from": "a", "to": "b"}
        cases = {
            'changes = ["x"]': {**good, "changes": ["x"]},
            "changes not a list": {**good, "changes": 5},
            "no changes": without(good, "changes"),
            "no saves": without(good, "saves"),
            "negative saves": {**good, "saves": -1},
            "costs_more text": {**good, "costs_more": "1"},
            "unknown field": {**good, "changes": [{**change, "field": "your seats are booked"}]},
            "field a list": {**good, "changes": [{**change, "field": ["x"]}]},
            "change without to": {**good, "changes": [without(change, "to")]},
        }
        for label, content in cases.items():
            with self.subTest(label):
                def compare(requirements, plan, original, content=content):
                    return ToolResult(content if plan["total"] == 30000 else good)

                result = run(FakeGate(priced(45000), priced(30000)), compare=compare)
                self.assertEqual((result.status, result.plan["total"], result.proposals), ("over_budget", 45000, []))
                self.assertNotIn("booked and", result.answer)
                self.assertNotIn("30,000", result.answer)

    def test_later_failures_leave_the_priced_plans_and_their_notices(self):
        later = {
            "gate error": FAILED,
            "error text is not text": ToolResult({"error": ["x"]}, is_error=True),
            "no plan": ToolResult({}),
            "plan is junk": ToolResult({}, plan=["x"]),
        }
        for label, reply in later.items():
            with self.subTest(label):
                gate = FakeGate(priced(45000), priced(38000, REORDER, fare_notice="Revised notice."))
                real, seen = gate.run_tool, []

                def flaky(name, arguments, reply=reply):
                    if name == "plan_trip":
                        seen.append(name)
                        if len(seen) == 3:
                            return reply
                    return real(name, arguments)

                gate.run_tool = flaky
                result = run(gate, attempts=2)
                self.assertEqual((result.status, result.plan["total"]), ("within_budget", 38000))
                self.assertIn("Revised notice.", result.answer)
                self.assertIn("Ride 38000", result.answer)


class OutcomeTests(SimpleTestCase):
    """Status, plans and words must agree."""

    def assert_failed(self, result):
        self.assertEqual((result.status, result.plan, result.original, result.comparison, result.proposals),
                         ("failed", None, None, None, []))
        self.assertIn("no plan is offered", result.answer)
        self.assertNotIn("estimated ₹", result.answer)
        self.assertNotIn("Itinerary:", result.answer)

    def test_a_costlier_alternative_over_budget_needs_no_approval(self):
        result = run(FakeGate(priced(45000), priced(47000, ["destinations"])))
        self.assertEqual((result.status, result.plan["total"]), ("over_budget", 45000))
        self.assertEqual([p["fits_budget"] for p in result.proposals], [False])
        self.assertNotIn("An alternative fits your budget", result.answer)

    def test_a_cheaper_alternative_still_over_budget_needs_no_approval(self):
        result = run(FakeGate(priced(45000), priced(42000, ["destinations"])))
        self.assertEqual(result.status, "over_budget")

    def test_an_alternative_within_budget_awaits_approval(self):
        result = run(FakeGate(priced(45000), priced(30000, ["destinations"])))
        self.assertEqual((result.status, result.plan["total"]), ("needs_approval", 45000))
        self.assertEqual([p["fits_budget"] for p in result.proposals], [True])
        self.assertIn("An alternative fits your budget, but only if you approve", result.answer)

    def test_a_failed_budget_check_with_one_option_is_a_failure(self):
        self.assert_failed(run(FakeGate(priced(35000), check=FAILED)))

    def test_a_failed_budget_check_with_no_options_is_a_failure(self):
        for first in (FAILED, priced(35000, valid=False), {**priced(35000), "booked": False}):
            with self.subTest(first=getattr(first, "content", "plan")):
                self.assert_failed(run(FakeGate(first)))

    def test_an_alternative_that_could_not_be_checked_is_not_offered(self):
        def selective(name, arguments):
            if name == "check_budget" and arguments.get("origin") != "Delhi":
                return FAILED
            return real(name, arguments)

        gate = FakeGate(priced(45000), priced(30000, ["destinations"]))
        real, gate.run_tool = gate.run_tool, selective
        result = run(gate)
        self.assertEqual((result.status, result.proposals), ("over_budget", []))
        self.assertIn("1 trip(s) could not be budget-checked", result.answer)
        self.assertNotIn("30,000", result.answer)

    def test_an_unconfirmed_request_fails_even_when_an_alternative_would_fit(self):
        def selective(name, arguments):
            if name == "check_budget" and arguments["origin"] == "Delhi":
                return FAILED
            return real(name, arguments)

        gate = FakeGate(priced(35000), priced(30000, ["destinations"]))
        real, gate.run_tool = gate.run_tool, selective
        result = run(gate)
        self.assert_failed(result)
        self.assertNotIn("30,000", result.answer)

    def test_no_route_with_only_over_budget_alternatives_is_not_priced(self):
        result = run(FakeGate(NO_ROUTE, priced(47000, ["destinations"])))
        self.assertEqual((result.status, result.plan), ("not_priced", None))
        self.assertIn("could not be priced: no route to Goa", result.answer)


class ItineraryTests(SimpleTestCase):
    def test_lists_the_rides_and_stays_of_the_accepted_plan(self):
        result = run(FakeGate(priced(45000), priced(38000, REORDER)))
        for line in ("- 2026-12-10: Ride 38000, Delhi to Jaipur, ₹1,000 (sample)",
                     "- Hotel 38000, Jaipur, from 2026-12-10 for 2 night(s), ₹2,000 before tax (sample)"):
            self.assertIn(line, result.answer)
        self.assertNotIn("Ride 45000", result.answer)
        self.assertNotIn("Hotel 45000", result.answer)


class PricingArgumentTests(SimpleTestCase):
    def sent(self, arguments, name="plan_trip", requirements=WANTED):
        gate = FakeGate(*[priced(45000)] * 3)
        model = FakeModel(use_tools(("a", name, arguments)), answer("Done."))
        run(gate, model=model, requirements=requirements)
        return [args for _, args in gate.calls], tool_answers(model)[0]

    def test_no_spelling_of_budget_overrides_the_users(self):
        for name in ("plan_trip", "check_budget"):
            for extra in ({"BUDGET": 90000}, {"Budget": 90000}, {"budget ": 90000},
                          {"budget": 90000, "BUDGET": 90000}, {"Stops": [], "TRAVELERS": 1, "max": 1}):
                with self.subTest(name=name, extra=extra):
                    calls, _ = self.sent({**WANTED, "origin": "o", **extra}, name)
                    model_call = next(args for args in calls if args["origin"] == "o")
                    self.assertEqual(model_call, {**WANTED, "origin": "o"})

    def test_extra_keys_in_a_stop_are_dropped(self):
        stops = [{"city": "Jaipur", "nights": 2, "Nights": 9, "rate": 1}]
        calls, _ = self.sent({"origin": "o", "stops": stops})
        self.assertEqual(calls[1]["stops"], [{"city": "Jaipur", "nights": 2}])

    def test_search_city_gets_only_its_own_fields(self):
        calls, _ = self.sent({"query": "goa", "limit": 2, "budget": 1}, "search_city")
        self.assertIn({"query": "goa", "limit": 2}, calls)

    def test_a_plan_that_breaks_a_known_requirement_is_not_priced(self):
        cases = {
            "travellers": ({"travelers": 1}, "travelers is 1 but the user requires 2"),
            "date": ({"start_date": "2026-12-11"}, "start_date is 2026-12-11"),
            "text budget type": ({"travelers": "2"}, "travelers has the wrong type"),
            "nights": ({"stops": [{"city": "Jaipur", "nights": 0}]}, "each stop needs"),
            "stops": ({"stops": "Jaipur"}, "each stop needs"),
            "not an object": ("x", "must be an object"),
        }
        for label, (arguments, reason) in cases.items():
            with self.subTest(label):
                calls, reply = self.sent(arguments)
                self.assertEqual(sum(args.get("origin") == "Delhi" for args in calls), len(calls))
                self.assertEqual(reply["status"], "error")
                self.assertIn(reason, reply["content"][0]["json"]["error"])

    def test_the_model_cannot_call_the_comparison(self):
        model = FakeModel(use_tools(("a", "compare_plans", {"plan": {}})), answer("Done."))
        seen = []

        def guarded(name, arguments):
            seen.append((name, arguments))
            return run_tool(name, arguments)

        result = run_agent("Plan it", model, guarded)
        self.assertEqual(seen, [("compare_plans", {})])
        self.assertEqual(tool_answers(model)[0]["status"], "error")
        self.assertIn("unknown tool", tool_answers(model)[0]["content"][0]["json"]["error"])
        self.assertIsNone(result.plan)

    def test_the_model_is_told_how_its_plan_differs(self):
        gate = FakeGate(priced(45000), priced(30000, ["destinations"]))
        model = FakeModel(*tries(1), answer("Done."))
        run(gate, model=model)
        told = tool_answers(model)[0]["content"][0]["json"]
        self.assertEqual(told["comparison"]["changes"], [{"field": "destinations", "from": "a", "to": "b"}])
        self.assertIs(told["needs_user_approval"], True)

    def test_requirements_stay_authoritative_across_replans(self):
        gate = FakeGate(*[priced(45000)] * 4)
        requirements = copy.deepcopy(WANTED)
        run(gate, requirements=requirements)
        self.assertEqual(requirements, WANTED)
        self.assertEqual({args["budget"] for _, args in gate.calls}, {BUDGET})
