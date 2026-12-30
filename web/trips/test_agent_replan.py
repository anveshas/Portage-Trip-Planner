"""Requirements, replanning and the final answer, with stand-in gate tools."""

from django.test import SimpleTestCase

from trips.agent.fake import FakeModel, answer, use_tools
from trips.agent.loop import MAX_MODEL_CALLS, AgentError, run_agent
from trips.agent.replan import MAX_REPLAN_ATTEMPTS, MAX_TOOL_CALLS
from trips.agent.requirements import parse
from trips.agent.tools import ToolResult

BUDGET = 40000
NOTICE = "Rides marked sample are not confirmed tickets."
WANTED = {
    "origin": "Delhi", "start_date": "2026-12-10", "travelers": 2, "budget": BUDGET,
    "stops": [{"city": "Jaipur", "nights": 2}, {"city": "Goa", "nights": 2}],
}


def priced(total, changes=(), trip=None, **extra):
    """A booked plan as the gate would return it. fake_changes is what compare will report."""
    return {
        "booked": True, "valid": True, "total": total, "budget": BUDGET, "fits_budget": total <= BUDGET,
        "travelers": 2, "origin_code": "DEL", "route": f"route {trip or total}", "fare_notice": NOTICE,
        "legs": [{"date": "2026-12-10", "carrier": f"Ride {total}", "from_name": "Delhi", "to_name": "Jaipur",
                  "source": "sample", "total": 1000}],
        "stays": [{"city": str(trip or total), "city_name": "Jaipur", "name": f"Hotel {total}", "nights": 2,
                   "check_in": "2026-12-10", "room_total": 2000, "source": "sample"}],
        "fake_changes": list(changes), **extra,
    }


NO_ROUTE = {"booked": False, "valid": False, "total": 0, "fits_budget": False, "adjustment": "no route to Goa",
            "fare_notice": "No ride was booked."}
FAILED = ToolResult({"error": "unknown city"}, is_error=True)
REORDER = ["city_order"]


class FakeGate:
    """plan_trip returns the queued plans, the first being the code's own pricing of the request."""

    def __init__(self, *plans, check=None):
        self.queue = list(plans)
        self.check_override = check
        self.by_arguments = []
        self.calls = []

    def run_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if name == "plan_trip":
            item = self.queue.pop(0)
            if isinstance(item, ToolResult):
                return item
            self.by_arguments.append((arguments, item))
            return ToolResult({"total": item["total"]}, plan=item)
        if name != "check_budget":
            return ToolResult({})
        if self.check_override is not None:
            return self.check_override
        plan = next((plan for seen, plan in self.by_arguments if seen == arguments), None)
        if plan is None:
            return ToolResult({"error": "unknown"}, is_error=True)
        over = max(plan["total"] - arguments["budget"], 0)
        return ToolResult({
            "booked": True, "total": plan["total"], "fits_budget": over == 0, "over_by": over,
            "costs": {"transport": 9000, "hotel": 20000, "meals": 0},
        })

    def compare(self, requirements, plan, original):
        saves = max(original["total"] - plan["total"], 0) if original else 0
        return ToolResult({
            "saves": saves, "costs_more": 0, "adds_destinations": plan.get("adds", False),
            "changes": [{"field": field, "from": "a", "to": "b"} for field in plan["fake_changes"]],
        })


def tries(count):
    """A model that calls plan_trip count times, each with different arguments."""
    return [use_tools((f"t{n}", "plan_trip", {"origin": f"o{n}", "budget": BUDGET})) for n in range(count)]


def run(gate, attempts=None, text="Done.", requirements=WANTED, model=None, compare=None):
    attempts = len(gate.queue) - 1 if attempts is None else attempts
    model = model or FakeModel(*tries(attempts), answer(text))
    return run_agent("Plan it", model, gate.run_tool, compare or gate.compare, requirements)


def tool_answers(model):
    return [block["toolResult"] for message in model.calls[-1]["messages"][2::2] for block in message["content"]]


