"""The agent's page and JSON API.

Both are CSRF protected: stored trips belong to the session cookie.
"""

import json

from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from trips import agent_input, agent_service, views

MAX_BODY = 8 * 1024
_SESSION_MARK = "portage_agent"
_STATUS = {
    agent_input.InvalidInput: 400,
    agent_service.NotFound: 404,
    agent_service.Conflict: 409,
    agent_service.Expired: 410,
    agent_service.TooMany: 429,
    agent_service.AgentUnavailable: 503,
}
_ERRORS = tuple(_STATUS)


class _TooLarge(Exception):
    pass


def _check_size(request):
    length = request.META.get("CONTENT_LENGTH") or "0"
    if not length.isdigit() or int(length) > MAX_BODY:
        raise _TooLarge


def _own_session(request):
    """The session key, if this visitor's session still holds agent trips."""
    return request.session.session_key if request.session.get(_SESSION_MARK) else None


def _start_session(request):
    if not _own_session(request):
        request.session[_SESSION_MARK] = True
        request.session.save()
    return request.session.session_key


def _json(body, status=200):
    response = JsonResponse(body, status=status)
    response["Cache-Control"] = "no-store"
    return response


def _body(request):
    _check_size(request)
    if request.content_type != "application/json" or len(request.body) > MAX_BODY:
        raise agent_input.InvalidInput("Send a small JSON object with Content-Type application/json.")
    try:
        body = json.loads(request.body)
    except (ValueError, RecursionError):
        raise agent_input.InvalidInput("The request body is not valid JSON.") from None
    if not isinstance(body, dict):
        raise agent_input.InvalidInput("The request body must be a JSON object.")
    return body


def _api(handler):
    def wrapped(request, *args, **kwargs):
        try:
            return handler(request, *args, **kwargs)
        except _TooLarge:
            return _json({"error": "The request is too large."}, 413)
        except _ERRORS as exc:
            return _json({"error": str(exc)}, _STATUS[type(exc)])

    return wrapped


@require_GET
@never_cache
def api_csrf(request):
    return _json({"csrf_token": get_token(request)})


@require_POST
@_api
def api_submit(request):
    body = _body(request)
    if not {"requirements"} <= set(body) <= {"requirements", "submission_id", "interests"}:
        raise agent_input.InvalidInput('Send "requirements" and, optionally, "submission_id" and "interests".')
    submission_id = _submission_id(body.get("submission_id", ""))
    requirements, missing = agent_input.from_data(body["requirements"])
    agent_input.refuse_past(requirements)
    interests = agent_input.interests(body.get("interests"))
    agent_service.require_enabled()
    record = agent_service.submit(_start_session(request), requirements, missing, {}, submission_id, interests)
    return _queued(record)


def _submission_id(value):
    if not isinstance(value, str) or len(value) > 64:
        raise agent_input.InvalidInput("submission_id must be text of at most 64 characters.")
    return value


def _queued(record):
    pending = record.state in agent_service.ACTIVE
    response = _json(agent_service.view(record), 202 if pending else 201)
    response["Location"] = reverse("agent-api-detail", args=[record.pk])
    return response


@require_GET
@_api
def api_status(request, request_id):
    """What polling reads: small, and nothing but the state."""
    record = agent_service.get(_own_session(request), request_id)
    return _json({"state": record.state, "message": record.error})


@require_POST
@_api
def api_retry(request, request_id):
    _check_size(request)
    return _queued(agent_service.retry(_own_session(request), request_id))


@require_GET
@_api
def api_detail(request, request_id):
    return _json(agent_service.view(agent_service.get(_own_session(request), request_id)))


@require_POST
@_api
def api_decide(request, request_id, alternative_id):
    body = _body(request)
    if set(body) != {"action"} or body["action"] not in ("approve", "reject"):
        raise agent_input.InvalidInput('Send {"action": "approve"} or {"action": "reject"}.')
    record = agent_service.decide(_own_session(request), request_id, alternative_id, body["action"])
    return _json(agent_service.view(record))


def _render(request, record=None, form=None, error="", status=200):
    payload = record.payload if record else {}
    response = views.render_page(
        request,
        form=form or payload.get("form"),
        error=error,
        agent=agent_service.view(record) if record else None,
        status=status,
    )
    response["Cache-Control"] = "no-store"
    return response


def _page_error(request, exc, record=None, form=None):
    if isinstance(exc, _TooLarge):
        return _render(request, error="The request is too large.", status=413)
    return _render(request, record, form, str(exc), _STATUS[type(exc)])


@require_http_methods(["GET", "POST"])
def page_submit(request):
    if request.method == "GET":
        return redirect("home")
    form = {}
    try:
        _check_size(request)
        form = {key: value[:agent_input.MAX_INTERESTS if key == "interests" else agent_input.MAX_CITY_TEXT]
                for key, value in request.POST.items()
                if key not in ("csrfmiddlewaretoken", "submission_id")}
        submission_id = _submission_id(request.POST.get("submission_id", ""))
        requirements, missing = agent_input.from_form(request.POST)
        agent_input.refuse_past(requirements)
        interests = agent_input.interests(request.POST.get("interests"))
        agent_service.require_enabled()
        record = agent_service.submit(
            _start_session(request), requirements, missing, form, submission_id, interests
        )
    except (_TooLarge, *_ERRORS) as exc:
        return _page_error(request, exc, form=form)
    return redirect("agent-trip", request_id=record.pk)


@require_GET
def page_detail(request, request_id):
    try:
        record = agent_service.get(_own_session(request), request_id)
    except _ERRORS as exc:
        return _page_error(request, exc)
    return _render(request, record)


@require_POST
def page_retry(request, request_id):
    try:
        _check_size(request)
        record = agent_service.retry(_own_session(request), request_id)
    except (_TooLarge, *_ERRORS) as exc:
        return _page_error(request, exc)
    return redirect("agent-trip", request_id=record.pk)


@require_POST
def page_decide(request, request_id, alternative_id):
    try:
        _check_size(request)
        action = request.POST.get("action")
        if action not in ("approve", "reject"):
            raise agent_input.InvalidInput("Choose approve or reject.")
        agent_service.decide(_own_session(request), request_id, alternative_id, action)
    except (_TooLarge, *_ERRORS) as exc:
        record = None
        if isinstance(exc, agent_service.Conflict):
            try:
                record = agent_service.get(_own_session(request), request_id)
            except _ERRORS:
                pass
        return _page_error(request, exc, record)
    return redirect("agent-trip", request_id=request_id)
