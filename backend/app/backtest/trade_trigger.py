"""交易触发条件重放 — 非信号入场策略的入场条件与取值。

信号类入场 (entry_signal_id → csg_/signal_ 列) 由 signal_detail 重放;
本模块覆盖 python_history_legacy 等 filter_history 策略: 按入场信号日
重建单标的特征面板 → 重跑 filter_history 验证候选命中 → 优先调用策略
模块的 explain_entry(panel, symbol, day, params) 钩子取条件取值,
无钩子时回退展示 RULES 文本与 REQUIRED_FEATURES 当日字段值。

explain_entry 契约 (策略模块可选实现):
    def explain_entry(panel: pl.DataFrame, symbol: str, day: date, params: dict) -> dict
    # panel: 该标的 date<=day 的完整特征面板 (含 instruments 列)
    # 返回 {"passed": bool, "conditions": [{key,label,expression,op,threshold,value,unit,passed}],
    #       "fields": {name: value}}
"""
from __future__ import annotations

import importlib.util
import logging
import sys
from datetime import date
from typing import Any

import polars as pl

logger = logging.getLogger(__name__)


def _load_strategy_module(path) -> Any | None:
    """按策略文件路径加载模块 (仅取 RULES/explain_entry 等静态量, 不 exec 副作用函数)。

    与引擎 _load_file 同口径先过 _validate_file 安全校验, 再 exec_module。
    """
    if path is None:
        return None
    try:
        from app.strategy.engine import StrategyEngine

        StrategyEngine._validate_file(path)
        spec = importlib.util.spec_from_file_location(f"_explain_{path.stem}", path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod
    except Exception:  # noqa: BLE001 — 解释失败不阻断, 回退字段值展示
        logger.debug("load strategy module for explain failed: %s", path, exc_info=True)
        return None


def _row_at(rows: list[dict], day: date) -> dict | None:
    target = day.isoformat()
    for r in rows:
        if str(r.get("date"))[:10] == target:
            return r
    return None


def _norm(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, float):
        import math
        return None if math.isnan(v) else v
    return v


def build_entry_detail(
    engine,
    strategy_engine,
    *,
    strategy_id: str,
    symbol: str,
    day: date,
    params: dict | None = None,
    overrides: dict | None = None,
    asset_type: str = "stock",
) -> dict:
    """重放 filter_history 策略在 (symbol, day) 的入场条件。

    Raises:
        LookupError: 策略不存在 / 无日K数据 / 当日无交易数据。
        ValueError: 策略不支持该解释路径 (信号/矩阵/分钟后端)。
    """
    from app.backtest.engine import history_load_start
    from app.backtest.strategy import (
        StrategyBacktestService,
        StrategyDependencyResolver,
        _basic_filter_for_asset,
    )
    from app.strategy.engine import StrategyEngine

    try:
        strategy = strategy_engine.get(strategy_id)
    except ValueError as e:
        raise LookupError(str(e)) from e

    base = {
        "strategy_id": strategy_id,
        "strategy_name": strategy.meta.get("name") or strategy_id,
        "execution_backend": strategy.execution_backend,
        "symbol": symbol,
        "date": day.isoformat(),
    }
    if strategy.filter_history_fn is None:
        raise ValueError("该策略不是 filter_history 入场, 请使用信号明细或其他解释路径")

    overrides = overrides or {}
    resolved_params = StrategyEngine.resolve_params(strategy, params=params, overrides=overrides)
    resolved_params = StrategyBacktestService._normalize_params(resolved_params, strategy)

    basic_filter = _basic_filter_for_asset(
        StrategyBacktestService._effective_basic_filter(strategy, overrides), asset_type
    )
    entry_signals = StrategyBacktestService._effective_signals(
        overrides, "entry_signals", strategy.entry_signals
    )
    exit_signals = StrategyBacktestService._effective_signals(
        overrides, "exit_signals", strategy.exit_signals
    )

    plan = StrategyDependencyResolver().resolve(
        strategy,
        params=resolved_params,
        basic_filter=basic_filter,
        entry_signals=entry_signals,
        exit_signals=exit_signals,
        overrides=overrides,
        asset_type=asset_type,
    )

    load_start = history_load_start(engine, day, asset_type, plan.warmup_bars)
    panel = engine.load_panel_for_backtest(
        [symbol], load_start, day, plan, asset_type=asset_type
    )
    if panel.is_empty() or "date" not in panel.columns:
        raise LookupError(f"无日K数据: {symbol} @ {day.isoformat()}")
    panel = panel.filter(
        (pl.col("symbol") == symbol) & (pl.col("date") <= day)
    ).sort("date")
    if panel.is_empty():
        raise LookupError(f"{symbol} 在 {day.isoformat()} 无交易数据")

    # 重跑候选过滤: (symbol, day) 命中即入场条件满足 (与回测同一函数同一参数)
    try:
        candidates = strategy.filter_history_fn(panel, resolved_params)
    except Exception as e:
        raise ValueError(f"策略 filter_history 重放失败: {e}") from e
    hit = False
    if not candidates.is_empty() and {"symbol", "date"} <= set(candidates.columns):
        hit = not candidates.filter(
            (pl.col("symbol") == symbol) & (pl.col("date") == day)
        ).is_empty()

    mod = _load_strategy_module(strategy.file_path)
    explain = getattr(mod, "explain_entry", None) if mod is not None else None
    detail: dict[str, Any] = {"passed": hit, "conditions": [], "fields": {}}
    if callable(explain):
        try:
            detail = explain(panel, symbol, day, resolved_params) or detail
        except Exception:  # noqa: BLE001 — 钩子异常回退字段值, 不阻断
            logger.debug("explain_entry failed for %s", strategy_id, exc_info=True)

    conditions = [
        {k: _norm(v) for k, v in c.items() if k in (
            "key", "label", "expression", "op", "op_label", "threshold",
            "value", "unit", "passed", "detail",
        )}
        for c in (detail.get("conditions") or [])
        if isinstance(c, dict)
    ]

    # 回退: 无钩子条件时展示 RULES + REQUIRED_FEATURES 当日字段值
    fields = detail.get("fields")
    if not isinstance(fields, dict) or not fields:
        row = _row_at(panel.to_dicts(), day)
        wanted = set(strategy.required_features) | {"volume", "close", "turnover_rate"}
        fields = {
            name: _norm(row.get(name))
            for name in sorted(wanted)
            if row is not None and name in panel.columns and row.get(name) is not None
        }

    return {
        **base,
        "supported": True,
        "passed": bool(detail.get("passed", hit)),
        "candidate_hit": hit,
        "rules": getattr(mod, "RULES", None) if mod is not None else None,
        "conditions": conditions,
        "fields": fields,
        "params": resolved_params,
        "basic_filter": basic_filter,
    }
