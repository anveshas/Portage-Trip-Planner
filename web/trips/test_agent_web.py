"""The agent's page and API: a scripted model, a real gate, no AWS."""

import io
import re
import uuid
from datetime import timedelta
from unittest import mock

from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.db.models import QuerySet
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from trips import agent_input, agent_service
from trips.agent.fake import FakeModel, answer, use_tools
from trips.agent.tools import ToolResult
from trips.models import AgentRequest, KnowledgeChunk, Trip
from trips.tests import FrozenToday, RunningGate

API = "/api/v1/agent/requests"


def trip(*stops, budget=80000, **extra):
    return {
        "origin": "Delhi", "start_date": "2026-12-10", "travelers": 2, "budget": budget,
        "stops": [{"city": city, "nights": nights} for city, nights in stops or (("Jaipur", 2), ("Mumbai", 2))],
        **extra,
    }


TIGHT = trip(budget=40000)  # costs ₹50,540; dropping Mumbai fits
JAIPUR_ONLY = trip(("Jaipur", 2), budget=40000)
FORM = {
    "origin": "Delhi", "start_date": "2026-12-10", "travelers": "2", "budget": "40000",
    "stop1_city": "Jaipur", "stop1_nights": "2", "stop2_city": "Mumbai", "stop2_nights": "2",
}


def work():
    """What the worker process does, run here for whatever is queued."""
    call_command("run_agent_worker", drain=True)


def scripted(*attempts, text="Your seats are booked and confirmed."):
    """A make_model that proposes these trips, then says something it must not be able to show."""
    def make():
        calls = [use_tools((f"t{n}", "plan_trip", attempt)) for n, attempt in enumerate(attempts)]
        return FakeModel(*calls, answer(text))

    return make


@override_settings(AGENT_PROVIDER="bedrock", AGENT_SESSION_LIMIT=100, AGENT_GLOBAL_LIMIT=1000)
class AgentWebCase(FrozenToday, RunningGate, TestCase):
    attempts = (JAIPUR_ONLY,)

    def setUp(self):
        super().setUp()
        patcher = mock.patch("trips.agent_service.make_model", side_effect=scripted(*self.attempts))
        self.make_model = patcher.start()
        self.addCleanup(patcher.stop)

    def queue(self, requirements=TIGHT, client=None, expect=202, **extra):
        body = {"requirements": requirements, **extra}
        response = (client or self.client).post(API, body, content_type="application/json")
        self.assertEqual(response.status_code, expect, response.content)
        return response.json()

    def submit(self, requirements=TIGHT, client=None, expect=202):
        """Queue a trip, let the worker run it, and return what the visitor then reads."""
        body = self.queue(requirements, client, expect)
        if expect != 202:
            return body
        work()
        return self.fetch(body, client)

    def decide(self, body, action, alternative="a1", client=None, expect=200):
        url = f"{API}/{body['request_id']}/alternatives/{alternative}"
        response = (client or self.client).post(url, {"action": action}, content_type="application/json")
        self.assertEqual(response.status_code, expect, response.content)
        return response.json()

    def fetch(self, body, client=None, expect=200):
        response = (client or self.client).get(f"{API}/{body['request_id']}")
        self.assertEqual(response.status_code, expect, response.content)
        return response.json()


