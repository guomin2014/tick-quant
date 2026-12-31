"""题材接力周期状态机测试。

覆盖: 阶段起点取龙头首板日、阶段编号全局单调递增、一日期一条记录、
断板日启动新阶段 (卡位/补位龙启动, 个股列只显示龙头)、候选连板达到 4 板才确认晋级、
带动性判定 (涨停家数过少不算阶段启动/龙头, 阶段起点取带动日)、震荡超时无新首板/
旧龙头连续跌停退潮、可配置情绪与确认规则, 以及成分股口径不因概念标签切换截断连板。
"""
from datetime import date, timedelta
from itertools import pairwise
from types import SimpleNamespace

import polars as pl

from app.services.concept_cycle import (
    _run_machine,
    build_cycle_analysis,
    merge_refreshed_cycle,
    params_fingerprint,
    refresh_window_days,
)
from app.services.concept_leader import parse_concept_mappings


def _days(start: date, n: int) -> list[date]:
    return [start + timedelta(days=i) for i in range(n)]


def _cell(
    up: bool = False,
    down: bool = False,
    *,
    pct: float = 0.0,
    boards: int = 0,
    zhaban: bool = False,
    limit_time: str | None = None,
) -> dict:
    return {
        "up": up,
        "down": down,
        "close": 10.0,
        "pct": pct,
        "amount": 1e8,
        "turnover": 0.05,
        "mcap": 1e9,
        "fmv": 8e8,
        "reason": "放量涨停" if up else "",
        "ltype": "放量" if up else "",
        "seal": 1e7 if up else None,
        "seal_max": 2e7 if up else None,
        "limit_time": limit_time,
        "pool_cnt": boards,
        "concepts": [],
        "zhaban": zhaban,
    }


def _build_series(
    days: list[date],
    specs: dict[str, dict[int, dict]],
) -> dict[str, dict[str, dict]]:
    """specs: sym -> {day_idx: cell fields}; 未指定的日子视为非涨停/非跌停。"""
    out: dict[str, dict[str, dict]] = {}
    for sym, per_day in specs.items():
        out[sym] = {}
        for i, d in enumerate(days):
            base = dict(per_day.get(i) or {})
            up = bool(base.pop("up", False))
            down = bool(base.pop("down", False))
            cell = _cell(up=up, down=down, **base)
            out[sym][d.isoformat()] = cell
    return out


def _run(days: list[date], specs: dict[str, dict[int, dict]], **overrides):
    series = _build_series(days, specs)
    iso = [d.isoformat() for d in days]
    universe = list(specs)
    names = {s: f"股{s[:6]}" for s in universe}
    kwargs = dict(
        cal_days=iso,
        iso_days=iso,
        window_set=set(days),
        day_idx={d: i for i, d in enumerate(iso)},
        universe=universe,
        series=series,
        participates=lambda sym, d: bool(series[sym][d]["up"]),
        names_map=names,
        stocks_map={s: {"name": names[s]} for s in universe},
        theme="测试题材",
        is_leader_tab=False,
        cycle_window=10,
        leader_min_boards=3,
        relay_min_boards=4,
        drive_min_ups=1,
        oscillation_days=3,
        down_streak=2,
        fade_limit_downs=3,
        divergence_min_breaks=3,
        divergence_min_downs=3,
        fade_member_ratio=0.15,
        divergence_break_ratio=0.5,
        divergence_down_ratio=0.05,
    )
    kwargs.update(overrides)
    return _run_machine(**kwargs)


def _row(res: dict, date_str: str) -> dict:
    rows = [e for e in res["events"] if e["date"] == date_str]
    assert len(rows) == 1, f"{date_str} 应只有一条记录, got {len(rows)}"
    return rows[0]


def test_stage_start_first_board_monotonic_and_one_row_per_date():
    days = _days(date(2026, 12, 1), 11)
    iso = [d.isoformat() for d in days]
    specs = {
        # A: D0..D2 三连板 → D3 断板
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"pct": 0.01},
        },
        # B: 断板日首板 → D6 四板确认接力 → D7 断板
        "B": {
            3: {"up": True, "boards": 1, "pct": 0.10},
            4: {"up": True, "boards": 2, "pct": 0.10},
            5: {"up": True, "boards": 3, "pct": 0.10},
            6: {"up": True, "boards": 4, "pct": 0.10},
            7: {"pct": 0.01},
        },
        # C: 断板日首板 → D10 四板确认 (窗口结束仍保持进行中)
        "C": {
            7: {"up": True, "boards": 1, "pct": 0.10},
            8: {"up": True, "boards": 2, "pct": 0.10},
            9: {"up": True, "boards": 3, "pct": 0.10},
            10: {"up": True, "boards": 4, "pct": 0.10},
        },
    }
    res = _run(days, specs)
    # 一日期一条记录
    dates = [e["date"] for e in res["events"]]
    assert len(dates) == len(set(dates))
    # 阶段只能增长
    stages = [e["stage"] for e in res["events"]]
    assert all(a <= b for a, b in pairwise(stages))
    assert stages == [1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3]

    stages_meta = res["chains"][0]["stages"]
    assert [(s["stage"], s["leader"], s["start"], s["end"]) for s in stages_meta] == [
        (1, "A", iso[0], iso[2]),
        (2, "B", iso[3], iso[6]),
        (3, "C", iso[7], iso[10]),
    ]

    # 阶段起点 = 龙头首板日
    assert _row(res, iso[0])["event"] == "阶段龙头启动"
    assert _row(res, iso[0])["stage"] == 1

    # 阶段2起点 = 阶段1龙头断板日 (接力股首板即断板日), 当日为补位龙启动
    r3 = _row(res, iso[3])
    assert r3["event"] == "补位龙启动"
    assert r3["stage"] == 2
    assert r3["symbol"] == "B"
    assert r3["boards"] == "1板"
    assert any(s["event"] == "龙头断板" and s["symbol"] == "A" for s in r3["sub_events"])

    # 候选连板达到 4 板确认接力 (默认配置)
    r6 = _row(res, iso[6])
    assert r6["event"] == "候选确认" and r6["symbol"] == "B" and r6["stage"] == 2
    assert r6["boards"] == "4板"

    # 阶段3起点 = 阶段2龙头断板日
    r7 = _row(res, iso[7])
    assert r7["event"] == "补位龙启动"
    assert r7["symbol"] == "C" and r7["stage"] == 3
    r10 = _row(res, iso[10])
    assert r10["event"] == "候选确认" and r10["symbol"] == "C" and r10["stage"] == 3
    assert r10["boards"] == "4板"

    # 窗口结束仍处于进行中
    assert res["chains"][0]["status"] == "进行中"
    assert stages_meta[-1]["status"] == "进行中"


