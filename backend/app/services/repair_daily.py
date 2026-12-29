"""日K修补入口。

自检异常按资产、日期和股票精确修补, 复用数据源取数、仓库与正式指标计算。
旧的手动日期范围回补保持调用盘后管道, 不改变其同步范围和行为。
"""
from __future__ import annotations

import logging
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from app.data_providers.capability_set import CapabilitySet
from app.market_time import CN_TZ, cn_today
from app.parquet import parquet_glob
from app.repository import KlineRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DailyRepairTarget:
    asset_type: str
    day: date
    # None 表示无法定位股票, 仅回补这一日的整类日K。
    symbols: tuple[str, ...] | None
    # 标的级缺口修补: 上游当日无返回的标的视为确认非交易(停牌等),
    # 不写入也不视为失败; 仅当该日全部问题都来自 hole 时成立。
    allow_unresolved: bool = False


def plan_daily_repair(issues) -> list[DailyRepairTarget]:
    from app.services.data_integrity import TABLE_FAMILY

    grouped = {}
    for issue in issues:
        if issue.kind in {"unconfirmed", "recompute"}:
            continue
        key = TABLE_FAMILY[issue.table], issue.day
        slot = grouped.setdefault(key, {"symbols": set(), "whole": False, "strict": False})
        slot["strict"] = slot["strict"] or issue.kind != "hole"
        if issue.symbols:
            slot["symbols"].update(issue.symbols)
        else:
            slot["whole"] = True
    return [DailyRepairTarget(asset, day, None if slot["whole"] else tuple(sorted(slot["symbols"])),
                              allow_unresolved=not slot["strict"] and not slot["whole"])
            for (asset, day), slot in sorted(grouped.items())]


# 阶段名按资产区分: 前端 STAGE_CARDS 据此把进度高亮到对应资产的卡片,
# 否则指数/ETF 修补会把「进行中」错标到个股日K卡上。
_FETCH_STAGE_BY_ASSET = {"stock": "sync_daily", "index": "sync_index", "etf": "sync_etf"}
_METRIC_STAGE_BY_ASSET = {"stock": "compute_enriched", "index": "compute_index_enriched",
                          "etf": "compute_etf_enriched"}


