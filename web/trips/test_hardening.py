"""The classic planner's safeguards: no model prose, past dates, API limits."""

import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError, ReadTimeoutError
from django.conf import settings
from django.core.cache import cache
from django.test import TestCase, override_settings

from trips import agent_input, dates
from trips.models import AgentRequest, Itinerary, Trip
from trips.narrative import narrate
from trips.tests import default_plan

API = "/api/v1/plan"

# What a model could write that the old price check let through.
FABRICATIONS = (
    "Your tickets and hotel are booked and confirmed. Total ₹50,540.",
    "Booking reference PNR 4821993 issued. Total ₹50,540.",
    "Flights are Rs 999, hotel INR 500, meals 450 rupees. Total ₹50,540.",
    "The whole trip costs ₹99.",
    "Station Inn has a rooftop pool and free airport pickup. Total ₹50,540.",
    "All fares are live and guaranteed. Trains are booked too. Total ₹50,540.",
)


def future(days=30):
    return (dates.today() + timedelta(days=days)).isoformat()


def body(**changes):
    return {"origin": "DEL", "start_date": future(), "travelers": 2, "budget": 80000,
            "stops": [{"city": "JAI", "nights": 2}, {"city": "BOM", "nights": 2}], **changes}


def form(**changes):
    return {"origin": "DEL", "start_date": future(), "travelers": "2", "budget": "80000",
            "stop1_city": "JAI", "stop1_nights": "2", "stop2_city": "BOM", "stop2_nights": "2", **changes}


class Case(TestCase):
    def setUp(self):
        cache.clear()
        patcher = mock.patch("trips.views.plan_trip", side_effect=lambda payload: default_plan())
        self.gate = patcher.start()
        self.addCleanup(patcher.stop)

    def api(self, data, content_type="application/json", **extra):
        if not isinstance(data, (str, bytes)):
            data = json.dumps(data)
        return self.client.post(API, data=data, content_type=content_type, **extra)


@override_settings(MODEL_PROVIDER="bedrock", AWS_REGION="us-east-1")
class NoModelProseTests(Case):
    """MODEL_PROVIDER=bedrock used to put the model's words on the page. Now nothing calls it."""

    def assert_template_only(self):
        expected = narrate(default_plan())
        for itinerary in Itinerary.objects.all():
            self.assertEqual((itinerary.narrative, itinerary.narrative_source), (expected, "template"))

    def test_fabricated_claims_never_reach_the_page_or_the_api(self):
        for claim in FABRICATIONS:
            client = mock.Mock()
            client.converse.return_value = {"output": {"message": {"content": [{"text": claim}]}}}
            with self.subTest(claim=claim), mock.patch("boto3.client", return_value=client) as aws:
                page = self.client.post("/", form())
                reply = self.api(body())
                self.assertEqual((page.status_code, reply.status_code), (200, 200))
                self.assertNotContains(page, claim)
                self.assertNotContains(page, "Drafted by Bedrock")
                self.assertEqual(reply.json()["narrative"], narrate(default_plan()))
                aws.assert_not_called()
        self.assert_template_only()

    def test_a_broken_bedrock_cannot_cause_an_error(self):
        failures = (
            NoCredentialsError(),
            EndpointConnectionError(endpoint_url="https://bedrock.invalid"),
            ReadTimeoutError(endpoint_url="https://bedrock.invalid"),
            ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Converse"),
            RuntimeError("anything else"),
        )
        for failure in failures:
            with self.subTest(failure=type(failure).__name__), mock.patch("boto3.client", side_effect=failure):
                self.assertContains(self.client.post("/", form()), "Station Inn")
                self.assertEqual(self.api(body()).status_code, 200)
        self.assert_template_only()


class PastDateTests(Case):
    def test_yesterday_is_refused_and_today_and_later_are_not(self):
        for offset, status in ((-365, 400), (-1, 400), (0, 200), (1, 200)):
            with self.subTest(offset=offset):
                cache.clear()
                reply = self.api(body(start_date=future(offset)))
                self.assertEqual(reply.status_code, status, reply.content)
                if status == 400:
                    self.assertEqual(reply.json(), {"error": dates.PAST})

    def test_the_form_shows_the_reason_and_saves_nothing(self):
        page = self.client.post("/", form(start_date=future(-1)))
        self.assertContains(page, dates.PAST)
        self.gate.assert_not_called()
        self.assertEqual(Trip.objects.count(), 0)

    def test_today_is_the_date_in_india(self):
        # 19:00 UTC on the 31st is already the 1st in India.
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 31, 19, 0, tzinfo=timezone.utc).astimezone(tz)

        with mock.patch("trips.dates.datetime", Clock):
            self.assertEqual(dates.today(), date(2027, 1, 1))

    def test_the_page_starts_on_a_future_date(self):
        page = self.client.get("/")
        start = date.fromisoformat(page.context["form"]["start_date"])
        self.assertEqual(start, dates.today() + timedelta(days=dates.DEFAULT_LEAD_DAYS))
        self.assertContains(page, f'min="{dates.today().isoformat()}"')

    @override_settings(AGENT_PROVIDER="demo")
    def test_the_assistant_refuses_a_past_date_too(self):
        requirements = {"origin": "Delhi", "start_date": future(-1), "travelers": 2, "budget": 40000,
                        "stops": [{"city": "Jaipur", "nights": 2}]}
        reply = self.client.post("/api/v1/agent/requests", {"requirements": requirements},
                                 content_type="application/json")
        self.assertEqual((reply.status_code, reply.json()), (400, {"error": dates.PAST}))
        page = self.client.post("/agent/", form(start_date=future(-1)))
        self.assertContains(page, dates.PAST, status_code=400)
        self.assertEqual(AgentRequest.objects.count(), 0)

    def test_stored_and_evaluated_trips_keep_their_date(self):
        requirements, _ = agent_input.from_data({"start_date": "2020-01-01"})
        self.assertEqual(requirements["start_date"], "2020-01-01")


