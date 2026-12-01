"""Shared MongoDB + in-memory job lifecycle store for async plan generation."""

from datetime import datetime, timezone
from typing import Any, Dict, Optional
import pymongo

from app.config import settings
from app.core.logger import logger


def _iso(dt: Any) -> Optional[str]:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    return str(dt)


class JobLifecycleStore:
    """Persists plan job status transitions and generated plans in MongoDB."""

    def __init__(self, mongodb_uri: Optional[str] = None):
        self.mongodb_uri = mongodb_uri or settings.MONGODB_URI
        self._mongo_client: Optional[pymongo.MongoClient] = None
        self._memory_jobs: Dict[str, Dict[str, Any]] = {}
        self._memory_plans: Dict[str, Dict[str, Any]] = {}

    @property
    def db(self):
        if settings.ENVIRONMENT == "test":
            return None
        if self._mongo_client is None:
            try:
                client = pymongo.MongoClient(
                    self.mongodb_uri,
                    serverSelectionTimeoutMS=2000,
                    connectTimeoutMS=2000,
                )
                client.admin.command("ping")
                self._mongo_client = client
                logger.info(f"[JobStore] Connected to MongoDB ({settings.MONGODB_DB_NAME})")
            except Exception as exc:
                logger.warning(f"[JobStore] MongoDB unreachable ({exc}). Using in-memory fallback.")
                self._mongo_client = None
        if self._mongo_client is not None:
            return self._mongo_client[settings.MONGODB_DB_NAME]
        return None

    def ping(self) -> bool:
        """Verifies live MongoDB reachability with a short timeout."""
        if settings.ENVIRONMENT == "test" and self._mongo_client is None:
            return False
        try:
            if self._mongo_client is None:
                client = pymongo.MongoClient(
                    self.mongodb_uri,
                    serverSelectionTimeoutMS=1500,
                    connectTimeoutMS=1500,
                )
                client.admin.command("ping")
                self._mongo_client = client
                return True
            self._mongo_client.admin.command("ping")
            return True
        except Exception as exc:
            logger.warning(f"[JobStore] MongoDB ping failed ({exc})")
            self._mongo_client = None
            return False

    def create_job(self, job_id: str, user_id: str) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        record = {
            "job_id": job_id,
            "userId": user_id,
            "status": "PENDING",
            "plan": None,
            "error": None,
            "createdAt": now,
            "updatedAt": now,
        }
        self._memory_jobs[job_id] = dict(record)

        database = self.db
        if database is not None:
            database.job_lifecycle.update_one(
                {"job_id": job_id},
                {
                    "$set": {
                        "userId": user_id,
                        "status": "PENDING",
                        "updatedAt": now,
                    },
                    "$setOnInsert": {"createdAt": now},
                },
                upsert=True,
            )
        return record

    def mark_processing(self, job_id: str, user_id: str) -> None:
        now = datetime.now(timezone.utc)
        existing = self._memory_jobs.get(job_id) or {
            "job_id": job_id,
            "userId": user_id,
            "createdAt": now,
        }
        existing.update({"userId": user_id, "status": "PROCESSING", "updatedAt": now})
        self._memory_jobs[job_id] = existing

        database = self.db
        if database is not None:
            database.job_lifecycle.update_one(
                {"job_id": job_id},
                {
                    "$set": {"userId": user_id, "status": "PROCESSING", "updatedAt": now},
                    "$setOnInsert": {"createdAt": now},
                },
                upsert=True,
            )

    def save_completed_plan(
        self,
        user_id: str,
        job_id: str,
        form_data: Dict[str, Any],
        plan: Dict[str, Any],
    ) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        final_plan = dict(plan)
        database = self.db

        if form_data.get("regenerationScope") == "diet":
            existing_plan = None
            if database is not None:
                existing_doc = database.user_plans.find_one({"userId": user_id})
                existing_plan = (existing_doc or {}).get("plan")
            elif user_id in self._memory_plans:
                existing_plan = self._memory_plans[user_id].get("plan")

            if isinstance(existing_plan, dict) and isinstance(final_plan.get("diet_plan"), list):
                merged = dict(existing_plan)
                merged["diet_plan"] = final_plan["diet_plan"]
                if final_plan.get("recommendations") is not None:
                    merged["recommendations"] = final_plan["recommendations"]
                if final_plan.get("motivation_tips") is not None:
                    merged["motivation_tips"] = final_plan["motivation_tips"]
                final_plan = merged

        plan_record = {
            "userId": user_id,
            "job_id": job_id,
            "formData": {**form_data, "userId": user_id},
            "plan": final_plan,
            "status": "COMPLETED",
            "updatedAt": now,
        }
        self._memory_plans[user_id] = plan_record

        existing_job = self._memory_jobs.get(job_id) or {"job_id": job_id, "createdAt": now}
        existing_job.update(
            {
                "userId": user_id,
                "status": "COMPLETED",
                "plan": final_plan,
                "error": None,
                "updatedAt": now,
            }
        )
        self._memory_jobs[job_id] = existing_job

        if database is not None:
            database.user_plans.update_one(
                {"userId": user_id},
                {"$set": plan_record, "$setOnInsert": {"createdAt": now}},
                upsert=True,
            )
            database.job_lifecycle.update_one(
                {"job_id": job_id},
                {
                    "$set": {
                        "userId": user_id,
                        "status": "COMPLETED",
                        "plan": final_plan,
                        "error": None,
                        "updatedAt": now,
                    },
                    "$setOnInsert": {"createdAt": now},
                },
                upsert=True,
            )
            logger.info(f"[JobStore] Saved completed plan for user {user_id} (job {job_id}) to MongoDB")
        else:
            logger.info(f"[JobStore] Saved completed plan for user {user_id} (job {job_id}) in memory")

        return plan_record

    def mark_failed(self, user_id: str, job_id: str, error_msg: str) -> None:
        now = datetime.now(timezone.utc)
        existing_job = self._memory_jobs.get(job_id) or {"job_id": job_id, "createdAt": now}
        existing_job.update(
            {
                "userId": user_id,
                "status": "FAILED",
                "error": error_msg,
                "updatedAt": now,
            }
        )
        self._memory_jobs[job_id] = existing_job

        database = self.db
        if database is not None:
            database.job_lifecycle.update_one(
                {"job_id": job_id},
                {
                    "$set": {
                        "userId": user_id,
                        "status": "FAILED",
                        "error": error_msg,
                        "updatedAt": now,
                    },
                    "$setOnInsert": {"createdAt": now},
                },
                upsert=True,
            )

    def get_job(self, job_id: str, user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        database = self.db
        doc: Optional[Dict[str, Any]] = None

        if database is not None:
            query: Dict[str, Any] = {"job_id": job_id}
            if user_id:
                query["userId"] = user_id
            doc = database.job_lifecycle.find_one(query, {"_id": 0})
        else:
            candidate = self._memory_jobs.get(job_id)
            if candidate and (not user_id or candidate.get("userId") == user_id):
                doc = dict(candidate)

        if not doc:
            return None

        return {
            "job_id": doc["job_id"],
            "userId": doc.get("userId"),
            "status": doc.get("status", "PENDING"),
            "plan": doc.get("plan"),
            "error": doc.get("error"),
            "created_at": _iso(doc.get("createdAt")),
            "updated_at": _iso(doc.get("updatedAt")),
        }


job_store = JobLifecycleStore()
