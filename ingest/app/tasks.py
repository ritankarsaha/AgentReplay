"""Celery task wrapping the classifier."""

from __future__ import annotations

import asyncio

from .celery_app import celery_app
from .classifier import classify_run_async
from .config import get_settings
from .db import make_engine, make_session_factory
from .observability import CLASSIFICATION_TASKS


async def _run(run_id: str) -> None:
    """Classify one run using a fresh engine bound to this task's event loop."""
    settings = get_settings()
    engine = make_engine(settings.database_url, ssl_mode=settings.database_ssl_mode)
    try:
        session_factory = make_session_factory(engine)
        async with session_factory() as session:
            await classify_run_async(run_id, session, settings)
    finally:
        await engine.dispose()


@celery_app.task(name="agentreplay.classify_run")
def classify_run_task(run_id: str) -> None:
    try:
        asyncio.run(_run(run_id))
    except Exception:
        CLASSIFICATION_TASKS.labels("error").inc()
        raise
    CLASSIFICATION_TASKS.labels("success").inc()


def enqueue_classification(run_id: str) -> None:
    """Queue a run for classification."""
    classify_run_task.delay(run_id)
