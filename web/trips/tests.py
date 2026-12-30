import copy
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.test import Client, TestCase, override_settings

from trips.agent.fake import FakeModel, answer, use_tools
from trips.agent.loop import run_agent
from trips.agent.tools import run_tool
from trips.models import Itinerary, Trip
from trips.narrative import audit, narrate
from trips.templatetags.portage import gap, inr, share_of, stamp, total_nights


# The golden trips leave on 2026-12-10. Classes that post that date through the
# web layer fix "today" before it, so they do not expire with the calendar.
GOLDEN_TODAY = date(2026, 12, 1)


class FrozenToday:
    def setUp(self):
        patcher = mock.patch("trips.dates.today", return_value=GOLDEN_TODAY)
        patcher.start()
        self.addCleanup(patcher.stop)
        cache.clear()  # the API's request count
        super().setUp()


class NarrativeTests(TestCase):
    def plan(self):
        return {
            "route": "Delhi → Jaipur → Delhi",
            "budget": 80000,
            "total": 18935,
            "fits_budget": True,
            "valid": True,
            "train_note": "Trains are not booked. Check IRCTC.",
            "rules": {"meal_per_traveler_night": 700, "local_per_traveler_city": 500},
            "legs": [
                {
                    "carrier": "RedBus",
                    "id": "RB101",
                    "from_name": "Delhi",
                    "to_name": "Jaipur",
                    "date": "2026-12-10",
                    "total": 1700,
                    "per_person": 850,
                    "source": "sample",
                }
            ],
            "stays": [
                {
                    "name": "Station Inn",
                    "city_name": "Jaipur",
                    "nights": 2,
                    "room_total": 3600,
                    "nightly": 1800,
                    "tax_rate": 12,
                    "tax": 432,
                    "source": "sample",
                }
            ],
            "lines": [
                {"kind": "meals", "label": "Meals, ₹700 per traveler for each night away", "amount": 2800, "source": "estimated"},
                {"kind": "local", "label": "Local transport, ₹500 per traveler in each city", "amount": 1000, "source": "estimated"},
                {"kind": "contingency", "label": "Contingency, 8% of the other booked costs", "amount": 1403, "source": "calculated"},
            ],
            "alternatives": [{"per_person": 450, "source": "manual"}],
        }

    def test_template_only_cites_plan_prices(self):
        plan = self.plan()
        text = narrate(plan)
        self.assertIn("Station Inn", text)
        self.assertIn("IRCTC", text)
        self.assertIn("The schedule checks passed.", text)
        self.assertTrue(audit(text, plan))
        self.assertFalse(audit(text + " A secret fare costs ₹99999.", plan))

    def test_missing_stays_still_narrates(self):
        plan = self.plan()
        plan["stays"] = None
        plan["fits_budget"] = False
        plan["valid"] = False
        text = narrate(plan)
        self.assertIn("No hotels were booked", text)
        self.assertIn("The schedule checks failed.", text)
        self.assertTrue(audit(text, plan))


