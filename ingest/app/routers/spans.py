from __future__ import annotations

import sys

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crud
from ..config import get_settings
from ..db import get_db
from ..deps import get_current_project
from ..models import Project
from ..observability import log_event, metrics
from ..security import rate_limiter
from ..schemas import IngestResponse, SpanBatchIn
from ..tasks import enqueue_classification

router = APIRouter(tags=["spans"])


@router.post("/v1/spans", response_model=IngestResponse, status_code=status.HTTP_202_ACCEPTED)
async def ingest_spans(
    batch: SpanBatchIn,
    project: Project = Depends(get_current_project),
    db: AsyncSession = Depends(get_db),
) -> IngestResponse:
    """Wire contract for `agentreplay.exporter.BackgroundExporter` (chunk 1.4).

    `runs` rows are derived lazily from the spans in this batch — there is
    no separate run-lifecycle event from the SDK (see PROGRESS.md). Any run
    with an `agentreplay.fail()` signal in this batch (chunk 3.5) is
    enqueued for classification (chunk 3.6) — skipped if the classifier
    backend has no API key configured (the normal local-dev state today,
    see PROGRESS.md Blockers), so ingestion never fails or stalls on a
    missing key.
    """
    settings = get_settings()
    if len(batch.spans) > settings.max_spans_per_batch:
        metrics.spans_dropped_total.inc(len(batch.spans), reason="batch_too_large")
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f"Batch too large ({len(batch.spans)} spans; max {settings.max_spans_per_batch})",
        )
    try:
        rate_limiter.check(
            f"ingest:{project.id}", limit=settings.ingest_rate_limit_per_min,
            window_seconds=60, label="requests",
        )
    except HTTPException:
        metrics.spans_dropped_total.inc(len(batch.spans), reason="rate_limited")
        raise

    if batch.project_id is not None and batch.project_id != project.id:
        metrics.spans_dropped_total.inc(len(batch.spans), reason="project_mismatch")
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "project_id in request body does not match the authenticated project",
        )

    try:
        accepted, failed_run_ids = await crud.ingest_batch(
            db,
            project_id=project.id,
            spans=batch.spans,
            agent_version=batch.agent_version,
            framework=batch.framework,
        )
    except crud.ForeignRunError:
        metrics.spans_dropped_total.inc(len(batch.spans), reason="foreign_run")
        raise HTTPException(status.HTTP_409_CONFLICT, "run_id belongs to a different project")

    metrics.spans_ingested_total.inc(accepted)

    if failed_run_ids and get_settings().classifier_configured:
        for run_id in failed_run_ids:
            try:
                enqueue_classification(run_id)
                metrics.celery_tasks_total.inc(task="agentreplay.classify_run", outcome="enqueued")
            except Exception as exc:
                metrics.celery_tasks_total.inc(task="agentreplay.classify_run", outcome="enqueue_error")
                log_event(
                    "classification_enqueue_failed",
                    run_id=run_id,
                    error_type=type(exc).__name__,
                )
                # Enqueueing must never fail the ingest request itself — a
                # down Redis broker shouldn't take down span ingestion too.
                print(
                    f"agentreplay-ingest: failed to enqueue classification for {run_id}: {exc}",
                    file=sys.stderr,
                )

    return IngestResponse(accepted=accepted)
