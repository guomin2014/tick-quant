"""个股涨停概念查询服务与接口测试。

覆盖: 日期范围内每个涨停概念日返回、概念去重保序、范围边界过滤、
无数据/缺失目录降级、查询参数校验。
"""
import json
from datetime import date
from types import SimpleNamespace

import polars as pl
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.screener import router
from app.services.stock_concepts import StockConceptService


def _write_ext(root, day: date, rows: list[tuple[str, str]]) -> None:
    pdir = root / "ext_data" / "ext_limit_up_concept" / "timeseries" / f"date={day.isoformat()}"
    pdir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "concept": [r[1] for r in rows],
        }
    ).write_parquet(pdir / "part.parquet")


def test_concepts_in_range_returns_each_concept_day_with_dedup(tmp_path):
    _write_ext(tmp_path, date(2026, 12, 1), [
        ("600000.SH", "银行"),
        ("600000.SH", "银行"),
        ("600000.SH", "金融科技"),
        ("000001.SZ", "算力"),
    ])
    _write_ext(tmp_path, date(2026, 12, 5), [
        ("000001.SZ", "算力"),
    ])
    _write_ext(tmp_path, date(2026, 12, 10), [
        ("600000.SH", "银行"),
    ])
    _write_ext(tmp_path, date(2026, 12, 20), [
        ("600000.SH", "未来概念"),
    ])
    svc = StockConceptService(tmp_path)

    result = svc.concepts_in_range(
        "600000.SH", start=date(2026, 12, 1), end=date(2026, 12, 15),
    )
    assert result == {
        "symbol": "600000.SH",
        "items": [
            {"date": "2026-12-01", "concepts": ["银行", "金融科技"]},
            {"date": "2026-12-10", "concepts": ["银行"]},
        ],
    }
    # 不传范围时取最近分区, 包含未来日期分区
    latest = svc.concepts_in_range("600000.SH")
    assert [item["date"] for item in latest["items"]] == ["2026-12-01", "2026-12-10", "2026-12-20"]
    # 大小写容错
    lower = svc.concepts_in_range(
        "000001.sz", start=date(2026, 12, 1), end=date(2026, 12, 31),
    )
    assert [item["date"] for item in lower["items"]] == ["2026-12-01", "2026-12-05"]


def test_concepts_in_range_empty_and_missing_data(tmp_path):
    svc = StockConceptService(tmp_path)
    assert svc.concepts_in_range("600000.SH") == {"symbol": "600000.SH", "items": []}
    assert svc.concepts_in_range("") == {"symbol": "", "items": []}

    _write_ext(tmp_path, date(2026, 12, 1), [("000001.SZ", "算力")])
    missing = svc.concepts_in_range(
        "600000.SH", start=date(2026, 12, 1), end=date(2026, 12, 10),
    )
    assert missing["items"] == []
    outside = svc.concepts_in_range(
        "000001.SZ", start=date(2026, 12, 2), end=date(2026, 12, 10),
    )
    assert outside["items"] == []


def test_stock_concepts_api_validation_and_response(tmp_path):
    _write_ext(tmp_path, date(2026, 12, 10), [("600000.SH", "银行")])
    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    with TestClient(app) as client:
        ok = client.get(
            "/api/screener/stock-concepts",
            params={"symbol": "600000.SH", "start": "2026-12-01", "end": "2026-12-15"},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json() == {
            "symbol": "600000.SH",
            "items": [{"date": "2026-12-10", "concepts": ["银行"]}],
        }
        assert client.get("/api/screener/stock-concepts").status_code == 422
        assert client.get(
            "/api/screener/stock-concepts", params={"symbol": "   "},
        ).status_code == 400
        assert client.get(
            "/api/screener/stock-concepts",
            params={"symbol": "600000.SH", "start": "2026-12-15", "end": "2026-12-01"},
        ).status_code == 400

    empty_app = FastAPI()
    empty_app.include_router(router)
    empty_app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path / "nope"))
    with TestClient(empty_app) as client:
        resp = client.get("/api/screener/stock-concepts", params={"symbol": "600000.SH"})
        assert resp.status_code == 200
        assert resp.json() == {"symbol": "600000.SH", "items": []}