class RunningGate:
    """Builds the gate and serves it on port 18082 for one test class."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        repo = Path(__file__).resolve().parents[2]
        binary = repo / "web" / ".gate-bin"
        subprocess.check_call(["go", "build", "-o", str(binary), "./cmd/gate"], cwd=repo / "gate")
        env = {**os.environ, "PORT": "18082"}
        env.pop("AMADEUS_CLIENT_ID", None)
        env.pop("AMADEUS_CLIENT_SECRET", None)
        cls.proc = subprocess.Popen(
            [str(binary)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 8
        while time.time() < deadline:
            try:
                with urllib.request.urlopen("http://127.0.0.1:18082/health", timeout=0.3) as response:
                    if response.status == 200:
                        break
            except Exception:
                time.sleep(0.05)
        else:
            cls.proc.kill()
            raise RuntimeError("gate failed to start")
        settings.GATE_URL = "http://127.0.0.1:18082"

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=5)
        super().tearDownClass()

class PlannerFlowTests(FrozenToday, RunningGate, TestCase):
    def test_agent_tools_reach_the_gate(self):
        trip = {
            "origin": "DEL", "start_date": "2026-12-10", "travelers": 2, "budget": 40000,
            "stops": [{"city": "JAI", "nights": 2}, {"city": "BOM", "nights": 2}],
        }
        priced = run_tool("plan_trip", trip)
        self.assertFalse(priced.is_error, priced.content)
        self.assertEqual((priced.plan["total"], priced.content["total"]), (50540, 50540))
        self.assertFalse(priced.content["fits_budget"])
        self.assertIn("Jaipur", narrate(priced.plan))
        budget = run_tool("check_budget", trip)
        self.assertEqual(budget.content["over_by"], 10540)
        found = run_tool("search_city", {"query": "udai"})
        self.assertEqual(found.content["results"][0]["label"], "Udaipur, Rajasthan")
        rejected = run_tool("plan_trip", {**trip, "travelers": 9})
        self.assertTrue(rejected.is_error)
        self.assertEqual(rejected.content, {"error": "travelers must be between 1 and 4"})

    @staticmethod
    def _agent_trip(*stops, budget=80000, travelers=2):
        return {
            "origin": "Delhi", "start_date": "2026-12-10", "travelers": travelers, "budget": budget,
            "stops": [{"city": city, "nights": nights} for city, nights in stops],
        }

    def _agent(self, wanted, *attempts, text="Done."):
        calls = [use_tools((f"t{n}", "plan_trip", trip)) for n, trip in enumerate(attempts)]
        model = FakeModel(*calls, answer(text))
        return run_agent("Plan it", model, requirements=wanted), model

    def test_agent_keeps_the_booked_plan_and_passes_on_the_fare_notice(self):
        wanted = self._agent_trip(("Jaipur", 2), ("Mumbai", 2))
        # The sample inventory has a route through Mumbai and none from Jaipur to Goa.
        result, model = self._agent(wanted, self._agent_trip(("JAI", 2), ("GOI", 2)))
        self.assertEqual((result.status, result.plan["total"], result.proposals), ("within_budget", 50540, []))
        sent = model.calls[-1]["messages"][2]["content"][0]["toolResult"]["content"][0]["json"]
        self.assertFalse(sent["booked"])
        self.assertIn("nothing here is a confirmed fare", sent["fare_notice"])
        self.assertIn("not confirmed tickets", model.calls[0]["messages"][0]["content"][1]["text"])
        self.assertIn("not confirmed tickets", result.answer)

    def test_agent_offers_a_cheaper_trip_without_applying_it(self):
        wanted = self._agent_trip(("Jaipur", 2), ("Mumbai", 2), budget=40000)
        result, _ = self._agent(wanted, self._agent_trip(("JAI", 2), budget=40000))
        self.assertEqual((result.original["total"], result.plan["total"], result.status), (50540, 50540, "needs_approval"))
        offered = result.proposals[0]
        fields = [change["field"] for change in offered["comparison"]["changes"]]
        self.assertEqual(fields, ["destinations", "total_nights", "nights_per_city"])
        self.assertIn("₹10,540 over your ₹40,000 budget", result.answer)
        self.assertIn(f"₹{offered['plan']['total']:,}, within your ₹40,000 budget", result.answer)
        self.assertIn(f"Saves ₹{offered['comparison']['saves']:,}", result.answer)

    def test_agent_never_calls_a_smaller_trip_the_request(self):
        """An unroutable request, too many travellers and a raised budget, all against the real gate."""
        unroutable = self._agent_trip(("Jaipur", 2), ("Goa", 2))
        result, _ = self._agent(unroutable, self._agent_trip(("Jaipur", 2)), text="Your trip is booked and fits.")
        self.assertEqual((result.plan, result.original, result.status), (None, None, "needs_approval"))
        self.assertNotIn("Trip as requested", result.answer)
        self.assertNotIn("is booked", result.answer)
        self.assertIn("could not be priced", result.answer)

        # Fewer travellers is not a saving the agent may propose, so it is not priced.
        six = self._agent_trip(("Jaipur", 2), travelers=6)
        result, model = self._agent(six, self._agent_trip(("Jaipur", 2), travelers=4))
        self.assertEqual((result.plan, result.original, result.proposals, result.status), (None, None, [], "failed"))
        self.assertIn("travelers must be between 1 and 4", result.answer)
        told = model.calls[-1]["messages"][2]["content"][0]["toolResult"]["content"][0]["json"]
        self.assertIn("the user requires 6", told["error"])

        tight = self._agent_trip(("Jaipur", 2), ("Mumbai", 2), budget=40000)
        result, _ = self._agent(tight, self._agent_trip(("Jaipur", 2), ("Mumbai", 2), budget=90000))
        self.assertEqual((result.plan["budget"], result.plan["fits_budget"]), (40000, False))
        self.assertNotIn("90,000", result.answer)

        result, _ = self._agent(unroutable)
        self.assertEqual((result.status, result.plan), ("not_priced", None))

    def test_agent_handles_a_city_visited_twice(self):
        wanted = self._agent_trip(("Jaipur", 1), ("Udaipur", 1), ("Jaipur", 2), budget=200000)
        swapped = self._agent_trip(("Jaipur", 2), ("Udaipur", 1), ("Jaipur", 1), budget=200000)
        result, _ = self._agent(wanted, swapped)
        self.assertEqual((result.status, len(result.plan["stays"])), ("within_budget", 3))
        self.assertEqual([stay["nights"] for stay in result.plan["stays"]], [1, 1, 2])
        changes = [change["field"] for change in result.proposals[0]["comparison"]["changes"]]
        self.assertEqual(changes, ["nights_per_city"])
        for stay in result.plan["stays"]:
            self.assertIn(f"from {stay['check_in']} for {stay['nights']} night(s)", result.answer)

    def test_page_plans_india_trip_inside_budget(self):
        response = self.client.post(
            "/",
            {
                "origin": "DEL",
                "stop1_city": "JAI",
                "stop1_nights": 2,
                "stop2_city": "BOM",
                "stop2_nights": 2,
                "start_date": "2026-12-10",
                "travelers": 2,
                "budget": 80000,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Station Inn")
        self.assertContains(response, "Bandra Rooms")
        self.assertContains(response, "RB101")
        self.assertContains(response, "50540")
        self.assertContains(response, "fits the budget")
        self.assertContains(response, "The schedule checks passed.")
        self.assertContains(response, "IRCTC")
        self.assertContains(response, "not confirmed tickets")
        text = response.context["trip"].itinerary.narrative
        self.assertNotIn("₹99999", text)

    def test_tight_budget_still_shows_the_full_cost(self):
        response = self.client.post(
            "/",
            {
                "origin": "DEL",
                "stop1_city": "JAI",
                "stop1_nights": 2,
                "stop2_city": "BOM",
                "stop2_nights": 2,
                "start_date": "2026-12-10",
                "travelers": 2,
                "budget": 40000,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "fits")
        self.assertContains(response, "35891")
        self.assertContains(response, "50540")
        self.assertContains(response, "Bandra Rooms")
        self.assertContains(response, "not confirmed tickets")
        self.assertContains(response, "last city")
        self.assertNotContains(response, "Station Inn")

    def test_api_rejects_a_stop_in_the_origin_city(self):
        response = self.client.post(
            "/api/v1/plan",
            data='{"origin":"DEL","start_date":"2026-12-10","travelers":2,"budget":80000,"stops":[{"city":"DEL","nights":2}]}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)

    def test_goa_explains_the_connection(self):
        response = self.client.post(
            "/",
            {
                "origin": "DEL",
                "stop1_city": "GOI",
                "stop1_nights": 2,
                "stop2_city": "",
                "stop2_nights": 2,
                "start_date": "2026-12-10",
                "travelers": 2,
                "budget": 80000,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Mumbai")
        self.assertContains(response, "6E102")
        self.assertContains(response, "6E330")
        self.assertContains(response, "another departure date")
        self.assertContains(response, "not confirmed tickets")


# ---------------------------------------------------------------------------
# Page and API regression tests.
#
# These drive the real views, URLs, middleware (including CSRF), models and the
# trips/home.html template. Only the HTTP boundary to the Go gate,
# trips.views.plan_trip, is replaced, with plans shaped like the gate's
# plan.Result JSON, so no planner process is needed. Builders return a fresh
# dict on every call so a test cannot leak changes into another.
# ---------------------------------------------------------------------------

RETRIEVED = "2026-12-27T10:00:00+05:30"
EXPIRES = "2026-12-28T10:00:00+05:30"

FORM = {
    "origin": "DEL", "start_date": "2026-12-10", "travelers": "2", "budget": "80000",
    "stop1_city": "JAI", "stop1_nights": "2", "stop2_city": "BOM", "stop2_nights": "2",
}

FORM_FIELDS = ("origin", "start_date", "stop1_city", "stop1_nights", "stop2_city", "stop2_nights", "travelers", "budget")


def _provenance(source, provider, quote, expires=EXPIRES):
    return {"source": source, "data_status": source, "provider": provider, "quote": quote,
            "currency": "INR", "retrieved_at": RETRIEVED, "expires_at": expires}


def _sample(quote):
    return _provenance("sample", "Portage sample inventory", quote)


def _leg(ride, carrier, mode, origin, origin_name, dest, dest_name, date, depart, arrive, per_person, travelers=2):
    return {
        "id": ride, "carrier": carrier, "mode": mode, "from": origin, "from_name": origin_name,
        "to": dest, "to_name": dest_name, "date": date,
        "depart": f"{date}T{depart}:00+05:30", "arrive": f"{date}T{arrive}:00+05:30",
        "from_station": origin, "to_station": dest, "per_person": per_person, "total": per_person * travelers,
        "why": f"cheapest same-day {mode} that clears the transfer buffer, sample fare",
        **_sample("sample fare, not a confirmed ticket"),
    }


def _stay(name, city, city_name, area, check_in, check_out, nights, nightly):
    room_total = nightly * nights
    return {
        "city": city, "city_name": city_name, "hotel_id": city.lower(), "name": name, "area": area,
        "check_in": check_in, "check_out": check_out, "nights": nights, "rooms": 1, "nightly": nightly,
        "room_total": room_total, "tax_rate": 12, "tax": (room_total * 12 + 50) // 100,
        **_sample("sample rate, not a confirmed reservation"),
    }


def _plan(legs, stays, budget, travelers=2):
    """Price the legs and stays with the gate's documented rules (WORKFLOW.md)."""
    lines = []
    for leg in legs:
        lines.append({"kind": leg["mode"], "label": f"{leg['carrier']} {leg['id']} {leg['from_name']} to {leg['to_name']}",
                      "amount": leg["total"], "counted": True, **_sample("sample fare, not a confirmed ticket")})
    for stay in stays:
        lines.append({"kind": "hotel", "label": f"{stay['name']} for {stay['check_in']}", "amount": stay["room_total"],
                      "counted": True, **_sample("sample rate, not a confirmed reservation")})
        lines.append({"kind": "tax", "label": f"Hotel tax, 12% of {stay['name']}", "amount": stay["tax"], "counted": True,
                      **_provenance("calculated", "Portage cost rules", "calculated from the booked lines", "")})
    nights = sum(stay["nights"] for stay in stays)
    lines.append({"kind": "meals", "label": "Meals, ₹700 per traveler for each night away", "amount": 700 * travelers * nights,
                  "counted": True, **_provenance("estimated", "Portage cost rules", "estimate, not a receipt", "")})
    lines.append({"kind": "local", "label": "Local transport, ₹500 per traveler in each city", "amount": 500 * travelers * len(stays),
                  "counted": True, **_provenance("estimated", "Portage cost rules", "estimate, not a receipt", "")})
    subtotal = sum(line["amount"] for line in lines)
    contingency = (subtotal * 8 + 50) // 100
    lines.append({"kind": "contingency", "label": "Contingency, 8% of the other booked costs", "amount": contingency,
                  "counted": True, **_provenance("calculated", "Portage cost rules", "calculated from the booked lines", "")})
    total = subtotal + contingency
    word = "inside" if total <= budget else "over"
    steps = [{"agent": "transport", "action": f"chose {leg['carrier']} {leg['id']}",
              "detail": f"{leg['why']} Group total ₹{leg['total']}."} for leg in legs]
    steps.append({"agent": "budget", "action": "added the booked lines", "detail": f"₹{total} is {word} the ₹{budget} budget."})
    steps.append({"agent": "validate", "action": "passed",
                  "detail": "transfer buffers, hotel nights, date order, and the line-item total all match"})
    return {
        "origin_code": "DEL", "origin": "Delhi", "currency": "INR",
        "route": " → ".join(["Delhi"] + [stay["city_name"] for stay in stays] + ["Delhi"]),
        "budget": budget, "total": total, "requested_total": total, "minimum_budget": total,
        "fits_budget": total <= budget, "valid": True, "booked": True, "adjusted": False, "adjustment": "",
        "fare_notice": f"Rides marked sample are from the Portage development inventory, retrieved at {RETRIEVED}. They are not confirmed tickets.",
        "retrieved_at": RETRIEVED, "travelers": travelers, "legs": legs, "stays": stays, "lines": lines,
        "alternatives": [{"from": "DEL", "to": "JAI", "label": "IRCTC Delhi to Jaipur", "per_person": 450, "source": "manual",
                          "reason": "check IRCTC; this estimate is not a live fare and is not booked"}],
        "reductions": [], "issues": [], "steps": steps,
        "train_note": "Trains are not booked. Check IRCTC for live availability. Sample estimates are listed with the other options and are not part of the total.",
        "rules": {"meal_per_traveler_night": 700, "local_per_traveler_city": 500, "contingency_percent": 8},
        "report": {"validation_passed": True, "fits_budget": total <= budget, "line_count": len(lines), "live": 0,
                   "sample": len(legs) + len(stays), "estimated": 2, "calculated": len(stays) + 1, "manual": 1, "api_failures": 0},
    }