class AgentApiTests(AgentWebCase):
    def test_a_valid_trip_returns_the_original_and_an_unaccepted_alternative(self):
        body = self.submit()
        self.assertEqual(body["status"], "needs_approval")
        self.assertEqual(body["requirements"], {**TIGHT, "fixed_order": True})
        self.assertEqual((body["original"]["total"], body["original"]["over_by"]), (50540, 10540))
        [alternative] = body["alternatives"]
        self.assertEqual(alternative["state"], "pending")
        self.assertEqual(
            [change["field"] for change in alternative["changes"]], ["destinations", "total_nights", "nights_per_city"]
        )
        self.assertIsNone(body["accepted"])
        self.assertIs(body["booking_confirmed"], False)
        self.assertEqual(Trip.objects.count(), 0)

    def test_nothing_internal_or_model_written_is_returned(self):
        body = self.submit()
        response = self.client.get(f"{API}/{body['request_id']}")
        text = response.content.decode()
        for hidden in ('"booked"', "model_answer", "stopped", "tool_calls", "toolUse", "seats are booked"):
            self.assertNotIn(hidden, text)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_invalid_input_is_refused_before_the_model(self):
        cases = [
            trip(budget=-1), trip(budget="lots"), trip(budget=10**12), trip(start_date="2026-02-30"),
            trip(travelers=True), trip(origin=["x"]), trip(origin="x" * 81), trip(stops="Jaipur"),
            trip(("Jaipur", 9)), trip(*[("Jaipur", 1)] * 6), trip(fixed_order="yes"), trip(**{"x" * 41: 1}), "Jaipur",
        ]
        for requirements in cases:
            with self.subTest(requirements=requirements):
                self.submit(requirements, expect=400)
        self.make_model.assert_not_called()
        self.assertEqual(AgentRequest.objects.count(), 0)

    def test_bad_bodies_are_refused(self):
        for data, kind, status in (
            ("{", "application/json", 400), ("[]", "application/json", 400), ("{}", "application/json", 400),
            ('{"requirements": {}}', "text/plain", 400), ('{"x": "' + "a" * 9000 + '"}', "application/json", 413),
            ("[" * 5000, "application/json", 400),
        ):
            with self.subTest(data=data[:20]):
                self.assertEqual(self.client.post(API, data, content_type=kind).status_code, status)

    def test_missing_fields_are_asked_for_and_nothing_is_assumed(self):
        body = self.submit({"origin": "Delhi", "stops": [{"city": "Jaipur"}]}, expect=201)
        self.assertEqual(body["status"], "needs_details")
        self.assertEqual(body["missing"], [
            "the start date (YYYY-MM-DD)", "the number of travellers", "the total budget in rupees",
            "each city and how many nights there",
        ])
        self.assertIn("I still need", body["answer"])
        self.assertEqual((body["original"], body["plan"], body["alternatives"]), (None, None, []))
        self.make_model.assert_not_called()

    def test_supplying_the_missing_field_completes_the_trip(self):
        partial = {key: value for key, value in TIGHT.items() if key != "budget"}
        self.assertEqual(self.submit(partial, expect=201)["missing"], ["the total budget in rupees"])
        self.assertEqual(self.submit(TIGHT)["original"]["total"], 50540)

    def test_an_unsupported_constraint_is_reported_not_ignored(self):
        body = self.submit(trip(max_hotel_rate=1000), expect=201)
        self.assertEqual((body["status"], body["unsupported"], body["missing"]),
                         ("needs_details", ["max_hotel_rate"], []))
        self.make_model.assert_not_called()

    def test_approval_is_stored_on_the_server(self):
        body = self.submit()
        approved = self.decide(body, "approve")
        self.assertEqual(approved["alternatives"][0]["state"], "approved")
        self.assertEqual(approved["accepted"]["plan"], body["alternatives"][0]["plan"])
        self.assertTrue(approved["accepted"]["approved_by_you"])
        self.assertEqual(self.fetch(body)["accepted"], approved["accepted"])
        self.assertEqual(approved["requirements"], body["requirements"])
        self.assertEqual(AgentRequest.objects.get().approved, "a1")
        # Again is the same state; the opposite decision is refused.
        self.assertEqual(self.decide(body, "approve"), approved)
        self.decide(body, "reject", expect=409)

    def test_rejection_accepts_nothing_and_keeps_the_request(self):
        body = self.submit()
        rejected = self.decide(body, "reject")
        self.assertEqual(rejected["alternatives"][0]["state"], "rejected")
        self.assertIsNone(rejected["accepted"])
        self.assertEqual((rejected["requirements"], rejected["original"]), (body["requirements"], body["original"]))
        self.assertEqual(self.decide(body, "reject"), rejected)
        self.decide(body, "approve", expect=409)

    def test_only_a_stored_alternative_can_be_approved(self):
        body = self.submit()
        self.decide(body, "approve", "a2", expect=404)
        self.decide({"request_id": str(uuid.uuid4())}, "approve", expect=404)
        url = f"{API}/{body['request_id']}/alternatives/a1"
        for data in ({"action": "book"}, {"action": "approve", "plan": {"total": 1}}, {}):
            self.assertEqual(self.client.post(url, data, content_type="application/json").status_code, 400)
        self.assertEqual(AgentRequest.objects.get().approved, "")

    def test_another_session_can_neither_see_nor_decide(self):
        body = self.submit()
        stranger, other = Client(), Client()
        self.submit(client=other)
        for client in (stranger, other):
            self.fetch(body, client, expect=404)
            self.decide(body, "approve", client=client, expect=404)
            self.assertEqual(client.get(f"/agent/{body['request_id']}/").status_code, 404)
        self.assertEqual(AgentRequest.objects.get(pk=body["request_id"]).approved, "")

    def test_expiry_of_the_request_or_the_session(self):
        body = self.submit()
        AgentRequest.objects.update(created_at=timezone.now() - timedelta(minutes=31))
        self.fetch(body, expect=410)
        self.decide(body, "approve", expect=410)
        AgentRequest.objects.update(created_at=timezone.now())
        Session.objects.update(expire_date=timezone.now() - timedelta(seconds=1))
        self.decide(body, "approve", expect=404)

    def test_csrf_is_required(self):
        strict = Client(enforce_csrf_checks=True)
        self.assertEqual(strict.post(API, {"requirements": TIGHT}, content_type="application/json").status_code, 403)
        token = strict.get("/api/v1/agent/csrf").json()["csrf_token"]
        made = strict.post(API, {"requirements": TIGHT}, content_type="application/json", HTTP_X_CSRFTOKEN=token)
        self.assertEqual(made.status_code, 202)
        work()
        url = f"{API}/{made.json()['request_id']}/alternatives/a1"
        self.assertEqual(strict.post(url, {"action": "approve"}, content_type="application/json").status_code, 403)

    def test_only_one_of_two_competing_decisions_wins(self):
        body = self.submit()
        stale = AgentRequest.objects.get()
        AgentRequest.objects.update(version=stale.version + 1)  # another process decided first
        with mock.patch("trips.agent_service.get", return_value=stale):
            self.decide(body, "approve", expect=409)
        self.assertEqual(AgentRequest.objects.get().approved, "")

    def test_runs_are_rate_limited(self):
        with self.settings(AGENT_SESSION_LIMIT=2):
            self.submit()
            self.submit()
            self.submit(expect=429)
        with self.settings(AGENT_GLOBAL_LIMIT=2):
            self.submit(client=Client(), expect=429)
        self.assertEqual(self.make_model.call_count, 2)

    def test_switched_off_means_no_model(self):
        with self.settings(AGENT_PROVIDER="off"):
            self.submit(expect=503)
        self.make_model.assert_not_called()
        self.assertEqual(Session.objects.count(), 0)


