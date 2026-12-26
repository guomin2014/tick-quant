"""TdxQuantLocalProvider 契约与单位标准化测试。

不依赖真实通达信客户端: 用假 TdxLocalClient 返回样例 K线/除权事件,
验证字段映射、单位口径 (CONTRIBUTING §3: 万元→元、股→手、每10股→每股、
北京墙钟 naive datetime)、批量切块、能力声明与设置页试拉。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from app.plugins.tdxquantlocal import client as lc
from app.plugins.tdxquantlocal import provider as lp
from app.plugins.tdxquantlocal.provider import TdxQuantLocalProvider


# ---------------------------------------------------------------- fakes
class _FakeClient:
    """按测试需要预置返回值; 记录调用供批大小/参数断言。"""

    def __init__(self):
        self.universe: list[str] = []
        self.universe_error: Exception | None = None
        self.kline: dict[str, object] = {}   # (period, code) -> raw dict | Exception
        self.kline_default: object = {}
        self.kline_calls: list[dict] = []
        self.events: dict[str, object] = {}  # code -> list[dict] | Exception
        self.event_calls: list[dict] = []
        self.ping_calls = 0

    def close(self) -> None:
        pass

    def ping(self) -> None:
        self.ping_calls += 1

    def stock_universe(self) -> list[str]:
        if self.universe_error:
            raise self.universe_error
        return list(self.universe)

    def market_data(self, stock_list, period, count=-1, end_time="", dividend_type="none", field_list=None):
        self.kline_calls.append({
            "codes": list(stock_list), "period": period, "count": count,
            "end_time": end_time, "dividend_type": dividend_type,
        })
        out: dict[str, dict] = {}
        for code in stock_list:
            item = self.kline.get((period, code), self.kline_default)
            if isinstance(item, Exception):
                raise item
            if isinstance(item, dict) and item:
                out[code] = item
        return out

    def divid_factors(self, code, start_d=None, end_d=None):
        self.event_calls.append({"code": code, "start": start_d, "end": end_d})
        item = self.events.get(code, [])
        if isinstance(item, Exception):
            raise item
        return item


def _provider(fake: _FakeClient) -> TdxQuantLocalProvider:
    p = TdxQuantLocalProvider()
    p._client = fake
    return p


def _daily_raw(dates: list[str], closes: list[float], **over) -> dict:
    n = len(dates)
    raw = {
        "Date": dates,
        "Open": [str(c) for c in closes],
        "High": [str(c + 1) for c in closes],
        "Low": [str(c - 1) for c in closes],
        "Close": [str(c) for c in closes],
        "Volume": [str(100 * (i + 1)) for i in range(n)],   # 股 → 手 = i+1
        "Amount": ["10000.00"] * n,                        # 万元 → 元 = 1e8
        "Time": ["0"] * n,
    }
    raw.update(over)
    return raw


def _minute_raw(dates: list[str], times: list, closes: list[float]) -> dict:
    n = len(dates)
    return {
        "Date": dates,
        "Time": times,
        "Open": [str(c) for c in closes],
        "High": [str(c) for c in closes],
        "Low": [str(c) for c in closes],
        "Close": [str(c) for c in closes],
        "Volume": ["200"] * n,      # 200 股 → 2 手
        "Amount": ["1.5"] * n,      # 1.5 万元 → 15000 元
    }


# ---------------------------------------------------------------- client 单元

def test_kline_batch_size_respects_page_and_bar_cap():
    # 实测服务端单次响应上限 24000 根 (has_more 翻页), 1m count=480 → 24000//480=50
    assert lc.kline_batch_size(480) == 50
    assert lc.kline_batch_size(2600) == 9       # 24000//2600=9 < 100
    assert lc.kline_batch_size(3) == 100        # 页大小封顶
    assert lc.kline_batch_size(9600) == 2       # 24000//9600
    assert lc.kline_batch_size(240) == 100      # 24000//240=100 与页大小持平
    assert lc.kline_batch_size(0) == 50         # 区间模式保守值
    assert lc.kline_batch_size(-1) == 50


def test_end_param_formats():
    assert lc.end_param(date(2026, 12, 23)) == "20261223"
    assert lc.end_param(datetime(2026, 12, 23, 9, 35, 0)) == "20261223093500"


def test_client_call_error_mapping():
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": 1, "result": {"ErrorId": "10", "Error": "bad params"}})

    client = lc.TdxLocalClient(base_url="http://tdx.local")
    client._http = httpx.Client(base_url="http://tdx.local", transport=httpx.MockTransport(handler))
    with pytest.raises(lc.TdxLocalError, match="bad params"):
        client.ping()


def test_client_call_unavailable():
    client = lc.TdxLocalClient(base_url="http://127.0.0.1:1", timeout=0.5)
    with pytest.raises(lc.TdxLocalUnavailableError):
        client.ping()
    client.close()


# ---------------------------------------------------------------- daily

def test_iter_daily_units_and_window():
    fake = _FakeClient()
    fake.kline[("1d", "600519.SH")] = _daily_raw(
        ["20261222", "20261223"], [100.0, 101.0],
    )
    p = _provider(fake)
    df = p.get_daily(["600519.SH"], datetime(2026, 12, 20), datetime(2026, 12, 23))
    assert df.height == 2
    row = df.row(0, named=True)
    assert row["symbol"] == "600519.SH"
    assert row["date"] == date(2026, 12, 22)
    assert row["close"] == pytest.approx(100.0)
    assert row["volume"] == 1            # 100 股 → 1 手
    assert row["amount"] == pytest.approx(100_000_000.0)  # 10000 万元 → 元
    call = fake.kline_calls[0]
    assert call["period"] == "1d"
    assert call["dividend_type"] == "none"
    assert call["end_time"] == "20261223"


def test_iter_daily_skips_non_stock_and_empty():
    fake = _FakeClient()
    p = _provider(fake)
    assert p.get_daily(["600519.SH"], None, None, asset_type="etf").is_empty()
    assert p.get_daily([], None, None).is_empty()
    assert fake.kline_calls == []


def test_iter_daily_chunk_progress():
    fake = _FakeClient()
    # count 较小时 batch=100; 用 5 只验证 on_chunk_done 按块累计
    symbols = [f"60051{i}.SH" for i in range(5)]
    for s in symbols:
        fake.kline[("1d", s)] = _daily_raw(["20261223"], [10.0])
    p = _provider(fake)
    progress = []
    df = p.get_daily(symbols, datetime(2026, 12, 1), datetime(2026, 12, 23),
                     on_chunk_done=lambda c, t: progress.append((c, t)))
    assert df.height == 5
    assert progress == [(5, 5)]
    assert fake.kline_calls[0]["codes"] == symbols  # 单批


def test_iter_daily_missing_symbol_no_fabrication():
    fake = _FakeClient()
    fake.kline[("1d", "600519.SH")] = _daily_raw(["20261223"], [10.0])
    p = _provider(fake)
    df = p.get_daily(["600519.SH", "000001.SZ"], datetime(2026, 12, 1), datetime(2026, 12, 23))
    assert df["symbol"].unique().to_list() == ["600519.SH"]


# ---------------------------------------------------------------- adj_factor

def _adj_closes_raw() -> dict:
    # 除权日 2026-06-15 前一交易日收盘 100, 除权日收盘 82.5 (=参考价)
    return _daily_raw(
        ["20260612", "20260615", "20260616"], [100.0, 82.5, 83.0],
    )


def test_adj_factors_derive_single_event_ratio():
    fake = _FakeClient()
    fake.events["600519.SH"] = [{
        "Date": "2026-06-15", "Type": "1",
        "Bonus": 10, "AllotPrice": 0, "ShareBonus": 2, "Allotment": 0,
    }]
    fake.kline[("1d", "600519.SH")] = _adj_closes_raw()
    p = _provider(fake)
    df = p.get_adj_factors(["600519.SH"], datetime(2026, 1, 1), datetime(2026, 12, 23))
    assert df.height == 1
    row = df.row(0, named=True)
    # 每10股口径 → 每股: dividend=1.0, bonus=0.2
    # ref = (100 - 1.0) / (1 + 0.2) = 82.5; factor = 100 / 82.5
    assert row["dividend"] == pytest.approx(1.0)
    assert row["bonus"] == pytest.approx(0.2)
    assert row["ex_factor"] == pytest.approx(100.0 / 82.5)
    assert row["prev_close"] == pytest.approx(100.0)
    assert row["trade_date"] == date(2026, 6, 15)


def test_adj_factors_event_failure_raises():
    fake = _FakeClient()
    fake.events["600519.SH"] = lc.TdxLocalError("client gone")
    p = _provider(fake)
    with pytest.raises(lc.TdxLocalError):
        p.get_adj_factors(["600519.SH"], datetime(2026, 1, 1), datetime(2026, 12, 23))


def test_adj_factors_no_events_empty_schema():
    fake = _FakeClient()
    fake.events["600519.SH"] = []
    p = _provider(fake)
    df = p.get_adj_factors(["600519.SH"], datetime(2026, 1, 1), datetime(2026, 12, 23))
    assert df.is_empty()
    assert df.columns == ["symbol", "trade_date", "ex_factor", "dividend",
                          "bonus", "allot", "allot_price", "prev_close"]


# ---------------------------------------------------------------- minute

def test_iter_minute_time_formats_and_units():
    fake = _FakeClient()
    # Time 混合 int 裸值 / 5 位缺前导零 / 6 位串
    fake.kline[("1m", "600519.SH")] = _minute_raw(
        ["20261223"] * 3, [93100, "93500", "150000"], [10.0, 10.1, 10.2],
    )
    p = _provider(fake)
    end = datetime(2026, 12, 23, 15, 0)
    df = p.get_minute(["600519.SH"], datetime(2026, 12, 23, 9, 30), end)
    assert df.height == 3
    dts = df["datetime"].to_list()
    assert all(dt.tzinfo is None for dt in dts)          # 北京墙钟 naive
    assert dts[0] == datetime(2026, 12, 23, 9, 31, 0)    # 93100 → 09:31:00
    assert dts[1] == datetime(2026, 12, 23, 9, 35, 0)    # "93500" → 09:35:00
    assert dts[2] == datetime(2026, 12, 23, 15, 0, 0)
    row = df.row(0, named=True)
    assert row["volume"] == pytest.approx(2.0)           # 200 股 → 2 手
    assert row["amount"] == pytest.approx(15000.0)       # 1.5 万元 → 15000 元


def test_iter_minute_window_filter():
    fake = _FakeClient()
    fake.kline[("1m", "600519.SH")] = _minute_raw(
        ["20261222", "20261223", "20261223"],
        ["150000", "093000", "100000"],
        [9.0, 10.0, 10.5],
    )
    p = _provider(fake)
    df = p.get_minute(["600519.SH"],
                      datetime(2026, 12, 23, 9, 45), datetime(2026, 12, 23, 10, 30))
    assert df.height == 1
    assert df.row(0, named=True)["datetime"] == datetime(2026, 12, 23, 10, 0)


def test_iter_minute_out_of_window_logs_diagnostic(caplog):
    """返回非空但全部落在请求窗口外 (客户端未下载该时段) → 警告日志含实际覆盖范围。"""
    lp._OUT_OF_WINDOW_MINUTE_SAMPLES = 0
    fake = _FakeClient()
    fake.kline[("1m", "600519.SH")] = _minute_raw(
        ["20261014", "20261015"], ["093100", "150000"], [10.0, 10.5],
    )
    p = _provider(fake)
    with caplog.at_level("WARNING", logger="app.plugins.tdxquantlocal.provider"):
        df = p.get_minute(["600519.SH"],
                          datetime(2026, 11, 27, 9, 25), datetime(2026, 11, 27, 15, 5))
    assert df.is_empty()
    assert any(
        "均不在请求窗口" in r.message and "2026-10-14" in r.message and "2026-10-15" in r.message
        for r in caplog.records
    )


def test_get_minute_non_1m_freq_empty():
    fake = _FakeClient()
    p = _provider(fake)
    assert p.get_minute(["600519.SH"], None, None, freq="5m").is_empty()
    assert fake.kline_calls == []


def test_minute_and_daily_accept_index_asset_type():
    """指数分时/日K: TDX 直接解析 .SH/.SZ 指数代码, asset_type=index 不再空手而归。"""
    fake = _FakeClient()
    fake.kline[("1m", "000001.SH")] = _minute_raw(["20261223"], ["150000"], [3590.0])
    fake.kline[("1d", "000001.SH")] = _daily_raw(["20261223"], [3590.0])
    p = _provider(fake)
    m = p.get_minute(["000001.SH"], datetime(2026, 12, 23, 9, 30),
                     datetime(2026, 12, 23, 15, 0), asset_type="index")
    assert m.height == 1 and m.row(0, named=True)["symbol"] == "000001.SH"
    d = p.get_daily(["000001.SH"], datetime(2026, 12, 1), datetime(2026, 12, 23),
                    asset_type="index")
    assert d.height == 1
    # etf 仍不接管 (本插件未声明 ETF 能力)
    assert p.get_minute(["510300.SH"], None, None, asset_type="etf").is_empty()
    assert p.get_daily(["510300.SH"], None, None, asset_type="etf").is_empty()


# ---------------------------------------------------------------- full_minute

def test_intraday_batch_today_only():
    fake = _FakeClient()
    today = lp.cn_now().date()
    yday = today - timedelta(days=1)
    fake.kline[("1m", "600519.SH")] = _minute_raw(
        [f"{yday:%Y%m%d}", f"{today:%Y%m%d}"], ["150000", "100000"], [9.0, 10.0],
    )
    p = _provider(fake)
    df = p.get_intraday_batch(["600519.SH"])
    assert df.height == 1
    assert df.row(0, named=True)["datetime"].date() == today


def test_intraday_latest_uses_universe_and_count():
    fake = _FakeClient()
    fake.universe = ["600519.SH", "000001.SZ"]
    for code in fake.universe:
        fake.kline[("1m", code)] = _minute_raw(["20261223"], ["100000"], [10.0])
    p = _provider(fake)
    df = p.get_intraday_latest(count=3)
    assert df.height == 2
    assert set(df["symbol"].to_list()) == set(fake.universe)
    call = fake.kline_calls[0]
    assert call["count"] == 3
    assert call["period"] == "1m"
    assert "end_time" not in call or call["end_time"] in (None, "")
    # 第二次调用命中 12h 股票池缓存, 不再枚举
    p.get_intraday_latest(count=3)
    assert len(fake.kline_calls) == 2  # 每轮 1 批 (2 只 < batch)


def test_intraday_latest_explicit_symbols_no_universe():
    fake = _FakeClient()
    fake.universe_error = lp.TdxLocalError("should not be called")
    fake.kline[("1m", "600519.SH")] = _minute_raw(["20261223"], ["100000"], [10.0])
    p = _provider(fake)
    df = p.get_intraday_latest(symbols=["600519.SH"], count=3)
    assert df.height == 1


def test_intraday_batch_partial_failure_isolated():
    fake = _FakeClient()
    fake.kline[("1m", "600519.SH")] = _minute_raw(["20261223"], ["100000"], [10.0])
    fake.kline[("1m", "BAD.SH")] = lc.TdxLocalError("boom")
    p = _provider(fake)
    df = p.get_intraday_batch(["600519.SH", "BAD.SH"])
    # 同批内一个标的错误会让整批 market_data 抛错 → 该批记失败但不影响其它批
    assert df.is_empty() or set(df["symbol"].to_list()) <= {"600519.SH"}


# ---------------------------------------------------------------- availability / test_dataset

def test_availability_ok(monkeypatch):
    class _OK:
        def __init__(self, **kw): pass
        def ping(self): pass
        def close(self): pass
    monkeypatch.setattr(lp, "TdxLocalClient", _OK)
    assert lp.availability() == (True, "ok")


def test_availability_unreachable(monkeypatch):
    class _Down:
        def __init__(self, **kw): pass
        def ping(self): raise lc.TdxLocalUnavailableError("conn refused")
        def close(self): pass
    monkeypatch.setattr(lp, "TdxLocalClient", _Down)
    ok, reason = lp.availability()
    assert ok is False
    assert "通达信客户端" in reason


def test_test_dataset_daily_preview():
    fake = _FakeClient()
    fake.kline[("1d", "000001.SZ")] = _daily_raw(["20261222", "20261223"], [10.0, 10.5])
    p = _provider(fake)
    out = p.test_dataset("daily", ["000001.SZ"])
    assert out["rows"] == 2
    assert out["provider"] == "tdxquantlocal"
    assert out["preview"][0]["date"] == "2026-12-22"


def test_test_dataset_unsupported():
    p = _provider(_FakeClient())
    out = p.test_dataset("realtime")
    assert out["rows"] == 0
    assert "未接入" in out["error"]


def test_config_declares_only_four_datasets():
    p = TdxQuantLocalProvider()
    assert set(p.config.datasets) == {"daily", "adj_factor", "minute", "full_minute"}
    assert p.name == "tdxquantlocal"


# ---------------------------------------------------------------- 可配置地址

def test_resolve_base_url_priority(monkeypatch):
    from app import secrets_store
    from app.plugins.tdxquantlocal.client import resolve_base_url

    monkeypatch.setattr(secrets_store, "load", lambda: {"tdxquantlocal_base_url": "http://ui.local:1"})
    monkeypatch.setenv("TDXQUANT_LOCAL_URL", "http://env.local:2")
    assert resolve_base_url() == "http://ui.local:1"      # secrets > env

    monkeypatch.setattr(secrets_store, "load", lambda: {})
    assert resolve_base_url() == "http://env.local:2"      # env > 默认

    monkeypatch.delenv("TDXQUANT_LOCAL_URL")
    assert resolve_base_url() == lc.DEFAULT_BASE_URL       # 兜底默认
    assert lc.DEFAULT_BASE_URL == "http://192.168.3.223:27709"


def test_client_base_url_scheme_normalization():
    c = lc.TdxLocalClient(base_url="192.168.3.223:27709")
    assert c.base_url == "http://192.168.3.223:27709"
    c.close()


def test_availability_uses_candidate_url(monkeypatch):
    seen = {}

    class _Probe:
        def __init__(self, base_url=None, timeout=30.0, **kw):
            seen["base_url"] = base_url
        def ping(self): pass
        def close(self): pass

    monkeypatch.setattr(lp, "TdxLocalClient", _Probe)
    assert lp.availability("http://candidate:9") == (True, "ok")
    assert seen["base_url"] == "http://candidate:9"


def test_probe_plugin_endpoint_roundtrip(monkeypatch):
    from app.data_providers.custom import loader

    calls = []

    def fake_check(url=None):
        calls.append(url)
        return (url == "http://good:1", "ok" if url == "http://good:1" else "不可达")

    monkeypatch.setattr(lp, "availability", fake_check)
    ok, _ = loader.probe_plugin_endpoint("tdxquantlocal", "http://good:1")
    assert ok is True and calls == ["http://good:1"]
    ok, _ = loader.probe_plugin_endpoint("tdxquantlocal", "http://bad:2")
    assert ok is False
    ok, msg = loader.probe_plugin_endpoint("nonexistent-plugin", "http://x:1")
    assert ok is None and "不存在" in msg


def test_normalize_plugin_endpoint():
    from app.api.settings import _normalize_plugin_endpoint as norm

    assert norm("192.168.3.223:27709") == "http://192.168.3.223:27709"
    assert norm("http://192.168.3.223:27709/") == "http://192.168.3.223:27709"
    assert norm("https://tdx.example.com:27709") == "https://tdx.example.com:27709"
    assert norm("") == ""
    assert norm("not a url") == ""
    assert norm("ftp://x:1") == ""
