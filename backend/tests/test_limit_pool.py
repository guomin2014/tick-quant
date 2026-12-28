"""涨跌停池服务 (fuyao 专有) 与连板梯队兜底/透传契约测试。

覆盖:
- services.limit_pool: symbol 推导、按日缓存、非交易日回退、source_unavailable、
  连板天梯矩阵解析与当日缓存
- /api/screener/limit-pools、/limit-up-ladder 端点
- /api/screener/limit-ladder 在 depth5 sealed 未就绪时的池兜底与 pool 字段透传
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import screener as screener_api
from app.api.screener import router
from app.services import limit_pool


class _FakeProvider:
    """最小 fuyao provider: 三池 + 天梯。"""

    def __init__(self, pools=None, ladder=None, error: Exception | None = None):
        self._pools = pools or {}
        self._ladder = ladder or {}
        self._error = error
        self.pool_calls = 0

    def _maybe_raise(self):
        self.pool_calls += 1
        if self._error is not None:
            raise self._error

    def limit_up_pool(self, date=None):
        self._maybe_raise()
        return self._pools.get("up", {"item": []})

    def limit_down_pool(self, date=None):
        self._maybe_raise()
        return self._pools.get("down", {"item": []})

    def limit_break_pool(self, date=None):
        self._maybe_raise()
        return self._pools.get("break", {"item": []})

    def limit_up_ladder(self):
        if self._error is not None:
            raise self._error
        return self._ladder


def _mk_pool_item(thscode=None, ticker=None, **extra):
    item = {"thscode": thscode, "ticker": ticker, "name": "测试股"}
    item.update(extra)
    return item


def _seed_trading_day(data_dir: Path, d: date) -> None:
    (data_dir / "kline_daily" / f"date={d.isoformat()}").mkdir(parents=True, exist_ok=True)


# ================================================================
# services.limit_pool
# ================================================================

def test_pool_map_derives_symbol_and_drops_unidentified(tmp_path):
    data = {"item": [
        _mk_pool_item(thscode="002731.SZ", seal_money=1.0),
        _mk_pool_item(ticker="002731"),          # thscode 缺失 → ticker 推导
        _mk_pool_item(),                          # 无任何代码 → 丢弃
        "not-a-dict",
    ]}
    m = limit_pool._pool_map(data)
    assert set(m) == {"002731.SZ"}
    # 后写覆盖: ticker 推导行覆盖 thscode 行 (同 symbol)
    assert m["002731.SZ"]["ticker"] == "002731"


def test_get_limit_pool_source_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(limit_pool, "_provider", lambda: None)
    payload = limit_pool.get_limit_pool(tmp_path)
    assert payload == {"state": "source_unavailable"}


def test_get_limit_pool_ok_and_caches_history(tmp_path, monkeypatch):
    day = date(2026, 12, 23)
    _seed_trading_day(tmp_path, day)
    provider = _FakeProvider(pools={
        "up": {"item": [_mk_pool_item(thscode="600000.SH", seal_money=1000.0)]},
        "down": {"item": [_mk_pool_item(thscode="000001.SZ")]},
        "break": {"item": []},
    })
    monkeypatch.setattr(limit_pool, "_provider", lambda: provider)

    payload = limit_pool.get_limit_pool(tmp_path, day)
    assert payload["state"] == "ok"
    assert payload["trade_date"] == day.isoformat()
    assert "600000.SH" in payload["up"]
    assert "000001.SZ" in payload["down"]

    # 历史日按池独立落盘缓存; 二次调用不再触发 provider
    for kind in ("up", "down", "break"):
        cache = tmp_path / "limit_pool" / kind / f"date={day.isoformat()}.json"
        assert cache.exists()
    monkeypatch.setattr(limit_pool, "_provider", lambda: None)
    cached = limit_pool.get_limit_pool(tmp_path, day)
    assert cached["state"] == "ok"
    assert "600000.SH" in cached["up"]


def test_get_limit_pool_fallback_prev_on_error(tmp_path, monkeypatch):
    from app.plugins.fuyao.client import FuyaoError

    today = limit_pool.cn_today()
    prev = today - timedelta(days=1)
    _seed_trading_day(tmp_path, prev)
    _seed_trading_day(tmp_path, today)
    # 预置上一交易日缓存
    prev_payload = {"state": "ok", "requested_date": prev.isoformat(),
                    "trade_date": prev.isoformat(), "up": {"600000.SH": {}},
                    "down": {}, "break": {}}
    cache_dir = tmp_path / "limit_pool"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / f"date={prev.isoformat()}.json").write_text(
        json.dumps(prev_payload), encoding="utf-8")

    provider = _FakeProvider(error=FuyaoError("code=1002"))
    monkeypatch.setattr(limit_pool, "_provider", lambda: provider)
    payload = limit_pool.get_limit_pool(tmp_path, today)
    assert payload["state"] == "fallback_prev"
    assert payload["requested_date"] == today.isoformat()
    assert payload["trade_date"] == prev.isoformat()
    assert "600000.SH" in payload["up"]


def test_get_limit_pool_no_data_when_provider_fails(tmp_path, monkeypatch):
    from app.plugins.fuyao.client import FuyaoError

    today = limit_pool.cn_today()
    _seed_trading_day(tmp_path, today)
    provider = _FakeProvider(error=FuyaoError("boom"))
    monkeypatch.setattr(limit_pool, "_provider", lambda: provider)
    # 当日失败且无上一交易日缓存可回退 → no_data
    payload = limit_pool.get_limit_pool(tmp_path, today)
    assert payload["state"] == "no_data"


def test_get_ladder_matrix_parses_days_and_caches(tmp_path, monkeypatch):
    provider = _FakeProvider(ladder={
        "window": {"length": 30, "date_list": ["2026-12-23"], "board_caps": {}},
        "item": [
            {"date": "2026-12-23", "boards": {"two_board": [{"thscode": "600000.SH"}]}},
            {"date": "", "boards": {}},   # 无日期 → 丢弃
            "bad",
        ],
    })
    monkeypatch.setattr(limit_pool, "_provider", lambda: provider)
    payload = limit_pool.get_ladder_matrix(tmp_path)
    assert payload["state"] == "ok"
    assert payload["window"]["length"] == 30
    assert set(payload["days"]) == {"2026-12-23"}
    assert payload["days"]["2026-12-23"]["boards"]["two_board"][0]["thscode"] == "600000.SH"

    # 当日已拉则复用缓存, 不再请求 provider
    monkeypatch.setattr(limit_pool, "_provider", lambda: None)
    again = limit_pool.get_ladder_matrix(tmp_path)
    assert again["state"] == "ok"
    assert set(again["days"]) == {"2026-12-23"}


def test_get_ladder_matrix_source_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(limit_pool, "_provider", lambda: None)
    assert limit_pool.get_ladder_matrix(tmp_path) == {"state": "source_unavailable"}


# ================================================================
# API 端点
# ================================================================

def _app_with_repo(tmp_path) -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    return app


def test_limit_pools_endpoint(tmp_path, monkeypatch):
    day = date(2026, 12, 23)
    _seed_trading_day(tmp_path, day)
    provider = _FakeProvider(pools={
        "up": {"item": [_mk_pool_item(thscode="600000.SH", seal_money=5e7)]},
    })
    monkeypatch.setattr(limit_pool, "_provider", lambda: provider)
    with TestClient(_app_with_repo(tmp_path)) as client:
        resp = client.get("/api/screener/limit-pools", params={"as_of": str(day)})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["state"] == "ok"
    assert "600000.SH" in body["up"]


def test_limit_up_ladder_endpoint(tmp_path, monkeypatch):
    provider = _FakeProvider(ladder={
        "window": {"length": 1},
        "item": [{"date": "2026-12-23", "boards": {"two_board": []}}],
    })
    monkeypatch.setattr(limit_pool, "_provider", lambda: provider)
    with TestClient(_app_with_repo(tmp_path)) as client:
        resp = client.get("/api/screener/limit-up-ladder")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["state"] == "ok"
    assert "2026-12-23" in body["days"]


# ================================================================
# limit-ladder 池兜底与透传
# ================================================================

def _ladder_repo(tmp_path, as_of: date):
    symbols = ["002623.SZ", "603706.SH", "600000.SH"]
    snapshot = pl.DataFrame({
        "symbol": symbols, "date": [as_of] * 3,
        "name": ["甲", "乙", "丙"],
        "close": [11.0, 22.0, 33.0],
        "open": [11.0] * 3, "high": [11.0] * 3, "low": [11.0] * 3,
        "signal_limit_up": [True, True, True],
        "signal_limit_down": [False] * 3,
        "consecutive_limit_ups": [2, 1, 3],
        "consecutive_limit_downs": [0] * 3,
    })
    return SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        get_enriched_latest_asset=lambda asset: (snapshot, as_of),
        get_enriched_history=lambda *args: snapshot,
        get_instruments_asset=lambda asset: pl.DataFrame({"symbol": [], "name": []}),
    )


def _ladder_app(tmp_path, as_of: date, *, sealed_ready: bool):
    app = FastAPI()
    app.include_router(router)
    app.state.repo = _ladder_repo(tmp_path, as_of)
    sealed_map = (
        {"600000.SH": {"sealed": True, "vol": 100, "ready": True}} if sealed_ready else {}
    )
    app.state.depth_service = SimpleNamespace(
        get_sealed_map=lambda *a, **k: sealed_map,
        is_sealed_ready=lambda *a: sealed_ready,
        get_sealed_age=lambda *a: None,
    )
    return app


def test_limit_ladder_pool_fallback_and_passthrough(tmp_path, monkeypatch):
    as_of = date(2026, 12, 23)
    pool_payload = {
        "state": "ok", "trade_date": as_of.isoformat(),
        "up": {"002623.SZ": _mk_pool_item(thscode="002623.SZ", seal_money=2.2e7,
                                          last_price=11.0, limit_up_reason="测试题材")},
        "down": {},
        "break": {"603706.SH": _mk_pool_item(thscode="603706.SH", open_times=2)},
    }
    monkeypatch.setattr(screener_api, "_load_limit_pool", lambda *a, **k: pool_payload)

    with TestClient(_ladder_app(tmp_path, as_of, sealed_ready=False)) as client:
        resp = client.get("/api/screener/limit-ladder",
                          params={"as_of": str(as_of), "direction": "up"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["limit_pool"] == {"state": "ok", "trade_date": as_of.isoformat()}

    stocks = {s["symbol"]: s for t in body["tiers"] for s in t["stocks"]}
    # 涨停池命中 → sealed real + seal_money 换算手数 + pool 透传
    real = stocks["002623.SZ"]
    assert real["sealed_status"] == "real"
    assert real["sealed_vol"] == pytest.approx(2.2e7 / (11.0 * 100))
    assert real["pool"]["limit_up_reason"] == "测试题材"
    # 炸板池命中 → 与 depth5 fake 同口径: 状态降级 + fake
    fake = stocks["603706.SH"]
    assert fake["status"] == "broken"
    assert fake["sealed_status"] == "fake"
    assert fake["pool"]["open_times"] == 2
    # 未命中池 → 保持降级空值, 无 pool 字段
    plain = stocks["600000.SH"]
    assert plain["sealed_status"] is None
    assert "pool" not in plain


def test_limit_ladder_pool_skipped_when_sealed_ready(tmp_path, monkeypatch):
    as_of = date(2026, 12, 23)
    called = []

    def _spy(*a, **k):
        called.append(1)
        return {"state": "ok", "trade_date": as_of.isoformat(), "up": {}, "down": {}, "break": {}}

    monkeypatch.setattr(screener_api, "_load_limit_pool", _spy)
    with TestClient(_ladder_app(tmp_path, as_of, sealed_ready=True)) as client:
        resp = client.get("/api/screener/limit-ladder",
                          params={"as_of": str(as_of), "direction": "up"})
    assert resp.status_code == 200, resp.text
    assert called == []
    assert resp.json()["limit_pool"] is None
