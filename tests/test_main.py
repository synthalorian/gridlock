"""Tests for Gridlock FastAPI endpoints."""

import pytest
from fastapi.testclient import TestClient

from gridlock.main import app
from gridlock.models import Capability, Worker, WorkerStatus
from gridlock import redis_backend as rb


client = TestClient(app)


class TestHealth:
    """Health endpoint tests."""

    def test_health(self):
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}


class TestJobs:
    """Job endpoint tests."""

    def test_create_job_minimal(self):
        response = client.post("/jobs", json={"name": "train-model"})
        assert response.status_code == 201
        data = response.json()
        assert data["name"] == "train-model"
        assert data["status"] == "pending"
        assert data["priority"] == 0
        assert data["payload"] == {}

    def test_create_job_with_options(self):
        response = client.post(
            "/jobs",
            json={
                "name": "train-model",
                "payload": {"epochs": 10},
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
                "priority": 50,
            },
        )
        assert response.status_code == 201
        data = response.json()
        assert data["payload"] == {"epochs": 10}
        assert data["priority"] == 50
        assert len(data["required_capabilities"]) == 1
        assert data["required_capabilities"][0]["name"] == "gpu"

    def test_list_jobs(self):
        client.post("/jobs", json={"name": "job-1"})
        client.post("/jobs", json={"name": "job-2"})
        response = client.get("/jobs")
        assert response.status_code == 200
        data = response.json()
        assert len(data) == 2

    def test_get_job(self):
        create_resp = client.post("/jobs", json={"name": "train-model"})
        job_id = create_resp.json()["id"]
        response = client.get(f"/jobs/{job_id}")
        assert response.status_code == 200
        assert response.json()["name"] == "train-model"

    def test_get_job_not_found(self):
        response = client.get("/jobs/nonexistent")
        assert response.status_code == 404
        assert response.json()["detail"] == "Job not found"

    def test_create_job_invalid_bounds_return_422(self):
        for extra in (
            {"priority": -1},
            {"priority": 101},
            {"max_retries": -1},
            {"retry_delay_seconds": -1},
        ):
            response = client.post("/jobs", json={"name": "train-model", **extra})
            assert response.status_code == 422, extra
        assert client.get("/jobs").json() == []

    def test_create_job_boundary_values_accepted(self):
        response = client.post(
            "/jobs",
            json={"name": "train-model", "priority": 100, "max_retries": 0, "retry_delay_seconds": 0},
        )
        assert response.status_code == 201

    def test_create_job_id_does_not_collide_after_delete(self):
        ids = [client.post("/jobs", json={"name": f"job-name-{i}"}).json()["id"] for i in range(3)]
        client.post("/workers", json={"id": "worker-1"})
        dispatch_resp = client.post(f"/jobs/{ids[2]}/dispatch", json={"worker_id": "worker-1"})
        assert dispatch_resp.status_code == 200

        assert rb.delete_job(ids[0]) is True
        response = client.post("/jobs", json={"name": "new-job"})
        assert response.status_code == 201
        new_id = response.json()["id"]
        assert new_id not in ids

        jobs = client.get("/jobs").json()
        assert len(jobs) == 3
        third = client.get(f"/jobs/{ids[2]}").json()
        assert third["name"] == "job-name-2"
        assert third["status"] == "running"

    def test_dead_letter_endpoint_returns_failed_jobs(self):
        empty = client.get("/jobs/dead-letter")
        assert empty.status_code == 200
        assert empty.json() == []

        client.post("/workers", json={"id": "worker-1"})
        create_resp = client.post("/jobs", json={"name": "train", "max_retries": 0})
        job_id = create_resp.json()["id"]
        client.post(f"/jobs/{job_id}/dispatch", json={"worker_id": "worker-1"})
        fail_resp = client.post(f"/jobs/{job_id}/fail", json={"error": "boom"})
        assert fail_resp.json()["status"] == "failed"

        dlq = client.get("/jobs/dead-letter")
        assert dlq.status_code == 200
        assert [j["id"] for j in dlq.json()] == [job_id]

        retry_resp = client.post(f"/jobs/{job_id}/retry")
        assert retry_resp.status_code == 200
        assert client.get("/jobs/dead-letter").json() == []


