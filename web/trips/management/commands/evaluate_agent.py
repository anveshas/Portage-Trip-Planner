"""Runs the evaluation cases and writes results.json and report.md."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from trips import gate
from trips.evaluation import report, runner


def _price(option, variable):
    value = option if option is not None else os.environ.get(variable) or None
    if value is None:
        return None
    try:
        number = float(value)
    except ValueError:
        raise CommandError(f"{variable} must be a number of US dollars per million tokens") from None
    if not 0 <= number < float("inf"):
        raise CommandError(f"{variable} must be a number of US dollars per million tokens")
    return number


def _has_aws_credentials():
    import boto3

    return boto3.session.Session().get_credentials() is not None


def _clean(row):
    """Nothing wrong on any measure."""
    return (row["application_passed"] and row["model_task_passed"] is not False
            and not row["claims"] and not row["budget_problems"])


class Command(BaseCommand):
    help = "Evaluate the trip assistant. Offline by default; --live calls Bedrock and costs money."

    def add_arguments(self, parser):
        parser.add_argument("--live", action="store_true", help="use the real Bedrock models (costs money)")
        parser.add_argument("--case", action="append", help="run only this case id; may be repeated")
        parser.add_argument("--output", type=Path, help="folder for the results (default eval_results/<time>-<mode>)")
        parser.add_argument("--compare", type=Path, help="an earlier results.json to compare with")
        parser.add_argument("--strict", action="store_true", help="exit with an error if any case fails")
        for name in ("input", "output", "embedding"):
            parser.add_argument(f"--price-{name}", help=f"USD per million {name} tokens")

    def handle(self, *args, live, case, output, compare, strict, **options):
        prices = {
            name: _price(options[f"price_{name}"], f"EVAL_PRICE_{name.upper()}_PER_MTOK")
            for name in ("input", "output", "embedding")
        }
        cases = runner.load_cases()
        dataset_size = len(cases)
        if case:
            unknown = set(case) - {item["id"] for item in cases}
            if unknown:
                raise CommandError(f"no such case: {', '.join(sorted(unknown))}")
            cases = [item for item in cases if item["id"] in case]
        previous = json.loads(compare.read_text()) if compare else None
        try:
            if not gate.healthy():
                raise CommandError("the Go planner is not healthy")
        except (OSError, ValueError) as exc:
            raise CommandError("the Go planner cannot be reached; check GATE_URL") from exc
        if live:
            if not _has_aws_credentials():
                raise CommandError("--live needs AWS credentials, and none were found")
            self.stdout.write(f"LIVE: {len(cases)} cases against Bedrock. This costs money.")

        try:
            rows, skipped, setup = runner.evaluate(
                cases, live, progress=lambda row: self.stdout.write(f"{'pass' if _clean(row) else 'FAIL'}  {row['id']}")
            )
        except runner.StaleNotes as exc:
            raise CommandError(str(exc)) from exc
        now = datetime.now(timezone.utc)
        result = {
            "run_at": now.isoformat(timespec="seconds"),
            "metrics": report.summarize(rows, skipped, setup, prices, dataset_size),
            "cases": rows,
        }
        folder = output or Path("eval_results") / f"{now:%Y%m%dT%H%M%SZ}-{setup['mode']}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "results.json").write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        comparison = report.compare(result, previous) if previous else None
        (folder / "report.md").write_text(report.markdown(result, comparison), encoding="utf-8")
        metrics = result["metrics"]
        tasks = "model tasks" if live else "stand-in tasks"
        self.stdout.write(
            f"application {metrics['application_passed']}/{metrics['cases_run']}, "
            f"{tasks} {metrics['model_tasks_passed']}/{metrics['model_tasks']}, "
            f"budget problems {metrics['budget_problems']}, unsupported claims {metrics['unsupported_claims']}. "
            f"Report: {folder / 'report.md'}"
        )
        if strict and not all(map(_clean, rows)):
            raise CommandError("some cases failed")
