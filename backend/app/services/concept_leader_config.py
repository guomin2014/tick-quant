"""概念龙头配置持久化。

存储位置:
- data/user_data/concept_leader_config.json: 主配置 (统计范围、过滤条件、过滤概念、
  分组名称映射、标的分组映射)。
- data/user_data/concept_leader_cycle_config.json: 情绪周期配置 (各分组周期模式、
  手动阶段划分、算法阈值、隐藏杂毛开关)。

data/concept_leader_cycle 仅存放按概念命名的周期计算结果缓存, 不作为配置源。
页面读取以后端文件为准, 未保存过时返回默认值。
"""
from __future__ import annotations

import copy
import json
import logging
import threading
from datetime import date
from pathlib import Path
from typing import Any

from app.services.concept_leader import (
    parse_concept_mappings,
    parse_excluded_concepts,
    parse_stock_mappings,
)
from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

_CONFIG_VERSION = 1
_LOCK = threading.RLock()

_DEFAULT_CONFIG: dict[str, Any] = {
    "topN": 10,
    "windowDays": 30,
    "recentDays": 3,
    "leaderDays": 5,
    "mappings": [],
    "stockMappings": [],
    "excludedConcepts": [],
    "minLimitCount": 0,
    "recentLimitDays": 0,
}

_INT_FIELDS: tuple[tuple[str, int, int, str], ...] = (
    ("topN", 1, 50, "显示普通分组数量"),
    ("windowDays", 1, 250, "统计交易日窗口"),
    ("recentDays", 1, 60, "特殊分组交易日窗口"),
    ("leaderDays", 1, 60, "晋级总龙连续涨停天数"),
    ("minLimitCount", 0, 999, "涨停次数过滤阈值"),
    ("recentLimitDays", 0, 250, "最近涨停交易日过滤窗口"),
)


def config_path(data_dir: Path) -> Path:
    return Path(data_dir) / "user_data" / "concept_leader_config.json"


def _require_int(raw: dict[str, Any], key: str, lo: int, hi: int, label: str) -> int:
    value = raw.get(key, _DEFAULT_CONFIG[key])
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label}必须是整数")
    if not (lo <= value <= hi):
        raise ValueError(f"{label}必须在 {lo}~{hi} 之间")
    return value


def normalize_config(raw: Any) -> dict[str, Any]:
    """校验并规范化概念龙头配置; 非法输入 fail-closed 抛 ValueError。"""
    if not isinstance(raw, dict):
        raise ValueError("概念龙头配置必须是 JSON 对象")

    config: dict[str, Any] = {}
    for key, lo, hi, label in _INT_FIELDS:
        config[key] = _require_int(raw, key, lo, hi, label)

    mappings_raw = raw.get("mappings")
    if mappings_raw is None:
        mappings_raw = []
    if not isinstance(mappings_raw, list):
        raise ValueError("分组名称映射必须是数组")
    parsed_mappings = parse_concept_mappings(json.dumps(mappings_raw, ensure_ascii=False))
    mappings: list[dict[str, str]] = []
    for rule in parsed_mappings:
        item = {"from": rule.from_name, "to": rule.to_name}
        if rule.start_date is not None:
            item["start_date"] = rule.start_date.isoformat()
        if rule.end_date is not None:
            item["end_date"] = rule.end_date.isoformat()
        mappings.append(item)

    stock_mappings_raw = raw.get("stockMappings")
    if stock_mappings_raw is None:
        stock_mappings_raw = []
    if not isinstance(stock_mappings_raw, list):
        raise ValueError("标的分组映射必须是数组")
    parsed_stock = parse_stock_mappings(json.dumps(stock_mappings_raw, ensure_ascii=False))
    stock_mappings: list[dict[str, str]] = []
    for item, rule in zip(stock_mappings_raw, parsed_stock, strict=True):
        symbol = str(item.get("symbol") or item.get("code") or "").strip()
        entry = {"symbol": symbol, "to": rule.to_name}
        name = item.get("name")
        if isinstance(name, str) and name.strip():
            entry["name"] = name.strip()
        if rule.start_date is not None:
            entry["start_date"] = rule.start_date.isoformat()
        if rule.end_date is not None:
            entry["end_date"] = rule.end_date.isoformat()
        stock_mappings.append(entry)

    excluded_raw = raw.get("excludedConcepts")
    if excluded_raw is None:
        excluded_raw = []
    if not isinstance(excluded_raw, list):
        raise ValueError("过滤概念必须是数组")
    parsed_excluded = parse_excluded_concepts(json.dumps(excluded_raw, ensure_ascii=False))
    excluded: list[str] = []
    for item in excluded_raw:
        name = str(item or "").strip()
        if name and name in parsed_excluded and name not in excluded:
            excluded.append(name)

    config["mappings"] = mappings
    config["stockMappings"] = stock_mappings
    config["excludedConcepts"] = excluded
    return config