def test_stage_leader_prefers_higher_full_run_over_smaller_symbol():
    """同一天达标并列时, 取本轮完整连板高度更高者为阶段龙头 (非按代码)。"""
    days = _days(date(2026, 12, 1), 6)
    iso = [d.isoformat() for d in days]
    specs = {
        "000001.SZ": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"pct": 0.01},
        },
        "000002.SZ": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"up": True, "boards": 4, "pct": 0.10},
            4: {"pct": 0.01},
        },
    }
    res = _run(days, specs)
    stage = res["chains"][0]["stages"][0]
    assert stage["leader"] == "000002.SZ"
    assert stage["start"] == iso[0]
    assert stage["peak_boards"] == 4
    assert stage["peak_date"] == iso[3]
    first = _row(res, iso[0])
    assert first["event"] == "阶段龙头启动" and first["symbol"] == "000002.SZ"
    assert first["boards"] == "1板"


def test_stage_leader_tie_prefers_earlier_limit_up_time_on_start_day():
    """完整连板高度与起涨日都相同时, 首板日更早封板者为阶段龙头。"""
    days = _days(date(2026, 12, 1), 5)
    iso = [d.isoformat() for d in days]
    specs = {
        "000001.SZ": {
            0: {"up": True, "boards": 1, "pct": 0.10, "limit_time": "14:00"},
            1: {"up": True, "boards": 2, "pct": 0.10, "limit_time": "14:05"},
            2: {"up": True, "boards": 3, "pct": 0.10, "limit_time": "14:10"},
            3: {"pct": 0.01},
        },
        "000002.SZ": {
            0: {"up": True, "boards": 1, "pct": 0.10, "limit_time": "09:30"},
            1: {"up": True, "boards": 2, "pct": 0.10, "limit_time": "09:30"},
            2: {"up": True, "boards": 3, "pct": 0.10, "limit_time": "09:30"},
            3: {"pct": 0.01},
        },
    }
    res = _run(days, specs)
    assert res["chains"][0]["stages"][0]["leader"] == "000002.SZ"
    assert res["chains"][0]["stages"][0]["start"] == iso[0]


def test_oscillation_timeout_without_new_first_board_fades():
    days = _days(date(2026, 12, 1), 9)
    iso = [d.isoformat() for d in days]
    specs = {
        # A D0..D2 三连板, D3 断板 (未大跌)
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"pct": 0.01},
        },
        # X 断板日 2板候选, 之后断板消失 → 未达 3 板不确认
        "X": {
            2: {"up": True, "boards": 1, "pct": 0.10},
            3: {"up": True, "boards": 2, "pct": 0.10},
        },
    }
    res = _run(days, specs)
    # D4 震荡1日, D5 2日, D6 3日, D7 4日无新首板 → 超过 3 日退潮
    assert _row(res, iso[4])["event"].startswith("震荡第")
    assert _row(res, iso[6])["verdict"] == "震荡"
    r7 = _row(res, iso[7])
    assert r7["event"] == "震荡超时无接力"
    assert r7["verdict"] == "退潮"
    assert res["chains"][0]["status"] == "已退潮"
    assert res["chains"][0]["stages"][0]["status"] == "退潮"
    assert res["chains"][0]["stages"][0]["end"] == iso[7]


def test_new_first_board_resets_oscillation_timer():
    days = _days(date(2026, 12, 1), 10)
    specs = {
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"pct": 0.01},
        },
        # D4-D6 无新首板 (震荡3日), D7 新首板重置计时 → 不触发退潮
        "N": {
            7: {"up": True, "boards": 1, "pct": 0.10},
        },
    }
    res = _run(days, specs)
    assert res["chains"][0]["status"] == "进行中"
    assert all(e["verdict"] != "退潮" for e in res["events"])


def test_old_leader_consecutive_limit_down_fades():
    days = _days(date(2026, 12, 1), 7)
    iso = [d.isoformat() for d in days]
    specs = {
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"pct": -0.05},
            4: {"down": True, "pct": -0.10},
            5: {"down": True, "pct": -0.10},
        },
        # 每日有新首板, 确保退潮由连续跌停触发而非震荡超时
        "N5": {4: {"up": True, "boards": 1, "pct": 0.10}},
        "N6": {5: {"up": True, "boards": 1, "pct": 0.10}},
    }
    res = _run(days, specs)
    assert _row(res, iso[4])["verdict"] == "震荡"
    r5 = _row(res, iso[5])
    assert r5["event"] == "旧龙头连续跌停"
    assert r5["boards"] == "2连跌停"
    assert r5["verdict"] == "退潮"
    assert res["chains"][0]["status"] == "已退潮"


def test_osc_candidate_not_confirmed_without_strong_signal():
    """震荡期新首板候选连板达 4 板但未超上一阶段峰值且非一字 → 只算补涨。"""
    days = _days(date(2026, 12, 1), 13)
    iso = [d.isoformat() for d in days]
    specs = {
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"pct": 0.01},
        },
        # B 断板日首板 → D6 四板确认 (阶段2, 峰值4板), D7 断板
        "B": {
            3: {"up": True, "boards": 1, "pct": 0.10},
            4: {"up": True, "boards": 2, "pct": 0.10},
            5: {"up": True, "boards": 3, "pct": 0.10},
            6: {"up": True, "boards": 4, "pct": 0.10},
            7: {"pct": 0.01},
        },
        # C 断板后震荡期 D8 新首板 (非一字) → D11 四板, 未超峰值且非高潮不确认
        "C": {
            8: {"up": True, "boards": 1, "pct": 0.10},
            9: {"up": True, "boards": 2, "pct": 0.10},
            10: {"up": True, "boards": 3, "pct": 0.10},
            11: {"up": True, "boards": 4, "pct": 0.10},
        },
    }
    res = _run(days, specs)
    stages = res["chains"][0]["stages"]
    assert stages[1]["leader"] == "B"
    assert stages[1]["start"] == iso[3]
    # C 四板日不产生候选确认
    assert all(
        not (e["date"] == iso[11] and e["event"] == "候选确认")
        for e in res["events"]
    )
    # C 之后无新首板 → 震荡超时退潮
    r = _row(res, iso[12])
    assert r["event"] == "震荡超时无接力"
    assert r["verdict"] == "退潮"
    assert res["chains"][0]["status"] == "已退潮"


def _osc_stage_setup(days: list[date], climax_day_offsets: set[int]) -> dict[str, dict[int, dict]]:
    """构造阶段1(3板)→阶段2(5板, D8断板)→D9起 C 的 osc 候选场景。

    climax_day_offsets: 在这些日子额外补足 6 只首板, 使题材涨停数达到 7 只。
    """
    specs: dict[str, dict[int, dict]] = {
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"pct": 0.01},
        },
        # B 在 A 断板日首板, 作为 break 来源 D5 三板确认阶段2, 峰值冲到 5 板, D8 断板
        "B": {
            3: {"up": True, "boards": 1, "pct": 0.10},
            4: {"up": True, "boards": 2, "pct": 0.10},
            5: {"up": True, "boards": 3, "pct": 0.10},
            6: {"up": True, "boards": 4, "pct": 0.10},
            7: {"up": True, "boards": 5, "pct": 0.10},
            8: {"pct": 0.01},
        },
        # C: D9 首板, 连续冲板到 D12 四板
        "C": {
            9: {"up": True, "boards": 1, "pct": 0.10},
            10: {"up": True, "boards": 2, "pct": 0.10},
            11: {"up": True, "boards": 3, "pct": 0.10},
            12: {"up": True, "boards": 4, "pct": 0.10},
        },
    }
    for offset in climax_day_offsets:
        for i in range(6):
            specs[f"F{offset}_{i}"] = {
                offset: {"up": True, "boards": 1, "pct": 0.10},
            }
    return specs


