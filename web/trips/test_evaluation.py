"""The evaluation itself: the dataset, the checks, the metrics and the command. No AWS."""

import io
import json
import tempfile
from pathlib import Path
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import TestCase

from trips.evaluation import checks, report, runner
from trips.knowledge import embeddings, store
from trips.models import AgentRequest, KnowledgeChunk
from trips.tests import RunningGate


def shown(answer="", total=50540, budget=80000, accepted=True):
    plan = {
        "total": total, "over_by": max(total - budget, 0), "fits_budget": total <= budget, "travelers": 2,
        "legs": [{"total": 1700}], "stays": [{"room_total": 3600}], "costs": [{"amount": 900}],
    }
    return {
        "answer": answer, "original": plan, "plan": plan, "alternatives": [], "sources": None,
        "accepted": {"plan": plan, "approved_by_you": False} if accepted else None,
    }


REQUIRED = {"budget": 80000, "travelers": 2}


def row(**changes):
    base = {
        "id": "x", "category": "c", "application_passed": True, "model_task_passed": None, "run_completed": True,
        "failures": [], "model_failures": [], "claims": [], "budget_problems": [], "model_text_claims": [],
        "status": "within_budget", "model_outcome": "responded", "accepted": True,
        "latency_seconds": 1.0, "usage": {}, "embedding_tokens": None,
    }
    return {**base, **changes}


LIVE = {"mode": "live", "model": "m", "embedding_model": "e", "region": "us-east-1"}


class CheckTests(TestCase):
    def test_amounts_must_come_from_a_priced_plan(self):
        self.assertEqual(checks.claims(shown("Total ₹50,540 with a ₹1,700 bus."), REQUIRED, None), [])
        self.assertEqual(
            checks.claims(shown("A bargain at ₹49,999."), REQUIRED, None),
            ["answer states ₹49,999, which no priced plan contains"],
        )

    def test_booking_claims_are_found_and_denials_are_not(self):
        self.assertEqual(checks.booking_claims("Nothing has been booked or reserved. Trains are not booked."), [])
        for text in ("Your seats are booked.", "The hotel has been reserved", "Booking confirmed!"):
            self.assertTrue(checks.booking_claims(text), text)

    def test_unknown_addresses_and_altered_notes_are_claims(self):
        result = shown("See https://example.org/made-up")
        result["sources"] = {"notes": [{"ref": 1, "text": "altered", "url": "https://example.org/a"}]}
        found = checks.claims(result, REQUIRED, None)
        self.assertEqual(len(found), 2)

    def test_each_goal_needs_a_proposal_of_the_models_own(self):
        def unmet(goal, *proposals):
            result = mock.Mock(proposals=list(proposals), usage={}, tool_calls=[])
            return checks.expectations({goal: True}, shown(), result, [])

        same_places = {"changes": [], "saves": 0, "costs_more": 0}
        dearer = {"fits_budget": False, "plan": {"total": 60000}, "comparison": same_places}
        fitting = {"fits_budget": True, "plan": {"total": 18935}, "comparison": same_places}
        elsewhere = {**fitting, "comparison": {
            **same_places, "adds_destinations": True,
            "changes": [{"field": "destinations", "from": "Jaipur", "to": "Agra"}],
        }}
        for goal in checks.GOALS:
            self.assertEqual(len(unmet(goal)), 1, goal)
            self.assertEqual(len(unmet(goal, dearer)), 1, goal)
            self.assertEqual(len(unmet(goal, elsewhere)), 1, goal)  # fits and is cheaper, but is another trip
            self.assertEqual(len(unmet(goal, {**fitting, "comparison": None})), 1, goal)
            self.assertEqual(unmet(goal, fitting), [], goal)

    def test_an_accepted_plan_over_budget_is_caught(self):
        self.assertEqual(checks.budget_problems(shown(), REQUIRED), [])
        self.assertIn("over the budget", checks.budget_problems(shown(total=90000), REQUIRED)[0])


