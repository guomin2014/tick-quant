"""概念龙头配置持久化 (data/user_data/concept_leader_config.json) 服务与接口测试。"""
from __future__ import annotations

import json
import zipfile
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.screener import router
from app.services import concept_leader_config, config_backup


def _default_config() -> dict:
    return {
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


def test_load_missing_returns_default_and_not_exists(tmp_path):
    config, exists = concept_leader_config.load(tmp_path)
    assert exists is False
    assert config == _default_config()


def test_save_persists_normalized_config_under_user_data(tmp_path):
    saved = concept_leader_config.save(tmp_path, {
        "topN": 12,
        "windowDays": 20,
        "recentDays": 4,
        "leaderDays": 6,
        "mappings": [
            {"from": " 算力 ", "to": " 科技 ", "start_date": "2026-12-01", "end_date": ""},
        ],
        "stockMappings": [
            {"symbol": "000001.SZ", "name": " 龙头A ", "to": "机器人", "end_date": "2026-12-31"},
        ],
        "excludedConcepts": [" 其他 ", "算力", "算力", ""],
        "minLimitCount": 2,
        "recentLimitDays": 5,
    })
    assert saved == {
        "topN": 12,
        "windowDays": 20,
        "recentDays": 4,
        "leaderDays": 6,
        "mappings": [{"from": "算力", "to": "科技", "start_date": "2026-12-01"}],
        "stockMappings": [
            {"symbol": "000001.SZ", "to": "机器人", "name": "龙头A", "end_date": "2026-12-31"},
        ],
        "excludedConcepts": ["其他", "算力"],
        "minLimitCount": 2,
        "recentLimitDays": 5,
    }
    path = tmp_path / "user_data" / "concept_leader_config.json"
    assert path.is_file()
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc == {"version": 1, "config": saved}

    loaded, exists = concept_leader_config.load(tmp_path)
    assert exists is True
    assert loaded == saved


@pytest.mark.parametrize("payload", [
    "not-a-dict",
    {"topN": 0},
    {"windowDays": 251},
    {"leaderDays": True},
    {"mappings": [{"from": "", "to": "x"}]},
    {"mappings": [{"from": "a", "to": "b", "start_date": "bad"}]},
    {"stockMappings": [{
        "symbol": "000001.SZ", "to": "x",
        "start_date": "2026-12-05", "end_date": "2026-12-01",
    }]},
    {"excludedConcepts": [1]},
])
def test_normalize_rejects_invalid_config(tmp_path, payload):
    with pytest.raises(ValueError):
        concept_leader_config.save(tmp_path, payload)


def test_corrupt_file_falls_back_to_defaults(tmp_path):
    path = tmp_path / "user_data" / "concept_leader_config.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"version": 99, "config": {}}', encoding="utf-8")
    config, exists = concept_leader_config.load(tmp_path)
    assert exists is True
    assert config == _default_config()


def test_api_get_put_roundtrip_and_validation(tmp_path):
    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    with TestClient(app) as client:
        got = client.get("/api/screener/concept-leader/config")
        assert got.status_code == 200
        assert got.json() == {"exists": False, "config": _default_config()}

        body = {
            "topN": 15,
            "windowDays": 25,
            "recentDays": 5,
            "leaderDays": 4,
            "mappings": [{"from": "A", "to": "B"}],
            "stockMappings": [{"symbol": "000001.SZ", "to": "B"}],
            "excludedConcepts": ["C"],
            "minLimitCount": 1,
            "recentLimitDays": 3,
        }
        put = client.put("/api/screener/concept-leader/config", json=body)
        assert put.status_code == 200, put.text
        assert put.json() == {"exists": True, "config": body}

        got2 = client.get("/api/screener/concept-leader/config")
        assert got2.status_code == 200
        assert got2.json() == {"exists": True, "config": body}

        bad = client.put("/api/screener/concept-leader/config", json={**body, "topN": 0})
        assert bad.status_code == 400
        assert "显示普通分组数量" in bad.json()["detail"]


def test_config_included_in_backup_roundtrip(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    config = {**_default_config(), "topN": 12, "excludedConcepts": ["其他"]}
    concept_leader_config.save(tmp_path, config)

    data, _ = config_backup.build_backup(categories=["concept_leader"])
    with zipfile.ZipFile(BytesIO(data)) as zf:
        names = set(zf.namelist())
        assert "user_data/concept_leader_config.json" in names
        document = json.loads(zf.read("user_data/concept_leader_config.json"))
    assert document == {"version": 1, "config": config}
    summary = config_backup.inspect_archive(data)
    assert summary["categories"] == [{
        "key": "concept_leader", "label": "概念龙头配置", "count": 1, "conflicts": 1,
    }]

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    monkeypatch.setattr(settings, "data_dir", fresh)
    result = config_backup.apply_archive(data, categories=["concept_leader"])
    imported = {c["key"]: c["imported"] for c in result["categories"]}
    assert imported["concept_leader"] == 1
    loaded, exists = concept_leader_config.load(fresh)
    assert exists is True and loaded == config


def _default_cycle_config() -> dict:
    return {"modes": {}, "manualStages": {}, "configs": {}, "hideMisc": False}


def test_load_cycle_missing_returns_default_and_not_exists(tmp_path):
    config, exists = concept_leader_config.load_cycle(tmp_path)
    assert exists is False
    assert config == _default_cycle_config()


def test_save_cycle_persists_under_user_data_not_cache_dir(tmp_path):
    saved = concept_leader_config.save_cycle(tmp_path, {
        "modes": {"concept:测试": "custom", "leader": "default", "off_tab": "off"},
        "manualStages": {
            "concept:测试": [
                {
                    "name": " 第二段 ", "start": "2026-12-05",
                    "end": "2026-12-08", "leader": " 000001.SZ ",
                },
                {"name": "第一段", "start": "2026-12-01", "end": "2026-12-04", "leader": ""},
            ],
        },
        "configs": {
            "concept:测试": {
                "climaxUps": 8, "extremeUps": 18, "icePointDowns": 6,
                "oscClimaxUps": 9, "relayMinBoards": 5,
            },
            "leader": {"climaxUps": 7},
        },
        "hideMisc": True,
    })
    assert saved == {
        "modes": {"concept:测试": "custom", "leader": "default"},
        "manualStages": {
            "concept:测试": [
                {
                    "name": "第一段", "start": "2026-12-01",
                    "end": "2026-12-04", "leader": "",
                },
                {
                    "name": "第二段", "start": "2026-12-05",
                    "end": "2026-12-08", "leader": "000001.SZ",
                },
            ],
        },
        "configs": {
            "concept:测试": {
                "climaxUps": 8, "extremeUps": 18, "icePointDowns": 6,
                "oscClimaxUps": 9, "relayMinBoards": 5,
            },
            "leader": {
                "climaxUps": 7, "extremeUps": 15, "icePointDowns": 5,
                "oscClimaxUps": 7, "relayMinBoards": 4,
            },
        },
        "hideMisc": True,
    }
    path = tmp_path / "user_data" / "concept_leader_cycle_config.json"
    assert path.is_file()
    assert not (tmp_path / "concept_leader_cycle").exists()
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc == {"version": 1, "config": saved}

    loaded, exists = concept_leader_config.load_cycle(tmp_path)
    assert exists is True
    assert loaded == saved


@pytest.mark.parametrize("payload", [
    "not-a-dict",
    {"modes": {"x": "bad"}},
    {"modes": {"x": "custom"}},
    {"manualStages": {"x": [{"start": "", "end": "2026-12-01"}]}},
    {"manualStages": {"x": [{"start": "bad", "end": "2026-12-01"}]}},
    {"manualStages": {"x": [{"start": "2026-12-03", "end": "2026-12-01"}]}},
    {"manualStages": {"x": [
        {"start": "2026-12-01", "end": "2026-12-03"},
        {"start": "2026-12-03", "end": "2026-12-05"},
    ]}},
    {"configs": {"x": {"climaxUps": 0}}},
    {"configs": {"x": {"climaxUps": 10, "extremeUps": 10}}},
    {"hideMisc": "true"},
])
def test_normalize_cycle_rejects_invalid_config(tmp_path, payload):
    with pytest.raises(ValueError):
        concept_leader_config.save_cycle(tmp_path, payload)


def test_corrupt_cycle_file_falls_back_to_defaults(tmp_path):
    path = tmp_path / "user_data" / "concept_leader_cycle_config.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"version": 2, "config": {}}', encoding="utf-8")
    config, exists = concept_leader_config.load_cycle(tmp_path)
    assert exists is True
    assert config == _default_cycle_config()


def test_cycle_config_api_get_put_roundtrip_and_validation(tmp_path):
    app = FastAPI()
    app.include_router(router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    with TestClient(app) as client:
        got = client.get("/api/screener/concept-leader/cycle-config")
        assert got.status_code == 200
        assert got.json() == {"exists": False, "config": _default_cycle_config()}

        body = {
            "modes": {"concept:测试": "default"},
            "manualStages": {},
            "configs": {
                "concept:测试": {
                    "climaxUps": 8, "extremeUps": 18, "icePointDowns": 6,
                    "oscClimaxUps": 9, "relayMinBoards": 5,
                },
            },
            "hideMisc": True,
        }
        put = client.put("/api/screener/concept-leader/cycle-config", json=body)
        assert put.status_code == 200, put.text
        assert put.json() == {"exists": True, "config": body}

        got2 = client.get("/api/screener/concept-leader/cycle-config")
        assert got2.status_code == 200
        assert got2.json() == {"exists": True, "config": body}

        bad = client.put(
            "/api/screener/concept-leader/cycle-config",
            json={**body, "configs": {"x": {"climaxUps": 20, "extremeUps": 20}}},
        )
        assert bad.status_code == 400
        assert "极致涨停家数" in bad.json()["detail"]


def test_cycle_config_included_in_backup_roundtrip(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    concept_leader_config.save(tmp_path, _default_config())
    cycle_config = concept_leader_config.save_cycle(tmp_path, {
        "modes": {"concept:测试": "default"},
        "configs": {"concept:测试": {"climaxUps": 9, "extremeUps": 19}},
        "hideMisc": True,
    })

    data, _ = config_backup.build_backup(categories=["concept_leader"])
    with zipfile.ZipFile(BytesIO(data)) as zf:
        names = set(zf.namelist())
        assert "user_data/concept_leader_config.json" in names
        assert "user_data/concept_leader_cycle_config.json" in names
        document = json.loads(zf.read("user_data/concept_leader_cycle_config.json"))
    assert document == {"version": 1, "config": cycle_config}

    fresh = tmp_path / "fresh_cycle"
    fresh.mkdir()
    monkeypatch.setattr(settings, "data_dir", fresh)
    result = config_backup.apply_archive(data, categories=["concept_leader"])
    imported = {c["key"]: c["imported"] for c in result["categories"]}
    assert imported["concept_leader"] == 2
    loaded, exists = concept_leader_config.load_cycle(fresh)
    assert exists is True and loaded == cycle_config


def test_backup_rejects_invalid_cycle_config(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps({
            "format": config_backup.BACKUP_FORMAT,
            "version": config_backup.BACKUP_VERSION,
        }))
        zf.writestr(
            "user_data/concept_leader_cycle_config.json",
            json.dumps({"version": 1, "config": {"modes": {"x": "bad"}}}),
        )
    result = config_backup.apply_archive(buf.getvalue(), categories=["concept_leader"])
    category = next(c for c in result["categories"] if c["key"] == "concept_leader")
    assert category["imported"] == 0
    assert any("情绪周期" in item["error"] for item in category["failed"])
    assert not (tmp_path / "user_data" / "concept_leader_cycle_config.json").exists()