def default_plan():
    """Delhi → Jaipur 2n → Mumbai 2n → Delhi for 2 at ₹80,000: the documented ₹50,540 trip."""
    return _plan(
        [_leg("RB101", "RedBus", "bus", "DEL", "Delhi", "JAI", "Jaipur", "2026-12-10", "06:30", "12:45", 850),
         _leg("6E440", "IndiGo", "flight", "JAI", "Jaipur", "BOM", "Mumbai", "2026-12-12", "16:30", "18:20", 6800),
         _leg("6E880", "IndiGo", "flight", "BOM", "Mumbai", "DEL", "Delhi", "2026-12-14", "20:30", "22:40", 5900)],
        [_stay("Station Inn", "JAI", "Jaipur", "Sindhi Camp", "2026-12-10", "2026-12-12", 2, 1800),
         _stay("Bandra Rooms", "BOM", "Mumbai", "Bandra", "2026-12-12", "2026-12-14", 2, 3600)],
        80000,
    )


def tight_plan():
    """The ₹40,000 request: the gate replans to Mumbai for 1 night at ₹35,891."""
    plan = _plan(
        [_leg("6E102", "IndiGo", "flight", "DEL", "Delhi", "BOM", "Mumbai", "2026-12-10", "07:00", "09:10", 7500),
         _leg("6E880", "IndiGo", "flight", "BOM", "Mumbai", "DEL", "Delhi", "2026-12-11", "20:30", "22:40", 5900)],
        [_stay("Bandra Rooms", "BOM", "Mumbai", "Bandra", "2026-12-10", "2026-12-11", 1, 3600)],
        40000,
    )
    plan.update(
        requested_total=50540, adjusted=True,
        adjustment=(f"The trip you asked for is ₹50540, which is over the ₹40000 budget. The best plan that fits keeps "
                    f"Mumbai for 1 night at ₹{plan['total']}. Best means the most requested cities, then a plan that still "
                    "includes the last city, then the most nights, then the lower cost."),
        reductions=[
            {"label": "Jaipur for 1 night and Mumbai for 1 night", "total": 40984, "fits": False, "saves": 9556},
            {"label": "Jaipur for 2 nights", "total": 18935, "fits": True, "saves": 31605},
            {"label": "Mumbai for 1 night", "total": plan["total"], "fits": True, "saves": 50540 - plan["total"]},
        ],
    )
    return plan


def goa_plan():
    """Delhi → Goa has no direct ride, so the gate connects through Mumbai the same day."""
    plan = _plan(
        [_leg("6E102", "IndiGo", "flight", "DEL", "Delhi", "BOM", "Mumbai", "2026-12-10", "07:00", "09:10", 7500),
         _leg("6E330", "IndiGo", "flight", "BOM", "Mumbai", "GOI", "Goa", "2026-12-10", "11:00", "12:15", 3900),
         _leg("6E331", "IndiGo", "flight", "GOI", "Goa", "DEL", "Delhi", "2026-12-12", "18:00", "20:30", 6100)],
        [_stay("Panaji Stay", "GOI", "Goa", "Panaji", "2026-12-10", "2026-12-12", 2, 3000)],
        80000,
    )
    note = ("Sample fares are the same on every date, so another departure date does not add a direct Delhi to Goa ride. "
            "A different date only helps when a live search returns one.")
    plan.update(adjusted=True, recovery={
        "reason": "No direct same-day flight or bus from Delhi to Goa.", "date_note": note,
        "suggestions": [{"label": "Connect through Mumbai on the same day", "detail": "IndiGo 6E102, then IndiGo 6E330",
                         "total": plan["total"], "fits": True}],
    })
    plan["adjustment"] = f"{plan['recovery']['reason']} Connect through Mumbai on the same day. {note}"
    return plan


def unbooked_plan():
    """Shaped like the gate's explainMiss: nothing booked, every amount and count zero."""
    note = "Sample fares are the same on every date, so another departure date does not add a direct Goa to Jaipur ride."
    return {
        "origin_code": "DEL", "origin": "Delhi", "route": "Delhi → Goa → Jaipur → Delhi", "currency": "INR",
        "budget": 80000, "total": 0, "requested_total": 0, "minimum_budget": 0,
        "fits_budget": False, "valid": False, "booked": False, "adjusted": True,
        "adjustment": f"no same-day flight or bus from Goa to Jaipur {note}",
        "fare_notice": "No ride was booked, so nothing here is a confirmed fare.", "retrieved_at": RETRIEVED,
        "travelers": 2, "legs": [], "stays": [], "lines": [], "alternatives": [], "reductions": [], "issues": [],
        "steps": [{"agent": "transport", "action": "found no direct ride", "detail": "no same-day flight or bus from Goa to Jaipur"}],
        "recovery": {"reason": "no same-day flight or bus from Goa to Jaipur.", "date_note": note,
                     "suggestions": [{"label": "Another date", "detail": note, "fits": False}]},
        "train_note": "Trains are not booked. Check IRCTC for live availability.",
        "rules": {"meal_per_traveler_night": 0, "local_per_traveler_city": 0},
        "report": {"validation_passed": False, "fits_budget": False, "line_count": 0, "live": 0, "sample": 0,
                   "estimated": 0, "calculated": 0, "manual": 0, "api_failures": 0},
    }


def nothing_fits_plan():
    """Over budget and no cheaper shape fits: the gate shows the cheapest version."""
    plan = default_plan()
    plan.update(budget=10000, fits_budget=False, requested_total=50540, adjusted=True,
                adjustment="No version of this trip fits ₹10000. The cheapest version is ₹50540. The trip you asked for is ₹50540.")
    return plan


