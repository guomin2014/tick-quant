"""个股涨停概念查询服务。

数据源: 同花顺每日涨停概念分组 (ext_limit_up_concept) 的 timeseries 分区。
与连板梯队、概念龙头读取同一份扩展数据; 仅做窄读 (只取 symbol/concept 列),
按日期范围返回该股票每个涨停概念日对应的概念列表, 供日K在对应蜡烛上展示。
"""
from __future__ import annotations

import logging
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

logger = logging.getLogger(__name__)

EXT_CONFIG_ID = "ext_limit_up_concept"
# 未指定日期范围时的默认回看分区数
DEFAULT_LOOKBACK_PARTITIONS = 60


class StockConceptService:
    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)

    def _partition_dates(
        self,
        start: date | None = None,
        end: date | None = None,
    ) -> list[str]:
        root = self.data_dir / "ext_data" / EXT_CONFIG_ID / "timeseries"
        if not root.exists():
            return []
        lo = start.isoformat() if start else None
        hi = end.isoformat() if end else None
        dates: list[str] = []
        for path in root.iterdir():
            if not path.is_dir() or not path.name.startswith("date="):
                continue
            day = path.name[5:]
            if len(day) != 10 or not (path / "part.parquet").exists():
                continue
            if lo is not None and day < lo:
                continue
            if hi is not None and day > hi:
                continue
            dates.append(day)
        # ISO 日期字典序 == 时间序
        dates.sort()
        return dates

    def _read_symbol_concepts(self, path: Path, symbol: str) -> list[str]:
        try:
            lf = pl.scan_parquet(path, glob=False)
            cols = set(lf.collect_schema().names())
            if "symbol" not in cols or "concept" not in cols:
                return []
            frame = (
                lf.filter(pl.col("symbol").cast(pl.Utf8).str.to_uppercase() == symbol)
                .select(pl.col("concept").cast(pl.Utf8))
                .collect()
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("stock concepts read failed for %s: %s", path, exc)
            return []
        concepts: list[str] = []
        for (raw,) in frame.iter_rows():
            concept = str(raw or "").strip()
            if concept and concept not in concepts:
                concepts.append(concept)
        return concepts

    def concepts_in_range(
        self,
        symbol: str,
        *,
        start: date | None = None,
        end: date | None = None,
        max_lookback: int = DEFAULT_LOOKBACK_PARTITIONS,
    ) -> dict[str, Any]:
        """返回日期范围内该股票每次出现涨停概念的分区及概念列表 (按日期升序)。"""
        raw_symbol = str(symbol or "").strip()
        normalized = raw_symbol.upper()
        result: dict[str, Any] = {"symbol": raw_symbol, "items": []}
        if not normalized:
            return result
        dates = self._partition_dates(start, end)
        if start is None and end is None:
            dates = dates[-max_lookback:]
        root = self.data_dir / "ext_data" / EXT_CONFIG_ID / "timeseries"
        items: list[dict[str, Any]] = []
        for day in dates:
            concepts = self._read_symbol_concepts(
                root / f"date={day}" / "part.parquet", normalized,
            )
            if concepts:
                items.append({"date": day, "concepts": concepts})
        return {"symbol": raw_symbol, "items": items}