def repair_integrity_issues(repo, capset, issues, *, backup_dir: Path, on_progress=None) -> dict:
    """精准修补编排: 所有源数据先暂存校验, 再写原始日K, 最后重算并发布依赖。

    普通同步/旧的手动范围回补仍调用原有管道。本入口只处理已经确认的异常,
    直接组合正式取数、仓库和指标函数, 不启动无关维表/分钟/除权/模拟盘流程。
    """
    import polars as pl

    from app.indicators.pipeline import recompute_daily_symbols
    from app.repository import daily_dirname
    from app.services import daily_health, data_integrity, kline_sync

    root = Path(repo.store.data_dir)
    targets = plan_daily_repair(issues)
    staging = root / ".daily_repair_staging" / backup_dir.name
    removals = {}
    skip_write: set[DailyRepairTarget] = set()

    def emit(stage, pct, message, *, stage_pct=0):
        if on_progress:
            on_progress(stage, pct, message, stage_pct=stage_pct)

    try:
        # 未完成全部取数和校验前, 正式日K/enriched 均保持原样。
        for i, target in enumerate(targets):
            label = daily_health.ASSET_LABELS[target.asset_type]
            repo.validate_daily_repair_target(target.asset_type, target.day)
            if target.symbols is None:
                symbols, required = repo.daily_repair_universe(target.asset_type, target.day)
            else:
                symbols, required = list(target.symbols), set(target.symbols)
            fstage = _FETCH_STAGE_BY_ASSET.get(target.asset_type, "sync_daily")
            emit(fstage, int(45 * i / max(len(targets), 1)),
                 f"获取 {target.day} {label}日K ({len(symbols)} 只)")

            def progress(cur, total, *args, target_day=target.day, target_index=i,
                        _stage=fstage):
                emit(_stage, int(45 * target_index / max(len(targets), 1)),
                     f"获取 {target_day} 日K批次 {cur}/{total}", stage_pct=int(100 * cur / total) if total else 0)

            frames = []
            for incoming in kline_sync.iter_daily_frames(
                symbols, capset, start_time=datetime.combine(target.day, datetime.min.time(), tzinfo=CN_TZ),
                end_time=datetime.combine(target.day, datetime.max.time(), tzinfo=CN_TZ), asset_type=target.asset_type,
                on_chunk_done=progress,
            ):
                if incoming.is_empty():
                    continue
                if not {"symbol", "date"}.issubset(incoming.columns):
                    raise ValueError("数据源返回的日K缺少股票或日期字段")
                incoming = incoming.with_columns(pl.col("date").cast(pl.Date, strict=False), pl.col("symbol").cast(pl.String))
                incoming = incoming.filter((pl.col("date") == target.day) & pl.col("symbol").is_in(symbols))
                if not incoming.is_empty():
                    if not data_integrity.invalid_daily_rows(incoming, target.day).is_empty():
                        raise ValueError(f"数据源返回的 {target.day} 日K仍异常, 未写入正式数据")
                    frames.append(incoming)
            frame = (pl.concat(frames, how="diagonal_relaxed").unique(subset=["symbol", "date"], keep="last")
                     if frames else pl.DataFrame(schema={"symbol": pl.String, "date": pl.Date}))
            missing = required - set(frame["symbol"].to_list())
            if target.allow_unresolved:
                # 标的级缺口: 上游当日无返回即确认非交易(停牌/未上市), 无需写入
                confirmed = set()
            else:
                confirmed = repo.daily_repair_nontrading_symbols(target.asset_type, target.day, sorted(missing))
            unresolved = missing - confirmed
            if not target.allow_unresolved and (unresolved or (frame.is_empty() and not confirmed)):
                codes = ", ".join(sorted(unresolved)[:10])
                if not frames:
                    raise ValueError(f"数据源未返回 {target.day} 的修补日K ({codes}), "
                                     "且无法确认原记录为非交易记录。请核对日K数据源的历史覆盖和权限, 原数据保持不变")
                raise ValueError(f"{target.day} 缺少修补股票: {codes}, 原数据保持不变")
            removals[target] = sorted(confirmed)
            if target.allow_unresolved and frame.is_empty():
                # 缺口标的上游全部无数(均为非交易日), 无可写内容, 跳过落盘
                skip_write.add(target)
                logger.info("日K缺口修补 %s %s: 上游无返回, 按确认非交易处理", target.asset_type, target.day)
            part = staging / daily_dirname(target.asset_type) / f"date={target.day}"
            part.mkdir(parents=True, exist_ok=True)
            frame.write_parquet(part / "part.parquet")
            if not frame.is_empty() and data_integrity.inspect_daily_partition(staging, daily_dirname(target.asset_type), target.day):
                raise ValueError(f"数据源返回的 {target.day} 日K未通过复检, 未写入正式数据")

        for i, target in enumerate(targets):
            if target in skip_write:
                continue
            wstage = _FETCH_STAGE_BY_ASSET.get(target.asset_type, "sync_daily")
            emit(wstage, 45 + int(10 * i / max(len(targets), 1)), f"写入已校验的 {target.day} 修补日K")
            table = daily_dirname(target.asset_type)
            frame = pl.read_parquet(staging / table / f"date={target.day}/part.parquet", glob=False)
            symbols = list(target.symbols) if target.symbols is not None else None
            if target.allow_unresolved:
                # 只落盘上游实际返回的标的; 上游无数的缺口标的按确认非交易处理
                symbols = frame["symbol"].drop_nulls().unique().sort().to_list()
            repo.replace_daily_rows(target.asset_type, target.day, frame,
                                    symbols=symbols,
                                    backup_dir=backup_dir / table / f"date={target.day}",
                                    remove_symbols=removals[target])
            if removals[target]:
                emit(wstage, 55, f"已备份并清理 {target.day} 的非交易遗留记录 ({len(removals[target])} 只)")
            remaining = data_integrity.inspect_daily_partition(root, table, target.day)
            if remaining is not None:
                raise ValueError(f"{target.day} 日K仍未通过校验, 未进入指标计算")
            daily_health.record_scan(root, [], assets=[target.asset_type], start=target.day, end=target.day)

        # 每只股票各自的最早异常日起点; 只有无法定位的整日异常才扩大到整类资产。
        handled = {(data_integrity.TABLE_FAMILY[i.table], i.day.isoformat()) for i in issues}
        entries = [e for e in daily_health.snapshot(root)["entries"]
                   if (e["asset_type"], e["day"]) in handled]
        assets = {asset for asset, _ in handled}
        handled_days = {asset: {date.fromisoformat(day) for a, day in handled if a == asset}
                        for asset in assets}
        scopes = {}
        for entry in entries:
            if entry["asset_type"] not in assets or not entry.get("needs_enriched", True):
                continue
            key = entry["asset_type"], entry["symbol"]
            day = date.fromisoformat(entry["day"])
            scopes[key] = min(scopes.get(key, day), day)
        grouped = {}
        for (asset, symbol), start in scopes.items():
            full_start = scopes.get((asset, None))
            if symbol is not None and full_start is not None and start >= full_start:
                continue
            grouped.setdefault((asset, start), []).append(symbol)
        for (asset, start), symbols in sorted(grouped.items()):
            selected = None if None in symbols else sorted(symbols)
            mstage = _METRIC_STAGE_BY_ASSET.get(asset, "compute_enriched")
            emit(mstage, 60, f"重算{daily_health.ASSET_LABELS[asset]} {start} 起的受影响指标")
            recompute_daily_symbols(repo, asset, start=start, symbols=selected,
                                    on_batch_done=lambda cur, total, _s=mstage: emit(_s, 60 + int(30 * cur / total),
                                        f"受影响{daily_health.ASSET_LABELS[asset]}指标 {cur}/{total}", stage_pct=int(100 * cur / total)))
            daily_health.mark_enriched_ready(root, asset, start=start, symbols=selected,
                                             days=handled_days[asset])

        # 在重算后按资产刷新。若更早的分区损坏，先让重算定位它，避免视图绑定失败掩盖原因。
        # 即使只剩本地续修，也要确认查询已能使用修好的文件。
        for asset in assets:
            table = daily_dirname(asset)
            if not repo.refresh_view(table, parquet_glob(root / table)):
                raise RuntimeError(f"{daily_health.ASSET_LABELS[asset]}日K视图刷新失败，请检查数据目录后继续重算")
        _refresh_repair_dependents(repo, entries, assets, emit)
        for asset in assets:
            day = min(date.fromisoformat(e["day"]) for e in entries if e["asset_type"] == asset)
            daily_health.complete(root, asset, start=day, symbols=None, days=handled_days[asset])
        return {"repaired_partitions": len(targets)}
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _refresh_repair_dependents(repo, entries: list[dict], assets: set[str], emit) -> None:
    from app.services import strategy_cache
    from app.services.screener import ScreenerService

    root = Path(repo.store.data_dir)
    for asset in assets:
        repo.invalidate_enriched_asset(asset)
        ScreenerService.clear_history_cache(asset_type=asset)
    if "stock" in assets or "index" in assets:
        strategy_cache.clear_cache(root)
    if "index" in assets:
        repo.invalidate_enriched_asset("stock")
        repo.invalidate_enriched_asset("etf")
        ScreenerService.clear_history_cache()
    if "stock" in assets:
        _refresh_market_statistics(repo, min(date.fromisoformat(e["day"]) for e in entries if e["asset_type"] == "stock"), emit)