def test_osc_candidate_first_board_climax_confirms_when_above_three_boards():
    """osc 候选连板超过 3 板且首板当天涨停 >= 7 只 (高潮) → 确认新阶段。"""
    days = _days(date(2026, 12, 1), 14)
    iso = [d.isoformat() for d in days]
    specs = _osc_stage_setup(days, {9})
    res = _run(days, specs)
    stages = res["chains"][0]["stages"]
    assert len(stages) == 3
    third = stages[2]
    assert third["leader"] == "C"
    assert third["start"] == iso[9]
    confirm = [e for e in res["events"] if e["date"] == iso[12] and e["event"] == "候选确认"]
    assert len(confirm) == 1 and confirm[0]["symbol"] == "C" and confirm[0]["boards"] == "4板"


def test_osc_candidate_second_board_climax_confirms_when_above_three_boards():
    """osc 候选连板超过 3 板且 2 板当天涨停 >= 7 只 (高潮) → 确认新阶段。"""
    days = _days(date(2026, 12, 1), 14)
    iso = [d.isoformat() for d in days]
    specs = _osc_stage_setup(days, {10})
    res = _run(days, specs)
    stages = res["chains"][0]["stages"]
    assert len(stages) == 3
    assert stages[2]["leader"] == "C" and stages[2]["start"] == iso[9]
    assert any(
        e["date"] == iso[12] and e["event"] == "候选确认" and e["symbol"] == "C"
        for e in res["events"]
    )


def test_osc_candidate_climax_requires_more_than_three_boards():
    """三连板即使首板当天高潮也不触发新增确认条件。"""
    days = _days(date(2026, 12, 1), 14)
    specs = _osc_stage_setup(days, {9})
    specs["C"].pop(12)
    res = _run(days, specs)
    assert all(
        not (e["event"] == "候选确认" and e.get("symbol") == "C")
        for e in res["events"]
    )
    assert len(res["chains"][0]["stages"]) == 2


def test_osc_candidate_climax_requires_seven_limit_ups():
    """四连板但首板/2板当天涨停仅 6 只 → 不满足高潮条件, 不确认。"""
    days = _days(date(2026, 12, 1), 14)
    specs = _osc_stage_setup(days, {10})
    # 去掉 2 板日的一只额外首板, 当日题材涨停数降为 6 (C + 5 只)
    specs.pop("F10_0")
    res = _run(days, specs)
    assert all(
        not (e["event"] == "候选确认" and e.get("symbol") == "C")
        for e in res["events"]
    )
    assert len(res["chains"][0]["stages"]) == 2


def test_stage_numbering_continues_after_fade_and_new_chain():
    days = _days(date(2026, 12, 1), 12)
    iso = [d.isoformat() for d in days]
    specs = {
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"pct": 0.01},
        },
        # 退潮后新龙头 D8 首板 → D10 3板触发新链, 阶段编号应继续为 2
        "Z": {
            8: {"up": True, "boards": 1, "pct": 0.10},
            9: {"up": True, "boards": 2, "pct": 0.10},
            10: {"up": True, "boards": 3, "pct": 0.10},
            11: {"up": True, "boards": 4, "pct": 0.10},
        },
    }
    res = _run(days, specs)
    assert res["chains"][0]["status"] == "已退潮"
    assert _row(res, iso[7])["verdict"] == "退潮"
    second = res["chains"][1]["stages"][0]
    assert second["stage"] == 2 and second["leader"] == "Z"
    assert second["start"] == iso[8]
    stages = [e["stage"] for e in res["events"]]
    assert all(a <= b for a, b in pairwise(stages))


def _write_enriched(root, day: date, rows: list[dict]) -> None:
    pdir = root / "kline_daily_enriched" / f"date={day.isoformat()}"
    pdir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": [r["symbol"] for r in rows],
            "close": [r["close"] for r in rows],
            "consecutive_limit_ups": [r.get("boards", 0) for r in rows],
            "consecutive_limit_downs": [r.get("down_boards", 0) for r in rows],
            "amount": [1e8 for _ in rows],
            "turnover_rate": [0.05 for _ in rows],
        }
    ).write_parquet(pdir / "part.parquet")


def _write_ext(root, day: date, rows: list[tuple[str, str, str] | tuple[str, str, str, str]]) -> None:
    pdir = root / "ext_data" / "ext_limit_up_concept" / "timeseries" / f"date={day.isoformat()}"
    pdir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "concept": [r[1] for r in rows],
            "reason": [r[2] for r in rows],
            "abnormal_reason": [r[3] if len(r) > 3 else "" for r in rows],
            "stock_name": [f"名称{r[0][:6]}" for r in rows],
        }
    ).write_parquet(pdir / "part.parquet")


def _write_instruments(root, names: dict[str, str]) -> None:
    idir = root / "instruments"
    idir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": list(names),
            "name": list(names.values()),
            "total_shares": [1e8 for _ in names],
            "float_shares": [8e7 for _ in names],
        }
    ).write_parquet(idir / "instruments.parquet")


def test_non_theme_concept_limit_up_excluded_from_cycle(tmp_path):
    """成分股涨停但当日概念标签不属于本分组时, 不计入情绪周期统计。"""
    days = _days(date(2026, 12, 1), 8)
    sym = "002197.SZ"
    other = "000001.SZ"
    closes = [10.0, 11.0, 12.1, 13.31, 12.0, 11.5, 11.0, 12.1]
    boards = [1, 2, 3, 4, 0, 0, 0, 1]
    for i, d in enumerate(days):
        _write_enriched(
            tmp_path,
            d,
            [
                {"symbol": sym, "close": closes[i], "boards": boards[i]},
                {"symbol": other, "close": 10.0, "boards": 1 if i == 2 else 0},
            ],
        )
    # sym D0..D3 涨停概念为「国产算力」(未映射到量子科技), 仅最后一日才映射归入量子科技
    for i in range(4):
        _write_ext(tmp_path, days[i], [(sym, "国产算力", "放量涨停")])
    _write_ext(tmp_path, days[2], [(other, "量子科技", "放量涨停")])
    _write_ext(tmp_path, days[7], [(sym, "AI安全", "放量涨停")])
    _write_instruments(tmp_path, {sym: "证通电子", other: "量子测试"})

    rules = parse_concept_mappings(
        f'[{{"from":"AI安全","to":"量子科技",'
        f'"start_date":"{days[7].isoformat()}","end_date":"{days[7].isoformat()}"}}]'
    )
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    res = build_cycle_analysis(
        repo,
        tab_key="concept:量子科技",
        window_days=len(days),
        recent_days=1,
        leader_days=3,
        top_n=10,
        mappings=rules,
        excluded_concepts=set(),
        drive_min_ups=1,
    )
    assert not res.get("error"), res
    assert res["analysis_start"] == days[2].isoformat()
    # sym 的 4 连板概念为算力, 不能作为量子科技龙头/候选进入周期
    assert res["chains"] == []
    assert res["events"] == []
    assert res["overview"]["status"] == "未启动"


