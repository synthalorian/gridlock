"""Pydantic models for Gridlock distributed task queue."""

import math
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, field_validator


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class JobStatus(str, Enum):
    """Job lifecycle states."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class WorkerStatus(str, Enum):
    """Worker availability states."""

    AVAILABLE = "available"
    BUSY = "busy"
    OFFLINE = "offline"


class Capability(BaseModel):
    """A single capability requirement or advertisement.

    Workers advertise capabilities (e.g., gpu=nvidia-a100, os=linux).
    Jobs specify required capabilities as constraints.
    """

    name: str = Field(..., description="Capability name (e.g., 'gpu', 'os', 'arch')")
    value: str = Field(..., description="Capability value (e.g., 'nvidia-a100', 'linux')")
    operator: str = Field(default="eq", description="Comparison operator: eq, neq, gt, gte, lt, lte")

    @field_validator("operator")
    @classmethod
    def _valid_operator(cls, v: str) -> str:
        allowed = {"eq", "neq", "gt", "gte", "lt", "lte"}
        if v not in allowed:
            raise ValueError(f"operator must be one of {allowed}")
        return v

    def matches(self, other: "Capability") -> bool:
        """Check if this capability matches another (typically worker vs job requirement)."""
        if self.name != other.name:
            return False

        # Try numeric comparison first
        try:
            self_val = float(self.value)
            other_val = float(other.value)
            if math.isnan(self_val) or math.isnan(other_val):
                raise ValueError
            ops = {
                "eq": lambda a, b: a == b,
                "neq": lambda a, b: a != b,
                "gt": lambda a, b: a > b,
                "gte": lambda a, b: a >= b,
                "lt": lambda a, b: a < b,
                "lte": lambda a, b: a <= b,
            }
            return ops[other.operator](self_val, other_val)
        except ValueError:
            # Fallback to string comparison for eq/neq only
            if other.operator == "eq":
                return self.value == other.value
            if other.operator == "neq":
                return self.value != other.value
            return False


class Worker(BaseModel):
    """A worker node that executes jobs."""

    id: str = Field(..., description="Unique worker identifier")
    capabilities: list[Capability] = Field(default_factory=list)
    status: WorkerStatus = Field(default=WorkerStatus.AVAILABLE)
    last_heartbeat: datetime = Field(default_factory=lambda: datetime.now(UTC))
    current_job_id: str | None = Field(default=None)

    model_config = {"json_schema_extra": {"examples": [{"id": "worker-1", "capabilities": [{"name": "gpu", "value": "nvidia-a100", "operator": "eq"}], "status": "available"}]}}

    @field_validator("last_heartbeat")
    @classmethod
    def _last_heartbeat_tz_aware(cls, v: datetime) -> datetime:
        return _ensure_utc(v)


class ProgressUpdate(BaseModel):
    """A real-time progress update for a running job."""

    job_id: str = Field(..., description="Job identifier")
    progress: float = Field(..., ge=0.0, le=100.0, description="Progress percentage (0-100)")
    message: str | None = Field(default=None, description="Optional status message")
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    metadata: dict[str, Any] | None = Field(default=None, description="Optional extra data")

    model_config = {"json_schema_extra": {"examples": [{"job_id": "job-1", "progress": 42.5, "message": "Processing batch 3 of 10", "metadata": {"batch": 3, "total_batches": 10}}]}}


class Job(BaseModel):
    """A unit of work to be dispatched to a matching worker."""

    id: str = Field(..., description="Unique job identifier")
    name: str = Field(..., description="Human-readable job name")
    payload: dict[str, Any] = Field(default_factory=dict, description="Job input data")
    required_capabilities: list[Capability] = Field(default_factory=list)
    priority: int = Field(default=0, ge=0, le=100, description="Higher values = higher priority")
    status: JobStatus = Field(default=JobStatus.PENDING)
    worker_id: str | None = Field(default=None)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = Field(default=None)
    completed_at: datetime | None = Field(default=None)
    result: dict[str, Any] | None = Field(default=None)
    error: str | None = Field(default=None)
    progress: float = Field(default=0.0, ge=0.0, le=100.0, description="Current progress percentage (0-100)")
    retry_count: int = Field(default=0, ge=0, description="Number of retry attempts already consumed")
    max_retries: int = Field(default=0, ge=0, description="Maximum number of automatic retries on failure")
    retry_delay_seconds: int = Field(default=1, ge=0, description="Base delay for exponential backoff retries")
    next_retry_at: datetime | None = Field(default=None, description="Earliest time this job is eligible for retry")
    errors: list[str] = Field(default_factory=list, description="History of error messages from failed attempts")

    model_config = {"json_schema_extra": {"examples": [{"id": "job-1", "name": "train-model", "payload": {"epochs": 10}, "required_capabilities": [{"name": "gpu", "value": "1", "operator": "gte"}], "priority": 50}]}}

    @field_validator("created_at", "started_at", "completed_at", "next_retry_at")
    @classmethod
    def _datetimes_tz_aware(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v) if v is not None else None

    def can_run_on(self, worker: Worker) -> bool:
        """Check if this job can be executed by the given worker."""
        for req in self.required_capabilities:
            if not any(cap.matches(req) for cap in worker.capabilities):
                return False
        return True
