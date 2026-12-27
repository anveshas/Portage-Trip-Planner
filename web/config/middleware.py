from trips import views

_HEALTH_VIEWS = {"/health": views.health, "/health/ready": views.ready}


class HealthCheckMiddleware:
    """Answer GET /health and /health/ready before host validation.

    Platform health checkers (Docker's HEALTHCHECK, a host's load balancer) call
    the container directly, often with an internal address as the Host header,
    which ALLOWED_HOSTS rejects with 400, so a healthy service looks broken.
    These two read-only views never use the host, so they are answered here,
    first in MIDDLEWARE, before anything calls request.get_host(). Every other
    path and method goes through the full middleware stack as before.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        view = _HEALTH_VIEWS.get(request.path_info)
        if view is not None and request.method in ("GET", "HEAD"):
            return view(request)
        return self.get_response(request)
