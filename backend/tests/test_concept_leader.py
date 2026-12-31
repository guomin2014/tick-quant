"""概念龙头统计服务与接口测试。

覆盖: 概念按交易日出现次数排名、映射规则按日期生效、总龙头连续涨停判定、
单元格涨停类型/真实概念展示、5/10/20 日涨幅与当日涨跌幅、非法参数与缺数据降级。
"""
from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.screener import router
from app.services.concept_leader import (
    ConceptLeaderService,
    format_limit_type,
    parse_concept_mappings,
    parse_excluded_concepts,
)


def _dates(start: date, n: int) -> list[date]:
    return [start + timedelta(days=i) for i in range(n)]


def _write_enriched(root, day: date, rows: list[dict]) -> None:
    pdir = root / "kline_daily_enriched" / f"date={day.isoformat()}"
    pdir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": [r["symbol"] for r in rows],
            "close": [r.get("close", 10.0) for r in rows],
            "consecutive_limit_ups": [r.get("boards", 0) for r in rows],
            "consecutive_limit_downs": [r.get("down_boards", 0) for r in rows],
        }
    ).write_parquet(pdir / "part.parquet")


def _write_ext(root, day: date, rows: list[tuple[str, str, str]]) -> None:
    pdir = root / "ext_data" / "ext_limit_up_concept" / "timeseries" / f"date={day.isoformat()}"
    pdir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "concept": [r[1] for r in rows],
            "reason": [r[2] for r in rows],
            "stock_name": [f"名称{r[0][:6]}" for r in rows],
        }
    ).write_parquet(pdir / "part.parquet")


def _write_instruments(root, names: dict[str, str]) -> None:
    idir = root / "instruments"
    idir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": list(names), "name": list(names.values())}).write_parquet(
        idir / "instruments.parquet"
    )


def _service(tmp_path) -> ConceptLeaderService:
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    return ConceptLeaderService(repo)


def test_format_limit_type():
    assert format_limit_type("T字涨停||放量涨停") == "T字|放量"
    assert format_limit_type("一字涨停||缩量涨停||逆势涨停") == "一字|缩量|逆势"
    assert format_limit_type("放量涨停") == "放量"
    assert format_limit_type("") == ""
    assert format_limit_type(None) == ""


def test_parse_concept_mappings_validation():
    rules = parse_concept_mappings(
        '[{"from":"A","to":"B","start_date":"2026-12-01","end_date":"2026-12-03"},'
        '{"from":"C","to":"D"}]'
    )
    assert len(rules) == 2
    assert rules[0].from_name == "A" and rules[0].start_date == date(2026, 12, 1)
    assert rules[1].end_date is None

    for bad in (
        "not-json",
        '{"from":"A","to":"B"}',
        '[{"from":"","to":"B"}]',
        '[{"from":"A","to":"B","start_date":"bad"}]',
        '[{"from":"A","to":"B","start_date":"2026-12-05","end_date":"2026-12-01"}]',
    ):
        with pytest.raises(ValueError):
            parse_concept_mappings(bad)


def test_parse_excluded_concepts_validation():
    assert parse_excluded_concepts(None) == set()
    assert parse_excluded_concepts("[]") == set()
    assert parse_excluded_concepts('[" 其他概念 ","", "算力"]') == {"其他概念", "算力"}
    for bad in ("not-json", '{"a":1}', '[1]', "[" + ",".join('"x"' for _ in range(201)) + "]"):
        with pytest.raises(ValueError):
            parse_excluded_concepts(bad)