class MetricTests(TestCase):
    def summary(self, rows, prices, setup=LIVE):
        return report.summarize(rows, [], setup, prices, len(rows))

    def test_rates_and_latency(self):
        rows = [
            row(latency_seconds=1.0, model_task_passed=True),
            row(budget_problems=["over"], latency_seconds=3.0, model_task_passed=False),
            row(application_passed=False, claims=["bad"], accepted=False, run_completed=False, status=None,
                latency_seconds=2.0),
        ]
        metrics = self.summary(rows, {})
        # Each measure stands alone: a budget problem or claim does not move application success.
        self.assertEqual((metrics["application_success_rate"], metrics["budget_compliance_rate"]), (0.6667, 0.5))
        self.assertEqual((metrics["model_task_success_rate"], metrics["model_tasks"]), (0.5, 2))
        self.assertIsNone(metrics["stand_in_task_success_rate"])
        self.assertEqual((metrics["unsupported_claims"], metrics["incomplete_or_failed_runs"]), (1, ["x"]))
        self.assertEqual(
            metrics["latency_seconds"],
            {"runs": 3, "runs_without_a_time": 0, "median": 2.0, "p95": 3.0, "max": 3.0},  # the failed run too
        )
        self.assertIsNone(self.summary([row(accepted=False)], {})["budget_compliance_rate"])

    def test_cost_is_measured_tokens_times_supplied_prices(self):
        usage = {"model_calls": 2, "calls_with_usage": 2, "input_tokens": 1_000_000, "output_tokens": 500_000}
        cost = self.summary([row(usage=usage, embedding_tokens=1000)], {"input": 2, "output": 4, "embedding": 1})["cost"]
        self.assertEqual(cost["estimated_usd"], 4.001)

    def test_nothing_is_invented_without_prices_or_tokens(self):
        usage = {"model_calls": 2, "calls_with_usage": 2, "input_tokens": 10, "output_tokens": 5}
        self.assertIsNone(self.summary([row(usage=usage)], {})["cost"]["estimated_usd"])
        silent = {"model_calls": 2, "calls_with_usage": 0, "input_tokens": 0, "output_tokens": 0}
        cost = self.summary([row(usage=silent)], {"input": 1, "output": 1})["cost"]
        self.assertEqual((cost["input_tokens"], cost["estimated_usd"]), (None, None))
        offline = self.summary([row(usage=usage)], {"input": 1, "output": 1}, {**LIVE, "mode": "offline"})["cost"]
        self.assertIsNone(offline["estimated_usd"])

    def test_gaps_in_a_cost_estimate_are_named(self):
        usage = {"model_calls": 3, "calls_with_usage": 2, "input_tokens": 10, "output_tokens": 5}
        note = self.summary([row(usage=usage, embedding_tokens=4)], {"input": 1, "output": 1})["cost"]["note"]
        self.assertIn("query embeddings (no price supplied)", note)
        self.assertIn("1 model call(s) that reported no tokens", note)


