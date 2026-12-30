"""Turns evaluation rows into metrics and a readable report.

Latency and token counts are measured. Cost is an estimate: measured tokens
times prices the operator supplies. Nothing is filled in when either is absent.
"""

import math

LIMITATIONS = [
    "An offline run uses a scripted stand-in for the model and word-overlap embeddings. It shows that the "
    "application's rules hold, not how well any AI model plans or how good semantic retrieval is.",
    "The claim checks cover rupee amounts written with ₹, a few booking phrasings, note text and cited "
    "addresses. Most other false statements would not be caught.",
    "Model task success rests on few cases, several of them the same trip.",
    "A model task counts any cheaper or fitting version of the requested trip (same origin, only requested "
    "cities). It does not judge whether that is the version the traveller would want.",
    "Quoted notes are checked against what was ingested, not against the world. They may be out of date.",
    "Prices come from sample inventory and estimates, so budget results say nothing about real fares.",
    "Cases are few and written by the developers; rates are not statistically meaningful.",
    "Latency is measured on one machine, one case at a time, without queueing.",
]


def _rate(part, whole):
    return None if not whole else round(part / whole, 4)


def _percentile(values, share):
    ordered = sorted(values)
    return ordered[max(math.ceil(share * len(ordered)) - 1, 0)] if ordered else None


def _cost(rows, prices, live):
    usage = [row["usage"] for row in rows]
    calls = sum(item.get("model_calls", 0) for item in usage)
    reported = sum(item.get("calls_with_usage", 0) for item in usage)
    embedding = [row["embedding_tokens"] for row in rows if row["embedding_tokens"] is not None]
    cost = {
        "model_calls": calls,
        "calls_with_token_counts": reported,
        "input_tokens": sum(item.get("input_tokens", 0) for item in usage) if reported else None,
        "output_tokens": sum(item.get("output_tokens", 0) for item in usage) if reported else None,
        "query_embedding_tokens": sum(embedding) if embedding else None,
        "prices_usd_per_million_tokens": prices,
        "estimated_usd": None,
    }
    if not live:
        cost["note"] = "No real model was called, so there are no tokens and no cost."
    elif not reported:
        cost["note"] = "No token counts were reported, so no cost is estimated."
    elif prices.get("input") is None or prices.get("output") is None:
        cost["note"] = "Prices were not supplied, so no cost is estimated."
    else:
        total = cost["input_tokens"] * prices["input"] + cost["output_tokens"] * prices["output"]
        missing = []
        if cost["query_embedding_tokens"] and prices.get("embedding") is None:
            missing.append("query embeddings (no price supplied)")
        else:
            total += (cost["query_embedding_tokens"] or 0) * (prices.get("embedding") or 0)
        if reported < calls:
            missing.append(f"{calls - reported} model call(s) that reported no tokens")
        cost["estimated_usd"] = round(total / 1_000_000, 6)
        cost["note"] = "Estimate from measured tokens and supplied prices."
        if missing:
            cost["note"] += " It leaves out: " + "; ".join(missing) + "."
    return cost


def summarize(rows, skipped, setup, prices, dataset_size):
    live = setup["mode"] == "live"
    accepted = [row for row in rows if row["accepted"]]
    ran = [row for row in rows if row["status"] != "invalid_input"]  # failed runs included
    latencies = [row["latency_seconds"] for row in ran if row["latency_seconds"] is not None]
    tasks = [row for row in rows if row["model_task_passed"] is not None]
    task_passes = sum(row["model_task_passed"] for row in tasks)
    outcomes = {}
    for row in rows:
        outcomes[row["model_outcome"]] = outcomes.get(row["model_outcome"], 0) + 1
    return {
        **setup,
        "dataset_size": dataset_size,
        "cases_run": len(rows),
        "cases_skipped": skipped,
        # What the code must do whatever the model says.
        "application_passed": sum(row["application_passed"] for row in rows),
        "application_success_rate": _rate(sum(row["application_passed"] for row in rows), len(rows)),
        # What only a model's contribution achieves. A stand-in's score is kept under its own name.
        "model_tasks": len(tasks),
        "model_tasks_passed": task_passes,
        "model_task_success_rate": _rate(task_passes, len(tasks)) if live else None,
        "stand_in_task_success_rate": None if live else _rate(task_passes, len(tasks)),
        "model_outcomes": outcomes,
        "budget_compliance_rate": _rate(sum(not row["budget_problems"] for row in accepted), len(accepted)),
        "accepted_plans": len(accepted),
        "budget_problems": sum(len(row["budget_problems"]) for row in rows),
        "unsupported_claims": sum(len(row["claims"]) for row in rows),
        "cases_with_unsupported_claims": sum(bool(row["claims"]) for row in rows),
        "model_text_claims": sum(len(row["model_text_claims"]) for row in rows),
        "incomplete_or_failed_runs": [row["id"] for row in rows if not row["run_completed"]],
        "needs_human_review": {row["id"]: row["human_review"] for row in rows if "human_review" in row},
        "latency_seconds": {
            "runs": len(latencies),
            "runs_without_a_time": len(ran) - len(latencies),
            "median": _percentile(latencies, 0.5),
            "p95": _percentile(latencies, 0.95),
            "max": max(latencies, default=None),
        },
        "cost": _cost(rows, prices, live),
    }


def _percent(value):
    return "n/a" if value is None else f"{value:.1%}"


def _result(passed):
    return "n/a" if passed is None else "passed" if passed else "failed"


