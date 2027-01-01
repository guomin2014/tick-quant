"""Screener API。"""
from __future__ import annotations

import contextlib
import copy
import glob as _glob
import logging
import math
import os
import re
import time
from dataclasses import asdict, replace
from datetime import date, datetime
from typing import Any, Literal, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request
from pydantic import BaseModel

from app.config import settings
from app.db_safe import quote_ident
from app.market_time import cn_today
from app.price_limits import daily_candle_events
from app.repository import enriched_partition_dates
from app.services import screener_work, strategy_cache, strategy_pool, strategy_run_queue
from app.services.daily_health import DailyIntegrityError
from app.services.screener import ScreenerService
from app.services.shared_work import WorkBusyError
from app.services.trading_day import announced_weekday_closures
from app.strategy import config as strategy_config

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/screener", tags=["screener"])


def _admit_submission(request: Request) -> None:
    from app.api.auth import COOKIE_NAME
    from app.services.workload import admit_request

    admit_request(request, COOKIE_NAME)


class CustomRequest(BaseModel):
    conditions: list[str]
    order_by: Optional[str] = None
    limit: int = 30
    pool: Optional[list[str]] = None
    as_of: Optional[date] = None
    ext_columns: Optional[str] = None
    asset_type: str = "stock"


class PresetRequest(BaseModel):
    strategy_id: str
    pool: Optional[list[str]] = None
    as_of: Optional[date] = None
    ext_columns: Optional[str] = None
    asset_type: str = "stock"
    timeframe: str = "1d"
    ensure: bool = False


def _safe(result_dict: dict) -> dict:
    """sanitize for JSON(NaN / Inf → None)."""
    rows = result_dict.get("rows", [])
    for r in rows:
        for k, v in list(r.items()):
            if isinstance(v, float) and not math.isfinite(v):
                r[k] = None
    return result_dict


def _coverage_warnings(
    svc, as_of, *, engine=None, strategy_ids=None, params_map=None, overrides_map=None,
) -> list[str]:
    """数据充足性提示 (#303): enriched 覆盖低于暖机需求时给出人话警告。

    advisory 元数据: 任何计算失败都静默返回 [], 绝不影响策略主流程。
    引擎/服务无该方法时 (测试 Fake) 同样跳过, 与 build_shared_matrix 的
    可选能力探测同风格。
    """
    try:
        required: int | None = None
        rhb = getattr(engine, "required_history_bars", None)
        if engine is not None and strategy_ids and callable(rhb):
            required = rhb(strategy_ids, params_map=params_map, overrides_map=overrides_map)
        cw = getattr(svc, "coverage_warnings", None)
        if callable(cw):
            return cw(as_of, required_bars=required)
    except Exception:
        logger.debug("coverage warnings unavailable", exc_info=True)
    return []


def _one_word_limit_expr(status_main: str, columns: list[str]) -> Any:
    required = {"open", "high", "low", "close", "status"}
    if not required.issubset(columns):
        import polars as pl
        return pl.lit(False)

    import polars as pl
    return (
        (pl.col("status") == status_main)
        & (pl.col("close") > 0)
        & (pl.col("open") == pl.col("high"))
        & (pl.col("high") == pl.col("low"))
        & (pl.col("low") == pl.col("close"))
    ).fill_null(False)


def _load_limit_pool(data_dir, as_of) -> dict | None:
    """拉取涨跌停三池 (fuyao 专有); 任何失败返回 None, 不影响梯队主流程。"""
    try:
        from app.services import limit_pool
        payload = limit_pool.get_limit_pool(data_dir, as_of)
    except Exception:
        logger.debug("涨跌停池兜底加载失败", exc_info=True)
        return None
    # partial = 部分池成功: 已得池的封单/字段照常叠加, 缺失池保持 pending 降级
    if not isinstance(payload, dict) or payload.get("state") not in ("ok", "fallback_prev", "partial"):
        return None
    return payload


def _pool_sealed_vol(item: dict, close) -> float | None:
    """涨停池 seal_money(元) → sealed_vol(手): 手 = 元 / (价 × 100)。"""
    try:
        money = float(item.get("seal_money"))
        price = float(item.get("last_price") or close)
    except (TypeError, ValueError):
        return None
    if money <= 0 or price <= 0:
        return None
    return money / (price * 100)


def _apply_limit_pool_overlay(
    rows: list[dict], payload: dict, is_down: bool, status_main: str, status_broken: str
) -> None:
    """涨跌停池兜底 + 字段透传 (depth5 sealed 缺失时的叠加层)。

    - 封单判定: 仅 status=主状态 且 sealed_status 未定 (None/pending) 的行按池归属
      补 sealed_status/sealed_vol; 炸板池命中与 depth5 fake 同口径 (状态降级炸板)。
    - 字段透传: 命中任一池的行附加 pool=原始 item (封单额/开板次数/涨停原因等)。
    - 不覆盖 status 已是其他值、sealed 已确认 (real/fake) 的行。
    """
    up = payload.get("up") or {}
    down = payload.get("down") or {}
    brk = payload.get("break") or {}
    for r in rows:
        sym = r.get("symbol")
        if not sym:
            continue
        broke = False
        if is_down:
            item = down.get(sym)
        else:
            item = up.get(sym)
            if item is None and sym in brk:
                item = brk[sym]
                broke = True
        if not isinstance(item, dict):
            continue
        r["pool"] = item
        if r.get("status") != status_main or r.get("sealed_status") not in (None, "pending"):
            continue
        if broke:
            r["status"] = status_broken
            r["sealed_status"] = "fake"
        else:
            r["sealed_status"] = "real"
            if not is_down:
                vol = _pool_sealed_vol(item, r.get("close"))
                if vol is not None:
                    r["sealed_vol"] = vol


def _first_limit_times(repo, df: "pl.DataFrame", as_of: date, is_down: bool, status_main: str, status_broken: str) -> "pl.DataFrame":
    """首次/最终涨跌停时间 (HH:MM), 由当日分钟K回推; 无分钟数据返回空表。

    首次 = 首根触及涨跌停价的 bar; 最终 = 最后一段连续封板 (bar 收盘仍在
    涨跌停价上) 的起始 bar —— 早盘封死全天显示首次封板时间, 盘中开板后
    回封显示最后回封时间; 全程未封板(仅盘中触及)时回退为最后触及时间。
    """
    import polars as pl

    price_col = "limit_down_price" if is_down else "limit_up_price"
    touch_col = "low" if is_down else "high"
    if "symbol" not in df.columns or price_col not in df.columns:
        return pl.DataFrame()
    targets = (
        df.filter(pl.col("status").is_in([status_main, status_broken]))
        .select("symbol", pl.col(price_col).alias("_limit_price"))
        .drop_nulls()
    )
    if targets.is_empty():
        return pl.DataFrame()
    try:
        bars = repo.get_minute_for_backtest(targets["symbol"].to_list(), [as_of])
    except Exception:
        logger.debug("首次涨跌停时间分钟K读取失败", exc_info=True)
        return pl.DataFrame()
    if bars.is_empty() or not {"symbol", "datetime", touch_col, "close"}.issubset(bars.columns):
        return pl.DataFrame()
    joined = bars.join(targets, on="symbol", how="inner").sort(["symbol", "datetime"])
    if joined.is_empty():
        return pl.DataFrame()
    touch = pl.col(touch_col) <= pl.col("_limit_price") if is_down else pl.col(touch_col) >= pl.col("_limit_price")
    # 封板 = bar 收盘仍在涨跌停价上 (盘中摸板但未封住不算)
    sealed = pl.col("close") <= pl.col("_limit_price") if is_down else pl.col("close") >= pl.col("_limit_price")
    j = joined.with_columns(sealed.alias("_sealed"))
    # 每段封板的起始 bar: sealed 且同 symbol 前一根不 sealed (跨 symbol 边界由 over 隔断)
    j = j.with_columns(
        (pl.col("_sealed") & ~pl.col("_sealed").shift(1).over("symbol").fill_null(False)).alias("_run_start")
    ).with_columns(
        # 段起始时间向前填充: 封板段内所有 bar 归属同一段; 未封板 bar 的值不参与聚合
        pl.when(pl.col("_run_start")).then(pl.col("datetime")).otherwise(None)
        .forward_fill().alias("_run_start_dt")
    )
    touch_agg = j.filter(touch).group_by("symbol").agg(
        pl.col("datetime").min().alias("_first_dt"),
        pl.col("datetime").max().alias("_last_touch_dt"),
    )
    sealed_agg = (
        j.filter(pl.col("_sealed"))
        .group_by("symbol")
        .agg(pl.col("_run_start_dt").max().alias("_final_seal_dt"))
    )
    return (
        touch_agg.join(sealed_agg, on="symbol", how="left")
        .with_columns(
            pl.coalesce(pl.col("_final_seal_dt"), pl.col("_last_touch_dt")).alias("_last_dt")
        )
        .with_columns(
            pl.col("_first_dt").dt.strftime("%H:%M").alias("first_limit_time"),
            pl.col("_last_dt").dt.strftime("%H:%M").alias("last_limit_time"),
        )
        .select("symbol", "first_limit_time", "last_limit_time")
    )