def test_concept_tabs_ranking_recent3_and_mapping(tmp_path):
    days = _dates(date(2026, 12, 1), 5)
    # 所有股票每天都有收盘价; 只有 ext 里的股票当日涨停
    symbols = [f"00000{i}.SZ" for i in range(1, 6)]
    for day in days:
        _write_enriched(tmp_path, day, [{"symbol": s, "close": 10.0} for s in symbols])
    _write_instruments(tmp_path, {s: f"股{s[1:4]}" for s in symbols})
    # 概念出现日: A=D1..D5, B=D1..D2, C=D2..D5, D=D3..D5(最近连续3天但排名靠后)
    _write_ext(tmp_path, days[0], [
        ("000001.SZ", "A", "放量涨停"),
        ("000002.SZ", "B", "放量涨停"),
    ])
    _write_ext(tmp_path, days[1], [
        ("000001.SZ", "A", "放量涨停"),
        ("000002.SZ", "B", "放量涨停"),
        ("000003.SZ", "C", "放量涨停"),
    ])
    _write_ext(tmp_path, days[2], [
        ("000001.SZ", "A", "放量涨停"),
        ("000003.SZ", "C", "一字涨停||缩量涨停"),
        ("000004.SZ", "D", "放量涨停"),
    ])
    _write_ext(tmp_path, days[3], [
        ("000001.SZ", "A", "放量涨停"),
        ("000003.SZ", "C", "放量涨停"),
        ("000004.SZ", "D", "放量涨停"),
    ])
    _write_ext(tmp_path, days[4], [
        ("000001.SZ", "A", "放量涨停"),
        ("000003.SZ", "C", "放量涨停"),
        ("000004.SZ", "D", "放量涨停"),
    ])

    svc = _service(tmp_path)
    res = svc.build(days[-1], window_days=5, leader_days=3, top_n=2)
    assert res["day_count"] == 5
    assert res["trading_days"] == [d.isoformat() for d in days]
    tabs = res["tabs"]
    assert tabs[0]["key"] == "leader"
    assert [(t["label"], t["appear_days"], t["recent3"]) for t in tabs[1:]] == [
        ("A", 5, True),
        ("C", 4, True),
        ("D", 3, True),  # 最近连续3天出现, 不在 Top2, 追加为特殊分组
    ]
    assert tabs[3]["key"] == "concept:D"
    # 实际连续出现天数: A 连续 5 天, C 连续 4 天, D 连续 3 天 (标识展示实际连数而非阈值)
    assert tabs[1]["recent_streak"] == 5
    assert tabs[2]["recent_streak"] == 4
    assert tabs[3]["recent_streak"] == 3
    assert "concept:B" not in [t["key"] for t in tabs]
    # C 组包含在 C 概念涨停过的 000003.SZ
    assert tabs[2]["symbols"] == ["000003.SZ"]
    # 总龙头按窗口内最大连续涨停天数降序
    assert tabs[0]["symbols"] == ["000001.SZ", "000003.SZ", "000004.SZ"]

    # 映射: 仅 D1..D2 把 A 映射为 B → A 只剩 D3..D5 共 3 天, B 仍为 D1..D2 共 2 天,
    # 但 B 组同时吸纳 A 在 D1..D2 的股票 000001.SZ
    rules = parse_concept_mappings(
        f'[{{"from":"A","to":"B","start_date":"{days[0].isoformat()}","end_date":"{days[1].isoformat()}"}}]'
    )
    res2 = svc.build(days[-1], window_days=5, leader_days=3, top_n=4, mappings=rules)
    tabs2 = {t["label"]: t for t in res2["tabs"]}
    assert tabs2["A"]["appear_days"] == 3
    assert tabs2["A"]["symbols"] == ["000001.SZ"]
    assert tabs2["B"]["appear_days"] == 2
    assert set(tabs2["B"]["symbols"]) == {"000001.SZ", "000002.SZ"}
    # 映射按交易日生效: 000003.SZ 未被映射, C 组统计不变
    assert tabs2["C"]["appear_days"] == 4
    # 单日映射: 仅 D3 把 A 映射为 E → E 出现 1 天, A 剩 4 天
    single = parse_concept_mappings(
        f'[{{"from":"A","to":"E","start_date":"{days[2].isoformat()}","end_date":"{days[2].isoformat()}"}}]'
    )
    res3 = svc.build(days[-1], window_days=5, leader_days=3, top_n=10, mappings=single)
    tabs3 = {t["label"]: t for t in res3["tabs"]}
    assert tabs3["E"]["appear_days"] == 1
    assert tabs3["A"]["appear_days"] == 4

    # 特殊分组连续天数可配置: 最近连续 4 日窗口下 D 只出现 3 日, 不再作为特殊分组追加
    res_r4 = svc.build(days[-1], window_days=5, leader_days=3, top_n=2, recent_days=4)
    tabs_r4 = {t["label"]: t for t in res_r4["tabs"]}
    assert set(tabs_r4) == {"总龙头", "A", "C"}
    assert tabs_r4["A"]["recent3"] is True and tabs_r4["C"]["recent3"] is True
    assert tabs_r4["A"]["recent_streak"] == 5 and tabs_r4["C"]["recent_streak"] == 4
    # 最近连续 5 日窗口下只有 A 持续出现
    res_r5 = svc.build(days[-1], window_days=5, leader_days=3, top_n=10, recent_days=5)
    tabs_r5 = {t["label"]: t for t in res_r5["tabs"]}
    assert tabs_r5["A"]["recent3"] is True
    assert tabs_r5["A"]["recent_streak"] == 5
    assert tabs_r5["C"]["recent3"] is False and tabs_r5["D"]["recent3"] is False
    assert tabs_r5["C"]["recent_streak"] == 4 and tabs_r5["D"]["recent_streak"] == 3

    # 过滤概念: 被过滤分组不参与排名与 tab, TopN 由后续分组补齐
    res4 = svc.build(days[-1], window_days=5, leader_days=3, top_n=2, excluded_concepts={"A"})
    assert [t["label"] for t in res4["tabs"]] == ["总龙头", "C", "D"]
    # 映射到被过滤分组名时同样被过滤 (A→E 全窗口, 过滤 E → A/E 均不出现)
    all_rules = parse_concept_mappings('[{"from":"A","to":"E"}]')
    res5 = svc.build(
        days[-1], window_days=5, leader_days=3, top_n=10,
        mappings=all_rules, excluded_concepts={"E"},
    )
    labels5 = [t["label"] for t in res5["tabs"]]
    assert "E" not in labels5 and "A" not in labels5
    assert "C" in labels5


