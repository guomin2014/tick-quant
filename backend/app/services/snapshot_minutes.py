"""快照累积临时分钟K (持久化; 正式分钟K落盘后按标的让位)。

quote_service 每轮实时快照到达时, 把 demand 命中的股票与全部同步指数按分钟聚合为
(symbol, datetime, open, high, low, close, volume, amount) 分钟K,
写入 <data_dir>/kline_minute/date=YYYY-MM-DD/part.parquet.temp —
与正式分区同目录, 以 .temp 后缀区分 (必须后缀结尾: part.temp.parquet
会命中 *.parquet glob 被当成真实数据)。

约定与 kline_minute 一致: 北京墙钟 naive datetime, 分钟K按结束时刻标记
(首根 09:31 覆盖 09:30-09:31), volume 单位手, amount 单位元。
快照只提供累计量/额, 分钟量额按相邻快照差分 (首个快照为基线, 竞价量不计)。

边界:
- .temp 后缀使正式读取路径全部不可见: parquet_glob 的 *.parquet 匹配、
  date=*/part.parquet 精确路径、_date_partition_files 的 endswith 收集
  均不覆盖; 回测/重放路径 (get_minute_for_backtest、list_minute_dates
  等按 part.parquet 存在性枚举的入口) 读不到。
- 仅读侧在正式分区之下叠加合并, 正式K按 (symbol, datetime) 键优先,
  临时K只补正式源缺失的分钟。
- kline_sync._write_minute_partition 每次正式分钟K落盘后调 discard_synced,
  按 (日期, 标的) 移除临时行 —— 「同步分钟K才替换/删除」; 未同步前一直保留。
- 跨重启保留: 读侧直读分区文件; 内存仅做当日增量聚合与读缓存。
- 仅 stock + index: 调用方传入 stock_records / index_records; 股票与指数
  读侧都由 repository 按 asset_type 叠加 (/api/index/minute 另有自身兜底)。
  指数已有正式 kline_index_minute 分区, 临时K同样按 (日期, 标的) 让位;
  与个股共用同一临时分区, 符号空间不相交。
- ETF 不进入: etf_records 不传入 record_batch。
"""
from __future__ import annotations

import contextlib
import logging
import os
import shutil
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path

import polars as pl

from app.market_time import CN_TZ, cn_now, cn_today, in_continuous_session

logger = logging.getLogger(__name__)

BAR_COLUMNS = ["symbol", "datetime", "open", "high", "low", "close", "volume", "amount"]
_MINUTE_KEYS = ["symbol", "datetime"]

# 落盘节流: 读侧经内存帧实时可见, 磁盘仅作持久化。
# 默认间隔由 preferences.minute_snapshot_flush_interval 决定 (默认 600s,
# 用户可配), 此处仅作偏好读取失败时的兜底。
_FLUSH_INTERVAL_S = 600.0
# 收盘后落盘触发时刻 (北京时间 15:30, 与前端 MARKET_ALL_OVER 一致)。
_AFTER_CLOSE = dtime(15, 30)
# 临时分区保留天数: 分钟同步长期失效时兜底, 防目录无限增长。
_KEEP_DAYS = 30
# 累积标的上限: scope=all 时覆盖全市场 (~5600 股票 + 指数), 取 8192 兜底防失控。
_MAX_SYMBOLS = 8192
# 分钟K结束时刻标记的有效区间 (含端点): 09:31-11:30, 13:01-15:00。
_MORNING = (dtime(9, 31), dtime(11, 30))
_AFTERNOON = (dtime(13, 1), dtime(15, 0))

_lock = threading.Lock()
# symbol -> {minute_label: [open, high, low, close, volume, amount]} (仅当日)
_bars: dict[str, dict[datetime, list[float]]] = {}
# symbol -> 最近一次有效快照的累计 (volume手, amount元), 分钟量额差分基线
_cum: dict[str, tuple[float | None, float | None]] = {}
_day: date | None = None
_hydrated = False       # 当日分区是否已水合进 _bars
_dirty = False
_data_dir: Path | None = None
_version = 0            # 读侧缓存失效计数 (每次聚合/落盘/剔除 +1)
_last_flush = 0.0
_mem_cache: tuple[date, int, pl.DataFrame] | None = None
_file_cache: dict[date, tuple[tuple[int, int, int], pl.DataFrame]] = {}
# 每日收盘后落盘只触发一次的记录日
_after_close_done: date | None = None