def expired_plan():
    """A live leg whose quote expired, as plan.MarkFreshness marks it."""
    plan = default_plan()
    plan["legs"][0].update(source="live", data_status="expired", provider="Amadeus test",
                           quote="expired quote; the price can no longer be used without a new search")
    plan["lines"][0].update(source="live", data_status="expired", provider="Amadeus test")
    plan.update(valid=False, issues=[{"code": "quote_not_current", "detail": "RB101 is expired and cannot be treated as a bookable fare"}])
    return plan


class TemplateFilterTests(TestCase):
    """Display-only filters in trips/templatetags/portage.py must never change a value."""

    def test_inr_groups_whole_rupees_and_never_rounds(self):
        self.assertEqual(inr(50540), "50,540")
        self.assertEqual(inr("50540"), "50,540")
        self.assertEqual(inr(0), "0")
        self.assertEqual(inr(-500), "-500")
        self.assertEqual(inr(10**15), "1,000,000,000,000,000")
        self.assertEqual(inr(12.0), "12")
        self.assertEqual(inr(12.5), "12.50")
        self.assertEqual(inr(None), "")
        self.assertEqual(inr(""), "")
        self.assertEqual(inr("n/a"), "n/a")
        self.assertIs(inr(True), True)

    def test_share_of_is_always_a_valid_bar_width(self):
        self.assertEqual(share_of(50540, 80000), 63)
        self.assertEqual(share_of(0, 80000), 0)
        self.assertEqual(share_of(80000, 80000), 100)
        self.assertEqual(share_of(90000, 80000), 100)
        self.assertEqual(share_of(10**18, 1), 100)
        self.assertEqual(share_of(-5, 100), 0)
        self.assertEqual(share_of(5, 0), 0)
        self.assertEqual(share_of(5, -1), 0)
        self.assertEqual(share_of(5, None), 0)
        self.assertEqual(share_of("x", 5), 0)
        self.assertEqual(share_of(math.nan, 5), 0)
        self.assertEqual(share_of(5, math.nan), 0)

    def test_gap_and_total_nights(self):
        self.assertEqual(gap(80000, 50540), 29460)
        self.assertEqual(gap(40000, 50540), 10540)
        self.assertEqual(gap(None, 1), "")
        self.assertEqual(total_nights([{"nights": 2}, {"nights": 2}]), 4)
        self.assertEqual(total_nights(None), 0)
        self.assertEqual(total_nights([None, {"nights": "x"}, {}]), 0)

    def test_stamp_keeps_the_gate_offset_and_labels_it(self):
        self.assertEqual(stamp("2026-12-27T10:00:00+05:30"), "27 Dec 2026, 10:00 IST")
        self.assertEqual(stamp("2026-12-07T08:05:00+05:30"), "7 Dec 2026, 08:05 IST")
        self.assertEqual(stamp("2026-12-27T04:30:00Z"), "27 Dec 2026, 04:30 UTC")
        self.assertEqual(stamp("2026-12-27T04:30:00+00:00"), "27 Dec 2026, 04:30 UTC")
        self.assertEqual(stamp("2026-12-27T04:30:00-04:00"), "27 Dec 2026, 04:30 UTC-04:00")
        self.assertEqual(stamp("2026-12-27T04:30:00"), "27 Dec 2026, 04:30")
        self.assertEqual(stamp("not a time"), "not a time")
        self.assertEqual(stamp(""), "")
        self.assertEqual(stamp(None), "")


