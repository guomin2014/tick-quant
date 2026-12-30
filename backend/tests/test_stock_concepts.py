"""个股涨停概念查询服务与接口测试。

覆盖: 日期范围内每个涨停概念日返回、概念去重保序、范围边界过滤、
无数据/缺失目录降级、查询参数校验。
"""
from datetime import date
from types import SimpleNamespace

import polars as pl
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.screener import router
from app.services.stock_concepts import StockConceptService


def _write_ext(root, day: date, rows: list[tuple[str, str]]) -> None:
    pdir = root / "ext_data" / "ext_limit_up_concept" / "timeseries" / f"date={day.isoformat()}"
    pdir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "concept": [r[1] for r in rows],
        }
    ).write_parquet(pdir / "part.parquet")


def test_concepts_in_range_returns_each_concept_day_with_dedup(tmp_path):
    _write_ext(tmp_path, date(2026, 12, 1), [
        ("600000.SH", "银行"),
        ("600000.SH", "银行"),
        ("600000.SH", "金融科技"),
        ("000001.SZ", "算力"),
    ])
    _write_ext(tmp_path, date(2026, 12, 5), [
        ("000001.SZ", "算力"),
    ])
    _write_ext(tmp_path, date(2026, 12, 10), [
        ("600000.SH", "银行"),
    ])
    _write_ext(tmp_path, date(2026, 12, 20), [
        ("600000.SH", "未来概念"),
    ])
    svc = StockConceptService(tmp_path)

    result = svc.concepts_in_range(
        "600000.SH", start=date(2026, 12, 1), end=date(2026, 12, 15),
    )
    assert result == {
        "symbol": "600000.SH",
        "items": [
            {"date": "2026-12-01", "concepts": ["银行", "金融科技"]},
            {"date": "2026-12-10", "concepts": ["银行"]},
        ],
    }
    # 不传范围时取最近分区, 包含未来日期分区
    latest = svc.concepts_in_range("600000.SH")
    assert [item["date"] for item in latest["items"]] == ["2026-12-01", "2026-12-10", "2026-12-20"]
    # 大小写容错
    lower = svc.concepts_in_range(
        "000001.sz", start=date(2026, 12, 1), end=date(2026, 12, 31),
    )
    assert [item["date"] for item in lower["items"]] == ["2026-12-01", "2026-12-05"]


def test_concepts_in_range_empty_and_missing_data(tmp_path):
    svc = StockConceptService(tmp_path)
    assert svc.concepts_in_range("600000.SH") == {"symbol": "600000.SH", "items": []}
    assert svc.concepts_in_range("") == {"symbol": "", "items": []}

    _write_ext(tmp_path, date(2026, 12, 1), [("000001.SZ", "算力")])
    missing = svc.concepts_in_range(
        "600000.SH", start=date(2026, 12, 1), end=date(2026, 12, 10),
    )
    assert missing["items"] == []
    outside = svc.concepts_in_range(
        "000001.SZ", start=date(2026, 12, 2), end=date(2026, 12, 10),
    )
    assert outside["items"] == []


def test_stock_concepts_api_validation_and_response(tmp_path):
    _write_ext(tmp_path, date(2026, 12, 10), [("600000.SH", "银行")])
    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    with TestClient(app) as client:
        ok = client.get(
            "/api/screener/stock-concepts",
            params={"symbol": "600000.SH", "start": "2026-12-01", "end": "2026-12-15"},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json() == {
            "symbol": "600000.SH",
            "items": [{"date": "2026-12-10", "concepts": ["银行"]}],
        }
        assert client.get("/api/screener/stock-concepts").status_code == 422
        assert client.get(
            "/api/screener/stock-concepts", params={"symbol": "   "},
        ).status_code == 400
        assert client.get(
            "/api/screener/stock-concepts",
            params={"symbol": "600000.SH", "start": "2026-12-15", "end": "2026-12-01"},
        ).status_code == 400

    empty_app = FastAPI()
    empty_app.include_router(router)
    empty_app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path / "nope"))
    with TestClient(empty_app) as client:
        resp = client.get("/api/screener/stock-concepts", params={"symbol": "600000.SH"})
        assert resp.status_code == 200
        assert resp.json() == {"symbol": "600000.SH", "items": []}
