"""Plan Generation API Router (POST /v1/plan/generate, GET /v1/plan/jobs/{job_id})."""

import uuid
from typing import Optional
from fastapi import APIRouter, Header, Depends, status, Response
from app.config import settings
from app.core.logger import logger
from app.core.security import get_current_user_id, get_optional_user_id, get_request_id
from app.core.errors import ForbiddenError, IdempotencyConflictError, NotFoundError, UnauthorizedError
from app.schemas.plan import (
    PlanGenerationRequest,
    JobAcceptedResponse,
    JobStatusResponse,
    JobStatus,
)
from app.services.redis_service import redis_service
from app.services.queue_publisher import queue_publisher
from app.services.job_store import job_store

router = APIRouter(prefix="/plan", tags=["Plan Generation"])


@router.post(
    "/generate",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobAcceptedResponse,
    summary="Generate Workout & Diet Plan (Async 202 Accepted)",
)
async def generate_plan_async(
    request: PlanGenerationRequest,
    response: Response,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    user_id: Optional[str] = Depends(get_optional_user_id),
    req_id: str = Depends(get_request_id),
) -> JobAcceptedResponse:
    """Asynchronously dispatches plan generation to background workers."""
    if settings.is_production and not user_id:
        raise UnauthorizedError("Authentication required for plan generation")
    if user_id and request.userId and user_id != request.userId:
        raise ForbiddenError("Cannot generate a plan for another user ID")
    resolved_user_id = user_id or request.userId or f"usr_anon_{uuid.uuid4().hex[:8]}"

    if idempotency_key:
        acquired = redis_service.acquire_idempotency_lock(
            user_id=resolved_user_id,
            idempotency_key=idempotency_key,
            ttl=120,
        )
        if not acquired:
            logger.warning(
                f"[PlanAPI] Duplicate request detected for user {resolved_user_id} with key {idempotency_key}"
            )
            raise IdempotencyConflictError(
                "An identical plan generation request is currently being processed. Please check your notification feed."
            )

    job_id = f"job_{uuid.uuid4().hex[:12]}"
    try:
        job_store.create_job(job_id=job_id, user_id=resolved_user_id)
        queue_publisher.enqueue_plan_job(
            job_id=job_id,
            user_id=resolved_user_id,
            details=request.model_dump(),
            request_id=req_id,
        )
    except Exception:
        if idempotency_key:
            redis_service.release_idempotency_lock(resolved_user_id, idempotency_key)
        raise

    logger.info(
        f"[PlanAPI] HTTP 202 Accepted: enqueued plan job {job_id} for user {resolved_user_id}",
        extra={"job_id": job_id},
    )

    response.status_code = status.HTTP_202_ACCEPTED

    return JobAcceptedResponse(
        job_id=job_id,
        status="queued",
        message="Plan generation started in background. Real-time notification will arrive via SSE.",
    )


@router.get(
    "/jobs/{job_id}",
    response_model=JobStatusResponse,
    summary="Check Plan Job Status (MongoDB State Reconciliation)",
)
async def check_job_status(
    job_id: str,
    user_id: str = Depends(get_current_user_id),
) -> JobStatusResponse:
    """Returns persisted lifecycle status for a caller-owned plan job."""
    record = job_store.get_job(job_id=job_id, user_id=user_id)
    if not record:
        raise NotFoundError(f"Plan job '{job_id}' was not found")

    raw_status = str(record.get("status", "PENDING")).upper()
    try:
        parsed_status = JobStatus(raw_status)
    except ValueError:
        parsed_status = JobStatus.PROCESSING

    return JobStatusResponse(
        job_id=record["job_id"],
        status=parsed_status,
        plan=record.get("plan"),
        error=record.get("error"),
        created_at=record.get("created_at"),
        updated_at=record.get("updated_at"),
    )
