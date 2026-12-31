"""题材接力周期状态机测试。

覆盖: 阶段起点取龙头首板日、阶段编号全局单调递增、一日期一条记录、
断板日启动新阶段 (卡位/补位龙启动, 个股列只显示龙头)、候选须越过 3 板才确认、
震荡超时无新首板/旧龙头连续跌停退潮, 以及成分股口径不因概念标签切换截断连板。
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
        relay_min_boards=3,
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
    days = _days(date(2026, 12, 1), 10)
    iso = [d.isoformat() for d in days]
    specs = {
        # A: D0..D2 三连板 → D3 断板
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"pct": 0.01},
        },
        # B: 断板日首板 → D5 三板确认接力
        "B": {
            3: {"up": True, "boards": 1, "pct": 0.10},
            4: {"up": True, "boards": 2, "pct": 0.10},
            5: {"up": True, "boards": 3, "pct": 0.10},
            6: {"pct": 0.01},
        },
        # C: 断板日首板 → D9 三板确认 (窗口结束仍在观察期)
        "C": {
            6: {"up": True, "boards": 1, "pct": 0.10},
            7: {"up": True, "boards": 2, "pct": 0.10},
            8: {"up": True, "boards": 3, "pct": 0.10},
        },
    }
    res = _run(days, specs)
    # 一日期一条记录
    dates = [e["date"] for e in res["events"]]
    assert len(dates) == len(set(dates))
    # 阶段只能增长
    stages = [e["stage"] for e in res["events"]]
    assert all(a <= b for a, b in pairwise(stages))
    assert stages == [1, 1, 1, 2, 2, 2, 3, 3, 3, 3]

    stages_meta = res["chains"][0]["stages"]
    assert [(s["stage"], s["leader"], s["start"], s["end"]) for s in stages_meta] == [
        (1, "A", iso[0], iso[2]),
        (2, "B", iso[3], iso[5]),
        (3, "C", iso[6], iso[9]),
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

    # 连板 3 板即确认接力
    r5 = _row(res, iso[5])
    assert r5["event"] == "候选确认" and r5["symbol"] == "B" and r5["stage"] == 2

    # 阶段3起点 = 阶段2龙头断板日
    r6 = _row(res, iso[6])
    assert r6["event"] == "补位龙启动"
    assert r6["symbol"] == "C" and r6["stage"] == 3
    r8 = _row(res, iso[8])
    assert r8["event"] == "候选确认" and r8["symbol"] == "C" and r8["stage"] == 3

    # 窗口结束仍处于观察期 → 保持进行中, 不误判退潮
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
    """震荡期新首板候选连板达 3 板但未超上一阶段峰值且非一字 → 只算补涨。"""
    days = _days(date(2026, 12, 1), 14)
    iso = [d.isoformat() for d in days]
    specs = {
        "A": {
            0: {"up": True, "boards": 1, "pct": 0.10},
            1: {"up": True, "boards": 2, "pct": 0.10},
            2: {"up": True, "boards": 3, "pct": 0.10},
            3: {"pct": 0.01},
        },
        # B 断板日首板 → D5 三板确认 (阶段2, 峰值3板)
        "B": {
            3: {"up": True, "boards": 1, "pct": 0.10},
            4: {"up": True, "boards": 2, "pct": 0.10},
            5: {"up": True, "boards": 3, "pct": 0.10},
            6: {"pct": 0.01},
        },
        # C 断板后震荡期 D7 新首板 (非一字) → D9 三板, 未超峰值不确认
        "C": {
            7: {"up": True, "boards": 1, "pct": 0.10},
            8: {"up": True, "boards": 2, "pct": 0.10},
            9: {"up": True, "boards": 3, "pct": 0.10},
        },
    }
    res = _run(days, specs)
    stages = res["chains"][0]["stages"]
    assert stages[1]["leader"] == "B"
    assert stages[1]["start"] == iso[3]
    # C 三板日不产生候选确认
    assert all(
        not (e["date"] == iso[9] and e["event"] == "候选确认")
        for e in res["events"]
    )
    # C 之后无新首板 → 震荡超时退潮
    r = _row(res, iso[11])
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
    base = params_fingerprint(*args, {"climax_ups": 7, "extreme_ups": 15})
    changed_climax = params_fingerprint(*args, {"climax_ups": 8, "extreme_ups": 15})
    changed_extreme = params_fingerprint(*args, {"climax_ups": 7, "extreme_ups": 20})
    assert base != changed_climax
    assert base != changed_extreme