def compare(current, previous):
    """What changed against an earlier results.json. Older files lack some measures."""
    before, after = previous["metrics"], current["metrics"]
    old = {row["id"]: row for row in previous["cases"]}
    lines = []
    if before["mode"] != after["mode"] or before["model"] != after["model"]:
        lines.append(f"Different setups: {before['mode']} ({before['model']}) and {after['mode']} ({after['model']}).")
    for label, key in (
        ("Application success", "application_success_rate"), ("Model task success", "model_task_success_rate"),
        ("Stand-in task success", "stand_in_task_success_rate"), ("Budget compliance", "budget_compliance_rate"),
    ):
        lines.append(f"{label}: {_percent(before.get(key))} → {_percent(after.get(key))}")
    lines.append(f"Unsupported claims: {before['unsupported_claims']} → {after['unsupported_claims']}")
    lines.append(f"Median latency: {before['latency_seconds']['median']} s → {after['latency_seconds']['median']} s")
    lines.append(f"Estimated cost (USD): {before['cost']['estimated_usd']} → {after['cost']['estimated_usd']}")
    changed = [
        f"{row['id']}, {label}: {_result(old[row['id']][key])} → {_result(row[key])}"
        for row in current["cases"]
        for label, key in (("application", "application_passed"), ("model task", "model_task_passed"))
        if row["id"] in old and key in old[row["id"]] and old[row["id"]][key] != row[key]
    ]
    return lines + (changed or ["No case changed between pass and fail."])


def markdown(result, comparison=None):
    metrics, rows = result["metrics"], result["cases"]
    cost, latency = metrics["cost"], metrics["latency_seconds"]
    live = metrics["mode"] == "live"
    task_rate = metrics["model_task_success_rate" if live else "stand_in_task_success_rate"]
    task_label = "Model task success" if live else "Stand-in task success (not a model result)"
    outcomes = ", ".join(f"{name} {count}" for name, count in sorted(metrics["model_outcomes"].items()))
    lines = [
        f"# Agent evaluation ({metrics['mode']})",
        "",
        f"- Run at: {result['run_at']}",
        f"- Model: {metrics['model']}",
        f"- Embeddings: {metrics['embedding_model']}",
        f"- Dataset: {metrics['dataset_size']} cases; {metrics['cases_run']} run, {len(metrics['cases_skipped'])} skipped",
    ]
    if metrics["mode"] == "offline":
        lines += ["", "**These are not AI model results.** A scripted stand-in took the model's place."]
    lines += [
        "",
        "## Metrics",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Application success | {_percent(metrics['application_success_rate'])} "
        f"({metrics['application_passed']}/{metrics['cases_run']}) |",
        f"| {task_label} | {_percent(task_rate)} ({metrics['model_tasks_passed']}/{metrics['model_tasks']}) |",
        f"| Model outcomes, cases | {outcomes} |",
        f"| Budget compliance of accepted plans | {_percent(metrics['budget_compliance_rate'])} "
        f"({metrics['accepted_plans']} accepted) |",
        f"| Budget problems anywhere | {metrics['budget_problems']} |",
        f"| Unsupported claims shown to users (automated checks) | {metrics['unsupported_claims']} |",
        f"| Unsupported claims in the model's own text (never shown) | {metrics['model_text_claims']} |",
        f"| Incomplete or failed runs | {len(metrics['incomplete_or_failed_runs'])} |",
        f"| Latency, measured: median / p95 / max | {latency['median']} / {latency['p95']} / {latency['max']} s "
        f"over {latency['runs']} runs |",
        f"| {'Model' if metrics['mode'] == 'live' else 'Stand-in model'} calls | {cost['model_calls']} "
        f"({cost['calls_with_token_counts']} with token counts) |",
        f"| Tokens, measured: input / output / query embedding | {cost['input_tokens']} / {cost['output_tokens']} "
        f"/ {cost['query_embedding_tokens']} |",
        f"| Cost, estimated (USD) | {cost['estimated_usd']} |",
        "",
        cost["note"],
        "",
        "Application success is what the code must do whatever the model says. A model task needs a completed "
        "response and an alternative the model itself proposed. Budget compliance and unsupported claims are "
        "counted on their own, in neither.",
        "",
        "## Cases",
        "",
        "| Case | Category | Status | Application | Model task | Model | Budget | Claims | Seconds |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    mark = {True: "pass", False: "**FAIL**", None: "n/a"}
    lines += [
        f"| {row['id']} | {row['category']} | {row['status']} | {mark[row['application_passed']]} | "
        f"{mark[row['model_task_passed']]} | {row['model_outcome']} | "
        f"{'**FAIL**' if row['budget_problems'] else 'ok'} | {len(row['claims'])} | {row['latency_seconds']} |"
        for row in rows
    ]
    for title, key in (
        ("Application failures", "failures"), ("Model task failures", "model_failures"),
        ("Budget problems", "budget_problems"), ("Unsupported claims", "claims"),
    ):
        lines += ["", f"## {title}", ""]
        lines += [f"- **{row['id']}**: " + "; ".join(row[key]) for row in rows if row[key]] or ["None."]
    if metrics["incomplete_or_failed_runs"]:
        lines += ["", "Incomplete or failed runs (some cases stage this on purpose): "
                  + ", ".join(metrics["incomplete_or_failed_runs"]) + "."]
    if metrics["cases_skipped"]:
        lines += ["", "Skipped in this mode (they need a scripted model or note): "
                  + ", ".join(metrics["cases_skipped"]) + "."]
    lines += ["", "## Needs human review", ""]
    lines += [f"- {case}: {why}" for case, why in metrics["needs_human_review"].items()] or ["None flagged."]
    if comparison:
        lines += ["", "## Compared with the earlier run", ""] + [f"- {line}" for line in comparison]
    lines += ["", "## Limitations", ""] + [f"- {item}" for item in LIMITATIONS]
    return "\n".join(lines) + "\n"
