"""Which plan may be accepted, and which are only alternatives.

The model proposes. This module decides, against requirements it got from the
caller: it prices the requested trip itself, judges every other plan by what the
gate says it changes, and accepts only what a budget check confirms.
"""

from dataclasses import dataclass, field, replace

from trips.agent import gate_data
from trips.agent.tools import ASK_TOPICS, ToolResult

MAX_REPLAN_ATTEMPTS = 3  # plan_trip calls the model may make
MAX_TOOL_CALLS = 20  # all tool calls the model may make


@dataclass
class Candidate:
    plan: dict
    arguments: dict
    comparison: dict | None  # None when there are no requirements to compare with


@dataclass
class Priced:
    """A candidate whose budget check succeeded."""

    candidate: Candidate
    check: dict

    @property
    def plan(self):
        return self.candidate.plan

    @property
    def fits(self):
        return self.check["fits_budget"]


@dataclass
class Decision:
    status: str
    original: Priced | None = None  # the trip exactly as requested
    chosen: Priced | None = None  # the plan that keeps the requirements
    offered: list = field(default_factory=list)  # alternatives needing approval
    unconfirmed: int = 0  # distinct trips whose budget check failed


def _trip(plan):
    """What makes two plans the same trip."""
    stays = tuple((stay["city"], stay["nights"], stay["check_in"]) for stay in plan["stays"])
    return (plan["origin_code"], plan["travelers"], stays)