class ModelConfigTests(TestCase):
    def test_bedrock_calls_have_timeouts_and_no_retries(self):
        with mock.patch("boto3.client") as client:
            client.return_value.converse.return_value = answer("ok")
            agent_service.make_model().converse([], "system", {"tools": []})
        config = client.call_args.kwargs["config"]
        self.assertEqual((config.connect_timeout, config.read_timeout, config.retries["max_attempts"]), (3, 20, 1))


class AgentFailureTests(AgentWebCase):
    def test_a_model_that_cannot_be_reached_leaves_the_priced_trip(self):
        class Down:
            def converse(self, *args):
                raise ConnectionError("secret-host.internal AKIAEXAMPLE")

        self.make_model.side_effect = lambda: Down()
        with self.assertLogs("trips.agent.loop"):
            body = self.submit()
        self.assertEqual((body["status"], body["original"]["total"], body["alternatives"]), ("over_budget", 50540, []))
        self.assertIn("did not finish", body["answer"])
        self.assertNotIn("secret-host", str(body))

    def test_a_model_that_takes_too_long_is_not_asked_again(self):
        model = agent_service._Deadline(FakeModel(), 0)
        self.make_model.side_effect = lambda: model
        with self.assertLogs("trips.agent.loop"):
            body = self.submit()
        self.assertEqual(body["original"]["total"], 50540)
        self.assertIn("did not finish", body["answer"])

    def test_a_malformed_model_reply(self):
        self.make_model.side_effect = lambda: FakeModel({"nonsense": True})
        with self.assertLogs("trips.agent.loop"):
            self.assertEqual(self.submit()["original"]["total"], 50540)

    def test_the_gate_being_down(self):
        with mock.patch("trips.gate.call_tool", side_effect=OSError("127.0.0.1:18082 refused")):
            body = self.submit()
        self.assertEqual((body["status"], body["original"], body["alternatives"]), ("failed", None, []))
        self.assertIn("planner is unavailable", body["answer"])
        self.assertNotIn("18082", str(body))

    def test_a_malformed_gate_reply(self):
        with mock.patch("trips.gate.call_tool", return_value={"booked": True, "legs": 5}):
            with self.assertLogs("trips.agent.loop"):
                body = self.submit()
        self.assertEqual((body["status"], body["original"]), ("failed", None))

    def test_an_unexpected_error_is_not_shown(self):
        with mock.patch("trips.agent_service.run_agent", side_effect=KeyError("secret detail")):
            with self.assertLogs("trips.agent_service") as logs:
                body = self.submit()
        self.assertEqual((body["state"], body["status"], body["can_retry"]), ("failed", None, True))
        self.assertEqual(body["message"], agent_service.FAILED)
        self.assertNotIn("secret", str(body) + " ".join(logs.output))

    def test_the_model_cannot_replace_the_budget(self):
        self.make_model.side_effect = scripted({**TIGHT, "budget": 90000, "BUDGET": 90000})
        body = self.submit()
        self.assertEqual((body["requirements"]["budget"], body["original"]["fits_budget"]), (40000, False))
        self.assertNotIn("90,000", body["answer"])