class PageRegressionTests(FrozenToday, TestCase):
    """The browser form at / with the gate call mocked."""

    def post(self, plan, data=None):
        with mock.patch("trips.views.plan_trip", return_value=plan) as gate:
            response = self.client.post("/", {**FORM, **(data or {})})
        return response, gate

    def meter_widths(self, response):
        return [int(width) for width in re.findall(r"--fill: (\d+)%", response.content.decode())]

    def test_get_renders_empty_state_and_form_contract(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Your plan will appear here")
        self.assertContains(response, 'name="csrfmiddlewaretoken"', count=1)
        self.assertContains(response, '<form method="post" id="plan-form">', count=1)
        for name in FORM_FIELDS:
            self.assertContains(response, f'name="{name}"', count=1)
        # Server HTML never disables a field; without JavaScript the form posts as before.
        tags = re.findall(r"<(?:input|select|button)\b[^>]*>", response.content.decode())
        self.assertEqual(len(tags), len(FORM_FIELDS) + 2)  # + hidden CSRF input + submit button
        self.assertEqual([tag for tag in tags if re.search(r"\sdisabled\b", tag)], [])

    def test_csrf_is_enforced_on_the_form(self):
        strict = Client(enforce_csrf_checks=True)
        with mock.patch("trips.views.plan_trip", return_value=default_plan()):
            self.assertEqual(strict.post("/", FORM).status_code, 403)
            token = strict.get("/").cookies["csrftoken"].value
            response = strict.post("/", {**FORM, "csrfmiddlewaretoken": token})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "fits the budget")

    def test_default_trip(self):
        plan = default_plan()
        response, gate = self.post(copy.deepcopy(plan))
        self.assertEqual(response.status_code, 200)
        gate.assert_called_once_with({
            "origin": "DEL", "start_date": "2026-12-10", "travelers": 2, "budget": 80000,
            "stops": [{"city": "JAI", "nights": 2}, {"city": "BOM", "nights": 2}],
        })
        for text in ("Station Inn", "Bandra Rooms", "RB101", "50540", "fits the budget", "The schedule checks passed.",
                     "IRCTC", "not confirmed tickets", "₹50,540", "Left in budget", "₹29,460", "4 nights"):
            self.assertContains(response, text)
        for element_id in ("total", "checks", "fare-notice", "narrative", "trace"):
            self.assertContains(response, f'id="{element_id}"', count=1)
        self.assertEqual(self.meter_widths(response), [63])
        # What was saved is exactly what the gate returned; rendering changes nothing.
        self.assertEqual(Itinerary.objects.get().plan, plan)
        # Every leg, stay and line keeps its currency and data status, as the original page did.
        rows = len(plan["legs"]) + len(plan["stays"]) + len(plan["lines"])
        self.assertContains(response, " · INR · ", count=rows)
        samples = sum(row["data_status"] == "sample" for row in plan["legs"] + plan["stays"] + plan["lines"])
        self.assertContains(response, 'class="status-sample">sample</b>', count=samples)
        # Timestamps: readable with their zone, raw value kept in the title.
        self.assertContains(response, f"retrieved {stamp(RETRIEVED)}", count=rows)
        self.assertContains(response, f'title="Retrieved {RETRIEVED}"', count=rows)
        self.assertContains(response, "27 Dec 2026, 10:00 IST")
        # Source counts are the gate's report, verbatim.
        for key in ("live", "sample", "estimated", "calculated", "manual"):
            self.assertContains(response, f'<span class="badge {key}">{plan["report"][key]} {key}</span>', count=1)

    def test_no_second_city_without_its_nights_field(self):
        """The page script disables stop2_nights, so it is not submitted; the view must not need it."""
        data = {**FORM, "stop2_city": ""}
        del data["stop2_nights"]
        with mock.patch("trips.views.plan_trip", return_value=default_plan()) as gate:
            response = self.client.post("/", data)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="error"')
        self.assertEqual(gate.call_args.args[0]["stops"], [{"city": "JAI", "nights": 2}])
        self.assertEqual(Trip.objects.get().stops, [{"city": "JAI", "nights": 2}])

    def test_second_city_without_nights_is_an_error_not_a_crash(self):
        data = dict(FORM)
        del data["stop2_nights"]
        with mock.patch("trips.views.plan_trip") as gate:
            response = self.client.post("/", data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="error"', count=1)
        gate.assert_not_called()
        self.assertEqual(Trip.objects.count(), 0)

    def test_tight_budget_adjusted(self):
        response, _ = self.post(tight_plan(), {"budget": "40000"})
        for text in ("fits", "35891", "50540", "Bandra Rooms", "not confirmed tickets", "last city",
                     "The plan was adjusted", "Other budgets", "You asked for", "₹50,540", "₹35,891", "₹18,935"):
            self.assertContains(response, text)
        self.assertContains(response, 'id="adjustment"', count=1)
        self.assertContains(response, '<span class="tag miss">does not fit</span>', count=1)
        self.assertNotContains(response, "Station Inn")

    def test_goa_recovery(self):
        response, _ = self.post(goa_plan(), {"stop1_city": "GOI", "stop2_city": ""})
        for text in ("Mumbai", "6E102", "6E330", "another departure date", "not confirmed tickets",
                     "How this route was recovered", "07:00 → 09:10", "11:00 → 12:15"):
            self.assertContains(response, text)
        self.assertContains(response, 'id="recovery"', count=1)

    def test_nothing_fits(self):
        response, _ = self.post(nothing_fits_plan(), {"budget": "10000"})
        for text in ("does not fit the budget", "Over budget by", "₹40,540", "No version of this trip fits", "Over budget"):
            self.assertContains(response, text)
        self.assertContains(response, 'class="meter over"', count=1)
        self.assertEqual(self.meter_widths(response), [100])

    def test_unbooked_does_not_claim_an_overspend(self):
        response, _ = self.post(unbooked_plan())
        self.assertEqual(response.status_code, 200)
        for text in ("was not booked", "Not booked", "No rides were booked.", "No hotels were booked.", "Another date"):
            self.assertContains(response, text)
        self.assertNotContains(response, "Over budget by")
        self.assertNotContains(response, "You asked for")
        self.assertNotContains(response, 'role="progressbar"')
        self.assertNotContains(response, "fits the budget")

    def test_expired_quote_is_shown_as_expired(self):
        response, _ = self.post(expired_plan())
        self.assertContains(response, '<b class="status-expired">expired</b>', count=2)
        self.assertContains(response, "expired quote; the price can no longer be used without a new search")
        self.assertContains(response, "Schedule problems")
        self.assertContains(response, "RB101 is expired and cannot be treated as a bookable fare")
        self.assertContains(response, "The schedule checks failed.")

    def test_zero_budget_plan_keeps_a_valid_bar(self):
        plan = default_plan()
        plan.update(budget=0, fits_budget=False)
        response, _ = self.post(plan, {"budget": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.meter_widths(response), [0])

    def test_sparse_plan_from_the_gate_still_renders(self):
        """Optional keys missing, nulls, and odd values must not crash the page or show "None"."""
        plan = default_plan()
        for key in ("recovery", "reductions", "issues", "alternatives", "steps", "fare_notice", "adjustment", "requested_total"):
            plan.pop(key, None)
        plan["stays"][0]["expires_at"] = ""
        plan["legs"][0]["retrieved_at"] = "not a time"
        plan["lines"][0]["amount"] = None
        response, _ = self.post(plan)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "None")
        self.assertContains(response, "retrieved not a time")
        self.assertContains(response, "Station Inn")

    def test_gate_rejection_is_shown_as_an_alert(self):
        with mock.patch("trips.views.plan_trip", side_effect=RuntimeError("each city has to be different from the one before it")):
            response = self.client.post("/", FORM)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'role="alert"', count=1)
        self.assertContains(response, 'id="error"', count=1)
        self.assertContains(response, "each city has to be different from the one before it")
        self.assertEqual(Trip.objects.count(), 0)

    def test_view_validation_still_runs_before_the_gate(self):
        with mock.patch("trips.views.plan_trip") as gate:
            response = self.client.post("/", {**FORM, "stop1_nights": "4", "stop2_nights": "4"})
        self.assertContains(response, "Choose a trip of 1 to 7 nights.")
        gate.assert_not_called()

    def test_plan_and_error_text_is_escaped(self):
        plan = default_plan()
        plan["route"] = "<script>alert('route')</script>"
        plan["legs"][0]["why"] = '<img src=x onerror="alert(1)">'
        plan["lines"][0]["source"] = 'sample" onmouseover="alert(1)'
        plan["stays"][0]["name"] = "<b>Inn</b>"
        plan["steps"][0]["detail"] = "<b>bold</b>"
        with mock.patch("trips.views.narrate", return_value="<i>narrative</i>"):
            response, _ = self.post(plan)
        html = response.content.decode()
        for raw in ("<script>alert", "<img src=x", 'onmouseover="alert', "<i>narrative</i>", "<b>bold</b>", "<b>Inn</b>"):
            self.assertNotIn(raw, html)
        self.assertIn("&lt;script&gt;alert(&#x27;route&#x27;)&lt;/script&gt;", html)
        self.assertIn("&lt;i&gt;narrative&lt;/i&gt;", html)
        self.assertIn('sample&quot; onmouseover=&quot;alert(1)', html)
        with mock.patch("trips.views.plan_trip", side_effect=RuntimeError("<b>boom</b>")):
            error = self.client.post("/", FORM)
        self.assertContains(error, "&lt;b&gt;boom&lt;/b&gt;")
        self.assertNotContains(error, "<b>boom</b>")


class PlanApiRegressionTests(FrozenToday, TestCase):
    """POST /api/v1/plan with the gate call mocked."""

    BODY = {"origin": "DEL", "start_date": "2026-12-10", "travelers": 2, "budget": 80000,
            "stops": [{"city": "JAI", "nights": 2}, {"city": "BOM", "nights": 2}]}

    def test_api_contract_unchanged(self):
        plan = default_plan()
        with mock.patch("trips.views.plan_trip", return_value=copy.deepcopy(plan)) as gate:
            response = self.client.post("/api/v1/plan", data=json.dumps(self.BODY), content_type="application/json")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(sorted(payload), ["narrative", "plan", "report", "trip_id"])
        self.assertEqual(payload["plan"], plan)
        self.assertEqual(payload["report"], plan["report"])
        self.assertEqual(payload["trip_id"], Trip.objects.get().id)
        self.assertTrue(audit(payload["narrative"], plan))
        gate.assert_called_once_with(self.BODY)

    def test_api_is_csrf_exempt_as_before(self):
        strict = Client(enforce_csrf_checks=True)
        with mock.patch("trips.views.plan_trip", return_value=default_plan()):
            response = strict.post("/api/v1/plan", data=json.dumps(self.BODY), content_type="application/json")
        self.assertEqual(response.status_code, 200)

    def test_api_errors_stay_400(self):
        with mock.patch("trips.views.plan_trip", side_effect=RuntimeError("unknown city XXX")):
            response = self.client.post("/api/v1/plan", data=json.dumps({**self.BODY, "stops": [{"city": "XXX", "nights": 1}]}),
                                        content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "unknown city XXX"})
        with mock.patch("trips.views.plan_trip") as gate:
            bad_json = self.client.post("/api/v1/plan", data="{not json", content_type="application/json")
            too_long = self.client.post("/api/v1/plan", data=json.dumps({**self.BODY, "stops": [{"city": "JAI", "nights": 4}, {"city": "BOM", "nights": 4}]}),
                                        content_type="application/json")
        self.assertEqual(bad_json.status_code, 400)
        self.assertEqual(too_long.status_code, 400)
        self.assertEqual(too_long.json(), {"error": "Choose a trip of 1 to 7 nights."})
        gate.assert_not_called()
        self.assertEqual(Trip.objects.count(), 0)


