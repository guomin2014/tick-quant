"""回测交易信号条件明细 — 按 (信号列, symbol, 信号日) 重放条件取值。

回测交易记录只持久化触发的信号列名 (entry_signal_id / exit_signal_id),
不落盘条件取值。本模块在查询时按信号日从 enriched 日K重放条件,
返回每条条件的左右值与判定结果, 供前端交易明细展开展示。

口径说明:
  - 日期偏移 (leftDays/rightDays) 按交易日行位置 shift, 与
    custom_signals.build_expressions 的 .shift(days).over("symbol") 同语义。
  - 因子 id 类字段 (注册表因子) 未物化进日K缓存时取值为 null,
    前端展示「—」; 不做二次因子计算 (避免与回测口径漂移)。
"""
from __future__ import annotations

import logging
import math
from datetime import date, timedelta
from typing import Any

from tivelo_backtest.research.signals import resolve_column

from app.strategy import custom_signals

logger = logging.getLogger(__name__)

OP_LABELS = {
    ">": ">", ">=": "≥", "<": "<", "<=": "≤", "==": "=", "!=": "≠",
    "contains": "包含",
}

# 信号日往前回看的日历天数上限: 偏移上限 60 交易日 ≈ 90+ 日历日,
# 200 天留足节假日/停牌余量 (get_daily 内部另有 150 天指标预热)。
_LOOKBACK_CALENDAR_DAYS = 200


def find_signal_def(data_dir, column: str) -> dict | None:
    """按输出列名 (signal_*/csg_*) 反查信号定义; 已删除/改名返回 None。"""
    for sig in custom_signals.load_all(data_dir):
        try:
            if resolve_column(sig) == column:
                return sig
        except (ValueError, KeyError):
            continue
    return None


def _norm_value(v: Any) -> Any:
    """polars -> Python 值归一: NaN/非数值原样保留, 便于前端判空。"""
    if v is None:
        return None
    if isinstance(v, float) and math.isnan(v):
        return None
    return v


def _eval_condition(op: str, left: Any, right: Any) -> bool | None:
    """按信号运算符求值; 任一侧缺失返回 None (未知, 非判 False)。"""
    if left is None or right is None:
        return None
    if op == "contains":
        return str(right) in str(left)
    if op in ("==", "!=") and (isinstance(left, str) or isinstance(right, str)):
        eq = str(left) == str(right)
        return eq if op == "==" else not eq
    try:
        lv, rv = float(left), float(right)
    except (TypeError, ValueError):
        return None
    if op == ">":
        return lv > rv
    if op == ">=":
        return lv >= rv
    if op == "<":
        return lv < rv
    if op == "<=":
        return lv <= rv
    if op == "==":
        return lv == rv
    if op == "!=":
        return lv != rv
    return None


def _row_at(rows: list[dict], idx: int) -> dict | None:
    return rows[idx] if 0 <= idx < len(rows) else None


def _row_date(row: dict | None) -> str | None:
    if row is None:
        return None
    d = row.get("date")
    if d is None:
        return None
    return str(d)[:10]


def build_signal_detail(
    repo,
    data_dir,
    *,
    column: str,
    symbol: str,
    day: date,
) -> dict:
    """重放 (信号列, symbol, 信号日) 的条件取值。

    Raises:
        LookupError: 信号定义不存在 / 该股该日无日K数据。
    """
    sig = find_signal_def(data_dir, column)
    if sig is None:
        raise LookupError(f"信号定义不存在或已删除: {column}")

    timeframe = sig.get("timeframe", "daily")
    base = {
        "found": True,
        "signal_id": sig.get("id"),
        "signal_name": sig.get("name"),
        "signal_column": column,
        "timeframe": timeframe,
        "symbol": symbol,
        "date": day.isoformat(),
    }
    if timeframe != "daily":
        # 盘中信号的条件字段 (分时特征) 不在日K缓存内, 无法按日重放
        return {**base, "supported": False, "conditions": [], "passed": None}

    conds = sig.get("conditions") or []
    if not conds:
        return {**base, "supported": True, "conditions": [], "passed": None}

    start = day - timedelta(days=_LOOKBACK_CALENDAR_DAYS)
    df = repo.get_daily(symbol, start, day, refresh_latest=False)
    if df is None or df.is_empty() or "date" not in df.columns:
        raise LookupError(f"无日K数据: {symbol} @ {day.isoformat()}")

    rows = df.sort("date").to_dicts()
    target_idx = next(
        (i for i, r in enumerate(rows) if _row_date(r) == day.isoformat()),
        None,
    )
    if target_idx is None:
        raise LookupError(f"{symbol} 在 {day.isoformat()} 无交易数据")

    string_fields = custom_signals._string_ext_fields()
    items: list[dict] = []
    all_passed = True
    for c in conds:
        left = str(c.get("left", ""))
        op = str(c.get("op", ""))
        is_str = left in string_fields
        left_days = int(c.get("leftDays", 0) or 0)
        right_days = int(c.get("rightDays", 0) or 0)
        try:
            kind, parsed = custom_signals._parse_right(c.get("right"), string_mode=is_str)
        except ValueError:
            kind, parsed = "const_str", str(c.get("right", ""))

        lrow = _row_at(rows, target_idx - left_days)
        left_value = _norm_value(lrow.get(left)) if lrow else None

        if kind == "field":
            rrow = _row_at(rows, target_idx - right_days)
            right_value = _norm_value(rrow.get(parsed)) if rrow else None
            right_raw = parsed
            right_kind = "field"
        elif kind == "const":
            right_value = parsed
            right_raw = str(c.get("right", ""))
            right_kind = "const"
        else:
            right_value = parsed
            right_raw = str(c.get("right", ""))
            right_kind = "const_str"

        passed = _eval_condition(op, left_value, right_value)
        if passed is False:
            all_passed = False
        items.append({
            "left": left,
            "left_days": left_days,
            "left_value": left_value,
            "left_date": _row_date(lrow),
            "op": op,
            "op_label": OP_LABELS.get(op, op),
            "right": right_raw,
            "right_kind": right_kind,
            "right_days": right_days if right_kind == "field" else 0,
            "right_value": right_value,
            "right_date": _row_date(_row_at(rows, target_idx - right_days)) if right_kind == "field" else None,
            "passed": passed,
        })

    return {
        **base,
        "supported": True,
        "conditions": items,
        "passed": all_passed if items else None,
    }