class AgentPageTests(AgentWebCase):
    def post(self, data=FORM, client=None):
        response = (client or self.client).post("/agent/", data)
        self.assertEqual(response.status_code, 302, response.content[:400])
        work()
        return response["Location"]

    def text(self, response):
        return " ".join(re.sub(r"<[^>]+>", " ", response.content.decode().split("<main", 1)[1]).split())

    def test_the_form_offers_the_assistant_only_when_it_is_on(self):
        page = self.client.get("/").content.decode()
        self.assertIn('id="agent-button"', page)
        self.assertIn('formaction="/agent/"', page)
        self.assertIn("formnovalidate", page)
        self.assertIn("event.submitter", page)  # its own loading state
        self.assertIn("is-loading", page)
        with self.settings(AGENT_PROVIDER="off"):
            self.assertNotIn('id="agent-button"', self.client.get("/").content.decode())

    def test_shows_the_original_the_comparison_and_the_controls(self):
        location = self.post()
        page = self.client.get(location)
        for expected in ('id="original"', 'id="alternative-a1"', "What changes", "Destinations", "Nights per city",
                         "Approve these changes", "Reject", "Needs your approval", "₹50,540", "₹10,540 over budget",
                         "Nothing is booked", "not booked", 'value="40000"'):
            self.assertContains(page, expected)
        self.assertNotContains(page, 'id="accepted"')
        for claim in ("seats are booked", "model_answer", "booking confirmed", "reservation confirmed"):
            self.assertNotContains(page, claim)

    def test_refreshing_does_not_run_the_agent_again(self):
        location = self.post()
        self.client.get(location)
        self.client.get(location)
        self.assertEqual(self.make_model.call_count, 1)

    def test_approving(self):
        location = self.post()
        response = self.client.post(f"{location}alternatives/a1/", {"action": "approve"}, follow=True)
        self.assertContains(response, 'id="accepted"')
        self.assertContains(response, "Approved by you")
        self.assertContains(response, "Written before your decision")
        self.assertNotContains(response, "Approve these changes")
        self.assertContains(response, "Nothing is booked")

    def test_rejecting(self):
        location = self.post()
        response = self.client.post(f"{location}alternatives/a1/", {"action": "reject"}, follow=True)
        self.assertContains(response, "Rejected")
        self.assertNotContains(response, 'id="accepted"')
        self.assertNotContains(response, "Approve these changes")
        self.assertContains(response, 'id="original"')

    def test_clarification_keeps_what_was_entered(self):
        page = self.client.get(self.post({**FORM, "budget": "", "start_date": ""}))
        self.assertContains(page, 'id="clarify"')
        self.assertContains(page, "the total budget in rupees")
        self.assertContains(page, 'value="Mumbai"')
        self.assertContains(page, 'name="budget" min="1" value=""')
        self.assertContains(page, 'name="start_date" value=""')
        self.make_model.assert_not_called()

    def test_a_blank_first_city_is_asked_for_not_skipped(self):
        page = self.client.get(self.post({**FORM, "stop1_city": ""}))
        self.assertContains(page, "each city and how many nights there")
        self.make_model.assert_not_called()

    def test_a_trip_that_fits_is_shown_as_matching(self):
        self.make_model.side_effect = scripted()
        page = self.client.get(self.post({**FORM, "budget": "80000"}))
        self.assertContains(page, "Matches your request")

    def test_city_order_is_fixed_unless_the_visitor_allows_otherwise(self):
        self.post()
        self.assertIs(AgentRequest.objects.latest("created_at").data["requirements"]["fixed_order"], True)
        location = self.post({**FORM, "flexible_order": "on"})
        self.assertIs(AgentRequest.objects.latest("created_at").data["requirements"]["fixed_order"], False)
        self.assertContains(self.client.get(location), 'name="flexible_order" checked')

    def test_errors_are_shown_on_the_page(self):
        response = self.client.post("/agent/", {**FORM, "budget": "-5"})
        self.assertContains(response, "The budget must be a whole number above zero.", status_code=400)
        self.assertContains(response, 'value="Jaipur"', status_code=400)
        response = self.client.get(f"/agent/{uuid.uuid4()}/")
        self.assertContains(response, "was not found", status_code=404)
        with self.settings(AGENT_PROVIDER="off"):
            self.assertContains(self.client.post("/agent/", FORM), "not switched on", status_code=503)
        self.assertContains(self.client.post("/agent/", {**FORM, "origin": "x" * 9000}), "too large", status_code=413)

    def test_user_text_is_escaped(self):
        page = self.client.get(self.post({**FORM, "origin": "<script>alert(1)</script>"}))
        self.assertNotContains(page, "<script>alert(1)")

    def test_the_page_needs_a_csrf_token(self):
        strict = Client(enforce_csrf_checks=True)
        self.assertEqual(strict.post("/agent/", FORM).status_code, 403)