class Replanner:
    def __init__(self, requirements, run_tool, compare):
        self.requirements = requirements
        self._run_tool = run_tool
        self._compare = compare
        self.requested = None  # the gate's answer for exactly what was asked
        self.matching = []  # plans that change nothing
        self.reordered = []  # plans that change only the city order
        self.changed = []  # plans that change anything else
        self.unchecked = []  # plans with no requirements to check them against
        self.asked = []  # topics the model wants the user asked about
        self.attempts = 0
        self.tool_calls = 0
        self.uncompared = 0
        self.rejected = 0
        self.outside = 0  # trips from another origin or to cities not asked for

    # Pricing.

    def price_request(self):
        """Price the requested trip before the model has a say."""
        if self.requirements is None:
            return
        arguments = self.requirements.arguments()
        self.requested = self._run_tool("plan_trip", arguments)
        if not self.requested.is_error:
            self._judge(self.requested.plan, arguments)

    def call(self, name, arguments):
        """Run one of the model's tool calls, if the limits and requirements allow it."""
        self.tool_calls += 1
        if self.tool_calls > MAX_TOOL_CALLS:
            return _refused(f"the limit of {MAX_TOOL_CALLS} tool calls is used up; answer now")
        if name == "plan_trip":
            if self.attempts >= MAX_REPLAN_ATTEMPTS:
                return _refused(f"the limit of {MAX_REPLAN_ATTEMPTS} replanning attempts is used up; answer now")
            self.attempts += 1
        if name not in ("plan_trip", "check_budget", "search_city", "ask_user"):
            return self._run_tool(name, {})  # an unknown tool gets nothing the model sent
        if not isinstance(arguments, dict):
            return _refused("the tool input must be an object")
        if name == "ask_user":
            return self._ask(arguments.get("topic"))
        arguments = gate_data.allowed_arguments(name, arguments)
        if name == "search_city":
            return self._run_tool(name, arguments)
        if self.requirements is not None:
            arguments["budget"] = self.requirements.budget  # the user's, whatever the model sent
        reason = gate_data.refusal(arguments, self.requirements)
        if reason:
            return _refused(f"not priced: {reason}")
        outcome = self._run_tool(name, arguments)
        if name != "plan_trip" or outcome.is_error or outcome.plan is None:
            return outcome
        verdict = self._judge(outcome.plan, arguments)
        return replace(outcome, content={**outcome.content, **verdict}) if verdict else outcome

    def _ask(self, topic):
        if not isinstance(topic, str) or topic not in ASK_TOPICS:
            return _refused(f"topic must be one of: {', '.join(ASK_TOPICS)}")
        understood = self.requirements is not None and not self.requested.is_error
        if understood and topic in ("origin", "start_date", "travelers", "budget"):
            return _refused(f"the user already gave the {topic}")
        if topic not in self.asked:
            self.asked.append(topic)
        return ToolResult({"recorded": topic})

    def _judge(self, plan, arguments):
        """File a plan_trip result, and return what the model should be told about it."""
        if gate_data.no_route(plan):
            return {}
        if not gate_data.booked_plan(plan) or plan["valid"] is not True:
            self.rejected += 1
            return {"rejected": "this plan is incomplete or fails the schedule checks, so it cannot be used"}
        if self.requirements is None:
            self.unchecked.append(Candidate(plan, arguments, None))
            return {}
        original = self.requested.plan if self.requested.plan is not plan and self._request_is_booked() else None
        compared = self._compare(self.requirements.arguments(), plan, original)
        if compared.is_error or not gate_data.comparison(compared.content):
            self.uncompared += 1
            return {"comparison_error": "this plan could not be checked against the request, so it was not used"}
        if gate_data.outside_request(compared.content):
            self.outside += 1
            return {"rejected": "this trip starts elsewhere or visits a city the user did not ask for, so it "
                                "cannot be used; keep the origin and choose only from the requested cities"}
        candidate = Candidate(plan, arguments, compared.content)
        changed = {change["field"] for change in compared.content["changes"]}
        if not changed:
            self.matching.append(candidate)
        elif changed == {"city_order"}:
            self.reordered.append(candidate)
        else:
            self.changed.append(candidate)
        return {"comparison": compared.content, "needs_user_approval": bool(changed - {"city_order"})}

    def _request_is_booked(self):
        outcome = self.requested
        return not outcome.is_error and gate_data.booked_plan(outcome.plan) and outcome.plan["valid"] is True

    @property
    def has_work(self):
        """Whether there is anything worth keeping if the model stops badly."""
        return self.requirements is not None or bool(self.unchecked) or bool(self.asked)

    # Deciding.

    def decide(self, check):
        """Choose the plan and the status. check(arguments) returns check_budget's content."""
        if self.requirements is None:
            return Decision("needs_details")
        budget = self.requirements.budget

        def price(candidate):
            reply = check(candidate.arguments)
            total = candidate.plan["total"]
            confirmed = (
                gate_data.budget_check(reply) and reply["total"] == total
                and reply["over_by"] == max(total - budget, 0)
            )
            return Priced(candidate, reply) if confirmed else None

        results = [[(c, price(c)) for c in group] for group in (self.matching, self.reordered, self.changed)]
        matching, reordered, changed = ([p for _, p in group if p] for group in results)
        unconfirmed = {_trip(c.plan) for group in results for c, p in group if p is None}
        no_route = not self.requested.is_error and gate_data.no_route(self.requested.plan)
        original = next((p for p in matching if p.plan is self.requested.plan), None)

        # As in step 1, a later plan for the same trip replaces an earlier one.
        same = matching[-1] if matching else None
        chosen = same
        # Another city order only when the requested one is over budget or has no route.
        may_reorder = not same.fits if same else no_route
        if may_reorder and not self.requirements.fixed_order:
            better = [p for p in reordered if same is None or p.plan["total"] < same.plan["total"]]
            chosen = min(better, key=lambda p: p.plan["total"]) if better else same

        seen = {_trip(p.plan) for p in [chosen, *matching] if p}
        offered = []
        for priced in reordered + changed:
            if _trip(priced.plan) not in seen:
                seen.add(_trip(priced.plan))
                offered.append(priced)
        unconfirmed -= seen

        # The request was priced but nothing for it could be confirmed.
        request_failed = chosen is None and (self._request_is_booked() or self.matching)
        if chosen and chosen.fits:
            status = "within_budget"
        elif request_failed:
            status = "failed"
        elif any(p.fits for p in offered):
            status = "needs_approval"
        elif chosen:
            status = "over_budget"
        elif no_route and not unconfirmed:
            status = "not_priced"
        else:
            status = "failed"
        if status == "failed":
            offered = []  # a failed run presents no plan at all
        return Decision(status, original, chosen, offered, len(unconfirmed))


def _refused(reason):
    return ToolResult({"error": reason}, is_error=True)
