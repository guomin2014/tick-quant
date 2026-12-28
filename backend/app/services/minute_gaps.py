"""分钟数据缺口体检: 扫描本地 kline_minute 分区, 找出不完整的 (symbol, 交易日)。

背景 (2026-10 用户反馈): 自选/策略列表的分时列「今天能看、昨天不能看、前天又能看」。
根因是本地分钟分区存在残缺 (全量分钟服务中断导致某段分钟未落盘), 而
/api/kline/minute 把「不完整」等同于「无数据」直接丢弃 → 白屏。
本模块只负责**发现**缺口, 不做补齐 (补齐受上游历史窗口限制, 见 api/kline.py)。

判定口径:
- 完整交易日应为 240 根 (09:30~11:30 + 13:00~15:00, 含 09:30 与 15:00)。
- 历史体检按上下午各 120 个连续交易分钟核实，兼容开盘与收盘标记法。
- 当日 (北京今天) 按已开盘分钟数折算 expected, 避免把盘中正常进度误报为缺口。
- 整日成交量/额均为零且本地日线没有成交的记录单独计数, 不把停牌残留当作缺口。
  日线缺失、读失败或成交字段未知时保留原判定, 避免掩盖真实缺失。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date as _date
from datetime import datetime
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)

# 完整交易日标准根数 (与 api/kline.py get_minute 的 expected 基准一致)
FULL_DAY_BARS = 240
# 单次扫描最多返回的缺口行数 (避免全市场缺口清单撑爆响应)
MAX_GAP_ROWS = 2000


@dataclass(frozen=True)
class MinuteGap:
    """一条缺口: 某 symbol 在某交易日只有 actual_bars 根 (期望 expected_bars)。"""

    symbol: str
    trade_date: str
    actual_bars: int
    expected_bars: int
    covered_bars: int
    first_time: str | None
    last_time: str | None

    @property
    def missing_bars(self) -> int:
        return max(0, self.expected_bars - self.covered_bars)

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "date": self.trade_date,
            "actual_bars": self.actual_bars,
            "covered_bars": self.covered_bars,
            "expected_bars": self.expected_bars,
            "missing_bars": self.missing_bars,
            "first_time": self.first_time,
            "last_time": self.last_time,
        }


def expected_bars_for(trade_date: _date, today: _date, now_hm: tuple[int, int]) -> int:
    """某交易日应有的分钟根数。历史日恒为 240; 当日按已交易分钟折算。"""
    if trade_date != today:
        return FULL_DAY_BARS
    h, m = now_hm
    if h < 9 or (h == 9 and m < 30):
        return 0      # 尚未开盘: 不参与判定
    if h < 11 or (h == 11 and m <= 30):
        return (h - 9) * 60 + m - 30
    if h < 13:
        return 120    # 午休
    if h < 15:
        return 120 + (h - 13) * 60 + m
    return FULL_DAY_BARS


def _daily_active_symbols(daily_dir: Path, date_str: str) -> set[str] | None:
    """用同一资产的当日日线核对成交; None 表示无法核对, 不能排除零成交分钟记录。"""
    part = daily_dir / f"date={date_str}" / "part.parquet"
    if not part.exists():
        return None
    try:
        if not {"symbol", "volume", "amount"}.issubset(pl.scan_parquet(part, glob=False).collect_schema()):
            return None
        daily = pl.read_parquet(part, glob=False, columns=["symbol", "volume", "amount"])
        if daily.is_empty():
            return None
        daily = daily.with_columns(pl.col(c).cast(pl.Float64, strict=False) for c in ("volume", "amount"))
        # 非零或未知字段都不能作为「无成交」依据。零成交分钟在正常交易日也会出现,
        # 因而只在标的整日零成交、且日线没有相反证据时排除该标的日。
        return set(daily.filter(
            (pl.col("volume") != 0).fill_null(True) | (pl.col("amount") != 0).fill_null(True)
        )["symbol"].to_list())
    except Exception as e:  # noqa: BLE001
        logger.warning("分钟体检日线核对失败 %s: %s", part, e)
        return None


def _read_minute_activity(part: Path, symbols: list[str] | None) -> pl.DataFrame:
    frame = pl.scan_parquet(part, glob=False, hive_partitioning=False)
    columns = frame.collect_schema().names()
    if symbols is not None:
        frame = frame.filter(pl.col("symbol").is_in(symbols))
    return frame.select("symbol", "datetime", *[c for c in ("volume", "amount") if c in columns]).collect()


def daily_dir_for(minute_dir: Path) -> Path:
    daily_name = {
        "kline_etf_minute": "kline_etf_daily",
        "kline_index_minute": "kline_index_daily",
    }.get(minute_dir.name, "kline_daily")
    return minute_dir.parent / daily_name


def daily_symbols(daily_dir: Path, date_str: str) -> set[str] | None:
    """当日日线分区出现过的全部标的 (不限成交), None = 分区缺失或不可读。"""
    part = daily_dir / f"date={date_str}" / "part.parquet"
    if not part.exists():
        return None
    try:
        return set(
            pl.read_parquet(part, glob=False, columns=["symbol"])["symbol"]
            .drop_nulls().to_list()
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("分钟体检日线标的读取失败 %s: %s", part, e)
        return None


def _session_bars(expected: int) -> pl.Expr:
    """兼容开盘/收盘标记法。早午各自核对，两端都出现不能抵消中间缺口。"""
    stamp = pl.col("datetime")
    minute = stamp.dt.hour().cast(pl.Int32) * 60 + stamp.dt.minute()

    def count(start: int, length: int) -> pl.Expr:
        if length <= 0:
            return pl.lit(0, dtype=pl.UInt32)
        return pl.max_horizontal(
            minute.filter(minute.is_between(start + shift, start + shift + length - 1)).n_unique()
            for shift in (0, 1)
        )

    return count(570, min(expected, 120)) + count(780, expected - 120)


def minute_groups(df: pl.DataFrame, day: _date, expected: int) -> pl.DataFrame:
    stamp = pl.col("datetime")
    zero = pl.lit(False)
    if {"volume", "amount"}.issubset(df.columns):
        zero = pl.all_horizontal(
            (pl.col(c).cast(pl.Float64, strict=False) == 0).fill_null(False)
            for c in ("volume", "amount")
        ).all()
    return df.filter(
        pl.col("symbol").is_not_null(), stamp.dt.date() == day, stamp == stamp.dt.truncate("1m"),
    ).group_by("symbol").agg(
        stamp.n_unique().alias("n"), stamp.min().alias("first"), stamp.max().alias("last"),
        _session_bars(expected).alias("covered"), zero.alias("zero_activity"),
    )


def _incomplete(groups: pl.DataFrame, active: set[str] | None, expected: int) -> tuple[pl.DataFrame, int]:
    count = groups.height
    if active is not None:
        groups = groups.filter(~pl.col("zero_activity") | pl.col("symbol").is_in(list(active)))
    return groups.filter(pl.col("covered") < expected), count - groups.height


def partial_session_coverage(df: pl.DataFrame, daily_dir: Path, day: _date) -> int | None:
    """单标的历史分钟。完整日或无成交残留不提示缺口，缺失时返回实际覆盖分钟数。"""
    if "symbol" not in df.columns:
        df = df.with_columns(pl.lit("").alias("symbol"))
    groups = minute_groups(df, day, FULL_DAY_BARS)
    if groups.is_empty():
        return 0
    active = _daily_active_symbols(daily_dir, day.isoformat()) if groups["zero_activity"].any() else None
    bad, _ = _incomplete(groups, active, FULL_DAY_BARS)
    return None if bad.is_empty() else int(bad["covered"][0])


def count_remaining_gaps(minute_dir: Path, trade_date: _date, symbols: list[str], now: datetime) -> int:
    """复查刚补拉的分区。源返回空或分区里缺少指定标的时仍算未补齐。"""
    part = minute_dir / f"date={trade_date}" / "part.parquet"
    if not part.exists():
        return len(symbols)
    from app.services import minute_coverage

    stamp = minute_coverage.signature(part)
    df = _read_minute_activity(part, None)
    expected = expected_bars_for(trade_date, now.date(), (now.hour, now.minute))
    groups = minute_groups(df, trade_date, expected)
    active = _daily_active_symbols(daily_dir_for(minute_dir), trade_date.isoformat())
    minute_coverage.inspect_day(part, stamp, df, checked=(groups, active) if expected == FULL_DAY_BARS else None)
    groups = groups.filter(pl.col("symbol").is_in(symbols))
    bad, _ = _incomplete(groups, active, expected)
    return len(symbols) - groups.height + bad.height


def scan_minute_coverage_deep(
    minute_dir: Path,
    *,
    today: _date,
    now_hm: tuple[int, int],
    limit: int = MAX_GAP_ROWS,
    tracked: set[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict:
    """深度体检: 覆盖日线分区全区间, 逐日核对分钟覆盖。

    与 scan_minute_gaps 的差异: 后者只检查分区内已出现标的的完整性;
    本函数以日线活跃标的 (volume/amount 非零) 为期望集合, 分区整体缺失
    或大面积标的缺席的交易日同样记为异常。扫描范围取日线分区首日到
    最新日线分区日 —— 分钟同步窗口之前的日期同样是「分钟缺失」, 如实
    计入 missing, 不能因分钟分区起步晚而漏掉。

    每日条目: {date, status, daily_active, minute_symbols, absent,
               incomplete_symbols, missing_bars}
    status: missing=无分钟分区或零覆盖; incomplete=有缺席标的或不完整标的;
            ok=日线活跃标的全部覆盖完整。
    gaps 仍只列「有数据但不完整」的标的行 (截断语义同 scan_minute_gaps);
    缺席规模只进 days 汇总, 不逐符号铺行。
    tracked 非空时期望集合收窄到该集合 (ETF/指数分钟K仅同步自选范围);
    date_from/date_to (YYYY-MM-DD) 把扫描范围收窄到日线分区的子区间。
    """
    daily_dir = daily_dir_for(minute_dir)
    minute_parts = {
        p.parent.name.removeprefix("date="): p
        for p in minute_dir.glob("date=*/part.parquet")
    }
    empty = {
        "status": "ok", "mode": "deep", "scanned_dates": 0, "scanned_symbols": 0,
        "inactive_symbol_days": 0, "range": None, "days": [], "gaps": [],
        "summary_by_date": [], "truncated": False, "limit": limit,
    }
    daily_parts = {
        ref.parent.name.removeprefix("date="): ref
        for ref in daily_dir.glob("date=*/part.parquet")
        if (not date_from or ref.parent.name.removeprefix("date=") >= date_from)
        and (not date_to or ref.parent.name.removeprefix("date=") <= date_to)
    }
    if not daily_parts:
        return empty
    start = min(daily_parts)

    from app.services import minute_coverage

    gaps: list[MinuteGap] = []
    days: list[dict] = []
    scanned_symbols: set[str] = set()
    inactive_symbol_days = 0
    truncated = False

    for date_str in sorted(daily_parts):
        try:
            trade_date = _date.fromisoformat(date_str)
        except ValueError:
            continue
        expected = expected_bars_for(trade_date, today, now_hm)
        if expected <= 0:
            continue   # 未开盘的当日不判定
        raw_active = _daily_active_symbols(daily_dir, date_str)
        active = raw_active
        if tracked is not None and active is not None:
            active = active & tracked
        # daily_active/absent/不完整同口径: 均按 tracked 收窄后的期望集
        # (ETF/指数分钟K仅同步自选范围; 指数维表全量 599 只远大于同步范围)
        daily_active = len(active) if active is not None else None
        # 期望集为空 (如指数自选为空) 时该日没有可核对标的, 不算异常
        expect_empty = active is not None and not active
        part = minute_parts.get(date_str)
        entry = {
            "date": date_str,
            "status": "ok" if expect_empty else "missing",
            "daily_active": daily_active,
            "minute_symbols": 0,
            # 分区缺失日 absent 也要按 tracked 收窄后的期望集计, 与有分区日的 absent_set 口径一致
            "absent": len(active) if active is not None else None,
            "incomplete_symbols": 0,
            "missing_bars": 0,
        }
        if part is not None:
            try:
                stamp = minute_coverage.signature(part)
                df = _read_minute_activity(part, None) if stamp[0] else pl.DataFrame(
                    schema={"symbol": pl.String, "datetime": pl.Datetime},
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("分钟分区读取失败 %s: %s", part, e)
                days.append(entry)
                continue
            groups = minute_groups(df, trade_date, expected)
            present = set(groups["symbol"])
            scanned_symbols.update(present)
            absent_set = (active - present) if active is not None else set()
            scanned_symbols.update(absent_set)
            bad, inactive = _incomplete(groups, active, expected)
            if expect_empty:
                bad, inactive = bad.head(0), 0
            inactive_symbol_days += inactive
            entry.update({
                "minute_symbols": len(present),
                "absent": len(absent_set) if active is not None else None,
                "incomplete_symbols": bad.height,
                "missing_bars": int(((expected - bad["covered"]).clip(lower_bound=0)).sum()) if bad.height else 0,
            })
            if bad.height and not truncated:
                for row in bad.sort(["covered", "symbol"]).iter_rows(named=True):
                    gaps.append(MinuteGap(
                        symbol=row["symbol"],
                        trade_date=date_str,
                        actual_bars=int(row["n"]),
                        covered_bars=int(row["covered"]),
                        expected_bars=expected,
                        first_time=row["first"].strftime("%H:%M") if row["first"] else None,
                        last_time=row["last"].strftime("%H:%M") if row["last"] else None,
                    ))
                    if len(gaps) >= limit:
                        truncated = True
                        break
            if present:
                entry["status"] = "incomplete" if (entry["absent"] or bad.height) else "ok"
        elif active is not None:
            # 分区缺失日全部期望标的均缺席, 与有分区日的 absent_set 同口径计入
            scanned_symbols.update(active)
        days.append(entry)

    by_date: dict[str, dict] = {}
    for gap in gaps:
        cell = by_date.setdefault(gap.trade_date, {
            "date": gap.trade_date, "gap_symbols": 0, "missing_bars": 0, "expected_bars": gap.expected_bars,
        })
        cell["gap_symbols"] += 1
        cell["missing_bars"] += gap.missing_bars

    return {
        "status": "ok",
        "mode": "deep",
        "range": {"from": start, "to": days[-1]["date"] if days else start},
        "scanned_dates": len(days),
        "scanned_symbols": len(scanned_symbols),
        "inactive_symbol_days": inactive_symbol_days,
        "days": days,
        "gaps": [g.to_dict() for g in gaps],
        "summary_by_date": sorted(by_date.values(), key=lambda c: c["date"]),
        "truncated": truncated,
        "limit": limit,
    }


def scan_minute_gap_day(
    minute_dir: Path,
    date_str: str,
    *,
    today: _date,
    now_hm: tuple[int, int],
    limit: int = MAX_GAP_ROWS,
    tracked: set[str] | None = None,
) -> dict | None:
    """单日深度口径明细: 缺席标的列表 + 不完整标的行 (供前端「查看详情」)。

    与 scan_minute_coverage_deep 同一判定口径, 但返回符号级明细而非计数。
    absent/incomplete 均按 limit 截断并附总数; 分区缺失时 absent = 全部日线活跃标的。
    tracked 非空时期望集合收窄到该集合 (ETF/指数分钟K仅同步自选范围)。
    """
    try:
        trade_date = _date.fromisoformat(date_str)
    except (TypeError, ValueError):
        return None
    if trade_date.isoformat() != date_str:
        return None
    daily_dir = daily_dir_for(minute_dir)
    expected = expected_bars_for(trade_date, today, now_hm)
    raw_active = _daily_active_symbols(daily_dir, date_str)
    active = raw_active
    if tracked is not None and active is not None:
        active = active & tracked
    # 与深度扫描同口径: 期望集按 tracked 收窄; 为空时该日无可核对标的
    expect_empty = active is not None and not active
    part = minute_dir / f"date={date_str}" / "part.parquet"

    present: set[str] = set()
    absent_set: set[str] = set()
    incomplete_rows: list[dict] = []
    if expected > 0:
        if active is not None:
            absent_set = set(active)
        if part is not None:
            try:
                df = _read_minute_activity(part, None)
            except Exception as e:  # noqa: BLE001
                logger.warning("分钟缺口明细读取失败 %s: %s", part, e)
                df = None
            if df is not None:
                groups = minute_groups(df, trade_date, expected)
                present = set(groups["symbol"])
                absent_set -= present
                bad, _ = _incomplete(groups, active, expected)
                if expect_empty:
                    bad = bad.head(0)
                for row in bad.sort(["covered", "symbol"]).iter_rows(named=True):
                    incomplete_rows.append({
                        "symbol": row["symbol"],
                        "actual_bars": int(row["n"]),
                        "covered_bars": int(row["covered"]),
                        "expected_bars": expected,
                        "missing_bars": max(0, expected - int(row["covered"])),
                        "first_time": row["first"].strftime("%H:%M") if row["first"] else None,
                        "last_time": row["last"].strftime("%H:%M") if row["last"] else None,
                    })

    status = "ok"
    if expected > 0 and not expect_empty:
        if not part or not present:
            status = "missing"
        elif absent_set or incomplete_rows:
            status = "incomplete"

    absent_sorted = sorted(absent_set)
    return {
        "date": date_str,
        "status": status,
        "daily_active": len(active) if active is not None else None,
        "minute_symbols": len(present),
        "expected_bars": expected,
        "absent_total": len(absent_set) if active is not None else None,
        "absent": absent_sorted[:limit],
        "absent_truncated": len(absent_set) > limit,
        "incomplete_total": len(incomplete_rows),
        "incomplete": incomplete_rows[:limit],
        "incomplete_truncated": len(incomplete_rows) > limit,
    }


def anomaly_symbol_sets(
    minute_dir: Path, date_str: str, *, today: _date, now_hm: tuple[int, int],
    tracked: set[str] | None = None,
) -> tuple[set[str], set[str]]:
    """深度体检口径的当日异常标的全集: (缺席, 不完整), 不截断。

    供按日重拉「增量」模式解析标的池; 与 scan_minute_gap_day 同一判定,
    但返回集合而非明细行。expected<=0 (未开盘) 或日线分区缺失时缺席集为空。
    """
    try:
        trade_date = _date.fromisoformat(date_str)
    except (TypeError, ValueError):
        return set(), set()
    if trade_date.isoformat() != date_str:
        return set(), set()
    expected = expected_bars_for(trade_date, today, now_hm)
    if expected <= 0:
        return set(), set()
    daily_dir = daily_dir_for(minute_dir)
    active = _daily_active_symbols(daily_dir, date_str)
    if tracked is not None and active is not None:
        active = active & tracked
    absent = set(active) if active is not None else set()
    part = minute_dir / f"date={date_str}" / "part.parquet"
    if not part.exists():
        return absent, set()
    try:
        df = _read_minute_activity(part, None)
    except Exception as e:  # noqa: BLE001
        logger.warning("分钟缺口明细读取失败 %s: %s", part, e)
        return absent, set()
    groups = minute_groups(df, trade_date, expected)
    absent -= set(groups["symbol"])
    bad, _ = _incomplete(groups, active, expected)
    return absent, set(bad["symbol"].to_list())


def reload_scope_symbols(
    data_dir: Path, date_str: str, mode: str, *, today: _date, now_hm: tuple[int, int],
    tracked: dict[str, set[str] | None] | None = None,
) -> dict[str, list[str]]:
    """按日重拉的全市场标的池解析, 按资产分组。

    mode=full: 当日日线分区出现过的全部标的 (有日K即拉, 不限成交);
    mode=incremental: 深度体检口径的缺席 ∪ 不完整标的 (日线活跃但分钟异常)。
    tracked 提供各资产的期望标的集 (ETF/指数为自选范围) 时, 结果收窄到该集合。
    """
    out: dict[str, list[str]] = {}
    tracked = tracked or {}
    for asset, minute_name in (("stock", "kline_minute"), ("etf", "kline_etf_minute"), ("index", "kline_index_minute")):
        minute_dir = data_dir / minute_name
        if mode == "full":
            syms = daily_symbols(daily_dir_for(minute_dir), date_str) or set()
        else:
            absent, incomplete = anomaly_symbol_sets(
                minute_dir, date_str, today=today, now_hm=now_hm,
                tracked=tracked.get(asset),
            )
            syms = absent | incomplete
        scope = tracked.get(asset)
        if scope is not None:
            syms = {s for s in syms if s in scope}
        if syms:
            out[asset] = sorted(syms)
    return out


def estimate_missing_bars(frame: pl.DataFrame, trade_date: _date, symbols: list[str], now: datetime) -> int:
    """逐标的、逐交易时段估算缺根，兼容分钟源对开盘边界的不同标记。"""
    if trade_date.weekday() >= 5:
        return 0
    expected = expected_bars_for(trade_date, now.date(), (now.hour, now.minute))
    if frame.is_empty():
        return expected * len(symbols)
    selected = frame.filter(
        pl.col("symbol").is_in(symbols) & (pl.col("datetime") <= now.replace(tzinfo=None))
    )
    counts = minute_groups(selected, trade_date, expected)
    return expected * len(symbols) - int(counts["covered"].sum())


def scan_minute_gaps(
    minute_dir: Path,
    *,
    today: _date,
    now_hm: tuple[int, int],
    symbols: list[str] | None = None,
    dates: list[str] | None = None,
    limit: int = MAX_GAP_ROWS,
    tracked: set[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict:
    """扫描分钟分区, 返回缺口清单与按日/按股票的汇总。

    symbols / dates 为可选过滤 (前端点某只股票或某一天时收窄); 都不传 = 全量扫描。
    date_from/date_to (YYYY-MM-DD) 把扫描收窄到该日期区间。
    """
    date_set = set(dates) if dates else None

    def _in_range(date_str: str) -> bool:
        return (not date_from or date_str >= date_from) and (not date_to or date_str <= date_to)

    gaps: list[MinuteGap] = []
    scanned_dates = 0
    scanned_symbols: set[str] = set()
    complete_dates: list[str] = []
    inactive_symbol_days = 0
    truncated = False

    from app.services import minute_coverage

    daily_dir = daily_dir_for(minute_dir)
    parts = {
        p.parent.name[5:]: p for p in minute_dir.glob("date=*/part.parquet")
        if _in_range(p.parent.name[5:])
    }
    # 只查已保存分钟覆盖的区间或显式指定的日期，不把整库日线都当成待补分钟。
    scope = set(symbols) if symbols else tracked
    if scope and (parts or date_set):
        lo, hi = (min(parts), max(parts)) if parts else ("", "")
        if date_from:
            lo = max(lo, date_from)
        if date_to:
            hi = min(hi, date_to) if hi else date_to
        for ref in daily_dir.glob("date=*/part.parquet"):
            key = ref.parent.name[5:]
            if (key in date_set if date_set else lo <= key <= hi) and _in_range(key):
                parts.setdefault(key, minute_dir / ref.parent.name / "part.parquet")
    for part in sorted(parts.values()):
        date_str = part.parent.name.removeprefix("date=")
        if (date_set and date_str not in date_set) or not _in_range(date_str):
            continue
        try:
            trade_date = _date.fromisoformat(date_str)
        except ValueError:
            continue
        expected = expected_bars_for(trade_date, today, now_hm)
        if expected <= 0:
            continue   # 未开盘的当日分区不判定
        try:
            stamp = minute_coverage.signature(part)
            df = _read_minute_activity(part, symbols or None) if stamp[0] else pl.DataFrame(
                schema={"symbol": pl.String, "datetime": pl.Datetime},
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("分钟分区读取失败 %s: %s", part, e)
            continue
        scanned_dates += 1
        groups = minute_groups(df, trade_date, expected)
        # logger.info("分钟分区 %s: %s", part, groups)
        active = _daily_active_symbols(daily_dir, date_str)
        if not symbols and stamp[0]:
            checked = (groups, active) if expected == FULL_DAY_BARS else None
            minute_coverage.inspect_day(part, stamp, df, checked=checked)
        present = set(groups["symbol"])
        absent = ((active or set()) & (scope or set())) - present
        scanned_symbols.update(present | absent)
        bad, inactive = _incomplete(groups, active, expected)
        inactive_symbol_days += inactive
        if not absent and bad.is_empty():
            if inactive < len(present):
                complete_dates.append(date_str)
            continue
        for symbol in sorted(absent):
            gaps.append(MinuteGap(symbol, date_str, 0, expected, 0, None, None))
            if len(gaps) >= limit:
                truncated = True
                break
        if truncated:
            break
        for row in bad.sort(["covered", "symbol"]).iter_rows(named=True):
            gaps.append(MinuteGap(
                symbol=row["symbol"],
                trade_date=date_str,
                actual_bars=int(row["n"]),
                covered_bars=int(row["covered"]),
                expected_bars=expected,
                first_time=row["first"].strftime("%H:%M") if row["first"] else None,
                last_time=row["last"].strftime("%H:%M") if row["last"] else None,
            ))
            if len(gaps) >= limit:
                truncated = True
                break
        if truncated:
            break

    # 按日期汇总: 哪天有几只股票残、合计缺多少根
    by_date: dict[str, dict] = {}
    for gap in gaps:
        cell = by_date.setdefault(gap.trade_date, {
            "date": gap.trade_date, "gap_symbols": 0, "missing_bars": 0, "expected_bars": gap.expected_bars,
        })
        cell["gap_symbols"] += 1
        cell["missing_bars"] += gap.missing_bars

    return {
        "status": "ok",
        "scanned_dates": scanned_dates,
        "scanned_symbols": len(scanned_symbols),
        "inactive_symbol_days": inactive_symbol_days,
        "complete_dates": sorted(complete_dates),
        "gaps": [g.to_dict() for g in gaps],
        "summary_by_date": sorted(by_date.values(), key=lambda c: c["date"]),
        "truncated": truncated,
        "limit": limit,
    }
