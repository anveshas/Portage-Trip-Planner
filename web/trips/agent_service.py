"""Queues agent runs, runs them, and keeps what a visitor may approve.

The engine in trips/agent decides what may be accepted. This module stores its
result against the visitor's session and records their explicit decisions.
Callers never supply a plan: they name one that is already stored.

A web request only queues a run. `manage.py run_agent_worker` claims it, so no
web worker waits for the model. A run that is never claimed, or whose worker
dies, is marked failed once its time is up. Nothing is retried by itself.
"""

import hashlib
import json
import logging
import time
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from trips.agent.demo import DemoModel
from trips.agent.fake import FakeModel, answer
from trips.agent.loop import run_agent
from trips.agent.model import BedrockModel
from trips.agent.tools import run_tool
from trips.knowledge import embeddings, store
from trips.models import AgentRequest

logger = logging.getLogger(__name__)

State = AgentRequest.State
ACTIVE = (State.QUEUED, State.RUNNING)

# The only prompt. The trip itself reaches the engine as structured requirements.
PROMPT = "Plan the trip given in the user's requirements."
NEVER_STARTED = "The trip assistant is not available right now. Try again in a minute."
TIMED_OUT = "Planning took too long or was interrupted. Nothing has been booked. Try again."
FAILED = "Planning failed, so no plan is offered. Nothing has been booked or reserved."


class AgentUnavailable(Exception):
    pass


class NotFound(Exception):
    pass


class Expired(Exception):
    pass


class Conflict(Exception):
    pass


class TooMany(Exception):
    pass


class _Deadline:
    """Stops asking the model once the run has used its time."""

    def __init__(self, model, seconds):
        self._model = model
        self._ends = time.monotonic() + seconds

    def converse(self, messages, system, tool_config):
        if time.monotonic() >= self._ends:
            raise TimeoutError("the agent run used its time")
        return self._model.converse(messages, system, tool_config)


def _timed_tools(seconds):
    """The gate tools, refused once the run is long overdue, so a run always ends."""
    ends = time.monotonic() + seconds

    def run(name, arguments):
        if time.monotonic() >= ends:
            raise TimeoutError("the agent run used its time")
        return run_tool(name, arguments)

    return run


def enabled():
    return settings.AGENT_PROVIDER in ("bedrock", "demo")


def require_enabled():
    if not enabled():
        raise AgentUnavailable("The trip assistant is not switched on.")


def make_model():
    if settings.AGENT_PROVIDER == "demo":
        return DemoModel(settings.AGENT_DEMO_DELAY)
    from botocore.config import Config

    config = Config(connect_timeout=3, read_timeout=20, retries={"max_attempts": 1})
    return _Deadline(BedrockModel(config), settings.AGENT_DEADLINE_SECONDS)


# Queueing (called by web requests).

