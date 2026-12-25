"""涨停股票按概念分组扩展 (基于 ExtCollector)。

数据源: 同花顺 open/api/draw_lots/v1/rank/all_tab_data
接口返回嵌套结构: data.tab_list[].tab_data[]
本扩展将嵌套结构扁平化为行数据, 每行代表一只涨停股票在某个概念下的记录。
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, ClassVar

import httpx

from app.extensions import (
    BACKEND_EXTENSION_API_VERSION,
    BackendExtensionRegistrar,
    ExtCollector,
    ExtCollectorContext,
    ExtCollectorResult,
    ExtensionContext,
)
from app.services.ext_data import ExtConfig, ExtConfigStore, ExtField, PullConfig

logger = logging.getLogger(__name__)

EXTENSION_ID = "limit_up_concept"
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION

COLLECTOR_ID = "limit_up_concept.ths_rank"
EXT_CONFIG_ID = "ext_limit_up_concept"

API_URL = "https://ozone.10jqka.com.cn/open/api/draw_lots/v1/rank/all_tab_data"

LIMIT_UP_CONCEPT_FIELDS: tuple[dict[str, str], ...] = (
    {"name": "trade_date", "dtype": "string", "label": "交易日"},
    {"name": "concept", "dtype": "string", "label": "概念"},
    {"name": "stock_name", "dtype": "string", "label": "股票名称"},
    {"name": "reason", "dtype": "string", "label": "涨停原因"},
    {"name": "abnormal_reason", "dtype": "string", "label": "异动原因"},
    {"name": "detail_reason", "dtype": "string", "label": "详细原因"},
    {"name": "market", "dtype": "string", "label": "市场"},
    {"name": "stock_code", "dtype": "string", "label": "股票代码"},
    {"name": "ths_code", "dtype": "string", "label": "同花顺代码"},
)


@dataclass(frozen=True)
class FlattenStats:
    total_tabs: int
    total_rows: int
    skipped_invalid: int


def flatten_tab_data(
    tab_list: list[dict[str, Any]],
    target_date: date,
) -> tuple[list[dict[str, Any]], FlattenStats]:
    """将嵌套的 tab_list 扁平化为行数据。

    每个 tab 包含 tab_name (概念) 和 tab_data (股票列表)。
    每行输出: symbol, concept, stock_name, reason, abnormal_reason, detail_reason 等。
    """
    rows: list[dict[str, Any]] = []
    skipped_invalid = 0
    trade_date_str = target_date.isoformat()

    for tab in tab_list:
        if not isinstance(tab, dict):
            skipped_invalid += 1
            continue

        tab_name = str(tab.get("tab_name") or "").strip()
        tab_data = tab.get("tab_data") or []

        if not isinstance(tab_data, list):
            skipped_invalid += 1
            continue

        for stock in tab_data:
            if not isinstance(stock, dict):
                skipped_invalid += 1
                continue

            ths_code = str(stock.get("ths_code") or "").strip()
            if not ths_code:
                skipped_invalid += 1
                continue

            # ths_code 格式: 002104.SZ, 需要转换为系统标准格式
            # 系统标准格式也是 002104.SZ, 所以直接使用
            symbol = ths_code

            rows.append({
                "symbol": symbol,
                "trade_date": trade_date_str,
                "concept": tab_name or str(stock.get("concept") or "").strip(),
                "stock_name": str(stock.get("stock_name") or "").strip(),
                "reason": str(stock.get("reason") or "").strip(),
                "abnormal_reason": str(stock.get("abnormal_reason") or "").strip(),
                "detail_reason": str(stock.get("detail_reason") or "").strip(),
                "market": str(stock.get("market") or "").strip(),
                "stock_code": str(stock.get("stock_code") or "").strip(),
                "ths_code": ths_code,
            })

    return rows, FlattenStats(
        total_tabs=len(tab_list),
        total_rows=len(rows),
        skipped_invalid=skipped_invalid,
    )


class LimitUpConceptCollector(ExtCollector):
    """涨停股票按概念分组采集器。"""

    label = "涨停股票按概念分组"
    description = "同花顺涨停股票按概念分组数据, 每日收盘后更新"
    default_mode = "timeseries"
    default_fields = LIMIT_UP_CONCEPT_FIELDS

    def collect(self, context: ExtCollectorContext) -> ExtCollectorResult:
        """采集涨停股票按概念分组数据。"""
        target_date = context.target_date
        date_str = target_date.strftime("%Y%m%d")

        url = f"{API_URL}?date={date_str}"

        try:
            # 使用同步 httpx (采集器在工作线程中运行)
            with httpx.Client(timeout=30.0) as client:
                resp = client.get(url)
                resp.raise_for_status()
                data = resp.json()
        except Exception as e:
            logger.error(f"请求同花顺 API 失败: {e}")
            raise RuntimeError(f"请求同花顺 API 失败: {e}") from e

        if data.get("status_code") != 0:
            raise RuntimeError(
                f"同花顺 API 返回错误: {data.get('status_msg', 'unknown')}"
            )

        tab_list = data.get("data", {}).get("tab_list", [])
        if not tab_list:
            return ExtCollectorResult(
                rows=(),
                message=f"{target_date.isoformat()} 无涨停概念数据",
                allow_empty=True,
            )

        rows, stats = flatten_tab_data(tab_list, target_date)

        msg = (
            f"采集 {stats.total_tabs} 个概念, "
            f"{stats.total_rows} 只股票 @ {target_date.isoformat()}"
        )

        return ExtCollectorResult(
            rows=tuple(rows),
            message=msg,
            allow_empty=True,
            partial_errors=(),
            replace_partition=True,
        )


def build_default_limit_up_concept_config() -> ExtConfig:
    """构造默认关闭的涨停概念扩展表配置。"""
    return ExtConfig(
        id=EXT_CONFIG_ID,
        label="涨停股票按概念分组",
        mode="timeseries",
        description=(
            "同花顺涨停股票按概念分组数据, 每日收盘后更新, "
            "包含概念名称、涨停原因、异动原因等信息"
        ),
        fields=[
            ExtField(f["name"], f["dtype"], f["label"])
            for f in LIMIT_UP_CONCEPT_FIELDS
        ],
        pull=PullConfig(
            url="",
            collector=COLLECTOR_ID,
            enabled=False,
            schedule_time="15:30",  # 收盘后
            schedule_period="daily",
            schedule_trading_only=True,
            timeout_seconds=60,
        ),
    )


def ensure_limit_up_concept_config(data_dir: Path) -> ExtConfig:
    """首次启动时写入默认关闭的扩展表配置; 已存在时绝不覆盖用户配置。"""
    store = ExtConfigStore(data_dir)
    existing = store.get(EXT_CONFIG_ID)
    if existing is not None:
        return existing
    config = build_default_limit_up_concept_config()
    try:
        store.create(config)
    except FileExistsError:
        return store.get(EXT_CONFIG_ID) or config
    return config


def setup(registrar: BackendExtensionRegistrar) -> None:
    registrar.register_ext_collector(COLLECTOR_ID, LimitUpConceptCollector())


def startup(context: ExtensionContext) -> None:
    ensure_limit_up_concept_config(context.data_dir)
