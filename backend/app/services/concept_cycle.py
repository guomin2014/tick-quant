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
  - 候选 R: 断板日 boards∈{1,2} 的低位标的 (break 来源), 或震荡期间新出生的
    首板 (osc 来源); 断板日已 ≥3 板的并行股不算候选。
  - 接力确认: 候选连板达到 relay_min_boards (默认4板, 可配置) 且板数唯一最高;
    osc 来源还需强信号 —— 出生即一字板、连板超过上一阶段峰值, 或首板/2板当天
    为题材高潮 (涨停个股 >= osc_climax_ups, 默认7只, 0 表示不要求), 否则只算补涨。
  - 趋势龙 (大流通市值 + 高连板 + 多段涨停) 不参与接力/龙头竞选。
  - 退潮条件: 旧龙头连续跌停 >= down_streak; 连续震荡超过 oscillation_days
    日且期间无新首板; 或旧龙头连续负反馈 (跌幅 <= fade_neg_pct) 且无连板接力。
  - 每个阶段区间内每个交易日输出情绪标签 (启动/冰点/分歧/修复/极致/高潮/发酵/分化)
    及涨停/跌停数; 阶段成员按 梯队角色 (主龙/趋势龙/辅龙/后排/跟风/补涨/补涨龙/杂毛)
    分组。情绪标签阈值可配置: 涨停 >= extreme_ups 为极致, >= climax_ups 为高潮;
    跌停 > ice_point_downs 且龙头当日仍涨停时, 昨日涨停个股有一半继续涨停判分化,
    否则判分歧; 龙头断板/跌停或跌停 == ice_point_downs 判冰点。
  - 新阶段于旧龙头断板日启动 (或新龙头首板日), 当日事件为卡位龙/补位龙启动;
    确认进入新阶段后, 观测期内事件归入新阶段且个股列只显示龙头。
  - 数据窗口结束仍未退潮/确认 → 保持进行中。
  - 概念分组从首次出现日 (窗口内该分组概念首次有涨停归属) 开始分析,
    首次出现前的行情不参与阶段划分。

数据全部来自本地: kline_daily_enriched (连板/跌停/成交额/换手率/收盘),
ext_limit_up_concept (概念归属/涨停类型, 仅涨停日有记录), limit_pool/up
(封单/涨停时间, 仅近 ~48 天有缓存, 更早日期字段为 null), instruments (股本→市值)。

结果按概念缓存到 data/concept_leader_cycle/<概念文件>.json (每个概念仅一个文件,
新建/编辑/刷新都覆盖同一文件), 记录内 fingerprint 为参数指纹; as_of 为新鲜度基线,
窗口推进后由前端提示重新分析。
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import re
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
_UNSAFE_NAME_RE = re.compile(r"[^\w\u4e00-\u9fff.-]+")


# ================================================================
# 缓存 (与 concept_leader_ai 同模式)
# ================================================================

def normalize_manual_stages(raw: Any) -> list[dict[str, str]]:
    """手动阶段划分规范化: [{name,start,end,leader}] 按 (start,end) 排序去重。

    供指纹与状态机共用同一口径; 日期合法性由状态机侧校验。
    """
    out: list[dict[str, str]] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        spec = {
            "name": str(item.get("name") or "").strip(),
            "start": str(item.get("start") or "").strip(),
            "end": str(item.get("end") or "").strip(),
            "leader": str(item.get("leader") or "").strip(),
        }
        if spec["start"] and spec["end"]:
            out.append(spec)
    out.sort(key=lambda x: (x["start"], x["end"]))
    return out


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
    manual_stages: list[Any] | None = None,
) -> str:
    payload = {
        # 状态机口径版本: 规则变更时递增, 使旧缓存自动失效
        "logic_version": 23,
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
    specs = normalize_manual_stages(manual_stages)
    if specs:
        payload["manual_stages"] = specs
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]


def _cache_path(data_dir: Path, tab_key: str) -> Path:
    """每个概念一个缓存文件: 路径仅由 tab_key 决定, 新建/编辑/刷新都覆盖同一文件。"""
    key = str(tab_key or "").strip()
    stem = _UNSAFE_NAME_RE.sub("_", key).strip("._-")[:80] or "tab"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
    return data_dir / _CACHE_DIR / f"{stem}_{digest}.json"


