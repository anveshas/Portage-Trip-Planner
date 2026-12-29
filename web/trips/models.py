import uuid

from django.db import models


class Trip(models.Model):
    # A code (DEL, IN-1253986) or a name as typed (Udaipur, Rajasthan).
    origin = models.CharField(max_length=80)
    destination = models.CharField(max_length=80)
    start_date = models.DateField()
    end_date = models.DateField()
    travelers = models.PositiveSmallIntegerField()
    budget = models.PositiveIntegerField()
    pace = models.CharField(max_length=16)
    interests = models.JSONField(default=list)
    stops = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.origin} to {self.destination}"


class Itinerary(models.Model):
    trip = models.OneToOneField(Trip, on_delete=models.CASCADE, related_name="itinerary")
    plan = models.JSONField()
    narrative = models.TextField()
    narrative_source = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)


class AgentRequest(models.Model):
    """One agent run, queued for the worker, and the visitor's decisions on it.

    Kept in its own table, not in the session: it is the job queue, and a
    decision is a conditional update that two requests cannot both win.
    """

    class State(models.TextChoices):
        QUEUED = "queued"
        RUNNING = "running"
        COMPLETED = "completed"
        FAILED = "failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session_key = models.CharField(max_length=40, db_index=True)
    state = models.CharField(max_length=9, choices=State.choices, default=State.QUEUED)
    payload = models.JSONField(default=dict)  # what was asked: requirements, missing, form
    data = models.JSONField(default=dict)  # the public part of the result
    error = models.CharField(max_length=200, blank=True, default="")  # written for the visitor
    dedupe_key = models.CharField(max_length=64, blank=True, default="")
    claim = models.CharField(max_length=32, blank=True, default="")  # which worker run owns it
    lease_expires_at = models.DateTimeField(null=True)
    approved = models.CharField(max_length=8, blank=True, default="")
    rejected = models.JSONField(default=list)
    version = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["state", "created_at"]), models.Index(fields=["created_at"])]
        constraints = [
            models.UniqueConstraint(
                fields=["session_key"],
                condition=models.Q(state__in=["queued", "running"]),
                name="one_active_agent_run_per_session",
            ),
            models.UniqueConstraint(
                fields=["session_key", "dedupe_key"],
                condition=~models.Q(dedupe_key=""),
                name="one_agent_run_per_submission",
            ),
        ]