def _dedupe_key(submission_id, payload):
    """The same submission of the same trip, or "" when the caller sent no id."""
    if not submission_id:
        return ""
    text = json.dumps([submission_id, payload["requirements"], payload["interests"]], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


def _same_trip(record, payload):
    return all(record.payload.get(key, "") == payload[key] for key in ("requirements", "interests"))


def submit(session_key, requirements, missing, form, submission_id="", interests=""):
    """Queue a run and return its record. A repeated submission returns the first one.

    requirements comes from agent_input. With something missing there is nothing
    to run, so the engine's wording of what to ask is stored at once.
    """
    require_enabled()
    payload = {"requirements": requirements, "missing": missing, "form": form, "interests": interests}
    dedupe_key = _dedupe_key(submission_id, payload)
    now = timezone.now()
    expire_stale()  # for everyone: abandoned runs must not fill the queue
    mine = AgentRequest.objects.filter(session_key=session_key)
    if dedupe_key:
        earlier = mine.filter(dedupe_key=dedupe_key).first()
        if earlier and earlier.state != State.FAILED and not _expired(earlier):
            return earlier
        mine.filter(dedupe_key=dedupe_key).update(dedupe_key="")
    active = mine.filter(state__in=ACTIVE).first()
    if active:
        if _same_trip(active, payload):
            return active
        raise Conflict("Your previous trip is still being planned. Wait for it to finish.")
    recent = AgentRequest.objects.filter(created_at__gte=now - timedelta(minutes=1))
    if (recent.filter(session_key=session_key).count() >= settings.AGENT_SESSION_LIMIT
            or recent.count() >= settings.AGENT_GLOBAL_LIMIT
            or AgentRequest.objects.filter(state=State.QUEUED).count() >= settings.AGENT_QUEUE_LIMIT):
        raise TooMany("Too many requests. Wait a minute and try again.")

    record = AgentRequest(session_key=session_key, payload=payload, dedupe_key=dedupe_key)
    if missing:
        # The engine calls no tool here, so no model is needed either.
        result = run_agent(PROMPT, FakeModel(answer("-")), requirements=requirements)
        record.state, record.data = State.COMPLETED, _stored(result, payload)
    try:
        with transaction.atomic():
            record.save(force_insert=True)
    except IntegrityError:  # another request got there between the checks and here
        other = (dedupe_key and mine.filter(dedupe_key=dedupe_key).first()) or mine.filter(state__in=ACTIVE).first()
        if other and _same_trip(other, payload):
            return other
        raise Conflict("Your previous trip is still being planned. Wait for it to finish.") from None
    return record


def retry(session_key, request_id):
    """Queue the same stored trip again, for a run that failed or did not finish."""
    record = get(session_key, request_id)
    if not retryable(record):
        raise Conflict("That trip does not need to be run again.")
    payload = record.payload
    return submit(
        session_key, payload["requirements"], payload["missing"], payload["form"],
        interests=payload.get("interests", ""),
    )


def retryable(record):
    if record.state == State.FAILED:
        return True
    return record.state == State.COMPLETED and bool(
        record.data.get("status") == "failed" or record.data.get("incomplete")
    )


def expire_stale(**only):
    """Fail runs whose worker died or that no worker picked up."""
    now = timezone.now()
    AgentRequest.objects.filter(state=State.RUNNING, lease_expires_at__lt=now, **only).update(
        state=State.FAILED, error=TIMED_OUT, claim=""
    )
    queued_since = now - timedelta(seconds=settings.AGENT_QUEUE_TIMEOUT_SECONDS)
    AgentRequest.objects.filter(state=State.QUEUED, created_at__lt=queued_since, **only).update(
        state=State.FAILED, error=NEVER_STARTED
    )


def delete_old():
    AgentRequest.objects.filter(
        created_at__lt=timezone.now() - timedelta(seconds=settings.AGENT_TTL_SECONDS * 2)
    ).delete()


# Running (called by the worker).

def claim_next():
    """Take the oldest queued run, or None. Safe with any number of workers."""
    while True:
        # Not one that has already waited too long: its visitor has been told to try again.
        since = timezone.now() - timedelta(seconds=settings.AGENT_QUEUE_TIMEOUT_SECONDS)
        waiting = AgentRequest.objects.filter(state=State.QUEUED, created_at__gte=since)
        pk = waiting.order_by("created_at").values_list("pk", flat=True).first()
        if pk is None:
            return None
        claim = uuid.uuid4().hex
        lease = timezone.now() + timedelta(seconds=settings.AGENT_LEASE_SECONDS)
        if AgentRequest.objects.filter(pk=pk, state=State.QUEUED).update(
            state=State.RUNNING, claim=claim, lease_expires_at=lease
        ):
            return AgentRequest.objects.get(pk=pk)


def retriever(interests=""):
    """How a run looks up destination notes."""
    return lambda cities: store.retrieve(embeddings.make_embedder(), cities, interests)


def run(record, model=None, retrieve=None):
    """Run a claimed record. The result is kept only if this claim still owns it.

    Returns the engine's result, or None if the run failed.
    """
    payload = record.payload
    result = None
    try:
        require_enabled()
        result = run_agent(
            PROMPT, model or make_model(), run_tool=_timed_tools(settings.AGENT_DEADLINE_SECONDS + 15),
            requirements=payload["requirements"], retrieve=retrieve or retriever(payload.get("interests", "")),
        )
        logger.info("agent run: %s, usage %s", result.status, result.usage)
        outcome = {"state": State.COMPLETED, "data": _stored(result, payload)}
    except Exception as exc:  # the type only: messages could carry trip details
        logger.error("agent run failed: %s", type(exc).__name__)
        outcome = {"state": State.FAILED, "error": FAILED}
    kept = AgentRequest.objects.filter(pk=record.pk, state=State.RUNNING, claim=record.claim).update(**outcome)
    if not kept:
        logger.warning("an agent run finished after it had been given up")
    return result


# Reading and deciding.

def _public_plan(plan):
    """The parts of a plan a visitor may see. booked is left out: nothing is reserved."""
    if not plan:
        return None
    def pick(item, *names):
        return {name: item[name] for name in names}

    lines = plan.get("lines")
    return {
        **pick(plan, "route", "total", "travelers", "fare_notice"),
        "legs": [pick(leg, "date", "carrier", "from_name", "to_name", "total", "source") for leg in plan["legs"]],
        "stays": [
            pick(stay, "city_name", "name", "check_in", "nights", "room_total", "source") for stay in plan["stays"]
        ],
        "costs": [
            pick(line, "label", "amount")
            for line in (lines if isinstance(lines, list) else [])
            if isinstance(line, dict) and line.get("counted") is True
            and isinstance(line.get("label"), str) and type(line.get("amount")) is int
        ],
    }


def _priced(plan, budget):
    public = _public_plan(plan)
    if public:
        public["over_by"] = max(public["total"] - budget, 0)
        public["fits_budget"] = public["over_by"] == 0
    return public


def _sources(retrieval):
    """The notes shown with a result: quoted text and where it came from."""
    if retrieval is None or retrieval.status == "off":
        return None
    return {
        "status": retrieval.status,
        "notes": [{key: value for key, value in note.items() if key != "score"} for note in retrieval.notes],
        "without": retrieval.without,
        "semantic": not retrieval.embedding_model.startswith("demo-"),
    }


def _stored(result, payload):
    requirements, missing = payload["requirements"], payload["missing"]
    budget = requirements.get("budget", 0)
    return {
        "incomplete": bool(result.stopped),
        "status": result.status,
        "answer": result.answer,
        "sources": _sources(result.retrieval),
        "requirements": None if missing else requirements,
        "missing": missing,
        "original": _priced(result.original, budget),
        "plan": _priced(result.plan, budget),
        "plan_changes": (result.comparison or {}).get("changes", []),
        "alternatives": [
            {
                "id": f"a{number}",
                "plan": _priced(proposal["plan"], budget),
                "changes": proposal["comparison"]["changes"],
                "saves": proposal["comparison"]["saves"],
                "costs_more": proposal["comparison"]["costs_more"],
            }
            for number, proposal in enumerate(result.proposals, 1)
        ],
    }


def _expired(record):
    return record.created_at < timezone.now() - timedelta(seconds=settings.AGENT_TTL_SECONDS)


def _overdue(record):
    now = timezone.now()
    if record.state == State.RUNNING:
        return record.lease_expires_at < now
    return record.state == State.QUEUED and record.created_at < now - timedelta(
        seconds=settings.AGENT_QUEUE_TIMEOUT_SECONDS
    )


def get(session_key, request_id):
    """The visitor's own request. Another visitor's looks the same as none."""
    record = AgentRequest.objects.filter(pk=request_id, session_key=session_key).first() if session_key else None
    if not record:
        raise NotFound("That trip request was not found.")
    if _expired(record):
        raise Expired("That trip request has expired. Submit the trip again for current prices.")
    if _overdue(record):  # polling writes nothing until there is something to fail
        expire_stale(pk=record.pk)
        record.refresh_from_db()
    return record


def decide(session_key, request_id, alternative_id, action):
    """Approve or reject one stored alternative. Repeating a decision changes nothing."""
    record = get(session_key, request_id)
    if record.state != State.COMPLETED:
        raise Conflict("That trip has no finished result to decide on.")
    if alternative_id not in [item["id"] for item in record.data["alternatives"]]:
        raise NotFound("That alternative was not found.")
    if action == "approve":
        if record.approved == alternative_id:
            return record
        if record.approved:
            raise Conflict("You have already approved another alternative.")
        if alternative_id in record.rejected:
            raise Conflict("You have already rejected that alternative.")
        change = {"approved": alternative_id}
    else:
        if alternative_id in record.rejected:
            return record
        if record.approved == alternative_id:
            raise Conflict("You have already approved that alternative.")
        change = {"rejected": [*record.rejected, alternative_id]}
    # Only if nobody else decided since it was read, in any process.
    updated = AgentRequest.objects.filter(pk=record.pk, version=record.version).update(
        version=record.version + 1, **change
    )
    if not updated:
        raise Conflict("This trip changed while you were deciding. Check it and try again.")
    record.refresh_from_db()
    return record


def view(record):
    """What the page and the API show. Built only from stored, checked values."""
    data = record.data if record.state == State.COMPLETED else {}
    base = {
        "request_id": str(record.pk),
        "state": record.state,
        "message": record.error,
        "can_retry": retryable(record),
        "booking_confirmed": False,
    }
    if not data:
        return {
            **base, "status": None, "answer": "", "requirements": record.payload.get("requirements"),
            "missing": [], "unsupported": [], "original": None, "plan": None, "keeps_requirements": None,
            "sources": None,
            "alternatives": [], "decided": False, "accepted": None,
        }
    alternatives = [
        {
            **item,
            "state": "approved" if record.approved == item["id"]
            else "rejected" if item["id"] in record.rejected else "pending",
        }
        for item in data["alternatives"]
    ]
    accepted = next((item for item in alternatives if item["state"] == "approved"), None)
    if accepted:
        final = {"plan": accepted["plan"], "changes": accepted["changes"], "approved_by_you": True}
    elif data["status"] == "within_budget":
        final = {"plan": data["plan"], "changes": data["plan_changes"], "approved_by_you": False}
    else:
        final = None
    return {
        **base,
        "status": data["status"],
        "answer": data["answer"],
        "sources": data.get("sources"),
        "requirements": data.get("requirements"),
        "missing": [item for item in data["missing"] if not item.startswith("unsupported:")],
        "unsupported": [item.removeprefix("unsupported:") for item in data["missing"] if item.startswith("unsupported:")],
        "original": data.get("original"),
        "plan": data.get("plan"),
        "alternatives": alternatives,
        # A plan that keeps the requirements but is neither the original nor accepted.
        "keeps_requirements": data.get("plan") if not final and data.get("plan") != data.get("original") else None,
        "decided": bool(record.approved or record.rejected),
        "accepted": final,
    }
