"""概念龙头统计服务。

口径:
- 概念出现: 同花顺每日涨停概念分组 (ext_limit_up_concept 的 concept) 按交易日去重;
  某概念当天至少出现在一只涨停股上即算当天出现一次。
- 分组名称映射按行所属交易日生效, 只影响分组统计与 tab 归属;
  总龙头单元格里展示的真实概念不经过映射。
- 分组统计区间: 概念 tab 从该概念在统计窗口内首次出现日起至窗口结束日,
  开始时间/涨停统计/排序均只统计该区间; 总龙头 tab 使用完整统计窗口。
- 不新增持久化表: 统计窗口内直接窄读本地已落盘的 enriched 与扩展 parquet,
  30 交易日窗口读取耗时约几十毫秒, 且配置 (窗口 / 排名 / 映射) 每次请求可变,
  预计算落盘反而需要处理失效与配置维度, 因此每次动态查询。
"""
from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

from app.repository import enriched_partition_dates

logger = logging.getLogger(__name__)

EXT_CONFIG_ID = "ext_limit_up_concept"
_RETURN_HORIZONS = (5, 10, 20)
DEFAULT_RECENT_CONSECUTIVE_DAYS = 3


@dataclass(frozen=True)
class ConceptMappingRule:
    from_name: str
    to_name: str
    start_date: date | None = None
    end_date: date | None = None

    def matches(self, concept: str, day: date) -> bool:
        if concept != self.from_name:
            return False
        if self.start_date is not None and day < self.start_date:
            return False
        return not (self.end_date is not None and day > self.end_date)


def _parse_optional_date(value: Any, field: str, index: int) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError(f"第 {index} 条映射规则的 {field} 不是合法日期 (YYYY-MM-DD)") from exc


