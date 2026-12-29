"""涨跌停股票池服务 (fuyao 专有) — 连板梯队封单兜底 + 字段透传。

非路由数据集: tickflow 无对应能力, 直接经 custom_sources 调 fuyao provider;
fuyao 未配置时返回 source_unavailable 状态, 调用方降级为无池数据。

数据契约 (官方文档):
- 三池按日查询: limit-up-pool / limit-down-pool / limit-break-pool,
  item 字段各不相同 (涨停池带 seal_money/max_seal_money/open_times/
  limit_up_time/continue_day_cnt/limit_up_reason; 跌停池只有首末跌停时间;
  炸板池带 open_times/first_seal_time/last_seal_time)
- limit-up-ladder 无入参, 返回近 30 交易日连板矩阵
- 三池独立存储: limit_pool/{up|down|break}/date=YYYY-MM-DD.json, 各池
  独立拉取/独立缓存/独立失败隔离 (单池失败不影响其余两池);
  历史数据不可变 → 按日落盘; 当日不缓存 (seal_money/open_times 盘中
  滚动, 以现拉为准); 旧版合并文件 limit_pool/date=*.json 读时兼容
- 显式非交易日返回 code=1002 → 该池回退上一交易日并标记 state=fallback_prev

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


def _pool_cache_path(data_dir: Path, kind: str, d: date_cls) -> Path:
    return data_dir / _POOL_DIR / kind / f"date={d.isoformat()}.json"


def _legacy_cache_path(data_dir: Path, d: date_cls) -> Path:
    """旧版三池合并文件 (limit_pool/date=*.json), 仅作读兼容。"""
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


def _load_pool_cache(data_dir: Path, kind: str, d: date_cls) -> dict | None:
    """读单池按日缓存。新布局 {state, trade_date, items:{symbol:item}} 优先;
    旧合并文件命中时提取对应池切片, 语义等价。"""
    cached = _load_json(_pool_cache_path(data_dir, kind, d))
    if isinstance(cached, dict) and isinstance(cached.get("items"), dict):
        return cached
    legacy = _load_json(_legacy_cache_path(data_dir, d))
    if isinstance(legacy, dict) and legacy.get("state") in ("ok", "fallback_prev"):
        items = legacy.get(kind)
        return {
            "state": legacy.get("state"),
            "requested_date": legacy.get("requested_date"),
            "trade_date": legacy.get("trade_date"),
            "items": items if isinstance(items, dict) else {},
        }
    return None


def _get_pool(
    data_dir: Path, provider_fn, kind: str, trade_date: date_cls | None, today: date_cls
) -> tuple[dict, dict]:
    """取单池数据 → (items_map, meta)。meta.state:
    ok | fallback_prev | no_data | source_unavailable。
    provider_fn 为惰性 provider 工厂: 缓存命中时不触发插件注册表加载。"""
    explicit = trade_date.isoformat() if trade_date is not None else None

    # 历史日缓存优先 (纯本地, 不触发插件注册表加载)
    if trade_date is not None and trade_date < today:
        cached = _load_pool_cache(data_dir, kind, trade_date)
        if cached is not None:
            return cached["items"], {
                "state": cached.get("state") or "ok",
                "requested_date": cached.get("requested_date") or explicit,
                "trade_date": cached.get("trade_date") or explicit,
            }

    provider = provider_fn()
    if provider is None:
        return {}, {"state": "source_unavailable"}

    from app.plugins.fuyao.client import FuyaoError

    def _fetch(iso: str | None) -> dict | None:
        return _pool_map(getattr(provider, f"limit_{kind}_pool")(iso))

    try:
        items = _fetch(explicit)
        meta = {"state": "ok", "requested_date": explicit, "trade_date": explicit}
        if trade_date is not None:
            # 历史日与当日都落盘: 历史日供后续免拉取, 当日缓存供远程失败兜底
            # (当日读路径仍远程优先, 保证盘中池数据实时性)
            with contextlib.suppress(OSError):
                _store_json(_pool_cache_path(data_dir, kind, trade_date), {**meta, "items": items})
        return items, meta
    except FuyaoError as e:
        # 显式日期失败 (当日未发布 / 边界日): 当日先尝试当天缓存, 再回退上一交易日一次
        if trade_date is not None:
            if trade_date >= today:
                today_cached = _load_pool_cache(data_dir, kind, trade_date)
                if today_cached is not None and today_cached.get("items"):
                    return today_cached["items"], {
                        "state": "ok",
                        "cached": True,
                        "requested_date": explicit,
                        "trade_date": today_cached.get("trade_date") or explicit,
                    }
            prev = _prev_trading_day(data_dir, trade_date)
            if prev is not None:
                prev_cached = _load_pool_cache(data_dir, kind, prev)
                if prev_cached is None:
                    try:
                        prev_items = _fetch(prev.isoformat())
                    except FuyaoError:
                        prev_items = None
                    if prev_items is not None:
                        prev_meta = {
                            "state": "ok",
                            "requested_date": prev.isoformat(),
                            "trade_date": prev.isoformat(),
                        }
                        with contextlib.suppress(OSError):
                            _store_json(
                                _pool_cache_path(data_dir, kind, prev),
                                {**prev_meta, "items": prev_items},
                            )
                        prev_cached = {**prev_meta, "items": prev_items}
                if prev_cached is not None:
                    return prev_cached["items"], {
                        "state": "fallback_prev",
                        "requested_date": explicit,
                        "trade_date": prev_cached.get("trade_date") or prev.isoformat(),
                    }
        logger.warning("涨跌停池 %s 拉取失败: %s", kind, e)
        return {}, {"state": "no_data", "message": str(e)}


def get_limit_pool(data_dir: Path, target: date_cls | None = None) -> dict:
    """取涨跌停三池 (up/down/break)。返回给调用方的统一容器。

    state: ok | fallback_prev | partial | no_data | source_unavailable
    (partial = 部分池成功部分池失败; pool_states 给出各池明细)
    up/down/break 均为 {symbol: item原始字段} 字典。
    """
    if target is None:
        days = _local_trading_days(data_dir)
        target = max(days) if days else None
    trade_date = resolve_trade_date(data_dir, target)
    today = cn_today()
    explicit = trade_date.isoformat() if trade_date is not None else None

    provider_cache: dict[str, object] = {}

    def _lazy_provider():
        if "p" not in provider_cache:
            provider_cache["p"] = _provider()
        return provider_cache["p"]

    per = {
        kind: _get_pool(data_dir, _lazy_provider, kind, trade_date, today)
        for kind in _POOLS
    }
    states = {kind: meta["state"] for kind, (_, meta) in per.items()}

    if all(s == "source_unavailable" for s in states.values()):
        return {"state": "source_unavailable"}

    data_states = {"ok", "fallback_prev"}
    if not any(s in data_states for s in states.values()):
        msg = next(
            (meta.get("message") for _, meta in per.values() if meta.get("message")),
            None,
        )
        out = {"state": "no_data"}
        if msg:
            out["message"] = msg
        return out

    n_fallback = sum(1 for s in states.values() if s == "fallback_prev")
    n_missing = sum(1 for s in states.values() if s not in data_states)
    if n_missing:
        state = "partial"
    elif n_fallback:
        state = "fallback_prev"
    else:
        state = "ok"

    actual_dates = {
        meta.get("trade_date") for _, meta in per.values() if meta.get("trade_date")
    }
    payload = {
        "state": state,
        "requested_date": explicit,
        "trade_date": actual_dates.pop() if len(actual_dates) == 1 else explicit,
        "up": per["up"][0],
        "down": per["down"][0],
        "break": per["break"][0],
        "pool_states": {
            kind: {"state": meta["state"], "trade_date": meta.get("trade_date")}
            for kind, (_, meta) in per.items()
        },
    }
    return payload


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