def configure(data_dir) -> None:
    """注入数据根目录 (quote_service.set_repo 时调用); 变更则重置全部状态。"""
    global _data_dir
    path = Path(data_dir)
    with _lock:
        if _data_dir == path:
            return
        _data_dir = path
        _migrate_legacy_locked(path)
        _reset_locked()


def _migrate_legacy_locked(data_dir: Path) -> None:
    """一次性迁移: 旧版独立目录 kline_minute_snapshot/date=D/part.parquet
    移入 kline_minute/date=D/part.parquet.temp (目标已存在时合并, 新数据优先)。"""
    legacy = data_dir / "kline_minute_snapshot"
    if not legacy.is_dir():
        return
    try:
        from app.repository.minute_mixin import MINUTE_KEYS, merge_minute_rows

        minute_root = data_dir / "kline_minute"
        for entry in os.scandir(legacy):
            if not entry.is_dir() or not entry.name.startswith("date="):
                continue
            src = Path(entry.path) / "part.parquet"
            if not src.is_file():
                continue
            day_str = entry.name[5:]
            dst = minute_root / entry.name / "part.parquet.temp"
            try:
                legacy_df = pl.read_parquet(src, glob=False)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.is_file():
                    cur = pl.read_parquet(dst, glob=False)
                    # cur (新路径已写入) 优先, 旧目录数据补缺
                    legacy_df = merge_minute_rows(legacy_df, cur)
                tmp = dst.with_name(f"{dst.name}.{uuid.uuid4().hex[:8]}.tmp")
                legacy_df.sort(MINUTE_KEYS).write_parquet(tmp)
                os.replace(tmp, dst)
            except Exception as exc:  # noqa: BLE001 — 单日迁移失败不阻断, 下次 configure 重试
                logger.warning("临时分钟K旧目录迁移失败 (%s): %s", day_str, exc)
        shutil.rmtree(legacy, ignore_errors=True)
    except Exception as exc:  # noqa: BLE001 — 迁移是尽力而为
        logger.warning("临时分钟K旧目录迁移失败: %s", exc)


def _reset_locked() -> None:
    global _day, _hydrated, _dirty, _version, _mem_cache, _last_flush, _after_close_done
    _bars.clear()
    _cum.clear()
    _day = None
    _hydrated = False
    _dirty = False
    _version += 1
    _mem_cache = None
    _file_cache.clear()
    _last_flush = 0.0
    _after_close_done = None


def _partition_path(day: date) -> Path | None:
    if _data_dir is None:
        return None
    return _data_dir / "kline_minute" / f"date={day.isoformat()}" / "part.parquet.temp"


def _bar_label(dt: datetime) -> datetime | None:
    """快照时刻 → 分钟K结束时刻标签 (naive 北京墙钟); 非有效分钟返回 None。

    结束时刻标记: 09:30:30 的快照归入 09:31 根; 恰在整分 (09:31:00.000)
    归入该分钟根, 与 kline_minute 约定一致。
    """
    floor = dt.replace(second=0, microsecond=0)
    label = floor if dt == floor else floor + timedelta(minutes=1)
    t = label.time()
    if _MORNING[0] <= t <= _MORNING[1] or _AFTERNOON[0] <= t <= _AFTERNOON[1]:
        return label.replace(tzinfo=None)
    return None


def _flush_interval_s() -> float:
    """当前定时落盘间隔 (秒); 偏好读取失败时回退默认 600s。"""
    try:
        from app.services import preferences

        if not preferences.get_minute_snapshot_flush_enabled():
            return float("inf")
        return float(preferences.get_minute_snapshot_flush_interval())
    except Exception:  # noqa: BLE001 — 配置读取失败不阻断聚合主流程
        return _FLUSH_INTERVAL_S


