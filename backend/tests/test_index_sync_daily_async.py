"""指数日K同步端点异步化: 立即返回 job_id, 任务后台执行并把结果写进 job.result。"""
from __future__ import annotations

import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import indices, pipeline
from app.services import index_sync
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet


def _capset() -> CapabilitySet:
    return CapabilitySet({Cap.KLINE_DAILY_BATCH: CapabilityLimits(batch=50, rpm=30)})


def _client(monkeypatch, tmp_path):
    repo = SimpleNamespace(refresh_cache=lambda: None)
    app = FastAPI()
    app.state.repo = repo
    app.state.capabilities = _capset()
    app.include_router(indices.router)
    app.include_router(pipeline.router)
    return TestClient(app)


def test_sync_daily_returns_job_id_and_completes(monkeypatch):
    calls = {}

    def persist(repo, capset, **kwargs):
        calls.update(kwargs)
        kwargs["on_chunk_done"](1, 2)
        if kwargs.get("coverage") is not None:
            kwargs["coverage"]["status"] = "full"
        return 42

    monkeypatch.setattr(index_sync, "sync_index_instruments", lambda *a, **k: 3)
    monkeypatch.setattr(index_sync, "sync_and_persist_index_daily", persist)

    with _client(monkeypatch, None) as client:
        resp = client.post("/api/index/sync_daily?days=30")
        assert resp.status_code == 200
        job_id = resp.json()["job_id"]
        assert job_id

        job = {}
        for _ in range(200):
            job = client.get(f"/api/pipeline/jobs/{job_id}").json()
            if job["status"] in ("succeeded", "failed"):
                break
            time.sleep(0.05)

        assert job["status"] == "succeeded", job.get("error")
        assert job["kind"] == "index_daily_sync"
        assert job["result"]["rows_written"] == 42
        assert job["result"]["index_count"] == 3
        assert job["result"]["custom_coverage"] == {"status": "full"}
        # 天数参数透传为 start/end 窗口
        assert calls["start_date"] is not None and calls["end_date"] is not None


def test_sync_daily_reuses_active_job(monkeypatch):
    from app.services.pipeline_jobs import job_store

    job_id, is_new = job_store.create(kind="pipeline")
    assert is_new
    try:
        monkeypatch.setattr(index_sync, "sync_index_instruments", lambda *a, **k: 0)
        called = []
        monkeypatch.setattr(
            index_sync, "sync_and_persist_index_daily",
            lambda *a, **k: called.append(1) or 0,
        )
        with _client(monkeypatch, None) as client:
            resp = client.post("/api/index/sync_daily?days=30")
            assert resp.status_code == 200
            body = resp.json()
            assert body["job_id"] == job_id
            assert body["reused"] is True
    finally:
        job_store.terminate(job_id, "test cleanup")