def _refresh_market_statistics(repo, start: date, emit) -> None:
    """已经存在的市场统计须跟随历史修正, 不受自动拉取开关影响。"""
    from app.services import market_mainline, regime_builder

    root = Path(repo.store.data_dir)
    end = repo.latest_enriched_date()
    if end is None:
        return
    if not regime_builder.load_regime_history(root).is_empty():
        emit("compute_regime", 92, "重算受影响日期的市场环境")
        rows = regime_builder.run_regime_batch(repo, start=start, end=end)
        regime_builder.replace_regime_range(root, start, end, rows)
        regime_builder.refresh_phase_labels(root, start=start)
    for kind in ("concept", "industry"):
        if not market_mainline.load_mainline_history(root, kind).is_empty():
            rows = market_mainline.compute_mainline_range(repo, root, start, end, kind=kind)
            market_mainline.replace_mainline_range(root, start, end, kind, rows)


def _reload_universe(repo: KlineRepository, asset_type: str, start: date, end: date) -> list[str]:
    """重拉标的清单: 当前维表 ∪ 区间内本地分区出现过的标的 (含已退市)。"""
    import polars as pl

    from app.parquet import partition_parquet_files
    from app.repository import daily_dirname

    symbols: set[str] = set()
    instruments = repo.get_instruments_asset(asset_type)
    if not instruments.is_empty() and "symbol" in instruments.columns:
        symbols.update(instruments["symbol"].drop_nulls().to_list())
    base = Path(repo.store.data_dir) / daily_dirname(asset_type)
    for part in base.glob("date=*"):
        try:
            day = date.fromisoformat(part.name[5:])
        except ValueError:
            continue
        if not start <= day <= end:
            continue
        for path in partition_parquet_files(part):
            try:
                symbols.update(
                    pl.read_parquet(path, glob=False, columns=["symbol"])["symbol"].drop_nulls().to_list()
                )
            except (OSError, pl.exceptions.PolarsError):
                continue
    return sorted(symbols)


