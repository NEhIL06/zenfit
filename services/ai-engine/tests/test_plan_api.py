"""Tests for Asynchronous Plan Generation API (POST /v1/plan/generate)."""

import pytest
from app.services.queue_publisher import queue_publisher


def test_generate_plan_success_202(client):
    payload = {
        "age": "28",
        "gender": "Male",
        "height": "180",
        "weight": "78",
        "fitnessGoal": "Muscle Gain",
        "experienceLevel": "Intermediate",
        "workoutLocation": "Gym",
        "dietaryPreference": "Standard",
        "userId": "usr_test_123",
    }
    headers = {
        "X-User-Id": "usr_test_123",
        "Idempotency-Key": "idemp_abc_1",
    }

    response = client.post("/v1/plan/generate", json=payload, headers=headers)
    assert response.status_code == 202
    data = response.json()
    assert "job_id" in data
    assert data["status"] == "queued"
    assert "Plan generation started" in data["message"]


def test_generate_plan_idempotency_conflict_409(client):
    payload = {
        "age": "28",
        "gender": "Male",
        "height": "180",
        "weight": "78",
        "fitnessGoal": "Muscle Gain",
        "experienceLevel": "Intermediate",
        "workoutLocation": "Gym",
        "dietaryPreference": "Standard",
        "userId": "usr_test_123",
    }
    headers = {
        "X-User-Id": "usr_test_123",
        "Idempotency-Key": "idemp_duplicate_test",
    }

    # 1. First call: Accepted (202)
    res1 = client.post("/v1/plan/generate", json=payload, headers=headers)
    assert res1.status_code == 202

    # 2. Second immediate call with identical Idempotency-Key: Conflict (409)
    res2 = client.post("/v1/plan/generate", json=payload, headers=headers)
    assert res2.status_code == 409
    data = res2.json()
    assert data["error"] == "CONFLICT"
    assert data["code"] == "IDEMPOTENCY_CONFLICT"


def test_generate_plan_validation_error_400(client):
    # Invalid age and unknown fitness goal
    payload = {
        "age": "not-a-number",
        "gender": "Male",
        "height": "180",
        "weight": "78",
        "fitnessGoal": "InvalidNonExistentGoal",
        "experienceLevel": "Intermediate",
        "workoutLocation": "Gym",
    }
    response = client.post("/v1/plan/generate", json=payload)
    assert response.status_code == 400
    data = response.json()
    assert data["error"] == "VALIDATION_ERROR"
    assert "code" in data


def test_job_status_lifecycle_pending_completed_and_ownership(client):
    from app.workers.plan_worker import PlanWorker

    payload = {
        "age": "28",
        "gender": "Male",
        "height": "180",
        "weight": "78",
        "fitnessGoal": "Muscle Gain",
        "experienceLevel": "Intermediate",
        "workoutLocation": "Gym",
        "dietaryPreference": "Standard",
    }
    headers = {"X-User-Id": "usr_owner_1"}

    # 1. Enqueue job -> creates PENDING job_lifecycle record
    enqueue_res = client.post("/v1/plan/generate", json=payload, headers=headers)
    assert enqueue_res.status_code == 202
    job_id = enqueue_res.json()["job_id"]

    # 2. Missing X-User-Id -> 401
    unauth_res = client.get(f"/v1/plan/jobs/{job_id}")
    assert unauth_res.status_code == 401

    # 3. Different user -> 404 (no cross-user leak)
    other_res = client.get(f"/v1/plan/jobs/{job_id}", headers={"X-User-Id": "usr_other_2"})
    assert other_res.status_code == 404

    # 4. Owner checks status while still queued -> PENDING
    pending_res = client.get(f"/v1/plan/jobs/{job_id}", headers=headers)
    assert pending_res.status_code == 200
    assert pending_res.json()["status"] == "PENDING"
    assert pending_res.json()["plan"] is None

    # 5. Worker processes queued job -> COMPLETED with persisted plan
    queued_job = queue_publisher.memory_queue.pop(0)
    worker = PlanWorker()
    worker.process_job(queued_job)

    done_res = client.get(f"/v1/plan/jobs/{job_id}", headers=headers)
    assert done_res.status_code == 200
    done_data = done_res.json()
    assert done_data["status"] == "COMPLETED"
    assert done_data["plan"] is not None
    assert "workout_plan" in done_data["plan"]