def test_manual_stages_rebuild_intervals_with_anchored_leader():
    """手动阶段划分: 按给定区间与锚定龙头重建单链多阶段。"""
    days = _days(date(2026, 12, 1), 8)
    iso = [d.isoformat() for d in days]
    specs = {
        "000001.SZ": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
        },
        # 次阶段锚定龙头 (代码前缀解析), D3 起连续涨停
        "000003.SZ": {
            3: {"up": True, "boards": 1, "pct": 0.10},
            4: {"up": True, "boards": 2, "pct": 0.10},
            5: {"up": True, "boards": 3, "pct": 0.10},
            6: {"up": True, "boards": 4, "pct": 0.10},
            7: {"up": True, "boards": 5, "pct": 0.10},
        },
    }
    res = _run(days, specs, manual_stages=[
        {"name": "启动期", "start": iso[0], "end": iso[2], "leader": "000001"},
        {"name": "主升期", "start": iso[3], "end": iso[7], "leader": "000003"},
    ])
    assert len(res["chains"]) == 1
    stages = res["chains"][0]["stages"]
    assert [(s["stage"], s["name"], s["leader"], s["start"], s["end"]) for s in stages] == [
        (1, "启动期", "000001.SZ", iso[0], iso[2]),
        (2, "主升期", "000003.SZ", iso[3], iso[7]),
    ]
    # 第一阶段龙头 D2 断板, 阶段2按手动起点 D3 启动
    assert stages[0]["break_date"] == iso[2]
    r3 = _row(res, iso[3])
    assert r3["event"] == "补位龙启动" and r3["symbol"] == "000003.SZ"
    assert r3["stage"] == 2 and r3["boards"] == "1板"
    # 每个交易日仅一条事件/情绪记录
    dates = [e["date"] for e in res["events"]]
    assert dates == iso


def test_concept_tag_switch_resets_cycle_board_streak(tmp_path):
    """同日概念标签切到其它概念会打断本分组的连板计数, 阶段起点需从新序列开始。"""
    days = _days(date(2026, 12, 1), 7)
    sym = "002197.SZ"
    concept_by_day = ["量子科技", "量子科技", "国产算力", "量子科技", "量子科技", "量子科技", "量子科技"]
    boards = [1, 2, 3, 1, 2, 3, 4]
    for i, d in enumerate(days):
        _write_enriched(tmp_path, d, [{"symbol": sym, "close": 10.0 + i, "boards": boards[i]}])
        _write_ext(tmp_path, d, [(sym, concept_by_day[i], "放量涨停")])
    _write_instruments(tmp_path, {sym: "测试股"})

    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    res = build_cycle_analysis(
        repo,
        tab_key="concept:量子科技",
        window_days=len(days),
        recent_days=1,
        leader_days=3,
        top_n=10,
        mappings=[],
        excluded_concepts=set(),
        drive_min_ups=1,
    )
    assert not res.get("error"), res
    stages = res["chains"][0]["stages"]
    # D2 概念变为国产算力不计入量子分组连板 → 新序列从 D3 首板起算
    assert stages[0]["start"] == days[3].isoformat()
    assert stages[0]["peak_boards"] == 4
    assert stages[0]["peak_date"] == days[6].isoformat()
    first_event = res["events"][0]
    assert first_event["date"] == days[3].isoformat()
    assert first_event["event"] == "阶段龙头启动"
    assert first_event["boards"] == "1板"


def test_event_reason_uses_concept_group_abnormal_reason(tmp_path):
    """涨停原因取「涨停股池：按概念分组」中本分组行的 abnormal_reason。"""
    days = _days(date(2026, 12, 1), 3)
    sym = "000001.SZ"
    closes = [10.0, 11.0, 12.1]
    boards = [1, 2, 3]
    for i, d in enumerate(days):
        _write_enriched(tmp_path, d, [{"symbol": sym, "close": closes[i], "boards": boards[i]}])
        rows: list[tuple[str, str, str, str]] = [(sym, "其他概念", "放量涨停", "其他原因")]
        if i == 0:
            rows.append((sym, "量子科技", "一字涨停||放量涨停", "量子科技利好"))
        else:
            rows.append((sym, "量子科技", "放量涨停", "量子科技利好"))
        _write_ext(tmp_path, d, rows)
    _write_instruments(tmp_path, {sym: "测试龙头"})

    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    res = build_cycle_analysis(
        repo,
        tab_key="concept:量子科技",
        window_days=len(days),
        recent_days=1,
        leader_days=3,
        top_n=10,
        mappings=[],
        excluded_concepts=set(),
        drive_min_ups=1,
    )
    assert not res.get("error"), res
    start = _row(res, days[0].isoformat())
    assert start["event"] == "阶段龙头启动"
    assert start["reason"] == "量子科技利好"


