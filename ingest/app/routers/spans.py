from __future__ import annotations

import sys

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crud
from ..config import get_settings
from ..db import get_db
from ..deps import get_current_project
from ..metering import find_new_spans, meter_and_check_span_quota
from ..models import Project
from ..security import rate_limiter
from ..schemas import IngestResponse, SpanBatchIn
from ..tasks import enqueue_billing_sync, enqueue_classification

router = APIRouter(tags=["spans"])


@router.post("/v1/spans", response_model=IngestResponse, status_code=status.HTTP_202_ACCEPTED)
async def ingest_spans(
    batch: SpanBatchIn,
    response: Response,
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
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f"Batch too large ({len(batch.spans)} spans; max {settings.max_spans_per_batch})",
        )
    rate_limiter.check(
        f"ingest:{project.id}", limit=settings.ingest_rate_limit_per_min,
        window_seconds=60, label="requests",
    )

    if batch.project_id is not None and batch.project_id != project.id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "project_id in request body does not match the authenticated project",
        )

    quota_status = None
    if settings.is_hosted and batch.spans:
        new_spans = await find_new_spans(db, batch.spans)
        quota_status = await meter_and_check_span_quota(
            db, project=project, new_spans=new_spans, settings=settings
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
        raise HTTPException(status.HTTP_409_CONFLICT, "run_id belongs to a different project")

    if quota_status is not None:
        for header_name, header_val in quota_status.to_headers().items():
            response.headers[header_name] = header_val
        if quota_status.overage > 0 and settings.stripe_configured:
            try:
                enqueue_billing_sync(project.id)
            except Exception as exc:
                print(
                    f"agentreplay-ingest: failed to enqueue billing sync for {project.id}: {exc}",
                    file=sys.stderr,
                )

    if failed_run_ids and get_settings().classifier_configured:
        for run_id in failed_run_ids:
            try:
                enqueue_classification(run_id)
            except Exception as exc:
                # Enqueueing must never fail the ingest request itself — a
                # down Redis broker shouldn't take down span ingestion too.
                print(
                    f"agentreplay-ingest: failed to enqueue classification for {run_id}: {exc}",
                    file=sys.stderr,
                )

    return IngestResponse(accepted=accepted)