def test_concept_tab_start_date_and_window_scoped_stats(tmp_path):
    days = _dates(date(2026, 12, 1), 5)  # D0..D4
    syms = ["000001.SZ", "000002.SZ"]
    for day in days:
        _write_enriched(tmp_path, day, [{"symbol": s, "close": 10.0} for s in syms])
    _write_instruments(tmp_path, {"000001.SZ": "甲", "000002.SZ": "乙"})
    # 概念 X 在 D2 首次出现
    _write_ext(tmp_path, days[0], [("000001.SZ", "Y", "放量涨停"), ("000002.SZ", "Y", "放量涨停")])
    _write_ext(tmp_path, days[1], [("000001.SZ", "Y", "放量涨停"), ("000002.SZ", "Y", "放量涨停")])
    _write_ext(tmp_path, days[2], [("000002.SZ", "X", "放量涨停")])
    _write_ext(tmp_path, days[3], [("000001.SZ", "X", "放量涨停"), ("000002.SZ", "X", "放量涨停")])
    _write_ext(tmp_path, days[4], [("000001.SZ", "X", "放量涨停"), ("000002.SZ", "X", "放量涨停")])

    svc = _service(tmp_path)
    res = svc.build(days[-1], window_days=5, leader_days=2, top_n=10)
    tabs = {t["key"]: t for t in res["tabs"]}
    x = tabs["concept:X"]
    assert x["start_date"] == days[2].isoformat()
    assert x["end_date"] == days[4].isoformat()
    assert x["appear_days"] == 3
    # 排序按分组统计区间 (D2..D4) 内的涨停次数/连板: 000002 三次三连板 > 000001 两次
    assert x["symbols"] == ["000002.SZ", "000001.SZ"]
    # 总龙头 tab 使用完整统计窗口起点
    assert tabs["leader"]["start_date"] == days[0].isoformat()
    assert tabs["leader"]["end_date"] == days[-1].isoformat()
    # 全局 stocks 仍保存完整窗口统计 (000001 在 D0..D1 + D3..D4 共 4 次涨停)
    assert res["stocks"]["000001.SZ"]["limit_count"] == 4


