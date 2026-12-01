"""Plan Generation Background Worker (RabbitMQ + Mistral + MongoDB + Redis Pub/Sub).
Implements Section 7, Section 10.2, and Section 10.4 of ZenFit Architecture Specification:
1. Consumes asynchronous jobs from q.plans with configurable prefetch_count.
2. Calls Mistral LLM to generate structured CSCS workout & diet plan (5-15s).
3. Writes completed plan to MongoDB collection 'user_plans'.
4. Purges stale user RAG cache in Redis.
5. Publishes 'job_completed' event to Redis channel 'events:{userId}'.
6. Enforces STRICT ACK SEQUENCING: basic_ack occurs ONLY AFTER steps 3, 4, and 5 succeed.
7. Tries five times total with exponential backoff; routes exhausted jobs to q.plans.dlq.
"""

import json
import os
import signal
import sys
import time
import asyncio
from pathlib import Path
from typing import Dict, Any, Optional
import pika
from app.config import settings
from app.core.logger import logger, configure_logging, log_context
from app.services.mistral_service import mistral_service
from app.services.redis_service import redis_service
from app.services.redis_vss_service import redis_vss_service
from app.services.job_store import job_store


def write_worker_heartbeat(state: str = "consuming", path: Optional[str] = None) -> None:
    """Writes a lightweight heartbeat file so Docker/orchestrators can detect hung workers."""
    target = Path(path or settings.WORKER_HEARTBEAT_PATH)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_target = target.with_suffix(".tmp")
        tmp_target.write_text(
            json.dumps({"ts": time.time(), "state": state, "pid": os.getpid()}),
            encoding="utf-8",
        )
        tmp_target.replace(target)
    except Exception as exc:
        logger.warning(f"[PlanWorker] Failed to write heartbeat file ({exc})")


def check_worker_health(
    path: Optional[str] = None,
    max_age_sec: Optional[int] = None,
) -> bool:
    """Returns True if the worker heartbeat file exists and was updated within max_age_sec."""
    target = Path(path or settings.WORKER_HEARTBEAT_PATH)
    max_age = max_age_sec if max_age_sec is not None else settings.WORKER_HEARTBEAT_MAX_AGE_SEC
    if not target.exists():
        return False
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        age = time.time() - float(data.get("ts", 0.0))
        return age <= max_age
    except Exception:
        return False


