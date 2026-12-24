"""snapshot_minutes 临时分钟K: 聚合、持久化、重启水合、正式同步剔除。"""
from __future__ import annotations

from datetime import date, datetime

import polars as pl
import pytest

from app.market_time import CN_TZ
from app.services import snapshot_minutes as sm

DAY = date(2026, 12, 23)  # 周三


def _ts(h: int, m: int, s: int = 0, ms: int = 0) -> int:
    return int(datetime(2026, 12, 23, h, m, s, ms * 1000, tzinfo=CN_TZ).timestamp() * 1000)


def _rec(symbol: str, h: int, m: int, s: int = 0, price: float = 10.0,
         volume: float | None = None, amount: float | None = None, ms: int = 0) -> dict:
    return {
        "symbol": symbol,
        "last_price": price,
        "volume": volume,
        "amount": amount,
        "timestamp": _ts(h, m, s, ms),
    }


def _reset_memory() -> None:
    """模拟服务重启: 清空内存态但保留 data_dir 与磁盘分区。"""
    with sm._lock:
        sm._reset_locked()


@pytest.fixture()
def store(tmp_path):
    sm.configure(tmp_path)
    yield tmp_path
    sm.configure(tmp_path / "unused")  # 防串扰


def _bars_of(df: pl.DataFrame, symbol: str) -> dict:
    return {r["datetime"]: r for r in df.filter(pl.col("symbol") == symbol).to_dicts()}


def test_aggregates_minute_bars(store):
    wanted = {"000001.SZ"}
    sm.record_batch([
        _rec("000001.SZ", 9, 30, 30, price=10.00, volume=1000.0, amount=1_000_000.0),
        _rec("000001.SZ", 9, 30, 40, price=10.05, volume=1600.0, amount=1_600_000.0),
        _rec("000001.SZ", 9, 31, 5, price=10.02, volume=1900.0, amount=1_900_000.0),
    ], wanted, _ts(9, 31, 10))
    df = sm.frame_for(DAY)
    assert df.height == 2
    bars = _bars_of(df, "000001.SZ")
    # 09:30:30/09:30:40 快照归入结束时刻 09:31 根
    b1 = bars[datetime(2026, 12, 23, 9, 31)]
    assert (b1["open"], b1["high"], b1["low"], b1["close"]) == (10.00, 10.05, 10.00, 10.05)
    # 首快照为基线: 量额差分 0 + (1600-1000)=600 / (1.6M-1M)=0.6M
    assert b1["volume"] == pytest.approx(600.0)
    assert b1["amount"] == pytest.approx(600_000.0)
    b2 = bars[datetime(2026, 12, 23, 9, 32)]
    assert b2["volume"] == pytest.approx(300.0)
    assert b2["close"] == pytest.approx(10.02)


def test_drops_non_trading_minutes(store):
    wanted = {"000001.SZ"}
    sm.record_batch([
        _rec("000001.SZ", 9, 30, 0, price=10.0),          # 09:30 整分 → 无效根
        _rec("000001.SZ", 11, 30, 30, price=10.1),        # → 11:31 无效
        _rec("000001.SZ", 15, 0, 30, price=10.2),         # → 15:01 无效
        _rec("000001.SZ", 13, 0, 30, price=10.3),         # → 13:01 有效
        _rec("000001.SZ", 9, 25, 0, price=9.9),           # → 09:26 无效
    ], wanted, _ts(13, 1))
    df = sm.frame_for(DAY)
    labels = set(_bars_of(df, "000001.SZ"))
    assert labels == {datetime(2026, 12, 23, 13, 1)}


def test_wanted_filter_and_bad_records(store):
    sm.record_batch([
        _rec("600000.SH", 9, 30, 30, price=10.0),   # 不在 demand
        _rec("000001.SZ", 9, 30, 30, price=0.0),    # 非法价
        {"symbol": "000002.SZ", "last_price": None, "timestamp": _ts(9, 30, 30)},
        _rec("000002.SZ", 9, 30, 30, price=20.0),
    ], {"000002.SZ"}, _ts(9, 31))
    df = sm.frame_for(DAY)
    assert df["symbol"].unique().to_list() == ["000002.SZ"]


def _temp_part(store):
    return store / "kline_minute" / f"date={DAY}" / "part.parquet.temp"


def test_persistence_and_restart(store):
    wanted = {"000001.SZ"}
    sm.record_batch([_rec("000001.SZ", 9, 30, 30, price=10.0, volume=100.0)], wanted, _ts(9, 31))
    sm.flush_now()
    assert _temp_part(store).is_file()
    _reset_memory()
    # 重启后读侧仍可见磁盘分区
    df = sm.frame_for(DAY)
    assert df.height == 1
    assert df.row(0, named=True)["close"] == pytest.approx(10.0)


def test_hydration_merges_disk_and_new(store):
    wanted = {"000001.SZ"}
    sm.record_batch([_rec("000001.SZ", 9, 30, 30, price=10.0)], wanted, _ts(9, 31))
    sm.flush_now()
    _reset_memory()
    # 重启后新快照: 水合旧分区 + 追加新分钟
    sm.record_batch([_rec("000001.SZ", 9, 32, 30, price=10.5)], wanted, _ts(9, 33))
    df = sm.frame_for(DAY)
    labels = set(_bars_of(df, "000001.SZ"))
    assert labels == {datetime(2026, 12, 23, 9, 31), datetime(2026, 12, 23, 9, 33)}


