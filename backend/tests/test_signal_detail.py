"""build_signal_detail — 按 (信号列, symbol, 信号日) 重放信号条件取值。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

from app.backtest import signal_detail
from app.strategy import custom_signals


class _FakeRepo:
    """只实现 get_daily 的最小 repo 替身 (signal_detail 只用这一个方法)。"""

    def __init__(self, df: pl.DataFrame) -> None:
        self._df = df

    def get_daily(self, symbol, start, end, columns=None, *, refresh_latest=True):
        return self._df.filter(
            (pl.col("symbol") == symbol)
            & (pl.col("date") >= start)
            & (pl.col("date") <= end)
        )


def _frame(symbol: str = "000001", n_days: int = 30) -> pl.DataFrame:
    end = date(2026, 8, 31)
    rows = []
    for i in range(n_days):
        d = end - timedelta(days=n_days - 1 - i)
        close = 100.0 + i
        rows.append({
            "symbol": symbol,
            "date": d,
            "open": close - 0.5,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": 1000 + i,
            "ma5": close - 2.0,
        })
    return pl.DataFrame(rows)


def _save_signal(data_dir: Path, sig: dict) -> str:
    custom_signals.save_one(data_dir, sig)
    return custom_signals.resolve_column(sig)


def test_detail_const_and_field_conditions(tmp_path: Path) -> None:
    df = _frame()
    repo = _FakeRepo(df)
    day = date(2026, 8, 31)
    column = _save_signal(tmp_path, {
        "id": "t_replay", "name": "回放测试", "kind": "entry", "enabled": True,
        "timeframe": "daily",
        "conditions": [
            {"left": "close", "op": ">", "right": "90", "leftDays": 0, "rightDays": 0},
            {"left": "close", "op": ">", "right": "field:ma5", "leftDays": 1, "rightDays": 0},
        ],
    })

    out = signal_detail.build_signal_detail(repo, tmp_path, column=column, symbol="000001", day=day)

    assert out["found"] and out["supported"] is True
    assert out["signal_column"] == column
    assert out["passed"] is True
    conds = out["conditions"]
    assert len(conds) == 2
    # 常量右值: 信号日 close=129 > 90
    assert conds[0]["right_kind"] == "const"
    assert conds[0]["left_value"] == 129.0
    assert conds[0]["right_value"] == 90.0
    assert conds[0]["passed"] is True
    # 字段右值 + leftDays=1: 前一交易日 close=128 > 当日 ma5=127
    assert conds[1]["right_kind"] == "field"
    assert conds[1]["left_value"] == 128.0
    assert conds[1]["right_value"] == 127.0
    assert conds[1]["passed"] is True


def test_detail_failing_condition(tmp_path: Path) -> None:
    df = _frame()
    repo = _FakeRepo(df)
    day = date(2026, 8, 31)
    column = _save_signal(tmp_path, {
        "id": "t_fail", "name": "必败", "kind": "entry", "enabled": True,
        "timeframe": "daily",
        "conditions": [{"left": "close", "op": "<", "right": "90"}],
    })
    out = signal_detail.build_signal_detail(repo, tmp_path, column=column, symbol="000001", day=day)
    assert out["passed"] is False
    assert out["conditions"][0]["passed"] is False


def test_detail_unknown_signal(tmp_path: Path) -> None:
    repo = _FakeRepo(_frame())
    with pytest.raises(LookupError):
        signal_detail.build_signal_detail(
            repo, tmp_path, column="csg_not_exists", symbol="000001", day=date(2026, 8, 31)
        )


def test_detail_no_daily_data(tmp_path: Path) -> None:
    repo = _FakeRepo(_frame())
    column = _save_signal(tmp_path, {
        "id": "t_x", "name": "x", "kind": "entry", "enabled": True,
        "timeframe": "daily",
        "conditions": [{"left": "close", "op": ">", "right": "1"}],
    })
    with pytest.raises(LookupError):
        signal_detail.build_signal_detail(repo, tmp_path, column=column, symbol="999999", day=date(2026, 8, 31))
    # 窗口内无该交易日 (超出数据末尾)
    with pytest.raises(LookupError):
        signal_detail.build_signal_detail(repo, tmp_path, column=column, symbol="000001", day=date(2026, 9, 1))


def test_detail_intraday_unsupported(tmp_path: Path) -> None:
    repo = _FakeRepo(_frame())
    column = _save_signal(tmp_path, {
        "id": "t_intra", "name": "盘中", "kind": "entry", "enabled": True,
        "timeframe": "intraday",
        "conditions": [{"left": "close", "op": ">", "right": "1"}],
    })
    out = signal_detail.build_signal_detail(repo, tmp_path, column=column, symbol="000001", day=date(2026, 8, 31))
    assert out["supported"] is False
    assert out["conditions"] == []