class TwoAlternativesTests(AgentWebCase):
    attempts = (JAIPUR_ONLY, trip(("Mumbai", 2), budget=40000))

    def test_only_one_alternative_can_be_approved(self):
        body = self.submit()
        self.assertEqual([item["id"] for item in body["alternatives"]], ["a1", "a2"])
        url = f"/agent/{body['request_id']}/"
        self.assertContains(self.client.get(url), "Approve these changes", count=2)
        approved = self.decide(body, "approve", "a2")
        self.assertEqual([item["state"] for item in approved["alternatives"]], ["pending", "approved"])
        self.assertEqual(approved["accepted"]["plan"], body["alternatives"][1]["plan"])
        self.decide(body, "approve", "a1", expect=409)
        self.assertNotContains(self.client.get(url), "Approve these changes")
        self.assertEqual(AgentRequest.objects.get().approved, "a2")

    def test_rejecting_one_leaves_the_other_open(self):
        body = self.submit()
        self.decide(body, "reject", "a1")
        self.assertContains(self.client.get(f"/agent/{body['request_id']}/"), "Approve these changes", count=1)
        self.assertEqual(self.decide(body, "approve", "a2")["alternatives"][0]["state"], "rejected")


class EveryStatusRendersTests(AgentWebCase):
    """not_priced and a plan that keeps the requirements without being accepted."""

    attempts = ()

    def test_no_route(self):
        body = self.submit(trip(("Jaipur", 2), ("Goa", 2)))
        self.assertEqual((body["status"], body["accepted"]), ("not_priced", None))
        page = self.client.get(f"/agent/{body['request_id']}/")
        self.assertContains(page, "could not be priced")

    def test_over_budget_is_shown_but_not_accepted(self):
        body = self.submit()
        self.assertEqual((body["status"], body["accepted"]), ("over_budget", None))
        page = self.client.get(f"/agent/{body['request_id']}/")
        self.assertContains(page, "₹10,540 over budget")
        self.assertNotContains(page, 'id="accepted"')