class RequirementTests(SimpleTestCase):
    def test_the_requested_trip_is_priced_before_the_model_is_asked(self):
        gate = FakeGate(priced(35000))
        model = FakeModel(answer("Done."))
        result = run(gate, model=model)
        self.assertEqual(gate.calls[0], ("plan_trip", WANTED))
        self.assertEqual((result.status, result.plan["total"], result.original["total"]), ("within_budget", 35000, 35000))
        context = model.calls[0]["messages"][0]["content"]
        self.assertEqual(context[0], {"text": "Plan it"})
        self.assertIn('"trip_as_requested": {"total": 35000}', context[1]["text"])

    def test_a_changed_trip_is_never_the_request(self):
        for label, field in {"dropped city": "destinations", "fewer travellers": "travelers",
                             "other dates": "start_date", "fewer nights": "total_nights"}.items():
            with self.subTest(label):
                gate = FakeGate(NO_ROUTE, priced(18000, [field]))
                result = run(gate)
                self.assertEqual((result.plan, result.original, result.status), (None, None, "needs_approval"))
                self.assertEqual(len(result.proposals), 1)
                self.assertNotIn("Trip as requested", result.answer)
                self.assertIn("could not be priced: no route to Goa", result.answer)
                self.assertIn("None is accepted; each needs your approval", result.answer)

    def test_the_users_budget_replaces_the_models(self):
        gate = FakeGate(priced(50000), priced(45000, ["destinations"]))
        model = FakeModel(
            use_tools(("a", "plan_trip", {"budget": 90000, "origin": "o1"})),
            use_tools(("b", "check_budget", {"budget": 90000, "origin": "o1"})),
            answer("Done."),
        )
        result = run(gate, model=model)
        self.assertEqual({arguments["budget"] for _, arguments in gate.calls}, {BUDGET})
        self.assertNotIn("90,000", result.answer)

    def test_a_first_call_that_changes_requirements_in_a_batch_is_only_offered(self):
        gate = FakeGate(priced(50000), priced(18000, ["destinations"]), priced(50000))
        model = FakeModel(
            use_tools(("a", "plan_trip", {"origin": "o1"}), ("b", "plan_trip", {"origin": "o2"})), answer("Done."),
        )
        result = run(gate, model=model)
        self.assertEqual((result.original["total"], result.plan["total"]), (50000, 50000))
        self.assertEqual([p["plan"]["total"] for p in result.proposals], [18000])

    def test_without_requirements_nothing_is_accepted(self):
        bad = {
            "none": None,
            "empty": {},
            "not an object": "Jaipur",
            "no budget": {key: value for key, value in WANTED.items() if key != "budget"},
            "budget as text": {**WANTED, "budget": "40000"},
            "travellers is true": {**WANTED, "travelers": True},
            "impossible date": {**WANTED, "start_date": "2026-02-30"},
            "no nights": {**WANTED, "stops": [{"city": "Jaipur"}]},
            "no cities": {**WANTED, "stops": []},
            "blank origin": {**WANTED, "origin": " "},
            "unknown constraint": {**WANTED, "max_hotel_rate": 2000},
        }
        for label, requirements in bad.items():
            with self.subTest(label):
                self.assertIsNone(parse(requirements)[0])
                gate = FakeGate(priced(18000))
                result = run(gate, attempts=1, requirements=requirements, text="Which dates?")
                self.assertEqual((result.plan, result.original, result.status), (None, None, "needs_details"))
                expected = "I can't check these constraints" if label == "unknown constraint" else "I still need"
                self.assertIn(expected, result.answer)
                self.assertNotIn("Which dates?", result.answer)
                self.assertIn("not checked against your request, so none is accepted", result.answer)
                self.assertNotIn("within your", result.answer)

    def test_complete_requirements_parse(self):
        wanted, problems = parse({**WANTED, "fixed_order": True})
        self.assertEqual((wanted.stops, wanted.fixed_order, problems), ((("Jaipur", 2), ("Goa", 2)), True, []))
        self.assertEqual(wanted.arguments(), WANTED)
        self.assertEqual(parse(wanted), (wanted, []))