def test_discard_synced_removes_symbol(store):
    wanted = {"000001.SZ", "000002.SZ"}
    sm.record_batch([
        _rec("000001.SZ", 9, 30, 30, price=10.0),
        _rec("000002.SZ", 9, 30, 30, price=20.0),
    ], wanted, _ts(9, 31))
    sm.flush_now()
    sm.discard_synced({DAY: {"000001.SZ"}})
    df = sm.frame_for(DAY)
    assert df["symbol"].unique().to_list() == ["000002.SZ"]
    # 再次落盘后磁盘分区同样只剩 000002
    sm.flush_now()
    _reset_memory()
    df = sm.frame_for(DAY)
    assert df["symbol"].unique().to_list() == ["000002.SZ"]


def test_discard_deletes_partition_when_empty(store):
    wanted = {"000001.SZ"}
    sm.record_batch([_rec("000001.SZ", 9, 30, 30, price=10.0)], wanted, _ts(9, 31))
    sm.flush_now()
    sm.discard_synced({DAY: {"000001.SZ"}})
    assert not _temp_part(store).exists()
    # 无真实分区时 date= 目录一并清空 (不污染 list_minute_dates 枚举)
    assert not (store / "kline_minute" / f"date={DAY}").exists()


def test_frame_for_range_and_days(store):
    wanted = {"000001.SZ"}
    sm.record_batch([_rec("000001.SZ", 9, 30, 30, price=10.0)], wanted, _ts(9, 31))
    sm.flush_now()
    _reset_memory()
    rng = sm.frame_for_range(date(2026, 12, 20), date(2026, 12, 31))
    assert rng.height == 1
    days = sm.frame_for_days([DAY, date(2026, 12, 24)])
    assert days.height == 1
    assert sm.frame_for_range(date(2026, 12, 24), date(2026, 12, 31)).is_empty()


def test_day_rollover_flushes_previous(store):
    wanted = {"000001.SZ"}
    # 模拟跨日: 先记 12-23, 再记 12-24 (用 fallback_ts 指定日期)
    sm.record_batch([_rec("000001.SZ", 9, 30, 30, price=10.0)], wanted, _ts(9, 31))
    next_day_ts = int(datetime(2026, 12, 24, 9, 30, 30, tzinfo=CN_TZ).timestamp() * 1000)
    sm.record_batch([{
        "symbol": "000001.SZ", "last_price": 11.0,
        "volume": 500.0, "amount": 5_000_000.0, "timestamp": next_day_ts,
    }], wanted, next_day_ts)
    prev = _temp_part(store)
    assert prev.is_file()
    # 当日内存帧可见; 昨日已落盘
    assert sm.frame_for(date(2026, 12, 24)).height == 1
    assert sm.frame_for(DAY).height == 1


def test_version_stamp_changes(store):
    wanted = {"000001.SZ"}
    v0 = sm.version_stamp(date(2026, 12, 20), date(2026, 12, 31))
    sm.record_batch([_rec("000001.SZ", 9, 30, 30, price=10.0)], wanted, _ts(9, 31))
    v1 = sm.version_stamp(date(2026, 12, 20), date(2026, 12, 31))
    assert v0 != v1


def test_temp_dir_coexists_with_real_partition(store):
    """真实 part.parquet 与临时 part.parquet.temp 同目录共存互不干扰。"""
    wanted = {"000001.SZ"}
    sm.record_batch([_rec("000001.SZ", 9, 30, 30, price=10.0)], wanted, _ts(9, 31))
    sm.flush_now()
    part_dir = store / "kline_minute" / f"date={DAY}"
    real = part_dir / "part.parquet"
    real.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {"symbol": ["000001.SZ"], "datetime": [datetime(2026, 12, 23, 9, 31)]},
        schema={"symbol": pl.Utf8, "datetime": pl.Datetime},
    ).write_parquet(real)
    assert real.is_file() and _temp_part(store).is_file()
    # 剔除全部临时标的后: temp 删除, 真实分区与 date 目录保留
    sm.discard_synced({DAY: {"000001.SZ"}})
    assert not _temp_part(store).exists()
    assert real.is_file() and part_dir.is_dir()


def test_temp_only_dir_invisible_to_list_minute_dates(store):
    """回归: 仅含 part.parquet.temp 的 date= 目录不进入分钟回测分区枚举。"""
    from app.tickflow.repository import DataStore, KlineRepository

    wanted = {"000001.SZ"}
    sm.record_batch([_rec("000001.SZ", 9, 30, 30, price=10.0)], wanted, _ts(9, 31))
    sm.flush_now()
    repo = KlineRepository(DataStore(store))
    assert repo.list_minute_dates(DAY, DAY) == []
    # 写入真实分区后该日才可见
    part_dir = store / "kline_minute" / f"date={DAY}"
    part_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {"symbol": ["000001.SZ"], "datetime": [datetime(2026, 12, 23, 9, 31)]},
        schema={"symbol": pl.Utf8, "datetime": pl.Datetime},
    ).write_parquet(part_dir / "part.parquet")
    assert repo.list_minute_dates(DAY, DAY) == [DAY]


def test_legacy_snapshot_dir_migrates(store, tmp_path):
    """旧版 kline_minute_snapshot 分区在 configure(新目录) 时迁入 kline_minute/.temp。"""
    new_root = tmp_path / "migrated"
    legacy = new_root / "kline_minute_snapshot" / f"date={DAY}"
    legacy.mkdir(parents=True)
    df = pl.DataFrame(
        [("000001.SZ", datetime(2026, 12, 23, 9, 31), 10.0, 10.0, 10.0, 10.0, 100.0, 1000.0)],
        schema=sm.BAR_COLUMNS,
        orient="row",
    )
    df.write_parquet(legacy / "part.parquet")
    sm.configure(new_root)
    assert (new_root / "kline_minute" / f"date={DAY}" / "part.parquet.temp").is_file()
    assert not (new_root / "kline_minute_snapshot").exists()
    # 迁移后读侧可见
    assert sm.frame_for(DAY).height == 1
