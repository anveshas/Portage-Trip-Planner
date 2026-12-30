"""Runs queued agent requests. Start one beside the web server."""

import logging
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from trips import agent_service

logger = logging.getLogger(__name__)

IDLE_SECONDS = 0.5
TIDY_SECONDS = 30


def _run(record):
    try:
        agent_service.run(record)
    except Exception as exc:  # its lease will expire and mark it failed
        logger.error("agent run could not be saved: %s", type(exc).__name__)
    finally:
        close_old_connections()


class Command(BaseCommand):
    help = "Run queued trip-assistant requests."

    def add_arguments(self, parser):
        parser.add_argument("--concurrency", type=int, default=4, help="runs at the same time (default 4)")
        parser.add_argument("--drain", action="store_true", help="run what is queued, one at a time, then exit")

    def handle(self, *args, concurrency, drain, **options):
        if drain:
            while record := agent_service.claim_next():
                agent_service.run(record)
            return
        stop = threading.Event()
        for name in (signal.SIGTERM, signal.SIGINT):
            signal.signal(name, lambda *_: stop.set())
        concurrency = max(1, concurrency)
        self.stdout.write(f"agent worker started, {concurrency} at a time")
        self.stdout.flush()
        running, tidied = set(), 0.0
        # Threads of this process only: every job is in the database, so one lost
        # with the process is failed when its lease runs out.
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            while not stop.is_set():
                try:
                    close_old_connections()
                    running = {future for future in running if not future.done()}
                    if time.monotonic() - tidied > TIDY_SECONDS:
                        agent_service.expire_stale()
                        agent_service.delete_old()
                        tidied = time.monotonic()
                    record = agent_service.claim_next() if len(running) < concurrency else None
                    if record:
                        running.add(pool.submit(_run, record))
                        continue
                except Exception as exc:  # the database is away: keep trying
                    logger.error("agent worker: %s", type(exc).__name__)
                    stop.wait(5)
                stop.wait(IDLE_SECONDS)
        self.stdout.write("agent worker stopped")