class AcceptanceTests(SimpleTestCase):
    def test_a_trip_that_fits_is_not_reordered(self):
        result = run(FakeGate(priced(35000), priced(30000, REORDER)))
        self.assertEqual((result.plan["total"], result.status), (35000, "within_budget"))
        self.assertEqual([p["plan"]["total"] for p in result.proposals], [30000])

    def test_an_over_budget_trip_may_be_reordered(self):
        result = run(FakeGate(priced(45000), priced(39000, REORDER), priced(38000, REORDER), priced(39500, REORDER)))
        self.assertEqual((result.plan["total"], result.original["total"], result.status), (38000, 45000, "within_budget"))
        self.assertIn("estimated ₹45,000, ₹5,000 over your ₹40,000 budget", result.answer)
        self.assertIn("Saves ₹7,000", result.answer)
        self.assertIn("Largest costs: hotel ₹20,000, transport ₹9,000.", result.answer)

    def test_a_reorder_that_costs_more_is_not_used(self):
        result = run(FakeGate(priced(45000), priced(47000, REORDER)))
        self.assertEqual((result.plan["total"], result.status), (45000, "over_budget"))
        self.assertIn("Remaining shortfall: ₹5,000.", result.answer)

    def test_a_fixed_order_is_never_reordered(self):
        result = run(FakeGate(priced(45000), priced(38000, REORDER)), requirements={**WANTED, "fixed_order": True})
        self.assertEqual((result.plan["total"], result.status), (45000, "needs_approval"))

    def test_a_reorder_is_used_when_the_requested_order_has_no_route(self):
        result = run(FakeGate(NO_ROUTE, priced(38000, REORDER)))
        self.assertEqual((result.plan["total"], result.status), (38000, "within_budget"))
        self.assertIn("different order", result.answer)

    def test_a_reorder_is_not_used_when_the_request_could_not_be_checked(self):
        result = run(FakeGate(FAILED, priced(38000, REORDER)))
        self.assertIsNone(result.plan)

    def test_a_trip_to_places_not_asked_for_is_never_used_or_offered(self):
        for changes, extra in ((["origin"], {}), (["destinations"], {"adds": True}),
                               (["destinations", "nights_per_city"], {"adds": True})):
            with self.subTest(changes):
                result = run(FakeGate(priced(45000), priced(20000, changes, **extra)))
                self.assertEqual((result.plan["total"], result.status, result.proposals), (45000, "over_budget", []))
                self.assertIn("1 trip(s) from another starting point or to cities you did not ask for", result.answer)
                self.assertNotIn("route 20000", result.answer)

    def test_a_comparison_that_does_not_say_is_treated_as_outside(self):
        def silent(requirements, plan, original):
            changes = [{"field": "destinations", "from": "a", "to": "b"}] if original else []
            return ToolResult({"changes": changes, "saves": 0, "costs_more": 0})

        result = run(FakeGate(priced(45000), priced(20000)), compare=silent)
        self.assertEqual(result.proposals, [])

    def test_nights_and_destinations_changed_together_are_both_reported(self):
        result = run(FakeGate(priced(45000), priced(30000, ["destinations", "nights_per_city"])))
        self.assertEqual(result.plan["total"], 45000)
        self.assertIn("destinations: a → b; nights per city: a → b", result.answer)

    def test_a_plan_that_fails_validation_is_never_used_or_offered(self):
        for changes in (REORDER, ["destinations"], []):
            with self.subTest(changes):
                result = run(FakeGate(priced(45000), priced(20000, changes, valid=False)))
                self.assertEqual((result.plan["total"], result.proposals), (45000, []))
                self.assertIn("1 plan(s) failed validation", result.answer)
                self.assertNotIn("No cheaper option", result.answer)

    def test_an_invalid_requested_trip_is_reported_as_failed(self):
        result = run(FakeGate(priced(30000, valid=False)))
        self.assertEqual((result.plan, result.status), (None, "failed"))

    def test_an_unbooked_result_is_never_the_requested_trip(self):
        result = run(FakeGate({**priced(35000), "booked": False}))
        self.assertEqual((result.plan, result.original), (None, None))
        self.assertNotIn("Trip as requested", result.answer)

    def test_a_failed_call_keeps_the_latest_valid_plan(self):
        result = run(FakeGate(priced(45000), priced(38000, REORDER), FAILED))
        self.assertEqual((result.plan["total"], result.replan_attempts), (38000, 2))

    def test_a_failed_comparison_is_not_reported_as_no_alternative(self):
        def broken(requirements, plan, original):
            if plan["total"] == 30000:
                raise KeyError("boom")
            return ToolResult({"changes": [], "saves": 0, "costs_more": 0})

        with self.assertLogs("trips.agent.loop"):
            result = run(FakeGate(priced(45000), priced(30000)), compare=broken)
        self.assertEqual((result.plan["total"], result.status), (45000, "over_budget"))
        self.assertIn("1 priced plan(s) could not be checked", result.answer)
        self.assertNotIn("No cheaper option", result.answer)
        self.assertNotIn("30,000", result.answer)

    def test_a_trip_that_could_not_be_checked_is_not_accepted(self):
        def down(requirements, plan, original):
            return ToolResult({"error": "down"}, is_error=True)

        result = run(FakeGate(priced(35000)), compare=down)
        self.assertEqual((result.plan, result.status), (None, "failed"))
        self.assertIn("could not be checked", result.answer)

    def test_a_new_price_for_the_same_trip_is_shown(self):
        result = run(FakeGate(priced(35000, trip="x"), priced(36000, trip="x")))
        self.assertEqual(result.plan["total"], 36000)
        self.assertIn("Latest price for the same trip: ₹36,000, within your ₹40,000 budget", result.answer)

    def test_says_how_hard_it_looked(self):
        self.assertIn("No other version of the trip was tried.", run(FakeGate(priced(45000))).answer)
        self.assertIn("in 1 replanning attempt(s)", run(FakeGate(priced(45000), FAILED)).answer)

    def test_the_same_alternative_is_listed_once(self):
        cheaper = priced(30000, ["destinations"], trip="x")
        result = run(FakeGate(priced(45000), cheaper, dict(cheaper), dict(cheaper)))
        self.assertEqual(len(result.proposals), 1)
        self.assertEqual(result.answer.count("route x: estimated"), 1)

    def test_the_original_plan_and_every_fare_notice_survive(self):
        original = priced(45000, fare_notice="Original notice.")
        revised = priced(38000, REORDER, fare_notice="Revised notice.")
        other = priced(20000, ["destinations"], fare_notice="Alternative notice.")
        result = run(FakeGate(original, revised, other))
        self.assertIs(result.original, original)
        for notice in ("Original notice.", "Revised notice.", "Alternative notice.",
                       "Nothing has been booked or reserved."):
            self.assertIn(notice, result.answer)