def record_batch(records, wanted, fallback_ts_ms: int) -> None:
    """把一轮行情 records 按分钟聚合进当日临时分钟K。

    wanted 为 None 表示不按 demand 过滤 (快照范围=全部); 集合表示只聚合命中标的。
    """
    global _day, _hydrated, _version, _dirty, _bars, _mem_cache
    if wanted is not None and not wanted:
        return
    items = []
    for rec in records:
        symbol = rec.get("symbol")
        if not symbol or (wanted is not None and symbol not in wanted):
            continue
        price = rec.get("last_price")
        if not isinstance(price, (int, float)) or price <= 0:
            continue
        ts = rec.get("timestamp")
        ts_ms = int(ts) if isinstance(ts, (int, float)) and ts else int(fallback_ts_ms)
        items.append((symbol, ts_ms, float(price), rec.get("volume"), rec.get("amount")))
    if not items:
        return

    rollover: tuple[date, dict] | None = None
    due = False
    with _lock:
        newest = max(datetime.fromtimestamp(ts / 1000, CN_TZ).date() for _, ts, *_ in items)
        if _day is None:
            _day = newest
        elif newest > _day:
            # 跨日: 旧日未落盘部分先写盘再整体重置
            rollover = (_day, _bars)
            _bars = {}
            _cum.clear()
            _day = newest
            _hydrated = False
            _dirty = False
            _version += 1
            _mem_cache = None
        if not _hydrated:
            _hydrate_locked()
        for symbol, ts_ms, price, vol, amt in items:
            dt = datetime.fromtimestamp(ts_ms / 1000, CN_TZ)
            if dt.date() != _day:
                continue
            label = _bar_label(dt)
            if label is None:
                continue
            cumvol = float(vol) if isinstance(vol, (int, float)) else None
            cumamt = float(amt) if isinstance(amt, (int, float)) else None
            prev = _cum.get(symbol)
            pv, pa = prev if prev else (None, None)
            dvol = max(0.0, cumvol - pv) if cumvol is not None and pv is not None else 0.0
            damt = max(0.0, cumamt - pa) if cumamt is not None and pa is not None else 0.0
            if cumvol is not None or cumamt is not None:
                _cum[symbol] = (
                    cumvol if cumvol is not None else pv,
                    cumamt if cumamt is not None else pa,
                )
            sym_bars = _bars.get(symbol)
            if sym_bars is None:
                if len(_bars) >= _MAX_SYMBOLS:
                    continue
                sym_bars = _bars[symbol] = {}
            bar = sym_bars.get(label)
            if bar is None:
                sym_bars[label] = [price, price, price, price, dvol, damt]
            else:
                if price > bar[1]:
                    bar[1] = price
                if price < bar[2]:
                    bar[2] = price
                bar[3] = price
                bar[4] += dvol
                bar[5] += damt
        _dirty = True
        _version += 1
        # 定时落盘只在连续竞价时段 (9:30-11:30 / 13:00-15:00 工作日) 执行;
        # 休市/午休期间累积的间隔会顺延到下一时段内的首轮触发。
        due = (
            _data_dir is not None
            and in_continuous_session()
            and (time.monotonic() - _last_flush) >= _flush_interval_s()
        )

    if rollover is not None:
        _write_day(rollover[0], rollover[1])
    if due:
        flush_now()


def _hydrate_locked() -> None:
    """把当日已落盘的临时分区读回 _bars, 保证内存帧 ⊇ 磁盘帧 (重启续写)。"""
    global _hydrated, _version
    _hydrated = True
    path = _partition_path(_day) if _day is not None else None
    if path is None or not path.is_file():
        return
    try:
        df = pl.read_parquet(path, glob=False)
    except Exception as exc:  # noqa: BLE001 — 损坏分区不阻断新累积, flush 时按全量重写
        logger.warning("临时分钟K分区读取失败, 以内存增量为准: %s", exc)
        return
    count = 0
    for symbol, dt, o, h, low, c, v, a in df.select(BAR_COLUMNS).iter_rows():
        sym = _bars.get(symbol)
        if sym is None:
            if len(_bars) >= _MAX_SYMBOLS:
                continue
            sym = _bars[symbol] = {}
        sym[dt] = [float(o), float(h), float(low), float(c), float(v or 0.0), float(a or 0.0)]
        count += 1
    if count:
        _version += 1


def _rows_from(bars: dict) -> list[tuple]:
    rows = [
        (symbol, label, bar[0], bar[1], bar[2], bar[3], bar[4], bar[5])
        for symbol, minutes in bars.items()
        for label, bar in minutes.items()
    ]
    rows.sort(key=lambda r: (r[0], r[1]))
    return rows


def _frame_from_bars(bars: dict) -> pl.DataFrame:
    rows = _rows_from(bars)
    if not rows:
        return pl.DataFrame(schema=BAR_COLUMNS)
    return pl.DataFrame(rows, schema=BAR_COLUMNS, orient="row")


