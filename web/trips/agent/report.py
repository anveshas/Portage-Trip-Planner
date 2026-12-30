"""The final answer, written entirely by code from checked facts.

No text the model wrote appears in it. The model can only choose which of the
fixed questions below is asked.
"""

QUESTIONS = {
    "origin": "Which city do you start from?",
    "start_date": "What date does the trip start (YYYY-MM-DD)?",
    "travelers": "How many people are travelling?",
    "budget": "What is the total budget for the whole group, in rupees?",
    "cities_and_nights": "Which cities do you want to stay in, and how many nights in each?",
    "city_in_region": "You named a state or region. Which city or town in it do you mean?",
    "city_order": "Do the cities have to be visited in the order you gave?",
}


def _inr(amount):
    return f"₹{amount:,}"


def _difference(comparison):
    if comparison["saves"]:
        return f" Saves {_inr(comparison['saves'])} on the trip you asked for."
    if comparison["costs_more"]:
        return f" Costs {_inr(comparison['costs_more'])} more than the trip you asked for."
    return ""


def _changes(comparison):
    return "; ".join(
        f"{change['field'].replace('_', ' ')}: {change['from']} → {change['to']}" for change in comparison["changes"]
    )


def _itinerary(plan):
    rides = [
        f"- {leg['date']}: {leg['carrier']}, {leg['from_name']} to {leg['to_name']}, "
        f"{_inr(leg['total'])} ({leg['source']})"
        for leg in plan["legs"]
    ]
    stays = [
        f"- {stay['name']}, {stay['city_name']}, from {stay['check_in']} for {stay['nights']} night(s), "
        f"{_inr(stay['room_total'])} before tax ({stay['source']})"
        for stay in plan["stays"]
    ]
    return rides + stays