class FinalAnswerTests(SimpleTestCase):
    CLAIM = "Your trip is booked and fits your budget at ₹12,345. Shall I confirm the booking?"

    def test_a_budget_check_alone_cannot_carry_a_claim(self):
        model = FakeModel(use_tools(("a", "check_budget", {"origin": "o1"})), answer(self.CLAIM))
        result = run_agent("Plan it", model, FakeGate().run_tool)
        self.assertEqual((result.status, result.plan), ("needs_details", None))
        self.assertNotIn("12,345", result.answer)
        self.assertNotIn("is booked", result.answer)
        self.assertNotIn("Shall I confirm", result.answer)
        self.assertIn("Nothing has been booked or reserved.", result.answer)
        self.assertEqual(result.model_answer, self.CLAIM)

    def test_no_route_cannot_carry_a_claim(self):
        result = run(FakeGate(NO_ROUTE), text=self.CLAIM)
        self.assertEqual((result.status, result.plan), ("not_priced", None))
        self.assertNotIn("12,345", result.answer)
        self.assertNotIn("is booked", result.answer)
        self.assertIn("could not be priced: no route to Goa", result.answer)
        self.assertIn("No ride was booked.", result.answer)

    def test_a_planner_outage_is_not_described_in_technical_terms(self):
        down = ToolResult({"error": "<urlopen error refused>"}, is_error=True, internal=True)
        result = run(FakeGate(down))
        self.assertEqual(result.status, "failed")
        self.assertIn("the planner is unavailable", result.answer)
        self.assertNotIn("urlopen", result.answer)

    def test_a_fit_is_claimed_only_when_the_budget_check_confirms_it(self):
        def check(total, fits, over_by, booked=True):
            return ToolResult(
                {"booked": booked, "total": total, "fits_budget": fits, "over_by": over_by, "costs": {}}
            )

        cases = {
            "check failed": FAILED,
            "total differs": check(39000, True, 0),
            "not booked": check(35000, True, 0, booked=False),
            "says over": check(35000, False, 1),
        }
        for label, reply in cases.items():
            with self.subTest(label):
                result = run(FakeGate(priced(35000), check=reply))
                self.assertNotIn("within your", result.answer)
                self.assertNotEqual(result.status, "within_budget")
        lying = check(45000, True, 0)
        self.assertNotIn("within your", run(FakeGate(priced(45000), check=lying)).answer)