def _read_cache_file(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("cycle cache read failed: %s", exc)
        return None
    if not isinstance(record, dict) or record.get("chains") is None:
        return None
    return record


def load_cycle(
    data_dir: Path,
    fp: str | None = None,
    tab_key: str | None = None,
) -> dict[str, Any] | None:
    """读取概念周期缓存。

    - 指定 tab_key: 读取该概念的单一缓存文件; 传入 fp 时要求记录内指纹一致
      (参数/配置变化后指纹不同视为未命中, 由调用方重建并覆盖同一文件)。
    - 仅指定 fp: 兼容按指纹查找 (编辑/刷新旧调用方), 先查旧指纹文件再扫描概念文件。
    """
    if tab_key:
        record = _read_cache_file(_cache_path(data_dir, tab_key))
        if record is None:
            return None
        if fp and record.get("fingerprint") != fp:
            return None
        return record
    if not fp:
        return None
    legacy = _read_cache_file(data_dir / _CACHE_DIR / f"{fp}.json")
    if legacy is not None and legacy.get("fingerprint") in (None, fp):
        return legacy
    root = data_dir / _CACHE_DIR
    if not root.exists():
        return None
    for path in sorted(root.glob("*.json")):
        record = _read_cache_file(path)
        if record is not None and record.get("fingerprint") == fp:
            return record
    return None


def save_cycle(data_dir: Path, fp: str, record: dict[str, Any]) -> None:
    """写入概念缓存: 同一概念始终覆盖同一个文件 (记录内 fingerprint 随参数更新)。"""
    tab_key = str(record.get("tab_key") or "").strip()
    path = _cache_path(data_dir, tab_key) if tab_key else data_dir / _CACHE_DIR / f"{fp}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


# ================================================================
# 手动编辑: 角色标记 / 事件字段 / 连板龙切换 (直接改写已存记录)
# ================================================================

MANUAL_ROLES = {
    "leader", "trend", "aux", "rear", "follow", "patch", "patch_leader", "misc",
}
_EDITABLE_EVENT_FIELDS = ("sentiment", "event", "verdict")


def _find_stage(chains: list[dict[str, Any]], chain_no: Any, stage_no: Any):
    for ch in chains or []:
        if ch.get("chain") != chain_no:
            continue
        for st in ch.get("stages") or []:
            if st.get("stage") == stage_no:
                return ch, st
    return None, None


def _boards_on_date(record: dict[str, Any], sym: str, d: str) -> int | None:
    """从记录内 member series 取某股某日连板数; 无数据返回 None。"""
    s = (record.get("series") or {}).get(sym)
    if not s:
        return None
    dates = s.get("dates") or []
    boards = s.get("boards") or []
    try:
        i = dates.index(d)
    except ValueError:
        return None
    if i >= len(boards):
        return None
    b = boards[i]
    return int(b) if isinstance(b, (int, float)) else None


def apply_cycle_edits(
    record: dict[str, Any],
    member_role: dict[str, Any] | None = None,
    event_edits: list[dict[str, Any]] | None = None,
) -> bool:
    """对已缓存的周期记录应用手动修改, 返回是否有实际改动。

    member_role: {chain, stage, symbol, role} — role 为 MANUAL_ROLES 之一时写入
      member.manual_role (None/空 → 清除标记); role=='leader' 时同步切换
      stage.leader, 并把该阶段事件中原龙头的个股/名称/板数改写为新龙头。
    event_edits: [{date, sentiment?, event?, verdict?}] — 按日期改事件行字段。
    """
    changed = False
    chains = record.get("chains") or []
    events = record.get("events") or []

    if member_role:
        ch, st = _find_stage(
            chains, member_role.get("chain"), member_role.get("stage"),
        )
        sym = member_role.get("symbol")
        role = member_role.get("role")
        member = None
        if st is not None and sym:
            for m in st.get("members") or []:
                if m.get("symbol") == sym:
                    member = m
                    break
        if member is not None:
            if role in MANUAL_ROLES:
                if member.get("manual_role") != role:
                    member["manual_role"] = role
                    changed = True
                if role == "leader":
                    changed = _switch_stage_leader(
                        record, ch, st, member, events,
                    ) or changed
            elif role in (None, "") and member.pop("manual_role", None) is not None:
                changed = True

    for ed in event_edits or []:
        d = ed.get("date")
        if not d:
            continue
        ev = next((e for e in events if e.get("date") == d), None)
        if ev is None:
            continue
        for f in _EDITABLE_EVENT_FIELDS:
            if f in ed and ed[f] is not None and ev.get(f) != ed[f]:
                ev[f] = ed[f]
                changed = True

    return changed


def _switch_stage_leader(
    record: dict[str, Any],
    ch: dict[str, Any],
    st: dict[str, Any],
    member: dict[str, Any],
    events: list[dict[str, Any]],
) -> bool:
    """把阶段龙头切换为 member.symbol: 更新 stage.leader、当日事件个股列、
    daily 行与 current/overview 中指向旧龙头的引用。"""
    sym = member.get("symbol")
    old = st.get("leader")
    if not sym or old == sym:
        return False
    name = member.get("name") or sym.split(".")[0]
    st["leader"] = sym
    chain_no, stage_no = ch.get("chain"), st.get("stage")

    def _rewrite(e: dict[str, Any]) -> None:
        if (
            e.get("chain") != chain_no
            or e.get("stage") != stage_no
            or e.get("symbol") != old
        ):
            return
        e["symbol"] = sym
        e["name"] = name
        b = _boards_on_date(record, sym, str(e.get("date") or ""))
        e["boards"] = f"{b}板" if b else ""

    for e in events:
        _rewrite(e)
        for sub in e.get("sub_events") or []:
            _rewrite(sub)
    for r in record.get("daily") or []:
        if (
            r.get("chain") == chain_no
            and r.get("stage") == stage_no
            and r.get("leader") == old
        ):
            r["leader"] = sym
            r["leader_name"] = name

    cur = record.get("current") or {}
    if cur.get("leader") == old and cur.get("chain") == chain_no and cur.get("stage") == stage_no:
        cur["leader"] = sym

    chains = record.get("chains") or []
    if chains:
        last_ch, last_st = chains[-1], (chains[-1].get("stages") or [{}])[-1]
        if ch is last_ch and st is last_st:
            ov = record.get("overview") or {}
            if ov.get("leader") == old:
                ov["leader"] = sym
                ov["leader_name"] = name
    return True


def collect_leader_overrides(record: dict[str, Any]) -> list[dict[str, Any]]:
    """收集记录中所有 manual_role=='leader' 的成员, 作为重算时的龙头覆盖。"""
    out: list[dict[str, Any]] = []
    for ch in record.get("chains") or []:
        for st in ch.get("stages") or []:
            for m in st.get("members") or []:
                if m.get("manual_role") == "leader" and m.get("symbol"):
                    out.append({
                        "chain": ch.get("chain"),
                        "stage": st.get("stage"),
                        "symbol": m.get("symbol"),
                    })
    return out


def reapply_manual_marks(old_record: dict[str, Any], new_record: dict[str, Any]) -> None:
    """重算后把旧记录的成员类型标记 (manual_role) 按 (链,阶段,标的) 贴回新记录。

    标记目标在新阶段中不存在时自然丢弃; 事件行手动编辑不回贴
    (日期可能已随阶段调整漂移)。
    """
    marks: dict[tuple[Any, Any, Any], str] = {}
    for ch in old_record.get("chains") or []:
        for st in ch.get("stages") or []:
            for m in st.get("members") or []:
                r = m.get("manual_role")
                if r in MANUAL_ROLES:
                    marks[(ch.get("chain"), st.get("stage"), m.get("symbol"))] = r
    if not marks:
        return
    for ch in new_record.get("chains") or []:
        for st in ch.get("stages") or []:
            for m in st.get("members") or []:
                key = (ch.get("chain"), st.get("stage"), m.get("symbol"))
                if key in marks:
                    m["manual_role"] = marks[key]


def refresh_window_days(
    repo: Any,
    old_record: dict[str, Any],
    saved_window_days: int,
) -> int:
    """刷新时扩展窗口天数, 使新窗口仍从旧记录 window_start 开始 (保留历史阶段日期)。"""
    from app.repository import enriched_partition_dates

    svc = ConceptLeaderService(repo)
    latest = svc.latest_date()
    if latest is None:
        return int(saved_window_days)
    dates = enriched_partition_dates(Path(repo.store.data_dir), "stock", end=latest)
    start = old_record.get("window_start")
    if start:
        covered = [d for d in dates if d.isoformat() >= str(start)]
        if covered:
            return max(int(saved_window_days), len(covered))
    return int(saved_window_days)


def _merge_cycle_series(
    old_series: dict[str, Any] | None,
    new_series: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """合并旧/新成员逐日序列: 同一日期以新结果为准, 保留旧结果中的历史日期。"""
    old_series = old_series or {}
    new_series = new_series or {}
    out: dict[str, dict[str, Any]] = {}
    for sym in sorted(set(old_series) | set(new_series)):
        old_s = old_series.get(sym) or {}
        new_s = new_series.get(sym) or {}
        old_dates = list(old_s.get("dates") or [])
        new_dates = list(new_s.get("dates") or [])
        old_idx = {d: i for i, d in enumerate(old_dates)}
        new_idx = {d: i for i, d in enumerate(new_dates)}
        dates = sorted(set(old_dates) | set(new_dates))
        if not dates:
            continue
        rec: dict[str, Any] = {"dates": dates}
        for field in ("close", "up", "boards"):
            old_vals = list(old_s.get(field) or [])
            new_vals = list(new_s.get(field) or [])
            vals: list[Any] = []
            for d in dates:
                if d in new_idx:
                    i = new_idx[d]
                    vals.append(new_vals[i] if i < len(new_vals) else None)
                else:
                    i = old_idx[d]
                    vals.append(old_vals[i] if i < len(old_vals) else None)
            rec[field] = vals
        out[sym] = rec
    return out


def merge_refreshed_cycle(
    old_record: dict[str, Any],
    fresh_record: dict[str, Any],
) -> dict[str, Any]:
    """只刷新最后一个阶段: 保留旧记录中最后一个阶段之前的所有链/阶段/事件/日情绪,
    最后一个阶段及之后的数据采用新计算结果 (新增交易日自然纳入最后阶段)。"""
    old_chains = old_record.get("chains") or []
    fresh_chains = fresh_record.get("chains") or []
    last_ch = old_chains[-1] if old_chains else None
    last_st = ((last_ch or {}).get("stages") or [])[-1] if last_ch else None
    if last_ch is None or last_st is None:
        merged = copy.deepcopy(fresh_record)
        merged["params"] = copy.deepcopy(old_record.get("params") or fresh_record.get("params") or {})
        return merged

    c_no = last_ch.get("chain")
    s_no = last_st.get("stage")
    fresh_ch = next((ch for ch in fresh_chains if ch.get("chain") == c_no), None)
    fresh_has_split = any(
        st.get("stage") == s_no for st in (fresh_ch or {}).get("stages") or []
    )
    if fresh_ch is None or not fresh_has_split:
        # 新结果与旧记录阶段结构无法对齐时退回全量新结果 (仍由调用方回贴手动标记)
        merged = copy.deepcopy(fresh_record)
        merged["params"] = copy.deepcopy(old_record.get("params") or fresh_record.get("params") or {})
        return merged

    merged = copy.deepcopy(fresh_record)
    merged_chains: list[dict[str, Any]] = []
    for ch in old_chains:
        c = ch.get("chain")
        if c is None or c < c_no:
            merged_chains.append(copy.deepcopy(ch))
        elif c == c_no:
            preserved_stages = [
                copy.deepcopy(st) for st in ch.get("stages") or []
                if (st.get("stage") or 0) < s_no
            ]
            tail_stages = [
                st for st in fresh_ch.get("stages") or []
                if (st.get("stage") or 0) >= s_no
            ]
            new_ch = copy.deepcopy(fresh_ch)
            new_ch["stages"] = preserved_stages + tail_stages
            if new_ch["stages"]:
                merged_chains.append(new_ch)
    for ch in fresh_chains:
        if (ch.get("chain") or 0) > c_no:
            merged_chains.append(copy.deepcopy(ch))
    merged["chains"] = merged_chains

    def _is_tail(rec: dict[str, Any]) -> bool:
        c, s = rec.get("chain"), rec.get("stage")
        if c is None or s is None:
            return False
        return c > c_no or (c == c_no and s >= s_no)

    old_events = [copy.deepcopy(e) for e in old_record.get("events") or [] if not _is_tail(e)]
    tail_events = [copy.deepcopy(e) for e in fresh_record.get("events") or [] if _is_tail(e)]
    merged["events"] = sorted(old_events + tail_events, key=lambda e: str(e.get("date") or ""))

    old_daily = [copy.deepcopy(r) for r in old_record.get("daily") or [] if not _is_tail(r)]
    tail_daily = [copy.deepcopy(r) for r in fresh_record.get("daily") or [] if _is_tail(r)]
    merged["daily"] = sorted(old_daily + tail_daily, key=lambda r: str(r.get("date") or ""))

    merged["series"] = _merge_cycle_series(
        old_record.get("series"), fresh_record.get("series"),
    )
    merged["params"] = copy.deepcopy(
        old_record.get("params") or fresh_record.get("params") or {}
    )
    return merged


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
    theme: str = "",
) -> tuple[dict[tuple[str, date], dict[str, Any]], dict[str, str]]:
    """ext_limit_up_concept 窄读 (仅涨停日有记录)。

    Returns:
        cells: (sym, day) -> {
            "concepts": [映射后分组], "raw_concepts": [...],
            "reason": 涨停类型字符串, "abnormal_reason": 分组涨停/异动原因,
        }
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
                    pl.col("abnormal_reason").cast(pl.Utf8).alias("abnormal_reason")
                    if "abnormal_reason" in cols
                    else pl.lit(None, dtype=pl.Utf8).alias("abnormal_reason")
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
                (sym, day),
                {"concepts": [], "raw_concepts": [], "reason": "", "abnormal_reason": ""},
            )
            if concept not in cell["raw_concepts"]:
                cell["raw_concepts"].append(concept)
            mapped = _apply_mapping(concept, day, mappings)
            if mapped not in cell["concepts"]:
                cell["concepts"].append(mapped)
            if not cell["reason"] and row.get("reason"):
                cell["reason"] = str(row["reason"])
            abn = str(row.get("abnormal_reason") or "").strip()
            # 优先取当前分组对应的涨停原因; 无匹配分组时保留首个非空原因兜底
            if abn and (mapped == theme or not cell["abnormal_reason"]):
                cell["abnormal_reason"] = abn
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
    relay_min_boards: int = 4,
    drive_min_ups: int = 3,
    oscillation_days: int = 3,
    down_streak: int = 2,
    fade_limit_downs: int = 3,
    divergence_min_breaks: int = 3,
    divergence_min_downs: int = 3,
    fade_member_ratio: float = 0.15,
    divergence_break_ratio: float = 0.5,
    divergence_down_ratio: float = 0.05,
    trend_mcap: float = 100e8,
    trend_min_boards: int = 5,
    trend_min_runs: int = 2,
    aux_count: int = 2,
    aux_min_ret: float = 0.25,
    follow_days: int = 5,
    ice_point_downs: int = 5,
    climax_ratio: float = 0.5,
    climax_min_ups: int = 5,
    climax_ups: int = 7,
    extreme_ups: int = 15,
    osc_climax_ups: int = 7,
    yizi_min: int = 3,
    fade_neg_days: int = 2,
    fade_neg_pct: float = -0.05,
    leader_overrides: list[dict[str, Any]] | None = None,
    manual_stages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """构建题材接力周期分析; 失败返回 {"error": ...}。

    leader_overrides: [{chain, stage, symbol}] — 手动指定的阶段龙头,
    命中阶段槽位时覆盖算法选出的龙头 (刷新手动标记用)。
    manual_stages: [{name,start,end,leader}] — 手动阶段划分, 非空时
    跳过自动状态机按给定区间构建阶段。
    """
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
    ext_cells, ext_names = _load_ext(data_dir, cal_date_objs, sym_set, mappings, theme)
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
                # 涨停原因取「涨停股池：按概念分组」对应分组的 abnormal_reason;
                # 缺失时回退到涨停池原因/类型
                "reason": (
                    ext.get("abnormal_reason")
                    or str(pool_item.get("limit_up_reason") or "")
                    or ext.get("reason")
                    or ""
                ),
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
        drive_min_ups=drive_min_ups,
        oscillation_days=oscillation_days,
        down_streak=down_streak,
        fade_limit_downs=fade_limit_downs,
        divergence_min_breaks=divergence_min_breaks,
        divergence_min_downs=divergence_min_downs,
        fade_member_ratio=fade_member_ratio,
        divergence_break_ratio=divergence_break_ratio,
        divergence_down_ratio=divergence_down_ratio,
        trend_mcap=trend_mcap,
        trend_min_boards=trend_min_boards,
        trend_min_runs=trend_min_runs,
        aux_count=aux_count,
        aux_min_ret=aux_min_ret,
        follow_days=follow_days,
        ice_point_downs=ice_point_downs,
        climax_ratio=climax_ratio,
        climax_min_ups=climax_min_ups,
        climax_ups=climax_ups,
        extreme_ups=extreme_ups,
        osc_climax_ups=osc_climax_ups,
        yizi_min=yizi_min,
        fade_neg_days=fade_neg_days,
        fade_neg_pct=fade_neg_pct,
        analysis_start=analysis_start,
        leader_overrides=leader_overrides,
        manual_stages=manual_stages,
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
            "drive_min_ups": drive_min_ups,
            "oscillation_days": oscillation_days,
            "down_streak": down_streak,
            "fade_limit_downs": fade_limit_downs,
            "divergence_min_breaks": divergence_min_breaks,
            "divergence_min_downs": divergence_min_downs,
            "fade_member_ratio": fade_member_ratio,
            "divergence_break_ratio": divergence_break_ratio,
            "divergence_down_ratio": divergence_down_ratio,
            "trend_mcap": trend_mcap,
            "trend_min_boards": trend_min_boards,
            "aux_count": aux_count,
            "aux_min_ret": aux_min_ret,
            "follow_days": follow_days,
            "ice_point_downs": ice_point_downs,
            "climax_ratio": climax_ratio,
            "climax_ups": climax_ups,
            "extreme_ups": extreme_ups,
            "osc_climax_ups": osc_climax_ups,
            "yizi_min": yizi_min,
            "fade_neg_days": fade_neg_days,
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
    relay_min_boards: int = 4,
    drive_min_ups: int = 3,
    oscillation_days: int = 3,
    down_streak: int,
    fade_limit_downs: int,
    divergence_min_breaks: int,
    divergence_min_downs: int,
    fade_member_ratio: float,
    divergence_break_ratio: float,
    divergence_down_ratio: float,
    trend_mcap: float = 100e8,
    trend_min_boards: int = 5,
    trend_min_runs: int = 2,
    aux_count: int = 2,
    aux_min_ret: float = 0.25,
    follow_days: int = 5,
    ice_point_downs: int = 5,
    climax_ratio: float = 0.5,
    climax_min_ups: int = 5,
    climax_ups: int = 7,
    extreme_ups: int = 15,
    osc_climax_ups: int = 7,
    yizi_min: int = 3,
    fade_neg_days: int = 2,
    fade_neg_pct: float = -0.05,
    analysis_start: str = "",
    leader_overrides: list[dict[str, Any]] | None = None,
    manual_stages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """核心状态机。返回 {chains, events, current, overview, series}。

    manual_stages: [{name,start,end,leader}] — 手动阶段划分, 非空时跳过
    自动状态机, 按给定区间与锚定龙头直接构建单链多阶段; 断板后至阶段
    末的震荡观察期候选池仍按补涨口径归入 patch_pool。

    规则口径:
    - 带动性: 当日题材涨停家数 >= drive_min_ups (默认3) 视为有带动性;
      龙头首板日无带动性时, 阶段起点用其本轮首次有带动性的交易日。
    - 阶段起点: 龙头本轮首次有带动性的交易日; 不得早于旧龙头断板日
      (先于断板日启动的卡位龙头截断到断板日)。阶段编号全局单调递增。
    - 阶段终点: 龙头断板日 (收盘未涨停) 或失去领涨日; 有下一阶段时,
      本阶段终点 = 下一阶段起点前一个交易日; 否则震荡期归入本阶段。
    - 下一阶段候选: 断板当天 boards∈{1,2} 的标的; 震荡期间新出生的首板
      同样进入观察池。候选按本轮完整连板高度择优, 最优候选连板达到
      relay_min_boards (默认4板) 才确认接力, 进入下一阶段; 强势候选发育期间
      旧龙头连续跌停不提前判退潮。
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

    def _holds(sym: str, d: str) -> bool:
        """龙头序列「视为延续」: 涨停且归属本组, 或当日炸板且收红。

        炸板未回封但收红不打断龙头序列, 只影响起点回溯, 不计入连板数。
        """
        cell = series[sym].get(d)
        if not cell:
            return False
        if cell.get("up") and participates(sym, d):
            return True
        pct = cell.get("pct")
        return bool(cell.get("zhaban")) and (pct is None or pct > 0)

    _seq_cache: dict[tuple[str, str], int] = {}

    def seq_days(sym: str, d: str) -> int:
        """本轮涨停序列的活跃交易日数 (炸板收红日计入, 但不计连板数)。

        与 boards_on 的区别: boards_on 是严格连板数 (炸板即归零),
        seq_days 度量「本轮起涨以来持续活跃的天数」, 用于龙头高度比较,
        避免龙头炸板一天后被低板杂毛误判失领。
        """
        key = (sym, d)
        if key in _seq_cache:
            return _seq_cache[key]
        i = day_idx[d]
        cnt = 0
        while i >= 0:
            dd = cal_days[i]
            if not _holds(sym, dd):
                break
            cnt += 1
            i -= 1
        _seq_cache[key] = cnt
        return cnt

    def run_start_idx(sym: str, idx: int) -> int:
        """从 cal 下标 idx 向前找该股涨停序列的起点 (炸板收红日不断开)。"""
        while idx > 0:
            prev = cal_days[idx - 1]
            if not _holds(sym, prev):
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

    def _has_drive(d: str) -> bool:
        """当日题材涨停家数达到带动性下限 (drive_min_ups, 默认 3 只)。"""
        if drive_min_ups <= 0:
            return True
        return len(part_boards.get(d) or {}) >= drive_min_ups

    def _drive_start_idx(sym: str, upto: int) -> int | None:
        """sym 本轮涨停序列中截至 upto 首个有带动性的交易日下标。"""
        start = max(run_start_idx(sym, upto), win_lo)
        for t in range(start, upto + 1):
            dd = cal_days[t]
            if not _has_drive(dd):
                continue
            cell = series[sym].get(dd) or {}
            if cell.get("up") and participates(sym, dd):
                return t
        return None

    # ---- 趋势龙预识别: 大流通市值 + 高连板 + 多段涨停, 不参与接力/龙头竞选 ----
    def _limit_run_count(sym: str) -> int:
        runs = 0
        in_run = False
        for d in cal_days:
            cell = series[sym].get(d)
            ok = bool(cell and cell.get("up") and participates(sym, d))
            if ok and not in_run:
                runs += 1
            in_run = ok
        return runs

    def _is_yizi_cell(cell: dict[str, Any] | None) -> bool:
        if not cell:
            return False
        if "一字" in str(cell.get("ltype") or ""):
            return True
        return str(cell.get("limit_time") or "") in ("09:25", "09:26", "09:27")

    trend_syms: set[str] = set()
    if trend_mcap > 0 and trend_min_boards > 0:
        for sym in universe:
            peak = 0
            fmv_max = 0.0
            for d in iso_days:
                cell = series[sym].get(d) or {}
                if participates(sym, d):
                    b = boards_on(sym, d)
                    if b > peak:
                        peak = b
                f = cell.get("fmv")
                if f and float(f) > fmv_max:
                    fmv_max = float(f)
            if (
                peak >= trend_min_boards
                and fmv_max >= trend_mcap
                and _limit_run_count(sym) >= trend_min_runs
            ):
                trend_syms.add(sym)

    def theme_top_on(d: str) -> tuple[str | None, int]:
        """当日题材最高板标的 (趋势龙除外); tie-break: 板数 → 最早领涨 → 代码。"""
        m = {
            s: b for s, b in (part_boards.get(d) or {}).items()
            if s not in trend_syms
        }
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

    def _seal_ratio(cell: dict[str, Any]) -> float:
        seal = cell.get("seal")
        amt = cell.get("amount")
        try:
            if seal is not None and amt and float(amt) > 0:
                return float(seal) / float(amt)
        except (TypeError, ValueError):
            pass
        return 0.0

    def _run_window(sym: str, d: str) -> tuple[int, int, int]:
        """(起涨下标, 结束下标, 区间内连板高度), 仅统计分组分析区间内。"""
        i = day_idx[d]
        start = max(run_start_idx(sym, i), win_lo)
        end = i
        while end < win_hi:
            nxt = cal_days[end + 1]
            if not _holds(sym, nxt):
                break
            end += 1
        return start, end, end - start + 1

    def _pick_direct_yizi_leader(dj: str, j: int, lead_sym: str) -> str | None:
        """卡位直接晋级: 低位首板一字涨停, 封板严格早于现龙头 → 直接确认新龙头。"""
        lead_mins = _limit_mins((series[lead_sym].get(dj) or {}).get("limit_time"))
        if lead_mins is None:
            return None
        best: tuple[tuple[Any, ...], str] | None = None
        for s, b in (part_boards.get(dj) or {}).items():
            if s == lead_sym or s in trend_syms or b != 1:
                continue
            cell = series[s].get(dj) or {}
            if not _is_yizi_cell(cell):
                continue
            sm = _limit_mins(cell.get("limit_time"))
            if sm is None or sm >= lead_mins:
                continue
            if _drive_start_idx(s, j) is None:
                continue
            start, _end, peak_len = _run_window(s, dj)
            key = (-peak_len, start, sm, -_seal_ratio(cell), s)
            if best is None or key < best[0]:
                best = (key, s)
        return best[1] if best else None

    def choose_stage_leader(d: str) -> str | None:
        """从当日达到最低板数的标的中选出本阶段龙头。

        口径: 最高板(本轮完整连板高度) > 最早领涨(起涨日早) > 起始日封板时间早
        > 当日封板时间早 > 封成比高 > 代码。避免同板数并列时按代码误选
        (如 12-04 格尔软件/大唐电信同为3板, 格尔后续4板且更早封板)。
        """
        day_boards = part_boards.get(d) or {}
        cands = [
            s for s, b in day_boards.items()
            if b >= leader_min_boards
            and s not in trend_syms
            and _drive_start_idx(s, day_idx[d]) is not None
        ]
        if not cands:
            return None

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

    def _is_climax_day(d: str) -> bool:
        """当日题材涨停个股数达到候选高潮判定阈值 (osc_climax_ups, 0 表示不要求)。"""
        if osc_climax_ups <= 0:
            return True
        return len(part_boards.get(d) or {}) >= osc_climax_ups

    def _osc_climax_signal(od: str) -> bool:
        """osc 候选首板日或 2 板当天是否为高潮日。"""
        i = day_idx.get(od)
        if i is None:
            return False
        if _is_climax_day(cal_days[i]):
            return True
        return i + 1 < len(cal_days) and _is_climax_day(cal_days[i + 1])

    def _pick_leader_candidate(
        dk: str,
        day_boards: dict[str, int],
        pending: dict[str, tuple[str, int, str, bool]],
        prev_peak: int,
    ) -> tuple[str, int, int, int, bool] | None:
        """从 pending 候选池中选出最有潜力的接力龙头。

        返回 (symbol, 当前板数, 本轮完整连板高度, 带动日下标, 是否一字直接确认)。
        候选须有联动带动力: 本轮截至 dk 存在题材涨停家数达标 (带动性) 的涨停日,
        且本轮完整连板高度 >= relay_min_boards。osc 来源还需强信号 —— 出生即
        一字板、当前连板超过上一阶段峰值, 或首板/2板当天为高潮。
        按完整连板高度 > 起涨日 > 首板封板时间 > 当日封板时间 > 封成比 > 代码
        择优; 只有最优候选自身连板达到 relay_min_boards 才确认晋级, 避免次优
        候选先达标被误认龙头。
        """
        idx = day_idx[dk]
        best: tuple[tuple[Any, ...], str, int, int, int, bool] | None = None
        for s, (od, _ob, origin, yizi) in pending.items():
            if s in trend_syms:
                continue
            b = day_boards.get(s, 0)
            if b <= 0:
                continue
            start, _end, peak_len = _run_window(s, dk)
            # 低位首板/二板候选若以一字涨停开始 → 直接确认晋级为龙头
            direct_yizi = (
                b in (1, 2)
                and _is_yizi_cell(series[s].get(cal_days[start]) or {})
            )
            if not direct_yizi and peak_len < relay_min_boards:
                continue
            drive_i = _drive_start_idx(s, idx)
            if drive_i is None:
                continue
            if (
                not direct_yizi
                and origin == "osc"
                and not yizi
                and b <= prev_peak
                and not _osc_climax_signal(od)
            ):
                continue
            start_cell = series[s].get(cal_days[start]) or {}
            cur_cell = series[s].get(dk) or {}
            sm = _limit_mins(start_cell.get("limit_time"))
            cm = _limit_mins(cur_cell.get("limit_time"))
            key = (
                0 if direct_yizi else 1,
                -peak_len,
                start,
                sm if sm is not None else 9999,
                cm if cm is not None else 9999,
                -_seal_ratio(cur_cell),
                s,
            )
            if best is None or key < best[0]:
                best = (key, s, b, peak_len, drive_i, direct_yizi)
        if best is None:
            return None
        _key, s, b, peak_len, drive_i, direct_yizi = best
        return s, b, peak_len, drive_i, direct_yizi

    def _new_stage_start_idx(
        sym: str,
        confirm_idx: int,
        stage_start_idx: int,
        old_break_idx: int,
    ) -> int:
        """新阶段起点: 一字开局直接确认取首板日 (可早于旧龙头断板日);
        其余取本轮首个有带动性的交易日且不早于旧龙头断板日。"""
        rs = run_start_idx(sym, confirm_idx)
        if _is_yizi_cell(series[sym].get(cal_days[rs]) or {}):
            return min(max(rs, stage_start_idx + 1), win_hi)
        drive_i = _drive_start_idx(sym, confirm_idx)
        base = drive_i if drive_i is not None else rs
        return min(max(base, old_break_idx, stage_start_idx + 1), win_hi)

    # 手动指定龙头: {(chain, stage): symbol}, 命中阶段槽位时覆盖算法选择
    forced_leaders: dict[tuple[int, int], str] = {}
    for o in leader_overrides or []:
        try:
            forced_leaders[(int(o.get("chain")), int(o.get("stage")))] = str(o.get("symbol") or "")
        except (TypeError, ValueError):
            continue
    forced_leaders = {k: v for k, v in forced_leaders.items() if v}

    # ---- 手动阶段划分 ----
    manual_specs = normalize_manual_stages(manual_stages)

    def _resolve_manual_leader(raw: str) -> str | None:
        """锚定龙头解析: 完整代码 → 代码前缀 → 名称, 均限定题材 universe。"""
        s = (raw or "").strip()
        if not s:
            return None
        if s in universe:
            return s
        code = s.split(".")[0]
        cands = sorted(x for x in universe if x.split(".")[0] == code)
        named = [x for x in universe if names.get(x) == s]
        if len(cands) == 1:
            return cands[0]
        if len(named) == 1:
            return named[0]
        return cands[0] if cands else (named[0] if named else None)

    def _build_manual_chains(specs: list[dict[str, str]]) -> None:
        """按手动区间构建单链阶段: 成员/情绪/事件走公共收尾逻辑。

        - 阶段 [start,end] 即用户给定区间 (clamp 到分析窗口);
        - 区间内龙头首个不「视为延续」日记为断板日;
        - 断板日 boards∈{1,2} 标的 + 其后新首板进入观察池, 未确认接力
          者记入 patch_pool (补涨口径与自动模式一致);
        - 末阶段 status=进行中, 其余=已切换。
        """
        # 先解析全部龙头与区间, 便于相邻阶段间剔除接力者
        resolved: list[tuple[dict[str, str], int, int, str] | None] = []
        for spec in specs:
            si = day_idx.get(spec["start"])
            ei = day_idx.get(spec["end"])
            if si is None or ei is None or ei < si:
                resolved.append(None)
                continue
            si = max(si, win_lo)
            ei = min(ei, win_hi)
            if ei < si:
                resolved.append(None)
                continue
            lead = _resolve_manual_leader(spec["leader"])
            if lead is None:
                lead = choose_stage_leader(cal_days[si])
            if lead is None:
                lead = theme_top_on(cal_days[si])[0]
            if lead is None:
                resolved.append(None)
                continue
            resolved.append((spec, si, ei, lead))

        stages_local: list[dict[str, Any]] = []
        valid = [r for r in resolved if r is not None]
        prev_lead: str | None = None
        for vi, (spec, si, ei, lead) in enumerate(valid):
            stage_no = vi + 1
            s_d, e_d = cal_days[si], cal_days[ei]
            is_last = vi == len(valid) - 1
            nxt_lead = valid[vi + 1][3] if not is_last else None

            # 峰值
            peak_boards = 0
            peak_date = s_d
            for k in range(si, ei + 1):
                b = boards_on(lead, cal_days[k])
                if b > peak_boards:
                    peak_boards, peak_date = b, cal_days[k]

            # 龙头断板日: 区间内首个不「视为延续」的交易日
            break_idx: int | None = None
            for k in range(si, ei + 1):
                if not _holds(lead, cal_days[k]):
                    break_idx = k
                    break
            broke = break_idx is not None
            break_date = cal_days[break_idx] if break_idx is not None else None

            # 断板后至阶段末的震荡观察: 候选池即补涨候选
            patch_pool: set[str] = set()
            pending: dict[str, tuple[str, int, str, bool]] = {}
            seen_days = 0
            osc_days = 0
            if break_idx is not None:
                d0 = cal_days[break_idx]
                for s, b in (part_boards.get(d0) or {}).items():
                    if s == lead or s in trend_syms:
                        continue
                    if b in (1, 2):
                        pending[s] = (d0, b, "break", _is_yizi_cell(series[s].get(d0)))
                        patch_pool.add(s)
                for k in range(break_idx + 1, ei + 1):
                    dk = cal_days[k]
                    day_boards = part_boards.get(dk) or {}
                    for s in list(pending):
                        if day_boards.get(s, 0) == 0:
                            del pending[s]
                    new_cands = [
                        (s, b) for s, b in day_boards.items()
                        if s != lead and s not in trend_syms
                        and s not in pending and b == 1
                    ]
                    new_cands.sort(key=lambda kv: (
                        (series[kv[0]].get(dk) or {}).get("seal") or 0,
                        (series[kv[0]].get(dk) or {}).get("amount") or 0,
                    ), reverse=True)
                    for s, b in new_cands:
                        pending[s] = (dk, b, "osc", _is_yizi_cell(series[s].get(dk)))
                        patch_pool.add(s)
                    has_first_board = any(
                        b == 1 for s, b in day_boards.items()
                        if s != lead and s not in trend_syms
                    )
                    osc_days = 0 if has_first_board else osc_days + 1
                    seen_days += 1
                    ups = downs = 0
                    for s in universe:
                        c = series[s].get(dk) or {}
                        if c.get("up") and participates(s, dk):
                            ups += 1
                        elif c.get("down"):
                            downs += 1
                    emit(dk, f"震荡第{seen_days}日", lead, "高位震荡", "震荡",
                         1, stage_no,
                         detail=(
                             f"涨停{ups} 跌停{downs}"
                             + (f" 震荡{osc_days}日" if osc_days else " 新首板")
                         ))
                    for s, _b in new_cands[:3]:
                        emit(dk, "候选首板", s, "首板", "启动观察",
                             1, stage_no,
                             detail="震荡期新首板候选",
                             reason=(series[s].get(dk) or {}).get("reason") or "")
            if nxt_lead:
                patch_pool.discard(nxt_lead)

            stage = {
                "chain": 1,
                "stage": stage_no,
                "name": spec.get("name") or "",
                "leader": lead,
                "start": s_d,
                "end": e_d,
                "break_date": break_date,
                "peak_boards": peak_boards,
                "peak_date": peak_date,
                "status": "进行中" if is_last else "已切换",
                "end_kind": "broken" if broke else "window_end",
                "oscillation_days": seen_days,
                "patch_pool": sorted(patch_pool),
            }
            stages_local.append(stage)

            # ---- 事件: 启动 / 见顶 / 断板 ----
            lcell0 = series[lead].get(s_d) or {}
            if prev_lead is None:
                start_event = "阶段龙头启动"
            else:
                prev_cell = (series.get(prev_lead) or {}).get(s_d) or {}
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
            emit(s_d, start_event, lead,
                 f"{boards_on(lead, s_d)}板", "启动",
                 1, stage_no, detail="阶段起点(手动)",
                 reason=lcell0.get("reason") or "")
            if peak_boards > leader_min_boards:
                emit(peak_date, "龙头见顶", lead, f"{peak_boards}板", "高潮",
                     1, stage_no, detail="阶段内最高板",
                     reason=(series[lead].get(peak_date) or {}).get("reason") or "")
            if broke:
                emit(break_date, "龙头断板", lead, "断板", "进入窗口",
                     1, stage_no, detail="收盘未涨停")
            prev_lead = lead

        if stages_local:
            chains.append({"chain": 1, "status": "进行中", "stages": stages_local})

    if manual_specs:
        _build_manual_chains(manual_specs)

    cursor = win_lo
    chain_no = 0
    stage_counter = 0
    chain_floor_idx = win_lo  # 新链阶段起点下限 (旧链退潮日之后), 防止阶段区间重叠
    while cursor <= win_hi and not manual_specs:
        d = cal_days[cursor]
        if d not in part_boards:
            cursor += 1
            continue
        top_sym, lead_boards = theme_top_on(d)
        if top_sym is None or lead_boards < leader_min_boards:
            cursor += 1
            continue
        lead_sym = choose_stage_leader(d)
        if lead_sym is None:
            # 当日达到板数的标的均无带动性, 不启动阶段
            cursor += 1
            continue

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

            # 手动指定龙头覆盖: 取该股从 cursor 起首个涨停保持日为阶段起点候选;
            # 窗口内无涨停保持日则放弃覆盖, 沿用算法龙头
            fsym = forced_leaders.get((chain_no, stage_no))
            if fsym and fsym != lead_sym:
                fi = cursor
                while fi <= win_hi and not _holds(fsym, cal_days[fi]):
                    fi += 1
                if fi <= win_hi:
                    lead_sym = fsym
                    cursor = fi

            # 阶段起点 = max(龙头本轮首个有带动性的交易日, 阶段下限);
            # 首板日涨停家数过少时顺延到带动日, 阶段下限已截断到旧龙头断板日
            drive_i = _drive_start_idx(lead_sym, cursor)
            rs_base = drive_i if drive_i is not None else run_start_idx(lead_sym, cursor)
            rs = max(rs_base, stage_floor_idx)
            rs = min(rs, win_hi)
            stage_start_idx = rs
            stage_start = cal_days[rs]
            cursor = stage_start_idx
            peak_boards = 0
            peak_date = stage_start
            broke = False
            lost_lead = False
            direct_leader: str | None = None
            direct_idx: int | None = None
            end_idx = win_hi

            j = cursor
            while j <= win_hi:
                dj = cal_days[j]
                up = _holds(lead_sym, dj)
                if not up:
                    broke = True
                    end_idx = j
                    break
                # 盘中卡位: 低位首板一字涨停且封板早于现龙头 → 直接确认新阶段龙头
                if j > stage_start_idx:
                    cand = _pick_direct_yizi_leader(dj, j, lead_sym)
                    if cand is not None:
                        direct_leader = cand
                        direct_idx = j
                        break
                b = boards_on(lead_sym, dj)
                if b > peak_boards:
                    peak_boards = b
                    peak_date = dj
                other_top, other_b = theme_top_on(dj)
                # 仅当对手是「更新一代」的涨停序列 (本轮起涨点不早于本阶段起点)
                # 才算失领; 上一阶段残留的高位连板股不构成失领。
                # 龙头高度按本轮活跃交易日数比较 (炸板收红不重置高度),
                # 龙头仍涨停时即使他票严格连板更高也不判失领。
                lead_h = seq_days(lead_sym, dj)
                if (
                    other_top is not None and other_top != lead_sym
                    and other_b > lead_h
                    and run_start_idx(other_top, j) >= stage_start_idx
                ):
                    lost_lead = True
                    end_idx = j
                    break
                j += 1
            card_switch = direct_leader is not None and direct_idx is not None
            if card_switch and direct_idx is not None:
                end_idx = direct_idx - 1
            running = not broke and not lost_lead and not card_switch
            if running:
                end_idx = win_hi
            break_date = cal_days[end_idx]

            stage = {
                "chain": chain_no,
                "stage": stage_no,
                "leader": lead_sym,
                "start": stage_start,
                "end": break_date,
                "break_date": break_date if (broke or lost_lead) else None,
                "peak_boards": peak_boards,
                "peak_date": peak_date,
                "status": "进行中",
                "end_kind": (
                    "lost_lead" if (lost_lead or card_switch) else "broken"
                ) if (broke or lost_lead or card_switch) else "window_end",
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

            if card_switch and direct_leader is not None and direct_idx is not None:
                # 一字首板卡位直接晋级: 旧阶段到前一日结束, 新阶段从卡位日启动
                stage["end"] = cal_days[direct_idx - 1]
                stage["status"] = "已切换"
                stage["end_kind"] = "lost_lead"
                stage["oscillation_days"] = 0
                prev_lead_sym = lead_sym
                lead_sym = direct_leader
                cursor = direct_idx
                stage_floor_idx = direct_idx
                continue

            # ---- 断板后观察: 候选接力 / 阶段震荡 / 退潮 ----
            obs_event_start = len(events)
            stage_members: set[str] = set()
            for dd in cal_days[stage_start_idx : end_idx + 1]:
                for s in universe:
                    if participates(s, dd):
                        stage_members.add(s)

            # pending: sym -> (观察日, 观察时板数, 来源 break|osc, 一字标记)
            # patch_pool: 观察期内进入过候选池但未确认接力的标的, 即补涨候选
            pending: dict[str, tuple[str, int, str, bool]] = {}
            patch_pool: set[str] = set()
            confirmed = False
            new_leader: str | None = None
            new_start_idx = end_idx
            faded = False
            stage_end_k = end_idx
            l_down_run = 0
            l_neg_run = 0  # 旧龙头连续负反馈 (跌幅 <= fade_neg_pct) 天数
            seen_days = 0
            osc_days = 0  # 连续无新首板的震荡天数
            prev_peak_boards = peak_boards  # 本阶段峰值, osc 候选越峰值才算强信号

            # 断板日: 1/2 板标的进入下一阶段龙头候选池 (低位首板/二板);
            # 失领日额外纳入已达接力板数的高标 (卡位接力, 如一字新龙头)
            d0 = cal_days[end_idx]
            day_boards0 = part_boards.get(d0) or {}
            for s in day_boards0:
                stage_members.add(s)
            for s, b in day_boards0.items():
                if s == lead_sym or s in trend_syms:
                    continue
                if b in (1, 2) or (lost_lead and b >= relay_min_boards):
                    pending[s] = (d0, b, "break", _is_yizi_cell(series[s].get(d0)))
                    patch_pool.add(s)
            lcell_break = series[lead_sym].get(d0) or {}
            if lcell_break.get("down"):
                l_down_run = 1
            bpct = lcell_break.get("pct")
            if bpct is not None and bpct <= fade_neg_pct:
                l_neg_run = 1

            # 断板日当天: 最优候选若已达阈值可直接确认; 有候选发育时不提前退潮
            picked0 = _pick_leader_candidate(
                d0, day_boards0, pending, prev_peak_boards,
            )
            if picked0 is not None and (
                picked0[1] >= relay_min_boards or picked0[4]
            ):
                new_leader, cb0, _pk0, _dr0, _dir0 = picked0
                patch_pool.discard(new_leader)
                new_start_idx = _new_stage_start_idx(
                    new_leader, end_idx, stage_start_idx, end_idx,
                )
                confirmed = True
                emit(d0, "候选确认", new_leader, f"{cb0}板", "确认",
                     chain_no, next_stage_no, detail="晋级接力, 进入下一阶段",
                     reason=(series[new_leader].get(d0) or {}).get("reason") or "")
            elif l_down_run >= down_streak and picked0 is None:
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
                    lpct = lcell.get("pct")
                    l_neg_run = (
                        l_neg_run + 1
                        if lpct is not None and lpct <= fade_neg_pct
                        else 0
                    )
                    # 新首板诞生 → 震荡计时重置; 无新首板则震荡天数累加
                    has_first_board = any(
                        b == 1 for s, b in day_boards.items()
                        if s != lead_sym and s not in trend_syms
                    )
                    osc_days = 0 if has_first_board else osc_days + 1
                    seen_days += 1

                    # 候选维护: 断板即失效; 新出生首板加入观察池 (osc 来源)
                    for s in list(pending):
                        if day_boards.get(s, 0) == 0:
                            del pending[s]
                    new_cands = [
                        (s, b) for s, b in day_boards.items()
                        if s != lead_sym and s not in trend_syms
                        and s not in pending and b == 1
                    ]
                    new_cands.sort(key=lambda kv: (
                        (series[kv[0]].get(dk) or {}).get("seal") or 0,
                        (series[kv[0]].get(dk) or {}).get("amount") or 0,
                    ), reverse=True)
                    for s, b in new_cands:
                        pending[s] = (dk, b, "osc", _is_yizi_cell(series[s].get(dk)))
                        patch_pool.add(s)

                    # 1) 接力确认优先: 最优候选连板达阈值 (osc 需强信号), 进入下一阶段
                    picked = _pick_leader_candidate(
                        dk, day_boards, pending, prev_peak_boards,
                    )
                    if picked is not None and (
                        picked[1] >= relay_min_boards or picked[4]
                    ):
                        new_leader, cb, _pk, _dr, _dir = picked
                        patch_pool.discard(new_leader)
                        new_start_idx = _new_stage_start_idx(
                            new_leader, k, stage_start_idx, end_idx,
                        )
                        confirmed = True
                        emit(dk, "候选确认", new_leader, f"{cb}板", "确认",
                             chain_no, next_stage_no, detail="晋级接力, 进入下一阶段",
                             reason=(series[new_leader].get(dk) or {}).get("reason") or "")
                        break

                    # 2) 退潮: 有候选正在发育 (即将达到确认板数) 时不提前判退潮
                    if picked is None:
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

                        # 2b) 退潮补充: 旧龙头连续负反馈 (跌幅<=fade_neg_pct)
                        # 且无连板接力、当日也无新首板 → 周期结束;
                        # 有新首板说明情绪未死, 顺延观察 (如冰点次日一字新龙头)。
                        if (
                            l_neg_run >= fade_neg_days
                            and not has_first_board
                            and not any(
                                b >= 2 for s, b in day_boards.items()
                                if s != lead_sym and s not in trend_syms
                            )
                        ):
                            emit(dk, "旧龙头负反馈退潮", lead_sym,
                                 f"连跌{l_neg_run}日", "退潮", chain_no, stage_no,
                                 detail=(
                                     f"龙头连续 {l_neg_run} 日跌幅 "
                                     f"<= {fade_neg_pct:.0%} 且无连板接力"
                                 ))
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

            stage["patch_pool"] = sorted(patch_pool)

            if confirmed and new_leader is not None:
                # 新阶段回填: 起点 = 新龙头本轮首个有带动性的交易日
                # (不早于旧龙头断板日); 起点之后观测期内的事件统一归入新阶段。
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
                # 新阶段起点下限 = 本阶段起点 (保证阶段起点单调递增)
                stage_floor_idx = new_start_idx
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

    # 趋势龙归属到参与了其涨停的链
    for ch in chains:
        ch_trend = []
        for sym in sorted(trend_syms):
            for st in ch.get("stages") or []:
                si = day_idx.get(st["start"])
                ei = day_idx.get(st["end"], len(cal_days) - 1)
                if si is None:
                    continue
                for k in range(si, ei + 1):
                    if participates(sym, cal_days[k]):
                        ch_trend.append(sym)
                        break
                if sym in ch_trend:
                    break
        if ch_trend:
            ch["trend_leaders"] = ch_trend

    # ---- 每日情绪标签: 覆盖所有阶段区间内的交易日 ----
    daily = _daily_sentiment(
        chains=chains,
        cal_days=cal_days,
        day_idx=day_idx,
        universe=universe,
        series=series,
        participates=participates,
        boards_on=boards_on,
        names=names_map,
        ice_point_downs=ice_point_downs,
        climax_ratio=climax_ratio,
        climax_min_ups=climax_min_ups,
        climax_ups=climax_ups,
        extreme_ups=extreme_ups,
        yizi_min=yizi_min,
    )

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
        trend_syms=trend_syms,
        aux_count=aux_count,
        aux_min_ret=aux_min_ret,
        follow_days=follow_days,
        patch_min_boards=relay_min_boards,
    )

    # 事件按日期排序 (稳定排序: 同日保持产生顺序), 同日多事件合并为一条记录
    events.sort(key=lambda e: e["date"])
    events = _merge_events_by_date(events)

    # 每日情绪回填到事件行; 无事件的覆盖日补一条「情绪」行
    daily_by_key = {(r["chain"], r["stage"], r["date"]): r for r in daily}
    daily_by_date = {r["date"]: r for r in daily}
    stage_lookup = {
        (ch["chain"], st["stage"]): st
        for ch in chains for st in ch.get("stages") or []
    }
    for e in events:
        r = daily_by_key.get((e["chain"], e["stage"], e["date"])) or daily_by_date.get(e["date"])
        if r:
            e["sentiment"] = r["sentiment"]
            e["limit_ups"] = r["limit_ups"]
            e["limit_downs"] = r["limit_downs"]
    have_dates = {e["date"] for e in events}
    for r in daily:
        if r["date"] in have_dates:
            continue
        st = stage_lookup.get((r["chain"], r["stage"])) or {}
        lead = st.get("leader")
        lb = boards_on(lead, r["date"]) if lead else 0
        events.append({
            "date": r["date"],
            "event": "情绪",
            "symbol": lead,
            "name": names.get(lead, lead.split(".")[0]) if lead else "",
            "boards": f"{lb}板" if lb else "",
            "reason": "",
            "chain": r["chain"],
            "stage": r["stage"],
            "verdict": r["sentiment"],
            "detail": f"涨停{r['limit_ups']} 跌停{r['limit_downs']}",
            "sentiment": r["sentiment"],
            "limit_ups": r["limit_ups"],
            "limit_downs": r["limit_downs"],
        })
    events.sort(key=lambda e: e["date"])

    return {
        "chains": chains,
        "events": events,
        "daily": daily,
        "current": current,
        "overview": overview,
        "series": member_series,
    }


def _daily_sentiment(
    *,
    chains: list[dict[str, Any]],
    cal_days: list[str],
    day_idx: dict[str, int],
    universe: list[str],
    series: dict[str, dict[str, dict[str, Any]]],
    participates,
    boards_on,
    names: dict[str, str],
    ice_point_downs: int,
    climax_ratio: float,
    climax_min_ups: int,
    climax_ups: int,
    extreme_ups: int,
    yizi_min: int,
) -> list[dict[str, Any]]:
    """每个阶段区间内每个交易日的情绪标签 + 涨停/跌停数。

    标签优先级 (阈值可配置):
    - 极致: 涨停家数 >= extreme_ups;
    - 高潮: 涨停家数 >= climax_ups;
    - 跌停家数 > ice_point_downs 且龙头当日仍涨停时: 昨日涨停个股有一半
      继续涨停 → 分化, 否则 → 分歧;
    - 冰点: 跌停家数 >= ice_point_downs (龙头断板/跌停时即使超过阈值也判冰点);
    - 启动 → 龙头断板/跌停分歧 → 修复 → 发酵 → 分化。
    涨停家数达到极致/高潮阈值时优先级最高, 即使龙头断板或当日跌停。
    """
    out: list[dict[str, Any]] = []
    for ch in chains:
        stages = ch.get("stages") or []
        chain_leaders = [s.get("leader") for s in stages if s.get("leader")]
        for st in stages:
            si = day_idx.get(st["start"])
            ei = day_idx.get(st["end"])
            if si is None or ei is None:
                continue
            lead = st.get("leader")
            prev_label = ""
            prev_ups = 0
            run_peak = 0
            for k in range(si, ei + 1):
                d = cal_days[k]
                ups = downs = 0
                today_up: set[str] = set()
                for s in universe:
                    cell = series[s].get(d) or {}
                    if cell.get("up") and participates(s, d):
                        ups += 1
                        today_up.add(s)
                    elif cell.get("down"):
                        downs += 1
                # 昨日涨停个股今日继续涨停比例: 用于跌停超过阈值时区分分化/分歧
                prev_ups_syms: set[str] = set()
                if k > 0:
                    prev_d = cal_days[k - 1]
                    for s in universe:
                        cell = series[s].get(prev_d) or {}
                        if cell.get("up") and participates(s, prev_d):
                            prev_ups_syms.add(s)
                half_continued = bool(prev_ups_syms) and (
                    len(prev_ups_syms & today_up) * 2 >= len(prev_ups_syms)
                )
                lcell = (series.get(lead) or {}).get(d) or {} if lead else {}
                lead_up = bool(
                    lead
                    and participates(lead, d)
                    and (series[lead].get(d) or {}).get("up")
                )
                lb = boards_on(lead, d) if lead_up else 0
                if lb > run_peak:
                    run_peak = lb
                broke_today = False
                if lead and k > si:
                    pd_ = cal_days[k - 1]
                    pup = participates(lead, pd_) and bool(
                        (series[lead].get(pd_) or {}).get("up")
                    )
                    broke_today = bool(pup and not lead_up)
                lead_down = bool(lcell.get("down"))
                prev_lead_down = any(
                    ls != lead
                    and bool((series.get(ls, {}).get(d) or {}).get("down"))
                    for ls in chain_leaders
                )
                if ups >= extreme_ups:
                    label = "极致"
                elif ups >= climax_ups:
                    label = "高潮"
                elif downs > ice_point_downs and lead_up:
                    label = "分化" if half_continued else "分歧"
                elif downs >= ice_point_downs:
                    label = "冰点"
                elif d == st["start"]:
                    label = "启动"
                elif (
                    lead_down
                    or (broke_today and run_peak >= 2)
                    or (prev_lead_down and ups <= 2)
                ):
                    label = "分歧"
                elif prev_label in ("冰点", "分歧") and ups > prev_ups:
                    label = "修复"
                elif prev_label in ("启动", "分化", "发酵", "修复") and ups > prev_ups:
                    label = "发酵"
                else:
                    label = "分化"
                out.append({
                    "date": d,
                    "chain": ch["chain"],
                    "stage": st["stage"],
                    "sentiment": label,
                    "limit_ups": ups,
                    "limit_downs": downs,
                    "leader": lead,
                    "leader_name": names.get(lead, "") if lead else "",
                    "leader_boards": lb,
                })
                prev_label = label
                prev_ups = ups
    return out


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
    trend_syms: set[str] | None = None,
    aux_count: int = 2,
    aux_min_ret: float = 0.25,
    follow_days: int = 5,
    patch_min_boards: int = 3,
    patch_aux_boards: int = 2,
) -> dict[str, dict[str, Any]]:
    """为每个 stage 填 members (梯队角色 + 涨停次数 + 阶段区间涨幅),
    返回 member 逐日序列供前端按行日期计算截止区间涨幅。

    角色口径 (相对本阶段):
    - leader: 阶段龙头 (连板龙);
    - trend: 趋势龙 (大市值高标, 跨阶段, 不参与接力);
    - aux 辅龙: 与主龙几乎同步启动、阶段区间涨幅居前的标的
      (主龙上涨期间涨幅也非常大);
    - rear 后排: 与主龙同日启动, 封板时间 10:00~13:00;
    - follow 跟风: 阶段内涨停 >=3 次的非同日启动标的 (主升期内晚几天
      启动或同日 13:00 后封板);
    - patch 补涨 / patch_leader 补涨龙: 龙头断板后震荡观察期进入过接力
      候选池、但未确认接力的标的, 且阶段内最大连板 >= patch_aux_boards
      (单日即死的候选仍归 misc/follow); 连板 >= patch_min_boards 为补涨龙;
    - misc 杂毛: 其余偶尔涨停 (<=2 次) 的标的。
    """
    trend_syms = trend_syms or set()
    win_days = [d for d in cal_days if date.fromisoformat(d) in window_set]
    member_symbols: set[str] = set()
    # sym -> [lo, hi] cal 下标区间 (含阶段起点前一日, 供前端算区间涨幅基准)
    member_range: dict[str, list[int]] = {}

    def _limit_mins(t: Any) -> int | None:
        try:
            return int(str(t)[:2]) * 60 + int(str(t)[3:5])
        except (ValueError, IndexError, TypeError):
            return None

    for ch in chains:
        for st in ch.get("stages") or []:
            si = day_idx.get(st["start"])
            ei = day_idx.get(st["end"], len(cal_days) - 1)
            if si is None:
                st["members"] = []
                continue
            lead = st.get("leader")
            # 补涨候选: 龙头断板后震荡观察期进入接力候选池、但未确认接力的标的
            patch_set = set(st.get("patch_pool") or [])
            # 阶段区间内题材涨停过的标的
            stats: dict[str, dict[str, Any]] = {}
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
                stats[sym] = {
                    "limit_days": limit_days,
                    "limit_count": len(limit_days),
                    "max_boards": max_b,
                    "ret": ret,
                    "first_idx": day_idx[limit_days[0]],
                }
            if not stats:
                st["members"] = []
                continue

            # 辅龙: 与主龙同日启动、首日 10:00 前封板且阶段区间涨幅居前
            # (主龙上涨期间涨幅也非常大); 10:00 后封板的同日启动者归后排
            first_seal_min = {
                s: _limit_mins(
                    (series[s].get(cal_days[m["first_idx"]]) or {}).get("limit_time")
                )
                for s, m in stats.items()
            }
            aux_pool = [
                s for s, m in stats.items()
                if s != lead
                and s not in trend_syms
                and m["first_idx"] == si
                and (m["ret"] or 0) >= aux_min_ret
                and m["limit_count"] >= 2
                and (first_seal_min.get(s) or 9999) < 10 * 60
            ]
            aux_pool.sort(
                key=lambda s: (-(stats[s]["ret"] or 0), -stats[s]["max_boards"], s)
            )
            aux_set = set(aux_pool[: max(0, aux_count)])

            members: list[dict[str, Any]] = []
            for sym, m in stats.items():
                first_d = cal_days[m["first_idx"]]
                if sym == lead:
                    role = "leader"
                elif sym in trend_syms:
                    role = "trend"
                elif (
                    sym in patch_set
                    and m["max_boards"] >= patch_aux_boards
                ):
                    role = (
                        "patch_leader"
                        if m["max_boards"] >= patch_min_boards
                        else "patch"
                    )
                elif m["first_idx"] == si:
                    # 与主龙同日启动: 辅龙优先, 其余按封板时间分 后排/跟风
                    if sym in aux_set:
                        role = "aux"
                    else:
                        mins = _limit_mins(
                            (series[sym].get(first_d) or {}).get("limit_time")
                        )
                        role = "follow" if (mins is not None and mins >= 13 * 60) else "rear"
                elif m["limit_count"] <= 2:
                    # 阶段内偶尔涨停 1~2 次的标的为杂毛
                    role = "misc"
                else:
                    role = "follow"
                stock = stocks_map.get(sym) or {}
                members.append({
                    "symbol": sym,
                    "name": names.get(sym) or stock.get("name") or sym,
                    "code": sym.split(".")[0],
                    "role": role,
                    "limit_count": m["limit_count"],
                    "max_boards": m["max_boards"],
                    "ret": round(m["ret"], 4) if m["ret"] is not None else None,
                })
            role_rank = {
                "leader": 0, "trend": 1, "aux": 2, "rear": 3,
                "follow": 4, "patch_leader": 5, "patch": 6, "misc": 7,
            }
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
