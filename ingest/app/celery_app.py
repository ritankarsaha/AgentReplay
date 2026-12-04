"""Celery app instance for the classifier (chunk 3.6, CLAUDE.md §2 "Redis/Celery").

`redis_url` doubles as both broker and result backend — one moving part for
v1, not a separate broker + separate backend. Run a worker with::

    celery -A app.celery_app worker --loglevel=info

(from `ingest/`, same venv as the FastAPI app — the worker imports `app.tasks`,
which imports the rest of the app package).
"""

from __future__ import annotations

from celery import Celery
from celery.signals import setup_logging

from .config import get_settings
from .observability import configure_logging

_settings = get_settings()

celery_app = Celery(
    "agentreplay_ingest",
    broker=_settings.redis_url,
    backend=_settings.redis_url,
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    # Single source of truth for the queue name: the observability queue-depth
    # gauge reads this same Redis list (`Settings.queue_name`).
    task_default_queue=_settings.queue_name,
    # Classification calls an external LLM API — don't let a stuck worker
    # process hold a task forever.
    task_time_limit=120,
    task_soft_time_limit=90,
)


@setup_logging.connect
def _configure_worker_logging(**_: object) -> None:
    # Connecting to `setup_logging` stops Celery installing its own handlers, so
    # the worker logs through the same allowlisted formatter as the API.
    configure_logging(_settings.log_format, _settings.log_level)


# Importing registers `classify_run_task` with this app instance.
from . import tasks  # noqa: E402,F401