class LimitTests(SimpleTestCase):
    def test_a_model_failure_keeps_the_planning_work(self):
        def unreachable():
            raise ConnectionError("secret host")

        class Down(FakeModel):
            def converse(self, *args):
                return super().converse(*args) if self._responses else unreachable()

        endings = {
            "cut off": FakeModel(*tries(1), answer("The total is", "max_tokens")),
            "unreadable": FakeModel(*tries(1), {}),
            "unreachable": Down(*tries(1)),
        }
        for label, model in endings.items():
            with self.subTest(label), self.assertLogs("trips.agent.loop"):
                result = run(FakeGate(priced(45000), priced(38000, REORDER)), model=model)
                self.assertEqual((result.plan["total"], result.status), (38000, "within_budget"))
                self.assertIn("did not finish", result.answer)
                self.assertTrue(result.stopped)
                self.assertNotIn("secret host", result.answer)

    def test_the_model_call_limit_keeps_the_planning_work(self):
        model = FakeModel(*[use_tools(("s", "search_city", {}))] * MAX_MODEL_CALLS)
        with self.assertLogs("trips.agent.loop"):
            result = run(FakeGate(priced(35000)), model=model)
        self.assertEqual((result.plan["total"], len(model.calls)), (35000, MAX_MODEL_CALLS))
        self.assertIn("still asking for tools", result.stopped)

    def test_there_is_room_for_every_replan_with_a_budget_check(self):
        rounds = [use_tools(("s", "search_city", {})), use_tools(("s", "search_city", {}))]
        for n in range(MAX_REPLAN_ATTEMPTS):
            rounds += [use_tools(("p", "plan_trip", {"origin": f"o{n}"})), use_tools(("c", "check_budget", {"origin": f"o{n}"}))]
        rounds += [use_tools(("p", "plan_trip", {})), use_tools(("c", "check_budget", {}))]
        result = run(FakeGate(*[priced(45000)] * 4), model=FakeModel(*rounds, answer("Done.")))
        self.assertEqual(result.stopped, "")

    def test_with_nothing_to_keep_a_failure_still_raises(self):
        with self.assertRaises(AgentError):
            run_agent("Plan it", FakeModel({}), FakeGate().run_tool)

    def test_one_reply_cannot_pass_the_replanning_limit(self):
        for requirements in (WANTED, None):
            with self.subTest(requirements=requirements is not None):
                gate = FakeGate(*[priced(45000)] * 12)
                model = FakeModel(use_tools(*[(f"t{n}", "plan_trip", {"origin": f"o{n}"}) for n in range(10)]), answer("Done."))
                result = run(gate, model=model, requirements=requirements)
                ran = sum(name == "plan_trip" for name, _ in gate.calls)
                self.assertEqual(ran, MAX_REPLAN_ATTEMPTS + (requirements is not None))
                self.assertEqual(result.replan_attempts, MAX_REPLAN_ATTEMPTS)
                self.assertEqual([a["status"] for a in tool_answers(model)].count("error"), 10 - MAX_REPLAN_ATTEMPTS)

    def test_one_reply_cannot_pass_the_tool_call_limit(self):
        gate = FakeGate()
        model = FakeModel(use_tools(*[(f"s{n}", "search_city", {}) for n in range(50)]), answer("Done."))
        run(gate, attempts=0, model=model, requirements=None)
        self.assertEqual(len(gate.calls), MAX_TOOL_CALLS)