def test_job_status_failed_and_not_found(client):
    from app.services.job_store import job_store

    missing = client.get("/v1/plan/jobs/job_does_not_exist", headers={"X-User-Id": "usr_1"})
    assert missing.status_code == 404

    job_store.create_job("job_fail_1", "usr_1")
    job_store.mark_failed("usr_1", "job_fail_1", "Provider timeout")

    failed_res = client.get("/v1/plan/jobs/job_fail_1", headers={"X-User-Id": "usr_1"})
    assert failed_res.status_code == 200
    assert failed_res.json()["status"] == "FAILED"
    assert failed_res.json()["error"] == "Provider timeout"


def test_request_id_propagates_to_queue_payload(client):
    payload = {
        "age": "28",
        "gender": "Male",
        "height": "180",
        "weight": "78",
        "fitnessGoal": "Muscle Gain",
        "experienceLevel": "Intermediate",
        "workoutLocation": "Gym",
        "dietaryPreference": "Standard",
    }
    res = client.post(
        "/v1/plan/generate",
        json=payload,
        headers={"X-User-Id": "usr_trace_1", "X-Request-Id": "req_trace_xyz"},
    )
    assert res.status_code == 202
    assert res.headers.get("X-Request-Id") == "req_trace_xyz"
    queued = queue_publisher.memory_queue[-1]
    assert queued["request_id"] == "req_trace_xyz"


def test_idempotency_redis_down_fail_open_and_fail_closed(client, monkeypatch):
    from unittest.mock import MagicMock
    from app.config import settings
    from app.services.redis_service import redis_service

    payload = {
        "age": "28",
        "gender": "Male",
        "height": "180",
        "weight": "78",
        "fitnessGoal": "Muscle Gain",
        "experienceLevel": "Intermediate",
        "workoutLocation": "Gym",
        "dietaryPreference": "Standard",
    }
    headers = {"X-User-Id": "usr_idemp_down", "Idempotency-Key": "key_redis_down_1"}

    broken_client = MagicMock()
    broken_client.set.side_effect = ConnectionError("Redis connection reset")

    monkeypatch.setattr(redis_service, "_client", broken_client)
    monkeypatch.setattr(settings, "IDEMPOTENCY_FAIL_CLOSED", False)

    # 1. Fail-open mode: resets dead _client and falls back to in-memory lock
    res1 = client.post("/v1/plan/generate", json=payload, headers=headers)
    assert res1.status_code == 202
    assert redis_service._client is None

    res2 = client.post("/v1/plan/generate", json=payload, headers=headers)
    assert res2.status_code == 409

    # 2. Fail-closed mode: returns 503 cleanly when Redis is unavailable
    monkeypatch.setattr(settings, "IDEMPOTENCY_FAIL_CLOSED", True)
    monkeypatch.setattr(redis_service, "_client", None)
    monkeypatch.setattr(redis_service, "_last_failed_attempt", 9999999999.0)
    res3 = client.post(
        "/v1/plan/generate",
        json=payload,
        headers={"X-User-Id": "usr_idemp_down", "Idempotency-Key": "key_redis_down_2"},
    )
    assert res3.status_code == 503
    assert res3.json()["code"] == "IDEMPOTENCY_STORE_UNAVAILABLE"


def test_idempotency_lock_released_on_enqueue_failure(client, monkeypatch):
    from unittest.mock import patch
    from app.services.redis_service import redis_service

    payload = {
        "age": "28",
        "gender": "Male",
        "height": "180",
        "weight": "78",
        "fitnessGoal": "Muscle Gain",
        "experienceLevel": "Intermediate",
        "workoutLocation": "Gym",
        "dietaryPreference": "Standard",
    }
    headers = {"X-User-Id": "usr_lock_release", "Idempotency-Key": "key_release_1"}

    with patch.object(queue_publisher, "enqueue_plan_job", side_effect=RuntimeError("broker down")):
        try:
            client.post("/v1/plan/generate", json=payload, headers=headers)
        except RuntimeError:
            pass

    # Lock must have been released so an immediate retry succeeds
    res = client.post("/v1/plan/generate", json=payload, headers=headers)
    assert res.status_code == 202
