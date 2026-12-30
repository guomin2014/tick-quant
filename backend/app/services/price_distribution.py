"""个股分时高低点出现时刻分布统计。

按交易日找出当日最低价、最高价首次出现的分钟，再按时间粒度分桶，
返回各时段出现次数与占比（ratio 为 0~1 小数口径）。
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime

import polars as pl

DISTRIBUTION_GRANULARITIES = (1, 5, 15, 30, 60)
_MORNING_START = 9 * 60 + 30   # 09:30
_MORNING_END = 11 * 60 + 30    # 11:30
_AFTERNOON_START = 13 * 60     # 13:00
_AFTERNOON_END = 15 * 60       # 15:00


def _fmt_clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _slot_labels(granularity: int) -> list[str]:
    if granularity not in DISTRIBUTION_GRANULARITIES:
        raise ValueError(f"不支持的粒度: {granularity}")
    if granularity == 1:
        # 09:30 集合竞价根单独保留；下午从 13:01 开始（标准 240 根分钟K）
        morning = [_fmt_clock(_MORNING_START + i) for i in range(0, 121)]
        afternoon = [_fmt_clock(_AFTERNOON_START + i) for i in range(1, 121)]
        return morning + afternoon
    step_count = 120 // granularity
    morning = [_fmt_clock(_MORNING_START + k * granularity) for k in range(1, step_count + 1)]
    afternoon = [_fmt_clock(_AFTERNOON_START + k * granularity) for k in range(1, step_count + 1)]
    return morning + afternoon


def _bucket_label(moment: datetime, granularity: int) -> str | None:
    minute_of_day = moment.hour * 60 + moment.minute
    if _MORNING_START <= minute_of_day <= _MORNING_END:
        base, offset = _MORNING_START, minute_of_day - _MORNING_START
    elif _AFTERNOON_START <= minute_of_day <= _AFTERNOON_END:
        base, offset = _AFTERNOON_START, minute_of_day - _AFTERNOON_START
    else:
        return None

    if granularity == 1:
        # 09:30 保留原时刻；下午 13:00 归入 13:01（标准分钟K无 13:00 独立根）
        step = offset if base == _MORNING_START else max(1, offset)
    else:
        # 9:30 与 9:31 在 5 分钟粒度下同属 9:35 桶；与标准分钟K收盘标签一致
        step = max(1, (offset + granularity - 1) // granularity)
    return _fmt_clock(base + step * granularity)


def _daily_extreme_times(bars: pl.DataFrame) -> pl.DataFrame:
    """每个交易日取最低价/最高价首次出现的时间。"""
    valid = bars.filter(
        pl.col("datetime").is_not_null()
        & pl.col("low").is_not_null()
        & pl.col("high").is_not_null()
    )
    if valid.is_empty():
        return pl.DataFrame()
    valid = valid.with_columns(pl.col("datetime").dt.date().alias("trade_date"))

    lows = (
        valid.sort(["trade_date", "low", "datetime"])
        .unique(subset=["trade_date"], keep="first")
        .select("trade_date", pl.col("datetime").alias("low_at"))
    )
    highs = (
        valid.sort(["trade_date", "high", "datetime"], descending=[False, True, False])
        .unique(subset=["trade_date"], keep="first")
        .select("trade_date", pl.col("datetime").alias("high_at"))
    )
    return lows.join(highs, on="trade_date", how="inner").sort("trade_date")


def build_price_distribution(bars: pl.DataFrame, granularity: int) -> dict:
    """由单只标的的分钟K计算各时间桶的低/高价出现次数与占比。"""
    slots = _slot_labels(granularity)
    required = {"datetime", "low", "high"}
    if bars.is_empty() or not required.issubset(bars.columns):
        daily = pl.DataFrame()
    else:
        daily = _daily_extreme_times(bars.select("datetime", "low", "high"))

    low_counts: Counter[str] = Counter()
    high_counts: Counter[str] = Counter()
    if not daily.is_empty():
        for low_at, high_at in daily.select("low_at", "high_at").iter_rows():
            low_label = _bucket_label(low_at, granularity)
            high_label = _bucket_label(high_at, granularity)
            if low_label is not None:
                low_counts[low_label] += 1
            if high_label is not None:
                high_counts[high_label] += 1

    trading_days = 0 if daily.is_empty() else daily.height
    points = []
    for slot in slots:
        low_count = low_counts.get(slot, 0)
        high_count = high_counts.get(slot, 0)
        points.append({
            "time": slot,
            "low_count": low_count,
            "low_ratio": round(low_count / trading_days, 6) if trading_days else 0.0,
            "high_count": high_count,
            "high_ratio": round(high_count / trading_days, 6) if trading_days else 0.0,
        })

    dates = [] if daily.is_empty() else [str(d) for d in daily["trade_date"].to_list()]
    return {
        "granularity": granularity,
        "trading_days": trading_days,
        "dates": dates,
        "points": points,
    }


def compute_price_distribution(
    repo,
    symbol: str,
    start: date,
    end: date,
    granularity: int,
) -> dict:
    """读取标的分钟K并计算分布；数据源经仓库统一读取与复权投影。"""
    asset_type = repo.resolve_asset_type(symbol)
    minute = repo.get_minute_range([symbol], start, end, asset_type=asset_type)
    result = build_price_distribution(minute, granularity)
    return {
        "symbol": symbol,
        "asset_type": asset_type,
        "start": start.isoformat(),
        "end": end.isoformat(),
        **result,
    }