def test_merge_refreshed_cycle_only_updates_last_stage(tmp_path):
    """刷新只重算最后一个阶段: 新增交易日并入最后阶段, 历史阶段/事件保持不变。"""
    all_days = _days(date(2026, 12, 1), 9)
    old_days = all_days[:8]
    symbols = ["000001.SZ", "000002.SZ", "000003.SZ"]

    def write_day(day: date, idx: int, with_new_day: bool) -> None:
        rows = []
        # A: D0..D2 三连板后断板 (阶段1)
        a_boards = {0: 1, 1: 2, 2: 3}.get(idx, 0)
        rows.append({"symbol": symbols[0], "close": 10.0 + idx * 0.1, "boards": a_boards})
        # B: D3 首板 → D5 三板确认阶段2, D6/D7 继续涨停, 新交易日 D8 断板
        b_boards = {3: 1, 4: 2, 5: 3, 6: 4, 7: 5}.get(idx, 0)
        rows.append({"symbol": symbols[1], "close": 10.0 + idx * 0.1, "boards": b_boards})
        # C: 新交易日 D8 首板, 避免最后阶段直接退潮
        c_boards = 1 if (with_new_day and idx == 8) else 0
        rows.append({"symbol": symbols[2], "close": 10.0, "boards": c_boards})
        _write_enriched(tmp_path, day, rows)
        ext_rows: list[tuple[str, str, str, str]] = []
        if a_boards:
            ext_rows.append((symbols[0], "量子科技", "放量涨停", "A原因"))
        if b_boards:
            ext_rows.append((symbols[1], "量子科技", "放量涨停", "B原因"))
        if c_boards:
            ext_rows.append((symbols[2], "量子科技", "放量涨停", "C原因"))
        if ext_rows:
            _write_ext(tmp_path, day, ext_rows)

    for idx, day in enumerate(old_days):
        write_day(day, idx, False)
    _write_instruments(tmp_path, {
        symbols[0]: "龙头A", symbols[1]: "龙头B", symbols[2]: "龙头C",
    })
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    kwargs = dict(
        tab_key="concept:量子科技",
        recent_days=1,
        leader_days=3,
        top_n=10,
        mappings=[],
        excluded_concepts=set(),
        drive_min_ups=1,
    )
    old = build_cycle_analysis(repo, window_days=len(old_days), **kwargs)
    assert not old.get("error"), old
    old = dict(old)
    old["window_end"] = old["as_of"]
    old["params"] = {"window_days": len(old_days), "marker": "old"}
    old["chains"][0]["stages"][0]["name"] = "旧阶段名"
    old["events"][0]["event"] = "旧事件"
    old_stage1 = old["chains"][0]["stages"][0]
    old_last_start = old["chains"][0]["stages"][-1]["start"]
    assert [s["stage"] for s in old["chains"][0]["stages"]] == [1, 2]
    assert old["chains"][0]["stages"][-1]["end"] == old_days[-1].isoformat()

    write_day(all_days[8], 8, True)
    fresh = build_cycle_analysis(repo, window_days=len(all_days), **kwargs)
    assert not fresh.get("error"), fresh
    fresh = dict(fresh)
    fresh["window_end"] = fresh["as_of"]
    fresh["params"] = {"window_days": len(all_days)}

    assert refresh_window_days(repo, old, len(old_days)) == len(all_days)
    merged = merge_refreshed_cycle(old, fresh)
    stages = merged["chains"][0]["stages"]
    assert [s["stage"] for s in stages] == [1, 2]
    # 阶段1完全保留旧记录 (包括人工修改过的名称)
    assert stages[0]["name"] == "旧阶段名"
    assert stages[0]["leader"] == old_stage1["leader"]
    assert stages[0]["start"] == old_stage1["start"]
    assert stages[0]["end"] == old_stage1["end"]
    # 最后阶段由新结果刷新: 纳入 D8
    last = stages[-1]
    assert last["start"] == old_last_start
    assert last["end"] == all_days[8].isoformat()
    assert any(e["date"] == all_days[8].isoformat() for e in merged["events"])
    assert any(r["date"] == all_days[8].isoformat() for r in merged["daily"])
    # 历史阶段事件保留旧记录 (旧事件标记仍存在)
    assert merged["events"][0]["event"] == "旧事件"
    # 参数保留旧配置, 窗口结束日推进到最新
    assert merged["params"] == {"window_days": len(old_days), "marker": "old"}
    assert merged["window_end"] == all_days[8].isoformat()
    # 成员序列合并旧/新日期, 新交易日股票数据可用
    assert all_days[8].isoformat() in merged["series"][symbols[2]]["dates"]
    assert all_days[0].isoformat() in merged["series"][symbols[0]]["dates"]


def _limit_up_crowd_specs(days: list[date], extra_count: int) -> dict[str, dict[int, dict]]:
    """D0..D2 龙头 A 三连板, D3 断板跌停; D3 另有 extra_count 只首板。"""
    specs: dict[str, dict[int, dict]] = {
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"down": True, "pct": -0.10},
        },
    }
    for i in range(extra_count):
        specs[f"X{i:02d}"] = {3: {"up": True, "boards": 1, "pct": 0.10}}
    return specs


def test_daily_sentiment_absolute_limit_up_thresholds_take_priority():
    """涨停家数达阈值优先判高潮/极致, 覆盖龙头断板与跌停带来的分歧。"""
    days = _days(date(2026, 12, 24), 4)
    iso = [d.isoformat() for d in days]
    stages = [{"name": "", "start": iso[0], "end": iso[3], "leader": "A"}]

    def verdict(extra: int, **overrides) -> str:
        res = _run(days, _limit_up_crowd_specs(days, extra), manual_stages=stages, **overrides)
        row = next(r for r in res["daily"] if r["date"] == iso[3])
        return row["sentiment"]

    # 6 只未达高潮阈值 → 仍按龙头断板+跌停判分歧
    assert verdict(6) == "分歧"
    # 达到 7 只 → 高潮 (重新计算后 8/15 同理覆盖分歧)
    assert verdict(7) == "高潮"
    assert verdict(14) == "高潮"
    # 达到 15 只 → 极致
    assert verdict(15) == "极致"
    assert verdict(20) == "极致"


def test_daily_sentiment_thresholds_are_configurable():
    days = _days(date(2026, 12, 24), 4)
    iso = [d.isoformat() for d in days]
    stages = [{"name": "", "start": iso[0], "end": iso[3], "leader": "A"}]
    specs = _limit_up_crowd_specs(days, 4)

    res = _run(days, specs, manual_stages=stages)
    row = next(r for r in res["daily"] if r["date"] == iso[3])
    assert row["sentiment"] == "分歧"

    res = _run(days, specs, manual_stages=stages, climax_ups=4, extreme_ups=6)
    row = next(r for r in res["daily"] if r["date"] == iso[3])
    assert row["sentiment"] == "高潮"

    res = _run(days, specs, manual_stages=stages, climax_ups=4, extreme_ups=4)
    row = next(r for r in res["daily"] if r["date"] == iso[3])
    assert row["sentiment"] == "极致"


def test_cycle_fingerprint_changes_with_sentiment_thresholds():
    args = ("concept:机器人", 30, 3, 5, 10, [], set())
    base = params_fingerprint(
        *args,
        {"climax_ups": 7, "extreme_ups": 15, "ice_point_downs": 5,
         "osc_climax_ups": 7, "relay_min_boards": 4},
    )
    variants = [
        {"climax_ups": 8, "extreme_ups": 15},
        {"climax_ups": 7, "extreme_ups": 20},
        {"climax_ups": 7, "extreme_ups": 15, "ice_point_downs": 6},
        {"climax_ups": 7, "extreme_ups": 15, "osc_climax_ups": 6},
        {"climax_ups": 7, "extreme_ups": 15, "relay_min_boards": 5},
        {"climax_ups": 7, "extreme_ups": 15, "drive_min_ups": 4},
    ]
    for patch in variants:
        assert base != params_fingerprint(*args, {**{"climax_ups": 7, "extreme_ups": 15}, **patch})


