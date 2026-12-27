"""多日分时 API 契约。"""

import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import polars as pl
import pytest
from fastapi import HTTPException

from app.api import kline as kline_api


def _request(repo=None, capset=None):
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                repo=repo or MagicMock(),
                capabilities=capset or MagicMock(),
            )
        )
    )


@pytest.mark.parametrize("as_of", [None, date(2026, 8, 6)])
def test_minute_range_returns_latest_sessions_with_previous_closes(monkeypatch, as_of):
    today = date(2026, 8, 7)
    monkeypatch.setattr(kline_api, "cn_today", lambda: today)
    repo = MagicMock()
    repo.resolve_asset_type.return_value = "stock"
    # _get_stock_info 走 instruments 内存缓存 (不再走 execute_one DuckDB 查询)
    repo.get_instruments.return_value = pl.DataFrame({
        "symbol": ["600000.SH"],
        "name": ["浦发银行"],
        "total_shares": [1.0],
        "float_shares": [1.0],
    })
    minutes = pl.DataFrame({
        "symbol": ["600000.SH"] * 3,
        "datetime": [
            datetime(2026, 8, 5, 1, 30),
            datetime(2026, 8, 6, 1, 30),
            datetime(2026, 8, 7, 1, 30),
        ],
        "open": [10.0, 11.0, 12.0],
        "high": [10.2, 11.2, 12.2],
        "low": [9.8, 10.8, 11.8],
        "close": [10.1, 11.1, 12.1],
        "volume": [100.0, 110.0, 120.0],
        "amount": [101_000.0, 122_100.0, 145_200.0],
    })
    repo.get_minute_range.side_effect = lambda _symbols, _start, end, **_: minutes.filter(
        pl.col("datetime").dt.date() <= end,
    )
    repo.get_daily_asset.return_value = pl.DataFrame({
        "date": [
            date(2026, 8, 4),
            date(2026, 8, 5),
            date(2026, 8, 6),
            date(2026, 8, 7),
        ],
        "close": [9.9, 10.1, 11.1, 12.1],
    })

    result = kline_api.get_minute_range(_request(repo), "600000.SH", 2, as_of=as_of)

    end = as_of or today
    repo.get_minute_range.assert_called_once_with(["600000.SH"], end - timedelta(days=26), end, asset_type="stock")
    assert result["name"] == "浦发银行"
    assert result["requested_days"] == 2
    assert result["source"] == "local"
    assert [session["date"] for session in result["sessions"]] == [
        (end - timedelta(days=1)).isoformat(),
        end.isoformat(),
    ]
    assert [session["prev_close"] for session in result["sessions"]] == ([9.9, 10.1] if as_of else [10.1, 11.1])
    assert result["sessions"][0]["rows"][0]["close"] == (10.1 if as_of else 11.1)


def test_minute_range_reads_index_store_for_index(monkeypatch):
    """指数分钟K落 kline_index_minute 独立分区, minute-range 按 asset_type=index 读取。"""
    today = date(2026, 12, 27)
    monkeypatch.setattr(kline_api, "cn_today", lambda: today)
    repo = MagicMock()
    repo.resolve_asset_type.return_value = "index"
    repo.get_instruments_asset.return_value = pl.DataFrame()
    repo.get_minute_range.return_value = pl.DataFrame({
        "symbol": ["000001.SH"] * 2,
        "datetime": [datetime(2026, 12, 24, 9, 31), datetime(2026, 12, 24, 9, 32)],
        "open": [3578.35, 3583.61],
        "high": [3579.06, 3586.91],
        "low": [3575.97, 3583.61],
        "close": [3577.31, 3586.91],
        "volume": [20066.0, 9771.0],
        "amount": [2.0e10, 9.7e9],
    })

    result = kline_api.get_minute_range(_request(repo), "000001.SH", 10)

    assert result["asset_type"] == "index"
    assert result["source"] == "local"
    assert [s["date"] for s in result["sessions"]] == ["2026-12-24"]
    assert result["sessions"][0]["rows"][0]["close"] == 3577.31
    repo.get_minute_range.assert_called_once()
    assert repo.get_minute_range.call_args.kwargs["asset_type"] == "index"


def test_sync_minute_single_uses_requested_days(monkeypatch):
    repo = MagicMock()
    repo.resolve_asset_type.return_value = "stock"
    capset = MagicMock()
    sync = MagicMock(return_value=2400)
    refresh = MagicMock()
    monkeypatch.setattr(kline_api, "_minute_allowed", lambda _: True)
    monkeypatch.setattr(kline_api.kline_sync, "sync_and_persist_minute", sync)
    monkeypatch.setattr("app.jobs.daily_pipeline._refresh_single_view", refresh)

    result = asyncio.run(kline_api.sync_minute_single(
        _request(repo, capset),
        {"symbol": "600000.SH", "days": 10},
    ))

    assert result["rows"] == 2400
    sync.assert_called_once_with(
        ["600000.SH"], repo, capset, days=10, force_full_days=True, asset_type="stock",
        date_range=None,
        expected_source=kline_api.kline_sync.minute_source_stamp(),
    )
    refresh.assert_called_once_with(repo, "kline_minute")


def test_sync_minute_single_rejects_invalid_days():
    with pytest.raises(HTTPException, match="days 必须在 1 到 30 之间"):
        asyncio.run(kline_api.sync_minute_single(
            _request(),
            {"symbol": "600000.SH", "days": 0},
        ))


def test_sync_minute_single_with_trade_date_targets_single_day(monkeypatch):
    repo = MagicMock()
    repo.resolve_asset_type.return_value = "stock"
    capset = MagicMock()
    monkeypatch.setattr(kline_api, "cn_today", lambda: date(2026, 11, 10))
    monkeypatch.setattr(kline_api, "_minute_allowed", lambda _: True)
    sync = MagicMock(return_value=240)
    monkeypatch.setattr("app.services.minute_shared_pull.sync_history", sync)
    monkeypatch.setattr("app.jobs.daily_pipeline._refresh_single_view", MagicMock())

    result = asyncio.run(kline_api.sync_minute_single(
        _request(repo, capset),
        {"symbol": "600000.SH", "trade_date": "2026-11-05"},
    ))

    assert result["rows"] == 240
    assert sync.call_args.kwargs["target_date"] == date(2026, 11, 5)


@pytest.mark.parametrize("trade_date", ["2026-13-01", "2026/11/05", "not-a-date"])
def test_sync_minute_single_rejects_invalid_trade_date(trade_date):
    with pytest.raises(HTTPException, match="trade_date"):
        asyncio.run(kline_api.sync_minute_single(
            _request(),
            {"symbol": "600000.SH", "trade_date": trade_date},
        ))


def test_sync_minute_single_rejects_future_trade_date(monkeypatch):
    monkeypatch.setattr(kline_api, "cn_today", lambda: date(2026, 11, 10))
    with pytest.raises(HTTPException, match="不能晚于今天"):
        asyncio.run(kline_api.sync_minute_single(
            _request(),
            {"symbol": "600000.SH", "trade_date": "2026-11-11"},
        ))
