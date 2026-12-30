"""价格正态分布(分时高低点出现时刻分布)算法与 API 契约。"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import polars as pl
import pytest
from fastapi import HTTPException

from app.api import stock_analysis as stock_analysis_api
from app.services.price_distribution import (
    build_price_distribution,
    compute_price_distribution,
)


def _bar(day: str, hhmm: str, low: float = 10.0, high: float = 10.0) -> dict:
    return {
        "datetime": datetime.fromisoformat(f"{day}T{hhmm}:00"),
        "low": low,
        "high": high,
    }


def _points_by_time(result: dict) -> dict[str, dict]:
    return {point["time"]: point for point in result["points"]}


def test_example_low_and_high_distribution_across_granularities():
    bars = pl.DataFrame([
        # 12-01 最低价 9.0 出现在 09:30，最高价 11.0 出现在 10:00
        _bar("2026-12-01", "09:30", low=9.0, high=10.0),
        _bar("2026-12-01", "10:00", low=9.8, high=11.0),
        # 12-02 最低价 8.9 出现在 09:31，最高价 12.0 出现在 10:30
        _bar("2026-12-02", "09:31", low=8.9, high=10.0),
        _bar("2026-12-02", "10:30", low=9.5, high=12.0),
    ])

    one_min = build_price_distribution(bars, 1)
    points = _points_by_time(one_min)
    assert one_min["trading_days"] == 2
    assert one_min["dates"] == ["2026-12-01", "2026-12-02"]
    assert points["09:30"]["low_count"] == 1 and points["09:30"]["low_ratio"] == 0.5
    assert points["09:31"]["low_count"] == 1 and points["09:31"]["low_ratio"] == 0.5
    assert points["10:00"]["high_count"] == 1 and points["10:00"]["high_ratio"] == 0.5
    assert points["10:30"]["high_count"] == 1 and points["10:30"]["high_ratio"] == 0.5
    assert sum(p["low_ratio"] for p in one_min["points"]) == pytest.approx(1.0)
    assert sum(p["high_ratio"] for p in one_min["points"]) == pytest.approx(1.0)
    assert len(one_min["points"]) == 241

    five_min = build_price_distribution(bars, 5)
    five_points = _points_by_time(five_min)
    assert five_points["09:35"]["low_count"] == 2
    assert five_points["09:35"]["low_ratio"] == 1.0
    assert five_points["09:35"]["high_count"] == 0
    assert five_points["10:00"]["high_count"] == 1
    assert five_points["10:30"]["high_count"] == 1
    assert len(five_min["points"]) == 48

    sixty_min = build_price_distribution(bars, 60)
    sixty_points = _points_by_time(sixty_min)
    assert sixty_points["10:30"]["low_count"] == 2
    assert sixty_points["10:30"]["high_count"] == 2
    assert len(sixty_min["points"]) == 4


def test_duplicate_extreme_price_uses_earliest_bar():
    bars = pl.DataFrame([
        _bar("2026-12-03", "09:32", low=9.0, high=10.0),
        _bar("2026-12-03", "09:31", low=9.0, high=11.0),
        _bar("2026-12-03", "09:33", low=10.0, high=11.0),
    ])

    result = build_price_distribution(bars, 1)
    points = _points_by_time(result)
    assert result["trading_days"] == 1
    assert points["09:32"]["low_count"] == 0
    assert points["09:31"]["low_count"] == 1
    assert points["09:31"]["high_count"] == 1
    assert points["09:33"]["high_count"] == 0


def test_empty_or_invalid_frame_returns_zero_points():
    result = build_price_distribution(pl.DataFrame(), 15)
    assert result["trading_days"] == 0
    assert result["dates"] == []
    assert len(result["points"]) == 16
    assert all(p["low_count"] == 0 and p["high_count"] == 0 for p in result["points"])
    assert all(p["low_ratio"] == 0 and p["high_ratio"] == 0 for p in result["points"])

    missing_columns = build_price_distribution(pl.DataFrame({"datetime": [datetime(2026, 12, 1, 9, 31)]}), 5)
    assert missing_columns["trading_days"] == 0


def test_invalid_granularity_rejected():
    with pytest.raises(ValueError):
        build_price_distribution(pl.DataFrame(), 2)


def test_compute_price_distribution_reads_repo_with_asset_type():
    repo = MagicMock()
    repo.resolve_asset_type.return_value = "etf"
    repo.get_minute_range.return_value = pl.DataFrame([
        _bar("2026-12-01", "09:31", low=9.0, high=10.0),
    ])

    result = compute_price_distribution(repo, "159558.SZ", date(2026, 12, 1), date(2026, 12, 5), 5)

    repo.get_minute_range.assert_called_once_with(
        ["159558.SZ"], date(2026, 12, 1), date(2026, 12, 5), asset_type="etf",
    )
    assert result["symbol"] == "159558.SZ"
    assert result["asset_type"] == "etf"
    assert result["start"] == "2026-12-01"
    assert result["end"] == "2026-12-05"
    assert result["granularity"] == 5
    assert result["trading_days"] == 1


def _request(repo) -> SimpleNamespace:
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))


def test_api_price_distribution_success():
    repo = MagicMock()
    repo.resolve_asset_type.return_value = "stock"
    repo.get_minute_range.return_value = pl.DataFrame([
        _bar("2026-12-01", "09:31", low=9.0, high=10.0),
        _bar("2026-12-01", "10:00", low=9.8, high=11.0),
    ])

    result = stock_analysis_api.get_price_distribution(
        _request(repo), symbol="000001.SZ",
        start=date(2026, 12, 1), end=date(2026, 12, 2), granularity=5,
    )

    assert result["symbol"] == "000001.SZ"
    assert result["trading_days"] == 1
    assert result["points"][0]["time"] == "09:35"
    assert result["points"][0]["low_count"] == 1


@pytest.mark.parametrize("granularity", [0, 2, 10, 120])
def test_api_rejects_unsupported_granularity(granularity):
    repo = MagicMock()
    with pytest.raises(HTTPException) as exc:
        stock_analysis_api.get_price_distribution(
            _request(repo), symbol="000001.SZ",
            start=date(2026, 12, 1), end=date(2026, 12, 2), granularity=granularity,
        )
    assert exc.value.status_code == 400
    repo.get_minute_range.assert_not_called()


def test_api_rejects_reversed_range_and_empty_symbol():
    repo = MagicMock()
    with pytest.raises(HTTPException) as exc:
        stock_analysis_api.get_price_distribution(
            _request(repo), symbol="000001.SZ",
            start=date(2026, 12, 3), end=date(2026, 12, 1), granularity=5,
        )
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        stock_analysis_api.get_price_distribution(
            _request(repo), symbol="",
            start=date(2026, 12, 1), end=date(2026, 12, 2), granularity=5,
        )
    assert exc.value.status_code == 400
    repo.get_minute_range.assert_not_called()