def _sentiment_split_specs(down_count: int, *, extra_prev_up: bool = False, leader_up: bool = True):
    """手动阶段情绪测试夹具: D4 有 down_count 只跌停, 昨日涨停今日是否半数继续可控。"""
    days = _days(date(2026, 12, 24), 5)
    specs: dict[str, dict[int, dict]] = {
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"up": True, "boards": 4, "pct": 0.10},
            4: {"up": True, "boards": 5, "pct": 0.10} if leader_up else {"pct": -0.02},
        },
        "X": {3: {"up": True, "boards": 1, "pct": 0.10}},
    }
    if extra_prev_up:
        specs["Y"] = {3: {"up": True, "boards": 1, "pct": 0.10}}
    for i in range(down_count):
        specs[f"D{i:02d}"] = {4: {"down": True, "pct": -0.10}}
    return days, specs


def test_sentiment_split_divergence_and_ice_point_rules():
    """跌停超过阈值时: 龙头仍涨停且半数继续 → 分化, 否则分歧; 龙头未涨停 → 冰点; 等于阈值 → 冰点。"""
    days, specs = _sentiment_split_specs(6)
    iso = [d.isoformat() for d in days]
    stage = [{"name": "", "start": iso[0], "end": iso[4], "leader": "A"}]

    def day4_label(sp: dict, **kwargs) -> str:
        res = _run(days, sp, manual_stages=stage, **kwargs)
        return next(r for r in res["daily"] if r["date"] == iso[4])["sentiment"]

    # 昨日涨停 A/X 两只, 今日仅 A 继续涨停 (一半), 龙头 A 仍涨停, 跌停 6 > 5 → 分化
    assert day4_label(specs) == "分化"
    # 昨日涨停 3 只, 今日仅 1 只继续 (< 一半) → 分歧
    days2, specs2 = _sentiment_split_specs(6, extra_prev_up=True)
    assert days2 == days
    assert day4_label(specs2) == "分歧"
    # 龙头当日断板/未涨停 → 即使跌停超过阈值也判冰点
    _, specs_no_leader = _sentiment_split_specs(6, leader_up=False)
    assert day4_label(specs_no_leader) == "冰点"
    # 跌停数等于阈值 (5) → 冰点
    _, specs_ice = _sentiment_split_specs(5)
    assert day4_label(specs_ice) == "冰点"
    # 阈值可配置: 冰点阈值改为 2 时, 跌停 2 → 冰点, 跌停 3 → 分化
    _, specs_cfg_ice = _sentiment_split_specs(2)
    _, specs_cfg_split = _sentiment_split_specs(3)
    assert day4_label(specs_cfg_ice, ice_point_downs=2) == "冰点"
    assert day4_label(specs_cfg_split, ice_point_downs=2) == "分化"


def test_osc_candidate_climax_threshold_is_configurable():
    """候选首板/2板日高潮判定阈值可配置 (默认 7, 配置为 6 后 6 只涨停即确认)。"""
    days = _days(date(2026, 12, 1), 14)
    iso = [d.isoformat() for d in days]
    specs = _osc_stage_setup(days, {10})
    specs.pop("F10_0")  # 2 板日题材涨停数降为 6
    res_default = _run(days, specs)
    assert all(
        not (e["event"] == "候选确认" and e.get("symbol") == "C")
        for e in res_default["events"]
    )
    res_cfg = _run(days, specs, osc_climax_ups=6)
    assert any(
        e["date"] == iso[12] and e["event"] == "候选确认" and e["symbol"] == "C"
        for e in res_cfg["events"]
    )
    # 0 表示不要求高潮日
    specs_no_extra = _osc_stage_setup(days, set())
    res_off = _run(days, specs_no_extra, osc_climax_ups=0)
    assert any(
        e["date"] == iso[12] and e["event"] == "候选确认" and e["symbol"] == "C"
        for e in res_off["events"]
    )


def test_relay_confirm_boards_is_configurable():
    """候选确认晋级板数可配置: 默认 4 板; 改为 3 板提前确认, 改为 5 板不确认。"""
    days = _days(date(2026, 12, 1), 8)
    iso = [d.isoformat() for d in days]
    specs = {
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"pct": 0.01},
        },
        "B": {
            3: {"up": True, "boards": 1, "pct": 0.10},
            4: {"up": True, "boards": 2, "pct": 0.10},
            5: {"up": True, "boards": 3, "pct": 0.10},
            6: {"up": True, "boards": 4, "pct": 0.10},
            7: {"pct": 0.01},
        },
    }
    def confirm_dates(**kwargs) -> list[str]:
        res = _run(days, specs, **kwargs)
        return [e["date"] for e in res["events"]
                if e["event"] == "候选确认" and e.get("symbol") == "B"]

    assert confirm_dates() == [iso[6]]
    assert confirm_dates(relay_min_boards=3) == [iso[5]]
    assert confirm_dates(relay_min_boards=5) == []
    assert len(_run(days, specs, relay_min_boards=5)["chains"][0]["stages"]) == 1


def test_cycle_cache_one_file_per_concept_and_overwrite(tmp_path):
    """每个概念仅一个缓存文件: 新建/覆盖保存同一文件, 编辑/刷新按指纹可定位。"""
    from app.services.concept_cycle import load_cycle, save_cycle

    record = {
        "tab_key": "concept:量子科技",
        "fingerprint": "fp1",
        "as_of": "2026-12-30",
        "chains": [],
    }
    save_cycle(tmp_path, "fp1", record)
    cache_dir = tmp_path / "concept_leader_cycle"
    first_files = list(cache_dir.glob("*.json"))
    assert len(first_files) == 1

    save_cycle(tmp_path, "fp2", {**record, "fingerprint": "fp2", "as_of": "2026-12-31"})
    files = list(cache_dir.glob("*.json"))
    assert len(files) == 1 and files[0].name == first_files[0].name
    assert load_cycle(tmp_path, "fp2", tab_key="concept:量子科技")["as_of"] == "2026-12-31"
    # 指纹不一致视为未命中 (前端触发重建覆盖同一文件)
    assert load_cycle(tmp_path, "fp1", tab_key="concept:量子科技") is None
    # 仅按指纹 (编辑/刷新路径) 也能定位到概念文件
    assert load_cycle(tmp_path, "fp2")["tab_key"] == "concept:量子科技"

    save_cycle(tmp_path, "fp3", {"tab_key": "concept:机器人", "fingerprint": "fp3", "chains": []})
    assert len(list(cache_dir.glob("*.json"))) == 2

    # 非法 tab_key 不能逃出缓存目录
    save_cycle(tmp_path, "fp4", {"tab_key": "concept:../../evil", "fingerprint": "fp4", "chains": []})
    assert all(p.parent == cache_dir for p in cache_dir.glob("*.json"))