class ProductionSettingsTests(TestCase):
    """config/settings.py reads the environment when imported, so each case
    loads it in a fresh interpreter with a controlled environment."""

    PRODUCTION = {
        "DJANGO_DEBUG": "0",
        "DJANGO_SECRET_KEY": "test-" + "k" * 50,
        "DJANGO_ALLOWED_HOSTS": "portage.example.com",
        "DATABASE_URL": "postgres://portage:secret@db.example.com:5432/portage",
    }
    DUMP = (
        "import json\n"
        "from config import settings as s\n"
        "print(json.dumps({'debug': s.DEBUG, 'hosts': s.ALLOWED_HOSTS,"
        " 'origins': s.CSRF_TRUSTED_ORIGINS, 'db': s.DATABASES['default'],"
        " 'middleware': s.MIDDLEWARE,"
        " 'proxy': getattr(s, 'SECURE_PROXY_SSL_HEADER', None),"
        " 'redirect': getattr(s, 'SECURE_SSL_REDIRECT', False),"
        " 'exempt': getattr(s, 'SECURE_REDIRECT_EXEMPT', []),"
        " 'cookies': [getattr(s, 'SESSION_COOKIE_SECURE', False), getattr(s, 'CSRF_COOKIE_SECURE', False)],"
        " 'hsts': getattr(s, 'SECURE_HSTS_SECONDS', 0)}, default=str))\n"
    )

    def load(self, **env):
        clean = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("DJANGO_", "DATABASE_URL", "RENDER_"))
        }
        clean.update(env)
        return subprocess.run(
            [sys.executable, "-c", self.DUMP],
            cwd=settings.BASE_DIR,
            env=clean,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def loaded(self, **env):
        result = self.load(**env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def refused(self, message, **env):
        result = self.load(**env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ImproperlyConfigured", result.stderr)
        self.assertIn(message, result.stderr)

    def test_development_defaults_are_unchanged(self):
        config = self.loaded()
        self.assertTrue(config["debug"])
        self.assertEqual(config["hosts"], ["*"])
        self.assertEqual(config["db"]["ENGINE"], "django.db.backends.sqlite3")
        self.assertTrue(config["db"]["NAME"].endswith("db.sqlite3"))
        self.assertIsNone(config["proxy"])
        self.assertNotIn("whitenoise.middleware.WhiteNoiseMiddleware", config["middleware"])

    def test_production_refuses_a_missing_or_published_secret(self):
        env = {k: v for k, v in self.PRODUCTION.items() if k != "DJANGO_SECRET_KEY"}
        self.refused("DJANGO_SECRET_KEY", **env)
        self.refused("DJANGO_SECRET_KEY", **{**env, "DJANGO_SECRET_KEY": "dev-only-portage-secret"})
        self.refused("DJANGO_SECRET_KEY", **{**env, "DJANGO_SECRET_KEY": "  "})

    def test_production_requires_allowed_hosts(self):
        env = {k: v for k, v in self.PRODUCTION.items() if k != "DJANGO_ALLOWED_HOSTS"}
        self.refused("DJANGO_ALLOWED_HOSTS", **env)
        self.refused("DJANGO_ALLOWED_HOSTS", **env, DJANGO_ALLOWED_HOSTS=" , ")
        # On Render the platform's host name is used, never the development wildcard.
        render = self.loaded(**env, RENDER_EXTERNAL_HOSTNAME="portage.onrender.com")
        self.assertEqual(render["hosts"], ["portage.onrender.com"])
        self.assertEqual(render["origins"], ["https://portage.onrender.com"])

    def test_production_never_falls_back_to_sqlite_silently(self):
        env = {k: v for k, v in self.PRODUCTION.items() if k != "DATABASE_URL"}
        self.refused("DATABASE_URL", **env)
        self.refused("DATABASE_URL", **env, DATABASE_URL="   ")
        opted_in = self.loaded(**env, DJANGO_ALLOW_SQLITE="1")
        self.assertEqual(opted_in["db"]["ENGINE"], "django.db.backends.sqlite3")

    def test_unsupported_database_url_is_an_error_not_sqlite(self):
        self.refused("postgres://", DATABASE_URL="mysql://u:p@db.example.com/portage")
        self.refused("postgres://", DATABASE_URL="db.example.com/portage")

    def test_database_url_is_parsed_with_tls_for_remote_hosts(self):
        neon = self.loaded(**{
            **self.PRODUCTION,
            "DATABASE_URL": "postgresql://neon%40user:p%40ss%2Fw%3Ard@ep-x.ap-southeast-1.aws.neon.tech/neondb"
                            "?sslmode=verify-full&channel_binding=require",
        })["db"]
        self.assertEqual(neon["ENGINE"], "django.db.backends.postgresql")
        self.assertEqual(
            [neon["NAME"], neon["USER"], neon["PASSWORD"], neon["HOST"], neon["PORT"]],
            ["neondb", "neon@user", "p@ss/w:rd", "ep-x.ap-southeast-1.aws.neon.tech", 5432],
        )
        self.assertEqual(neon["OPTIONS"], {"sslmode": "verify-full", "channel_binding": "require"})

        remote = self.loaded(**self.PRODUCTION)["db"]
        self.assertEqual(remote["OPTIONS"], {"sslmode": "require"})
        self.assertEqual(remote["PORT"], 5432)

        # Docker Compose (host "db", DEBUG off) and loopback keep libpq's default.
        for url in ("postgres://portage:portage@db:5432/portage", "postgres://p:p@127.0.0.1:5433/portage"):
            local = self.loaded(**{**self.PRODUCTION, "DATABASE_URL": url})["db"]
            self.assertNotIn("OPTIONS", local)
        # In development nothing is added, as before.
        dev = self.loaded(DATABASE_URL=self.PRODUCTION["DATABASE_URL"])["db"]
        self.assertNotIn("OPTIONS", dev)
        self.assertEqual([dev["USER"], dev["PASSWORD"], dev["NAME"]], ["portage", "secret", "portage"])

    def test_https_behind_a_proxy_and_static_files(self):
        plain = self.loaded(**self.PRODUCTION)
        self.assertIsNone(plain["proxy"])
        self.assertFalse(plain["redirect"])
        middleware = plain["middleware"]
        self.assertEqual(
            middleware.index("whitenoise.middleware.WhiteNoiseMiddleware"),
            middleware.index("django.middleware.security.SecurityMiddleware") + 1,
        )
        https = self.loaded(**self.PRODUCTION, DJANGO_HTTPS="1")
        self.assertEqual(https["proxy"], ["HTTP_X_FORWARDED_PROTO", "https"])
        self.assertTrue(https["redirect"])
        self.assertEqual(https["cookies"], [True, True])
        self.assertEqual(https["hsts"], 31536000)
        for path in ("health", "health/ready"):
            self.assertTrue(any(re.match(pattern, path) for pattern in https["exempt"]), path)
        self.assertFalse(any(re.match(pattern, "") for pattern in https["exempt"]))
        self.assertFalse(any(re.match(pattern, "api/v1/plan") for pattern in https["exempt"]))


@override_settings(ALLOWED_HOSTS=["portage.example.com"])
class HttpsProxyCsrfTests(FrozenToday, TestCase):
    """The browser form behind a proxy that ends TLS (like Render) and forwards plain HTTP."""

    def submit(self, origins=()):
        browser = Client(enforce_csrf_checks=True, HTTP_HOST="portage.example.com")
        with override_settings(CSRF_TRUSTED_ORIGINS=list(origins)):
            token = browser.get("/").cookies["csrftoken"].value
            with mock.patch("trips.views.plan_trip", return_value=default_plan()):
                return browser.post(
                    "/",
                    {**FORM, "csrfmiddlewaretoken": token},
                    HTTP_ORIGIN="https://portage.example.com",
                    HTTP_X_FORWARDED_PROTO="https",
                )

    def test_form_is_rejected_without_proxy_settings(self):
        self.assertEqual(self.submit().status_code, 403)

    @override_settings(SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"))
    def test_form_works_when_the_proxy_header_is_trusted(self):
        response = self.submit()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "fits the budget")

    def test_form_works_with_a_trusted_origin(self):
        response = self.submit(origins=["https://portage.example.com"])
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "fits the budget")

    def test_csrf_still_rejects_other_origins(self):
        browser = Client(enforce_csrf_checks=True, HTTP_HOST="portage.example.com")
        with override_settings(SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
                               CSRF_TRUSTED_ORIGINS=["https://portage.example.com"]):
            token = browser.get("/").cookies["csrftoken"].value
            with mock.patch("trips.views.plan_trip", return_value=default_plan()) as gate:
                response = browser.post(
                    "/",
                    {**FORM, "csrfmiddlewaretoken": token},
                    HTTP_ORIGIN="https://evil.example.net",
                    HTTP_X_FORWARDED_PROTO="https",
                )
        self.assertEqual(response.status_code, 403)
        gate.assert_not_called()


@override_settings(ALLOWED_HOSTS=["portage.example.com"])
class HealthCheckHostTests(TestCase):
    """Health checkers call the container by internal address; other paths keep host validation."""

    def test_health_answers_any_host_header(self):
        for host in ("127.0.0.1:10000", "10.0.0.7", "localhost"):
            response = Client(HTTP_HOST=host).get("/health")
            self.assertEqual(response.status_code, 200, host)
            self.assertEqual(response.json(), {"status": "ok"})

    def test_ready_answers_any_host_header_and_still_checks_the_planner(self):
        internal = Client(HTTP_HOST="127.0.0.1:10000")
        with mock.patch("trips.views.healthy", return_value=True):
            self.assertEqual(internal.get("/health/ready").json(), {"status": "ok", "gate": "ok"})
        with mock.patch("trips.views.healthy", side_effect=OSError("connection refused")):
            down = internal.get("/health/ready")
        self.assertEqual(down.status_code, 503)
        self.assertEqual(down.json(), {"status": "degraded", "gate": "connection refused"})

    def test_other_paths_and_methods_still_validate_the_host(self):
        internal = Client(HTTP_HOST="127.0.0.1:10000")
        self.assertEqual(internal.get("/").status_code, 400)
        self.assertEqual(internal.get("/health/").status_code, 400)
        self.assertEqual(internal.get("/admin/login/").status_code, 400)
        self.assertEqual(internal.post("/health").status_code, 400)
        self.assertEqual(Client(HTTP_HOST="portage.example.com").get("/").status_code, 200)


# ---------------------------------------------------------------------------
# Any city or town in India (GeoNames data in the gate), up to five stops.
# ---------------------------------------------------------------------------


class CitySearchProxyTests(TestCase):
    """/api/v1/cities passes searches to the gate and returns only display fields."""

    GATE_BODY = {
        "query": "udai",
        "attribution": "City data © GeoNames (geonames.org), CC BY 4.0. Airport locations: OurAirports, public domain.",
        "results": [{
            "code": "IN-1253986", "name": "Udaipur", "label": "Udaipur, Rajasthan", "state": "Rajasthan",
            "state_kind": "state", "population": 451100, "airport": "UDR", "lat": 24.57, "lon": 73.69,
        }],
    }

    def test_search_returns_display_fields_and_attribution(self):
        with mock.patch("trips.views.search_cities", return_value=copy.deepcopy(self.GATE_BODY)) as gate:
            response = self.client.get("/api/v1/cities", {"q": "udai"})
        self.assertEqual(response.status_code, 200)
        gate.assert_called_once_with("udai")
        body = response.json()
        self.assertEqual(body["results"][0]["label"], "Udaipur, Rajasthan")
        self.assertNotIn("lat", body["results"][0])
        self.assertIn("GeoNames", body["attribution"])
        self.assertIn("max-age", response["Cache-Control"])

    def test_short_long_and_failed_searches(self):
        with mock.patch("trips.views.search_cities") as gate:
            self.assertEqual(self.client.get("/api/v1/cities", {"q": "u"}).json()["results"], [])
            self.assertEqual(self.client.get("/api/v1/cities").json()["results"], [])
            self.assertEqual(self.client.get("/api/v1/cities", {"q": "x" * 81}).status_code, 400)
        gate.assert_not_called()
        with mock.patch("trips.views.search_cities", side_effect=OSError("connection refused")):
            down = self.client.get("/api/v1/cities", {"q": "goa"})
        self.assertEqual(down.status_code, 503)
        self.assertEqual(down.json()["results"], [])
        self.assertEqual(self.client.post("/api/v1/cities", {"q": "goa"}).status_code, 405)


class CityFormTests(FrozenToday, TestCase):
    """The form takes typed names, keeps working without JavaScript, and allows up to five cities."""

    def test_page_offers_typed_cities_suggestions_and_attribution(self):
        page = self.client.get("/").content.decode()
        for name in ("origin", "stop1_city", "stop2_city"):
            self.assertRegex(page, rf'<input type="text" name="{name}"[^>]* list="city-options"')
        self.assertIn('<datalist id="city-options">', page)
        self.assertIn('<option value="Udaipur, Rajasthan"></option>', page)
        self.assertIn('value="Delhi"', page)
        self.assertIn("Up to five cities, seven nights in total.", page)
        self.assertNotIn("<select", page)
        footer = page[page.index('id="attribution"'):]
        for text in ("GeoNames", "CC BY 4.0", "https://creativecommons.org/licenses/by/4.0/", "OurAirports", "public domain",
                     "provided as is, without warranty", "keeps places in India only",
                     "not real services, timetables, fares or hotel rooms", "an airport nearby does not mean an airline flies the route"):
            self.assertIn(text, footer)

    def test_names_pass_to_the_gate_as_typed(self):
        data = {**FORM, "origin": "  New   Delhi ", "stop1_city": "Udaipur, Rajasthan", "stop2_city": "Bombay"}
        with mock.patch("trips.views.plan_trip", return_value=default_plan()) as gate:
            response = self.client.post("/", data)
        self.assertEqual(response.status_code, 200)
        sent = gate.call_args.args[0]
        self.assertEqual(sent["origin"], "New Delhi")
        self.assertEqual(sent["stops"], [{"city": "Udaipur, Rajasthan", "nights": 2}, {"city": "Bombay", "nights": 2}])
        trip = Trip.objects.get()
        self.assertEqual((trip.origin, trip.destination), ("New Delhi", "Bombay"))

    def test_five_cities_from_the_scripted_fields(self):
        data = {**FORM, "stop1_nights": "1", "stop2_nights": "1", "stop3_city": "Agra", "stop3_nights": "1",
                "stop4_city": "Udaipur, Rajasthan", "stop4_nights": "2", "stop5_city": "Goa", "stop5_nights": "1"}
        with mock.patch("trips.views.plan_trip", return_value=default_plan()) as gate:
            response = self.client.post("/", data)
        self.assertNotContains(response, 'id="error"')
        self.assertEqual([stop["city"] for stop in gate.call_args.args[0]["stops"]], ["JAI", "BOM", "Agra", "Udaipur, Rajasthan", "Goa"])

    def test_limits_are_errors_not_crashes(self):
        six = {**FORM, "stop1_nights": "1", "stop2_nights": "1"}
        for number in range(3, 7):
            six.update({f"stop{number}_city": f"City {number}", f"stop{number}_nights": "1"})
        cases = [
            (six, "Plan at most five cities."),
            ({**FORM, "stop1_city": "x" * 81}, "City names must be 80 characters or fewer."),
            ({**FORM, "origin": "   "}, "Choose where the trip starts."),
            ({**FORM, "stop3_city": "Agra", "stop3_nights": "4"}, "Choose a trip of 1 to 7 nights."),
        ]
        for data, message in cases:
            with mock.patch("trips.views.plan_trip") as gate:
                response = self.client.post("/", data)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, message)
            gate.assert_not_called()
        self.assertEqual(Trip.objects.count(), 0)

    def test_scripted_cities_come_back_after_an_error(self):
        data = {**FORM, "stop3_city": "Agra", "stop3_nights": "4"}
        response = self.client.post("/", data)
        self.assertContains(response, '<span hidden data-stop="3" data-city="Agra" data-nights="4"></span>', count=1)
        # Server HTML still has only the eight fields; extra stops are rebuilt by the script.
        tags = re.findall(r"<(?:input|select|button)\b[^>]*>", response.content.decode())
        self.assertEqual(len(tags), len(FORM_FIELDS) + 2)

    def test_api_limits(self):
        def post(stops):
            body = {"origin": "Delhi", "start_date": "2026-12-10", "travelers": 2, "budget": 80000, "stops": stops}
            return self.client.post("/api/v1/plan", data=json.dumps(body), content_type="application/json")

        with mock.patch("trips.views.plan_trip") as gate:
            six = post([{"city": f"City {n}", "nights": 1} for n in range(6)])
            not_text = post([{"city": 42, "nights": 2}])
            not_list = post({"city": "Agra"})
        for response in (six, not_text, not_list):
            self.assertEqual(response.status_code, 400)
        self.assertEqual(six.json()["error"], "Plan at most five cities.")
        gate.assert_not_called()


class IndiaCitiesLiveTests(FrozenToday, TestCase):
    """The real gate, built from source, prices any Indian city and labels every estimate."""

    PORT = 18083

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        repo = Path(__file__).resolve().parents[2]
        binary = repo / "web" / ".gate-bin"
        subprocess.check_call(["go", "build", "-o", str(binary), "./cmd/gate"], cwd=repo / "gate")
        env = {**os.environ, "PORT": str(cls.PORT)}
        env.pop("AMADEUS_CLIENT_ID", None)
        env.pop("AMADEUS_CLIENT_SECRET", None)
        cls.proc = subprocess.Popen([str(binary)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.url = f"http://127.0.0.1:{cls.PORT}"
        deadline = time.time() + 8
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(cls.url + "/health", timeout=0.3) as response:
                    if response.status == 200:
                        break
            except Exception:
                time.sleep(0.05)
        else:
            cls.proc.kill()
            raise RuntimeError("gate failed to start")
        cls.gate = override_settings(GATE_URL=cls.url)
        cls.gate.enable()

    @classmethod
    def tearDownClass(cls):
        cls.gate.disable()
        cls.proc.terminate()
        cls.proc.wait(timeout=5)
        super().tearDownClass()

    def test_default_form_by_name_is_still_50540(self):
        from trips.views import defaults

        response = self.client.post("/", defaults())
        self.assertContains(response, "₹50,540")
        self.assertContains(response, "Station Inn")
        self.assertEqual(Itinerary.objects.get().plan["total"], 50540)
        self.assertNotContains(response, "Illustrative cost only")
        self.assertNotContains(response, 'id="estimate-notice"')
        self.assertContains(response, "3 booked")

    def test_mixed_trip_labels_every_estimate(self):
        response = self.client.post("/", {**FORM, "origin": "Delhi", "stop1_city": "Udaipur, Rajasthan", "stop2_city": "Bombay"})
        self.assertNotContains(response, 'id="error"')
        plan = Itinerary.objects.get().plan
        self.assertEqual(plan["route"], "Delhi → Udaipur, Rajasthan → Mumbai → Delhi")
        self.assertTrue(plan["valid"])
        for text in ("Illustrative cost only · no airline or route checked · placeholder times",
                     "Illustrative hotel estimate in Udaipur", "Illustrative rate only · not a real hotel · cannot be booked",
                     "Bandra Rooms", "no airline, route, timetable or fare was checked", "not a real hotel, price or reservation",
                     "Illustrative estimate, not a bookable trip", "illustrative, not bookable", "cannot be booked",
                     '<span class="badge estimated">estimated</span>'):
            self.assertContains(response, text)
        self.assertContains(response, 'id="estimate-notice"', count=1)
        # An estimate has no service number: its key is never shown as one.
        for leg in plan["legs"]:
            if leg["source"] == "estimated":
                self.assertNotContains(response, f"{leg['carrier']} {leg['id']}")
                self.assertNotIn(leg["id"], Itinerary.objects.get().narrative)
        self.assertTrue(audit(Itinerary.objects.get().narrative, plan))
        estimated = [leg for leg in plan["legs"] if leg["source"] == "estimated"]
        self.assertTrue(estimated)
        self.assertTrue(all(leg["id"].startswith("EST-") and leg["data_status"] == "estimated" for leg in estimated))

    def test_five_city_trip(self):
        data = {**FORM, "origin": "Delhi", "stop1_city": "Agra", "stop1_nights": "1", "stop2_city": "Jaipur",
                "stop2_nights": "1", "stop3_city": "Udaipur, Rajasthan", "stop3_nights": "2", "stop4_city": "Ahmedabad",
                "stop4_nights": "1", "stop5_city": "Mumbai", "stop5_nights": "2", "budget": "120000"}
        response = self.client.post("/", data)
        self.assertNotContains(response, 'id="error"')
        self.assertEqual(len(Itinerary.objects.get().plan["stays"]), 5)
        self.assertContains(response, "Illustrative cost only · no bus operator or timetable checked · placeholder times")

    def test_unknown_ambiguous_and_invalid_cities(self):
        cases = [
            ({"stop1_city": "Atlantis"}, "unknown city Atlantis"),
            ({"stop1_city": "Manali"}, "Manali, Himachal Pradesh"),
            ({"stop1_city": "Kerala"}, "Kerala is a state, not a city"),
            ({"stop1_city": "Agra", "stop2_city": "Delhi"}, "Leave Delhi out as the last city and the plan is Delhi → Agra, Uttar Pradesh → Delhi"),
        ]
        for data, message in cases:
            response = self.client.post("/", {**FORM, **data})
            self.assertContains(response, 'id="error"', count=1)
            self.assertContains(response, message)
        self.assertEqual(Trip.objects.count(), 0)

    def test_search_and_every_suggestion_resolves(self):
        import urllib.parse

        from trips.views import SUGGESTED_CITIES

        found = self.client.get("/api/v1/cities", {"q": "bomb"}).json()
        self.assertEqual(found["results"][0]["label"], "Mumbai, Maharashtra")
        self.assertIn("GeoNames", found["attribution"])
        for name in SUGGESTED_CITIES:
            query = urllib.parse.urlencode({"name": name})
            with urllib.request.urlopen(f"{self.url}/v1/cities/resolve?{query}", timeout=2) as response:
                place = json.load(response)["place"]
            self.assertIn(name, (place["label"], place["name"]), name)

    def test_api_plans_by_name(self):
        body = {"origin": "Kolkata", "start_date": "2026-12-10", "travelers": 2, "budget": 80000,
                "stops": [{"city": "Darjeeling", "nights": 2}, {"city": "Gangtok", "nights": 2}]}
        response = self.client.post("/api/v1/plan", data=json.dumps(body), content_type="application/json")
        self.assertEqual(response.status_code, 200)
        plan = response.json()["plan"]
        self.assertTrue(plan["valid"])
        self.assertEqual(plan["stays"][1]["name"], "Illustrative hotel estimate in Gangtok")


class RoundTripTests(FrozenToday, TestCase):
    """A round trip lists only the places stayed in; the gate adds the ride home."""

    def test_one_city_round_trip_posts_one_stop(self):
        with mock.patch("trips.views.plan_trip", return_value=default_plan()) as gate:
            self.client.post("/", {**FORM, "origin": "Delhi", "stop1_city": "Agra", "stop2_city": ""})
        self.assertEqual(gate.call_args.args[0]["stops"], [{"city": "Agra", "nights": 2}])
        self.assertEqual(gate.call_args.args[0]["origin"], "Delhi")


class EstimateNarrativeTests(TestCase):
    def test_narrative_names_estimates_without_a_service_number(self):
        plan = NarrativeTests.plan(None)
        plan["legs"][0].update({"carrier": "Illustrative bus estimate", "id": "EST-BUS-0600", "source": "estimated",
                                "quote": "illustrative cost from road distance; placeholder times, not a timetable"})
        text = narrate(plan)
        self.assertIn("Illustrative bus estimate, Delhi to Jaipur on 2026-12-10, ₹1,700 (illustrative cost", text)
        self.assertNotIn("EST-BUS-0600", text)
        self.assertTrue(audit(text, plan))
