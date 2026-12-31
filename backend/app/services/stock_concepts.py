"""个股涨停概念查询服务。

数据源: 同花顺每日涨停概念分组 (ext_limit_up_concept) 的 timeseries 分区。
与连板梯队、概念龙头读取同一份扩展数据; 仅做窄读 (只取 symbol/concept 列),
按日期范围返回该股票每个涨停概念日对应的概念列表, 供日K在对应蜡烛上展示。
"""
from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

logger = logging.getLogger(__name__)

EXT_CONFIG_ID = "ext_limit_up_concept"
# 未指定日期范围时的默认回看分区数
DEFAULT_LOOKBACK_PARTITIONS = 60
CYCLE_CACHE_DIR = "concept_leader_cycle"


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

    def _load_cycle_records(self) -> list[dict[str, Any]]:
        """读取本地概念周期缓存 (data/concept_leader_cycle/*.json)。"""
        root = self.data_dir / CYCLE_CACHE_DIR
        if not root.exists():
            return []
        records: list[dict[str, Any]] = []
        for path in sorted(root.glob("*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                logger.warning("cycle cache read failed for %s: %s", path, exc)
                continue
            if not isinstance(record, dict) or not record.get("chains"):
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = 0.0
            records.append({
                **record,
                "_cache_path": path.name,
                "_cache_mtime": mtime,
            })
        return records

    @staticmethod
    def _cycle_sort_key(record: dict[str, Any]) -> tuple[str, str, float, str]:
        """同概念多份缓存 (不同参数/指纹) 时取最新一份。"""
        return (
            str(record.get("as_of") or ""),
            str(record.get("generated_at") or record.get("updated_at") or ""),
            float(record.get("_cache_mtime") or 0.0),
            str(record.get("_cache_path") or ""),
        )

    @staticmethod
    def _record_matches_concept(record: dict[str, Any], concept: str) -> bool:
        tab_key = str(record.get("tab_key") or "").strip()
        theme = str(record.get("theme") or "").strip()
        return tab_key == f"concept:{concept}" or theme == concept

    @staticmethod
    def _stage_payload(stage: dict[str, Any]) -> dict[str, Any] | None:
        start = str(stage.get("start") or "").strip()[:10]
        end = str(stage.get("end") or "").strip()[:10]
        if not start or not end or start > end:
            return None
        leader = stage.get("leader")
        leader_name = str(stage.get("leader_name") or "").strip()
        if not leader_name and leader:
            for member in stage.get("members") or []:
                if isinstance(member, dict) and member.get("symbol") == leader:
                    leader_name = str(member.get("name") or "").strip()
                    break
        return {
            "chain": stage.get("chain"),
            "stage": stage.get("stage"),
            "name": str(stage.get("name") or "").strip(),
            "leader": leader,
            "leader_name": leader_name,
            "start": start,
            "end": end,
            "peak_boards": stage.get("peak_boards"),
            "peak_date": stage.get("peak_date"),
            "status": stage.get("status"),
            "end_kind": stage.get("end_kind"),
        }

    def concept_cycles_in_range(
        self,
        symbol: str,
        *,
        start: date | None = None,
        end: date | None = None,
        max_lookback: int = DEFAULT_LOOKBACK_PARTITIONS,
    ) -> dict[str, Any]:
        """返回个股在日期范围内所属涨停概念对应的周期阶段。

        概念来自 ext_limit_up_concept 的涨停概念日 (与「概念」开关同一口径);
        周期阶段来自本地 concept_leader_cycle 缓存, 每个概念取最新一份缓存。
        """
        raw_symbol = str(symbol or "").strip()
        normalized = raw_symbol.upper()
        result: dict[str, Any] = {"symbol": raw_symbol, "items": []}
        if not normalized:
            return result
        concept_days: dict[str, list[str]] = {}
        for item in self.concepts_in_range(
            symbol, start=start, end=end, max_lookback=max_lookback,
        )["items"]:
            day = str(item.get("date") or "")
            for concept in item.get("concepts") or []:
                name = str(concept or "").strip()
                if name and name not in concept_days.setdefault(name, []):
                    concept_days[name].append(day)
        if not concept_days:
            return result

        records = self._load_cycle_records()
        items: list[dict[str, Any]] = []
        for concept, days in concept_days.items():
            matches = [
                record for record in records
                if self._record_matches_concept(record, concept)
            ]
            if not matches:
                continue
            record = max(matches, key=self._cycle_sort_key)
            stages: list[dict[str, Any]] = []
            for chain in record.get("chains") or []:
                if not isinstance(chain, dict):
                    continue
                for stage in chain.get("stages") or []:
                    if not isinstance(stage, dict):
                        continue
                    payload = self._stage_payload(stage)
                    if payload is not None:
                        payload["chain"] = chain.get("chain", payload.get("chain"))
                        stages.append(payload)
            if not stages:
                continue
            stages.sort(key=lambda s: (
                int(s.get("chain") or 0), int(s.get("stage") or 0), str(s.get("start") or ""),
            ))
            items.append({
                "concept": concept,
                "concept_days": days,
                "tab_key": record.get("tab_key"),
                "theme": record.get("theme") or concept,
                "fingerprint": record.get("fingerprint") or record.get("_cache_path", "").removesuffix(".json"),
                "as_of": record.get("as_of"),
                "window_start": record.get("window_start"),
                "window_end": record.get("window_end"),
                "generated_at": record.get("generated_at") or record.get("updated_at"),
                "stages": stages,
            })
        result["items"] = items
        return result
