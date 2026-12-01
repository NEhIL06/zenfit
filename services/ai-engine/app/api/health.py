"""Healthcheck Probes for ZenFit AI Engine.
Implements:
- Liveness Probe (/health/live): checks ONLY that the process is running. Never checks downstream DBs.
- Readiness Probe (/health/ready): checks Redis, MongoDB, RabbitMQ, and ChromaDB connectivity.
"""

import asyncio
from typing import Dict, Any
from fastapi import APIRouter, Response, status
from app.config import settings
from app.services.redis_service import redis_service
from app.services.queue_publisher import queue_publisher
from app.services.chroma_service import chroma_service
from app.services.job_store import job_store

router = APIRouter(tags=["Health"])


@router.get("/health/live", summary="Liveness Probe")
async def health_live() -> Dict[str, str]:
    """Pure liveness check. Always returns 200 OK as long as FastAPI process is alive."""
    return {
        "status": "UP",
        "service": settings.PROJECT_NAME,
        "version": settings.VERSION,
    }


@router.get("/health/ready", summary="Readiness Probe")
async def health_ready(response: Response) -> Dict[str, Any]:
    """Readiness probe checking availability of backing datastores."""
    redis_ok, mongo_ok, rabbitmq_ok, chroma_ok = await asyncio.gather(
        asyncio.to_thread(redis_service.ping),
        asyncio.to_thread(job_store.ping),
        asyncio.to_thread(queue_publisher.ping),
        chroma_service.ping(),
    )

    # In production, Redis, MongoDB, and RabbitMQ are mandatory for readiness (no silent 200 on degraded queue/DB).
    # In development/test, Redis or local fallbacks suffice for dev readiness, while still reporting exact status.
    if settings.is_production:
        is_ready = bool(redis_ok and mongo_ok and rabbitmq_ok)
    else:
        is_ready = bool(redis_ok)

    if not is_ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return {
        "status": "READY" if is_ready else "NOT_READY",
        "dependencies": {
            "redis": "UP" if redis_ok else "DOWN",
            "mongodb": "UP" if mongo_ok else ("DOWN" if settings.is_production else "IN_MEMORY_FALLBACK"),
            "rabbitmq": "UP" if rabbitmq_ok else ("DOWN" if settings.is_production else "DEGRADED_FALLBACK"),
            "chromadb": "UP" if chroma_ok else "DEGRADED_IN_MEMORY",
        },
        "environment": settings.ENVIRONMENT,
    }