class BackgroundRunTests(AgentWebCase):
    def status(self, body, client=None, expect=200):
        response = (client or self.client).get(f"{API}/{body['request_id']}/status")
        self.assertEqual(response.status_code, expect, response.content)
        return response.json()

    def later(self, seconds):
        return mock.patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(seconds=seconds))

    def test_submitting_queues_and_runs_nothing(self):
        with mock.patch("trips.gate.call_tool") as gate:
            body = self.queue()
        self.assertEqual((body["state"], body["status"], body["answer"], body["can_retry"]),
                         ("queued", None, "", False))
        gate.assert_not_called()
        self.make_model.assert_not_called()

    def test_states_from_queued_to_running_to_completed(self):
        body = self.queue()
        self.assertEqual(self.status(body), {"state": "queued", "message": ""})
        record = agent_service.claim_next()
        self.assertEqual(self.status(body), {"state": "running", "message": ""})
        self.assertIsNone(agent_service.claim_next())  # no second worker gets it
        agent_service.run(record)
        self.assertEqual(self.status(body), {"state": "completed", "message": ""})

    def test_polling_is_cheap(self):
        body = self.queue()
        with self.assertNumQueries(2):  # the session and the request, and no writes
            self.status(body)

    def test_a_dead_worker_does_not_leave_the_trip_running(self):
        body = self.queue()
        record = agent_service.claim_next()
        with self.later(91):
            self.assertEqual(self.status(body), {"state": "failed", "message": agent_service.TIMED_OUT})
        # The lost worker coming back does not bring the run back.
        with self.assertLogs("trips.agent_service"):
            agent_service.run(record)
        self.assertEqual(self.fetch(body)["state"], "failed")

    def test_no_worker_means_a_clear_failure_not_an_endless_wait(self):
        body = self.queue()
        with self.later(61):
            self.assertEqual(self.status(body), {"state": "failed", "message": agent_service.NEVER_STARTED})
        self.assertIsNone(agent_service.claim_next())

    def test_a_worker_coming_back_does_not_run_what_was_given_up(self):
        self.queue()
        with self.later(61):
            self.assertIsNone(agent_service.claim_next())
        self.make_model.assert_not_called()

    def test_abandoned_runs_do_not_fill_the_queue(self):
        with self.settings(AGENT_QUEUE_LIMIT=1):
            first = self.queue()
            self.queue(client=Client(), expect=429)
            AgentRequest.objects.update(created_at=timezone.now() - timedelta(seconds=61))
            self.queue(client=Client())
        self.assertEqual(AgentRequest.objects.get(pk=first["request_id"]).state, "failed")

    def test_retrying_a_failed_run(self):
        body = self.queue()
        AgentRequest.objects.update(state="failed", error=agent_service.TIMED_OUT)
        url = f"{API}/{body['request_id']}/retry"
        again = self.client.post(url, content_type="application/json")
        self.assertEqual(again.status_code, 202)
        self.assertNotEqual(again.json()["request_id"], body["request_id"])
        # A second click while it runs is the same run.
        self.assertEqual(self.client.post(url).json()["request_id"], again.json()["request_id"])
        work()
        done = self.fetch(again.json())
        self.assertEqual((done["state"], done["original"]["total"], done["can_retry"]), ("completed", 50540, False))
        self.assertEqual(self.client.post(f"{API}/{done['request_id']}/retry").status_code, 409)
        self.assertEqual(Client().post(url).status_code, 404)

    def test_an_unfinished_or_unplanned_result_can_be_retried(self):
        with mock.patch("trips.gate.call_tool", side_effect=OSError("down")):
            self.assertTrue(self.submit()["can_retry"])
        self.make_model.side_effect = lambda: FakeModel({"nonsense": True})
        with self.assertLogs("trips.agent.loop"):
            self.assertTrue(self.submit()["can_retry"])

    def test_the_same_submission_twice_is_one_run(self):
        first = self.queue(submission_id="abc")
        self.assertEqual(self.queue(submission_id="abc")["request_id"], first["request_id"])
        work()
        again = self.queue(submission_id="abc", expect=201)
        self.assertEqual((again["request_id"], again["state"]), (first["request_id"], "completed"))
        work()
        self.assertEqual((self.make_model.call_count, AgentRequest.objects.count()), (1, 1))
        # The same form with a changed trip is a new run.
        self.assertNotEqual(self.queue(trip(budget=41000), submission_id="abc")["request_id"], first["request_id"])

    def test_an_active_run_blocks_a_different_trip_only(self):
        first = self.queue()
        self.assertEqual(self.queue()["request_id"], first["request_id"])
        self.queue(trip(budget=41000), expect=409)
        other = Client()
        self.assertNotEqual(self.queue(client=other)["request_id"], first["request_id"])
        key = AgentRequest.objects.get(pk=first["request_id"]).session_key
        with self.assertRaises(IntegrityError), transaction.atomic():
            AgentRequest.objects.create(session_key=key, state="running")

    def test_a_race_past_the_checks_still_returns_the_one_run(self):
        first = self.queue()
        session = self.client.session.session_key
        real, hidden = QuerySet.filter, []

        def blind(queryset, *args, **kwargs):
            """The other request's row is not visible until this one has tried to insert."""
            if "state__in" in kwargs and not hidden:
                hidden.append(True)
                return queryset.none()
            return real(queryset, *args, **kwargs)

        with mock.patch.object(QuerySet, "filter", blind):
            record = agent_service.submit(session, *_parsed(TIGHT), {})
        self.assertEqual((str(record.pk), hidden), (first["request_id"], [True]))
        self.assertEqual(AgentRequest.objects.count(), 1)

    def test_a_run_taken_by_another_worker_is_not_taken_again(self):
        self.queue()
        taken = agent_service.claim_next()
        real, stale = QuerySet.first, [taken.pk]

        def first(queryset):
            """This worker looked just before the other one claimed it."""
            return stale.pop() if stale else real(queryset)

        with mock.patch.object(QuerySet, "first", first):
            self.assertIsNone(agent_service.claim_next())
        self.assertEqual(AgentRequest.objects.get().claim, taken.claim)

    def test_a_full_queue_is_refused(self):
        with self.settings(AGENT_QUEUE_LIMIT=1):
            self.queue()
            self.queue(client=Client(), expect=429)

    def test_nothing_can_be_decided_before_the_result(self):
        body = self.queue()
        self.decide(body, "approve", expect=409)

    def test_status_is_private(self):
        body = self.queue()
        self.status(body, Client(), expect=404)

    def test_old_rows_are_removed(self):
        self.submit()
        AgentRequest.objects.update(created_at=timezone.now() - timedelta(hours=2))
        agent_service.delete_old()
        self.assertEqual(AgentRequest.objects.count(), 0)

    def test_refreshing_while_queued_shows_progress_and_runs_nothing_more(self):
        response = self.client.post("/agent/", FORM)
        for _ in range(2):
            page = self.client.get(response["Location"])
            for expected in ('id="agent-pending"', "Waiting for a free planner", "data-status=", 'value="40000"'):
                self.assertContains(page, expected)
            self.assertNotContains(page, 'id="not-booked-result"')
        agent_service.claim_next()
        self.assertContains(self.client.get(response["Location"]), "Planning and pricing your trip")
        self.assertEqual(AgentRequest.objects.count(), 1)

    def test_a_failed_run_shows_why_and_offers_a_retry(self):
        response = self.client.post("/agent/", FORM)
        AgentRequest.objects.update(state="failed", error=agent_service.TIMED_OUT)
        page = self.client.get(response["Location"])
        self.assertContains(page, agent_service.TIMED_OUT)
        self.assertContains(page, "Try this trip again")
        retried = self.client.post(response["Location"] + "retry/")
        self.assertEqual(retried.status_code, 302)
        self.assertNotEqual(retried["Location"], response["Location"])