def validate_document(doc: Any) -> None:
    """校验持久化文件结构 (供配置备份导入前校验)。"""
    if not isinstance(doc, dict):
        raise ValueError("概念龙头配置文件必须是 JSON 对象")
    if doc.get("version") != _CONFIG_VERSION:
        raise ValueError(f"不兼容的概念龙头配置版本: {doc.get('version')!r}")
    normalize_config(doc.get("config"))


def load(data_dir: Path) -> tuple[dict[str, Any], bool]:
    """读取配置, 返回 (规范化配置, 文件是否存在)。坏文件降级为默认值。"""
    path = config_path(data_dir)
    if not path.is_file():
        return copy.deepcopy(_DEFAULT_CONFIG), False
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        validate_document(doc)
        return normalize_config(doc["config"]), True
    except Exception as exc:  # noqa: BLE001 - 配置损坏时降级默认, 不阻塞页面
        logger.warning("concept_leader_config.json invalid, fallback to defaults: %s", exc)
        return copy.deepcopy(_DEFAULT_CONFIG), True


def save(data_dir: Path, raw: Any) -> dict[str, Any]:
    """校验并原子写入配置文件, 返回规范化后的配置。"""
    with _LOCK:
        config = normalize_config(raw)
        path = config_path(data_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        document = {"version": _CONFIG_VERSION, "config": config}
        atomic_write_text(path, json.dumps(document, ensure_ascii=False, indent=2))
        return config


# ================================================================
# 情绪周期配置 (data/user_data/concept_leader_cycle_config.json)
# ================================================================

_CYCLE_CONFIG_VERSION = 1
_CYCLE_CONFIG_FILENAME = "concept_leader_cycle_config.json"

_DEFAULT_CYCLE_THRESHOLDS: dict[str, int] = {
    "climaxUps": 7,
    "extremeUps": 15,
    "icePointDowns": 5,
    "oscClimaxUps": 7,
    "relayMinBoards": 4,
}

_CYCLE_THRESHOLD_FIELDS: tuple[tuple[str, int, int, str], ...] = (
    ("climaxUps", 1, 500, "高潮涨停家数"),
    ("extremeUps", 2, 500, "极致涨停家数"),
    ("icePointDowns", 1, 30, "冰点跌停家数"),
    ("oscClimaxUps", 0, 500, "候选首板/2板日高潮涨停家数"),
    ("relayMinBoards", 1, 10, "候选确认连板数"),
)

_DEFAULT_CYCLE_CONFIG: dict[str, Any] = {
    "modes": {},
    "manualStages": {},
    "configs": {},
    "hideMisc": False,
}


def cycle_config_path(data_dir: Path) -> Path:
    return Path(data_dir) / "user_data" / _CYCLE_CONFIG_FILENAME


def _require_cycle_int(
    raw: dict[str, Any], key: str, lo: int, hi: int, label: str,
) -> int:
    value = raw.get(key, _DEFAULT_CYCLE_THRESHOLDS[key])
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"情绪周期配置: {label}必须是整数")
    if not (lo <= value <= hi):
        raise ValueError(f"情绪周期配置: {label}必须在 {lo}~{hi} 之间")
    return value


def _normalize_cycle_thresholds(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        raise ValueError("情绪周期算法配置必须是 JSON 对象")
    config: dict[str, int] = {}
    for key, lo, hi, label in _CYCLE_THRESHOLD_FIELDS:
        config[key] = _require_cycle_int(raw, key, lo, hi, label)
    if config["extremeUps"] <= config["climaxUps"]:
        raise ValueError("情绪周期配置: 极致涨停家数必须大于高潮涨停家数")
    return config


def _parse_stage_date(value: str, label: str) -> str:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"情绪周期配置: {label}必须是 YYYY-MM-DD 日期") from exc
    return parsed.isoformat()


def _normalize_cycle_stages(raw: Any, tab_key: str) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        raise ValueError(f"情绪周期配置: {tab_key} 的阶段设置必须是数组")
    stages: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError(f"情绪周期配置: {tab_key} 的阶段设置项必须是对象")
        fields: dict[str, str] = {}
        for key in ("name", "start", "end", "leader"):
            value = item.get(key, "")
            if value is None:
                value = ""
            if not isinstance(value, str):
                raise ValueError(f"情绪周期配置: {tab_key} 的阶段字段 {key} 必须是字符串")
            fields[key] = value.strip()
        if not fields["start"] or not fields["end"]:
            raise ValueError(f"情绪周期配置: {tab_key} 的阶段开始/结束时间不能为空")
        fields["start"] = _parse_stage_date(fields["start"], f"{tab_key} 阶段开始时间")
        fields["end"] = _parse_stage_date(fields["end"], f"{tab_key} 阶段结束时间")
        if fields["start"] > fields["end"]:
            raise ValueError(f"情绪周期配置: {tab_key} 的阶段开始时间不能晚于结束时间")
        stages.append(fields)
    stages.sort(key=lambda x: (x["start"], x["end"]))
    for prev, curr in zip(stages, stages[1:]):
        if curr["start"] <= prev["end"]:
            raise ValueError(f"情绪周期配置: {tab_key} 的阶段日期区间重叠")
    return stages