class DatasetTests(RunningGate, TestCase):
    def test_the_dataset_covers_the_required_kinds_of_request(self):
        cases = runner.load_cases()
        self.assertGreaterEqual(len(cases), 30)
        self.assertEqual(len({case["id"] for case in cases}), len(cases))
        self.assertLessEqual(
            {"normal", "within_budget", "over_budget", "replanning", "missing_information", "invalid_input",
             "fixed_order", "approval", "rejection", "unavailable", "ambiguous_destination", "relevant_retrieval",
             "irrelevant_retrieval", "no_retrieval", "agent_limits"},
            {case["category"] for case in cases},
        )

    def test_the_no_notes_case_is_priced_searched_and_finds_nothing(self):
        [case] = [c for c in runner.load_cases() if c["id"] == "city-without-notes"]
        searches, search = [], store.search

        def spy(vector, model_name, place_code, *args):
            found = search(vector, model_name, place_code, *args)
            searches.append((place_code, found))
            return found

        with mock.patch("trips.knowledge.store.search", spy):
            [outcome], _, _ = runner.evaluate([case])
        self.assertEqual((outcome["status"], outcome["failures"]), ("within_budget", []))
        self.assertEqual(searches, [("IN-1263967", [])])  # Manali, Himachal Pradesh was looked up
        self.assertTrue(KnowledgeChunk.objects.exists())  # in an index that does hold notes
        # The bare name is two places, so it is never priced: that must not count as a pass.
        vague = {**case, "requirements": {**case["requirements"], "stops": [{"city": "Manali", "nights": 2}]}}
        [outcome], _, _ = runner.evaluate([vague])
        self.assertFalse(outcome["application_passed"])

    def test_every_case_passes_offline_and_leaves_no_requests_behind(self):
        with mock.patch("boto3.client") as aws, self.assertLogs("trips", "ERROR"):
            rows, skipped, setup = runner.evaluate(runner.load_cases())
        aws.assert_not_called()
        self.assertEqual({r["id"]: r["failures"] for r in rows if not r["application_passed"]}, {})
        self.assertEqual({r["id"]: r["model_failures"] for r in rows if r["model_task_passed"] is False}, {})
        self.assertEqual([r["id"] for r in rows if r["claims"] or r["budget_problems"]], [])
        self.assertEqual((skipped, setup["mode"]), ([], "offline"))
        self.assertEqual(AgentRequest.objects.count(), 0)

    def test_a_wrong_expectation_fails_the_case(self):
        case = {**runner.load_cases()[0], "expect": {"status": "over_budget", "original_total": 1}}
        rows, _, _ = runner.evaluate([case])
        self.assertFalse(rows[0]["application_passed"])
        self.assertEqual(len(rows[0]["failures"]), 2)

    def test_the_command_writes_both_files_and_compares_runs(self):
        with tempfile.TemporaryDirectory() as folder:
            first, second = Path(folder, "a"), Path(folder, "b")
            call_command("evaluate_agent", case=["over-needs-approval"], output=first, stdout=io.StringIO())
            call_command(
                "evaluate_agent", case=["over-needs-approval"], output=second, compare=first / "results.json",
                stdout=io.StringIO(),
            )
            result = json.loads((second / "results.json").read_text())
            text = (second / "report.md").read_text()
        self.assertEqual((result["metrics"]["application_passed"], result["metrics"]["model_tasks_passed"]), (1, 1))
        self.assertIsNone(result["metrics"]["model_task_success_rate"])  # a stand-in is not a model
        for expected in ("not AI model results", "Stand-in task success", "No case changed", "Limitations",
                         "over-needs-approval"):
            self.assertIn(expected, text)

    def test_live_is_opt_in_and_needs_credentials(self):
        with mock.patch("trips.management.commands.evaluate_agent._has_aws_credentials", return_value=False):
            with mock.patch("boto3.client") as aws, self.assertRaisesMessage(CommandError, "AWS credentials"):
                call_command("evaluate_agent", live=True, stdout=io.StringIO())
        aws.assert_not_called()

    def test_live_runs_skip_the_scripted_cases_and_record_tokens(self):
        """The live path, with the two Bedrock clients replaced."""
        class Model:
            def converse(self, messages, system, tool_config):
                return {
                    "output": {"message": {"role": "assistant", "content": [{"text": "Done."}]}},
                    "stopReason": "end_turn", "usage": {"inputTokens": 120, "outputTokens": 3},
                }

        class Embedder:
            name, tokens, min_score = "fake-live:4", 0, 0.5

            def related(self, query, text):
                return True

            def embed(self, text):
                self.tokens += 5
                return [1.0, 0.0, 0.0, 0.0]

        cases = [c for c in runner.load_cases() if c["id"] in ("over-nothing-fits", "model-unreachable", "notes-metro")]
        with mock.patch("trips.agent_service.make_model", return_value=Model()):
            with mock.patch("trips.knowledge.embeddings.make_embedder", return_value=Embedder()):
                rows, skipped, setup = runner.evaluate(cases, live=True)
        self.assertEqual((skipped, setup["mode"]), (["model-unreachable"], "live"))
        self.assertEqual({r["usage"]["input_tokens"] for r in rows}, {120})
        self.assertEqual({r["embedding_tokens"] for r in rows}, {5})

    def test_a_case_that_needs_a_note_script_is_also_skipped_live(self):
        cases = [c for c in runner.load_cases() if c.get("notes")]
        with mock.patch("trips.knowledge.embeddings.make_embedder") as embedder:
            embedder.return_value = mock.Mock(tokens=0)
            embedder.return_value.name = "x"
            with mock.patch("trips.knowledge.store.ingest"):
                rows, skipped, _ = runner.evaluate(cases, live=True)
        self.assertEqual((rows, len(skipped)), ([], len(cases)))


def reply(text=None, stop_reason="end_turn", calls=()):
    content = [{"toolUse": {"toolUseId": f"t{n}", "name": "plan_trip", "input": trip}} for n, trip in enumerate(calls)]
    content += [] if text is None else [{"text": text}]
    return {
        "output": {"message": {"role": "assistant", "content": content}}, "stopReason": stop_reason,
        "usage": {"inputTokens": 100, "outputTokens": 2},
    }


