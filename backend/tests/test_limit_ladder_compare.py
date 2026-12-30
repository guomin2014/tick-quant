"""连板梯队「与昨日晋级对比」端点测试。

昨日涨停集合来自前一交易日 enriched 分区 consecutive_limit_ups>0 (窄读);
今日晋级来自当日 enriched signal_limit_up + 连板数。
"""
from datetime import date
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.screener import router

AS_OF = date(2026, 12, 25)
PREV = date(2026, 12, 24)
PREV2 = date(2026, 12, 23)


def _write_partition(root, d: date, rows: list[dict]) -> None:
    pdir = root / "kline_daily_enriched" / f"date={d.isoformat()}"
    pdir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).write_parquet(pdir / "part.parquet")


def _make_repo(tmp_path):
    # 昨日涨停: A=2板, B=1板, C=3板; raw_close/前收 → 涨跌幅 10%/20%/30%
    _write_partition(tmp_path, PREV, [
        {"symbol": "000001.SZ", "consecutive_limit_ups": 2, "raw_close": 11.0, "close": 11.0},
        {"symbol": "000002.SZ", "consecutive_limit_ups": 1, "raw_close": 12.0, "close": 12.0},
        {"symbol": "000003.SZ", "consecutive_limit_ups": 3, "raw_close": 13.0, "close": 13.0},
        {"symbol": "000004.SZ", "consecutive_limit_ups": 0, "raw_close": 9.0, "close": 9.0},  # 非涨停, 不计入
    ])
    _write_partition(tmp_path, PREV2, [
        {"symbol": "000001.SZ", "raw_close": 10.0},
        {"symbol": "000002.SZ", "raw_close": 10.0},
        {"symbol": "000003.SZ", "raw_close": 10.0},
        {"symbol": "000004.SZ", "raw_close": 9.0},
    ])
    # 今日: A 晋级 2→3, B 晋级 1→2, C 未涨停, D 今日首板但昨日非涨停(不在 prev 集合)
    today = pl.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ"],
        "date": [AS_OF] * 5,
        "name": ["甲", "乙", "丙", "丁", "戊"],
        "signal_limit_up": [True, True, False, True, True],
        "signal_broken_limit_up": [False, False, True, False, False],
        "consecutive_limit_ups": [3, 2, 0, 1, 1],
        "close": [12.1, 13.2, 13.0, 4.5, 5.5],
        "change_pct": [0.10, 0.10, -0.02, 0.10, 0.10],
    })
    instruments = pl.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ", "000003.SZ"],
        "name": ["甲", "乙", "丙"],
    })
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        get_enriched_latest_asset=lambda asset: (today, AS_OF),
        get_enriched_history=lambda *a: pl.DataFrame(),
        get_instruments_asset=lambda asset: instruments,
    )
    return repo


def _client(tmp_path):
    app = FastAPI()
    app.include_router(router)
    app.state.repo = _make_repo(tmp_path)
    app.state.depth_service = SimpleNamespace(
        get_sealed_map=lambda *a, **k: {}, is_sealed_ready=lambda *a: False,
    )
    return TestClient(app)


def test_limit_ladder_compare(tmp_path):
    with _client(tmp_path) as client:
        resp = client.get("/api/screener/limit-ladder/compare", params={"as_of": str(AS_OF)})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["as_of"] == str(AS_OF)
    assert data["prev_date"] == str(PREV)
    assert data["prev_total"] == 3
    # 晋级: A(2→3) + B(1→2) = 2; C 未晋级; D/戊 不在昨日集合
    assert data["advance_total"] == 2
    assert data["advance_rate"] == pytest.approx(2 / 3)
    # 炸板: C(3板) 今日炸板 → broken_total=1, 炸板率 1/3
    assert data["broken_total"] == 1
    assert data["broken_rate"] == pytest.approx(1 / 3)

    rows = {r["prev_boards"]: r for r in data["rows"]}
    assert set(rows) == {1, 2, 3}
    # 按昨日板数降序排列
    assert [r["prev_boards"] for r in data["rows"]] == [3, 2, 1]

    r3 = rows[3]
    assert r3["prev"][0]["symbol"] == "000003.SZ"
    # 昨日股的涨跌幅/换手率显示今日值 (C 今日 -0.02), 今日缺数据才回退昨日值
    assert r3["prev"][0]["change_pct"] == pytest.approx(-0.02)
    assert r3["prev"][0]["broken"] is True
    assert r3["broken_count"] == 1 and r3["broken_rate"] == 1.0
    assert r3["prev"][0]["name"] == "丙"
    assert r3["curr"] == [] and r3["rate"] == 0.0

    r2 = rows[2]
    assert r2["curr_boards"] == 3 and r2["curr_count"] == 1
    assert r2["curr"][0]["symbol"] == "000001.SZ"
    assert r2["curr"][0]["close"] == pytest.approx(12.1)
    assert r2["rate"] == 1.0

    r1 = rows[1]
    assert r1["curr_boards"] == 2 and r1["curr_count"] == 1
    assert r1["curr"][0]["symbol"] == "000002.SZ"


def test_limit_ladder_compare_no_prev_partition(tmp_path):
    # 无前一分区 → 空结果而非 500
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        get_enriched_latest_asset=lambda asset: (pl.DataFrame(), None),
        get_enriched_history=lambda *a: pl.DataFrame(),
        get_instruments_asset=lambda asset: pl.DataFrame(),
    )
    app = FastAPI()
    app.include_router(router)
    app.state.repo = repo
    with TestClient(app) as client:
        resp = client.get("/api/screener/limit-ladder/compare", params={"as_of": str(AS_OF)})
    assert resp.status_code == 200
    assert resp.json()["rows"] == []
    assert resp.json()["prev_total"] == 0