def _require_tab_key(key: Any, what: str) -> str:
    if not isinstance(key, str) or not key.strip():
        raise ValueError(f"情绪周期配置: {what}的分组 key 不能为空")
    return key


def normalize_cycle_config(raw: Any) -> dict[str, Any]:
    """校验并规范化情绪周期配置; 非法输入 fail-closed 抛 ValueError。"""
    if not isinstance(raw, dict):
        raise ValueError("情绪周期配置必须是 JSON 对象")

    modes_raw = raw.get("modes")
    if modes_raw is None:
        modes_raw = {}
    if not isinstance(modes_raw, dict):
        raise ValueError("情绪周期模式映射必须是 JSON 对象")
    modes: dict[str, str] = {}
    for key, value in modes_raw.items():
        tab_key = _require_tab_key(key, "周期模式")
        if value == "off":
            continue
        if value not in ("default", "custom"):
            raise ValueError(f"情绪周期配置: {tab_key} 的模式 {value!r} 非法")
        modes[tab_key] = value

    stages_raw = raw.get("manualStages")
    if stages_raw is None:
        stages_raw = {}
    if not isinstance(stages_raw, dict):
        raise ValueError("情绪周期手动阶段映射必须是 JSON 对象")
    manual_stages: dict[str, list[dict[str, str]]] = {}
    for key, value in stages_raw.items():
        tab_key = _require_tab_key(key, "手动阶段")
        if not isinstance(value, list):
            raise ValueError(f"情绪周期配置: {tab_key} 的手动阶段必须是数组")
        if not value:
            continue
        manual_stages[tab_key] = _normalize_cycle_stages(value, tab_key)

    for tab_key, mode in modes.items():
        if mode == "custom" and not manual_stages.get(tab_key):
            raise ValueError(f"情绪周期配置: {tab_key} 自定义模式至少需要设置一个阶段")

    configs_raw = raw.get("configs")
    if configs_raw is None:
        configs_raw = {}
    if not isinstance(configs_raw, dict):
        raise ValueError("情绪周期算法配置映射必须是 JSON 对象")
    configs: dict[str, dict[str, int]] = {}
    for key, value in configs_raw.items():
        tab_key = _require_tab_key(key, "算法配置")
        configs[tab_key] = _normalize_cycle_thresholds(value)

    hide_misc = raw.get("hideMisc", False)
    if not isinstance(hide_misc, bool):
        raise ValueError("情绪周期配置: 隐藏杂毛开关必须是布尔值")

    return {
        "modes": modes,
        "manualStages": manual_stages,
        "configs": configs,
        "hideMisc": hide_misc,
    }


def validate_cycle_document(doc: Any) -> None:
    """校验情绪周期配置文件结构 (供配置备份导入前校验)。"""
    if not isinstance(doc, dict):
        raise ValueError("情绪周期配置文件必须是 JSON 对象")
    if doc.get("version") != _CYCLE_CONFIG_VERSION:
        raise ValueError(f"不兼容的情绪周期配置版本: {doc.get('version')!r}")
    normalize_cycle_config(doc.get("config"))


def load_cycle(data_dir: Path) -> tuple[dict[str, Any], bool]:
    """读取情绪周期配置, 返回 (规范化配置, 文件是否存在)。坏文件降级为默认值。"""
    path = cycle_config_path(data_dir)
    if not path.is_file():
        return copy.deepcopy(_DEFAULT_CYCLE_CONFIG), False
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        validate_cycle_document(doc)
        return normalize_cycle_config(doc["config"]), True
    except Exception as exc:  # noqa: BLE001 - 配置损坏时降级默认, 不阻塞页面
        logger.warning("%s invalid, fallback to defaults: %s", _CYCLE_CONFIG_FILENAME, exc)
        return copy.deepcopy(_DEFAULT_CYCLE_CONFIG), True


def save_cycle(data_dir: Path, raw: Any) -> dict[str, Any]:
    """校验并原子写入情绪周期配置文件, 返回规范化后的配置。"""
    with _LOCK:
        config = normalize_cycle_config(raw)
        path = cycle_config_path(data_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        document = {"version": _CYCLE_CONFIG_VERSION, "config": config}
        atomic_write_text(path, json.dumps(document, ensure_ascii=False, indent=2))
        return config
