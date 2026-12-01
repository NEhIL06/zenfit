"""Tests for Background RabbitMQ Plan Worker (PlanWorker).
Verifies:
- Async job processing (Mistral -> Mongo -> Cache Purge -> Redis Pub/Sub)
- Strict ACK sequencing (Section 10.2 / Checklist P1)
- Five total attempts with exponential backoff and Dead-Letter Queue (DLQ) routing
"""

import json
from unittest.mock import MagicMock, patch
from app.workers.plan_worker import PlanWorker
from app.services.redis_service import redis_service


def test_worker_process_job_pipeline():
    worker = PlanWorker()
    job_payload = {
        "job_id": "job_test_001",
        "user_id": "usr_tester_99",
        "details": {
            "age": "25",
            "gender": "Female",
            "height": "165",
            "weight": "60",
            "fitnessGoal": "Weight Loss",
            "experienceLevel": "Beginner",
            "workoutLocation": "Home",
            "dietaryPreference": "Standard",
        },
        "retry_count": 0,
    }

    # Execute full job pipeline
    plan = worker.process_job(job_payload)

    # 1. Verify structured plan output
    assert "workout_plan" in plan
    assert "diet_plan" in plan
    assert len(plan["workout_plan"]) > 0

    # 2. Verify stored in worker DB
    stored = worker._memory_db.get("usr_tester_99")
    assert stored is not None
    assert stored["job_id"] == "job_test_001"
    assert stored["status"] == "COMPLETED"


def test_worker_on_message_strict_ack_sequencing():
    """Verifies basic_ack is called only upon complete success."""
    worker = PlanWorker()
    job_payload = {
        "job_id": "job_ack_test",
        "user_id": "usr_ack_1",
        "details": {
            "age": "30",
            "gender": "Male",
            "height": "175",
            "weight": "75",
            "fitnessGoal": "Muscle Gain",
            "experienceLevel": "Intermediate",
            "workoutLocation": "Gym",
        },
        "retry_count": 0,
    }

    mock_ch = MagicMock()
    mock_method = MagicMock()
    mock_method.delivery_tag = 101
    mock_props = MagicMock()

    body = json.dumps(job_payload).encode("utf-8")

    worker.on_message(mock_ch, mock_method, mock_props, body)

    # basic_ack must be called with delivery_tag 101
    mock_ch.basic_ack.assert_called_once_with(delivery_tag=101)
    mock_ch.basic_reject.assert_not_called()


def test_worker_poison_pill_max_retries_routes_to_dlq():
    """Verifies that a message already past the five-attempt limit goes to the DLQ."""
    worker = PlanWorker()
    worker.max_retries = 5

    job_payload = {
        "job_id": "job_poison_pill",
        "user_id": "usr_poison_1",
        "details": {},  # Will cause failure or mock error
        "retry_count": 5,  # Already hit max attempts
    }

    # Force error by mocking process_job to throw
    worker.process_job = MagicMock(side_effect=RuntimeError("Mistral permanently unavailable"))

    mock_ch = MagicMock()
    mock_method = MagicMock()
    mock_method.delivery_tag = 999
    mock_props = MagicMock()

    body = json.dumps(job_payload).encode("utf-8")

    worker.on_message(mock_ch, mock_method, mock_props, body)

    # Must reject without requeuing (routes to DLQ)
    mock_ch.basic_reject.assert_called_once_with(delivery_tag=999, requeue=False)
    worker.process_job.assert_not_called()


def test_worker_stops_after_five_attempts_with_exponential_backoff():
    worker = PlanWorker()
    worker.max_retries = 5
    worker.process_job = MagicMock(side_effect=RuntimeError("provider unavailable"))
    worker.mark_job_failed_in_db = MagicMock()
    channel = MagicMock()
    method = MagicMock()
    method.delivery_tag = 101
    body = json.dumps({
        "job_id": "job_retry_test",
        "user_id": "usr_retry_test",
        "details": {},
        "retry_count": 0,
    }).encode("utf-8")

    with patch("app.workers.plan_worker.time.sleep") as sleep, patch.object(redis_service, "publish_event"):
        for _ in range(5):
            channel.reset_mock()
            worker.on_message(channel, method, MagicMock(), body)
            if channel.basic_publish.called:
                body = channel.basic_publish.call_args.kwargs["body"].encode("utf-8")

    assert worker.process_job.call_count == 5
    assert [call.args[0] for call in sleep.call_args_list] == [1, 2, 4, 8]
    channel.basic_reject.assert_called_once_with(delivery_tag=101, requeue=False)
    channel.basic_publish.assert_not_called()
    worker.mark_job_failed_in_db.assert_called_once()