def run_daily_reload(
    repo: KlineRepository,
    capset: CapabilitySet,
    start_date: date,
    end_date: date,
    assets: list[str] | None = None,
    on_progress: Callable | None = None,
) -> dict:
    """手动按日 / 按时间范围重拉日K — 覆盖写回上游返回的 (symbol,date)。

    与完整性修补的区别: 不做缺口/非交易判定; 上游未返回的标的保留本地原行。
    区间一次性取数 (history 分批), 写回按日分区走 replace_daily_rows
    (自带备份与写锁), 之后只重算实际被改写的股票指标并刷新依赖。
    """
    import uuid

    import polars as pl

    from app.indicators.pipeline import recompute_daily_symbols
    from app.repository import daily_dirname
    from app.services import daily_health, data_integrity, kline_sync

    today = cn_today()
    end_date = min(end_date, today)
    if start_date > end_date:
        return {"error": "起始日期不能晚于结束日期"}
    wanted = [a for a in (assets or ["stock"]) if a in {"stock", "etf", "index"}]
    if not wanted:
        return {"error": "没有可重拉的日K资产类型"}

    root = Path(repo.store.data_dir)
    backup_root = root / "reload_backups" / uuid.uuid4().hex

    def emit(stage: str, pct: int, message: str, *, stage_pct: int = 0, skip_log: bool = False) -> None:
        if on_progress:
            on_progress(stage, pct, message, stage_pct=stage_pct, skip_log=skip_log)

    since = datetime.combine(start_date, datetime.min.time(), tzinfo=CN_TZ)
    through = datetime.combine(end_date, datetime.max.time(), tzinfo=CN_TZ)
    count = len(wanted)
    pending: list[tuple[str, date, list[str], set[date]]] = []
    summary: dict[str, dict] = {}
    for ai, asset in enumerate(wanted):
        label = daily_health.ASSET_LABELS[asset]
        lo, hi = ai * 60 // count, (ai + 1) * 60 // count
        fstage = _FETCH_STAGE_BY_ASSET.get(asset, "sync_daily")
        symbols = _reload_universe(repo, asset, start_date, end_date)
        emit(fstage, lo, f"获取 {label}日K {start_date} ~ {end_date}（{len(symbols)} 只标的）")

        # slice 内取数占前 40%, 写回占后 60%, 保证进度单调
        def chunk(cur: int, total: int, _lo: int = lo, _mid: int = lo + (hi - lo) * 2 // 5,
                  _stage: str = fstage) -> None:
            pct = _lo + (_mid - _lo) * cur // max(total, 1)
            emit(_stage, pct, f"{label}日K批次 {cur}/{total}",
                 stage_pct=int(100 * cur / total) if total else 0, skip_log=cur < total)

        frames = []
        for frame in kline_sync.iter_daily_frames(
            symbols, capset, asset_type=asset,
            start_time=since, end_time=through, on_chunk_done=chunk, history=True,
        ):
            frame = kline_sync._normalize_daily(frame)
            if frame.is_empty() or "symbol" not in frame.columns or "date" not in frame.columns:
                continue
            frame = frame.filter(
                pl.col("symbol").is_not_null() & pl.col("date").is_not_null()
                & pl.col("symbol").is_in(symbols)
                & pl.col("date").is_between(start_date, end_date)
            )
            if not frame.is_empty():
                frames.append(frame)
        if not frames:
            summary[asset] = {"days": 0, "rows": 0, "symbols": 0}
            continue

        frame = (
            pl.concat(frames, how="diagonal_relaxed")
            .unique(subset=["symbol", "date"], keep="last")
            .sort("date")
        )
        day_frames = frame.partition_by("date")
        day_frames.sort(key=lambda f: f["date"][0])
        # 先整体验证, 任一交易日异常则该资产不写入
        for day_frame in day_frames:
            day = day_frame["date"][0]
            if not data_integrity.invalid_daily_rows(day_frame, day).is_empty():
                raise ValueError(f"{day} {label}日K未通过校验, 未写入正式数据")

        table = daily_dirname(asset)
        written_days: list[date] = []
        written_symbols: set[str] = set()
        rows = 0
        for i, day_frame in enumerate(day_frames):
            day = day_frame["date"][0]
            day_symbols = sorted(day_frame["symbol"].drop_nulls().unique().to_list())
            repo.replace_daily_rows(
                asset, day, day_frame,
                symbols=day_symbols,
                backup_dir=backup_root / table / f"date={day}",
            )
            written_days.append(day)
            rows += day_frame.height
            written_symbols.update(day_symbols)
            daily_health.record_scan(root, [], assets=[asset], start=day, end=day)
            wlo = lo + (hi - lo) * 2 // 5
            emit(fstage, wlo + (hi - wlo) * (i + 1) // max(len(day_frames), 1),
                 f"写入 {day} {label}日K", skip_log=True)
        if not repo.refresh_view(table, parquet_glob(root / table)):
            raise RuntimeError(f"{label}日K视图刷新失败, 请检查数据目录")
        summary[asset] = {"days": len(written_days), "rows": rows, "symbols": len(written_symbols)}
        pending.append((asset, min(written_days), sorted(written_symbols), set(written_days)))

    health_entries: list[dict] = []
    for j, (asset, start, asset_symbols, days) in enumerate(pending):
        label = daily_health.ASSET_LABELS[asset]
        rlo = 60 + 35 * j // max(len(pending), 1)
        rhi = 60 + 35 * (j + 1) // max(len(pending), 1)
        mstage = _METRIC_STAGE_BY_ASSET.get(asset, "compute_enriched")
        emit(mstage, rlo, f"重算{label} {start} 起的受影响指标")

        def batch(cur: int, total: int, _lo: int = rlo, _hi: int = rhi,
                  _stage: str = mstage) -> None:
            pct = _lo + (_hi - _lo) * cur // max(total, 1)
            emit(_stage, pct, f"受影响{label}指标 {cur}/{total}",
                 stage_pct=int(100 * cur / total) if total else 0, skip_log=cur < total)

        recompute_daily_symbols(repo, asset, start=start, symbols=asset_symbols,
                                on_batch_done=batch)
        daily_health.mark_enriched_ready(root, asset, start=start, symbols=asset_symbols, days=days)
        health_entries.append({"asset_type": asset, "day": start.isoformat()})

    if pending:
        _refresh_repair_dependents(repo, health_entries, {a for a, *_ in pending}, emit)
        for asset, start, _symbols, days in pending:
            daily_health.complete(root, asset, start=start, symbols=None, days=days)
    return {"start_date": start_date.isoformat(), "end_date": end_date.isoformat(), "assets": summary}