def test_cycle_api_create_and_refresh_overwrite_same_cache_file(tmp_path):
    """接口新建与刷新均覆盖同一概念缓存文件。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.screener import router

    all_days = _days(date(2026, 12, 1), 9)
    old_days = all_days[:8]
    symbols = ["000001.SZ", "000002.SZ", "000003.SZ"]

    def write_day(day: date, idx: int, with_new_day: bool) -> None:
        rows = []
        a_boards = {0: 1, 1: 2, 2: 3}.get(idx, 0)
        rows.append({"symbol": symbols[0], "close": 10.0 + idx * 0.1, "boards": a_boards})
        b_boards = {3: 1, 4: 2, 5: 3, 6: 4, 7: 5}.get(idx, 0)
        rows.append({"symbol": symbols[1], "close": 10.0 + idx * 0.1, "boards": b_boards})
        c_boards = 1 if (with_new_day and idx == 8) else 0
        rows.append({"symbol": symbols[2], "close": 10.0, "boards": c_boards})
        _write_enriched(tmp_path, day, rows)
        ext_rows: list[tuple[str, str, str, str]] = []
        if a_boards:
            ext_rows.append((symbols[0], "量子科技", "放量涨停", "A原因"))
        if b_boards:
            ext_rows.append((symbols[1], "量子科技", "放量涨停", "B原因"))
        if c_boards:
            ext_rows.append((symbols[2], "量子科技", "放量涨停", "C原因"))
        if ext_rows:
            _write_ext(tmp_path, day, ext_rows)

    for idx, day in enumerate(old_days):
        write_day(day, idx, False)
    _write_instruments(tmp_path, {
        symbols[0]: "龙头A", symbols[1]: "龙头B", symbols[2]: "龙头C",
    })

    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    body = {
        "tab_key": "concept:量子科技",
        "window_days": 8,
        "recent_days": 1,
        "leader_days": 3,
        "top_n": 10,
        "drive_min_ups": 1,
    }
    with TestClient(app) as client:
        created = client.post("/api/screener/concept-leader/cycle", json=body)
        assert created.status_code == 200, created.text
        fp = created.json()["fingerprint"]
        cache_dir = tmp_path / "concept_leader_cycle"
        files = list(cache_dir.glob("*.json"))
        assert len(files) == 1
        assert created.json()["window_end"] == old_days[-1].isoformat()

        write_day(all_days[8], 8, True)
        refreshed = client.post(
            "/api/screener/concept-leader/cycle/refresh",
            json={"fingerprint": fp, "tab_key": "concept:量子科技"},
        )
        assert refreshed.status_code == 200, refreshed.text
        files_after = list(cache_dir.glob("*.json"))
        assert len(files_after) == 1
        assert files_after[0].name == files[0].name
        assert refreshed.json()["window_end"] == all_days[8].isoformat()


def _drive_scenario_specs(*, with_strong_leader: bool, relay_boards: int = 4):
    """带动性场景夹具.

    阶段1: A D0..D2 三连板, D3 断板; D3 另有 6 只跌停 (情绪分歧).
    D4 弱势修复日: 仅 B + X 首板 (题材涨停 2 只, 无带动性).
    D5 强势带动日: C 一字首板 (with_strong_leader) / 仅 B 二板 + 2 只跟风首板.
    D6: 旧龙头 A 连续 2 日跌停; B 继续冲板.
    """
    days = _days(date(2026, 12, 1), 11)
    specs: dict[str, dict[int, dict]] = {
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"pct": -0.02},
            4: {"pct": -0.02},
            5: {"down": True, "pct": -0.10},
            6: {"down": True, "pct": -0.10},
        },
        # B: D4 弱势日首板; 有 C 时三板后断板 (完整高度低于 C), 否则四板
        "B": {
            4: {"up": True, "boards": 1, "pct": 0.10, "limit_time": "09:40"},
            5: {"up": True, "boards": 2, "pct": 0.10},
            6: {"up": True, "boards": 3, "pct": 0.10},
        },
        # X: 弱势日另一只首板, 次日断板
        "X": {4: {"up": True, "boards": 1, "pct": 0.10}},
    }
    # D0 跟风首板, 保证阶段1龙头 A 首板日有带动性 (3 只涨停)
    specs["G1"] = {0: {"up": True, "boards": 1, "pct": 0.10}}
    specs["G2"] = {0: {"up": True, "boards": 1, "pct": 0.10}}
    for i in range(6):
        specs[f"DOWN{i}"] = {3: {"down": True, "pct": -0.10}}
    # D5 带动日: B 二板 + F1/F2 首板; with_strong_leader 时 C 一字首板并走到 4 板
    for i in range(1, 7):
        specs[f"F{i}"] = {5: {"up": True, "boards": 1, "pct": 0.10}}
    if with_strong_leader:
        specs["B"][7] = {"pct": 0.01}
        specs["C"] = {
            5: {"up": True, "boards": 1, "pct": 0.10, "limit_time": "09:40"},
            6: {"up": True, "boards": 2, "pct": 0.10, "limit_time": "09:40"},
            7: {"up": True, "boards": 3, "pct": 0.10, "limit_time": "09:40"},
            8: {"up": True, "boards": 4, "pct": 0.10, "limit_time": "09:40"},
            9: {"pct": 0.01},
        }
    else:
        specs["B"][7] = {"up": True, "boards": 4, "pct": 0.10}
        specs["B"][8] = {"pct": 0.01}
    return days, specs


def test_weak_day_not_stage_start_and_drive_leader_chosen():
    """弱势首板日 (涨停家数少) 不算阶段启动; 带动日走出更高连板者成为阶段龙头。"""
    days, specs = _drive_scenario_specs(with_strong_leader=True)
    iso = [d.isoformat() for d in days]
    res = _run(days, specs, drive_min_ups=3)
    stages = res["chains"][0]["stages"]
    assert len(stages) == 2
    assert stages[0]["leader"] == "A" and stages[0]["end"] == iso[4]
    # D5 带动日启动阶段2, 龙头为完整连板更高的 C (4板) 而非先达标的 B
    assert stages[1]["leader"] == "C"
    assert stages[1]["start"] == iso[5]
    assert stages[1]["peak_boards"] == 4
    assert stages[1]["peak_date"] == iso[8]
    # D3 龙头断板且跌停超阈值 → 冰点; D4 修复且仍属阶段1
    d3 = next(r for r in res["daily"] if r["date"] == iso[3])
    d4 = next(r for r in res["daily"] if r["date"] == iso[4])
    assert d3["sentiment"] == "冰点"
    assert d4["sentiment"] == "修复"
    assert d4["stage"] == 1
    # D4 无启动事件; D5 为阶段2启动 (补位龙启动)
    r4 = _row(res, iso[4])
    assert r4["stage"] == 1 and r4["event"].startswith("震荡第")
    r5 = _row(res, iso[5])
    assert r5["stage"] == 2 and r5["event"] in ("补位龙启动", "卡位龙启动")
    assert r5["symbol"] == "C" and r5["boards"] == "1板"
    # 旧龙头 D5/D6 连续跌停不提前判退潮 (有强势候选发育)
    assert all(e["verdict"] != "退潮" for e in res["events"])
    assert stages[1]["status"] == "进行中"


def test_drive_leader_waits_for_best_candidate_even_if_suboptimal_confirms_first():
    """次优候选先达到确认板数时, 仍等待完整连板更高的最优候选确认。"""
    days, specs = _drive_scenario_specs(with_strong_leader=True)
    iso = [d.isoformat() for d in days]
    res = _run(days, specs, drive_min_ups=3, relay_min_boards=3)
    stages = res["chains"][0]["stages"]
    assert len(stages) == 2
    # B 在 D6 已达 3 板, 但 C 完整连板 4 板更高 → 等 C 在 D7 三板后才确认
    assert stages[1]["leader"] == "C"
    assert stages[1]["start"] == iso[5]
    confirms = [e for e in res["events"] if e["event"] == "候选确认"]
    assert len(confirms) == 1
    assert confirms[0]["date"] == iso[7]
    assert confirms[0]["symbol"] == "C" and confirms[0]["boards"] == "3板"


def test_stage_start_shifts_from_weak_first_board_to_drive_day():
    """首板日涨停家数不足 (无带动性) 时, 阶段起点顺延到其本轮首个带动日。"""
    days, specs = _drive_scenario_specs(with_strong_leader=False)
    iso = [d.isoformat() for d in days]
    res = _run(days, specs, drive_min_ups=3)
    stages = res["chains"][0]["stages"]
    assert len(stages) == 2
    # B 首板在 D4 (仅 2 只涨停), D5 才达到带动性下限 (B+2 只跟风)
    assert stages[1]["leader"] == "B"
    assert stages[1]["start"] == iso[5]
    puts = _row(res, iso[5])
    assert puts["event"] in ("补位龙启动", "卡位龙启动") and puts["symbol"] == "B"
    r4 = _row(res, iso[4])
    assert r4["stage"] == 1
    assert next(r for r in res["daily"] if r["date"] == iso[4])["sentiment"] == "修复"


def test_drive_min_ups_blocks_leaders_without_follower_breadth():
    """涨停家数始终不足 drive_min_ups 的独涨标的不能开启阶段。"""
    days = _days(date(2026, 12, 1), 7)
    specs = {
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"up": True, "boards": 4, "pct": 0.10},
            4: {"pct": 0.01},
        },
    }
    res = _run(days, specs, drive_min_ups=3)
    assert res["chains"] == []
    # 提高涨停家数门槛到 2 (仍不足 3) 仍不启动; 降到 1 才按首板启动
    assert _run(days, specs, drive_min_ups=2)["chains"] == []
    ok = _run(days, specs, drive_min_ups=1)
    assert ok["chains"][0]["stages"][0]["leader"] == "A"


def test_yizi_first_board_card_takes_over_as_next_stage_leader():
    """低位首板一字涨停且封板早于现龙头 → 直接卡位晋级, 新阶段从一字首板日起算。"""
    days = _days(date(2026, 12, 1), 6)
    iso = [d.isoformat() for d in days]
    specs = {
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"up": True, "boards": 4, "pct": 0.10, "limit_time": "09:40"},
            4: {"zhaban": True, "pct": 0.02},
            5: {"up": True, "boards": 1, "pct": 0.10},
        },
        # 低位首板一字 (09:25) 早于现龙头 (09:40), 随后走 3 板
        "C": {
            3: {"up": True, "boards": 1, "pct": 0.10, "limit_time": "09:25"},
            4: {"up": True, "boards": 2, "pct": 0.10, "limit_time": "09:25"},
            5: {"up": True, "boards": 3, "pct": 0.10, "limit_time": "09:25"},
        },
    }
    res = _run(days, specs)
    stages = res["chains"][0]["stages"]
    assert len(stages) == 2
    st1, st2 = stages
    assert st1["leader"] == "A" and st1["end"] == iso[2]
    assert st1["peak_boards"] == 3 and st1["peak_date"] == iso[2]
    assert st1["status"] == "已切换"
    assert st2["leader"] == "C"
    assert st2["start"] == iso[3]
    assert st2["peak_boards"] == 3 and st2["peak_date"] == iso[5]
    assert st2["status"] == "进行中"
    r3 = _row(res, iso[3])
    assert r3["stage"] == 2 and r3["event"] == "卡位龙启动"
    assert r3["symbol"] == "C" and r3["boards"] == "1板"
    assert all(e["stage"] == 1 for e in res["events"] if e["date"] < iso[3])
    assert all(e["stage"] == 2 for e in res["events"] if e["date"] >= iso[3])


def test_zhaban_red_keeps_leader_sequence_without_break():
    """炸板收红仍按原规则视为龙头序列延续, 不判断板; 反包涨停也不被低板反超误判失领。"""
    days = _days(date(2026, 12, 1), 6)
    iso = [d.isoformat() for d in days]
    specs = {
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"up": True, "boards": 4, "pct": 0.10, "limit_time": "09:40"},
            4: {"zhaban": True, "pct": 0.02},
            5: {"up": True, "boards": 1, "pct": 0.10, "limit_time": "09:30"},
        },
        "C": {
            2: {"up": True, "boards": 1, "pct": 0.10},
            3: {"up": True, "boards": 2, "pct": 0.10},
            4: {"up": True, "boards": 3, "pct": 0.10},
            5: {"up": True, "boards": 4, "pct": 0.10},
        },
    }
    res = _run(days, specs)
    stages = res["chains"][0]["stages"]
    assert len(stages) == 1
    st = stages[0]
    assert st["leader"] == "A" and st["start"] == iso[0] and st["end"] == iso[5]
    assert st["peak_boards"] == 4 and st["peak_date"] == iso[3]
    assert st["end_kind"] == "window_end" and st["status"] == "进行中"
    assert all(e["event"] != "龙头断板" and e["event"] != "龙头失领" for e in res["events"])


def test_yizi_first_board_candidate_confirms_directly_after_break():
    """龙头断板后低位首板一字直接确认晋级, 不等待 relay_min_boards 板数。"""
    days = _days(date(2026, 12, 1), 6)
    iso = [d.isoformat() for d in days]
    specs = {
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10, "limit_time": "09:40"},
            3: {"pct": -0.04},
            4: {"pct": 0.01},
            5: {"pct": 0.01},
        },
        "C": {
            3: {"up": True, "boards": 1, "pct": 0.10, "limit_time": "09:25"},
            4: {"up": True, "boards": 2, "pct": 0.10, "limit_time": "09:25"},
            5: {"up": True, "boards": 3, "pct": 0.10, "limit_time": "09:25"},
        },
    }
    res = _run(days, specs, relay_min_boards=4)
    stages = res["chains"][0]["stages"]
    assert len(stages) == 2
    st1, st2 = stages
    assert st1["leader"] == "A" and st1["end"] == iso[2]
    assert st1["end_kind"] == "broken"
    assert st2["leader"] == "C" and st2["start"] == iso[3]
    assert st2["status"] == "进行中"
    r3 = _row(res, iso[3])
    assert r3["stage"] == 2 and r3["event"] == "补位龙启动"
    assert r3["symbol"] == "C" and r3["boards"] == "1板"
    assert any(s["event"] == "龙头断板" and s["symbol"] == "A" for s in r3["sub_events"])