def test_worker_graceful_shutdown_requeues_before_start():
    worker = PlanWorker()
    worker.process_job = MagicMock()
    worker.request_shutdown(signum=15)

    channel = MagicMock()
    method = MagicMock()
    method.delivery_tag = 55
    body = json.dumps({"job_id": "job_sd_1", "user_id": "usr_sd_1", "details": {}}).encode("utf-8")

    worker.on_message(channel, method, MagicMock(headers=None, correlation_id=""), body)

    worker.process_job.assert_not_called()
    channel.basic_nack.assert_called_once_with(delivery_tag=55, requeue=True)


def test_worker_mid_job_shutdown_finishes_and_acks():
    worker = PlanWorker()

    def _finish_then_sigterm(job_data):
        worker.request_shutdown(signum=15)
        return {"workout_plan": ["day1"], "diet_plan": []}

    worker.process_job = MagicMock(side_effect=_finish_then_sigterm)
    channel = MagicMock()
    method = MagicMock()
    method.delivery_tag = 77
    body = json.dumps({
        "job_id": "job_mid_1",
        "user_id": "usr_mid_1",
        "request_id": "req_mid_trace",
        "details": {},
    }).encode("utf-8")

    worker.on_message(channel, method, MagicMock(headers=None, correlation_id=""), body)

    worker.process_job.assert_called_once()
    channel.basic_ack.assert_called_once_with(delivery_tag=77)
    assert worker._in_flight_job is None


def test_worker_failure_during_shutdown_requeues_without_sleep():
    worker = PlanWorker()

    def _fail_during_shutdown(job_data):
        worker.request_shutdown(signum=15)
        raise RuntimeError("transient failure")

    worker.process_job = MagicMock(side_effect=_fail_during_shutdown)
    channel = MagicMock()
    method = MagicMock()
    method.delivery_tag = 88
    body = json.dumps({"job_id": "job_sd_err", "user_id": "usr_sd_err", "details": {}}).encode("utf-8")

    with patch("app.workers.plan_worker.time.sleep") as sleep:
        worker.on_message(channel, method, MagicMock(headers=None, correlation_id=""), body)

    sleep.assert_not_called()
    channel.basic_nack.assert_called_once_with(delivery_tag=88, requeue=True)


def test_worker_heartbeat_and_healthcheck(tmp_path):
    from app.workers.plan_worker import write_worker_heartbeat, check_worker_health

    hb_file = tmp_path / "hb.json"
    assert check_worker_health(path=str(hb_file), max_age_sec=60) is False

    write_worker_heartbeat(state="consuming", path=str(hb_file))
    assert check_worker_health(path=str(hb_file), max_age_sec=60) is True

    # Write stale timestamp
    hb_file.write_text(json.dumps({"ts": 1000.0, "state": "consuming"}), encoding="utf-8")
    assert check_worker_health(path=str(hb_file), max_age_sec=60) is False


def test_production_config_validation_and_json_logging():
    import logging
    import pytest
    from app.config import Settings
    from app.core.logger import JSONFormatter, ContextFilter, log_context

    # 1. Fail-closed validation checks
    bad = Settings(
        ENVIRONMENT="production",
        MISTRAL_API_KEY="",
        MONGODB_URI="mongodb://localhost:27017/zenfit",
        INTERNAL_SHARED_SECRET="zenfit_internal_secret_key_change_in_prod",
        REDIS_URL="redis://localhost:6379",
        RABBITMQ_URL="amqp://guest:guest@localhost:5672/",
    )
    with pytest.raises(RuntimeError) as exc_info:
        bad.validate_production_secrets()
    msg = str(exc_info.value)
    assert "MISTRAL_API_KEY" in msg
    assert "INTERNAL_SHARED_SECRET" in msg
    assert "REDIS_URL" in msg
    assert "RABBITMQ_URL" in msg

    good = Settings(
        ENVIRONMENT="production",
        MISTRAL_API_KEY="msk_prod_12345",
        MONGODB_URI="mongodb+srv://prod.example.net/zenfit",
        INTERNAL_SHARED_SECRET="super_secure_internal_secret_12345",
        REDIS_URL="redis://redis:6379",
        RABBITMQ_URL="amqp://guest:guest@rabbitmq:5672/",
    )
    good.validate_production_secrets()

    # 2. Structured JSON formatter with log_context
    formatter = JSONFormatter()
    ctx_filter = ContextFilter()
    record = logging.LogRecord(
        name="ai-engine",
        level=logging.INFO,
        pathname=__file__,
        lineno=10,
        msg="job completed",
        args=(),
        exc_info=None,
    )
    with log_context(request_id="req_999", user_id="usr_999", job_id="job_999", service_name="ai-worker"):
        ctx_filter.filter(record)
        parsed = json.loads(formatter.format(record))

    assert parsed["service"] == "ai-worker"
    assert parsed["request_id"] == "req_999"
    assert parsed["user_id"] == "usr_999"
    assert parsed["job_id"] == "job_999"
    assert parsed["message"] == "job completed"