def test_leader_cells_real_concepts_and_returns(tmp_path):
    days = _dates(date(2026, 12, 1), 6)  # D0..D5, 窗口 5 天 = D1..D5
    closes = {
        "000001.SZ": [10.0, 11.0, 12.1, 13.31, 13.0, 13.5],
        "000002.SZ": [10.0, 11.0, 12.1, 11.0, 10.5, 10.0],
    }
    boards = {
        "000001.SZ": [0, 1, 2, 3, 0, 0],  # D1..D3 连续3板 → 总龙头
        "000002.SZ": [0, 1, 2, 0, 0, 0],  # 仅连续2板 → 不进总龙头
    }
    down_boards = {
        "000001.SZ": [0, 0, 0, 0, 0, 0],
        "000002.SZ": [0, 0, 0, 0, 1, 0],  # D4 跌停
    }
    for idx, day in enumerate(days):
        _write_enriched(tmp_path, day, [
            {
                "symbol": s,
                "close": closes[s][idx],
                "boards": boards[s][idx],
                "down_boards": down_boards[s][idx],
            }
            for s in closes
        ])
    _write_instruments(tmp_path, {"000001.SZ": "龙头甲", "000002.SZ": "跟风乙"})
    # 000001.SZ 在 D1/D2 有同花顺涨停概念; D3 只有 enriched 涨停 (缺 ext 数据)
    _write_ext(tmp_path, days[1], [("000001.SZ", "真实概念X", "一字涨停||缩量涨停")])
    # 000002.SZ 在 D2 属于概念 G
    _write_ext(tmp_path, days[2], [
        ("000001.SZ", "真实概念Y", "T字涨停||放量涨停"),
        ("000002.SZ", "G", "放量涨停"),
    ])

    rules = parse_concept_mappings('[{"from":"真实概念X","to":"映射后Z"}]')
    svc = _service(tmp_path)
    res = svc.build(days[-1], window_days=5, leader_days=3, top_n=10, mappings=rules)
    assert res["as_of"] == days[-1].isoformat()
    assert res["window_start"] == days[1].isoformat()
    assert res["trading_days"] == [d.isoformat() for d in days[1:]]

    leader = res["tabs"][0]
    assert leader["symbols"] == ["000001.SZ"]
    stock = res["stocks"]["000001.SZ"]
    assert stock["name"] == "龙头甲"
    assert stock["code"] == "000001"
    assert stock["limit_count"] == 3
    assert stock["max_streak"] == 3
    # 5日涨幅: D5 相对 D0 = 13.5/10 - 1; 10日/20日数据不足为 None
    assert stock["ret_5d"] == pytest.approx(0.35)
    assert stock["ret_10d"] is None and stock["ret_20d"] is None
    cells = stock["cells"]
    assert len(cells) == 5
    # D1/D2 涨停类型来自 reason, 概念是未映射的真实概念;
    # groups 为映射后的分组名 (真实概念X→映射后Z), pct 为当日涨幅
    assert cells[0] == {
        "type": "一字|缩量", "concepts": ["真实概念X"],
        "groups": ["映射后Z"], "pct": pytest.approx(0.1),
    }
    assert cells[1] == {
        "type": "T字|放量", "concepts": ["真实概念Y"],
        "groups": ["真实概念Y"], "pct": pytest.approx(12.1 / 11 - 1),
    }
    # D3 缺 ext 数据: 仍判涨停, 类型兜底「涨停」, 无概念/分组
    assert cells[2] == {
        "type": "涨停", "concepts": [], "groups": [], "pct": pytest.approx(0.1),
    }
    # D4 非涨停日: 当日涨跌幅 13.0/13.31 - 1
    assert cells[3] == pytest.approx(13.0 / 13.31 - 1, abs=1e-6)
    assert cells[4] == pytest.approx(13.5 / 13.0 - 1, abs=1e-6)

    # 映射只影响概念分组统计: 真实概念X 映射后归入 映射后Z 分组, 真实概念Y 仍独立
    tabs = {t["label"]: t for t in res["tabs"]}
    assert "映射后Z" in tabs and "真实概念X" not in tabs
    assert tabs["映射后Z"]["symbols"] == ["000001.SZ"]
    # 000002.SZ 在概念 G 中, 不满足连续3天涨停
    assert tabs["G"]["symbols"] == ["000002.SZ"]
    g_stock = res["stocks"]["000002.SZ"]
    assert g_stock["limit_count"] == 2 and g_stock["max_streak"] == 2
    assert g_stock["cells"][0] == {"type": "涨停", "concepts": [], "groups": [], "pct": pytest.approx(0.1)}  # enriched 有连板但无 ext 当日
    # 跌停日: 单元格标「跌停」, 不计入涨停统计
    assert g_stock["cells"][3] == {"type": "跌停", "concepts": []}


