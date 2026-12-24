"""build_entry_detail — filter_history 策略入场条件重放 (交易回放触发面板后端)。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

from app.backtest.trade_trigger import build_entry_detail
from app.strategy.engine import StrategyDef


@pytest.fixture(autouse=True)
def _seed_signals(monkeypatch):
    """filter_history 兜底会解析全量信号依赖; 按 tests/signal_seeds 约定自带种子定义,
    不依赖运行目录的 user_data, 也不受其他用例缓存状态影响。"""
    from tests.signal_seeds import install_pipeline_caches

    install_pipeline_caches(monkeypatch)


def _frame(n_days: int = 120, hot_day_idx: int | None = None) -> pl.DataFrame:
    """单标的日线: 默认量 100, hot_day_idx 当日量 500。"""
    end = date(2026, 8, 31)
    rows = []
    for i in range(n_days):
        d = end - timedelta(days=n_days - 1 - i)
        rows.append({
            "symbol": "000001.SZ",
            "date": d,
            "open": 10.0, "high": 11.0, "low": 9.0,
            "close": 10.0 + i * 0.01,
            "volume": 500.0 if i == hot_day_idx else 100.0,
            "amount": 1e6,
            "turnover_rate": 1.5,
        })
    return pl.DataFrame(rows)


def _strategy(filter_fn=None, file_path=None) -> StrategyDef:
    return StrategyDef(
        meta={
            "id": "t_filter", "name": "测试过滤策略",
            "params": [{"id": "vol_min", "label": "量门槛", "type": "float", "default": 300.0}],
            "scoring": {},
        },
        basic_filter={},
        entry_signals=[],
        exit_signals=[],
        stop_loss=None,
        trailing_stop=None,
        trailing_take_profit_activate=None,
        trailing_take_profit_drawdown=None,
        max_hold_days=None,
        filter_fn=None,
        filter_history_fn=filter_fn,
        lookback_days=30,
        source="ai",
        required_features=frozenset({"volume", "close"}),
        file_path=file_path,
        execution_backend="python_history_legacy",
    )


class _FakeEngine:
    """只实现 load_panel_for_backtest 的最小引擎替身。"""

    repo = None

    def __init__(self, df: pl.DataFrame) -> None:
        self._df = df

    def load_panel_for_backtest(self, symbols, start, end, plan, asset_type="stock", **kw):
        return self._df.filter(
            pl.col("symbol").is_in(list(symbols))
            & (pl.col("date") >= start)
            & (pl.col("date") <= end)
        )


class _FakeStrategyEngine:
    def __init__(self, strategy: StrategyDef) -> None:
        self._s = strategy

    def get(self, strategy_id: str) -> StrategyDef:
        if strategy_id != self._s.meta["id"]:
            raise ValueError(f"unknown strategy: {strategy_id}")
        return self._s


def _vol_filter(df: pl.DataFrame, params: dict) -> pl.DataFrame:
    return df.filter(pl.col("volume") >= float(params.get("vol_min", 300.0)))


def test_entry_detail_candidate_hit(tmp_path: Path) -> None:
    hot_idx = 100
    df = _frame(hot_day_idx=hot_idx)
    hot_day = date(2026, 8, 31) - timedelta(days=119 - hot_idx)
    strategy = _strategy(filter_fn=_vol_filter)
    engine = _FakeEngine(df)

    out = build_entry_detail(
        engine, _FakeStrategyEngine(strategy),
        strategy_id="t_filter", symbol="000001.SZ", day=hot_day,
    )
    assert out["supported"] is True
    assert out["candidate_hit"] is True
    assert out["passed"] is True
    # 无 explain_entry 钩子: 回退字段值
    assert out["fields"]["volume"] == 500.0
    assert out["fields"]["close"] is not None


def test_entry_detail_non_candidate_day(tmp_path: Path) -> None:
    df = _frame(hot_day_idx=100)
    day = date(2026, 8, 31)  # 末日量 100 < 300
    strategy = _strategy(filter_fn=_vol_filter)
    out = build_entry_detail(
        _FakeEngine(df), _FakeStrategyEngine(strategy),
        strategy_id="t_filter", symbol="000001.SZ", day=day,
    )
    assert out["candidate_hit"] is False
    assert out["passed"] is False


def test_entry_detail_explain_hook(tmp_path: Path) -> None:
    strat_file = tmp_path / "t_explain.py"
    strat_file.write_text(
        "def explain_entry(panel, symbol, day, params):\n"
        "    return {\n"
        "        'passed': True,\n"
        "        'conditions': [\n"
        "            {'key': 'vol', 'label': '量 ≥ 300', 'expression': 'volume', 'op': '>=',\n"
        "             'threshold': 300, 'value': 500, 'passed': True},\n"
        "        ],\n"
        "    }\n",
        encoding="utf-8",
    )
    strategy = _strategy(filter_fn=_vol_filter, file_path=strat_file)
    df = _frame(hot_day_idx=100)
    hot_day = date(2026, 8, 31) - timedelta(days=19)
    out = build_entry_detail(
        _FakeEngine(df), _FakeStrategyEngine(strategy),
        strategy_id="t_filter", symbol="000001.SZ", day=hot_day,
    )
    assert out["conditions"][0]["label"] == "量 ≥ 300"
    assert out["conditions"][0]["value"] == 500


def test_entry_detail_unsupported_strategy(tmp_path: Path) -> None:
    strategy = _strategy(filter_fn=None)
    strategy.filter_history_fn = None
    with pytest.raises(ValueError):
        build_entry_detail(
            _FakeEngine(_frame()), _FakeStrategyEngine(strategy),
            strategy_id="t_filter", symbol="000001.SZ", day=date(2026, 8, 31),
        )


def test_entry_detail_unknown_strategy(tmp_path: Path) -> None:
    strategy = _strategy(filter_fn=_vol_filter)
    with pytest.raises(LookupError):
        build_entry_detail(
            _FakeEngine(_frame()), _FakeStrategyEngine(strategy),
            strategy_id="nope", symbol="000001.SZ", day=date(2026, 8, 31),
        )


def test_entry_detail_no_data(tmp_path: Path) -> None:
    strategy = _strategy(filter_fn=_vol_filter)
    out_engine = _FakeEngine(pl.DataFrame({"symbol": [], "date": []}))
    with pytest.raises(LookupError):
        build_entry_detail(
            out_engine, _FakeStrategyEngine(strategy),
            strategy_id="t_filter", symbol="000001.SZ", day=date(2026, 8, 31),
        )