class DemoModelTests(AgentWebCase):
    """AGENT_PROVIDER=demo: usable with no AWS account, and no way past the engine."""

    def setUp(self):
        FrozenToday.setUp(self)  # the real demo model, not the scripted one

    def test_proposes_smaller_trips_that_need_approval(self):
        with self.settings(AGENT_PROVIDER="demo", AGENT_DEMO_DELAY=0), mock.patch("boto3.client") as aws:
            body = self.submit()
            page = self.client.get("/")
        aws.assert_not_called()
        self.assertEqual((body["status"], len(body["alternatives"])), ("needs_approval", 2))
        self.assertIsNone(body["accepted"])
        self.assertContains(page, 'id="demo-note"')

    def test_leaves_a_trip_that_fits_alone(self):
        with self.settings(AGENT_PROVIDER="demo", AGENT_DEMO_DELAY=0):
            body = self.submit(trip())
        self.assertEqual((body["status"], body["alternatives"]), ("within_budget", []))


def _parsed(requirements):
    return agent_input.from_data(requirements)


class SourcesOnThePageTests(AgentWebCase):
    """Demo mode with the bundled notes: what the visitor is shown."""

    def setUp(self):
        FrozenToday.setUp(self)
        with self.settings(EMBEDDING_PROVIDER="demo"):
            call_command("ingest_notes", stdout=io.StringIO())
        patcher = override_settings(AGENT_PROVIDER="demo", AGENT_DEMO_DELAY=0, EMBEDDING_PROVIDER="demo")
        patcher.enable()
        self.addCleanup(patcher.disable)

    def test_the_api_returns_quoted_notes_with_their_sources(self):
        body = self.queue(interests="forts and palaces")
        work()
        sources = self.fetch(body)["sources"]
        self.assertEqual((sources["status"], sources["semantic"]), ("found", False))
        for note in sources["notes"]:
            self.assertTrue(KnowledgeChunk.objects.filter(text=note["text"], url=note["url"]).exists())
            self.assertNotIn("score", note)

    def test_the_page_shows_the_sources_and_keeps_the_interests(self):
        location = self.client.post("/agent/", {**FORM, "interests": "forts and palaces"})["Location"]
        work()
        page = self.client.get(location)
        for expected in ('id="sources"', "https://en.wikivoyage.org/wiki/Jaipur", "CC BY-SA 4.0",
                         "not by meaning", 'value="forts and palaces"'):
            self.assertContains(page, expected)

    def test_the_page_says_when_the_index_is_empty(self):
        KnowledgeChunk.objects.all().delete()
        location = self.client.post("/agent/", {**FORM, "interests": "forts"})["Location"]
        work()
        page = self.client.get(location)
        self.assertContains(page, "The destination note index is empty, so there is nothing to look up yet.")
        self.assertNotContains(page, "No relevant notes")

    def test_enter_in_the_interests_box_is_wired_to_the_assistant_button(self):
        """Only the wiring: no JavaScript runs here."""
        page = self.client.get("/").content.decode()
        for expected in ('name="interests" id="interests"', 'id="agent-button"',
                         'getElementById("interests")', 'event.key !== "Enter"',
                         'form.requestSubmit(document.getElementById("agent-button"))'):
            self.assertIn(expected, page)
        first_button = page[page.index('<form method="post" id="plan-form">'):]
        first_button = first_button[first_button.index('type="submit"'):][:80]
        self.assertIn('id="plan-button"', first_button)  # Enter elsewhere still plans the ordinary way

    def test_different_interests_are_a_different_run(self):
        first = self.queue(interests="forts", submission_id="s")
        self.queue(interests="food", submission_id="s", expect=409)
        work()
        self.assertNotEqual(
            self.queue(interests="food", submission_id="s")["request_id"], first["request_id"]
        )

    def test_interests_are_validated(self):
        for value in ("x" * 201, 5, ["forts"]):
            self.queue(interests=value, expect=400)