def parse_concept_mappings(raw: str | None) -> list[ConceptMappingRule]:
    """解析前端传入的映射规则 JSON; 非法输入 fail-closed 抛 ValueError。"""
    if raw is None or not raw.strip():
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("mappings 不是合法 JSON") from exc
    if not isinstance(payload, list):
        raise ValueError("mappings 必须是数组")
    if len(payload) > 500:
        raise ValueError("mappings 规则数量过多")
    rules: list[ConceptMappingRule] = []
    for idx, item in enumerate(payload, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {idx} 条映射规则格式错误")
        src = str(item.get("from") or "").strip()
        dst = str(item.get("to") or "").strip()
        if not src or not dst:
            raise ValueError(f"第 {idx} 条映射规则缺少原名称或目标名称")
        start = _parse_optional_date(item.get("start_date"), "start_date", idx)
        end = _parse_optional_date(item.get("end_date"), "end_date", idx)
        if start is not None and end is not None and start > end:
            raise ValueError(f"第 {idx} 条映射规则开始日期晚于结束日期")
        rules.append(ConceptMappingRule(src, dst, start, end))
    return rules


@dataclass(frozen=True)
class StockMappingRule:
    """标的级分组映射: 指定日期区间内该股的每次涨停归入目标分组。

    code 为纯代码 (不含交易所后缀), 匹配时与 symbol 的 "." 前缀比较。
    """

    code: str
    to_name: str
    start_date: date | None = None
    end_date: date | None = None

    def matches(self, code: str, day: date) -> bool:
        if code != self.code:
            return False
        if self.start_date is not None and day < self.start_date:
            return False
        return not (self.end_date is not None and day > self.end_date)


def parse_stock_mappings(raw: str | None) -> list[StockMappingRule]:
    """解析标的映射规则 JSON; 非法输入 fail-closed 抛 ValueError。

    条目: {"symbol": "000555.SZ"|"000555", "to": "量子科技",
           "start_date": "YYYY-MM-DD", "end_date": "YYYY-MM-DD"}
    """
    if raw is None or not raw.strip():
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("stock_mappings 不是合法 JSON") from exc
    if not isinstance(payload, list):
        raise ValueError("stock_mappings 必须是数组")
    if len(payload) > 500:
        raise ValueError("stock_mappings 规则数量过多")
    rules: list[StockMappingRule] = []
    for idx, item in enumerate(payload, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {idx} 条标的映射规则格式错误")
        sym = str(item.get("symbol") or item.get("code") or "").strip()
        dst = str(item.get("to") or "").strip()
        code = sym.split(".")[0].strip() if sym else ""
        if not code or not dst:
            raise ValueError(f"第 {idx} 条标的映射规则缺少标的代码或目标分组")
        start = _parse_optional_date(item.get("start_date"), "start_date", idx)
        end = _parse_optional_date(item.get("end_date"), "end_date", idx)
        if start is not None and end is not None and start > end:
            raise ValueError(f"第 {idx} 条标的映射规则开始日期晚于结束日期")
        rules.append(StockMappingRule(code, dst, start, end))
    return rules


def parse_excluded_concepts(raw: str | None) -> set[str]:
    """解析过滤概念 JSON 数组; 非法输入 fail-closed 抛 ValueError。"""
    if raw is None or not raw.strip():
        return set()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("exclude_concepts 不是合法 JSON") from exc
    if not isinstance(payload, list):
        raise ValueError("exclude_concepts 必须是数组")
    if len(payload) > 200:
        raise ValueError("exclude_concepts 数量过多")
    result: set[str] = set()
    for item in payload:
        if not isinstance(item, str):
            raise ValueError("exclude_concepts 只能包含字符串")
        name = item.strip()
        if name:
            result.add(name)
    return result


def format_limit_type(reason: str | None) -> str:
    """涨停原因 → 展示用的涨停类型, 如「T字涨停||放量涨停」→「T字|放量」。"""
    parts: list[str] = []
    for raw in str(reason or "").split("||"):
        piece = raw.strip()
        if not piece:
            continue
        if piece.endswith("涨停"):
            piece = piece[: -len("涨停")].strip()
        if piece and piece not in parts:
            parts.append(piece)
    return "|".join(parts)


def _apply_mapping(concept: str, day: date, rules: list[ConceptMappingRule]) -> str:
    mapped = concept
    for rule in rules:
        if rule.matches(concept, day):
            mapped = rule.to_name
    return mapped


def _run_stats(days: set[date], trading_days: list[date]) -> tuple[int, date | None]:
    """窗口内的最大连续涨停天数与最后涨停日。"""
    max_run = cur = 0
    last: date | None = None
    for day in trading_days:
        if day in days:
            cur += 1
            if cur > max_run:
                max_run = cur
            last = day
        else:
            cur = 0
    return max_run, last


def _tab_run_stats(
    days: set[date], trading_days: list[date], start_idx: int
) -> tuple[int, int, date | None]:
    """分组统计起点 (首次出现日) 以来的涨停次数、最大连板与最后涨停日。"""
    count = max_run = cur = 0
    last: date | None = None
    for day in trading_days[start_idx:]:
        if day in days:
            count += 1
            cur += 1
            if cur > max_run:
                max_run = cur
            last = day
        else:
            cur = 0
    return count, max_run, last


class ConceptLeaderService:
    def __init__(self, repo: Any) -> None:
        self.repo = repo
        self.data_dir = Path(repo.store.data_dir)

    def latest_date(self) -> date | None:
        dates = enriched_partition_dates(self.data_dir, "stock")
        return dates[-1] if dates else None

    def _load_names(self) -> dict[str, str]:
        path = self.data_dir / "instruments" / "instruments.parquet"
        if not path.exists():
            return {}
        try:
            df = pl.read_parquet(path, columns=["symbol", "name"], glob=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("concept leader instruments read failed: %s", exc)
            return {}
        return {
            str(sym): str(name)
            for sym, name in df.iter_rows()
            if sym and name
        }

    def _load_enriched(self, dates: list[date]) -> pl.DataFrame:
        root = self.data_dir / "kline_daily_enriched"
        frames: list[pl.DataFrame] = []
        for day in dates:
            path = root / f"date={day.isoformat()}" / "part.parquet"
            if not path.exists():
                continue
            try:
                lf = pl.scan_parquet(path, glob=False)
                cols = set(lf.collect_schema().names())
                if "symbol" not in cols:
                    continue
                select = [
                    pl.col("symbol").cast(pl.Utf8).alias("symbol"),
                    (
                        pl.col("close").cast(pl.Float64, strict=False).alias("close")
                        if "close" in cols
                        else pl.lit(None, dtype=pl.Float64).alias("close")
                    ),
                    (
                        pl.col("consecutive_limit_ups")
                        .cast(pl.UInt32, strict=False)
                        .alias("consecutive_limit_ups")
                        if "consecutive_limit_ups" in cols
                        else pl.lit(0, dtype=pl.UInt32).alias("consecutive_limit_ups")
                    ),
                    (
                        pl.col("consecutive_limit_downs")
                        .cast(pl.UInt32, strict=False)
                        .alias("consecutive_limit_downs")
                        if "consecutive_limit_downs" in cols
                        else pl.lit(0, dtype=pl.UInt32).alias("consecutive_limit_downs")
                    ),
                ]
                frame = lf.select(select).with_columns(pl.lit(day).alias("date")).collect()
            except Exception as exc:  # noqa: BLE001
                logger.warning("concept leader enriched read failed for %s: %s", day, exc)
                continue
            frames.append(frame)
        if not frames:
            return pl.DataFrame(
                schema={
                    "symbol": pl.Utf8,
                    "close": pl.Float64,
                    "consecutive_limit_ups": pl.UInt32,
                    "consecutive_limit_downs": pl.UInt32,
                    "date": pl.Date,
                }
            )
        return pl.concat(frames, how="vertical")

    def _load_ext(self, trading_days: list[date]) -> pl.DataFrame:
        root = self.data_dir / "ext_data" / EXT_CONFIG_ID / "timeseries"
        frames: list[pl.DataFrame] = []
        for day in trading_days:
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
                frame = lf.select(select).with_columns(pl.lit(day).alias("date")).collect()
            except Exception as exc:  # noqa: BLE001
                logger.warning("concept leader ext read failed for %s: %s", day, exc)
                continue
            frames.append(frame)
        if not frames:
            return pl.DataFrame(
                schema={
                    "symbol": pl.Utf8,
                    "concept": pl.Utf8,
                    "reason": pl.Utf8,
                    "stock_name": pl.Utf8,
                    "date": pl.Date,
                }
            )
        return pl.concat(frames, how="vertical")

    def build(
        self,
        as_of: date,
        *,
        window_days: int = 30,
        leader_days: int = 5,
        top_n: int = 10,
        mappings: list[ConceptMappingRule] | None = None,
        excluded_concepts: set[str] | None = None,
        stock_mappings: list[StockMappingRule] | None = None,
        recent_days: int = DEFAULT_RECENT_CONSECUTIVE_DAYS,
    ) -> dict[str, Any]:
        rules = list(mappings or [])
        excluded = set(excluded_concepts or ())
        stock_rules = list(stock_mappings or [])
        all_dates = enriched_partition_dates(self.data_dir, "stock", end=as_of)
        if not all_dates:
            return self._empty(as_of)
        trading_days = all_dates[-window_days:]
        lookback = max(window_days, max(_RETURN_HORIZONS))
        calendar = all_dates[-(lookback + 1):]
        cal_index = {day: idx for idx, day in enumerate(calendar)}
        day_set = set(trading_days)
        effective_as_of = trading_days[-1]

        enriched = self._load_enriched(calendar)
        ext = self._load_ext(trading_days)
        names = self._load_names()

        # 涨停日: enriched 连板列与同花顺涨停概念数据取并集 (北交所等偶发缺失互有补充)
        limit_pairs: set[tuple[str, date]] = set()
        # 跌停日: 仅 enriched 连续跌停列, 用于单元格绿底「跌停」展示, 不计入涨停统计
        limit_down_pairs: set[tuple[str, date]] = set()
        if not enriched.is_empty():
            for sym, day in (
                enriched.filter(pl.col("consecutive_limit_ups").fill_null(0) > 0)
                .select(["symbol", "date"])
                .iter_rows()
            ):
                if sym and day in day_set:
                    limit_pairs.add((str(sym), day))
            for sym, day in (
                enriched.filter(pl.col("consecutive_limit_downs").fill_null(0) > 0)
                .select(["symbol", "date"])
                .iter_rows()
            ):
                if sym and day in day_set:
                    limit_down_pairs.add((str(sym), day))

        raw_concepts: dict[tuple[str, date], list[str]] = {}
        # 每个涨停日映射后的概念分组名列表 (概念映射 + 标的映射),
        # 供前端判断「涨停是否因本分组」: 不属于当前分组的涨停日显示涨幅
        pair_groups: dict[tuple[str, date], list[str]] = {}
        type_by_pair: dict[tuple[str, date], str] = {}
        ext_names: dict[str, str] = {}
        ext_symbols: set[str] = set()
        concept_days: dict[str, set[date]] = {}
        concept_rows: dict[str, int] = {}
        concept_symbols: dict[str, set[str]] = {}
        if not ext.is_empty():
            for row in ext.select(["symbol", "concept", "reason", "stock_name", "date"]).iter_rows(named=True):
                sym = str(row["symbol"] or "").strip()
                concept = str(row["concept"] or "").strip()
                day = row["date"]
                if not sym or not concept or day not in day_set:
                    continue
                pair = (sym, day)
                limit_pairs.add(pair)
                ext_symbols.add(sym)
                stock_name = str(row["stock_name"] or "").strip()
                if stock_name and sym not in ext_names:
                    ext_names[sym] = stock_name
                raw_list = raw_concepts.setdefault(pair, [])
                if concept not in raw_list:
                    raw_list.append(concept)
                if pair not in type_by_pair:
                    limit_type = format_limit_type(row["reason"])
                    if limit_type:
                        type_by_pair[pair] = limit_type
                mapped = _apply_mapping(concept, day, rules)
                groups = pair_groups.setdefault(pair, [])
                if mapped not in groups:
                    groups.append(mapped)
                # 过滤按映射后的分组名生效: 被过滤分组不参与出现天数统计与 tab 排名
                if mapped in excluded:
                    continue
                concept_days.setdefault(mapped, set()).add(day)
                concept_rows[mapped] = concept_rows.get(mapped, 0) + 1
                concept_symbols.setdefault(mapped, set()).add(sym)

        # 标的级映射: 日期区间内该股每次涨停归入目标分组。
        # 作用于全部涨停对 (含仅 enriched 有记录的), 使分组出现天数/成分/
        # 单元格概念标签与接力周期 participates 口径一致。
        pair_group_extra: dict[tuple[str, date], list[str]] = {}
        if stock_rules:
            sym_rules: dict[str, list[StockMappingRule]] = {}
            for r in stock_rules:
                sym_rules.setdefault(r.code, []).append(r)
            for (sym, day) in limit_pairs:
                code = sym.split(".")[0]
                rules_for_sym = sym_rules.get(code)
                if not rules_for_sym:
                    continue
                for r in rules_for_sym:
                    if not r.matches(code, day):
                        continue
                    # 标的映射产出的名字视同概念名, 再过一遍概念映射链
                    grp = _apply_mapping(r.to_name, day, rules)
                    groups = pair_groups.setdefault((sym, day), [])
                    if grp not in groups:
                        groups.append(grp)
                    if grp in excluded:
                        continue
                    concept_days.setdefault(grp, set()).add(day)
                    concept_rows[grp] = concept_rows.get(grp, 0) + 1
                    concept_symbols.setdefault(grp, set()).add(sym)
                    extra = pair_group_extra.setdefault((sym, day), [])
                    if grp not in extra:
                        extra.append(grp)

        limit_days: dict[str, set[date]] = {}
        for sym, day in limit_pairs:
            limit_days.setdefault(sym, set()).add(day)

        run_stats: dict[str, tuple[int, date | None]] = {
            sym: _run_stats(days, trading_days) for sym, days in limit_days.items()
        }
        leader_symbols = {
            sym for sym, (max_run, _) in run_stats.items() if max_run >= leader_days
        }

        # 最近连续出现天数 (从最新交易日向前连续出现的交易日数, 受统计窗口限制)
        recent_streak: dict[str, int] = {}
        for concept, days in concept_days.items():
            streak = 0
            for day in reversed(trading_days):
                if day in days:
                    streak += 1
                else:
                    break
            recent_streak[concept] = streak
        recent_concepts = {
            concept for concept, streak in recent_streak.items()
            if recent_days > 0 and streak >= recent_days
        }
        ranked_concepts = sorted(
            concept_days,
            key=lambda c: (-len(concept_days[c]), -concept_rows.get(c, 0), c),
        )
        top_concepts = ranked_concepts[:top_n]
        extra_recent = sorted(
            (c for c in recent_concepts if c not in top_concepts),
            key=lambda c: (-len(concept_days[c]), -concept_rows.get(c, 0), c),
        )

        candidate_symbols = ext_symbols | leader_symbols
        for syms in concept_symbols.values():
            candidate_symbols |= syms
        close_map: dict[tuple[str, date], float] = {}
        if candidate_symbols and not enriched.is_empty():
            narrowed = enriched.filter(pl.col("symbol").is_in(list(candidate_symbols)))
            for sym, close, day in narrowed.select(["symbol", "close", "date"]).iter_rows():
                if (
                    sym is not None
                    and day is not None
                    and close is not None
                    and math.isfinite(close)
                    and close > 0
                ):
                    close_map[(str(sym), day)] = float(close)

        def _pct(sym: str, day: date | None, prev_day: date | None) -> float | None:
            if day is None or prev_day is None:
                return None
            cur = close_map.get((sym, day))
            prev = close_map.get((sym, prev_day))
            if cur is None or prev is None:
                return None
            value = cur / prev - 1
            return round(value, 6) if math.isfinite(value) else None

        as_of_idx = cal_index.get(effective_as_of, len(calendar) - 1)
        first_window_idx = cal_index.get(trading_days[0], 0)
        first_prev_day = calendar[first_window_idx - 1] if first_window_idx > 0 else None

        trading_idx = {day: idx for idx, day in enumerate(trading_days)}
        # 概念分组统计区间起点 = 概念在统计窗口内首次出现日 (出现日均为涨停归属日)
        concept_start_idx: dict[str, int] = {
            concept: trading_idx[min(cdays)]
            for concept, cdays in concept_days.items()
            if cdays
        }
        window_start_iso = trading_days[0].isoformat()
        window_end_iso = trading_days[-1].isoformat()

        def _sort_key(sym: str, *, leader_first: bool, start_idx: int = 0) -> tuple[Any, ...]:
            days = limit_days.get(sym, set())
            if leader_first:
                max_run, last = run_stats.get(sym, (0, None))
                count = len(days)
            else:
                count, max_run, last = _tab_run_stats(days, trading_days, start_idx)
            last_ord = last.toordinal() if last else 0
            if leader_first:
                return (-max_run, -count, -last_ord, sym)
            return (-count, -max_run, -last_ord, sym)

        tabs: list[dict[str, Any]] = [
            {
                "key": "leader",
                "kind": "leader",
                "label": "总龙头",
                "appear_days": None,
                "recent3": False,
                "recent_streak": 0,
                "start_date": window_start_iso,
                "end_date": window_end_iso,
                "symbols": sorted(leader_symbols, key=lambda s: _sort_key(s, leader_first=True)),
            }
        ]
        for concept in top_concepts + extra_recent:
            start_idx = concept_start_idx.get(concept, 0)
            tabs.append(
                {
                    "key": f"concept:{concept}",
                    "kind": "concept",
                    "label": concept,
                    "appear_days": len(concept_days[concept]),
                    "recent3": concept in recent_concepts,
                    "recent_streak": recent_streak.get(concept, 0),
                    "start_date": trading_days[start_idx].isoformat(),
                    "end_date": window_end_iso,
                    "symbols": sorted(
                        concept_symbols.get(concept, set()),
                        key=lambda s: _sort_key(
                            s, leader_first=False, start_idx=start_idx
                        ),
                    ),
                }
            )

        referenced: set[str] = set()
        for tab in tabs:
            referenced.update(tab["symbols"])

        stocks: dict[str, dict[str, Any]] = {}
        for sym in referenced:
            days = limit_days.get(sym, set())
            max_run, _ = run_stats.get(sym, (0, None))
            cells: list[Any] = []
            for idx, day in enumerate(trading_days):
                pair = (sym, day)
                prev_day = trading_days[idx - 1] if idx > 0 else first_prev_day
                pct_val = _pct(sym, day, prev_day)
                if pair in limit_pairs:
                    cell_concepts = list(raw_concepts.get(pair, []))
                    for grp in pair_group_extra.get(pair, []):
                        if grp not in cell_concepts:
                            cell_concepts.append(grp)
                    cells.append(
                        {
                            "type": type_by_pair.get(pair) or "涨停",
                            "concepts": cell_concepts,
                            "groups": pair_groups.get(pair, []),
                            "pct": pct_val,
                        }
                    )
                elif pair in limit_down_pairs:
                    cells.append({"type": "跌停", "concepts": []})
                else:
                    cells.append(pct_val)
            returns: dict[str, float | None] = {}
            for horizon in _RETURN_HORIZONS:
                prev_day = calendar[as_of_idx - horizon] if as_of_idx - horizon >= 0 else None
                returns[f"ret_{horizon}d"] = _pct(sym, effective_as_of, prev_day)
            stocks[sym] = {
                "symbol": sym,
                "code": sym.split(".")[0] if "." in sym else sym,
                "name": names.get(sym) or ext_names.get(sym) or "",
                "limit_count": len(days),
                "max_streak": max_run,
                "ret_5d": returns["ret_5d"],
                "ret_10d": returns["ret_10d"],
                "ret_20d": returns["ret_20d"],
                "cells": cells,
            }

        return {
            "as_of": effective_as_of.isoformat(),
            "window_start": trading_days[0].isoformat(),
            "trading_days": [day.isoformat() for day in trading_days],
            "day_count": len(trading_days),
            "tabs": tabs,
            "stocks": stocks,
        }

    @staticmethod
    def _empty(as_of: date) -> dict[str, Any]:
        return {
            "as_of": as_of.isoformat(),
            "window_start": None,
            "trading_days": [],
            "day_count": 0,
            "tabs": [
                {
                    "key": "leader",
                    "kind": "leader",
                    "label": "总龙头",
                    "appear_days": None,
                    "recent3": False,
                    "recent_streak": 0,
                    "start_date": None,
                    "end_date": None,
                    "symbols": [],
                }
            ],
            "stocks": {},
        }