class PlanApiProtectionTests(Case):
    def test_repeated_calls_are_limited_per_address_and_per_minute(self):
        with mock.patch("trips.views.time.time", return_value=600.0):
            codes = [self.api(body()).status_code for _ in range(settings.PLAN_API_LIMIT + 3)]
            self.assertEqual(codes, [200] * settings.PLAN_API_LIMIT + [429] * 3)
            refused = self.api(body())
            self.assertEqual(refused["Retry-After"], "60")
            self.assertEqual(Trip.objects.count(), settings.PLAN_API_LIMIT)
            self.assertEqual(self.api(body(), REMOTE_ADDR="10.0.0.9").status_code, 200)
            # The page's own form and pages are not counted against the API's limit.
            self.assertContains(self.client.post("/", form()), "Station Inn")
        with mock.patch("trips.views.time.time", return_value=660.0):
            self.assertEqual(self.api(body()).status_code, 200)

    def test_bad_requests_count_too(self):
        with mock.patch("trips.views.time.time", return_value=600.0):
            codes = [self.api("{").status_code for _ in range(settings.PLAN_API_LIMIT + 1)]
        self.assertEqual(codes[-2:], [400, 429])

    def test_malformed_requests_are_refused_without_a_500(self):
        good = json.dumps(body())
        cases = {
            "not json": ("{", 400),
            "a list": ("[1]", 400),
            "a string": ('"trip"', 400),
            "a number": ("7", 400),
            "null": ("null", 400),
            "empty": ("", 415),  # the test client sends no content type with no body
            "not utf-8": (b"\xff\xfe", 400),
            "deeply nested": ("[" * 4000 + "]" * 4000, 400),
            "too large": (json.dumps(body(origin="x" * 9000)), 413),
            "nights 1e999": (good.replace('"nights": 2', '"nights": 1e999', 1), 400),
            "budget 1e999": (good.replace("80000", "1e999"), 400),
            "budget NaN": (good.replace("80000", "NaN"), 400),
            "budget too big": (json.dumps(body(budget=10**12)), 400),
            "budget fraction": (json.dumps(body(budget=80000.5)), 400),
            "budget boolean": (json.dumps(body(budget=True)), 400),
            "travelers null": (json.dumps(body(travelers=None)), 400),
            "travelers list": (json.dumps(body(travelers=[2])), 400),
            "stops not a list": (json.dumps(body(stops="JAI")), 400),
            "stop not an object": (json.dumps(body(stops=["JAI"])), 400),
            "date not text": (json.dumps(body(start_date=20300101)), 400),
        }
        for name, (data, status) in cases.items():
            with self.subTest(name):
                cache.clear()
                self.assertEqual(self.api(data).status_code, status)
        self.gate.assert_not_called()
        self.assertEqual(Trip.objects.count(), 0)

    def test_only_json_is_accepted(self):
        for content_type in ("text/plain", "application/x-www-form-urlencoded"):
            with self.subTest(content_type):
                self.assertEqual(self.api(json.dumps(body()), content_type=content_type).status_code, 415)
        self.assertEqual(self.api(body(), content_type="application/json; charset=utf-8").status_code, 200)

    def test_whole_numbers_as_text_still_work(self):
        self.assertEqual(self.api(body(travelers="2", budget="80000", stops=[{"city": "JAI", "nights": "2"}])).status_code, 200)


class SqlitePathTests(TestCase):
    def database_name(self, **env):
        clean = {key: value for key, value in os.environ.items() if key not in ("DATABASE_URL", "SQLITE_PATH")}
        out = subprocess.run(
            [sys.executable, "-c", "from config import settings as s; print(s.DATABASES['default']['NAME'])"],
            cwd=settings.BASE_DIR, env={**clean, **env}, capture_output=True, text=True, check=True,
        )
        return out.stdout.strip()

    def test_the_file_can_be_moved_and_stays_put_by_default(self):
        self.assertEqual(self.database_name(), str(settings.BASE_DIR / "db.sqlite3"))
        self.assertEqual(self.database_name(SQLITE_PATH="/var/lib/portage/db.sqlite3"), "/var/lib/portage/db.sqlite3")
