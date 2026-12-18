from __future__ import annotations

import sys

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from .. import crud
from ..config import get_settings
from ..db import get_db
from ..deps import get_current_project
from ..models import Project
from ..observability import SPANS_ACCEPTED, SPANS_DROPPED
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
    """Wire contract for agentreplay.exporter.BackgroundExporter."""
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

    try:
        accepted, failed_run_ids = await crud.ingest_batch(
            db,
            project_id=project.id,
            spans=batch.spans,
            agent_version=batch.agent_version,
            framework=batch.framework,
        )
    except crud.ForeignRunError:
        SPANS_DROPPED.inc(len(batch.spans))
        raise HTTPException(status.HTTP_409_CONFLICT, "run_id belongs to a different project")

    SPANS_ACCEPTED.inc(accepted)
    SPANS_DROPPED.inc(max(0, len(batch.spans) - accepted))

    if failed_run_ids and settings.classifier_configured:
        for run_id in failed_run_ids:
            try:
                enqueue_classification(run_id)
            except Exception as exc:
                # Broker trouble must not turn a successfully stored batch into a 5xx.
                print(
                    f"agentreplay-ingest: failed to enqueue classification for {run_id}: {exc}",
                    file=sys.stderr,
                )

    return IngestResponse(accepted=accepted)