class Report:
    def __init__(self, replanner, decision, retrieval=None):
        self.retrieval = retrieval
        self.replanner = replanner
        self.decision = decision
        self.lines = []

    def build(self, problems=(), stopped=False):
        if stopped:
            self.lines.append("The assistant did not finish. What the planner had already worked out follows.")
        if self.replanner.requirements is None:
            self._without_requirements(problems)
        else:
            self._with_requirements()
        self.lines += [f"Please tell me: {QUESTIONS[topic]}" for topic in self.replanner.asked]
        self.lines.append("Nothing has been booked or reserved. Prices are sample data or estimates, not confirmed fares.")
        decision = self.decision
        shown = [decision.original, decision.chosen, *decision.offered]
        notices = [priced.plan["fare_notice"] for priced in shown if priced]
        notices += [candidate.plan["fare_notice"] for candidate in self.replanner.unchecked]
        outcome = self.replanner.requested
        if outcome is not None and not outcome.is_error and decision.chosen is None:
            notice = outcome.plan.get("fare_notice") if isinstance(outcome.plan, dict) else None
            notices.append(notice if isinstance(notice, str) else "")
        self.lines += dict.fromkeys(notice for notice in notices if notice)
        self._sources()
        return "\n".join(self.lines)

    def _sources(self):
        """Name what was quoted. The notes' own words are shown apart from this answer."""
        found = self.retrieval
        if found is None or found.status == "off":
            return
        if found.status == "unavailable":
            self.lines.append("Destination notes could not be searched, so no destination advice is given.")
            return
        if found.status == "empty":
            self.lines.append("The destination note index is empty, so no destination advice is given.")
            return
        if found.notes:
            self.lines.append(
                "Sources for the destination notes (quoted, not checked by Portage, not part of the price):"
            )
            self.lines += [
                f"[{note['ref']}] {note['title']}, {note['heading']} ({note['license']}): {note['url']}"
                for note in found.notes
            ]
        if found.without:
            self.lines.append(f"No relevant destination notes for: {', '.join(found.without)}.")

    def _without_requirements(self, problems):
        missing = [p for p in problems if not p.startswith("unsupported:")]
        unsupported = [p.removeprefix("unsupported:") for p in problems if p.startswith("unsupported:")]
        if missing:
            self.lines.append("I can't confirm any trip as yours yet. I still need: " + "; ".join(missing) + ".")
        if unsupported:
            self.lines.append(
                "I can't check these constraints, so I can't promise a plan meets them: "
                + ", ".join(unsupported) + ". Remove them to continue, and check them yourself."
            )
        if self.replanner.unchecked:
            self.lines.append("Trips priced but not checked against your request, so none is accepted:")
            self.lines += [
                f"- {c.plan['route']}: estimated {_inr(c.plan['total'])}" for c in self.replanner.unchecked
            ]

    def _words(self, priced):
        budget = _inr(self.replanner.requirements.budget)
        if priced.fits:
            return f"within your {budget} budget (confirmed by a budget check)"
        return f"{_inr(priced.check['over_by'])} over your {budget} budget"

    def _with_requirements(self):
        replanner, decision = self.replanner, self.decision
        wanted = replanner.requirements
        stops = ", ".join(f"{city} {nights} night(s)" for city, nights in wanted.stops)
        self.lines.append(
            f"Your request: from {wanted.origin} on {wanted.start_date}, {wanted.travelers} traveller(s), "
            f"{stops}, budget {_inr(wanted.budget)}."
        )
        original, chosen = decision.original, decision.chosen
        if original:
            self.lines.append(
                f"Trip as requested: estimated {_inr(original.plan['total'])}, {self._words(original)}."
            )
            if not original.fits:
                largest = sorted(
                    (item for item in original.check["costs"].items() if item[1]), key=lambda item: -item[1]
                )[:3]
                if largest:
                    text = ", ".join(f"{name.replace('_', ' ')} {_inr(amount)}" for name, amount in largest)
                    self.lines.append(f"Largest costs: {text}.")
        else:
            self.lines.append(self._why_no_original())

        if chosen:
            if chosen.candidate.comparison["changes"]:
                self.lines.append(
                    f"Same cities and nights in a different order: estimated {_inr(chosen.plan['total'])}, "
                    f"{self._words(chosen)}.{_difference(chosen.candidate.comparison)} "
                    f"Changes: {_changes(chosen.candidate.comparison)}."
                )
            elif original is None or chosen.plan["total"] != original.plan["total"]:
                self.lines.append(f"Latest price for the same trip: {_inr(chosen.plan['total'])}, {self._words(chosen)}.")
            if not chosen.fits:
                self.lines.append(
                    f"Remaining shortfall: {_inr(chosen.check['over_by'])}. This is the cheapest result found that "
                    "keeps your requirements, not proof that none is cheaper."
                )
            self.lines.append("Itinerary:")
            self.lines += _itinerary(chosen.plan)

        if decision.status == "needs_approval":
            self.lines.append("An alternative fits your budget, but only if you approve its changes.")
        if decision.offered:
            self.lines.append("Alternatives that change your requirements. None is accepted; each needs your approval:")
            self.lines += [
                f"- {p.plan['route']}: estimated {_inr(p.plan['total'])}, {self._words(p)}."
                f"{_difference(p.candidate.comparison)} Changes: {_changes(p.candidate.comparison)}."
                for p in decision.offered
            ]
        if decision.status == "failed":
            self.lines.append("Planning or validation failed, so no plan is offered.")

        if decision.unconfirmed:
            self.lines.append(f"{decision.unconfirmed} trip(s) could not be budget-checked and are not offered.")
        if replanner.uncompared:
            self.lines.append(f"{replanner.uncompared} priced plan(s) could not be checked against your request and were not used.")
        if replanner.rejected:
            self.lines.append(f"{replanner.rejected} plan(s) failed validation and were not used.")
        if replanner.outside:
            self.lines.append(
                f"{replanner.outside} trip(s) from another starting point or to cities you did not ask for were not used."
            )
        failures = decision.unconfirmed or replanner.uncompared or replanner.rejected
        if decision.status == "over_budget" and not decision.offered and not failures:
            self.lines.append(
                f"No cheaper option was found in {replanner.attempts} replanning attempt(s)."
                if replanner.attempts else "No other version of the trip was tried."
            )

    def _why_no_original(self):
        outcome = self.replanner.requested
        if outcome.is_error:
            error = outcome.content.get("error")
            if outcome.internal or not isinstance(error, str):
                return "The trip you asked for could not be priced: the planner is unavailable."
            return f"The trip you asked for could not be priced: {error}."
        if isinstance(outcome.plan, dict) and outcome.plan.get("booked") is False:
            reason = outcome.plan.get("adjustment")
            if isinstance(reason, str) and reason:
                return f"The trip you asked for could not be priced: {reason}"
        return "The planner's answer for your trip could not be verified, so it is not used."