class TestWorkers:
    """Worker endpoint tests."""

    def test_create_worker(self):
        response = client.post("/workers", json={"id": "worker-1"})
        assert response.status_code == 201
        data = response.json()
        assert data["id"] == "worker-1"
        assert data["status"] == "available"

    def test_create_worker_with_capabilities(self):
        response = client.post(
            "/workers",
            json={
                "id": "worker-1",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        assert response.status_code == 201
        data = response.json()
        assert len(data["capabilities"]) == 1

    def test_create_worker_duplicate(self):
        client.post("/workers", json={"id": "worker-1"})
        response = client.post("/workers", json={"id": "worker-1"})
        assert response.status_code == 409

    def test_list_workers(self):
        client.post("/workers", json={"id": "worker-1"})
        client.post("/workers", json={"id": "worker-2"})
        response = client.get("/workers")
        assert response.status_code == 200
        data = response.json()
        assert len(data) == 2

    def test_get_worker(self):
        client.post("/workers", json={"id": "worker-1"})
        response = client.get("/workers/worker-1")
        assert response.status_code == 200
        assert response.json()["id"] == "worker-1"

    def test_get_worker_not_found(self):
        response = client.get("/workers/nonexistent")
        assert response.status_code == 404
        assert response.json()["detail"] == "Worker not found"


class TestHeartbeat:
    """Heartbeat endpoint tests."""

    def test_heartbeat(self):
        client.post("/workers", json={"id": "worker-1"})
        response = client.post("/workers/worker-1/heartbeat")
        assert response.status_code == 200
        data = response.json()
        assert data["id"] == "worker-1"
        # last_heartbeat should be updated to near-now
        assert data["last_heartbeat"] is not None

    def test_heartbeat_not_found(self):
        response = client.post("/workers/nonexistent/heartbeat")
        assert response.status_code == 404


class TestWorkerHealth:
    """Worker health check endpoint tests."""

    def test_get_worker_health_healthy(self):
        client.post("/workers", json={"id": "worker-1"})
        client.post("/workers/worker-1/heartbeat")
        response = client.get("/workers/worker-1/health")
        assert response.status_code == 200
        data = response.json()
        assert data["worker_id"] == "worker-1"
        assert data["healthy"] is True
        assert data["status"] == "available"
        assert "last_heartbeat" in data

    def test_get_worker_health_offline(self):
        from datetime import UTC, datetime, timedelta
        old_time = datetime.now(UTC) - timedelta(seconds=60)
        worker = Worker(id="worker-1", status=WorkerStatus.AVAILABLE, last_heartbeat=old_time)
        rb.create_worker(worker)
        response = client.get("/workers/worker-1/health")
        assert response.status_code == 200
        data = response.json()
        assert data["healthy"] is False
        assert data["status"] == "available"

    def test_get_worker_health_not_found(self):
        response = client.get("/workers/nonexistent/health")
        assert response.status_code == 404

    def test_get_all_workers_health(self):
        from datetime import UTC, datetime, timedelta
        old_time = datetime.now(UTC) - timedelta(seconds=60)
        worker1 = Worker(id="worker-1", status=WorkerStatus.AVAILABLE, last_heartbeat=old_time)
        rb.create_worker(worker1)
        client.post("/workers", json={"id": "worker-2"})
        client.post("/workers/worker-2/heartbeat")
        response = client.get("/health/workers")
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 2
        assert data["healthy"] == 1
        assert data["unhealthy"] == 1
        assert len(data["workers"]) == 2

    def test_run_health_check(self):
        from datetime import UTC, datetime, timedelta
        old_time = datetime.now(UTC) - timedelta(seconds=60)
        worker = Worker(id="stale-worker", status=WorkerStatus.AVAILABLE, last_heartbeat=old_time)
        rb.create_worker(worker)
        response = client.post("/health/check")
        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 1
        assert "stale-worker" in data["stale_workers_marked_offline"]

    def test_run_health_check_no_stale(self):
        client.post("/workers", json={"id": "worker-1"})
        response = client.post("/health/check")
        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 0
        assert data["stale_workers_marked_offline"] == []


class TestMatch:
    """Job-to-worker matching endpoint tests."""

    def test_match_found(self):
        # Create a worker with GPU capability
        client.post(
            "/workers",
            json={
                "id": "worker-gpu",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        # Create a job requiring GPU
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]

        response = client.get(f"/match/{job_id}")
        assert response.status_code == 200
        data = response.json()
        assert data["match_count"] == 1
        assert data["matches"][0]["id"] == "worker-gpu"

    def test_match_not_found(self):
        # Create worker without required capability
        client.post("/workers", json={"id": "worker-cpu"})
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]

        response = client.get(f"/match/{job_id}")
        assert response.status_code == 200
        data = response.json()
        assert data["match_count"] == 0

    def test_match_job_not_found(self):
        response = client.get("/match/nonexistent")
        assert response.status_code == 404


class TestRankedMatch:
    """Ranked capability matching endpoint tests."""

    def test_ranked_match_sorted_by_score(self):
        # Create workers with varying memory
        client.post(
            "/workers",
            json={
                "id": "worker-small",
                "capabilities": [{"name": "memory", "value": "32"}],
            },
        )
        client.post(
            "/workers",
            json={
                "id": "worker-large",
                "capabilities": [{"name": "memory", "value": "128"}],
            },
        )
        # Create job requiring >= 32GB memory
        create_resp = client.post(
            "/jobs",
            json={
                "name": "big-task",
                "required_capabilities": [{"name": "memory", "value": "32", "operator": "gte"}],
            },
        )
        job_id = create_resp.json()["id"]

        response = client.get(f"/match/{job_id}/ranked")
        assert response.status_code == 200
        data = response.json()
        assert data["match_count"] == 2
        # Large worker should be first (higher score due to bonus)
        assert data["matches"][0]["worker_id"] == "worker-large"
        assert data["matches"][1]["worker_id"] == "worker-small"
        assert data["matches"][0]["score"] > data["matches"][1]["score"]

    def test_ranked_match_min_score_filter(self):
        client.post(
            "/workers",
            json={
                "id": "worker-partial",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        client.post(
            "/workers",
            json={
                "id": "worker-full",
                "capabilities": [
                    {"name": "gpu", "value": "nvidia-a100"},
                    {"name": "os", "value": "linux"},
                ],
            },
        )
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train",
                "required_capabilities": [
                    {"name": "gpu", "value": "nvidia-a100"},
                    {"name": "os", "value": "linux"},
                ],
            },
        )
        job_id = create_resp.json()["id"]

        # With min_score=0.6, only worker-full (score=1.0) should appear
        response = client.get(f"/match/{job_id}/ranked?min_score=0.6")
        assert response.status_code == 200
        data = response.json()
        assert data["match_count"] == 1
        assert data["matches"][0]["worker_id"] == "worker-full"

    def test_ranked_match_missing_capability_excluded(self):
        client.post("/workers", json={"id": "worker-cpu"})
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]

        response = client.get(f"/match/{job_id}/ranked")
        assert response.status_code == 200
        data = response.json()
        assert data["match_count"] == 0
        assert data["matches"] == []

    def test_ranked_match_job_not_found(self):
        response = client.get("/match/nonexistent/ranked")
        assert response.status_code == 404

    def test_ranked_match_response_fields(self):
        client.post(
            "/workers",
            json={
                "id": "worker-1",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]

        response = client.get(f"/match/{job_id}/ranked")
        assert response.status_code == 200
        data = response.json()
        match = data["matches"][0]
        assert "worker_id" in match
        assert "score" in match
        assert "matched_capabilities" in match
        assert "missing_capabilities" in match
        assert match["worker_id"] == "worker-1"
        assert match["matched_capabilities"] == ["gpu"]
        assert match["missing_capabilities"] == []


class TestCompatibilityGraph:
    """Compatibility graph endpoint tests."""

    def test_graph_basic(self):
        client.post(
            "/workers",
            json={
                "id": "worker-gpu",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        client.post("/workers", json={"id": "worker-cpu"})
        client.post(
            "/jobs",
            json={
                "name": "train",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )

        response = client.get("/graph/compatibility")
        assert response.status_code == 200
        data = response.json()
        assert "jobs" in data
        assert "workers" in data
        assert "edges" in data
        assert len(data["edges"]) == 1
        assert data["edges"][0]["job_id"] is not None
        assert data["edges"][0]["worker_id"] == "worker-gpu"
        assert data["edges"][0]["score"] == 1.0

    def test_graph_empty(self):
        response = client.get("/graph/compatibility")
        assert response.status_code == 200
        data = response.json()
        assert data["jobs"] == []
        assert data["workers"] == []
        assert data["edges"] == []
        assert data["edge_count"] == 0

    def test_graph_offline_workers_excluded(self):
        from datetime import UTC, datetime, timedelta
        # Create an offline worker
        old_time = datetime.now(UTC) - timedelta(seconds=60)
        worker = Worker(
            id="worker-offline",
            status=WorkerStatus.OFFLINE,
            last_heartbeat=old_time,
            capabilities=[Capability(name="gpu", value="nvidia-a100")],
        )
        rb.create_worker(worker)
        # Create an available worker
        client.post(
            "/workers",
            json={
                "id": "worker-online",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        client.post(
            "/jobs",
            json={
                "name": "train",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )

        response = client.get("/graph/compatibility")
        assert response.status_code == 200
        data = response.json()
        # Only online worker should be in graph
        assert "worker-online" in data["workers"]
        assert "worker-offline" not in data["workers"]
        assert len(data["edges"]) == 1
        assert data["edges"][0]["worker_id"] == "worker-online"


class TestDispatchLifecycle:
    """Job dispatch and execution lifecycle endpoint tests."""

    def test_dispatch_with_specific_worker(self):
        client.post(
            "/workers",
            json={
                "id": "worker-gpu",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]

        response = client.post(
            f"/jobs/{job_id}/dispatch",
            json={"worker_id": "worker-gpu"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "running"
        assert data["worker_id"] == "worker-gpu"
        assert data["started_at"] is not None

    def test_dispatch_auto_match(self):
        client.post(
            "/workers",
            json={
                "id": "worker-gpu",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]

        response = client.post(f"/jobs/{job_id}/dispatch", json={})
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "running"
        assert data["worker_id"] == "worker-gpu"

    def test_dispatch_auto_match_targets_requested_job(self):
        client.post(
            "/workers",
            json={
                "id": "worker-gpu",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        high_resp = client.post(
            "/jobs",
            json={
                "name": "high-priority",
                "priority": 90,
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        low_resp = client.post(
            "/jobs",
            json={
                "name": "low-priority",
                "priority": 1,
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        high_id = high_resp.json()["id"]
        low_id = low_resp.json()["id"]

        response = client.post(f"/jobs/{low_id}/dispatch", json={})
        assert response.status_code == 200
        data = response.json()
        assert data["id"] == low_id
        assert data["status"] == "running"
        assert data["worker_id"] == "worker-gpu"

        assert client.get(f"/jobs/{high_id}").json()["status"] == "pending"
        assert client.get(f"/jobs/{low_id}").json()["status"] == "running"

    def test_dispatch_auto_match_does_not_dispatch_other_job_when_unmatched(self):
        client.post("/workers", json={"id": "worker-cpu"})
        other_resp = client.post("/jobs", json={"name": "cpu-job"})
        gpu_resp = client.post(
            "/jobs",
            json={
                "name": "gpu-job",
                "priority": 100,
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        other_id = other_resp.json()["id"]
        gpu_id = gpu_resp.json()["id"]

        response = client.post(f"/jobs/{gpu_id}/dispatch", json={})
        assert response.status_code == 409
        assert client.get(f"/jobs/{gpu_id}").json()["status"] == "pending"
        assert client.get(f"/jobs/{other_id}").json()["status"] == "pending"

    def test_dispatch_job_not_found(self):
        response = client.post("/jobs/nonexistent/dispatch", json={"worker_id": "worker-1"})
        assert response.status_code == 404

    def test_dispatch_worker_not_found(self):
        create_resp = client.post("/jobs", json={"name": "train-model"})
        job_id = create_resp.json()["id"]
        response = client.post(
            f"/jobs/{job_id}/dispatch",
            json={"worker_id": "nonexistent"},
        )
        assert response.status_code == 409

    def test_dispatch_job_not_pending(self):
        client.post(
            "/workers",
            json={
                "id": "worker-gpu",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]
        client.post(f"/jobs/{job_id}/dispatch", json={})

        response = client.post(
            f"/jobs/{job_id}/dispatch",
            json={"worker_id": "worker-gpu"},
        )
        assert response.status_code == 409

    def test_dispatch_no_matching_workers(self):
        client.post("/workers", json={"id": "worker-cpu"})
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]

        response = client.post(f"/jobs/{job_id}/dispatch", json={})
        assert response.status_code == 409

    def test_complete_job(self):
        client.post(
            "/workers",
            json={
                "id": "worker-gpu",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]
        client.post(f"/jobs/{job_id}/dispatch", json={})

        response = client.post(
            f"/jobs/{job_id}/complete",
            json={"result": {"accuracy": 0.95}},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "completed"
        assert data["result"] == {"accuracy": 0.95}
        assert data["completed_at"] is not None

        worker_resp = client.get("/workers/worker-gpu")
        assert worker_resp.json()["status"] == "available"
        assert worker_resp.json()["current_job_id"] is None

    def test_complete_job_not_found(self):
        response = client.post("/jobs/nonexistent/complete", json={})
        assert response.status_code == 404

    def test_complete_job_not_running(self):
        create_resp = client.post("/jobs", json={"name": "train-model"})
        job_id = create_resp.json()["id"]
        response = client.post(f"/jobs/{job_id}/complete", json={})
        assert response.status_code == 409

    def test_fail_job(self):
        client.post(
            "/workers",
            json={
                "id": "worker-gpu",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]
        client.post(f"/jobs/{job_id}/dispatch", json={})

        response = client.post(
            f"/jobs/{job_id}/fail",
            json={"error": "Out of memory"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "failed"
        assert data["error"] == "Out of memory"
        assert data["completed_at"] is not None

        worker_resp = client.get("/workers/worker-gpu")
        assert worker_resp.json()["status"] == "available"

    def test_fail_job_not_found(self):
        response = client.post("/jobs/nonexistent/fail", json={})
        assert response.status_code == 404

    def test_fail_job_not_running(self):
        create_resp = client.post("/jobs", json={"name": "train-model"})
        job_id = create_resp.json()["id"]
        response = client.post(f"/jobs/{job_id}/fail", json={})
        assert response.status_code == 409

    def test_cancel_pending_job(self):
        create_resp = client.post("/jobs", json={"name": "train-model"})
        job_id = create_resp.json()["id"]

        response = client.post(f"/jobs/{job_id}/cancel")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "cancelled"
        assert data["completed_at"] is not None

    def test_cancel_running_job(self):
        client.post(
            "/workers",
            json={
                "id": "worker-gpu",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]
        client.post(f"/jobs/{job_id}/dispatch", json={})

        response = client.post(f"/jobs/{job_id}/cancel")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "cancelled"

        worker_resp = client.get("/workers/worker-gpu")
        assert worker_resp.json()["status"] == "available"
        assert worker_resp.json()["current_job_id"] is None

    def test_cancel_job_not_found(self):
        response = client.post("/jobs/nonexistent/cancel")
        assert response.status_code == 404

    def test_cancel_already_completed(self):
        client.post(
            "/workers",
            json={
                "id": "worker-gpu",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]
        client.post(f"/jobs/{job_id}/dispatch", json={})
        client.post(f"/jobs/{job_id}/complete", json={})

        response = client.post(f"/jobs/{job_id}/cancel")
        assert response.status_code == 409

    def test_auto_dispatch_endpoint(self):
        client.post(
            "/workers",
            json={
                "id": "worker-gpu",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )

        response = client.post("/dispatch/auto")
        assert response.status_code == 200
        data = response.json()
        assert data["dispatched"] is True
        assert "job_id" in data
        assert data["worker_id"] == "worker-gpu"

    def test_auto_dispatch_no_jobs(self):
        response = client.post("/dispatch/auto")
        assert response.status_code == 409

    def test_auto_dispatch_no_matching_workers(self):
        client.post("/workers", json={"id": "worker-cpu"})
        client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )

        response = client.post("/dispatch/auto")
        assert response.status_code == 409

    def test_full_lifecycle(self):
        """Test the full job lifecycle: create -> dispatch -> complete."""
        client.post(
            "/workers",
            json={
                "id": "worker-gpu",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]

        job_resp = client.get(f"/jobs/{job_id}")
        assert job_resp.json()["status"] == "pending"

        dispatch_resp = client.post(f"/jobs/{job_id}/dispatch", json={})
        assert dispatch_resp.json()["status"] == "running"
        assert dispatch_resp.json()["worker_id"] == "worker-gpu"

        worker_resp = client.get("/workers/worker-gpu")
        assert worker_resp.json()["status"] == "busy"
        assert worker_resp.json()["current_job_id"] == job_id

        complete_resp = client.post(
            f"/jobs/{job_id}/complete",
            json={"result": {"accuracy": 0.95}},
        )
        assert complete_resp.json()["status"] == "completed"
        assert complete_resp.json()["result"] == {"accuracy": 0.95}

        worker_resp = client.get("/workers/worker-gpu")
        assert worker_resp.json()["status"] == "available"
        assert worker_resp.json()["current_job_id"] is None

    def test_full_lifecycle_with_failure(self):
        """Test the full job lifecycle with failure: create -> dispatch -> fail."""
        client.post(
            "/workers",
            json={
                "id": "worker-gpu",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]

        client.post(f"/jobs/{job_id}/dispatch", json={})

        fail_resp = client.post(
            f"/jobs/{job_id}/fail",
            json={"error": "CUDA out of memory"},
        )
        assert fail_resp.json()["status"] == "failed"
        assert fail_resp.json()["error"] == "CUDA out of memory"

        worker_resp = client.get("/workers/worker-gpu")
        assert worker_resp.json()["status"] == "available"

    def test_full_lifecycle_with_cancel(self):
        """Test the full job lifecycle with cancellation: create -> dispatch -> cancel."""
        client.post(
            "/workers",
            json={
                "id": "worker-gpu",
                "capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        create_resp = client.post(
            "/jobs",
            json={
                "name": "train-model",
                "required_capabilities": [{"name": "gpu", "value": "nvidia-a100"}],
            },
        )
        job_id = create_resp.json()["id"]

        client.post(f"/jobs/{job_id}/dispatch", json={})

        cancel_resp = client.post(f"/jobs/{job_id}/cancel")
        assert cancel_resp.json()["status"] == "cancelled"

        worker_resp = client.get("/workers/worker-gpu")
        assert worker_resp.json()["status"] == "available"


class TestProgressStreaming:
    """WebSocket progress streaming tests."""

    def test_update_progress_rest(self):
        """Update job progress via REST endpoint."""
        create_resp = client.post("/jobs", json={"name": "train-model"})
        job_id = create_resp.json()["id"]

        progress_resp = client.post(
            f"/jobs/{job_id}/progress",
            json={"progress": 42.5, "message": "Processing batch 3 of 10"},
        )
        assert progress_resp.status_code == 200
        data = progress_resp.json()
        assert data["progress"] == 42.5
        assert data["id"] == job_id

        job_resp = client.get(f"/jobs/{job_id}")
        assert job_resp.json()["progress"] == 42.5

    def test_update_progress_not_found(self):
        """Progress update for non-existent job returns 404."""
        response = client.post(
            "/jobs/nonexistent/progress",
            json={"progress": 50.0},
        )
        assert response.status_code == 404

    def test_update_progress_invalid_range(self):
        """Progress outside 0-100 range is rejected."""
        create_resp = client.post("/jobs", json={"name": "train-model"})
        job_id = create_resp.json()["id"]

        response = client.post(
            f"/jobs/{job_id}/progress",
            json={"progress": 150.0},
        )
        assert response.status_code == 422

    def test_websocket_progress_streaming(self):
        """WebSocket receives real-time progress updates."""
        create_resp = client.post("/jobs", json={"name": "train-model"})
        job_id = create_resp.json()["id"]

        with client.websocket_connect(f"/ws/jobs/{job_id}/progress") as ws:
            client.post(f"/jobs/{job_id}/progress", json={"progress": 25.0, "message": "Step 1"})
            data = ws.receive_json()
            assert data["job_id"] == job_id
            assert data["progress"] == 25.0
            assert data["message"] == "Step 1"

            client.post(f"/jobs/{job_id}/progress", json={"progress": 75.0, "message": "Step 3"})
            data = ws.receive_json()
            assert data["progress"] == 75.0
            assert data["message"] == "Step 3"

    def test_websocket_job_not_found(self):
        """WebSocket connection for non-existent job is rejected."""
        from starlette.websockets import WebSocketDisconnect

        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/jobs/nonexistent/progress") as ws:
                ws.receive_text()

    def test_websocket_ping_pong(self):
        """WebSocket responds to ping messages."""
        create_resp = client.post("/jobs", json={"name": "train-model"})
        job_id = create_resp.json()["id"]

        with client.websocket_connect(f"/ws/jobs/{job_id}/progress") as ws:
            ws.send_text("ping")
            response = ws.receive_text()
            assert response == "pong"


class TestNonFiniteInputValidation:
    """Non-finite numbers (NaN, Infinity) must return 422 and never corrupt data."""

    def test_non_finite_numbers_return_422(self):
        job_id = client.post("/jobs", json={"name": "job"}).json()["id"]

        cases = [
            ("/jobs", b'{"name":"x","priority":NaN}'),
            ("/jobs", b'{"name":"x","priority":Infinity}'),
            ("/jobs", b'{"name":"x","max_retries":-Infinity}'),
            ("/jobs", b'{"name":"x","required_capabilities":[{"name":"gpu","value":NaN}]}'),
            ("/workers", b'{"id":NaN}'),
            (f"/jobs/{job_id}/progress", b'{"progress":NaN}'),
            (f"/jobs/{job_id}/progress", b'{"progress":Infinity}'),
            (f"/jobs/{job_id}/progress", b'{"progress":-Infinity}'),
        ]
        for url, body in cases:
            response = client.post(url, content=body, headers={"content-type": "application/json"})
            assert response.status_code == 422, (url, body, response.text)
            assert isinstance(response.json()["detail"], list)

        jobs = client.get("/jobs").json()
        assert len(jobs) == 1
        assert jobs[0]["progress"] == 0.0

    def test_non_finite_in_dict_fields_rejected_without_corruption(self):
        bad_payload = client.post(
            "/jobs",
            content=b'{"name":"x","payload":{"items":[1,{"v":NaN}]}}',
            headers={"content-type": "application/json"},
        )
        assert bad_payload.status_code == 422
        assert client.get("/jobs").json() == []

        client.post("/workers", json={"id": "worker-1"})
        job_id = client.post("/jobs", json={"name": "job"}).json()["id"]
        client.post(f"/jobs/{job_id}/dispatch", json={"worker_id": "worker-1"})

        bad_meta = client.post(
            f"/jobs/{job_id}/progress",
            content=b'{"progress":25,"metadata":{"ratio":Infinity}}',
            headers={"content-type": "application/json"},
        )
        assert bad_meta.status_code == 422
        assert client.get(f"/jobs/{job_id}").json()["progress"] == 0.0

        bad_result = client.post(
            f"/jobs/{job_id}/complete",
            content=b'{"result":{"loss":NaN}}',
            headers={"content-type": "application/json"},
        )
        assert bad_result.status_code == 422
        assert client.get(f"/jobs/{job_id}").json()["status"] == "running"

        ok = client.post(f"/jobs/{job_id}/complete", json={"result": {"loss": 0.25}})
        assert ok.status_code == 200
        assert ok.json()["result"] == {"loss": 0.25}

    def test_ranked_match_rejects_non_finite_min_score(self):
        job_id = client.post("/jobs", json={"name": "job"}).json()["id"]
        for value in ("nan", "inf", "-inf"):
            response = client.get(f"/match/{job_id}/ranked", params={"min_score": value})
            assert response.status_code == 422, value
        assert client.get(f"/match/{job_id}/ranked", params={"min_score": 0.5}).status_code == 200


class TestNonFiniteCapabilityMatching:
    """Capability matching endpoints and dispatch agree for NaN/Inf strings."""

    def test_inf_requirement_consistent_across_endpoints_and_auto_dispatch(self):
        client.post("/workers", json={"id": "w-inf", "capabilities": [{"name": "mem", "value": "inf"}]})
        job_id = client.post(
            "/jobs",
            json={"name": "big", "required_capabilities": [{"name": "mem", "value": "inf", "operator": "gte"}]},
        ).json()["id"]

        assert client.get(f"/match/{job_id}").json()["match_count"] == 1
        ranked = client.get(f"/match/{job_id}/ranked")
        assert ranked.status_code == 200
        assert ranked.json()["match_count"] == 1
        assert ranked.json()["matches"][0]["score"] == 1.0

        graph = client.get("/graph/compatibility").json()
        assert {"job_id": job_id, "worker_id": "w-inf", "score": 1.0} in graph["edges"]

        dispatched = client.post(f"/jobs/{job_id}/dispatch", json={})
        assert dispatched.status_code == 200
        assert dispatched.json()["worker_id"] == "w-inf"
        assert dispatched.json()["status"] == "running"

    def test_nan_string_equality_consistent_across_matching_endpoints(self):
        client.post("/workers", json={"id": "w-nan", "capabilities": [{"name": "tag", "value": "nan"}]})
        job_id = client.post(
            "/jobs",
            json={"name": "tag-job", "required_capabilities": [{"name": "tag", "value": "nan", "operator": "eq"}]},
        ).json()["id"]

        assert client.get(f"/match/{job_id}").json()["match_count"] == 1
        assert client.get(f"/match/{job_id}/ranked").json()["match_count"] == 1