def test_missing_ext_degrades_to_leader_only(tmp_path):
    days = _dates(date(2026, 12, 1), 3)
    for idx, day in enumerate(days):
        _write_enriched(tmp_path, day, [{"symbol": "000001.SZ", "close": 10.0 + idx, "boards": idx + 1}])
    svc = _service(tmp_path)
    res = svc.build(days[-1], window_days=3, leader_days=3, top_n=5)
    assert [t["key"] for t in res["tabs"]] == ["leader"]
    assert res["tabs"][0]["symbols"] == ["000001.SZ"]
    # 窗口首日无前一交易日, pct 为 None
    assert res["stocks"]["000001.SZ"]["cells"][0] == {"type": "涨停", "concepts": [], "groups": [], "pct": None}


def test_api_validation_and_response(tmp_path):
    days = _dates(date(2026, 12, 1), 3)
    for idx, day in enumerate(days):
        _write_enriched(tmp_path, day, [{"symbol": "000001.SZ", "close": 10.0 + idx, "boards": idx + 1}])
    _write_ext(tmp_path, days[-1], [("000001.SZ", "算力", "放量涨停")])
    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    with TestClient(app) as client:
        bad = client.get("/api/screener/concept-leader", params={"mappings": "[{"})
        assert bad.status_code == 400
        bad_ex = client.get("/api/screener/concept-leader", params={"exclude_concepts": "[1]"})
        assert bad_ex.status_code == 400
        ok = client.get(
            "/api/screener/concept-leader",
            params={"window_days": 3, "leader_days": 3, "top_n": 5},
        )
        assert ok.status_code == 200, ok.text
        payload = ok.json()
        assert payload["as_of"] == days[-1].isoformat()
        assert [t["label"] for t in payload["tabs"]] == ["总龙头", "算力"]
        excluded = client.get(
            "/api/screener/concept-leader",
            params={"window_days": 3, "leader_days": 3, "top_n": 5, "exclude_concepts": '["算力"]'},
        )
        assert [t["label"] for t in excluded.json()["tabs"]] == ["总龙头"]
        recent = client.get(
            "/api/screener/concept-leader",
            params={"window_days": 3, "leader_days": 3, "top_n": 5, "recent_days": 4},
        )
        assert recent.status_code == 200
        # 窗口仅 3 日 < recent_days=4, 不产生特殊分组标记
        assert all(t["recent3"] is False for t in recent.json()["tabs"])

    empty_app = FastAPI()
    empty_app.include_router(router)
    empty_app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path / "nope"))
    with TestClient(empty_app) as client:
        resp = client.get("/api/screener/concept-leader")
        assert resp.status_code == 400