class PlanWorker:
    """Consumes and executes background plan generation jobs."""

    def __init__(
        self,
        rabbitmq_url: Optional[str] = None,
        mongodb_uri: Optional[str] = None,
        prefetch_count: Optional[int] = None,
    ):
        self.rabbitmq_url = rabbitmq_url or settings.RABBITMQ_URL
        self.mongodb_uri = mongodb_uri or settings.MONGODB_URI
        self.prefetch_count = prefetch_count or settings.PREFETCH_COUNT
        self.max_retries = settings.MAX_RETRIES

        self._memory_db: Dict[str, Dict[str, Any]] = {}  # In-memory DB mirror for tests
        self._connection: Optional[pika.BlockingConnection] = None
        self._channel: Optional[pika.adapters.blocking_connection.BlockingChannel] = None
        self._is_running = False
        self._shutdown_requested = False
        self._in_flight_job: Optional[str] = None
        self._last_heartbeat_at: float = 0.0

    def save_plan_to_db(self, user_id: str, job_id: str, form_data: Dict[str, Any], plan: Dict[str, Any]) -> Dict[str, Any]:
        """Writes completed plan to MongoDB 'user_plans' and 'job_lifecycle' collections."""
        record = job_store.save_completed_plan(
            user_id=user_id,
            job_id=job_id,
            form_data=form_data,
            plan=plan,
        )
        self._memory_db[user_id] = record
        return record

    def mark_job_failed_in_db(self, user_id: str, job_id: str, error_msg: str) -> None:
        """Marks a failed job in MongoDB."""
        job_store.mark_failed(user_id=user_id, job_id=job_id, error_msg=error_msg)

    async def execute_job_async(self, job_data: Dict[str, Any]) -> Dict[str, Any]:
        """Core async job pipeline: LLM -> MongoDB -> Cache Purge -> Redis Pub/Sub."""
        job_id = job_data["job_id"]
        user_id = job_data["user_id"]
        details = job_data.get("details", {})

        logger.info(f"[PlanWorker] Starting plan generation for job {job_id} (user {user_id})")
        job_store.mark_processing(job_id=job_id, user_id=user_id)

        # 1. Generate plan via Gemini / Mistral LLM
        plan = await mistral_service.generate_plan(details, attempt=job_data.get("retry_count", 0) + 1)

        # 2. Write to MongoDB (with diet-only merge when requested)
        saved_record = self.save_plan_to_db(user_id=user_id, job_id=job_id, form_data=details, plan=plan)
        final_plan = saved_record["plan"]

        # 3. Non-blocking purge of stale user RAG cache (SCAN + UNLINK in batches of 100)
        deleted_keys = redis_vss_service.unlink_user_cache(user_id)
        logger.info(f"[PlanWorker] Purged {deleted_keys} stale private RAG cache entries for user {user_id}")

        # 4. Publish completion event to Redis Pub/Sub (events:{userId})
        event_payload = {
            "type": "job_completed",
            "job_id": job_id,
            "plan_id": job_id,
            "status": "COMPLETED",
            "timestamp": time.time(),
        }
        subscribers = redis_service.publish_event(user_id, event_payload)
        logger.info(
            f"[PlanWorker] Published job_completed to events:{user_id} ({subscribers} active SSE clients)"
        )

        return final_plan

    def process_job(self, job_data: Dict[str, Any]) -> Dict[str, Any]:
        """Synchronous wrapper for processing a job (used directly in unit tests and worker loop)."""
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            return loop.run_until_complete(self.execute_job_async(job_data))
        finally:
            loop.close()

    def on_message(
        self,
        ch: pika.adapters.blocking_connection.BlockingChannel,
        method: pika.spec.Basic.Deliver,
        properties: pika.spec.BasicProperties,
        body: bytes,
    ) -> None:
        """RabbitMQ message callback enforcing strict ACK sequencing & exponential backoff retries."""
        try:
            job_data = json.loads(body.decode("utf-8"))
        except Exception as e:
            logger.error(f"[PlanWorker] Poison pill: malformed JSON message. Rejecting to DLQ: {e}")
            ch.basic_reject(delivery_tag=method.delivery_tag, requeue=False)
            return

        job_id = job_data.get("job_id", "unknown")
        user_id = job_data.get("user_id", "unknown")
        retry_count = job_data.get("retry_count", 0)
        prop_headers = getattr(properties, "headers", None) or {}
        request_id = job_data.get("request_id") or prop_headers.get("x-request-id") or getattr(properties, "correlation_id", "") or ""

        with log_context(request_id=request_id, user_id=user_id, job_id=job_id):
            if self._shutdown_requested:
                logger.warning(f"[PlanWorker] Shutdown requested before starting job {job_id}; requeuing delivery.")
                ch.basic_nack(delivery_tag=method.delivery_tag, requeue=True)
                return

            logger.info(f"[PlanWorker] Consumed message for job {job_id} (Attempt #{retry_count + 1})")

            if retry_count >= self.max_retries:
                logger.error(f"[PlanWorker] Job {job_id} already exhausted {self.max_retries} attempts. Routing to DLQ.")
                self.mark_job_failed_in_db(user_id, job_id, "Maximum plan generation attempts exceeded")
                redis_service.publish_event(user_id, {
                    "type": "job_failed",
                    "job_id": job_id,
                    "error": "Plan generation failed after maximum retries. Please try again.",
                    "timestamp": time.time(),
                })
                ch.basic_reject(delivery_tag=method.delivery_tag, requeue=False)
                return

            self._in_flight_job = job_id
            start_ts = time.perf_counter()
            try:
                # Execute full pipeline (LLM -> Mongo -> Cache Purge -> Redis Publish)
                self.process_job(job_data)

                # basic_ack occurs ONLY AFTER MongoDB write & Redis publish succeed
                ch.basic_ack(delivery_tag=method.delivery_tag)
                duration_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
                logger.info(
                    f"[PlanWorker] ACKed job {job_id} successfully ({duration_ms}ms).",
                    extra={"duration_ms": duration_ms},
                )

            except Exception as exc:
                logger.error(f"[PlanWorker] Error processing job {job_id}: {exc}", exc_info=True)
                retry_count += 1
                job_data["retry_count"] = retry_count

                if self._shutdown_requested:
                    # Do not block container shutdown sleeping for backoff; requeue for another worker.
                    logger.warning(f"[PlanWorker] Shutdown active during failure on job {job_id}; requeuing immediately.")
                    ch.basic_nack(delivery_tag=method.delivery_tag, requeue=True)
                elif retry_count < self.max_retries:
                    # Exponential backoff delay (1s, 2s, 4s...)
                    backoff_sec = 2 ** (retry_count - 1)
                    logger.warning(
                        f"[PlanWorker] Retrying job {job_id} in {backoff_sec}s (Attempt {retry_count + 1}/{self.max_retries})"
                    )
                    time.sleep(backoff_sec)

                    # Re-publish to queue with updated retry header and ACK old message
                    retry_headers: Dict[str, Any] = {"retry_count": retry_count}
                    if request_id:
                        retry_headers["x-request-id"] = request_id
                    ch.basic_publish(
                        exchange="",
                        routing_key=settings.PLAN_QUEUE,
                        body=json.dumps(job_data),
                        properties=pika.BasicProperties(
                            delivery_mode=2,
                            correlation_id=request_id or job_id,
                            headers=retry_headers,
                        ),
                    )
                    ch.basic_ack(delivery_tag=method.delivery_tag)
                else:
                    # Max retries exceeded -> Poison Pill Mitigation: Route to DLQ
                    logger.error(f"[PlanWorker] Max retries exceeded for job {job_id}. Routing to DLQ.")
                    self.mark_job_failed_in_db(user_id, job_id, str(exc))

                    failed_event = {
                        "type": "job_failed",
                        "job_id": job_id,
                        "error": "Plan generation failed after maximum retries. Please try again.",
                        "timestamp": time.time(),
                    }
                    redis_service.publish_event(user_id, failed_event)

                    # Reject to DLQ without requeuing on main queue
                    ch.basic_reject(delivery_tag=method.delivery_tag, requeue=False)
            finally:
                self._in_flight_job = None

    def _maybe_touch_heartbeat(self, state: str = "consuming", interval_sec: float = 5.0) -> None:
        now = time.time()
        if now - self._last_heartbeat_at >= interval_sec:
            write_worker_heartbeat(state=state)
            self._last_heartbeat_at = now

    def request_shutdown(self, signum: Optional[int] = None) -> None:
        """Signals the consumer loop to exit cleanly after finishing any in-flight job."""
        self._shutdown_requested = True
        self._is_running = False
        logger.info(
            f"[PlanWorker] Shutdown requested (signal={signum}, in_flight_job={self._in_flight_job or 'none'})."
        )

    def start_consuming(self) -> None:
        """Connects to RabbitMQ and begins consuming tasks with responsive shutdown & heartbeats."""
        self._is_running = True
        self._shutdown_requested = False
        logger.info(f"[PlanWorker] Starting worker on queue '{settings.PLAN_QUEUE}' (prefetch={self.prefetch_count})")
        write_worker_heartbeat(state="starting")

        while self._is_running and not self._shutdown_requested:
            try:
                params = pika.URLParameters(self.rabbitmq_url)
                params.connection_attempts = 5
                params.retry_delay = 2
                self._connection = pika.BlockingConnection(params)
                self._channel = self._connection.channel()

                # Set prefetch count to prevent connection starvation / token flooding
                self._channel.basic_qos(prefetch_count=self.prefetch_count)

                # Declare queues & DLQ
                dlx = "dlx.plans"
                dlq = settings.PLAN_DLQ
                self._channel.exchange_declare(exchange=dlx, exchange_type="direct", durable=True)
                self._channel.queue_declare(queue=dlq, durable=True)
                self._channel.queue_bind(queue=dlq, exchange=dlx, routing_key=dlq)

                self._channel.queue_declare(
                    queue=settings.PLAN_QUEUE,
                    durable=True,
                    arguments={"x-dead-letter-exchange": dlx, "x-dead-letter-routing-key": dlq},
                )

                self._channel.basic_consume(
                    queue=settings.PLAN_QUEUE,
                    on_message_callback=self.on_message,
                    auto_ack=False,
                )

                logger.info("[PlanWorker] Ready and awaiting jobs from RabbitMQ...")
                self._maybe_touch_heartbeat(state="consuming", interval_sec=0.0)

                while (
                    self._is_running
                    and not self._shutdown_requested
                    and self._connection is not None
                    and self._connection.is_open
                ):
                    self._connection.process_data_events(time_limit=1)
                    self._maybe_touch_heartbeat(state="consuming", interval_sec=5.0)

            except pika.exceptions.AMQPConnectionError as conn_err:
                if not self._is_running or self._shutdown_requested:
                    break
                write_worker_heartbeat(state="reconnecting")
                logger.warning(f"[PlanWorker] RabbitMQ disconnected ({conn_err}). Reconnecting in 5s...")
                time.sleep(5)
            except Exception as e:
                if not self._is_running or self._shutdown_requested:
                    break
                write_worker_heartbeat(state="error")
                logger.error(f"[PlanWorker] Consumer loop unexpected exception: {e}", exc_info=True)
                time.sleep(5)
            finally:
                self._close_connection()

    def _close_connection(self) -> None:
        try:
            if self._channel and self._channel.is_open:
                self._channel.stop_consuming()
        except Exception:
            pass
        try:
            if self._connection and self._connection.is_open:
                self._connection.close()
        except Exception:
            pass
        self._channel = None
        self._connection = None

    def stop(self) -> None:
        """Gracefully halts consumer. Safe to call after loop exit or in tests."""
        self._shutdown_requested = True
        self._is_running = False
        self._close_connection()
        logger.info("[PlanWorker] Stopped worker.")


def run_worker():
    """CLI entrypoint for standalone background worker container/process."""
    if "--healthcheck" in sys.argv:
        healthy = check_worker_health()
        sys.exit(0 if healthy else 1)

    configure_logging(
        service_name="ai-worker",
        level=settings.LOG_LEVEL,
        json_format=True if (settings.is_production or settings.LOG_FORMAT.lower() == "json") else None,
    )
    settings.validate_production_secrets()

    worker = PlanWorker()

    def _handle_signal(signum, _frame):
        worker.request_shutdown(signum=signum)

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        worker.start_consuming()
    except KeyboardInterrupt:
        worker.request_shutdown()
    finally:
        worker.stop()


if __name__ == "__main__":
    run_worker()
