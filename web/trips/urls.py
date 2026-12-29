from django.urls import path

from trips import agent_views, views

urlpatterns = [
    path("", views.home, name="home"),
    path("api/v1/plan", views.plan_api, name="plan-api"),
    path("api/v1/cities", views.city_search, name="city-search"),
    path("agent/", agent_views.page_submit, name="agent-submit"),
    path("agent/<uuid:request_id>/", agent_views.page_detail, name="agent-trip"),
    path("agent/<uuid:request_id>/alternatives/<slug:alternative_id>/", agent_views.page_decide, name="agent-decide"),
    path("agent/<uuid:request_id>/retry/", agent_views.page_retry, name="agent-retry"),
    path("api/v1/agent/requests/<uuid:request_id>/status", agent_views.api_status, name="agent-api-status"),
    path("api/v1/agent/requests/<uuid:request_id>/retry", agent_views.api_retry, name="agent-api-retry"),
    path("api/v1/agent/csrf", agent_views.api_csrf, name="agent-api-csrf"),
    path("api/v1/agent/requests", agent_views.api_submit, name="agent-api-submit"),
    path("api/v1/agent/requests/<uuid:request_id>", agent_views.api_detail, name="agent-api-detail"),
    path(
        "api/v1/agent/requests/<uuid:request_id>/alternatives/<slug:alternative_id>",
        agent_views.api_decide,
        name="agent-api-decide",
    ),
    path("health", views.health, name="health"),
    path("health/ready", views.ready, name="ready"),
]