def run_repair_daily(
    repo: KlineRepository,
    capset: CapabilitySet,
    start_date: date,
    end_date: date | None = None,
    on_progress: Callable | None = None,
    symbols: list[str] | None = None,
) -> dict:
    """修正 / 补全数据 — 复用盘后管道,日期范围由用户指定。

    通过 run_now(override_start_date=start_date) 把日K/除权/指数的拉取起点
    统一设为 start_date (到今天),其余流程与盘后管道完全一致。

    Args:
        repo:        数据仓库
        capset:      权限集
        start_date:  用户选定的起始日期
        end_date:    保留参数(目前盘后管道固定拉到今天, 此值未使用, 为接口兼容保留)
        on_progress: 进度回调
        symbols:     完整性自动修复传入的坏标的清单 (issue #514: 定向重拉,
                     不再全市场); 手动修正不传 = 全标的池。

    Returns:
        run_now() 的完整结果 dict。
    """
    today = cn_today()
    if start_date > today:
        return {"error": "起始日期不能晚于今天"}

    logger.info(
        "repair_daily: run pipeline with override_start_date=%s symbols=%s",
        start_date, f"{len(symbols)} targeted" if symbols else "universe",
    )

    from app.jobs.daily_pipeline import run_now
    return run_now(
        repo, capset, on_progress=on_progress,
        override_start_date=start_date, override_symbols=symbols,
    )