def _safe_ext_value(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


# 标识符安全原语 (转义 + 白名单) 集中在 app.db_safe, 见 Issue #150 注入防护。


# ── 扩展列 value_map 缓存 ────────────────────────────────────────────
# 每次请求 _load_ext_value_maps 都会重新从磁盘读 ext parquet 并重建 {symbol: value}。
# 用底层 parquet 文件的 (路径, mtime) 签名做 memoize: 文件未变则复用上次的 map,
# parquet 被重写 (mtime 变化) 时自动失效重算。仅缓存基于 config 的快照/时序路径,
# 无 config 的 DuckDB view 回退路径不缓存 (少见)。
# 键含目标日期: 同一扩展列的「结果日分区」与「最新分区」是两个独立映射, 不可混用。
_ext_value_map_cache: dict[tuple[str, str, str, str, bool], tuple[Any, dict[str, Any]]] = {}


def _ext_parquet_signature(cfg, data_dir) -> Optional[tuple]:
    """该扩展配置底层 parquet 文件的 (路径, mtime) 签名; 出错返回 None (禁用缓存)。"""
    try:
        from app.api.ext_data import _parquet_glob
        pattern = _parquet_glob(cfg, data_dir)
        files = sorted(_glob.glob(pattern, recursive=True))
        if not files:
            return None
        return tuple((f, os.path.getmtime(f)) for f in files)
    except Exception:  # noqa: BLE001
        return None


def _load_ext_value_maps(
    repo, ext_columns: Optional[str], as_of: Optional[str] = None
) -> dict[str, dict[str, Any]]:
    """按请求加载扩展列，返回 {输出列名: {symbol: value}}。

    策略结果缓存是共享文件，不能被不同 ext_columns 组合污染；因此扩展列只在
    返回前通过该投影映射追加到结果副本中。

    as_of 给定时, timeseries 扩展表按该日期的分区取值 —— 与策略结果同日,
    保证「结果里展示的扩展值(如人气)」与「策略过滤时实际使用的值」同一口径;
    历史日期 (as_of < 今天) 若无同日分区则留空, 避免拿后续分区污染历史。
    当日 (as_of >= 今天) 若定时拉取尚未落盘, 回退到不晚于当日的最新分区,
    避免按日更新的概念/行业等扩展列在盘中整列空白。单快照表历史日仅匹配保存当日。
    as_of=None 维持"当前值"语义 (自选/个股详情/告警等实时场景), 取最新分区。

    基于 config 的路径按 parquet 文件 mtime 签名 memoize, 文件未变时跳过磁盘重读。
    """
    ext_specs = _parse_ext_columns(ext_columns) if ext_columns else []
    if not ext_specs:
        return {}

    import polars as pl

    from app.api.ext_data import _read_ext_dataframe
    from app.services.ext_data import ExtConfigStore, collapse_ext_rows_at

    db = repo.store.db
    data_dir = repo.store.data_dir
    ext_store = ExtConfigStore(data_dir)
    configs = {c.id: c for c in ext_store.load_all()}
    value_maps: dict[str, dict[str, Any]] = {}
    want_date = str(as_of) if as_of else None
    historical = want_date is not None and want_date < cn_today().isoformat()

    for config_id, field_name, at in ext_specs:
        out_col = f"{config_id}__{field_name}"
        if want_date:
            value_maps[out_col] = {}
        cfg = configs.get(config_id)
        cache_key = (config_id, field_name, want_date or "", at or "", historical)
        sig = _ext_parquet_signature(cfg, data_dir) if cfg else None
        try:
            if cfg:
                # 命中缓存 (文件签名一致) → 复用, 免去磁盘重读
                cached = _ext_value_map_cache.get(cache_key)
                if cached is not None and sig is not None and cached[0] == sig:
                    value_maps[out_col] = cached[1]
                    continue
                if want_date and cfg.mode == "timeseries":
                    # 与结果同日的历史分区: 展示口径 == 过滤口径
                    ext_df, _ = _read_ext_dataframe(cfg, data_dir, snapshot_date=want_date)
                    if ext_df.is_empty() and not historical:
                        # 当日尚未完成定时拉取时, 展示列回退到不晚于当日的最新分区 (盘中概念/行业等)
                        fallback_df, fallback_date = _read_ext_dataframe(cfg, data_dir)
                        if fallback_date and fallback_date <= want_date:
                            ext_df = fallback_df
                else:
                    ext_df, snapshot_time = _read_ext_dataframe(cfg, data_dir)
                    if historical and cfg.mode == "snapshot" and (snapshot_time or "")[:10] != want_date:
                        continue
            else:
                if historical:
                    continue  # 旧版数据库视图没有可核实的快照日期
                view_name = f"ext_{config_id}"
                ext_df = pl.from_arrow(db.query(
                    f"SELECT symbol, {quote_ident(field_name)} FROM {view_name}"
                ).arrow())

            if ext_df.is_empty() or "symbol" not in ext_df.columns or field_name not in ext_df.columns:
                continue

            # 日内多盘: @时刻 → 该时刻或之前最近一盘; 缺省 → 末盘。
            # 收敛须在 select 之前 — 时间列被裁掉后 collapse 检测不到会静默回退末行
            time_field = cfg.pull.time_field if cfg and cfg.pull else None
            ext_df = collapse_ext_rows_at(ext_df, at, time_field).select(["symbol", field_name])
            vmap = {
                str(row["symbol"]): _safe_ext_value(row.get(field_name))
                for row in ext_df.to_dicts()
                if row.get("symbol")
            }
            value_maps[out_col] = vmap
            if cfg and sig is not None:
                _ext_value_map_cache[cache_key] = (sig, vmap)
        except Exception as e:  # noqa: BLE001
            logger.debug("screener ext column join skipped for %s.%s: %s", config_id, field_name, e)

    return value_maps


def _ext_maps_for_dates(
    repo, ext_columns: Optional[str], dates
) -> dict[Optional[str], dict[str, dict[str, Any]]]:
    """按日期集合构建多份 ext 投影映射 (缓存 payload 的结果/今日曾命中可能跨日)。

    无 ext_columns 时返回 {} (调用方视为"无投影")。None 键 = 无日期结果, 取最新分区。
    """
    if not ext_columns:
        return {}
    keys = {str(d) if d else None for d in dates}
    return {k: _load_ext_value_maps(repo, ext_columns, as_of=k) for k in keys}


def _maps_for_date(
    maps_by_date: dict[Optional[str], dict[str, dict[str, Any]]], date
) -> dict[str, dict[str, Any]]:
    key = str(date) if date else None
    return maps_by_date.get(key, {})


def _row_with_ext(row: dict, ext_values: dict[str, dict[str, Any]], symbol: Optional[str] = None) -> dict:
    next_row = dict(row)
    sym = symbol or next_row.get("symbol")
    for out_col, value_map in ext_values.items():
        next_row[out_col] = value_map.get(str(sym)) if sym else None
    return next_row


def _rows_with_ext(rows: list[dict], ext_values: dict[str, dict[str, Any]]) -> list[dict]:
    if not ext_values:
        return rows
    return [_row_with_ext(r, ext_values) for r in rows]


def _result_with_ext(result_dict: dict, ext_values: dict[str, dict[str, Any]]) -> dict:
    if not ext_values:
        return result_dict
    return {**result_dict, "rows": _rows_with_ext(result_dict.get("rows", []), ext_values)}


def _results_with_ext(results: dict[str, dict], ext_values: dict[str, dict[str, Any]]) -> dict[str, dict]:
    if not ext_values:
        return results
    return {sid: _result_with_ext(r, ext_values) for sid, r in results.items()}


def _cache_payload_with_ext(
    cached: dict, maps_by_date: dict[Optional[str], dict[str, dict[str, Any]]]
) -> dict:
    """把 ext 投影按各自日期合并进缓存 payload (结果行与今日曾命中行各用其 date)。"""
    if not maps_by_date:
        return cached

    payload = dict(cached)
    results = cached.get("results") or {}
    payload["results"] = {
        sid: _result_with_ext(r, _maps_for_date(maps_by_date, r.get("as_of")))
        if isinstance(r, dict) else r
        for sid, r in results.items()
    }

    ever_rows = cached.get("today_ever_rows")
    if isinstance(ever_rows, dict):
        enriched_ever: dict[str, dict[str, dict]] = {}
        for sid, sym_map in ever_rows.items():
            if not isinstance(sym_map, dict):
                continue
            enriched_ever[sid] = {
                sym: _row_with_ext(row, _maps_for_date(maps_by_date, row.get("date") or cached.get("as_of")), symbol=sym)
                for sym, row in sym_map.items()
                if isinstance(row, dict)
            }
        payload["today_ever_rows"] = enriched_ever

    return payload


# 被实时行情覆盖的展示字段。
#
# 策略结果缓存只记录「计算那一刻」的价格: 盘中运行 run_all 后, 列表里的
# close/change_pct 会一直停在那时, 而点开详情走的是实时 enriched 缓存 ——
# 同一个票在两个地方显示不同涨幅 (实测 13:27 的扫描结果到收盘差了 2 个点)。
# 这里在返回前用当前实时快照覆盖这些纯展示字段; 指标列 (ma20/score/signal_*)
# 保持计算时点值不动, 否则等于用新价格重算了一个过期策略结果。
_LIVE_QUOTE_FIELDS: tuple[str, ...] = (
    "open", "high", "low", "close",
    "prev_close", "volume", "amount",
    "change_pct", "change_amount", "turnover_rate",
    "raw_close", "raw_high", "raw_low", "quote_ts",
)


def _live_quote_overlay(
    repo, include_events: bool = False, as_of: date | None = None,
) -> tuple[dict[str, dict[str, Any]], str | None]:
    """当前实时 enriched 快照的展示字段: ({symbol: row}, 日期字符串)。

    缓存为空 (启动预热中) 或 repo 不支持该接口时返回空映射, 调用方原样返回
    策略结果 —— 拿不到实时数据时不能伪造新价格。
    """
    loader = getattr(repo, "get_enriched_latest", None)
    if not callable(loader):
        return {}, None
    try:
        frame, cache_date = loader()
    except Exception:  # noqa: BLE001 — 展示层增强绝不打断缓存读取
        logger.debug("live quote overlay unavailable", exc_info=True)
        return {}, None
    if frame is None or frame.is_empty() or cache_date is None:
        return {}, None
    if as_of is not None and str(cache_date) != as_of.isoformat():
        return {}, None
    columns = [c for c in ("symbol", *_LIVE_QUOTE_FIELDS) if c in frame.columns]
    if "symbol" not in columns:
        return {}, None
    quotes = frame.select(*columns, daily_candle_events(frame, str(cache_date))) if include_events else frame.select(columns)
    return {
        str(row["symbol"]): row
        for row in quotes.to_dicts()
    }, str(cache_date)


def _quote_date_matches(row: dict, live_date: str | None, result_as_of: Any = None) -> bool:
    """结果日期与实时快照同日才可覆盖。

    历史日期结果 (例如回看昨天/上周) 必须保留当时价格, 不能用今天的行情覆盖。
    优先用结果级 as_of (策略结果整体属于哪一天), 行级 date 作兜底 —— 个别
    策略输出行不带 date 字段, 只看行日期会误覆盖历史结果。
    """
    if live_date is None:
        return False
    for candidate in (result_as_of, row.get("date")):
        if candidate is None:
            continue
        return str(candidate)[:10] == live_date
    # 结果与行都没有日期: 视为「最新」(与 as_of=None 的缓存语义一致)
    return True


def _rows_with_live_quotes(
    rows: list[dict],
    overlay: dict[str, dict[str, Any]],
    live_date: str | None,
    result_as_of: Any = None,
) -> list[dict]:
    if not overlay:
        return rows
    merged: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            merged.append(row)
            continue
        live = overlay.get(str(row.get("symbol") or ""))
        if live is None or not _quote_date_matches(row, live_date, result_as_of):
            merged.append(row)
            continue
        next_row = dict(row)
        for key, value in live.items():
            if key == "symbol":
                continue
            next_row[key] = value
        merged.append(next_row)
    return merged


def _cache_scope(strategy_ids: str | None) -> set[str] | None:
    # 省略参数保留原有全量行为，显式空组不能回退到全部。
    if strategy_ids is None:
        return None
    return {sid.strip() for sid in strategy_ids.split(",") if sid.strip()}


def _cached_with_live_quotes(
    request: Request, include_events: bool = False, as_of: date | None = None,
    strategy_ids: str | None = None,
) -> dict:
    """盘后缓存 + 监控实时结果 + 当前行情展示字段覆盖。

    与 `_cached_with_realtime` 的区别: 后者只覆盖「加入监控的策略」(每轮行情
    重算结果), 未加监控的策略仍显示计算时点价格。这里对所有策略只覆盖价格类
    展示字段, 行情轮询期间列表与详情保持一致。
    """
    cached = _cached_with_realtime(request, as_of, _cache_scope(strategy_ids))
    results = cached.get("results") or {}
    ever_rows = cached.get("today_ever_rows")
    if not results and not ever_rows:
        return cached

    overlay, live_date = _live_quote_overlay(request.app.state.repo, include_events, as_of)
    if not overlay:
        return cached

    payload = dict(cached)
    payload["results"] = {
        sid: (
            {
                **result,
                "rows": _rows_with_live_quotes(
                    result.get("rows") or [], overlay, live_date, result.get("as_of"),
                ),
            }
            if isinstance(result, dict) else result
        )
        for sid, result in results.items()
    }

    if isinstance(ever_rows, dict):
        # 「今日曾命中」行是逐行的历史快照 (各自带 date), 一律按行日期判断
        payload["today_ever_rows"] = {
            sid: (
                {
                    symbol: _rows_with_live_quotes([row], overlay, live_date, row.get("date") or cached.get("as_of"))[0]
                    for symbol, row in sym_map.items()
                    if isinstance(row, dict)
                }
                if isinstance(sym_map, dict) else sym_map
            )
            for sid, sym_map in ever_rows.items()
        }
    return payload


def _update_cache_strategy(data_dir, as_of: str, strategy_id: str, safe_data: dict, *, validate=None) -> None:
    """单跑后更新缓存中该策略的结果，保持缓存与最新计算一致。"""
    from app.services import strategy_cache
    cached = strategy_cache.read_cache(data_dir)
    if cached and cached.get("as_of") == as_of:
        # read_cache 返回进程内共享镜像, 先拷贝再改 (write_cache 的 read-merge-write
        # 以这份拷贝为准, 不污染镜像)
        results = dict(cached.get("results") or {})
        results[strategy_id] = {
            "total": safe_data.get("total", 0),
            "as_of": as_of,
            "rows": safe_data.get("rows", []),
        }
        if safe_data.get("warnings"):
            # 数据不足提示 (#303) 随缓存下发 (get_cached 原样读出),
            # 单跑刷新不得冲掉 run_all 写入的提示
            results[strategy_id]["warnings"] = safe_data["warnings"]
        # write_cache already merges by strategy under its lock; do not replay other
        # strategies read before a concurrent writer published a newer result.
        try:
            strategy_cache.write_cache(data_dir, as_of, {strategy_id: results[strategy_id]},
                                       validate=validate, strict=validate is not None)
        except OSError as exc:
            raise WorkBusyError("策略结果暂时无法保存，请稍后重试") from exc


@router.get("/trading-dates")
def trading_dates(request: Request, asset_type: Literal["stock", "etf"] = "stock") -> dict[str, list[date]]:
    """策略可选交易日。历史读分区，盘中也接纳当日已到达的行情快照。"""
    repo = request.app.state.repo
    today = cn_today()
    dates = set(enriched_partition_dates(repo.store.data_dir, asset_type, end=today))
    # 快照尚未落盘时也可选。查询日历不应触发指标预热或因最新日待修补而遮住历史。
    with contextlib.suppress(DailyIntegrityError):
        frame, live_date = repo.get_enriched_latest_asset(asset_type, refresh=False)
        if live_date == today and not frame.is_empty():
            dates.add(live_date)
    holidays = announced_weekday_closures()
    return {
        "available_dates": sorted(day for day in dates if day.weekday() < 5 and day not in holidays),
        "holiday_dates": sorted(holidays),
    }


@router.get("/strategies")
def strategies(
    request: Request,
    asset_type: str = Query("stock"),
    timeframe: str = Query("1d"),
):
    """兼容策略清单端点；唯一数据源为 StrategyEngine。"""
    data_dir = request.app.state.repo.store.data_dir
    engine = getattr(request.app.state, "strategy_engine", None)
    if engine is None:
        raise HTTPException(status_code=503, detail="策略引擎未初始化")
    presets = []
    library = strategy_pool.library_metadata(data_dir)
    for meta in engine.list_strategies():
        if meta.get("research_only"):
            continue
        if asset_type not in meta.get("asset_types", ["stock"]):
            continue
        if timeframe not in meta.get("timeframes", ["1d"]):
            continue
        sid = meta["id"]
        overrides = strategy_config.load_override(data_dir, sid)
        presets.append({
            **meta,
            "name": overrides.get("name") or meta["name"],
            "description": overrides.get("description") or meta.get("description", ""),
            "library": library.get(sid),
        })

    return {"presets": presets, "load_errors": engine.load_errors()}


class ResultExtRequest(BaseModel):
    symbols: list[str]
    as_of: date
    ext_columns: str


@router.post("/result-ext")
def result_ext(req: ResultExtRequest, request: Request):
    """只为已有命中标的补取结果日扩展字段，避免改列时重跑分钟或 ETF 策略。"""
    if not req.symbols or not req.ext_columns:
        return {"values": {}}
    maps = _load_ext_value_maps(request.app.state.repo, req.ext_columns, as_of=str(req.as_of))
    values = {symbol: _row_with_ext({}, maps, symbol) for symbol in dict.fromkeys(req.symbols)}
    return {"values": values}


@router.post("/run")
def run_custom(req: CustomRequest, request: Request):
    repo = request.app.state.repo
    svc = ScreenerService(repo, asset_type=req.asset_type)
    as_of = req.as_of or svc.latest_date()
    if not as_of:
        raise HTTPException(status_code=400,
                            detail="无可用数据日期 — enriched 表为空,请先运行盘后管道")
    identity = screener_work.hard_identity(repo, None, req.asset_type)
    key = (str(as_of), identity,
           screener_work.source_version(repo, req.asset_type, "1d", as_of),
           screener_work.digest(req.model_dump()))
    def compute():
        from app.services.heavy_job_limiter import shared_heavy_job_limiter

        _admit_submission(request)
        with shared_heavy_job_limiter.slot("exclusive"):
            result = svc.run(as_of=as_of, conditions=req.conditions, order_by=req.order_by,
                             limit=req.limit, pool=req.pool)
            screener_work.assert_current(repo, None, req.asset_type, identity)
            return _safe(asdict(result))

    safe_data = copy.deepcopy(screener_work.custom_work.run(key, compute))
    warnings = _coverage_warnings(svc, as_of)
    if warnings:
        safe_data["warnings"] = warnings
    # 投影取结果日分区 (与过滤同口径), 而非最新分区
    ext_values = _load_ext_value_maps(repo, req.ext_columns, as_of=str(as_of))
    return _result_with_ext(safe_data, ext_values)


@router.post("/run_preset")
def run_preset(req: PresetRequest, request: Request):
    repo = request.app.state.repo
    svc = ScreenerService(repo, asset_type=req.asset_type)
    as_of = req.as_of or _latest_run_date(svc, req.timeframe)
    if not as_of:
        raise HTTPException(status_code=400, detail="无可用数据日期")

    # 加载用户保存的策略配置
    data_dir = request.app.state.repo.store.data_dir
    # ext 投影取结果日分区: 结果表里展示的扩展值(如人气) 必须与叠加条件过滤时用的同一天
    ext_values = _load_ext_value_maps(repo, req.ext_columns, as_of=str(as_of))
    overrides = strategy_config.load_override(data_dir, req.strategy_id)
    identity = screener_work.identity_for_inputs(repo, getattr(request.app.state, "strategy_engine", None),
                                                req.asset_type, {req.strategy_id: overrides}, normalized_inputs=True)
    engine = getattr(request.app.state, "strategy_engine", None)
    if not engine:
        raise HTTPException(status_code=404, detail=f"策略引擎未初始化或策略 {req.strategy_id} 不存在")

    try:
        if not engine.has(req.strategy_id):
            raise ValueError(f"unknown strategy: {req.strategy_id}")
        if engine.get(req.strategy_id).meta.get("research_only"):
            raise ValueError(f"unknown strategy: {req.strategy_id}")
        params = dict(overrides.get("params") or {})
        key = (str(as_of), identity, screener_work.source_version(repo, req.asset_type, req.timeframe, as_of),
               screener_work.digest(req.model_dump(exclude={"ensure"})))

        def compute():
            _admit_submission(request)
            with strategy_run_queue.MANAGER.execution():
                context = svc.build_strategy_context(
                    engine, as_of, [req.strategy_id], timeframe=req.timeframe,
                    params_map={req.strategy_id: params}, overrides_map={req.strategy_id: overrides or {}},
                )
                result = engine.run(req.strategy_id, context, pool=req.pool, params=params, overrides=overrides or None)
                screener_work.assert_current(repo, engine, req.asset_type, identity)
                return result

        result = copy.deepcopy(screener_work.single_work.run(key, compute, ttl_s=6 if req.ensure else 0))
    except ValueError as e:
        status_code = 404 if "unknown strategy" in str(e) else 400
        raise HTTPException(status_code=status_code, detail=str(e)) from e

    safe_data = _safe(asdict(result))
    safe_data["strategy"] = req.strategy_id
    if req.timeframe == "1d":
        # 数据不足提示随结果返回并写入盘后缓存 (#303); 分钟周期结果不写入盘后缓存
        # (strategy_cache 是日线语义, as_of/updated_at 混入分钟结果会污染页面秒加载路径),
        # 分钟策略数据源也与日线 enriched 历史无关, 不提示。
        warnings = _coverage_warnings(
            svc, as_of, engine=engine, strategy_ids=[req.strategy_id],
            params_map={req.strategy_id: params},
            overrides_map={req.strategy_id: overrides or {}},
        )
        if warnings:
            safe_data["warnings"] = warnings
        screener_work.assert_current(repo, engine, req.asset_type, identity)
        # /cached 是股票日线缓存，按日期与策略 ID 合并，不能写入同策略的 ETF 结果。
        if req.asset_type == "stock":
            _update_cache_strategy(data_dir, str(as_of), req.strategy_id, safe_data,
                                   validate=lambda: screener_work.assert_current(repo, engine, "stock", identity))

    return _result_with_ext(safe_data, ext_values)


def _latest_run_date(svc: ScreenerService, timeframe: str) -> date | None:
    if timeframe == "1m" and svc.asset_type == "stock":
        return svc.repo.latest_minute_date_global() or svc.latest_date()
    return svc.latest_date()


def _cached_with_realtime(
    request: Request, as_of: date | None = None, scope: set[str] | None = None,
) -> dict:
    """读取盘后缓存，并用监控引擎的实时结果覆盖同策略。"""
    data_dir = request.app.state.repo.store.data_dir
    from app.services.daily_health import assert_usable
    assert_usable(data_dir)
    cached = strategy_cache.read_cache(data_dir)
    day = as_of.isoformat() if as_of else None
    if cached is None or (day and cached.get("as_of") != day):
        cached = {"as_of": day, "results": {}, "updated_at": None}
    elif scope is not None:
        # 先裁剪再做逐行日期检查和行情覆盖，不改动仓库共享的缓存对象。
        cached = dict(cached)
        for key in ("results", "today_ever_rows", "today_ever_matched"):
            if isinstance(cached.get(key), dict):
                cached[key] = {sid: item for sid, item in cached[key].items() if sid in scope}
    if day:
        cached = {**cached, "results": {
            sid: r for sid, r in (cached.get("results") or {}).items()
            if isinstance(r, dict) and r.get("as_of") == day
        }}
        if cached.get("today_ever_rows"):
            cached["today_ever_rows"] = {
                sid: {symbol: row for symbol, row in rows.items()
                      if isinstance(row, dict) and (not row.get("date") or str(row["date"])[:10] == day)}
                for sid, rows in cached["today_ever_rows"].items() if isinstance(rows, dict)
            }

    # 叠加监控引擎内存里的实时结果 (若有), 用新鲜数据覆盖同策略的盘后结果
    monitor_engine = getattr(request.app.state, "monitor_engine", None)
    if monitor_engine is not None:
        realtime_results = monitor_engine.latest_strategy_results()
        if scope is not None and realtime_results:
            realtime_results = {sid: r for sid, r in realtime_results.items() if sid in scope}
        if day and realtime_results:
            realtime_results = {sid: r for sid, r in realtime_results.items() if r.get("as_of") == day}
        if realtime_results:
            results = dict(cached.get("results") or {})
            results.update(realtime_results)
            cached = dict(cached)
            cached["results"] = results
            # 有实时数据时, 以最新时间戳为准
            import time as _time
            cached["updated_at"] = int(_time.time() * 1000)

    return cached


@router.get("/cached")
def get_cached(
    request: Request,
    ext_columns: Optional[str] = Query(None, description="逗号分隔: config_id.field_name"),
    include_events: bool = False,
    as_of: date | None = None,
    strategy_ids: str | None = None,
):
    """读取策略结果缓存, 并叠加监控引擎本轮实时算出的结果。

    - 盘后缓存 (strategy_cache.json): 非监控策略 / 页面秒加载用, run_all 写入。
    - 监控引擎内存结果 (latest_strategy_results): 实时行情每轮对「加入监控的策略」算出,
      不落盘 (避免与 read_cache 的 mtime 校验冲突), 在此直接叠加覆盖盘后结果。
      被监控的策略拿到新鲜数据, 非监控策略仍用盘后缓存。
    - 价格类展示字段统一用当前实时快照覆盖 (同日才覆盖), 避免列表显示扫描时刻
      价格、详情显示实时价格造成的"同一只票两个涨幅"。
    """
    cached = _cached_with_live_quotes(request, include_events, as_of, strategy_ids)

    # 无任何数据 (盘后缓存空 + 无实时结果) → 返回空标记, 前端据此提示
    if not cached.get("results") and cached.get("as_of") is None:
        return {"as_of": None, "results": {}, "updated_at": None}

    # 结果与「今日曾命中」可能跨日期 (盘后缓存 + 监控实时叠加) → 按各自日期取
    # ext 投影, 保证展示的扩展值与结果计算/过滤所用同日。
    result_dates = {
        r.get("as_of") for r in (cached.get("results") or {}).values()
        if isinstance(r, dict)
    }
    ever_rows = cached.get("today_ever_rows")
    if isinstance(ever_rows, dict):
        for sym_map in ever_rows.values():
            if isinstance(sym_map, dict):
                result_dates.update(
                    row.get("date") or cached.get("as_of") for row in sym_map.values() if isinstance(row, dict)
                )
    maps_by_date = _ext_maps_for_dates(request.app.state.repo, ext_columns, result_dates)
    return _cache_payload_with_ext(cached, maps_by_date)


@router.get("/cached-summary")
def get_cached_summary(
    request: Request, task_id: str | None = None, as_of: date | None = None,
    strategy_ids: str | None = None,
):
    """返回策略卡片所需的轻量摘要，不序列化股票明细。"""
    # Observe task completion before reading its published cache, so a result
    # committed during this request cannot stop polling with an older snapshot.
    task = strategy_run_queue.MANAGER.task_status(task_id) if task_id else None
    scope = _cache_scope(strategy_ids)
    cached = _cached_with_realtime(request, as_of, scope)
    results = cached.get("results") or {}
    summary = {
        sid: {
            "total": int(result.get("total") or 0),
            "as_of": result.get("as_of"),
            # 渐进式 run_all 写入的计算时间戳; 监控实时叠加/旧缓存无此字段 → None,
            # 前端视为新鲜 (有值即为最新一轮实时结果)
            "computed_at": result.get("computed_at"),
            **({"available_at": result["available_at"]} if result.get("available_at") is not None else {}),
        }
        for sid, result in results.items()
        if isinstance(result, dict)
    }

    cached_as_of = cached.get("as_of")
    ever_rows = cached.get("today_ever_rows") or {}
    ever_counts = {}
    for sid, result in results.items():
        if not isinstance(result, dict) or result.get("as_of") != cached_as_of:
            continue
        current_symbols = {
            str(row["symbol"])
            for row in result.get("rows") or []
            if isinstance(row, dict) and row.get("symbol")
        }
        ever_counts[sid] = len(set((ever_rows.get(sid) or {}).keys()) | current_symbols)

    # 分钟策略结果不落 strategy_cache (日线语义), 渐进式转后台算完后在这里
    # 以 handle 快照合入 (仅 as_of 与日线缓存同日的), 前端轮询本端点点亮卡片。
    minute_pending: list[str] = []
    identity = screener_work.hard_identity(request.app.state.repo, getattr(request.app.state, "strategy_engine", None), "stock")
    for m in strategy_run_queue.MANAGER.minute_summaries(identity=identity, asset_type="stock"):
        if m.get("as_of") != cached_as_of:
            continue
        for sid, item in (m.get("results") or {}).items():
            if scope is not None and sid not in scope:
                continue
            previous = summary.get(sid) or {}
            if (item.get("computed_at") or 0) >= (previous.get("computed_at") or 0):
                summary[sid] = item
        minute_pending.extend(sid for sid in m.get("pending") or [] if scope is None or sid in scope)

    return {
        "as_of": cached_as_of,
        "results": summary,
        "today_ever_counts": ever_counts,
        "updated_at": cached.get("updated_at"),
        "minute_pending": minute_pending,
        **({"task": task} if task_id else {}),
    }


@router.get("/cached-result/{strategy_id}")
def get_cached_result(
    strategy_id: str,
    request: Request,
    ext_columns: Optional[str] = Query(None, description="逗号分隔: config_id.field_name"),
    include_events: bool = False,
    as_of: date | None = None,
    strategy_ids: str | None = None,
):
    """按需返回单个策略的完整明细及其今日失效行。

    与 /cached 一致: 价格类展示字段用当前实时快照覆盖 (同日才覆盖), 保证
    详情里的涨跌幅与列表、以及个股详情弹窗同源。
    """
    cached = _cached_with_live_quotes(request, include_events, as_of, strategy_ids)
    raw_result = (cached.get("results") or {}).get(strategy_id)
    if not isinstance(raw_result, dict):
        return {
            "result": None,
            "today_ever_rows": None,
            "strategy_ids_by_symbol": {},
            "updated_at": cached.get("updated_at"),
        }

    # 结果行按该策略结果的 as_of 日取值 (与过滤同口径); 今日曾命中行按行日期取值
    repo = request.app.state.repo
    result_date = raw_result.get("as_of")
    ext_values = _load_ext_value_maps(repo, ext_columns, as_of=str(result_date) if result_date else None)
    result = {
        "as_of": raw_result.get("as_of"),
        "strategy": strategy_id,
        "rows": _rows_with_ext(raw_result.get("rows") or [], ext_values),
        "total": int(raw_result.get("total") or 0),
        "elapsed_ms": 0.0,
    }

    ever_rows = None
    if cached.get("as_of") == result["as_of"]:
        strategy_ever_rows = (cached.get("today_ever_rows") or {}).get(strategy_id)
        if isinstance(strategy_ever_rows, dict):
            ever_maps = _ext_maps_for_dates(
                repo, ext_columns,
                {row.get("date") or result_date for row in strategy_ever_rows.values() if isinstance(row, dict)},
            )
            ever_rows = {
                symbol: _row_with_ext(row, _maps_for_date(ever_maps, row.get("date") or result_date), symbol=symbol)
                for symbol, row in strategy_ever_rows.items()
                if isinstance(row, dict)
            }

    selected_symbols = {
        str(row["symbol"])
        for row in raw_result.get("rows") or []
        if isinstance(row, dict) and row.get("symbol")
    }
    strategy_ids_by_symbol: dict[str, list[str]] = {symbol: [] for symbol in selected_symbols}
    for sid, cached_result in (cached.get("results") or {}).items():
        if not isinstance(cached_result, dict) or cached_result.get("as_of") != result["as_of"]:
            continue
        for row in cached_result.get("rows") or []:
            symbol = str(row.get("symbol")) if isinstance(row, dict) and row.get("symbol") else None
            if symbol in strategy_ids_by_symbol:
                strategy_ids_by_symbol[symbol].append(sid)

    return {
        "result": result,
        "today_ever_rows": ever_rows,
        "strategy_ids_by_symbol": strategy_ids_by_symbol,
        "updated_at": cached.get("updated_at"),
    }


@router.get("/market-snapshot")
def market_snapshot(request: Request):
    """最新全市场轻量行情快照，供板块/概念聚合分析使用。"""
    import polars as pl

    repo = request.app.state.repo
    svc = ScreenerService(repo)
    as_of = svc.latest_date()
    if not as_of:
        return {"as_of": None, "rows": []}

    df = svc._load_enriched_for_date(as_of)
    if df.is_empty():
        return {"as_of": str(as_of), "rows": []}

    if "close" in df.columns and "total_shares" in df.columns and "market_cap" not in df.columns:
        df = df.with_columns((pl.col("close") * pl.col("total_shares")).alias("market_cap"))
    if "close" in df.columns and "float_shares" in df.columns and "float_market_cap" not in df.columns:
        df = df.with_columns((pl.col("close") * pl.col("float_shares")).alias("float_market_cap"))

    cols = [
        "symbol", "name", "close", "change_pct", "amount", "volume",
        "turnover_rate", "vol_ratio_5d", "total_shares", "float_shares",
        "market_cap", "float_market_cap", "consecutive_limit_ups",
    ]
    df = df.select([c for c in cols if c in df.columns])
    rows = df.to_dicts()
    for r in rows:
        for k, v in list(r.items()):
            if isinstance(v, float) and not math.isfinite(v):
                r[k] = None

    return {"as_of": str(as_of), "rows": rows}


def _run_all_progressive(
    *,
    repo,
    engine,
    svc: ScreenerService,
    as_of,
    asset_type: str,
    timeframe: str,
    all_ids: list[str],
    params_map: dict,
    overrides_map: dict,
    first_return_s: float,
    t_total: float,
    ensure: bool = False,
    on_submit=None,
) -> dict:
    """run_all 渐进式执行: 快策略随响应先返回, 慢策略后台算完逐个落缓存。

    执行全程在单飞执行器里 (见 services/strategy_run_queue.py): 相同请求
    搭车现有执行, 不同请求排队; HTTP 侧只轮询状态快照到首返时限。
    """
    data_dir = repo.store.data_dir
    identity = screener_work.identity_for_inputs(repo, engine, asset_type, overrides_map)
    version = screener_work.source_version(repo, asset_type, timeframe, as_of)
    key = (asset_type, timeframe, str(as_of), tuple(sorted(all_ids)), identity)
    ordered_ids = strategy_run_queue.order_strategy_ids(
        all_ids, strategy_run_queue.load_run_timings(data_dir)
    )

    def job(handle: strategy_run_queue.StrategyRunHandle) -> None:
        screener_work.assert_current(repo, engine, asset_type, identity)
        context = svc.build_strategy_context(
            engine,
            as_of,
            ordered_ids,
            timeframe=timeframe,
            params_map=params_map,
            overrides_map=overrides_map,
        )
        # 逐策略 run_all 不会把矩阵回写 context.market → 每个矩阵策略都会重建
        # 全市场矩阵 (小服务器上单次数秒到十余秒)。这里按字段并集一次建好复用;
        # FakeEngine 等无该方法的实现跳过 (保持旧行为)。
        if getattr(context, "market", None) is None:
            build_matrix = getattr(engine, "build_shared_matrix", None)
            if callable(build_matrix):
                matrix = build_matrix(
                    context,
                    [(sid, engine.get(sid)) for sid in ordered_ids],
                    params_map,
                    overrides_map,
                )
                if matrix is not None:
                    context = replace(context, market=matrix)
        all_results: dict[str, dict] = {}
        elapsed_map: dict[str, float] = {}
        for sid in ordered_ids:
            t0 = time.perf_counter()
            # 逐策略隔离: 单个策略崩溃 (如自定义代码的数据类型错误) 只记
            # 错误跳过, 不让整批剩余策略陪葬 — 其余策略照常算完落缓存。
            try:
                def compute(sid=sid):
                    single = engine.run_all(
                        context, params_map=params_map, overrides_map=overrides_map,
                        strategy_ids=[sid], parallel=False,
                    )
                    result = single[sid]
                    return {"total": result.total, "as_of": str(as_of),
                            "rows": _safe(asdict(result)).get("rows", []),
                            "computed_at": int(time.time() * 1000)}

                payload = copy.deepcopy(screener_work.batch_results.run(
                    (identity, asset_type, timeframe, str(as_of), sid, version),
                    compute, ttl_s=6 if ensure else 0,
                ))
            except Exception as e:
                logger.warning("run_all: 策略 %s 执行失败, 跳过: %s", sid, e, exc_info=True)
                handle.fail_one(sid, str(e))
                continue
            screener_work.assert_current(repo, engine, asset_type, identity)
            payload["available_at"] = int(time.time() * 1000)
            if timeframe == "1d":
                w = _coverage_warnings(
                    svc, as_of, engine=engine, strategy_ids=[sid],
                    params_map=params_map, overrides_map=overrides_map,
                )
                if w:
                    payload["warnings"] = w
            all_results[sid] = payload
            elapsed_map[sid] = (time.perf_counter() - t0) * 1000
            # 逐策略增量落盘 (write_cache 同日按 sid 合并), 前端轮询即可逐个看到。
            # 分钟结果不落盘 (strategy_cache 为日线语义), 改经 handle 快照合入 summary
            if timeframe == "1d" and asset_type == "stock":
                try:
                    strategy_cache.write_cache(
                        data_dir, str(as_of), {sid: payload},
                        validate=lambda: screener_work.assert_current(repo, engine, asset_type, identity),
                        strict=True,
                    )
                except WorkBusyError:
                    raise
                except Exception:  # noqa: BLE001 -- failed publication must not report availability
                    logger.warning("run_all 渐进写入缓存失败: %s", sid, exc_info=True)
                    all_results.pop(sid, None)
                    handle.fail_one(sid, "策略结果暂时无法保存，请稍后重试")
                    continue
            handle.complete(sid, {k: v for k, v in payload.items() if k != "rows"})
        # 收尾: 与旧版口径一致的整体重写 + 耗时落盘供下次排序 (分钟不落盘)
        if all_results and timeframe == "1d" and asset_type == "stock":
            screener_work.assert_current(repo, engine, asset_type, identity)
            with contextlib.suppress(Exception):
                strategy_cache.write_cache(
                    data_dir, str(as_of), all_results,
                    validate=lambda: screener_work.assert_current(repo, engine, asset_type, identity),
                )
        strategy_run_queue.record_run_timings(data_dir, elapsed_map)

    handle = strategy_run_queue.MANAGER.get_or_submit(
        key, ordered_ids, job, reuse_completed_ms=6000 if ensure else 0, source_version=version, on_submit=on_submit,
    )
    deadline = time.perf_counter() + (min(first_return_s, 0.25) if ensure else first_return_s)
    snap = handle.snapshot()
    while not snap["done"] and time.perf_counter() < deadline:
        time.sleep(0.2)
        snap = handle.snapshot()

    done_results = snap["results"]
    if snap["error"] and not done_results:
        raise HTTPException(status_code=snap["error_status"], detail=snap["error"],
                            headers={"Retry-After": "3"} if snap["error_status"] == 503 else None)
    logger.info(
        "run_all: first return %.1fms (%d done, %d pending)",
        (time.perf_counter() - t_total) * 1000,
        len(done_results),
        len(snap["pending"]),
    )
    return {
        "as_of": str(as_of),
        "results": done_results,
        "pending": snap["pending"],
        "errors": snap["errors"],
        "complete": snap["done"] and not snap["error"],
        "error": snap["error"],
        "started_at": snap["started_at_ms"],
        "task_id": handle.id,
    }


@router.post("/run_all")
def run_all(request: Request, body: Optional[dict] = None):
    """批量运行指定策略；注册、路由和执行均由 StrategyEngine 负责。"""
    from datetime import date as date_type

    t_total = time.perf_counter()

    body = body or {}
    repo = request.app.state.repo
    asset_type = str(body.get("asset_type") or "stock")
    timeframe = str(body.get("timeframe") or "1d")
    svc = ScreenerService(repo, asset_type=asset_type)
    engine = getattr(request.app.state, "strategy_engine", None)
    if engine is None:
        raise HTTPException(status_code=503, detail="策略引擎未初始化")

    # 解析日期
    raw_date = body.get("as_of")
    if raw_date:
        # 与 /custom、/preset 的 `as_of: date` 同口径: 只收 ISO 日期字符串。
        # 非字符串原样透传会让 str(as_of) 把 "20260904" 之类写进 strategy_cache.json,
        # 与其它入口写的 "2026-09-04" 不是同一格式, 后续按 as_of 比对缓存永远失配。
        if not isinstance(raw_date, str):
            raise HTTPException(status_code=400, detail="as_of 必须是 YYYY-MM-DD 日期字符串")
        try:
            as_of = date_type.fromisoformat(raw_date)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"日期格式错误: {e}") from e
    else:
        as_of = _latest_run_date(svc, timeframe)
    if not as_of:
        return {"as_of": None, "results": {}}

    data_dir = request.app.state.repo.store.data_dir

    requested_ids = body.get("strategy_ids")
    skipped_unknown: list[str] = []
    if requested_ids and isinstance(requested_ids, list):
        all_ids = list(dict.fromkeys(str(sid) for sid in requested_ids))
        # 宽容降级: 策略池可能残留已不存在的策略 ID (如内置策略移除后的
        # 旧数据目录) —— 跳过未知项继续跑, 响应带回 skipped_unknown 供前端
        # 清池; 全部未知才整体 404 (避免空跑被当成成功)。
        skipped_unknown = [
            sid
            for sid in all_ids
            if not engine.has(sid) or engine.get(sid).meta.get("research_only")
        ]
        if skipped_unknown:
            if len(skipped_unknown) == len(all_ids):
                raise HTTPException(status_code=404, detail=f"unknown strategies: {skipped_unknown}")
            known = [sid for sid in all_ids if sid not in set(skipped_unknown)]
            logger.warning("run_all: 跳过 %d 个不存在/不可用的策略 ID: %s", len(skipped_unknown), skipped_unknown)
            all_ids = known
    else:
        all_ids = [
            meta["id"]
            for meta in engine.list_strategies()
            if not meta.get("research_only")
            and asset_type in meta.get("asset_types", ["stock"])
            and timeframe in meta.get("timeframes", ["1d"])
        ]

    if not all_ids:
        return {"as_of": str(as_of), "results": {}}

    # 批量预加载所有 override 配置
    t0 = time.perf_counter()
    all_overrides = strategy_config.list_overrides(data_dir)
    logger.info("run_all: list_overrides took %.1fms (%d overrides)", (time.perf_counter() - t0) * 1000, len(all_overrides))

    params_map = {
        sid: dict((all_overrides.get(sid) or {}).get("params") or {})
        for sid in all_ids
    }
    overrides_map = {sid: all_overrides.get(sid, {}) for sid in all_ids}

    # 渐进式返回 (页面首屏路径): 按历史耗时升序执行, 首返时限内算完的随响应
    # 返回, 慢策略转后台继续算并逐个写入策略缓存, 前端轮询 cached-summary 点亮。
    # 日线与分钟都启用: 分钟策略结果不落盘, 后台算完经 handle 快照合入
    # cached-summary (见 get_cached_summary) — 请求不再整段占用线程等计算。
    first_return_s = settings.strategy_run_all_first_return_s
    if body.get("summary_only") and first_return_s > 0:
        progressive = _run_all_progressive(
            repo=repo,
            engine=engine,
            svc=svc,
            as_of=as_of,
            asset_type=asset_type,
            timeframe=timeframe,
            all_ids=all_ids,
            params_map=params_map,
            overrides_map=overrides_map,
            first_return_s=first_return_s,
            t_total=t_total,
            ensure=body.get("ensure") is True,
            on_submit=lambda: _admit_submission(request),
        )
        if skipped_unknown:
            progressive["skipped_unknown"] = skipped_unknown
        return progressive

    identity = screener_work.identity_for_inputs(repo, engine, asset_type, overrides_map)
    version = screener_work.source_version(repo, asset_type, timeframe, as_of)

    def compute():
        _admit_submission(request)
        with strategy_run_queue.MANAGER.execution():
            context = svc.build_strategy_context(engine, as_of, all_ids, timeframe=timeframe,
                                                 params_map=params_map, overrides_map=overrides_map)
            result = engine.run_all(context, params_map=params_map, overrides_map=overrides_map, strategy_ids=all_ids)
            screener_work.assert_current(repo, engine, asset_type, identity)
            return result

    try:
        engine_results = screener_work.full_batch_work.run(
            (identity, asset_type, timeframe, str(as_of), tuple(sorted(all_ids)), version), compute,
            ttl_s=6 if body.get("ensure") is True else 0,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    results: dict[str, dict] = {}
    for sid, result in engine_results.items():
        safe_rows = _safe(asdict(result)).get("rows", [])
        results[sid] = {
            "total": result.total,
            "as_of": str(as_of),
            "rows": safe_rows,
        }
        if timeframe == "1d":
            w = _coverage_warnings(
                svc, as_of, engine=engine, strategy_ids=[sid],
                params_map=params_map, overrides_map=overrides_map,
            )
            if w:
                results[sid]["warnings"] = w

    elapsed = (time.perf_counter() - t_total) * 1000
    logger.info("run_all: total took %.1fms (%d strategies)", elapsed, len(all_ids))

    # 写入策略缓存 (供页面秒加载); 分钟周期结果不落盘 (日线语义缓存)
    if results and timeframe == "1d" and asset_type == "stock":
        try:
            strategy_cache.write_cache(data_dir, str(as_of), results,
                                       validate=lambda: screener_work.assert_current(repo, engine, asset_type, identity),
                                       strict=True)
        except WorkBusyError:
            raise
        except Exception as exc:  # Legacy full-detail callers still receive computed rows.
            if body.get("summary_only"):
                raise WorkBusyError("策略结果暂时无法保存，请稍后重试") from exc
            logger.warning("策略结果缓存写入失败", exc_info=True)

    if body.get("summary_only"):
        return {
            "as_of": str(as_of),
            "results": {
                sid: {"total": result["total"], "as_of": result["as_of"]}
                for sid, result in results.items()
            },
            "skipped_unknown": skipped_unknown,
        }

    # ext 投影取本次结果日分区 (与过滤同口径)
    ext_values = _load_ext_value_maps(repo, body.get("ext_columns"), as_of=str(as_of))
    return {
        "as_of": str(as_of),
        "results": _results_with_ext(results, ext_values),
        "skipped_unknown": skipped_unknown,
    }


@router.get("/limit-ladder")
def limit_ladder(
    request: Request,
    as_of: Optional[date] = None,
    direction: str = Query("up", description="up=涨停梯队 | down=跌停梯队"),
    ext_columns: Optional[str] = Query(None, description="逗号分隔: config_id.field_name"),
    include_pool: bool = Query(False, description="表格模式: 始终加载涨跌停池字段(涨停原因/封单额/开板次数等)"),
):
    """连板/连跌梯队 — 按连板数分组, 含三状态。
    返回: tiers = [{ boards, count, stocks: [{symbol,name,change_pct,status,...}] }]

    direction=up (默认):
      status: limit_up=涨停 | broken=炸板(摸板未封) | failed=断板(晋级失败)
    direction=down:
      status: limit_down=跌停 | recovery=翘板(跌停后回升,含收阳条件) | failed=止跌(昨日跌停今日未跌停也未翘板)

    ext_columns: 动态 JOIN 扩展数据, 如 "concept.concept,industry.industry"
    """
    import polars as pl

    is_down = direction == "down"

    # 按 direction 参数化字段映射
    if is_down:
        sig_col = "signal_limit_down"
        consec_col = "consecutive_limit_downs"
        broken_col = "signal_limit_down_recovery"
        status_main, status_broken, status_failed = "limit_down", "recovery", "failed"
    else:
        sig_col = "signal_limit_up"
        consec_col = "consecutive_limit_ups"
        broken_col = "signal_broken_limit_up"
        status_main, status_broken, status_failed = "limit_up", "broken", "failed"

    repo = request.app.state.repo
    svc = ScreenerService(repo)
    as_of = as_of or svc.latest_date()
    if not as_of:
        raise HTTPException(status_code=400, detail="无可用数据日期")

    df = svc._load_enriched_for_date(as_of)
    if df.is_empty():
        return {"as_of": str(as_of), "tiers": [], "counts": {"up": 0, "down": 0}}

    # 双方向涨跌停计数(不论当前 direction, 前端始终同时显示)
    count_up_raw = int(df.filter(pl.col("signal_limit_up").fill_null(False)).height) if "signal_limit_up" in df.columns else 0
    count_down_raw = int(df.filter(pl.col("signal_limit_down").fill_null(False)).height) if "signal_limit_down" in df.columns else 0

    # 双方向 sealed 修正: 减去各自的假涨停(假涨停已归炸板, 不计入涨停数)
    depth_svc_global = getattr(request.app.state, "depth_service", None)
    fake_up = 0
    fake_down = 0
    sealed_up_ready = False
    sealed_down_ready = False
    if depth_svc_global:
        up_map = depth_svc_global.get_sealed_map(as_of, is_down=False)
        down_map = depth_svc_global.get_sealed_map(as_of, is_down=True)
        sealed_up_ready = bool(up_map) and depth_svc_global.is_sealed_ready(as_of)
        sealed_down_ready = bool(down_map) and depth_svc_global.is_sealed_ready(as_of)
        if up_map:
            fake_up = sum(1 for v in up_map.values() if v.get("sealed") is False)
        if down_map:
            fake_down = sum(1 for v in down_map.values() if v.get("sealed") is False)
    count_up = count_up_raw - fake_up if sealed_up_ready else count_up_raw
    count_down = count_down_raw - fake_down if sealed_down_ready else count_down_raw

    # 双方向 sealed 明细(供前端弹窗同时显示涨跌停)
    def _count_sealed(m: dict, ready: bool):
        if not m or not ready:
            return {"real": 0, "fake": 0, "pending": 0}
        real = sum(1 for v in m.values() if v.get("sealed") is True)
        fake = sum(1 for v in m.values() if v.get("sealed") is False)
        pending = sum(1 for v in m.values() if v.get("sealed") is None)
        return {"real": real, "fake": fake, "pending": pending}
    sealed_counts_up = _count_sealed(up_map, sealed_up_ready)
    sealed_counts_down = _count_sealed(down_map, sealed_down_ready)

    # 加载前一日的 prev consecutive_limit_ups/downs
    # 窄读: 仅取前一交易日的 [symbol, consec_col] 两列 (存储列, 直接谓词下推读 parquet),
    # 替代旧的 range(1,10) 循环逐日 _load_enriched_for_date 全量指标重算 (最坏 9× 全市场重算)。
    prev_consec: pl.DataFrame = svc.load_prior_consecutive(as_of, consec_col)

    if not prev_consec.is_empty():
        df = df.join(prev_consec, on="symbol", how="left")
    else:
        df = df.with_columns(pl.lit(0).cast(pl.UInt32).alias("prev_consec"))

    # 表达式
    is_limit = pl.col(sig_col).fill_null(False) if sig_col in df.columns else pl.lit(False)
    is_broken = pl.col(broken_col).fill_null(False) if broken_col in df.columns else pl.lit(False)
    consec = pl.col(consec_col).fill_null(0) if consec_col in df.columns else pl.lit(0)
    prev_c = pl.col("prev_consec").fill_null(0)

    # 计算 status + boards (结构涨跌停对称, 仅字段与字面量不同)
    is_failed = ~is_limit & ~is_broken & (prev_c > 0)
    df = df.with_columns([
        pl.when(is_limit).then(pl.lit(status_main))
        .when(is_broken).then(pl.lit(status_broken))
        .when(is_failed).then(pl.lit(status_failed))
        .otherwise(None).alias("status"),
        pl.when(is_limit).then(consec)
        .when(is_broken | is_failed).then(prev_c + 1)
        .otherwise(0).cast(pl.UInt32).alias("boards"),
    ])

    df = df.filter(pl.col("status").is_not_null() & (pl.col("boards") > 0))

    # ── 五档 sealed 叠加(独立旁路, 不改 signal_limit_up) ──
    # 假涨停(收盘价=涨停价但卖一有量)从 limit 降级为 broken(归炸板视图)
    # 真涨停保留 + 附封单量; sealed=null(待确认/降级)保持原状
    depth_svc = getattr(request.app.state, "depth_service", None)
    sealed_ready = False
    sealed_age: float | None = None
    if depth_svc:
        # 复用上方双方向计数已读取的 sealed map: 同一请求、同一 as_of、同一对象,
        # 不再第三次读取 (内存路径含全量浅拷贝, parquet 路径含整文件读)。
        sealed_map = down_map if is_down else up_map
        sealed_ready = bool(sealed_map) and depth_svc.is_sealed_ready(as_of)
        sealed_age = depth_svc.get_sealed_age(as_of) if sealed_ready else None

        if sealed_map:
            # 构建 sealed 列(symbol → sealed bool, vol)
            sym_sealed = {s: v.get("sealed") for s, v in sealed_map.items()}
            sym_vol = {s: v.get("vol") for s, v in sealed_map.items()}

            # JOIN sealed: 对每只 status=main 的票, 看 sealed 值
            sealed_rows = pl.DataFrame({
                "symbol": list(sym_sealed.keys()),
                "_sealed": list(sym_sealed.values()),
                "_sealed_vol": list(sym_vol.values()),
            }) if sym_sealed else pl.DataFrame()

            if not sealed_rows.is_empty():
                df = df.join(sealed_rows, on="symbol", how="left")
                # 假涨停(main 状态但 sealed=False)→ 降级为 broken
                df = df.with_columns(
                    pl.when(
                        (pl.col("status") == status_main)
                        & pl.col("_sealed").is_not_null()
                        & (pl.col("_sealed") == False)  # noqa: E712
                    ).then(pl.lit(status_broken))
                    .otherwise(pl.col("status")).alias("status"),
                    # sealed_status: real/fake/pending/null
                    pl.when(
                        (pl.col("status") == status_main)
                        & (pl.col("_sealed") == True)  # noqa: E712
                    ).then(pl.lit("real"))
                    .when(
                        (pl.col("_sealed") == False)  # noqa: E712
                    ).then(pl.lit("fake"))
                    .when(
                        (pl.col("status") == status_main)
                        & pl.col("_sealed").is_null()
                    ).then(pl.lit("pending"))
                    .otherwise(None).alias("sealed_status"),
                    pl.col("_sealed_vol").alias("sealed_vol"),
                ).drop(["_sealed", "_sealed_vol"])
            else:
                df = df.with_columns(
                    pl.lit(None).alias("sealed_status"),
                    pl.lit(None).alias("sealed_vol"),
                )
        else:
            df = df.with_columns(
                pl.lit(None).alias("sealed_status"),
                pl.lit(None).alias("sealed_vol"),
            )
    else:
        df = df.with_columns(
            pl.lit(None).alias("sealed_status"),
            pl.lit(None).alias("sealed_vol"),
        )

    df = df.with_columns(_one_word_limit_expr(status_main, df.columns).alias("is_one_word"))

    # 首次触及涨跌停时间 (分钟K回推, 失败静默留空)
    first_times = _first_limit_times(repo, df, as_of, is_down, status_main, status_broken)
    if first_times.is_empty():
        df = df.with_columns(
            pl.lit(None).alias("first_limit_time"),
            pl.lit(None).alias("last_limit_time"),
        )
    else:
        df = df.join(first_times, on="symbol", how="left")

    # 动态 JOIN 扩展数据
    ext_specs = _parse_ext_columns(ext_columns) if ext_columns else []
    ext_col_names: list[str] = []
    if ext_specs:
        db = repo.store.db
        data_dir = repo.store.data_dir
        from app.api.ext_data import _read_ext_dataframe
        from app.services.ext_data import ExtConfigStore, collapse_ext_rows_at

        ext_store = ExtConfigStore(data_dir)
        configs = {c.id: c for c in ext_store.load_all()}

        def _dedup_ext(
            frame: pl.DataFrame, field: str, out_col: str,
            at: str | None, time_field: str | None,
        ) -> pl.DataFrame | None:
            """(symbol, 字段) 两列收敛为每标的一行; @时刻取该时刻或之前最近一盘
            (与 _load_ext_value_maps 同口径), 缺列时返回 None。"""
            if frame.is_empty() or "symbol" not in frame.columns or field not in frame.columns:
                return None
            # 收敛在 select 之前: 时间列被裁掉后 collapse 会静默回退末行
            return (
                collapse_ext_rows_at(frame, at, time_field)
                .select(["symbol", field])
                .rename({field: out_col})
            )

        for config_id, field_name, at in ext_specs:
            view_name = f"ext_{config_id}"
            ext_col_name = f"{config_id}__{field_name}"
            try:
                # 扩展时序数据必须只取最新分区; 否则一个 symbol 会按历史分区数被 JOIN 放大
                # (ext_{id} 视图覆盖 timeseries/**), 与自选列表同口径。
                cfg = configs.get(config_id)
                if cfg:
                    ext_df, _ = _read_ext_dataframe(cfg, data_dir)
                else:
                    ext_df = pl.from_arrow(db.query(
                        f"SELECT symbol, {quote_ident(field_name)} FROM {view_name}"
                    ).arrow())
                time_field = cfg.pull.time_field if cfg and cfg.pull else None
                joined = _dedup_ext(ext_df, field_name, ext_col_name, at, time_field)
                if joined is not None:
                    df = df.join(joined, on="symbol", how="left")
                    ext_col_names.append(ext_col_name)
            except Exception:
                cfg = configs.get(config_id)
                if cfg:
                    try:
                        ext_df, _ = _read_ext_dataframe(cfg, data_dir)
                        time_field = cfg.pull.time_field if cfg.pull else None
                        joined = _dedup_ext(ext_df, field_name, ext_col_name, at, time_field)
                        if joined is not None:
                            df = df.join(joined, on="symbol", how="left")
                            ext_col_names.append(ext_col_name)
                    except Exception:
                        pass

    # 涨停概念分组: 读取 ext_limit_up_concept 扩展数据, 按 symbol 聚合 concept 为数组
    # 供前端"按概念分组"功能使用 (limit_up_concepts 字段)
    # 注意: 概念分组按天变化, 必须读取 as_of 对应日期的分区, 而非最新分区
    limit_up_concepts_map: dict[str, list[str]] = {}
    # 概念级异动原因 (同概念各行一致, 取首个非空) — 前端概念分组头展示
    concept_reasons: dict[str, str] = {}
    # 涨停类型权威值 (ext reason 字段: 「T字涨停||放量涨停」等), 按 symbol 取首个非空
    symbol_limit_type: dict[str, str] = {}
    try:
        from app.api.ext_data import _read_ext_dataframe
        from app.services.ext_data import ExtConfigStore

        ext_store = ExtConfigStore(repo.store.data_dir)
        limit_up_cfg = ext_store.get("ext_limit_up_concept")
        if limit_up_cfg:
            # 按查询日期读取对应分区 (timeseries 模式); 若该日无数据则返回空
            ext_df, _ = _read_ext_dataframe(
                limit_up_cfg, repo.store.data_dir, snapshot_date=str(as_of)
            )
            if not ext_df.is_empty() and "symbol" in ext_df.columns and "concept" in ext_df.columns:
                extra_cols = [c for c in ("reason", "abnormal_reason") if c in ext_df.columns]
                for row in ext_df.select(["symbol", "concept", *extra_cols]).iter_rows(named=True):
                    symbol = str(row.get("symbol") or "").strip()
                    concept = str(row.get("concept") or "").strip()
                    if not symbol or not concept:
                        continue
                    concepts = limit_up_concepts_map.setdefault(symbol, [])
                    if concept not in concepts:
                        concepts.append(concept)
                    if "reason" in row:
                        lt = str(row.get("reason") or "").strip()
                        if lt and symbol not in symbol_limit_type:
                            symbol_limit_type[symbol] = lt
                    if "abnormal_reason" in row:
                        ar = str(row.get("abnormal_reason") or "").strip()
                        if ar and concept not in concept_reasons:
                            concept_reasons[concept] = ar
    except Exception:
        pass  # 扩展数据不可用时静默跳过, 不影响梯队主功能

    # 流通市值 = close × float_shares (表格模式列; float_shares 来自 instruments JOIN)
    if "close" in df.columns and "float_shares" in df.columns and "float_market_cap" not in df.columns:
        df = df.with_columns(
            pl.when(pl.col("float_shares") > 0)
            .then(pl.col("close") * pl.col("float_shares"))
            .otherwise(None)
            .alias("float_market_cap")
        )

    # 选择输出列
    cols = ["symbol", "name", "close", "change_pct", "boards", "status", consec_col,
            "sealed_status", "sealed_vol", "is_one_word",
            "first_limit_time", "last_limit_time",
            "amount", "turnover_rate", "float_market_cap", "vol_ratio_5d"] + ext_col_names
    df = df.select([c for c in cols if c in df.columns])
    # 排序: boards 降序, status 按主状态→炸/翘→断/止
    status_order = pl.when(pl.col("status") == status_main).then(0)
    status_order = status_order.when(pl.col("status") == status_broken).then(1)
    status_order = status_order.otherwise(2).alias("_status_order")
    df = df.with_columns(status_order).sort(["boards", "_status_order"], descending=[True, False]).drop("_status_order")

    rows = df.to_dicts()
    for r in rows:
        for k, v in list(r.items()):
            if isinstance(v, float) and not math.isfinite(v):
                r[k] = None
        # 注入涨停概念分组数据 (供前端"按概念分组"功能使用)
        symbol = r.get("symbol")
        if symbol and symbol in limit_up_concepts_map:
            r["limit_up_concepts"] = limit_up_concepts_map[symbol]
        if symbol and symbol in symbol_limit_type:
            r["limit_type"] = symbol_limit_type[symbol]

    # 涨停/跌停统计 (表格模式): 首末命中日间交易日数 + 命中次数 (X天Y板)
    # 仅 include_pool 请求计算, 图表模式不付这份窄读开销
    if include_pool:
        ladder_symbols = [str(r.get("symbol")) for r in rows if r.get("symbol")]
        today_hits = {
            str(r.get("symbol")) for r in rows if r.get("symbol") and r.get("status") == status_main
        }
        hit_stats = svc.load_limit_hit_stats(as_of, consec_col, ladder_symbols, today_hits)
        for r in rows:
            sym = r.get("symbol")
            if not sym:
                continue
            stat = hit_stats.get(sym)
            r["limit_hit_count"] = stat["days"] if stat else None
            r["limit_hit_boards"] = stat["boards"] if stat else None

    # ── fuyao 涨跌停池兜底 (depth5 sealed 未就绪时才拉取, 避免热路径远程调用;
    #    表格模式 include_pool=true 时始终加载, 透传涨停原因/封单额/开板次数) ──
    pool_state = None
    if not sealed_ready or include_pool:
        pool_payload = _load_limit_pool(repo.store.data_dir, as_of)
        if pool_payload is not None:
            pool_state = {
                "state": pool_payload.get("state"),
                "trade_date": pool_payload.get("trade_date"),
            }
            _apply_limit_pool_overlay(rows, pool_payload, is_down, status_main, status_broken)

    # 按 boards 分组
    tiers: dict[int, list] = {}
    for r in rows:
        n = int(r.get("boards") or 0)
        tiers.setdefault(n, []).append(r)

    tier_list = [
        {"boards": n, "count": len(stocks), "stocks": stocks}
        for n, stocks in sorted(tiers.items(), key=lambda x: -x[0])
    ]

    return {
        "as_of": str(as_of),
        "tiers": tier_list,
        "counts": {"up": count_up, "down": count_down},
        "counts_raw": {"up": count_up_raw, "down": count_down_raw},
        "sealed_ready": sealed_ready,
        "sealed_age": round(sealed_age, 0) if sealed_age is not None else None,
        "sealed_counts": {
            "real": sum(1 for t in tier_list for s in t.get("stocks", []) if s.get("sealed_status") == "real"),
            "fake": sum(1 for t in tier_list for s in t.get("stocks", []) if s.get("sealed_status") == "fake"),
            "pending": sum(1 for t in tier_list for s in t.get("stocks", []) if s.get("sealed_status") == "pending"),
        },
        "sealed_counts_up": sealed_counts_up,
        "sealed_counts_down": sealed_counts_down,
        "limit_pool": pool_state,
        # 概念分组头展示的异动原因: {concept: abnormal_reason}
        "concept_reasons": concept_reasons,
    }


@router.get("/limit-ladder/compare")
def limit_ladder_compare(request: Request, as_of: Optional[date] = None):
    """昨日涨停 → 今日晋级 对比 (连板晋级率视图, 仅涨停方向)。

    昨日涨停集合: 前一交易日 enriched 分区 consecutive_limit_ups>0
      (与 signal_limit_up 同口径: raw_close>=limit_up_price 收盘涨停)。
    今日晋级: 当日 signal_limit_up 且 consecutive_limit_ups == 昨日板数+1。
    昨日涨跌幅由相邻两日分区 raw_close 窄读推算; 今日字段取自当日 enriched。
    """
    import polars as pl

    repo = request.app.state.repo
    svc = ScreenerService(repo)
    as_of = as_of or svc.latest_date()
    empty = {"as_of": str(as_of) if as_of else None, "prev_date": None,
             "prev_total": 0, "advance_total": 0, "advance_rate": None,
             "broken_total": 0, "broken_rate": None, "rows": []}
    if not as_of:
        raise HTTPException(status_code=400, detail="无可用数据日期")

    prior = svc._prior_partition_dates(as_of, 2)
    if not prior:
        return empty
    prev_date, prev2_date = prior[0], (prior[1] if len(prior) > 1 else None)

    enriched_dir = repo.store.data_dir / svc._enriched_dirname
    prev_parquet = enriched_dir / f"date={prev_date.isoformat()}" / "part.parquet"
    if not prev_parquet.exists():
        return {**empty, "as_of": str(as_of)}

    try:
        prev_lf = pl.scan_parquet(prev_parquet, glob=False)
        pcols = prev_lf.collect_schema().names()
        need = [c for c in ("symbol", "consecutive_limit_ups", "raw_close", "close", "turnover_rate") if c in pcols]
        prev_df = (
            prev_lf.select(need)
            .filter(pl.col("consecutive_limit_ups").fill_null(0) > 0)
            .collect()
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("limit-ladder compare prev read failed: %s", e)
        return {**empty, "as_of": str(as_of)}

    if prev_df.is_empty():
        return {**empty, "as_of": str(as_of), "prev_date": str(prev_date)}

    # 昨日涨跌幅: raw_close / 前一交易日 raw_close - 1 (窄读前前日分区)
    prev2_close: dict[str, float] = {}
    if prev2_date is not None:
        p2 = enriched_dir / f"date={prev2_date.isoformat()}" / "part.parquet"
        if p2.exists():
            try:
                df2 = (
                    pl.scan_parquet(p2, glob=False)
                    .select("symbol", "raw_close")
                    .collect()
                )
                prev2_close = {
                    str(s): float(c) for s, c in df2.iter_rows()
                    if c is not None and float(c) > 0
                }
            except Exception as e:  # noqa: BLE001
                logger.warning("limit-ladder compare prev2 read failed: %s", e)

    prev_map: dict[str, dict] = {}
    for row in prev_df.iter_rows(named=True):
        sym = str(row.get("symbol") or "").strip()
        if not sym:
            continue
        boards = int(row.get("consecutive_limit_ups") or 0)
        raw_close = row.get("raw_close")
        base = prev2_close.get(sym)
        chg = (float(raw_close) / base - 1.0) if raw_close and base else None
        prev_map[sym] = {
            "symbol": sym, "boards": boards, "change_pct": chg,
            "close": row.get("close"),
            "turnover_rate": row.get("turnover_rate"),
        }

    # 名称: instruments 兜底 (今日 enriched 也有 name, 但 prev 股可能今日停牌)
    name_map: dict[str, str] = {}
    try:
        inst = repo.get_instruments_asset("stock")
        if not inst.is_empty() and "name" in inst.columns:
            name_map = {
                str(s): str(n) for s, n in inst.select("symbol", "name").iter_rows()
                if s and n
            }
    except Exception:  # noqa: BLE001
        pass
    for info in prev_map.values():
        info["name"] = name_map.get(info["symbol"])

    # 涨停池: 涨停时间/涨停原因 (历史日优先本地缓存, 缺失时远程补拉并落盘;
    # 池不可用时对应字段为 null, 不影响对比主流程)
    pool_today = _load_limit_pool(repo.store.data_dir, as_of)
    pool_prev = _load_limit_pool(repo.store.data_dir, prev_date)

    def _pool_extra(payload, sym: str) -> dict:
        if not payload:
            return {}
        # 涨停池优先; 炸板回封股只在 break 池 (无 limit_up_reason, 以炸板回封标注)
        item = (payload.get("up") or {}).get(sym)
        from_break = False
        if not isinstance(item, dict):
            item = (payload.get("break") or {}).get(sym)
            from_break = isinstance(item, dict)
        if not isinstance(item, dict):
            return {}
        t = item.get("limit_up_time") or item.get("first_seal_time")
        r = item.get("limit_up_reason")
        if not r and from_break:
            ot = item.get("open_times")
            r = "炸板回封" + (f"·开板{int(ot)}次" if isinstance(ot, (int, float)) and ot else "")
        return {
            "limit_time": str(t).strip() if t else None,
            "limit_reason": str(r).strip() if r else None,
        }

    # 今日全量信息 (prev_map 内股票): 涨跌幅/换手率取今日值, 昨日值仅兜底;
    # signal_broken_limit_up 标记今日炸板 (昨日涨停股今日摸板未封)
    today_info: dict[str, dict] = {}
    df_today = svc._load_enriched_for_date(as_of)
    if not df_today.is_empty() and "symbol" in df_today.columns:
        tcols = [c for c in ("symbol", "consecutive_limit_ups", "change_pct", "name",
                             "close", "turnover_rate", "signal_limit_up", "signal_broken_limit_up")
                 if c in df_today.columns]
        sub_all = df_today.filter(pl.col("symbol").is_in(list(prev_map.keys())))
        for row in sub_all.select(tcols).iter_rows(named=True):
            sym = str(row.get("symbol") or "")
            if sym:
                today_info[sym] = row

    # 今日晋级: signal_limit_up 且连板数>0 (curr 板数即今日板数)
    curr_by_boards: dict[int, list[dict]] = {}
    for sym, t in today_info.items():
        if not t.get("signal_limit_up"):
            continue
        boards = int(t.get("consecutive_limit_ups") or 0)
        if boards <= 0:
            continue
        nm = t.get("name")
        curr_by_boards.setdefault(boards, []).append({
            "symbol": sym,
            "name": str(nm) if nm else name_map.get(sym),
            "close": t.get("close"),
            "change_pct": t.get("change_pct"),
            "turnover_rate": t.get("turnover_rate"),
            **_pool_extra(pool_today, sym),
        })

    # 组装行: 昨日板数 b → 今日板数 b+1; 按昨日板数降序 (高板在上)
    # 昨日股的涨跌幅/换手率显示今日值 (停牌无今日数据时回退昨日值);
    # broken = 今日炸板标记, 供炸板率统计
    prev_by_boards: dict[int, list[dict]] = {}
    for sym, info in prev_map.items():
        t = today_info.get(sym) or {}
        prev_by_boards.setdefault(info["boards"], []).append({
            "symbol": sym,
            "name": info["name"] or (str(t["name"]) if t.get("name") else None),
            "close": t.get("close") if t.get("close") is not None else info.get("close"),
            "change_pct": t.get("change_pct") if t.get("change_pct") is not None else info["change_pct"],
            "turnover_rate": t.get("turnover_rate") if t.get("turnover_rate") is not None else info.get("turnover_rate"),
            "broken": bool(t.get("signal_broken_limit_up")),
            **_pool_extra(pool_prev, sym),
        })

    # 组内按涨停时间升序 (缺失排最后), 次级按涨跌幅降序
    def _time_key(s: dict):
        lt = s.get("limit_time")
        return (lt is None, lt or "", -(s.get("change_pct") or 0))

    for lst in curr_by_boards.values():
        lst.sort(key=_time_key)
    for lst in prev_by_boards.values():
        lst.sort(key=_time_key)

    rows = []
    for b in sorted(prev_by_boards, reverse=True):
        prev_stocks = prev_by_boards[b]
        curr_stocks = curr_by_boards.get(b + 1, [])
        broken_n = sum(1 for s in prev_stocks if s.get("broken"))
        rows.append({
            "prev_boards": b,
            "prev_count": len(prev_stocks),
            "prev": prev_stocks,
            "curr_boards": b + 1,
            "curr_count": len(curr_stocks),
            "curr": curr_stocks,
            "rate": (len(curr_stocks) / len(prev_stocks)) if prev_stocks else None,
            "broken_count": broken_n,
            "broken_rate": (broken_n / len(prev_stocks)) if prev_stocks else None,
        })

    prev_total = len(prev_map)
    # 晋级总数 = 各昨日板数层对应今日板数+1 层的股票数 (curr 已按 prev_map 过滤)
    advance_total = sum(len(curr_by_boards.get(b + 1, [])) for b in prev_by_boards)
    broken_total = sum(r["broken_count"] for r in rows)

    def _f(x):
        return float(x) if isinstance(x, (int, float)) and math.isfinite(x) else None

    for r in rows:
        for key in ("prev", "curr"):
            for s in r[key]:
                s["close"] = _f(s.get("close"))
                s["change_pct"] = _f(s.get("change_pct"))
                s["turnover_rate"] = _f(s.get("turnover_rate"))

    return {
        "as_of": str(as_of),
        "prev_date": str(prev_date),
        "prev_total": prev_total,
        "advance_total": advance_total,
        "advance_rate": (advance_total / prev_total) if prev_total else None,
        "broken_total": broken_total,
        "broken_rate": (broken_total / prev_total) if prev_total else None,
        "rows": rows,
    }


@router.get("/concept-leader")
def concept_leader(
    request: Request,
    as_of: date | None = None,
    window_days: int = Query(30, ge=1, le=250, description="统计范围: 最近 N 个交易日"),
    recent_days: int = Query(3, ge=1, le=60, description="特殊分组: 最近连续 N 个交易日都出现的概念"),
    leader_days: int = Query(5, ge=1, le=60, description="进入总龙头的连续涨停天数"),
    top_n: int = Query(10, ge=1, le=50, description="按出现天数展示前 N 个概念分组"),
    mappings: str | None = Query(
        None,
        description='分组名称映射 JSON: [{"from":"A","to":"B","start_date":"YYYY-MM-DD","end_date":"YYYY-MM-DD"}]',
    ),
    exclude_concepts: str | None = Query(None, description="过滤概念分组 JSON 数组: [\"其他概念\"]"),
    stock_mappings: str | None = Query(
        None,
        description='标的分组映射 JSON: [{"symbol":"000555.SZ","to":"量子科技","start_date":"YYYY-MM-DD","end_date":"YYYY-MM-DD"}]',
    ),
):
    """概念龙头: 总龙头 + 概念分组标签页 + 窗口内每日涨停/涨跌幅矩阵。"""
    from app.services.concept_leader import (
        ConceptLeaderService,
        parse_concept_mappings,
        parse_excluded_concepts,
        parse_stock_mappings,
    )

    try:
        rules = parse_concept_mappings(mappings)
        excluded = parse_excluded_concepts(exclude_concepts)
        stock_rules = parse_stock_mappings(stock_mappings)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    svc = ConceptLeaderService(request.app.state.repo)
    target_as_of = as_of or svc.latest_date()
    if not target_as_of:
        raise HTTPException(status_code=400, detail="无可用数据日期")
    return svc.build(
        target_as_of,
        window_days=window_days,
        leader_days=leader_days,
        top_n=top_n,
        mappings=rules,
        excluded_concepts=excluded,
        stock_mappings=stock_rules,
        recent_days=recent_days,
    )


@router.get("/concept-leader/config")
def concept_leader_config_get(request: Request):
    """读取概念龙头配置 (统计范围/过滤条件/过滤概念/分组与标的映射)。"""
    from app.services import concept_leader_config

    data_dir = request.app.state.repo.store.data_dir
    config, exists = concept_leader_config.load(data_dir)
    return {"exists": exists, "config": config}


@router.put("/concept-leader/config")
def concept_leader_config_put(request: Request, payload: dict[str, Any] = Body(...)):
    """保存概念龙头配置 (原子写 data/user_data/concept_leader_config.json)。"""
    from app.services import concept_leader_config

    data_dir = request.app.state.repo.store.data_dir
    try:
        config = concept_leader_config.save(data_dir, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"exists": True, "config": config}


@router.get("/concept-leader/cycle-config")
def concept_leader_cycle_config_get(request: Request):
    """读取情绪周期配置 (各分组模式/手动阶段/算法阈值/隐藏杂毛开关)。"""
    from app.services import concept_leader_config

    data_dir = request.app.state.repo.store.data_dir
    config, exists = concept_leader_config.load_cycle(data_dir)
    return {"exists": exists, "config": config}


@router.put("/concept-leader/cycle-config")
def concept_leader_cycle_config_put(request: Request, payload: dict[str, Any] = Body(...)):
    """保存情绪周期配置 (原子写 data/user_data/concept_leader_cycle_config.json)。"""
    from app.services import concept_leader_config

    data_dir = request.app.state.repo.store.data_dir
    try:
        config = concept_leader_config.save_cycle(data_dir, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"exists": True, "config": config}


def _concept_leader_params(
    *,
    tab_key: str | None,
    window_days: int,
    recent_days: int,
    leader_days: int,
    top_n: int,
    mappings: str | None,
    exclude_concepts: str | None,
    stock_mappings: str | None = None,
):
    """概念龙头 AI 分析的公共参数解析; 非法输入 fail-closed 抛 400。"""
    from app.services.concept_leader import (
        parse_concept_mappings,
        parse_excluded_concepts,
        parse_stock_mappings,
    )

    if not tab_key or not tab_key.strip():
        raise HTTPException(status_code=400, detail="tab_key 不能为空")
    try:
        rules = parse_concept_mappings(mappings)
        excluded = parse_excluded_concepts(exclude_concepts)
        stock_rules = parse_stock_mappings(stock_mappings)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "tab_key": tab_key.strip(),
        "window_days": window_days,
        "recent_days": recent_days,
        "leader_days": leader_days,
        "top_n": top_n,
        "mappings": rules,
        "excluded_concepts": excluded,
        "stock_mappings": stock_rules,
    }


@router.get("/concept-leader/ai-analysis")
def concept_leader_ai_analysis_get(
    request: Request,
    tab_key: str = Query(..., min_length=1, description="当前 tab key, 如 leader / concept:xxx"),
    window_days: int = Query(30, ge=1, le=250),
    recent_days: int = Query(3, ge=1, le=60),
    leader_days: int = Query(5, ge=1, le=60),
    top_n: int = Query(10, ge=1, le=50),
    mappings: str | None = Query(None),
    exclude_concepts: str | None = Query(None),
    stock_mappings: str | None = Query(None),
):
    """读取本地缓存的概念龙头 AI 分析; 无缓存返回 found=false。

    缓存按 (tab_key + 统计参数指纹) 分文件存储, window_end 为统计窗口
    结束日基线; 是否过期由前端对比当前 as_of 判断。
    """
    from app.services import concept_leader_ai

    params = _concept_leader_params(
        tab_key=tab_key,
        window_days=window_days,
        recent_days=recent_days,
        leader_days=leader_days,
        top_n=top_n,
        mappings=mappings,
        exclude_concepts=exclude_concepts,
        stock_mappings=stock_mappings,
    )
    fp = concept_leader_ai._params_fingerprint(
        params["tab_key"],
        params["window_days"],
        params["recent_days"],
        params["leader_days"],
        params["top_n"],
        params["mappings"],
        params["excluded_concepts"],
        params["stock_mappings"],
    )
    record = concept_leader_ai.load_analysis(request.app.state.repo.store.data_dir, fp)
    if record is None:
        return {"found": False}
    return {
        "found": True,
        "content": record.get("content"),
        "window_end": record.get("window_end"),
        "window_start": record.get("window_start"),
        "generated_at": record.get("generated_at"),
        "tab_label": record.get("tab_label"),
    }


class ConceptLeaderAiRequest(BaseModel):
    """AI 梯队分析请求: 与 concept-leader 查询同一套统计参数 + tab_key。"""

    tab_key: str
    window_days: int = 30
    recent_days: int = 3
    leader_days: int = 5
    top_n: int = 10
    mappings: list[dict[str, Any]] | None = None
    exclude_concepts: list[str] | None = None
    stock_mappings: list[dict[str, Any]] | None = None


@router.post("/concept-leader/ai-analysis")
async def concept_leader_ai_analysis_post(request: Request, req: ConceptLeaderAiRequest):
    """AI 梯队分析 — NDJSON 流式返回, 完成后写入本地缓存。

    协议同轮动分析: meta / delta / error / done。
    """
    import json as _json

    from fastapi.responses import StreamingResponse

    from app.services import concept_leader_ai
    from app.services.concept_leader import (
        parse_concept_mappings,
        parse_excluded_concepts,
        parse_stock_mappings,
    )
    from app.services.ndjson_heartbeat import with_heartbeat

    if not req.tab_key or not req.tab_key.strip():
        raise HTTPException(status_code=400, detail="tab_key 不能为空")
    window_days = max(1, min(250, req.window_days))
    recent_days = max(1, min(60, req.recent_days))
    leader_days = max(1, min(60, req.leader_days))
    top_n = max(1, min(50, req.top_n))

    # POST 体使用结构化 JSON, 序列化后复用与 GET 一致的 fail-closed 解析
    try:
        mappings = parse_concept_mappings(
            _json.dumps(req.mappings, ensure_ascii=False) if req.mappings else None
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        excluded = parse_excluded_concepts(
            _json.dumps(req.exclude_concepts, ensure_ascii=False)
            if req.exclude_concepts
            else None
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        stock_rules = parse_stock_mappings(
            _json.dumps(req.stock_mappings, ensure_ascii=False)
            if req.stock_mappings
            else None
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    repo = request.app.state.repo
    quote_service = getattr(request.app.state, "quote_service", None)
    depth_service = getattr(request.app.state, "depth_service", None)

    async def stream_gen():
        async for chunk in with_heartbeat(
            concept_leader_ai.analyze_stream(
                repo,
                tab_key=req.tab_key.strip(),
                window_days=window_days,
                recent_days=recent_days,
                leader_days=leader_days,
                top_n=top_n,
                mappings=mappings,
                excluded_concepts=excluded,
                stock_mappings=stock_rules,
                quote_service=quote_service,
                depth_service=depth_service,
            ),
        ):
            yield chunk + "\n"

    return StreamingResponse(
        stream_gen(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _cycle_params_dict(
    cycle_window: int,
    leader_min_boards: int,
    relay_min_boards: int,
    oscillation_days: int,
    down_streak: int,
    fade_limit_downs: int,
    divergence_min_breaks: int = 3,
    divergence_min_downs: int = 3,
    fade_member_ratio: float = 0.15,
    divergence_break_ratio: float = 0.5,
    divergence_down_ratio: float = 0.05,
    trend_mcap: float = 100e8,
    trend_min_boards: int = 5,
    aux_count: int = 2,
    aux_min_ret: float = 0.25,
    follow_days: int = 5,
    ice_point_downs: int = 5,
    climax_ratio: float = 0.5,
    climax_ups: int = 7,
    extreme_ups: int = 15,
    yizi_min: int = 3,
    fade_neg_days: int = 2,
    osc_climax_ups: int = 7,
    drive_min_ups: int = 3,
) -> dict[str, Any]:
    return {
        "cycle_window": max(1, min(30, cycle_window)),
        "leader_min_boards": max(1, min(10, leader_min_boards)),
        "relay_min_boards": max(1, min(10, relay_min_boards)),
        "drive_min_ups": max(1, min(20, drive_min_ups)),
        "oscillation_days": max(1, min(30, oscillation_days)),
        "down_streak": max(1, min(10, down_streak)),
        "fade_limit_downs": max(1, min(20, fade_limit_downs)),
        "divergence_min_breaks": max(1, min(50, divergence_min_breaks)),
        "divergence_min_downs": max(1, min(20, divergence_min_downs)),
        "fade_member_ratio": max(0.0, min(1.0, fade_member_ratio)),
        "divergence_break_ratio": max(0.0, min(1.0, divergence_break_ratio)),
        "divergence_down_ratio": max(0.0, min(1.0, divergence_down_ratio)),
        "trend_mcap": max(0.0, trend_mcap),
        "trend_min_boards": max(1, min(15, trend_min_boards)),
        "aux_count": max(0, min(5, aux_count)),
        "aux_min_ret": max(0.0, min(2.0, aux_min_ret)),
        "follow_days": max(1, min(15, follow_days)),
        "ice_point_downs": max(1, min(30, ice_point_downs)),
        "climax_ratio": max(0.1, min(1.0, climax_ratio)),
        "climax_ups": max(1, min(500, climax_ups)),
        "extreme_ups": max(2, min(500, extreme_ups)),
        "osc_climax_ups": max(0, min(500, osc_climax_ups)),
        "yizi_min": max(1, min(10, yizi_min)),
        "fade_neg_days": max(1, min(10, fade_neg_days)),
    }


def _concept_cycle_fingerprint(params: dict[str, Any], cycle: dict[str, int]) -> str:
    from app.services import concept_cycle

    return concept_cycle.params_fingerprint(
        params["tab_key"],
        params["window_days"],
        params["recent_days"],
        params["leader_days"],
        params["top_n"],
        params["mappings"],
        params["excluded_concepts"],
        cycle,
        params["stock_mappings"],
        params.get("manual_stages"),
    )


@router.get("/concept-leader/cycle")
def concept_leader_cycle_get(
    request: Request,
    tab_key: str = Query(..., min_length=1, description="当前 tab key, 如 leader / concept:xxx"),
    window_days: int = Query(30, ge=1, le=250),
    recent_days: int = Query(3, ge=1, le=60),
    leader_days: int = Query(5, ge=1, le=60),
    top_n: int = Query(10, ge=1, le=50),
    mappings: str | None = Query(None),
    exclude_concepts: str | None = Query(None),
    stock_mappings: str | None = Query(None),
    cycle_window: int = Query(10, ge=1, le=30),
    leader_min_boards: int = Query(3, ge=1, le=10),
    relay_min_boards: int = Query(4, ge=1, le=10, description="候选连板达到该板数确认晋级龙头"),
    drive_min_ups: int = Query(3, ge=1, le=20, description="带动性判定: 当日题材涨停家数下限"),
    oscillation_days: int = Query(3, ge=1, le=30),
    down_streak: int = Query(2, ge=1, le=10),
    fade_limit_downs: int = Query(3, ge=1, le=20),
    divergence_min_breaks: int = Query(3, ge=1, le=50),
    divergence_min_downs: int = Query(3, ge=1, le=20),
    fade_member_ratio: float = Query(0.15, ge=0.0, le=1.0),
    divergence_break_ratio: float = Query(0.5, ge=0.0, le=1.0),
    divergence_down_ratio: float = Query(0.05, ge=0.0, le=1.0),
    trend_mcap: float = Query(100e8, ge=0.0),
    trend_min_boards: int = Query(5, ge=1, le=15),
    aux_count: int = Query(2, ge=0, le=5),
    aux_min_ret: float = Query(0.25, ge=0.0, le=2.0),
    follow_days: int = Query(5, ge=1, le=15),
    ice_point_downs: int = Query(5, ge=1, le=30),
    climax_ratio: float = Query(0.5, ge=0.1, le=1.0),
    climax_ups: int = Query(7, ge=1, le=500, description="涨停家数达到该值判定高潮"),
    extreme_ups: int = Query(15, ge=2, le=500, description="涨停家数达到该值判定极致"),
    osc_climax_ups: int = Query(7, ge=0, le=500, description="候选首板/2板日高潮判定涨停家数下限 (0=不要求)"),
    yizi_min: int = Query(3, ge=1, le=10),
    fade_neg_days: int = Query(2, ge=1, le=10),
    manual_stages: str | None = Query(None, description="手动阶段划分 JSON: [{name,start,end,leader}]"),
):
    """读取本地缓存的题材接力周期分析; 无缓存返回 found=false。

    确定性规则引擎 (无 AI), 结果按 (tab_key + 参数指纹) 缓存;
    window_end 为统计窗口结束日基线, 是否过期由前端对比当前 as_of 判断。
    """
    from app.services import concept_cycle

    params = _concept_leader_params(
        tab_key=tab_key,
        window_days=window_days,
        recent_days=recent_days,
        leader_days=leader_days,
        top_n=top_n,
        mappings=mappings,
        exclude_concepts=exclude_concepts,
        stock_mappings=stock_mappings,
    )
    if manual_stages:
        import json as _json

        try:
            parsed_stages = _json.loads(manual_stages)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"manual_stages JSON 非法: {exc}") from exc
        if not isinstance(parsed_stages, list):
            raise HTTPException(status_code=400, detail="manual_stages 必须是数组")
        params["manual_stages"] = parsed_stages
    cycle = _cycle_params_dict(
        cycle_window, leader_min_boards, relay_min_boards, oscillation_days,
        down_streak, fade_limit_downs, divergence_min_breaks,
        divergence_min_downs, fade_member_ratio, divergence_break_ratio,
        divergence_down_ratio, trend_mcap, trend_min_boards, aux_count,
        aux_min_ret, follow_days, ice_point_downs, climax_ratio, climax_ups,
        extreme_ups, yizi_min, fade_neg_days, osc_climax_ups, drive_min_ups,
    )
    if cycle["extreme_ups"] <= cycle["climax_ups"]:
        raise HTTPException(status_code=400, detail="极致阈值必须大于高潮阈值")
    fp = _concept_cycle_fingerprint(params, cycle)
    # 每个概念一个缓存文件: 读取该概念文件并校验指纹, 不匹配视为未命中
    record = concept_cycle.load_cycle(
        request.app.state.repo.store.data_dir, fp, tab_key=params["tab_key"],
    )
    if record is None:
        return {"found": False, "fingerprint": fp}
    return {"found": True, "fingerprint": fp, **record}


class ConceptLeaderCycleRequest(BaseModel):
    """题材接力周期分析请求: 与 concept-leader 查询同一套统计参数 + 周期参数。"""

    tab_key: str
    window_days: int = 30
    recent_days: int = 3
    leader_days: int = 5
    top_n: int = 10
    mappings: list[dict[str, Any]] | None = None
    exclude_concepts: list[str] | None = None
    stock_mappings: list[dict[str, Any]] | None = None
    cycle_window: int = 10
    leader_min_boards: int = 3
    relay_min_boards: int = 4
    drive_min_ups: int = 3
    oscillation_days: int = 3
    down_streak: int = 2
    fade_limit_downs: int = 3
    divergence_min_breaks: int = 3
    divergence_min_downs: int = 3
    fade_member_ratio: float = 0.15
    divergence_break_ratio: float = 0.5
    divergence_down_ratio: float = 0.05
    trend_mcap: float = 100e8
    trend_min_boards: int = 5
    aux_count: int = 2
    aux_min_ret: float = 0.25
    follow_days: int = 5
    ice_point_downs: int = 5
    climax_ratio: float = 0.5
    climax_ups: int = 7
    extreme_ups: int = 15
    osc_climax_ups: int = 7
    yizi_min: int = 3
    fade_neg_days: int = 2
    leader_overrides: list[dict[str, Any]] | None = None
    manual_stages: list[dict[str, Any]] | None = None


@router.post("/concept-leader/cycle")
def concept_leader_cycle_post(request: Request, req: ConceptLeaderCycleRequest):
    """题材接力周期分析 — 纯本地规则计算 (无 AI), 同步返回 JSON 并落盘缓存。

    计算量与窗口/成分股规模相关 (秒级), 故不走流式。
    """
    import json as _json

    from app.services import concept_cycle
    from app.services.concept_leader import (
        parse_concept_mappings,
        parse_excluded_concepts,
        parse_stock_mappings,
    )

    if not req.tab_key or not req.tab_key.strip():
        raise HTTPException(status_code=400, detail="tab_key 不能为空")
    window_days = max(1, min(250, req.window_days))
    recent_days = max(1, min(60, req.recent_days))
    leader_days = max(1, min(60, req.leader_days))
    top_n = max(1, min(50, req.top_n))
    cycle = _cycle_params_dict(
        req.cycle_window, req.leader_min_boards, req.relay_min_boards,
        req.oscillation_days, req.down_streak, req.fade_limit_downs,
        req.divergence_min_breaks, req.divergence_min_downs,
        req.fade_member_ratio, req.divergence_break_ratio,
        req.divergence_down_ratio, req.trend_mcap, req.trend_min_boards,
        req.aux_count, req.aux_min_ret, req.follow_days, req.ice_point_downs,
        req.climax_ratio, req.climax_ups, req.extreme_ups, req.yizi_min,
        req.fade_neg_days, req.osc_climax_ups, req.drive_min_ups,
    )
    if cycle["extreme_ups"] <= cycle["climax_ups"]:
        raise HTTPException(status_code=400, detail="极致阈值必须大于高潮阈值")

    try:
        mappings = parse_concept_mappings(
            _json.dumps(req.mappings, ensure_ascii=False) if req.mappings else None
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        excluded = parse_excluded_concepts(
            _json.dumps(req.exclude_concepts, ensure_ascii=False)
            if req.exclude_concepts
            else None
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        stock_rules = parse_stock_mappings(
            _json.dumps(req.stock_mappings, ensure_ascii=False)
            if req.stock_mappings
            else None
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    repo = request.app.state.repo
    record = _build_cycle_record(
        repo,
        tab_key=req.tab_key.strip(),
        window_days=window_days,
        recent_days=recent_days,
        leader_days=leader_days,
        top_n=top_n,
        mappings=mappings,
        excluded=excluded,
        stock_rules=stock_rules,
        cycle=cycle,
        leader_overrides=req.leader_overrides,
        manual_stages=req.manual_stages,
    )
    fp = _concept_cycle_fingerprint(
        {
            "tab_key": req.tab_key.strip(),
            "window_days": window_days,
            "recent_days": recent_days,
            "leader_days": leader_days,
            "top_n": top_n,
            "mappings": mappings,
            "excluded_concepts": excluded,
            "stock_mappings": stock_rules,
            "manual_stages": req.manual_stages,
        },
        cycle,
    )
    record["fingerprint"] = fp
    concept_cycle.save_cycle(repo.store.data_dir, fp, record)
    return {"found": True, "fingerprint": fp, **record}


def _build_cycle_record(
    repo: Any,
    *,
    tab_key: str,
    window_days: int,
    recent_days: int,
    leader_days: int,
    top_n: int,
    mappings: list[Any],
    excluded: set[str],
    stock_rules: list[Any],
    cycle: dict[str, int],
    leader_overrides: list[dict[str, Any]] | None = None,
    manual_stages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """运行状态机并组装缓存记录 (不含 fingerprint, 由调用方计算写入)。"""
    from app.services import concept_cycle

    analysis = concept_cycle.build_cycle_analysis(
        repo,
        tab_key=tab_key,
        window_days=window_days,
        recent_days=recent_days,
        leader_days=leader_days,
        top_n=top_n,
        mappings=mappings,
        excluded_concepts=excluded,
        stock_mappings=stock_rules,
        leader_overrides=leader_overrides,
        manual_stages=manual_stages,
        **cycle,
    )
    if analysis.get("error"):
        raise HTTPException(status_code=404, detail=analysis["error"])

    return {
        "version": 1,
        "tab_key": tab_key,
        "theme": analysis.get("theme"),
        "window_end": analysis.get("as_of"),
        "window_start": analysis.get("window_start"),
        "generated_at": analysis.get("updated_at"),
        "params": {
            "window_days": window_days,
            "recent_days": recent_days,
            "leader_days": leader_days,
            "top_n": top_n,
            "mappings": [
                {
                    "from": r.from_name,
                    "to": r.to_name,
                    "start_date": r.start_date.isoformat() if r.start_date else None,
                    "end_date": r.end_date.isoformat() if r.end_date else None,
                }
                for r in mappings
            ],
            "excluded": sorted(excluded),
            "stock_mappings": [
                {
                    "symbol": r.code,
                    "to": r.to_name,
                    "start_date": r.start_date.isoformat() if r.start_date else None,
                    "end_date": r.end_date.isoformat() if r.end_date else None,
                }
                for r in stock_rules
            ],
            "manual_stages": concept_cycle.normalize_manual_stages(manual_stages),
            "cycle": cycle,
        },
        **{k: v for k, v in analysis.items() if k not in ("params",)},
    }


class ConceptCycleEditRequest(BaseModel):
    """接力周期手动编辑: 角色标记 / 事件字段, 直接改写已缓存记录。"""

    fingerprint: str
    tab_key: str | None = None
    member_role: dict[str, Any] | None = None
    event_edits: list[dict[str, Any]] | None = None


@router.post("/concept-leader/cycle/edit")
def concept_leader_cycle_edit(request: Request, req: ConceptCycleEditRequest):
    """对已生成的接力周期记录应用手动修改并落盘。

    member_role: {chain, stage, symbol, role} — role=leader 时同步切换阶段龙头
      (事件个股列/板数随之改写); role 为空时清除标记。
    event_edits: [{date, sentiment?, event?, verdict?}] — 按日期改事件行字段。
    """
    from app.services import concept_cycle

    fp = (req.fingerprint or "").strip()
    if not fp:
        raise HTTPException(status_code=400, detail="fingerprint 不能为空")
    data_dir = request.app.state.repo.store.data_dir
    record = concept_cycle.load_cycle(data_dir, fp, tab_key=req.tab_key)
    if record is None:
        raise HTTPException(status_code=404, detail="周期分析不存在或已过期, 请重新分析")
    if not concept_cycle.apply_cycle_edits(
        record, member_role=req.member_role, event_edits=req.event_edits,
    ):
        raise HTTPException(status_code=400, detail="无有效修改内容")
    concept_cycle.save_cycle(data_dir, fp, record)
    return {"found": True, "fingerprint": fp, **record}


class ConceptCycleRefreshRequest(BaseModel):
    """接力周期刷新: 将新增交易日并入最后一个阶段并重新判定。"""

    fingerprint: str
    tab_key: str | None = None


@router.post("/concept-leader/cycle/refresh")
def concept_leader_cycle_refresh(request: Request, req: ConceptCycleRefreshRequest):
    """刷新最后一个周期/阶段: 将窗口推进至最新交易日 (纳入新增日期),
    重新判定最后阶段龙头与情绪; 最后一个阶段之前的链/阶段/事件保持旧记录不变。
    成员类型标记 (manual_role) 按 (链,阶段,标的) 保留。
    """
    import json as _json

    from app.services import concept_cycle
    from app.services.concept_leader import (
        parse_concept_mappings,
        parse_excluded_concepts,
        parse_stock_mappings,
    )

    fp = (req.fingerprint or "").strip()
    if not fp:
        raise HTTPException(status_code=400, detail="fingerprint 不能为空")
    repo = request.app.state.repo
    data_dir = repo.store.data_dir
    old = concept_cycle.load_cycle(data_dir, fp, tab_key=req.tab_key)
    if old is None:
        raise HTTPException(status_code=404, detail="周期分析不存在或已过期, 请重新分析")

    saved = old.get("params") or {}
    try:
        mappings = parse_concept_mappings(_json.dumps(saved.get("mappings") or []))
        excluded = parse_excluded_concepts(_json.dumps(saved.get("excluded") or []))
        stock_rules = parse_stock_mappings(_json.dumps(saved.get("stock_mappings") or []))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    saved_window_days = int(saved.get("window_days") or 30)
    effective_window_days = concept_cycle.refresh_window_days(
        repo, old, saved_window_days,
    )
    saved_cycle = dict(saved.get("cycle") or {})
    # 兼容旧缓存: 补齐后来新增的情绪判定阈值默认值
    saved_cycle.setdefault("climax_ups", 7)
    saved_cycle.setdefault("extreme_ups", 15)
    saved_cycle.setdefault("osc_climax_ups", 7)
    saved_cycle.setdefault("drive_min_ups", 3)
    fresh = _build_cycle_record(
        repo,
        tab_key=str(old.get("tab_key") or saved.get("tab_key") or ""),
        window_days=effective_window_days,
        recent_days=int(saved.get("recent_days") or 3),
        leader_days=int(saved.get("leader_days") or 5),
        top_n=int(saved.get("top_n") or 10),
        mappings=mappings,
        excluded=excluded,
        stock_rules=stock_rules,
        cycle=saved_cycle,
        leader_overrides=concept_cycle.collect_leader_overrides(old),
        manual_stages=saved.get("manual_stages"),
    )
    record = concept_cycle.merge_refreshed_cycle(old, fresh)
    concept_cycle.reapply_manual_marks(old, record)
    # 指纹按当前逻辑版本重算: 规则升级后刷新结果落在新指纹下,
    # 前端拿到返回的 fingerprint 即可继续编辑
    fp = concept_cycle.params_fingerprint(
        str(old.get("tab_key") or saved.get("tab_key") or ""),
        int(saved.get("window_days") or 30),
        int(saved.get("recent_days") or 3),
        int(saved.get("leader_days") or 5),
        int(saved.get("top_n") or 10),
        mappings,
        excluded,
        saved_cycle,
        stock_rules,
        saved.get("manual_stages"),
    )
    record["fingerprint"] = fp
    concept_cycle.save_cycle(data_dir, fp, record)
    return {"found": True, "fingerprint": fp, **record}


@router.get("/stock-concepts")
def stock_concepts(
    request: Request,
    symbol: str = Query(..., min_length=1, description="标的代码, 如 600000.SH"),
    start: date | None = None,
    end: date | None = None,
):
    """个股涨停概念: 返回日期范围内每个涨停概念日及对应概念分组。

    数据源与连板梯队/概念龙头一致 (ext_limit_up_concept 的 concept 分组);
    未指定日期范围时回看最近 60 个分区。供日K在对应交易日展示概念。
    """
    from app.services.stock_concepts import StockConceptService

    target = symbol.strip()
    if not target:
        raise HTTPException(status_code=400, detail="symbol 不能为空")
    if start and end and start > end:
        raise HTTPException(status_code=400, detail="start 不能晚于 end")
    svc = StockConceptService(request.app.state.repo.store.data_dir)
    return svc.concepts_in_range(target, start=start, end=end)


@router.get("/stock-concept-cycles")
def stock_concept_cycles(
    request: Request,
    symbol: str = Query(..., min_length=1, description="标的代码, 如 600000.SH"),
    start: date | None = None,
    end: date | None = None,
):
    """个股涨停概念对应的情绪周期阶段: 供日K「周期」蒙板展示。

    概念取日期范围内该股的 ext_limit_up_concept 涨停概念; 周期阶段取
    data/concept_leader_cycle 中各概念的最新缓存记录。
    """
    from app.services.stock_concepts import StockConceptService

    target = symbol.strip()
    if not target:
        raise HTTPException(status_code=400, detail="symbol 不能为空")
    if start and end and start > end:
        raise HTTPException(status_code=400, detail="start 不能晚于 end")
    svc = StockConceptService(request.app.state.repo.store.data_dir)
    return svc.concept_cycles_in_range(target, start=start, end=end)


@router.get("/limit-pools")
def limit_pools(request: Request, as_of: date | None = None):
    """涨跌停三池 (fuyao 专有): 涨停/跌停/炸板, item 按 symbol 分组的原始字段。

    非交易日/当日未发布由服务层自动回退上一交易日 (state=fallback_prev);
    fuyao 未配置时 state=source_unavailable。历史日按日落 JSON 缓存。
    """
    from app.services import limit_pool

    return limit_pool.get_limit_pool(request.app.state.repo.store.data_dir, as_of)


@router.get("/limit-up-ladder")
def limit_up_ladder(request: Request):
    """连板天梯矩阵 (fuyao 专有): 近 30 交易日连板梯队, 按日缓存。

    返回 {state, fetched_date, window, days:{date: {boards}}};
    fuyao 未配置时 state=source_unavailable。
    """
    from app.services import limit_pool

    return limit_pool.get_ladder_matrix(request.app.state.repo.store.data_dir)


def _parse_ext_columns(ext_columns: str) -> list[tuple[str, str, str | None]]:
    """解析并去重扩展列；同一输出列存在歧义时返回 400。"""
    from app.services.ext_data import parse_ext_columns

    try:
        return parse_ext_columns(ext_columns)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