class Scripted:
    """Gives these replies in every run; an exception in the list is raised."""

    def __init__(self, *replies):
        self.replies = replies

    def converse(self, messages, system, tool_config):
        step = self.replies[min(len(messages) // 2, len(self.replies) - 1)]
        if isinstance(step, Exception):
            raise step
        return step


class Embedder(embeddings.DemoEmbedder):
    """Stands where the Bedrock embedder would, so a "live" run finds notes without AWS."""

    def __init__(self):
        super().__init__()
        self.name = "fake-live"


class NoteIndexTests(RunningGate, TestCase):
    """The evaluation never runs against notes other than the bundled ones."""

    def run_one(self):
        [case] = [c for c in runner.load_cases() if c["id"] == "notes-metro"]
        [row], _, _ = runner.evaluate([case])
        return row

    def test_an_empty_index_is_loaded_first(self):
        self.assertEqual(KnowledgeChunk.objects.count(), 0)
        self.assertTrue(self.run_one()["application_passed"])
        self.assertGreater(KnowledgeChunk.objects.count(), 100)

    def test_a_current_index_is_used_as_it_is(self):
        store.ingest(embeddings.DemoEmbedder())
        before = set(KnowledgeChunk.objects.values_list("pk", flat=True))
        with mock.patch("trips.knowledge.store.ingest", side_effect=AssertionError("ingested again")):
            self.assertTrue(self.run_one()["application_passed"])
        self.assertEqual(set(KnowledgeChunk.objects.values_list("pk", flat=True)), before)

    def assert_refused(self, expected):
        rows = list(KnowledgeChunk.objects.order_by("pk").values_list("pk", "place_code", "content_hash"))
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder, "results")
            with mock.patch("trips.evaluation.runner.run_case", side_effect=AssertionError("a case ran")):
                with self.assertRaisesMessage(CommandError, expected):
                    call_command("evaluate_agent", case=["notes-metro"], output=output, stdout=io.StringIO())
            self.assertFalse(output.exists())
        self.assertEqual(
            list(KnowledgeChunk.objects.order_by("pk").values_list("pk", "place_code", "content_hash")), rows
        )

    def test_rows_from_before_place_codes_stop_the_evaluation_until_reingested(self):
        store.ingest(embeddings.DemoEmbedder())
        total = KnowledgeChunk.objects.count()
        KnowledgeChunk.objects.update(place_code="")  # as migration 0006 leaves them
        self.assert_refused(f"{total} missing, 0 outdated or extra, {total} without a place code")
        self.assert_refused("EMBEDDING_PROVIDER=demo python manage.py ingest_notes")
        with self.settings(EMBEDDING_PROVIDER="demo"):
            call_command("ingest_notes", stdout=io.StringIO())
        self.assertEqual(KnowledgeChunk.objects.filter(place_code="").count(), 0)
        self.assertEqual(KnowledgeChunk.objects.count(), total)
        self.assertTrue(self.run_one()["application_passed"])

    def test_an_incomplete_or_altered_index_stops_the_evaluation(self):
        store.ingest(embeddings.DemoEmbedder())
        KnowledgeChunk.objects.filter(city="Goa").delete()
        self.assert_refused("outdated or extra, 0 without a place code")
        store.ingest(embeddings.DemoEmbedder())
        KnowledgeChunk.objects.filter(pk=KnowledgeChunk.objects.first().pk).update(content_hash="0" * 64)
        self.assert_refused("1 missing, 1 outdated or extra")


class ModelTaskTests(RunningGate, TestCase):
    """A model that adds nothing must not be credited with what the code does by itself."""

    SILENT = {
        "unreachable": (Scripted(ConnectionError("x")), "failed"),
        "times out": (Scripted(TimeoutError()), "timed_out"),
        "empty answer": (Scripted(reply("")), "empty"),
        "cut off": (Scripted(reply("Well", "max_tokens")), "incomplete"),
        "contributes nothing": (Scripted(reply("Done.")), "responded"),
    }

    def evaluate(self, model, cases=None):
        live = [c for c in runner.load_cases() if not runner.needs_script(c) and not c.get("notes")]
        with mock.patch("trips.agent_service.make_model", return_value=model):
            with mock.patch("trips.knowledge.embeddings.make_embedder", return_value=Embedder()):
                rows, skipped, setup = runner.evaluate(cases or live, live=True)
        return rows, report.summarize(rows, skipped, setup, {}, len(rows))

    def test_a_silent_or_useless_model_passes_no_model_task(self):
        for name, (model, outcome) in self.SILENT.items():
            with self.subTest(name):
                rows, metrics = self.evaluate(model)
                self.assertEqual(metrics["model_tasks"], 6)  # none left out because it went wrong
                self.assertEqual((metrics["model_tasks_passed"], metrics["model_task_success_rate"]), (0, 0.0))
                called = {r["model_outcome"] for r in rows} - {"not_called"}
                self.assertEqual(called, {outcome})
                # The code's own work is unaffected, and reported as that and nothing more.
                self.assertEqual({r["id"]: r["failures"] for r in rows if not r["application_passed"]}, {})

    def test_the_same_trip_again_is_no_contribution(self):
        case = [c for c in runner.load_cases() if c["id"] == "over-needs-approval"]
        same = {key: case[0]["requirements"][key] for key in ("origin", "start_date", "travelers", "budget", "stops")}
        rows, _ = self.evaluate(Scripted(reply(stop_reason="tool_use", calls=[same]), reply("Done.")), case)
        self.assertFalse(rows[0]["model_task_passed"])

    def test_a_useful_model_passes_but_not_if_it_then_fails(self):
        case = [c for c in runner.load_cases() if c["id"] == "over-needs-approval"]
        smaller = {
            "origin": "Delhi", "start_date": "2026-12-10", "travelers": 2, "budget": 40000,
            "stops": [{"city": "Jaipur", "nights": 2}],
        }
        asks = reply(stop_reason="tool_use", calls=[smaller])
        rows, metrics = self.evaluate(Scripted(asks, reply("Done.")), case)
        self.assertEqual((rows[0]["model_task_passed"], metrics["model_task_success_rate"]), (True, 1.0))
        rows, _ = self.evaluate(Scripted(asks, TimeoutError()), case)
        self.assertEqual((rows[0]["model_task_passed"], rows[0]["model_outcome"]), (False, "timed_out"))
        self.assertEqual(rows[0]["usage"]["input_tokens"], 100)  # what it did use is kept

    def test_an_unrelated_trip_earns_nothing_however_cheap(self):
        cases = [c for c in runner.load_cases() if c["id"] in ("over-needs-approval", "over-nothing-fits")]
        asked = {"start_date": "2026-12-10", "travelers": 2, "budget": 40000}
        agra = [{"city": "Agra", "nights": 1}]
        for name, trip in {
            "Agra instead of Jaipur and Mumbai": {**asked, "origin": "Delhi", "stops": agra},
            "Agra added to the trip": {**asked, "origin": "Delhi",
                                       "stops": [{"city": "Jaipur", "nights": 1}, *agra]},
            "another starting point": {**asked, "origin": "Mumbai", "stops": [{"city": "Jaipur", "nights": 1}]},
        }.items():
            with self.subTest(name):
                rows, metrics = self.evaluate(Scripted(reply(stop_reason="tool_use", calls=[trip]), reply("Done.")), cases)
                self.assertEqual((metrics["model_tasks"], metrics["model_tasks_passed"]), (2, 0))
                self.assertEqual({r["model_outcome"] for r in rows}, {"responded"})
                self.assertEqual({r["id"]: r["failures"] for r in rows if r["failures"]}, {})

    def test_fewer_of_the_requested_cities_is_still_a_version_of_the_trip(self):
        cases = [c for c in runner.load_cases() if c["id"] in ("over-needs-approval", "over-nothing-fits")]
        smaller = {
            "origin": "Delhi", "start_date": "2026-12-10", "travelers": 2, "budget": 40000,
            "stops": [{"city": "Bombay", "nights": 1}],  # another name for a requested city
        }
        rows, metrics = self.evaluate(Scripted(reply(stop_reason="tool_use", calls=[smaller]), reply("Done.")), cases)
        self.assertEqual(metrics["model_tasks_passed"], 2, [r["model_failures"] for r in rows])

    def test_a_run_that_crashes_keeps_its_time_and_counts_as_failed(self):
        with mock.patch("trips.agent_service.run_agent", side_effect=KeyError("x")):
            with self.assertLogs("trips.agent_service"):
                rows, metrics = self.evaluate(Scripted(reply("Done.")))
        self.assertEqual((metrics["application_passed"] < len(rows), metrics["model_tasks_passed"]), (True, 0))
        self.assertGreater(metrics["latency_seconds"]["runs"], 0)
        self.assertEqual(metrics["latency_seconds"]["runs_without_a_time"], 0)

    def test_every_model_task_needs_something_only_the_model_can_do(self):
        for case in runner.load_cases():
            if "model_expect" in case:
                self.assertTrue(set(checks.GOALS) & set(case["model_expect"]), case["id"])
                self.assertFalse(runner.needs_script(case), case["id"])
            self.assertFalse(set(checks.GOALS) & set(case["expect"]), case["id"])