def _write_cycle(root, fingerprint: str, record: dict) -> None:
    cdir = root / "concept_leader_cycle"
    cdir.mkdir(parents=True, exist_ok=True)
    payload = {"fingerprint": fingerprint, **record}
    (cdir / f"{fingerprint}.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8",
    )


def _cycle_record(
    tab_key: str,
    *,
    as_of: str,
    generated_at: str,
    stages: list[dict],
    params: dict | None = None,
) -> dict:
    return {
        "tab_key": tab_key,
        "theme": tab_key.split(":", 1)[-1],
        "as_of": as_of,
        "generated_at": generated_at,
        "window_start": "2026-11-13",
        "window_end": "2026-12-31",
        "params": params or {},
        "chains": [{"chain": 1, "status": "进行中", "stages": stages}],
    }


def test_concept_cycles_in_range_matches_stock_concept_and_picks_latest_cache(tmp_path):
    _write_ext(tmp_path, date(2026, 12, 9), [
        ("603370.SH", "机器人"),
        ("000001.SZ", "算力"),
    ])
    old_stage = {
        "chain": 1, "stage": 1, "leader": "002148.SZ", "start": "2026-11-13",
        "end": "2026-11-19", "peak_boards": 4,
        "members": [{"symbol": "002148.SZ", "name": "北纬科技"}],
    }
    new_stages = [
        {
            "chain": 1, "stage": 1, "leader": "002148.SZ", "start": "2026-11-13",
            "end": "2026-11-19", "peak_boards": 4,
            "members": [{"symbol": "002148.SZ", "name": "北纬科技"}],
        },
        {
            "chain": 1, "stage": 2, "name": "主升", "leader": "603370.SH",
            "start": "2026-12-09", "end": "2026-12-16", "peak_boards": 5,
            "members": [{"symbol": "603370.SH", "name": "华新精科"}],
        },
    ]
    _write_cycle(tmp_path, "old", _cycle_record(
        "concept:机器人", as_of="2026-12-31", generated_at="2026-12-31T12:00:00+00:00",
        stages=[old_stage],
    ))
    _write_cycle(tmp_path, "new", _cycle_record(
        "concept:机器人", as_of="2026-12-31", generated_at="2026-12-31T13:00:00+00:00",
        stages=new_stages,
    ))
    _write_cycle(tmp_path, "other", _cycle_record(
        "concept:量子科技", as_of="2026-12-31", generated_at="2026-12-31T14:00:00+00:00",
        stages=new_stages,
    ))

    svc = StockConceptService(tmp_path)
    result = svc.concept_cycles_in_range(
        "603370.SH", start=date(2026, 11, 13), end=date(2026, 12, 31),
    )
    assert result["symbol"] == "603370.SH"
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["concept"] == "机器人"
    assert item["theme"] == "机器人"
    assert item["window_start"] == "2026-11-13"
    assert item["window_end"] == "2026-12-31"
    assert item["generated_at"] == "2026-12-31T13:00:00+00:00"
    assert [stage["start"] for stage in item["stages"]] == ["2026-11-13", "2026-12-09"]
    assert [stage["leader_name"] for stage in item["stages"]] == ["北纬科技", "华新精科"]
    assert item["stages"][1]["name"] == "主升"


def test_concept_cycles_in_range_returns_empty_without_cycle_cache(tmp_path):
    _write_ext(tmp_path, date(2026, 12, 9), [("603370.SH", "机器人")])
    svc = StockConceptService(tmp_path)
    assert svc.concept_cycles_in_range("603370.SH") == {"symbol": "603370.SH", "items": []}
    assert svc.concept_cycles_in_range("") == {"symbol": "", "items": []}


