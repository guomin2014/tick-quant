"""题材龙头接力周期分析 — 纯规则确定性状态机, 不调用 AI。

口径 (与需求文档一致):
- 阶段龙头 L_i: 同题材窗口内最高板 + 带动性最强 + 最早领涨, 板数阈值
  leader_min_boards 参数化。题材参与以当日概念标签为主导 (涨停股池按概念分组,
  经分组映射规则生效): 个股某日涨停的概念不属于本分组时不计入本分组连板/统计。
- 阶段起点: L_i 本轮涨停序列的首次涨停日; 新阶段龙头在上一阶段龙头断板前已起涨时
  截断到断板日。阶段编号全局单调递增 (跨链不重置)。
- 阶段终点: L_i 断板日 (收盘未涨停) 或失去领涨日 (他票板数反超);
  有下一阶段时终点 = 新阶段起点前一个交易日, 否则震荡期归入本阶段。
- 断板后进入震荡观察:
  - 候选 R: 断板日 boards∈{1,2} 的标的, 或震荡期间新出生的首板 (boards==1);
    断板日已 ≥3 板的并行股不算候选。
  - R 晋级越过 relay_min_boards (默认3, 即 ≥4 板) 且板数唯一最高 → 确认接力;
    同板数并列时顺延观察, 直到板数拉开或窗口收尾。
  - 非候选标的连板 > relay_min_boards (即越过3板) 同样可确认接力。
  - 无标的越过 3 板的时段只算阶段震荡 (不做分歧/分化细分)。
  - 退潮条件仅两条: 旧龙头连续跌停 >= down_streak, 或连续震荡超过
    oscillation_days 日且期间无新首板诞生。
  - 新阶段于旧龙头断板日启动 (或新龙头首板日), 当日事件为卡位龙/补位龙启动;
    确认进入新阶段后, 观测期内事件归入新阶段且个股列只显示龙头。
  - 数据窗口结束仍未退潮/确认 → 保持进行中。
  - 概念分组从首次出现日 (窗口内该分组概念首次有涨停归属) 开始分析,
    首次出现前的行情不参与阶段划分。

数据全部来自本地: kline_daily_enriched (连板/跌停/成交额/换手率/收盘),
ext_limit_up_concept (概念归属/涨停类型, 仅涨停日有记录), limit_pool/up
(封单/涨停时间, 仅近 ~48 天有缓存, 更早日期字段为 null), instruments (股本→市值)。

结果按 (tab_key + 参数指纹) 缓存到 data/concept_leader_cycle/<fp>.json,
记录 as_of 为新鲜度基线; 窗口推进后由前端提示重新分析。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import polars as pl

from app.services.concept_leader import (
    ConceptLeaderService,
    _apply_mapping,
    format_limit_type,
)

logger = logging.getLogger(__name__)

EXT_CONFIG_ID = "ext_limit_up_concept"
_LOOKBACK_EXTRA = 20  # 窗口前多读的交易日, 用于识别涨停序列起点
_MAX_UNIVERSE = 400   # 单 tab 成分股上限 (防超大概念拖慢装配)
_CACHE_DIR = "concept_leader_cycle"


# ================================================================
# 缓存 (与 concept_leader_ai 同模式)
# ================================================================

def params_fingerprint(
    tab_key: str,
    window_days: int,
    recent_days: int,
    leader_days: int,
    top_n: int,
    mappings: list[Any],
    excluded_concepts: set[str],
    cycle_params: dict[str, int],
    stock_mappings: list[Any] | None = None,
) -> str:
    payload = {
        # 状态机口径版本: 规则变更时递增, 使旧缓存自动失效
        "logic_version": 11,
        "tab_key": tab_key,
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
        "excluded": sorted(excluded_concepts),
        "stock_mappings": [
            {
                "code": r.code,
                "to": r.to_name,
                "start_date": r.start_date.isoformat() if r.start_date else None,
                "end_date": r.end_date.isoformat() if r.end_date else None,
            }
            for r in (stock_mappings or [])
        ],
        "cycle": cycle_params,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]


def _cache_path(data_dir: Path, fp: str) -> Path:
    return data_dir / _CACHE_DIR / f"{fp}.json"


def load_cycle(data_dir: Path, fp: str) -> dict[str, Any] | None:
    path = _cache_path(data_dir, fp)
    if not path.exists():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("cycle cache read failed: %s", exc)
        return None
    return record if isinstance(record, dict) and record.get("chains") is not None else None


def save_cycle(data_dir: Path, fp: str, record: dict[str, Any]) -> None:
    path = _cache_path(data_dir, fp)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


# ================================================================
# 本地数据装配
# ================================================================

def _load_instruments_shares(data_dir: Path) -> dict[str, tuple[float | None, float | None]]:
    """symbol -> (total_shares, float_shares)"""
    path = data_dir / "instruments" / "instruments.parquet"
    if not path.exists():
        return {}
    try:
        df = pl.read_parquet(path, columns=["symbol", "total_shares", "float_shares"], glob=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning("cycle instruments read failed: %s", exc)
        return {}
    out: dict[str, tuple[float | None, float | None]] = {}
    for sym, ts, fs in df.iter_rows():
        if not sym:
            continue
        out[str(sym)] = (
            float(ts) if ts is not None else None,
            float(fs) if fs is not None else None,
        )
    return out


def _load_enriched(
    data_dir: Path, days: list[date], symbols: set[str]
) -> dict[tuple[str, date], dict[str, Any]]:
    """窄读 enriched: {(symbol, day): {close, amount, turnover_rate, ...}}"""
    root = data_dir / "kline_daily_enriched"
    out: dict[tuple[str, date], dict[str, Any]] = {}
    sym_list = sorted(symbols)
    for day in days:
        path = root / f"date={day.isoformat()}" / "part.parquet"
        if not path.exists():
            continue
        try:
            lf = pl.scan_parquet(path, glob=False)
            cols = set(lf.collect_schema().names())
            if "symbol" not in cols or "close" not in cols:
                continue
            select = [
                pl.col("symbol").cast(pl.Utf8).alias("symbol"),
                pl.col("close").cast(pl.Float64, strict=False).alias("close"),
                (
                    pl.col("amount").cast(pl.Float64, strict=False).alias("amount")
                    if "amount" in cols
                    else pl.lit(None, dtype=pl.Float64).alias("amount")
                ),
                (
                    pl.col("turnover_rate").cast(pl.Float64, strict=False).alias("turnover_rate")
                    if "turnover_rate" in cols
                    else pl.lit(None, dtype=pl.Float64).alias("turnover_rate")
                ),
            ]
            frame = (
                lf.filter(pl.col("symbol").cast(pl.Utf8).is_in(sym_list))
                .select(select)
                .collect()
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("cycle enriched read failed for %s: %s", day, exc)
            continue
        for row in frame.iter_rows(named=True):
            sym = str(row.get("symbol") or "")
            if sym:
                out[(sym, day)] = row
    return out


def _load_ext(
    data_dir: Path,
    days: list[date],
    symbols: set[str],
    mappings: list[Any],
) -> tuple[dict[tuple[str, date], dict[str, Any]], dict[str, str]]:
    """ext_limit_up_concept 窄读 (仅涨停日有记录)。

    Returns:
        cells: (sym, day) -> {"concepts": [映射后分组], "raw_concepts": [...], "reason": str}
        names:  sym -> stock_name
    """
    root = data_dir / "ext_data" / EXT_CONFIG_ID / "timeseries"
    cells: dict[tuple[str, date], dict[str, Any]] = {}
    names: dict[str, str] = {}
    sym_list = sorted(symbols)
    for day in days:
        path = root / f"date={day.isoformat()}" / "part.parquet"
        if not path.exists():
            continue
        try:
            lf = pl.scan_parquet(path, glob=False)
            cols = set(lf.collect_schema().names())
            if "symbol" not in cols or "concept" not in cols:
                continue
            select = [
                pl.col("symbol").cast(pl.Utf8).alias("symbol"),
                pl.col("concept").cast(pl.Utf8).alias("concept"),
                (
                    pl.col("reason").cast(pl.Utf8).alias("reason")
                    if "reason" in cols
                    else pl.lit(None, dtype=pl.Utf8).alias("reason")
                ),
                (
                    pl.col("stock_name").cast(pl.Utf8).alias("stock_name")
                    if "stock_name" in cols
                    else pl.lit(None, dtype=pl.Utf8).alias("stock_name")
                ),
            ]
            frame = (
                lf.filter(pl.col("symbol").cast(pl.Utf8).is_in(sym_list))
                .select(select)
                .collect()
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("cycle ext read failed for %s: %s", day, exc)
            continue
        for row in frame.iter_rows(named=True):
            sym = str(row.get("symbol") or "")
            concept = str(row.get("concept") or "").strip()
            if not sym or not concept:
                continue
            sname = str(row.get("stock_name") or "").strip()
            if sname and sym not in names:
                names[sym] = sname
            cell = cells.setdefault(
                (sym, day), {"concepts": [], "raw_concepts": [], "reason": ""}
            )
            if concept not in cell["raw_concepts"]:
                cell["raw_concepts"].append(concept)
            mapped = _apply_mapping(concept, day, mappings)
            if mapped not in cell["concepts"]:
                cell["concepts"].append(mapped)
            if not cell["reason"] and row.get("reason"):
                cell["reason"] = str(row["reason"])
    return cells, names


def _load_limit_pool(
    data_dir: Path, days: list[date], pool: str = "up"
) -> dict[tuple[str, date], dict[str, Any]]:
    """limit_pool/{up,break} 按日 JSON 缓存 → {(sym, day): item原始字段}"""
    out: dict[tuple[str, date], dict[str, Any]] = {}
    root = data_dir / "limit_pool" / pool
    for day in days:
        path = root / f"date={day.isoformat()}.json"
        if not path.exists():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, dict):
            continue
        for sym, item in items.items():
            if isinstance(item, dict):
                out[(str(sym), day)] = item
    return out


def _f(v: Any) -> float | None:
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


# ================================================================
# 主入口
# ================================================================

def build_cycle_analysis(
    repo: Any,
    *,
    tab_key: str,
    window_days: int,
    recent_days: int,
    leader_days: int,
    top_n: int,
    mappings: list[Any],
    excluded_concepts: set[str],
    stock_mappings: list[Any] | None = None,
    cycle_window: int = 10,
    leader_min_boards: int = 3,
    relay_min_boards: int = 3,
    oscillation_days: int = 3,
    down_streak: int = 2,
    fade_limit_downs: int = 3,
    divergence_min_breaks: int = 3,
    divergence_min_downs: int = 3,
    fade_member_ratio: float = 0.15,
    divergence_break_ratio: float = 0.5,
    divergence_down_ratio: float = 0.05,
) -> dict[str, Any]:
    """构建题材接力周期分析; 失败返回 {"error": ...}。"""
    svc = ConceptLeaderService(repo)
    data_dir = Path(repo.store.data_dir)
    as_of = svc.latest_date()
    if not as_of:
        return {"error": "无可用数据日期"}

    result = svc.build(
        as_of,
        window_days=window_days,
        leader_days=leader_days,
        top_n=top_n,
        mappings=mappings,
        excluded_concepts=excluded_concepts,
        stock_mappings=stock_mappings,
        recent_days=recent_days,
    )
    tab = next((t for t in result.get("tabs") or [] if t.get("key") == tab_key), None)
    if tab is None:
        return {"error": f"未找到分组 {tab_key}"}

    days: list[str] = result.get("trading_days") or []
    if not days:
        return {"error": "统计窗口内无交易日"}
    stocks_map = result.get("stocks") or {}
    is_leader_tab = tab.get("kind") == "leader"
    theme = "总龙头" if is_leader_tab else str(tab.get("label") or tab_key)

    universe = [s for s in (tab.get("symbols") or []) if s in stocks_map]
    if not universe:
        return {"error": "该分组在统计窗口内暂无标的"}
    universe = universe[:_MAX_UNIVERSE]
    sym_set = set(universe)

    # ---- 日历: 窗口 + 前置 lookback (识别序列起点) ----
    from app.repository import enriched_partition_dates

    all_dates = enriched_partition_dates(data_dir, "stock", end=as_of)
    cal_date_objs = [d for d in all_dates[-(len(days) + _LOOKBACK_EXTRA):]]
    cal_days = [d.isoformat() for d in cal_date_objs]
    window_set = {date.fromisoformat(d) for d in days}
    day_idx = {d: i for i, d in enumerate(cal_days)}

    enriched = _load_enriched(data_dir, cal_date_objs, sym_set)
    ext_cells, ext_names = _load_ext(data_dir, cal_date_objs, sym_set, mappings)
    pool = _load_limit_pool(data_dir, cal_date_objs)
    break_pool = _load_limit_pool(data_dir, cal_date_objs, "break")
    shares = _load_instruments_shares(data_dir)
    inst_names = svc._load_names()

    names_map: dict[str, str] = {}
    for sym in universe:
        names_map[sym] = (
            inst_names.get(sym) or ext_names.get(sym)
            or (stocks_map.get(sym) or {}).get("name") or sym.split(".")[0]
        )

    # ---- 逐股逐日标记 ----
    series: dict[str, dict[str, dict[str, Any]]] = {s: {} for s in universe}
    for sym in universe:
        prev_close: float | None = None
        for d in cal_days:
            day = date.fromisoformat(d)
            e = enriched.get((sym, day)) or {}
            raw_close = e.get("close")
            close = float(raw_close) if raw_close is not None and math.isfinite(float(raw_close)) else None
            pct = None
            if close is not None and prev_close and prev_close > 0:
                pct = close / prev_close - 1
            if close is not None:
                prev_close = close
            ext = ext_cells.get((sym, day)) or {}
            pool_item = pool.get((sym, day)) or {}
            zhaban = (sym, day) in break_pool
            # up 先以 ext 涨停记录为准, 随后 _fill_limit_flags 用 enriched 连板列补全
            up = bool(ext.get("raw_concepts"))
            ts, fs = shares.get(sym, (None, None))
            series[sym][d] = {
                "up": up,
                "down": False,  # 后面统一由 down_pairs 填充
                "close": close,
                "pct": pct,
                "amount": _f(e.get("amount")),
                "turnover": _f(e.get("turnover_rate")),
                "mcap": close * ts if (close and ts) else None,
                "fmv": close * fs if (close and fs) else None,
                "reason": ext.get("reason") or str(pool_item.get("limit_up_reason") or ""),
                "ltype": format_limit_type(ext.get("reason") or pool_item.get("limit_up_reason")),
                "seal": _f(pool_item.get("seal_money")),
                "seal_max": _f(pool_item.get("max_seal_money")),
                "limit_time": pool_item.get("limit_up_time"),
                "pool_cnt": pool_item.get("continue_day_cnt"),
                "concepts": ext.get("concepts") or [],
                "zhaban": zhaban,  # 盘中触及涨停后炸板 (当日炸板池有记录)
            }

    # ---- 涨停/跌停对齐: enriched consecutive_* 是更全的口径, 需要补读 ----
    # _load_enriched 未取连板列 (减少宽度), 这里补一个轻量扫描仅取连板/跌停标记。
    _fill_limit_flags(data_dir, cal_date_objs, sym_set, series)

    # ---- 标的级映射: 区间内该股涨停日的概念标签追加目标分组 (参与判定生效) ----
    if stock_mappings:
        sym_stock_rules: dict[str, list[Any]] = {}
        for r in stock_mappings:
            sym_stock_rules.setdefault(r.code, []).append(r)
        for sym in universe:
            code = sym.split(".")[0]
            rules_for_sym = sym_stock_rules.get(code)
            if not rules_for_sym:
                continue
            for d in cal_days:
                cell = series[sym].get(d)
                if not cell or not cell.get("up"):
                    continue
                day = date.fromisoformat(d)
                for r in rules_for_sym:
                    if not r.matches(code, day):
                        continue
                    grp = _apply_mapping(r.to_name, day, mappings or [])
                    if grp and grp not in cell["concepts"]:
                        cell["concepts"].append(grp)

    # ---- 题材参与判定: 以当日概念标签为主导 ----
    def participates(sym: str, d: str) -> bool:
        """涨停日概念标签 (数据画像「涨停股池：按概念分组」经映射后) 归属本分组。

        个股即使因其它交易日映射而进入 tab 成分, 某日涨停的概念不属于本分组时
        也不计入本分组连板/涨停统计 (如证通电子 11-30 涨停概念为算力, 不算量子科技)。
        """
        cell = series[sym].get(d)
        if not cell or not cell.get("up"):
            return False
        if is_leader_tab:
            return True
        return theme in (cell.get("concepts") or [])

    # 概念分组统计区间起点 = 概念在窗口内首次出现日 (由概念龙头服务统一口径);
    # 首次出现前的行情不参与阶段划分与事件生成
    analysis_start = str(tab.get("start_date") or days[0])

    analysis = _run_machine(
        cal_days=cal_days,
        iso_days=days,
        window_set=window_set,
        day_idx=day_idx,
        universe=universe,
        series=series,
        participates=participates,
        names_map=names_map,
        stocks_map=stocks_map,
        theme=theme,
        is_leader_tab=is_leader_tab,
        cycle_window=cycle_window,
        leader_min_boards=leader_min_boards,
        relay_min_boards=relay_min_boards,
        oscillation_days=oscillation_days,
        down_streak=down_streak,
        fade_limit_downs=fade_limit_downs,
        divergence_min_breaks=divergence_min_breaks,
        divergence_min_downs=divergence_min_downs,
        fade_member_ratio=fade_member_ratio,
        divergence_break_ratio=divergence_break_ratio,
        divergence_down_ratio=divergence_down_ratio,
        analysis_start=analysis_start,
    )

    return {
        "theme": theme,
        "tab_key": tab_key,
        "tab_kind": tab.get("kind"),
        "as_of": result.get("as_of"),
        "window_start": result.get("window_start"),
        "analysis_start": analysis_start,
        "day_count": len(days),
        "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "params": {
            "cycle_window": cycle_window,
            "leader_min_boards": leader_min_boards,
            "relay_min_boards": relay_min_boards,
            "oscillation_days": oscillation_days,
            "down_streak": down_streak,
            "fade_limit_downs": fade_limit_downs,
            "divergence_min_breaks": divergence_min_breaks,
            "divergence_min_downs": divergence_min_downs,
            "fade_member_ratio": fade_member_ratio,
            "divergence_break_ratio": divergence_break_ratio,
            "divergence_down_ratio": divergence_down_ratio,
        },
        **analysis,
    }


def _fill_limit_flags(
    data_dir: Path,
    days: list[date],
    symbols: set[str],
    series: dict[str, dict[str, dict[str, Any]]],
) -> None:
    """用 enriched 连板列修正 up/down: ext 只覆盖同花顺概念涨停, enriched 更全。"""
    root = data_dir / "kline_daily_enriched"
    sym_list = sorted(symbols)
    for day in days:
        iso = day.isoformat()
        path = root / f"date={iso}" / "part.parquet"
        if not path.exists():
            continue
        try:
            lf = pl.scan_parquet(path, glob=False)
            cols = set(lf.collect_schema().names())
            need = {"symbol", "consecutive_limit_ups"}
            if not need.issubset(cols):
                continue
            select = [pl.col("symbol").cast(pl.Utf8).alias("symbol")]
            if "consecutive_limit_ups" in cols:
                select.append(
                    pl.col("consecutive_limit_ups").cast(pl.UInt32, strict=False)
                )
            if "consecutive_limit_downs" in cols:
                select.append(
                    pl.col("consecutive_limit_downs").cast(pl.UInt32, strict=False)
                )
            frame = (
                lf.filter(pl.col("symbol").cast(pl.Utf8).is_in(sym_list))
                .select(select)
                .collect()
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("cycle limit flags read failed for %s: %s", day, exc)
            continue
        for row in frame.iter_rows(named=True):
            sym = str(row.get("symbol") or "")
            cell = series.get(sym, {}).get(iso)
            if cell is None:
                continue
            up_cnt = int(row.get("consecutive_limit_ups") or 0)
            down_cnt = int(row.get("consecutive_limit_downs") or 0)
            if up_cnt > 0:
                cell["up"] = True
            if down_cnt > 0:
                cell["down"] = True


# ================================================================
# 接力周期状态机
# ================================================================

def _run_machine(
    *,
    cal_days: list[str],
    iso_days: list[str],
    window_set: set[date],
    day_idx: dict[str, int],
    universe: list[str],
    series: dict[str, dict[str, dict[str, Any]]],
    participates,
    names_map: dict[str, str],
    stocks_map: dict[str, dict[str, Any]],
    theme: str,
    is_leader_tab: bool,
    cycle_window: int,
    leader_min_boards: int,
    relay_min_boards: int,
    oscillation_days: int,
    down_streak: int,
    fade_limit_downs: int,
    divergence_min_breaks: int,
    divergence_min_downs: int,
    fade_member_ratio: float,
    divergence_break_ratio: float,
    divergence_down_ratio: float,
    analysis_start: str = "",
) -> dict[str, Any]:
    """核心状态机。返回 {chains, events, current, overview, series}。

    规则口径:
    - 阶段起点: 龙头本轮涨停序列首日; 新阶段龙头若在上一阶段龙头断板前已起涨,
      起点截断到断板日。阶段编号全局单调递增 (跨退潮后的新链也不重置)。
    - 阶段终点: 龙头断板日 (收盘未涨停) 或失去领涨日; 有下一阶段时,
      本阶段终点 = 下一阶段起点前一个交易日; 否则震荡期归入本阶段。
    - 下一阶段候选: 断板当天 boards∈{1,2} 的标的; 震荡期间新出生的首板
      同样进入观察池。候选 (或并行高标) 连板越过 relay_min_boards (默认3板,
      即 ≥4板) 且板数唯一最高 → 确认接力, 进入下一阶段。
    - 旧龙头断板后至接力确认前, 只要没有连板越过 3 板, 该区间只算阶段震荡。
    - 退潮条件只有两条: 旧龙头连续跌停 ≥ down_streak; 或连续震荡超过
      oscillation_days 个交易日且期间没有新首板诞生。
    - 阶段切换/确认后, 上一阶段断板日 (即新阶段起点) 的事件为
      卡位龙/补位龙启动, 个股列只显示新阶段龙头。
    """
    n = len(cal_days)
    win_lo = day_idx.get(iso_days[0], 0) if iso_days else 0
    win_hi = day_idx.get(iso_days[-1], n - 1) if iso_days else n - 1
    # 概念分组首次出现前不参与分析: 链条/阶段起点均不得早于 analysis_start
    if analysis_start and analysis_start in day_idx:
        win_lo = max(win_lo, day_idx[analysis_start])

    # 每只股票每个窗口日的题材内连板数缓存
    _boards_cache: dict[tuple[str, str], int] = {}

    def boards_on(sym: str, d: str) -> int:
        key = (sym, d)
        if key in _boards_cache:
            return _boards_cache[key]
        i = day_idx[d]
        cnt = 0
        while i >= 0:
            dd = cal_days[i]
            cell = series[sym].get(dd)
            if not cell or not cell.get("up") or not participates(sym, dd):
                break
            cnt += 1
            i -= 1
        _boards_cache[key] = cnt
        return cnt

    def run_start_idx(sym: str, idx: int) -> int:
        """从 cal 下标 idx 向前找该股涨停序列的起点。"""
        while idx > 0:
            prev = cal_days[idx - 1]
            cell = series[sym].get(prev)
            if not cell or not cell.get("up") or not participates(sym, prev):
                break
            idx -= 1
        return idx

    # 每个窗口日的题材参与者板数表
    part_boards: dict[str, dict[str, int]] = {}
    for d in iso_days:
        m: dict[str, int] = {}
        for sym in universe:
            if participates(sym, d):
                m[sym] = boards_on(sym, d)
        part_boards[d] = m

    def theme_top_on(d: str) -> tuple[str | None, int]:
        """当日题材最高板标的; tie-break: 板数 → 最早领涨(序列起点早) → 代码。"""
        m = part_boards.get(d) or {}
        if not m:
            return None, 0
        top = max(m.values())
        cands = [s for s, b in m.items() if b == top]
        if len(cands) == 1:
            return cands[0], top
        return min(cands, key=lambda s: (cal_days[run_start_idx(s, day_idx[d])], s)), top

    events: list[dict[str, Any]] = []
    chains: list[dict[str, Any]] = []
    names = names_map

    def emit(d: str, event: str, sym: str | None, boards: Any, verdict: str,
             chain: int, stage: int, detail: str = "", reason: str = "") -> None:
        events.append({
            "date": d,
            "event": event,
            "symbol": sym,
            "name": names.get(sym, sym.split(".")[0]) if sym else "",
            "boards": boards,
            "reason": reason,
            "chain": chain,
            "stage": stage,
            "verdict": verdict,
            "detail": detail,
        })

    def _limit_mins(t: Any) -> int | None:
        try:
            return int(str(t)[:2]) * 60 + int(str(t)[3:5])
        except (ValueError, IndexError, TypeError):
            return None

    def _run_window(sym: str, d: str) -> tuple[int, int, int]:
        """(起涨下标, 结束下标, 区间内连板高度), 仅统计分组分析区间内。"""
        i = day_idx[d]
        start = max(run_start_idx(sym, i), win_lo)
        end = i
        while end < win_hi:
            nxt = cal_days[end + 1]
            cell = series[sym].get(nxt)
            if not cell or not cell.get("up") or not participates(sym, nxt):
                break
            end += 1
        return start, end, end - start + 1

    def choose_stage_leader(d: str) -> str | None:
        """从当日达到最低板数的标的中选出本阶段龙头。

        口径: 最高板(本轮完整连板高度) > 最早领涨(起涨日早) > 起始日封板时间早
        > 当日封板时间早 > 封成比高 > 代码。避免同板数并列时按代码误选
        (如 12-04 格尔软件/大唐电信同为3板, 格尔后续4板且更早封板)。
        """
        day_boards = part_boards.get(d) or {}
        cands = [s for s, b in day_boards.items() if b >= leader_min_boards]
        if not cands:
            return None

        def _seal_ratio(cell: dict[str, Any]) -> float:
            seal = cell.get("seal")
            amt = cell.get("amount")
            try:
                if seal is not None and amt and float(amt) > 0:
                    return float(seal) / float(amt)
            except (TypeError, ValueError):
                pass
            return 0.0

        def _key(sym: str) -> tuple[Any, ...]:
            start, _end, peak_len = _run_window(sym, d)
            start_cell = series[sym].get(cal_days[start]) or {}
            cur_cell = series[sym].get(d) or {}
            sm = _limit_mins(start_cell.get("limit_time"))
            cm = _limit_mins(cur_cell.get("limit_time"))
            return (
                -peak_len,
                start,
                sm if sm is not None else 9999,
                cm if cm is not None else 9999,
                -_seal_ratio(cur_cell),
                sym,
            )

        return min(cands, key=_key)

    def _find_confirm(
        dk: str,
        day_boards: dict[str, int],
        pending: dict[str, tuple[str, int]],
        lead_sym: str,
        is_last: bool,
    ) -> tuple[str, int] | None:
        """候选/并行高标越过 relay_min_boards 且板数唯一最高 → 确认接力。"""
        qual = [
            (s, day_boards.get(s, 0)) for s, (od, ob) in pending.items()
            if day_boards.get(s, 0) > relay_min_boards
            and day_boards.get(s, 0) > ob
        ]
        qual += [
            (s, b) for s, b in day_boards.items()
            if s != lead_sym and s not in pending and b > relay_min_boards
        ]
        if not qual:
            return None
        top_b = max(b for _, b in qual)
        tops = [kv for kv in qual if kv[1] == top_b]
        if len(tops) == 1:
            return tops[0]
        if not is_last:
            # 同板数并列领先时顺延观察, 等板数拉开
            return None

        def _qkey(kv: tuple[str, int]) -> tuple:
            s, b = kv
            c = series[s].get(dk) or {}
            lt = str(c.get("limit_time") or "")
            try:
                mins = int(lt[:2]) * 60 + int(lt[3:5])
            except (ValueError, IndexError):
                mins = 9999
            return (b, c.get("seal") or 0, c.get("amount") or 0, -mins)

        return max(tops, key=_qkey)

    cursor = win_lo
    chain_no = 0
    stage_counter = 0
    chain_floor_idx = win_lo  # 新链阶段起点下限 (旧链退潮日之后), 防止阶段区间重叠
    while cursor <= win_hi:
        d = cal_days[cursor]
        if d not in part_boards:
            cursor += 1
            continue
        top_sym, lead_boards = theme_top_on(d)
        if top_sym is None or lead_boards < leader_min_boards:
            cursor += 1
            continue
        lead_sym = choose_stage_leader(d) or top_sym

        chain_no += 1
        chain = {"chain": chain_no, "status": "进行中", "stages": []}
        chains.append(chain)
        stage_floor_idx = chain_floor_idx
        prev_lead_sym: str | None = None  # 上一阶段龙头 (卡位/补位判定用)

        # ---- 阶段循环 ----
        while True:
            if stage_counter >= 100 or len(events) > 5000:
                logger.warning("cycle machine guard hit: chain=%s stage=%s events=%d",
                               chain_no, stage_counter, len(events))
                chain["status"] = "已退潮"
                break
            stage_counter += 1
            stage_no = stage_counter
            next_stage_no = stage_no + 1
            # 阶段起点 = max(龙头本轮涨停序列首日, 阶段下限);
            # 接力股常在旧龙头断板前已起涨 (一字板/并行连板), 起点截断到断板日
            rs = max(run_start_idx(lead_sym, cursor), stage_floor_idx)
            rs = min(rs, win_hi)
            stage_start_idx = rs
            stage_start = cal_days[rs]
            cursor = stage_start_idx
            peak_boards = 0
            peak_date = stage_start
            broke = False
            lost_lead = False
            end_idx = win_hi

            j = cursor
            while j <= win_hi:
                dj = cal_days[j]
                up = participates(lead_sym, dj) and bool(
                    (series[lead_sym].get(dj) or {}).get("up")
                )
                if not up:
                    broke = True
                    end_idx = j
                    break
                b = boards_on(lead_sym, dj)
                if b > peak_boards:
                    peak_boards = b
                    peak_date = dj
                other_top, other_b = theme_top_on(dj)
                # 仅当对手是「更新一代」的涨停序列 (本轮起涨点不早于本阶段起点)
                # 才算失领; 上一阶段残留的高位连板股不构成失领。
                if (
                    other_top is not None and other_top != lead_sym
                    and other_b > b
                    and run_start_idx(other_top, j) >= stage_start_idx
                ):
                    lost_lead = True
                    end_idx = j
                    break
                j += 1
            running = not broke and not lost_lead
            if running:
                end_idx = win_hi
            break_date = cal_days[end_idx]

            stage = {
                "chain": chain_no,
                "stage": stage_no,
                "leader": lead_sym,
                "start": stage_start,
                "end": break_date,
                "peak_boards": peak_boards,
                "peak_date": peak_date,
                "status": "进行中",
                "end_kind": ("lost_lead" if lost_lead else "broken") if (broke or lost_lead) else "window_end",
            }
            chain["stages"].append(stage)

            lcell0 = series[lead_sym].get(stage_start) or {}
            if prev_lead_sym is None:
                start_event = "阶段龙头启动"
            else:
                # 卡位龙: 旧龙头仍在涨停但新龙头盘中封板更早 (当日日内龙头),
                # 或旧龙头跳水/跌停、情绪恐慌同步时段新龙头逆势上攻冲板;
                # 其余 (旧龙头断板缺位后同题材标的顶上) 一律算补位龙。
                prev_cell = (series.get(prev_lead_sym) or {}).get(stage_start) or {}
                nt = _limit_mins(lcell0.get("limit_time"))
                ot = _limit_mins(prev_cell.get("limit_time"))
                old_up = bool(prev_cell.get("up"))
                old_pct = prev_cell.get("pct")
                panic_down = (
                    bool(prev_cell.get("down"))
                    or bool(prev_cell.get("zhaban"))
                    or (old_pct is not None and old_pct <= -0.05)
                )
                is_kawa = (old_up and nt is not None and ot is not None and nt < ot) or (
                    not old_up and panic_down
                )
                start_event = "卡位龙启动" if is_kawa else "补位龙启动"
            emit(stage_start, start_event, lead_sym,
                 f"{boards_on(lead_sym, stage_start)}板", "启动",
                 chain_no, stage_no, detail="阶段起点",
                 reason=lcell0.get("reason") or "")
            if peak_boards > leader_min_boards:
                emit(peak_date, "龙头见顶", lead_sym, f"{peak_boards}板", "高潮",
                     chain_no, stage_no, detail="阶段内最高板",
                     reason=(series[lead_sym].get(peak_date) or {}).get("reason") or "")
            if broke:
                emit(break_date, "龙头断板", lead_sym, "断板", "进入窗口",
                     chain_no, stage_no, detail="收盘未涨停")
            elif lost_lead:
                emit(break_date, "龙头失领", lead_sym,
                     f"{boards_on(lead_sym, break_date)}板", "进入窗口",
                     chain_no, stage_no, detail="他票板数反超")

            if running:
                # 龙头持续涨停到窗口结束: 阶段仍在进行, 不进入震荡/退潮判定
                stage["end"] = cal_days[win_hi]
                stage["oscillation_days"] = 0
                chain["status"] = "进行中"
                cursor = win_hi + 1
                break

            # ---- 断板后观察: 候选接力 / 阶段震荡 / 退潮 ----
            obs_event_start = len(events)
            stage_members: set[str] = set()
            for dd in cal_days[stage_start_idx : end_idx + 1]:
                for s in universe:
                    if participates(s, dd):
                        stage_members.add(s)

            pending: dict[str, tuple[str, int]] = {}  # 候选 sym -> (观察日, 观察时板数)
            confirmed = False
            new_leader: str | None = None
            new_start_idx = end_idx
            faded = False
            stage_end_k = end_idx
            l_down_run = 0
            seen_days = 0
            osc_days = 0  # 连续无新首板的震荡天数

            # 断板日: 1/2 板标的进入下一阶段龙头候选池
            d0 = cal_days[end_idx]
            day_boards0 = part_boards.get(d0) or {}
            for s in day_boards0:
                stage_members.add(s)
            for s, b in day_boards0.items():
                if s != lead_sym and b in (1, 2):
                    pending[s] = (d0, b)
            lcell_break = series[lead_sym].get(d0) or {}
            if lcell_break.get("down"):
                l_down_run = 1

            # 断板日当天: 并行高标若已越过阈值可直接确认
            if l_down_run < down_streak:
                res0 = _find_confirm(d0, day_boards0, pending, lead_sym, end_idx == win_hi)
                if res0 is not None:
                    new_leader, cb0 = res0
                    new_start_idx = max(run_start_idx(new_leader, end_idx), end_idx)
                    confirmed = True
                    emit(d0, "候选确认", new_leader, f"{cb0}板", "确认",
                         chain_no, next_stage_no, detail="晋级接力, 进入下一阶段",
                         reason=(series[new_leader].get(d0) or {}).get("reason") or "")
            elif l_down_run >= down_streak:
                emit(d0, "旧龙头连续跌停", lead_sym, f"{l_down_run}连跌停", "退潮",
                     chain_no, stage_no)
                faded = True
                stage_end_k = end_idx

            # 断板日次日起逐日观察
            if not confirmed and not faded:
                for k in range(end_idx + 1, win_hi + 1):
                    dk = cal_days[k]
                    day_boards = part_boards.get(dk) or {}
                    for s in day_boards:
                        stage_members.add(s)
                    lcell = series[lead_sym].get(dk) or {}
                    l_down_run = l_down_run + 1 if lcell.get("down") else 0
                    # 新首板诞生 → 震荡计时重置; 无新首板则震荡天数累加
                    has_first_board = any(
                        b == 1 for s, b in day_boards.items() if s != lead_sym
                    )
                    osc_days = 0 if has_first_board else osc_days + 1
                    seen_days += 1

                    # 候选维护: 断板即失效; 新出生首板加入观察池
                    for s in list(pending):
                        if day_boards.get(s, 0) == 0:
                            del pending[s]
                    new_cands = [
                        (s, b) for s, b in day_boards.items()
                        if s != lead_sym and s not in pending and b == 1
                    ]
                    new_cands.sort(key=lambda kv: (
                        (series[kv[0]].get(dk) or {}).get("seal") or 0,
                        (series[kv[0]].get(dk) or {}).get("amount") or 0,
                    ), reverse=True)
                    for s, b in new_cands:
                        pending[s] = (dk, b)

                    # 1) 接力确认优先: 有标的连板越过阈值, 进入下一阶段
                    res_c = None
                    if l_down_run < down_streak:
                        res_c = _find_confirm(
                            dk, day_boards, pending, lead_sym, k == win_hi
                        )
                    if res_c is not None:
                        new_leader, cb = res_c
                        new_start_idx = max(run_start_idx(new_leader, k), end_idx)
                        confirmed = True
                        emit(dk, "候选确认", new_leader, f"{cb}板", "确认",
                             chain_no, next_stage_no, detail="晋级接力, 进入下一阶段",
                             reason=(series[new_leader].get(dk) or {}).get("reason") or "")
                        break

                    # 2) 退潮: 旧龙头连续跌停, 或震荡超时且期间无新首板
                    if l_down_run >= down_streak:
                        emit(dk, "旧龙头连续跌停", lead_sym, f"{l_down_run}连跌停",
                             "退潮", chain_no, stage_no)
                        faded = True
                        stage_end_k = k
                        break
                    if osc_days > oscillation_days:
                        emit(dk, "震荡超时无接力", lead_sym,
                             f"{osc_days}日无新首板", "退潮", chain_no, stage_no,
                             detail=f"连续震荡超 {oscillation_days} 日且无新首板/接力")
                        faded = True
                        stage_end_k = k
                        break

                    # 3) 无标的越过 3 板 → 该区间只算阶段震荡
                    ups = downs = 0
                    for s in stage_members:
                        c = series[s].get(dk) or {}
                        if c.get("up"):
                            ups += 1
                        elif c.get("down"):
                            downs += 1
                    n_members = len(stage_members)
                    emit(dk, f"震荡第{seen_days}日", lead_sym, "高位震荡", "震荡",
                         chain_no, stage_no,
                         detail=(
                             f"阶段成员{n_members}只: "
                             f"涨停{ups} 未涨停{n_members - ups} 跌停{downs}"
                             + (f" 震荡{osc_days}日" if osc_days else " 新首板")
                         ))
                    for s, _b in new_cands[:3]:
                        emit(dk, "候选首板", s, "首板", "启动观察",
                             chain_no, stage_no,
                             detail="震荡期新首板候选",
                             reason=(series[s].get(dk) or {}).get("reason") or "")

            if confirmed and new_leader is not None:
                # 新阶段回填: 起点 = max(新龙头本轮首板日, 旧龙头断板日);
                # 起点之后观测期内的事件统一归入新阶段, 个股列只显示新龙头。
                new_start = cal_days[new_start_idx]
                for e in events[obs_event_start:]:
                    if e["stage"] == stage_no and e["date"] >= new_start:
                        e["stage"] = next_stage_no
                        if e["event"].startswith("震荡第"):
                            e["symbol"] = new_leader
                            e["name"] = names.get(
                                new_leader, new_leader.split(".")[0]
                            )
                            lb = boards_on(new_leader, e["date"])
                            if lb > 0:
                                e["boards"] = f"{lb}板"
                old_end_idx = max(stage_start_idx, new_start_idx - 1)
                stage["end"] = cal_days[old_end_idx]
                stage["oscillation_days"] = seen_days
                stage["status"] = "已切换"
                prev_lead_sym = lead_sym
                lead_sym = new_leader
                cursor = new_start_idx
                # 新阶段起点下限 = 旧龙头断板日
                stage_floor_idx = end_idx
                continue

            if faded:
                stage["end"] = cal_days[stage_end_k]
                stage["oscillation_days"] = seen_days
                stage["status"] = "退潮"
                chain["status"] = "已退潮"
                chain_floor_idx = stage_end_k + 1
                cursor = stage_end_k + 1
                break

            # 数据窗口结束仍未确认/未退潮: 保持进行中 (退潮只按上述规则判定)
            stage["end"] = cal_days[win_hi]
            stage["oscillation_days"] = seen_days
            stage["status"] = "进行中"
            chain["status"] = "进行中"
            cursor = win_hi + 1
            break

    # ---- 收尾 ----
    current = {"chain": None, "stage": None, "status": "无", "leader": None}
    if chains and chains[-1]["status"] == "进行中":
        ch = chains[-1]
        st = ch["stages"][-1]
        current = {
            "chain": ch["chain"],
            "stage": st["stage"],
            "status": _substatus(st),
            "leader": st["leader"],
        }
    overview = _overview(theme, chains)
    if overview.get("leader"):
        overview["leader_name"] = names.get(overview["leader"], "")

    # ---- 角色填充 ----
    member_series = _fill_roles(
        chains, cal_days, day_idx, window_set, universe, series,
        participates, names, stocks_map,
    )

    # 事件按日期排序 (稳定排序: 同日保持产生顺序), 同日多事件合并为一条记录
    events.sort(key=lambda e: e["date"])
    events = _merge_events_by_date(events)

    return {
        "chains": chains,
        "events": events,
        "current": current,
        "overview": overview,
        "series": member_series,
    }


# ================================================================
# 事件合并: 一个日期只输出一条记录
# ================================================================

_EVENT_RANK = {
    "题材跌停潮": 0, "旧龙头连续跌停": 0, "窗口结束无接力": 0, "震荡超时无接力": 0,
    # 新阶段启动优先: 同日合并时个股列只显示新阶段龙头
    "阶段龙头启动": 1, "卡位龙启动": 1, "补位龙启动": 1,
    "候选确认": 2,
    "龙头断板": 3, "龙头失领": 3,
    "龙头见顶": 4,
}


def _merge_events_by_date(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """一个日期只输出一条记录 —— 严格语义合并:

    当日取优先级最高的主事件作为整行 (事件/个股/板数/阶段/判定均取主事件,
    个股只显示主事件标的), 其余事件降级为 detail 摘要并保留在 sub_events。
    """
    by_date: dict[str, list[dict[str, Any]]] = {}
    for e in events:
        by_date.setdefault(e["date"], []).append(e)

    def _rank(e: dict[str, Any]) -> int:
        name = e["event"]
        if name in _EVENT_RANK:
            return _EVENT_RANK[name]
        if name.startswith("震荡第"):
            return 4
        return 5  # 候选首板 / 接力候选

    merged: list[dict[str, Any]] = []
    for d in sorted(by_date):
        evs = by_date[d]
        ordered = sorted(evs, key=_rank)  # 稳定排序, 同级保持产生顺序
        primary = ordered[0]
        if len(evs) == 1:
            merged.append(primary)
            continue

        rec = dict(primary)
        # 个股列只显示主事件标的; 主事件无个股 (如题材跌停潮) 时
        # 回退到当日首个有标的的事件, 保留上下文
        if not rec.get("symbol"):
            for e in ordered[1:]:
                if e.get("symbol"):
                    rec["symbol"] = e["symbol"]
                    rec["name"] = e.get("name") or rec.get("name") or ""
                    break
        # detail: 主事件要点 + 其余事件摘要 (事件·个股·板数·要点)
        parts: list[str] = []
        if primary.get("detail"):
            parts.append(str(primary["detail"]))
        for e in ordered[1:]:
            seg = e["event"]
            if e.get("name"):
                seg += f"·{e['name']}"
            if e.get("boards") not in (None, ""):
                seg += f"({e['boards']})"
            if e.get("detail"):
                seg += f"·{e['detail']}"
            parts.append(seg)
        rec["detail"] = "；".join(dict.fromkeys(parts))[:400]
        rec["sub_events"] = ordered  # 按事件优先级排序, 主事件在前
        merged.append(rec)
    return merged


def _substatus(stage: dict[str, Any]) -> str:
    if stage.get("status") == "退潮":
        return "退潮"
    if stage.get("end_kind") in ("broken", "lost_lead"):
        return "震荡"
    return "启动"


def _overview(theme: str, chains: list[dict[str, Any]]) -> dict[str, Any]:
    now = datetime.now(UTC).isoformat(timespec="seconds")
    if not chains:
        return {"theme": theme, "stage": "—", "status": "未启动", "confidence": 0.0,
                "leader": None, "updated_at": now}
    ch = chains[-1]
    st = ch["stages"][-1]
    if ch["status"] == "进行中":
        stage_label = f"阶段 {st['stage']}"
        status = _substatus(st)
    else:
        stage_label = f"阶段 {st['stage']}"
        status = "已退潮"
    peak = st.get("peak_boards") or 0
    relays = sum(1 for s in ch["stages"] if s.get("status") == "已切换")
    conf = min(0.95, 0.25 + 0.08 * peak + 0.12 * relays)
    return {
        "theme": theme,
        "stage": stage_label,
        "status": status,
        "confidence": round(conf, 2),
        "leader": st.get("leader"),
        "leader_name": "",
        "updated_at": now,
    }


def _fill_roles(
    chains: list[dict[str, Any]],
    cal_days: list[str],
    day_idx: dict[str, int],
    window_set: set[date],
    universe: list[str],
    series: dict[str, dict[str, dict[str, Any]]],
    participates,
    names: dict[str, str],
    stocks_map: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """为每个 stage 填 members (龙头/跟风/后排 + 涨停次数 + 阶段区间涨幅),
    返回 member 逐日序列供前端按行日期计算截止区间涨幅。"""
    win_days = [d for d in cal_days if date.fromisoformat(d) in window_set]
    member_symbols: set[str] = set()
    # sym -> [lo, hi] cal 下标区间 (含阶段起点前一日, 供前端算区间涨幅基准)
    member_range: dict[str, list[int]] = {}
    for ch in chains:
        for st in ch.get("stages") or []:
            si = day_idx.get(st["start"])
            ei = day_idx.get(st["end"], len(cal_days) - 1)
            if si is None:
                st["members"] = []
                continue
            # 阶段区间内题材涨停过的标的
            members: list[dict[str, Any]] = []
            for sym in universe:
                limit_days = [
                    d for d in win_days
                    if si <= day_idx[d] <= ei
                    and (series[sym].get(d) or {}).get("up")
                    and participates(sym, d)
                ]
                if not limit_days:
                    continue
                member_symbols.add(sym)
                rng = member_range.setdefault(sym, [si, ei])
                rng[0] = min(rng[0], max(0, si - 1))
                rng[1] = max(rng[1], ei)
                # 阶段内最大连板 & 涨停次数
                max_b = 0
                for d in limit_days:
                    i = day_idx[d]
                    cnt = 0
                    while i >= 0:
                        dd = cal_days[i]
                        cell = series[sym].get(dd)
                        if not cell or not cell.get("up") or not participates(sym, dd):
                            break
                        cnt += 1
                        i -= 1
                    max_b = max(max_b, cnt)
                # 阶段区间涨幅: start 前一交易日收盘 → end 日收盘
                base_i = max(0, si - 1)
                base_close = None
                for k in range(base_i, ei + 1):
                    c = (series[sym].get(cal_days[k]) or {}).get("close")
                    if c:
                        base_close = c
                        break
                end_close = (series[sym].get(cal_days[ei]) or {}).get("close")
                ret = (end_close / base_close - 1) if (base_close and end_close) else None
                if sym == st.get("leader"):
                    role = "leader"
                elif max_b >= 2 or len(limit_days) >= 2:
                    role = "follower"
                else:
                    role = "rear"
                stock = stocks_map.get(sym) or {}
                members.append({
                    "symbol": sym,
                    "name": names.get(sym) or stock.get("name") or sym,
                    "code": sym.split(".")[0],
                    "role": role,
                    "limit_count": len(limit_days),
                    "max_boards": max_b,
                    "ret": round(ret, 4) if ret is not None else None,
                })
            role_rank = {"leader": 0, "follower": 1, "rear": 2}
            members.sort(key=lambda m: (role_rank[m["role"]], -m["limit_count"], m["symbol"]))
            st["members"] = members

    # member 逐日序列 (窗口内), 前端展开行时按日期计算截止涨幅
    def boards_of(sym: str, d: str) -> int:
        i = day_idx.get(d)
        if i is None:
            return 0
        cnt = 0
        while i >= 0:
            dd = cal_days[i]
            cell = series[sym].get(dd)
            if not cell or not cell.get("up") or not participates(sym, dd):
                break
            cnt += 1
            i -= 1
        return cnt

    member_series: dict[str, dict[str, Any]] = {}
    for sym in member_symbols:
        lo, hi = member_range[sym]
        dates = cal_days[lo : hi + 1]
        member_series[sym] = {
            "dates": dates,
            "close": [(series[sym].get(d) or {}).get("close") for d in dates],
            "up": [bool((series[sym].get(d) or {}).get("up")) for d in dates],
            "boards": [boards_of(sym, d) for d in dates],
        }
    return member_series
