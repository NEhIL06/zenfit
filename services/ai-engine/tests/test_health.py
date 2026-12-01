"""Tests for Liveness and Readiness probes."""

from unittest.mock import AsyncMock, patch
from app.config import settings
from app.services.redis_service import redis_service
from app.services.job_store import job_store
from app.services.queue_publisher import queue_publisher
from app.services.chroma_service import chroma_service


def test_health_live(client):
    response = client.get("/health/live")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "UP"
    assert "ZenFit AI Engine" in data["service"]


def test_health_ready(client):
    response = client.get("/health/ready")
    assert response.status_code in (200, 503)
    data = response.json()
    assert "dependencies" in data
    assert "redis" in data["dependencies"]
    assert "mongodb" in data["dependencies"]
    assert "rabbitmq" in data["dependencies"]
    assert "chromadb" in data["dependencies"]


def test_health_ready_production_requires_mongo_and_rabbitmq(client, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")

    # 1. RabbitMQ down -> 503 NOT_READY in production
    with (
        patch.object(redis_service, "ping", return_value=True),
        patch.object(job_store, "ping", return_value=True),
        patch.object(queue_publisher, "ping", return_value=False),
        patch.object(chroma_service, "ping", new=AsyncMock(return_value=True)),
    ):
        res = client.get("/health/ready")
        assert res.status_code == 503
        assert res.json()["status"] == "NOT_READY"
        assert res.json()["dependencies"]["rabbitmq"] == "DOWN"

    # 2. MongoDB down -> 503 NOT_READY in production
    with (
        patch.object(redis_service, "ping", return_value=True),
        patch.object(job_store, "ping", return_value=False),
        patch.object(queue_publisher, "ping", return_value=True),
        patch.object(chroma_service, "ping", new=AsyncMock(return_value=True)),
    ):
        res = client.get("/health/ready")
        assert res.status_code == 503
        assert res.json()["status"] == "NOT_READY"
        assert res.json()["dependencies"]["mongodb"] == "DOWN"

    # 3. Redis + MongoDB + RabbitMQ up -> 200 READY (even with Chroma in-memory)
    with (
        patch.object(redis_service, "ping", return_value=True),
        patch.object(job_store, "ping", return_value=True),
        patch.object(queue_publisher, "ping", return_value=True),
        patch.object(chroma_service, "ping", new=AsyncMock(return_value=False)),
    ):
        res = client.get("/health/ready")
        assert res.status_code == 200
        assert res.json()["status"] == "READY"
        assert res.json()["dependencies"]["chromadb"] == "DEGRADED_IN_MEMORY"