def test_concept_cycles_in_range_applies_cache_mappings_with_date_windows(tmp_path):
    """天融信场景: 原始概念经周期缓存 params.mappings 按日期映射到「量子科技」。"""
    _write_ext(tmp_path, date(2026, 12, 16), [("002212.SZ", "AI安全")])
    _write_ext(tmp_path, date(2026, 12, 26), [("002212.SZ", "AI安全")])  # 映射窗口外
    _write_ext(tmp_path, date(2026, 12, 28), [("002212.SZ", "量子科技/网络安全")])
    _write_ext(tmp_path, date(2026, 12, 29), [("002212.SZ", "AI安全/AI应用")])
    _write_ext(tmp_path, date(2026, 12, 31), [("002212.SZ", "AI安全")])
    stage = {
        "chain": 1, "stage": 1, "leader": "002212.SZ", "start": "2026-12-16",
        "end": "2026-12-31", "peak_boards": 3,
        "members": [{"symbol": "002212.SZ", "name": "天融信"}],
    }
    _write_cycle(tmp_path, "quantum", _cycle_record(
        "concept:量子科技", as_of="2026-12-31", generated_at="2026-12-31T15:00:00+00:00",
        stages=[stage],
        params={"mappings": [
            {
                "from": "AI安全", "to": "量子科技",
                "start_date": "2026-12-01", "end_date": "2026-12-25",
            },
            {
                "from": "量子科技/网络安全", "to": "量子科技",
                "start_date": "2026-12-01", "end_date": "2026-12-28",
            },
            {
                "from": "AI安全/AI应用", "to": "量子科技",
                "start_date": "2026-12-29", "end_date": "2026-12-29",
            },
            {
                "from": "AI安全", "to": "量子科技",
                "start_date": "2026-12-30", "end_date": "2026-12-31",
            },
        ]},
    ))

    svc = StockConceptService(tmp_path)
    result = svc.concept_cycles_in_range(
        "002212.SZ", start=date(2026, 12, 1), end=date(2026, 12, 31),
    )
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["concept"] == "量子科技"
    assert item["theme"] == "量子科技"
    assert item["concept_days"] == ["2026-12-16", "2026-12-28", "2026-12-29", "2026-12-31"]
    assert item["matched_concepts"] == [
        "AI安全", "量子科技/网络安全", "AI安全/AI应用",
    ]
    assert item["fingerprint"] == "quantum"
    assert item["stages"][0]["leader_name"] == "天融信"


def test_concept_cycles_in_range_without_mapping_does_not_match_alias(tmp_path):
    _write_ext(tmp_path, date(2026, 12, 16), [("002212.SZ", "AI安全")])
    _write_cycle(tmp_path, "quantum", _cycle_record(
        "concept:量子科技", as_of="2026-12-31", generated_at="2026-12-31T15:00:00+00:00",
        stages=[{
            "chain": 1, "stage": 1, "leader": "002212.SZ", "start": "2026-12-16",
            "end": "2026-12-31", "peak_boards": 3,
        }],
    ))
    svc = StockConceptService(tmp_path)
    assert svc.concept_cycles_in_range("002212.SZ")["items"] == []


def test_concept_cycles_in_range_stock_mapping_overrides_raw_concept(tmp_path):
    """三未信安: 11-30 原始概念为机器人, 但标的映射到量子科技, 不应再命中机器人周期。"""
    _write_ext(tmp_path, date(2026, 11, 30), [("688489.SH", "机器人")])
    _write_ext(tmp_path, date(2026, 12, 3), [("688489.SH", "AI安全")])
    _write_ext(tmp_path, date(2026, 12, 4), [("688489.SH", "量子科技")])
    stage = {
        "chain": 1, "stage": 1, "leader": "603232.SH", "start": "2026-11-30",
        "end": "2026-12-31", "peak_boards": 4,
    }
    stock_rules = {"stock_mappings": [{
        "symbol": "688489", "to": "量子科技",
        "start_date": "2026-11-30", "end_date": "2026-11-30",
    }]}
    concept_rules = {"mappings": [{
        "from": "AI安全", "to": "量子科技",
        "start_date": "2026-12-01", "end_date": "2026-12-25",
    }]}
    _write_cycle(tmp_path, "robot", _cycle_record(
        "concept:机器人", as_of="2026-12-31", generated_at="2026-12-31T13:00:00+00:00",
        stages=[stage], params={**stock_rules, **concept_rules},
    ))
    _write_cycle(tmp_path, "quantum", _cycle_record(
        "concept:量子科技", as_of="2026-12-31", generated_at="2026-12-31T15:00:00+00:00",
        stages=[stage], params={**stock_rules, **concept_rules},
    ))

    svc = StockConceptService(tmp_path)
    result = svc.concept_cycles_in_range(
        "688489.SH", start=date(2026, 11, 1), end=date(2026, 12, 31),
    )
    assert [item["concept"] for item in result["items"]] == ["量子科技"]
    item = result["items"][0]
    assert item["concept_days"] == ["2026-11-30", "2026-12-03", "2026-12-04"]
    assert item["matched_concepts"] == ["AI安全", "量子科技"]


