"""看板指数卡的涨跌家数/成交额/成交额增减聚合 (market_overview_builder)。"""
from __future__ import annotations

import types
from datetime import date

import polars as pl

from app.services.market_overview_builder import (
    _index_market_stats,
    _prev_day_board_amounts,
)
from app.services.screener import ScreenerService


def _boards() -> list[dict]:
    return [
        {"board": "沪主板", "count": 3, "up": 2, "down": 1, "amount": 300.0},
        {"board": "科创板", "count": 2, "up": 1, "down": 1, "amount": 200.0},
        {"board": "深主板", "count": 4, "up": 1, "down": 3, "amount": 400.0},
        {"board": "创业板", "count": 2, "up": 2, "down": 0, "amount": 100.0},
        {"board": "北交所", "count": 1, "up": 1, "down": 0, "amount": 50.0},
    ]


def _indices() -> list[dict]:
    return [{"symbol": s} for s in ("000001.SH", "399001.SZ", "399006.SZ", "000680.SH", "999999.SH")]


def test_index_market_stats_aggregates_board_groups():
    indices = _indices()
    _index_market_stats(
        _boards(), indices, {"沪主板": 250.0, "科创板": 100.0}, has_rows=True,
    )
    by_symbol = {i["symbol"]: i for i in indices}

    # 上证指数 = 沪主板 + 科创板
    assert by_symbol["000001.SH"]["up_count"] == 3
    assert by_symbol["000001.SH"]["down_count"] == 2
    assert by_symbol["000001.SH"]["amount"] == 500.0
    assert by_symbol["000001.SH"]["amount_change"] == 500.0 - 350.0

    # 深证成指 = 深主板 + 创业板
    assert by_symbol["399001.SZ"]["up_count"] == 3
    assert by_symbol["399001.SZ"]["down_count"] == 3
    assert by_symbol["399001.SZ"]["amount"] == 500.0
    # 创业板前收缺失按 0 计 → 增减 = 500 - 0
    assert by_symbol["399001.SZ"]["amount_change"] == 500.0

    # 创业板指 / 科创综指 = 单板块
    assert by_symbol["399006.SZ"]["up_count"] == 2
    assert by_symbol["399006.SZ"]["amount"] == 100.0
    assert by_symbol["000680.SH"]["amount"] == 200.0

    # 未映射指数与北交所不计入任何指数
    assert "up_count" not in by_symbol["999999.SH"]


def test_index_market_stats_no_prev_partition_gives_none_change():
    indices = _indices()
    _index_market_stats(_boards(), indices, {}, has_rows=True)
    assert indices[0]["amount_change"] is None
    assert indices[0]["up_count"] == 3


def test_index_market_stats_skips_when_no_rows():
    indices = _indices()
    _index_market_stats(_boards(), indices, {"沪主板": 1.0}, has_rows=False)
    assert all("up_count" not in i for i in indices)


def _fake_svc(tmp_path) -> ScreenerService:
    repo = types.SimpleNamespace(store=types.SimpleNamespace(data_dir=tmp_path))
    return ScreenerService(repo)


def _write_enriched_partition(tmp_path, day: str, rows: list[tuple[str, float | None]]):
    enriched = tmp_path / "kline_daily_enriched" / f"date={day}"
    enriched.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {"symbol": [s for s, _ in rows], "amount": [a for _, a in rows]},
        schema={"symbol": pl.Utf8, "amount": pl.Float64},
    ).write_parquet(enriched / "part.parquet")


def test_prev_day_board_amounts_reads_prior_partition(tmp_path):
    _write_enriched_partition(tmp_path, "2026-12-24", [
        ("600000.SH", 100.0), ("688001.SH", 200.0),
        ("000001.SZ", 300.0), ("300001.SZ", 400.0),
        ("430001.BJ", 999.0), ("600002.SH", None),
    ])
    svc = _fake_svc(tmp_path)

    out = _prev_day_board_amounts(svc, date(2026, 12, 25))

    assert out["沪主板"] == 100.0
    assert out["科创板"] == 200.0
    assert out["深主板"] == 300.0
    assert out["创业板"] == 400.0
    assert out["北交所"] == 999.0


def test_prev_day_board_amounts_empty_without_prior_partition(tmp_path):
    svc = _fake_svc(tmp_path)
    assert _prev_day_board_amounts(svc, date(2026, 12, 25)) == {}


def test_prev_day_board_amounts_skips_partition_on_or_after_as_of(tmp_path):
    # as_of 当日及之后的分区不算「前一交易日」
    _write_enriched_partition(tmp_path, "2026-12-25", [("600000.SH", 100.0)])
    _write_enriched_partition(tmp_path, "2026-12-26", [("600000.SH", 200.0)])
    svc = _fake_svc(tmp_path)

    assert _prev_day_board_amounts(svc, date(2026, 12, 25)) == {}