def _write_rows(day: date, rows: list[tuple]) -> None:
    """把当日全量 bars 合并写入临时分区 (新数据按键覆盖旧分区)。"""
    global _last_flush
    if _data_dir is None or not rows:
        return
    _last_flush = time.monotonic()
    try:
        from app.repository import replace_with_retry
        from app.repository.minute_mixin import MINUTE_KEYS, merge_minute_rows

        df = pl.DataFrame(rows, schema=BAR_COLUMNS, orient="row")
        path = _partition_path(day)
        existing = pl.DataFrame()
        if path is not None and path.is_file():
            try:
                existing = pl.read_parquet(path, glob=False)
            except Exception as exc:  # noqa: BLE001 — 损坏分区按空表合并重写
                logger.warning("临时分钟K分区读取失败, 按空表重写: %s", exc)
        merged = merge_minute_rows(existing, df).sort(MINUTE_KEYS)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        merged.write_parquet(tmp)
        replace_with_retry(tmp, path)
        _file_cache.pop(day, None)
    except Exception as exc:  # noqa: BLE001 — 落盘失败不阻断行情主流程, 下轮重试
        logger.warning("临时分钟K落盘失败 (%s): %s", day, exc)


def _write_day(day: date, bars: dict) -> None:
    _write_rows(day, _rows_from(bars))


def flush_now() -> None:
    """强制把当日累积落盘 (跨日滚动/服务停止/收盘后/定时兜底调用)。"""
    global _dirty, _version
    with _lock:
        if _data_dir is None or _day is None or not _bars:
            return
        day, bars, ver = _day, _bars, _version
        rows = _rows_from(bars)
    _write_rows(day, rows)
    _cleanup_retention()
    with _lock:
        if _version == ver:
            _dirty = False


def maybe_flush_after_close() -> None:
    """每天收盘后 (北京时间 15:30 起) 落盘一次。

    由 quote_service._poll_loop 每轮调用 (非轮询阶段线程仍存活); 配置
    minute_snapshot_flush_after_close 关闭或当天已触发时直接返回。
    """
    global _after_close_done
    try:
        from app.services import preferences

        if not preferences.get_minute_snapshot_flush_after_close():
            return
    except Exception:  # noqa: BLE001
        return
    now = cn_now()
    today = now.date()
    with _lock:
        if _after_close_done == today:
            return
    if now.time() < _AFTER_CLOSE:
        return
    flush_now()
    with _lock:
        _after_close_done = today


def _cleanup_retention() -> None:
    """删除超过保留期的临时分钟K文件。

    注意: kline_minute/date=* 与真实分区同目录, 只能删 part.parquet.temp,
    绝不能 rmtree 分区目录; rmdir 仅对清空后的空目录生效 (os.rmdir
    对非空目录自然失败)。
    """
    if _data_dir is None:
        return
    root = _data_dir / "kline_minute"
    cutoff = (cn_today() - timedelta(days=_KEEP_DAYS)).isoformat()
    temp_name = "part.parquet.temp"
    try:
        for entry in os.scandir(root):
            if not entry.is_dir() or not entry.name.startswith("date="):
                continue
            if entry.name[5:] >= cutoff:
                continue
            part_dir = Path(entry.path)
            try:
                (part_dir / temp_name).unlink(missing_ok=True)
            except OSError:
                continue
            with contextlib.suppress(OSError):
                os.rmdir(part_dir)
    except OSError:
        pass


# ----------------------------------------------------------------------
# 读侧接口 (repository.minute_mixin 调用)
# ----------------------------------------------------------------------

def _file_frame(day: date) -> pl.DataFrame:
    """读单日临时分区, 带 (mtime, size, ino) 指纹缓存。"""
    if _data_dir is None:
        return pl.DataFrame(schema=BAR_COLUMNS)
    path = _partition_path(day)
    try:
        st = path.stat() if path is not None else None
    except OSError:
        st = None
    if st is None:
        return pl.DataFrame(schema=BAR_COLUMNS)
    fp = (st.st_mtime_ns, st.st_size, st.st_ino)
    cached = _file_cache.get(day)
    if cached is not None and cached[0] == fp:
        return cached[1]
    try:
        df = pl.read_parquet(path, glob=False)
    except Exception as exc:  # noqa: BLE001 — 读失败按无数据降级
        logger.warning("临时分钟K分区读取失败 (%s): %s", day, exc)
        df = pl.DataFrame(schema=BAR_COLUMNS)
    _file_cache[day] = (fp, df)
    return df


def _mem_frame_locked() -> pl.DataFrame:
    """当日内存聚合帧 (调用方须持 _lock); _bars 已含水合的磁盘历史。"""
    global _mem_cache
    if _mem_cache is not None and _day is not None and _mem_cache[0] == _day and _mem_cache[1] == _version:
        return _mem_cache[2]
    df = _frame_from_bars(_bars)
    if _day is not None:
        _mem_cache = (_day, _version, df)
    return df