def test_concept_cycles_in_range_applies_stock_mappings(tmp_path):
    _write_ext(tmp_path, date(2026, 12, 8), [("002212.SZ", "网络安全")])
    _write_ext(tmp_path, date(2026, 12, 9), [("002212.SZ", "网络安全")])
    stage = {
        "chain": 1, "stage": 1, "leader": "002212.SZ", "start": "2026-12-08",
        "end": "2026-12-31", "peak_boards": 3,
    }
    _write_cycle(tmp_path, "quantum", _cycle_record(
        "concept:量子科技", as_of="2026-12-31", generated_at="2026-12-31T15:00:00+00:00",
        stages=[stage],
        params={"stock_mappings": [
            {
                "symbol": "002212", "to": "量子科技",
                "start_date": "2026-12-08", "end_date": "2026-12-08",
            },
            {
                "code": "002212", "to": "量子科技",
                "start_date": "2026-12-09", "end_date": "2026-12-09",
            },
        ]},
    ))

    svc = StockConceptService(tmp_path)
    result = svc.concept_cycles_in_range(
        "002212.SZ", start=date(2026, 12, 1), end=date(2026, 12, 31),
    )
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["concept"] == "量子科技"
    assert item["concept_days"] == ["2026-12-08", "2026-12-09"]
    assert item["theme"] == "量子科技"


def test_stock_concept_cycles_api_validation_and_response(tmp_path):
    _write_ext(tmp_path, date(2026, 12, 9), [("603370.SH", "机器人")])
    _write_cycle(tmp_path, "robot", _cycle_record(
        "concept:机器人", as_of="2026-12-31", generated_at="2026-12-31T13:00:00+00:00",
        stages=[{
            "chain": 1, "stage": 1, "leader": "603370.SH",
            "start": "2026-11-13", "end": "2026-11-19", "peak_boards": 4,
            "members": [{"symbol": "603370.SH", "name": "华新精科"}],
        }],
    ))
    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    with TestClient(app) as client:
        ok = client.get(
            "/api/screener/stock-concept-cycles",
            params={"symbol": "603370.SH", "start": "2026-11-13", "end": "2026-12-31"},
        )
        assert ok.status_code == 200, ok.text
        payload = ok.json()
        assert payload["symbol"] == "603370.SH"
        assert len(payload["items"]) == 1
        item = payload["items"][0]
        assert item["concept"] == "机器人"
        assert item["fingerprint"] == "robot"
        assert item["stages"][0] == {
            "chain": 1,
            "stage": 1,
            "name": "",
            "leader": "603370.SH",
            "leader_name": "华新精科",
            "start": "2026-11-13",
            "end": "2026-11-19",
            "peak_boards": 4,
            "peak_date": None,
            "status": None,
            "end_kind": None,
        }
        assert client.get("/api/screener/stock-concept-cycles").status_code == 422
        assert client.get(
            "/api/screener/stock-concept-cycles", params={"symbol": "   "},
        ).status_code == 400
        assert client.get(
            "/api/screener/stock-concept-cycles",
            params={"symbol": "603370.SH", "start": "2026-12-31", "end": "2026-11-13"},
        ).status_code == 400
