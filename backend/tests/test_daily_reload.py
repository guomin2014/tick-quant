"""手动日K重拉: 覆盖写回上游返回的 (symbol,date), 未返回标的保留本地原行。"""
from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.services import kline_sync, repair_daily
from app.tickflow.repository import DataStore, KlineRepository

A, B = "600001.SH", "600002.SH"
TODAY = date(2026, 10, 30)
D1, D2 = date(2026, 10, 28), date(2026, 10, 29)


def frame(day, rows):
    symbols = [s for s, _ in rows]
    closes = [c for _, c in rows]
    return pl.DataFrame({
        "symbol": symbols, "date": [day] * len(rows),
        "open": closes, "high": [c + 1 for c in closes],
        "low": [c - 1 for c in closes], "close": closes,
        "volume": [100.0] * len(rows), "amount": [1000.0] * len(rows),
    })


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(repair_daily, "cn_today", lambda: TODAY)
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_daily(frame(D1, [(A, 10.0), (B, 20.0)]))
    repo.append_daily(frame(D2, [(A, 10.0), (B, 20.0)]))
    repo.append_enriched(frame(D1, [(A, 10.0), (B, 20.0)]))
    repo.append_enriched(frame(D2, [(A, 10.0), (B, 20.0)]))
    calls = []

    def fetch(symbols, capset, *, start_time, end_time, asset_type="stock",
              on_chunk_done=None, **kw):
        calls.append((list(symbols), start_time.date(), end_time.date(), asset_type))
        # 上游只返回 D1 的 A 和 D2 的 A,B; D1 的 B 上游无数应保留本地行
        yield pl.concat([
            frame(D1, [(A, 99.0)]),
            frame(D2, [(A, 11.0), (B, 21.0)]),
        ])

    monkeypatch.setattr(kline_sync, "iter_daily_frames", fetch)
    return SimpleNamespace(root=tmp_path, repo=repo, calls=calls)


def read_day(root, day):
    return pl.read_parquet(root / "kline_daily" / f"date={day}" / "part.parquet").sort("symbol")


def test_reload_overwrites_returned_rows_and_keeps_missing(env):
    result = repair_daily.run_daily_reload(
        env.repo, SimpleNamespace(has=lambda _: True), D1, D2, on_progress=lambda *a, **k: None)
    assert result["assets"]["stock"]["days"] == 2

    d1 = read_day(env.root, D1)
    assert dict(zip(d1["symbol"], d1["close"])) == {A: 99.0, B: 20.0}
    d2 = read_day(env.root, D2)
    assert dict(zip(d2["symbol"], d2["close"])) == {A: 11.0, B: 21.0}

    # 取数范围按北京日界传给数据源
    symbols, start, end, asset = env.calls[0]
    assert (start, end, asset) == (D1, D2, "stock")
    assert set(symbols) == {A, B}


def test_reload_backs_up_original_partition(env):
    repair_daily.run_daily_reload(
        env.repo, SimpleNamespace(has=lambda _: True), D1, D1, on_progress=lambda *a, **k: None)
    backups = list((env.root / "reload_backups").rglob("date=2026-10-28/part.parquet"))
    assert len(backups) == 1
    assert pl.read_parquet(backups[0]).filter(pl.col("symbol") == A)["close"][0] == 10.0


def test_reload_rejects_inverted_range(env):
    result = repair_daily.run_daily_reload(
        env.repo, SimpleNamespace(has=lambda _: True), D2, D1, on_progress=lambda *a, **k: None)
    assert "error" in result


def test_reload_end_clamped_to_today(env, monkeypatch):
    monkeypatch.setattr(repair_daily, "cn_today", lambda: D1)
    result = repair_daily.run_daily_reload(
        env.repo, SimpleNamespace(has=lambda _: True), D1, TODAY, on_progress=lambda *a, **k: None)
    assert result["end_date"] == D1.isoformat()