def frame_for(day: date) -> pl.DataFrame:
    """单日临时分钟K帧: 当日走内存聚合 (实时尾部), 往日走分区文件。"""
    with _lock:
        if day == _day and _bars:
            return _mem_frame_locked()
    return _file_frame(day)


def _combine(frames: list[pl.DataFrame]) -> pl.DataFrame:
    frames = [f for f in frames if f is not None and not f.is_empty()]
    if not frames:
        return pl.DataFrame(schema=BAR_COLUMNS)
    if len(frames) == 1:
        return frames[0]
    # 内存帧总在最后 concat, unique keep='last' 保证其覆盖同键磁盘行
    return pl.concat(frames, how="diagonal_relaxed").unique(subset=_MINUTE_KEYS, keep="last")


def _existing_days(start: date, end: date) -> list[date]:
    """[start, end] 内存在 part.parquet.temp 的分区日 (先按目录名过滤再 stat)。"""
    if _data_dir is None:
        return []
    root = _data_dir / "kline_minute"
    start_s, end_s = start.isoformat(), end.isoformat()
    days = []
    try:
        for entry in os.scandir(root):
            if not entry.is_dir() or not entry.name.startswith("date="):
                continue
            day_str = entry.name[5:]
            if not (len(day_str) == 10 and start_s <= day_str <= end_s):
                continue
            if (Path(entry.path) / "part.parquet.temp").is_file():
                days.append(date.fromisoformat(day_str))
    except OSError:
        pass
    return sorted(days)


def frame_for_range(start: date, end: date) -> pl.DataFrame:
    """[start, end] 区间内全部临时分钟K (已存在分区 + 当日内存帧)。"""
    frames = [_file_frame(d) for d in _existing_days(start, end)]
    with _lock:
        if _day is not None and start <= _day <= end and _bars:
            frames.append(_mem_frame_locked())
    return _combine(frames)


def frame_for_days(days) -> pl.DataFrame:
    """指定日期集合的临时分钟K (get_minute_by_dates 路径用)。"""
    dayset = {d.date() if isinstance(d, datetime) else d for d in days}
    if not dayset:
        return pl.DataFrame(schema=BAR_COLUMNS)
    frames = [_file_frame(d) for d in sorted(dayset)]
    with _lock:
        if _day in dayset and _bars:
            frames.append(_mem_frame_locked())
    return _combine(frames)


def version_stamp(start: date, end: date) -> tuple:
    """区间内临时数据版本戳, 供 chart_history_version 纳入缓存键。"""
    parts = []
    for d in _existing_days(start, end):
        path = _partition_path(d)
        try:
            st = path.stat() if path is not None else None
        except OSError:
            st = None
        parts.append((d.isoformat(), st.st_mtime_ns if st else None, st.st_size if st else None))
    with _lock:
        mem = (_day.isoformat(), _version) if _day is not None and _bars and start <= _day <= end else None
    return (tuple(parts), mem)


def discard_synced(synced: dict[date, set[str]]) -> None:
    """正式分钟K落盘后按 (日期, 标的) 移除临时行 (kline_sync._write_minute_partition 回调)。"""
    global _dirty, _version, _mem_cache
    if _data_dir is None or not synced:
        return
    for raw_day, symbols in synced.items():
        day = raw_day.date() if isinstance(raw_day, datetime) else raw_day
        if not symbols:
            continue
        with _lock:
            if _day == day and _bars:
                for s in symbols:
                    _bars.pop(s, None)
                    _cum.pop(s, None)
                _mem_cache = None
                _dirty = True
                _version += 1
        _discard_file_rows(day, symbols)
    _cleanup_retention()


def _discard_file_rows(day: date, symbols: set[str]) -> None:
    path = _partition_path(day)
    _file_cache.pop(day, None)
    if path is None or not path.is_file():
        return
    try:
        from app.repository import replace_with_retry

        df = pl.read_parquet(path, glob=False)
        remaining = df.filter(~pl.col("symbol").is_in(list(symbols)))
        if remaining.is_empty():
            path.unlink()
            with contextlib.suppress(OSError):
                path.parent.rmdir()
            return
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        remaining.sort(_MINUTE_KEYS).write_parquet(tmp)
        replace_with_retry(tmp, path)
    except Exception as exc:  # noqa: BLE001 — 清理失败不阻断正式落盘主流程
        logger.warning("临时分钟K剔除失败 (%s): %s", day, exc)
