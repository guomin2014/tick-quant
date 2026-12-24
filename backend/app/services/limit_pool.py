"""涨跌停股票池服务 (fuyao 专有) — 连板梯队封单兜底 + 字段透传。

非路由数据集: tickflow 无对应能力, 直接经 custom_sources 调 fuyao provider;
fuyao 未配置时返回 source_unavailable 状态, 调用方降级为无池数据。

数据契约 (官方文档):
- 三池按日查询: limit-up-pool / limit-down-pool / limit-break-pool,
  item 字段各不相同 (涨停池带 seal_money/max_seal_money/open_times/
  limit_up_time/continue_day_cnt/limit_up_reason; 跌停池只有首末跌停时间;
  炸板池带 open_times/first_seal_time/last_seal_time)
- limit-up-ladder 无入参, 返回近 30 交易日连板矩阵
- 历史池数据不可变 → 按日落 JSON 缓存 (data/limit_pool/date=YYYY-MM-DD.json);
  当日不缓存 (seal_money/open_times 盘中滚动, 以现拉为准)
- 显式非交易日返回 code=1002 → 回退上一交易日并标记 state=fallback_prev

池数据只做叠加层: 不覆盖 signal_limit_up / consecutive_limit_ups 等
本地计算列, 仅补充封单判定 (depth5 缺失时) 与展示字段。
"""

from __future__ import annotations

import contextlib
import json
import logging
from datetime import date as date_cls
from pathlib import Path

from app.market_time import cn_today
from app.services.dragon_tiger import (
    _local_trading_days,
    _prev_trading_day,
    derive_thscode,
    resolve_trade_date,
)

logger = logging.getLogger(__name__)

_POOLS = ("up", "down", "break")
_POOL_DIR = "limit_pool"
_LADDER_CACHE = "ladder.json"


def _provider():
    from app.data_providers import custom as custom_sources

    if not custom_sources.is_custom_provider("fuyao"):
        return None
    return custom_sources.get_provider("fuyao")


def _items_of(data: dict) -> list[dict]:
    items = data.get("item") if isinstance(data, dict) else None
    return items if isinstance(items, list) else []


def _symbol_of(item: dict) -> str | None:
    """池行 → 项目 symbol; thscode 缺失时由 ticker 推导 (复用龙虎榜口径)。"""
    code = item.get("thscode")
    if isinstance(code, str) and code.strip():
        return code.strip()
    return derive_thscode(item.get("ticker"))


def _pool_map(data: dict) -> dict[str, dict]:
    """item 列表 → {symbol: item}; 不可识别代码的行丢弃。"""
    out: dict[str, dict] = {}
    dropped = 0
    for item in _items_of(data):
        if not isinstance(item, dict):
            continue
        sym = _symbol_of(item)
        if sym is None:
            dropped += 1
            continue
        out[sym] = item
    if dropped:
        logger.warning("涨跌停池 %d 条标的缺少可识别代码, 已跳过", dropped)
    return out


def _cache_path(data_dir: Path, d: date_cls) -> Path:
    return data_dir / _POOL_DIR / f"date={d.isoformat()}.json"


def _ladder_cache_path(data_dir: Path) -> Path:
    return data_dir / _POOL_DIR / _LADDER_CACHE


def _load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _store_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _fetch_pools(provider, iso: str | None) -> dict:
    """三池取齐。任一池失败抛 FuyaoError (整日失败, 不留半套缓存)。"""
    return {
        kind: getattr(provider, f"limit_{kind}_pool")(iso)
        for kind in _POOLS
    }


def get_limit_pool(data_dir: Path, target: date_cls | None = None) -> dict:
    """取涨跌停三池 (up/down/break)。返回给调用方的统一容器。

    state: ok | fallback_prev | source_unavailable | no_data
    up/down/break 均为 {symbol: item原始字段} 字典。
    """
    if target is None:
        days = _local_trading_days(data_dir)
        target = max(days) if days else None
    trade_date = resolve_trade_date(data_dir, target)
    today = cn_today()

    # 历史日缓存优先 (纯本地, 不触发插件注册表加载)
    if trade_date is not None and trade_date < today:
        cached = _load_json(_cache_path(data_dir, trade_date))
        if cached is not None:
            return cached

    provider = _provider()
    if provider is None:
        return {"state": "source_unavailable"}

    from app.plugins.fuyao.client import FuyaoError

    explicit = trade_date.isoformat() if trade_date is not None else None
    try:
        raw = _fetch_pools(provider, explicit)
        payload = {
            "state": "ok",
            "requested_date": explicit,
            # 池接口无 trade_date 字段; 显式日期即实际日期 (非交易日会 1002 走回退)
            "trade_date": explicit,
            "up": _pool_map(raw["up"]),
            "down": _pool_map(raw["down"]),
            "break": _pool_map(raw["break"]),
        }
        actual = trade_date
        if actual is not None and actual < today:
            with contextlib.suppress(OSError):
                _store_json(_cache_path(data_dir, actual), payload)
        return payload
    except FuyaoError as e:
        # 显式日期失败 (当日未发布 / 边界日) → 回退上一交易日一次
        if trade_date is not None:
            prev = _prev_trading_day(data_dir, trade_date)
            if prev is not None:
                try:
                    cached_prev = _load_json(_cache_path(data_dir, prev))
                    if cached_prev is not None:
                        base = dict(cached_prev)
                        base.pop("state", None)
                        return {**base, "state": "fallback_prev",
                                "requested_date": explicit}
                    raw_prev = _fetch_pools(provider, prev.isoformat())
                    base = {
                        "requested_date": prev.isoformat(),
                        "trade_date": prev.isoformat(),
                        "up": _pool_map(raw_prev["up"]),
                        "down": _pool_map(raw_prev["down"]),
                        "break": _pool_map(raw_prev["break"]),
                    }
                    with contextlib.suppress(OSError):
                        _store_json(_cache_path(data_dir, prev), {**base, "state": "ok"})
                    return {**base, "state": "fallback_prev",
                            "requested_date": explicit}
                except FuyaoError:
                    pass
        logger.warning("涨跌停池拉取失败: %s", e)
        return {"state": "no_data", "message": str(e)}


def get_ladder_matrix(data_dir: Path) -> dict:
    """连板天梯矩阵 (近 30 交易日)。按日缓存, 当日已拉则复用。

    返回 {state, fetched_date, window, days:{date_str: {boards:...}}}。
    """
    today = cn_today()
    cached = _load_json(_ladder_cache_path(data_dir))
    if isinstance(cached, dict) and cached.get("fetched_date") == today.isoformat():
        return cached

    provider = _provider()
    if provider is None:
        return {"state": "source_unavailable"}

    from app.plugins.fuyao.client import FuyaoError

    try:
        data = provider.limit_up_ladder()
    except FuyaoError as e:
        logger.warning("连板天梯拉取失败: %s", e)
        return {"state": "no_data", "message": str(e)}

    days: dict[str, dict] = {}
    for entry in data.get("item") or []:
        if not isinstance(entry, dict):
            continue
        day = entry.get("date")
        if isinstance(day, str) and day:
            days[day] = {"boards": entry.get("boards") or {}}
    payload = {
        "state": "ok",
        "fetched_date": today.isoformat(),
        "window": data.get("window") or {},
        "days": days,
    }
    with contextlib.suppress(OSError):
        _store_json(_ladder_cache_path(data_dir), payload)
    return payload
