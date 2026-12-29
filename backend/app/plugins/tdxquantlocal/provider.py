"""TdxQuant 本地客户端 (TdxLocal) 内置数据源 provider。

经通达信客户端 TQ HTTP 服务 (POST <服务地址>/, 默认 192.168.3.223:27709,
设置页可配) 取数, 无需 API Key;
方法签名对齐 custom.GenericHTTPProvider, 插件注册后各 service 无需改动即可路由。

实现数据集:
  - daily       A 股日K, 原始价(dividend_type=none), count 模式批量拉取
  - adj_factor  除权因子: get_divid_factors 事件(每10股口径 ÷10 转每股)
                + 本地K线配价, 交易所公式推导单事件比值, 涨跌停自检
  - minute      1m 分钟K(count 模式批量, datetime=Date+Time 拼北京墙钟 naive)
  - full_minute 全量分钟: 修复轮 get_intraday_batch(当日窗口批量) +
                稳态增量 get_intraday_latest(每股最新 count 根, 股票池走
                get_stock_list market='5')。
未声明 realtime/depth5/financial → 对应能力自动回退 TickFlow/其它源。

单位与口径 (CONTRIBUTING §3, 不可凭字段名推断; 与 tdxquant 原生源同口径):
  - 日K/分钟K Volume 为股 → floor(/100) 转手; Amount 为万元 → ×10000 转元。
  - 分钟K datetime = Date 'YYYYMMDD' + Time 拼北京墙钟 naive (契约 §分钟K)。
    Time 列实测可为 int/float 裸值或缺前导零, 按 int 归一后再拼;
    原生返回可能整体包在 "Value" 键内, 保留同款解包防御。
  - 日K取数 dividend_type="none" 锁定原始价, 前复权由 indicators.pipeline 用本地因子计算。
  - 除权事件 Bonus/ShareBonus/Allotment 均为每 10 股口径 → ÷10 转每股再进公式。
  - ex_factor 为单事件比值(非累积), 累积链由 pipeline._apply_adj_factor 构建。
  - 数据深度 = 客户端盘后下载量(tqcenter 本地模式), 深窗口可能取不满,
    只按实际返回落盘, 不伪造缺口。
"""

from __future__ import annotations

import contextlib
import logging
import math
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import polars as pl

from app.market_time import cn_now
from app.plugins.tdxquantlocal.client import (
    TdxLocalClient,
    TdxLocalError,
    TdxLocalUnavailableError,
    end_param,
    kline_batch_size,
)

logger = logging.getLogger(__name__)

# 只声明真实提供的数据集; 其余数据集 provider_has_dataset 返回 False → 回退 tickflow
_DATASETS = ("daily", "adj_factor", "minute", "full_minute")

_HIST_INTERVAL_S = 0.02   # 本地 HTTP 无积分限频, 仅防客户端过载
_HIST_MAX_COUNT = 2600    # count 模式单次上限(≈10.6 年日K, 项目深窗口即 10 年)
_ADJ_BACKDAYS = 30        # 推导因子时向前找"除权日前收盘"的回看天数(容忍长期停牌)
_ADJ_FUTURE_DAYS = 15     # 未来已公告事件窗口: 无前收盘自然跳过, 滚动增量轮补上

_DAILY_SCHEMA = {
    "symbol": pl.String, "date": pl.Date,
    "open": pl.Float64, "high": pl.Float64, "low": pl.Float64, "close": pl.Float64,
    "volume": pl.Int64, "amount": pl.Float64,
}
_ADJ_SCHEMA = {
    "symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64,
    "dividend": pl.Float64, "bonus": pl.Float64, "allot": pl.Float64,
    "allot_price": pl.Float64, "prev_close": pl.Float64,
}
_MINUTE_SCHEMA = {
    "symbol": pl.String, "datetime": pl.Datetime("us"),
    "open": pl.Float64, "high": pl.Float64, "low": pl.Float64, "close": pl.Float64,
    "volume": pl.Float64, "amount": pl.Float64,
}
_MINUTE_BARS_PER_DAY = 240  # A 股 1m 一交易日根数(含收盘集合竞价分钟)
_MINUTE_MAX_COUNT = 9600    # count 模式单次请求根数上限(与 tdxquant 源同档)
_MINUTE_INTERVAL_S = 0.02
_MINUTE_OUTPUT_ROWS = 100_000
_MINUTE_OUTPUT_SYMBOLS = 50  # 输出合并控制写放大, 上游仍按批量端点取数
_UNIVERSE_TTL_S = 12 * 3600.0
_BEIJING = ZoneInfo("Asia/Shanghai")


def availability(base_url: str | None = None) -> tuple[bool, str]:
    """loader 启动自检: TQ 服务可达才注册为可切换数据源。不抛异常。

    base_url 可选覆盖 (设置页保存前的候选地址探测); 缺省走 resolve_base_url
    (secrets.json > 环境变量 > 默认)。
    """
    client = None
    try:
        client = TdxLocalClient(base_url=base_url, timeout=2.0)
        client.ping()
        return True, "ok"
    except TdxLocalUnavailableError as e:
        return False, f"{e} — 请确认 TQ 服务地址可达且通达信客户端已开启 TQ(地址可在下方修改)"
    except TdxLocalError as e:
        return False, f"本地接口异常: {e}"
    except Exception as e:  # noqa: BLE001 — 自检绝不阻断启动
        return False, f"探测失败: {e}"
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                client.close()


def endpoint_url() -> str:
    """当前生效的 TQ 服务地址 (设置页状态展示用, 与 client 解析同口径)。"""
    from app.plugins.tdxquantlocal.client import resolve_base_url

    return resolve_base_url()


@dataclass
class _TdxLocalConfig:
    """轻量 config shim, 让 custom loader 的 provider_has_dataset 能识别本 provider。"""

    name: str = "tdxquantlocal"
    display_name: str = "TdxQuant (TdxLocal)"
    datasets: dict = field(default_factory=lambda: dict.fromkeys(_DATASETS))
    path: None = None
    builtin: bool = True


def _to_float(value) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _compact_date(value) -> date | None:
    """Date 'YYYYMMDD'(或归一后的 ISO 'YYYY-MM-DD…')→ date。非法值返回 None, 不伪造。"""
    try:
        text = str(value).strip()
        if len(text) >= 10 and text[4] == "-" and text[7] == "-":
            text = text[:10].replace("-", "")
        return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    except (TypeError, ValueError):
        return None


def _unwrap_value(raw: dict) -> dict:
    """部分返回把数据整体包在 "Value" 键里, 解包后才是 Date/Open/… 列式结构。"""
    if isinstance(raw, dict):
        inner = raw.get("Value")
        if isinstance(inner, dict):
            return inner
    return raw


def _kline_rows(symbol: str, raw: dict, start_d: date | None, end_d: date) -> list[dict]:
    """HTTP K线列式 dict → 内部日K行(窗口过滤, volume 股→手, amount 万元→元)。"""
    raw = _unwrap_value(raw)

    def _col(name: str, i: int) -> float | None:
        values = raw.get(name)
        return _to_float(values[i]) if values and i < len(values) else None

    dates = raw.get("Date") or []
    out: list[dict] = []
    for i, compact in enumerate(dates):
        d = _compact_date(compact)
        if d is None or d > end_d:
            continue
        if start_d is not None and d < start_d:
            continue
        volume = _col("Volume", i)
        amount = _col("Amount", i)
        out.append({
            "symbol": symbol,
            "date": d,
            "open": _col("Open", i),
            "high": _col("High", i),
            "low": _col("Low", i),
            "close": _col("Close", i),
            "volume": math.floor(volume / 100.0) if volume is not None else None,
            "amount": amount * 10_000.0 if amount is not None else None,
        })
    return out


def _bars_for_window(span_days: int) -> int:
    """窗口自然日跨度 → count 模式请求根数(交易日≈自然日×5/7, 加停牌冗余)。"""
    return max(30, min(_HIST_MAX_COUNT, int(span_days * 5 / 7) + 20))


def _hhmmss_digits(value) -> str | None:
    """Time 列值 → 6 位 HHMMSS 数字串; 无法归一返回 None。

    HTTP 层实测可能混出 int/float 裸值 (93100) 与缺前导零的 5 位串;
    6 位取前 6、5 位左补零; 4 位及以下按 HHMM 补 "00"。全零视为无时间。
    """
    if value is None:
        return None
    if isinstance(value, float):
        value = int(value)  # 93100.0 → 93100
    text = str(value).strip()
    if not text or not text.isdigit():
        return None
    if len(text) > 6:
        text = text[:6]
    elif len(text) == 5:
        text = text.zfill(6)
    elif len(text) < 6:
        text = text.zfill(4) + "00"  # HHMM → HHMMSS
    return None if text == "000000" else text


def _minute_dt(compact_date, hhmmss) -> datetime | None:
    """Date 'YYYYMMDD' + Time → 北京墙钟 naive; 非法返回 None。"""
    d = _compact_date(compact_date)
    if d is None:
        return None
    t = _hhmmss_digits(hhmmss)
    if t is None:
        return None
    try:
        return datetime(d.year, d.month, d.day, int(t[:2]), int(t[2:4]), int(t[4:6]))
    except ValueError:
        return None


# 全市场分钟一轮数千标的, "返回非空但解析 0 行" 的诊断样本只打前几个防刷屏
_UNPARSED_MINUTE_SAMPLES = 0
# "返回非空但全部落在请求窗口外" 的诊断样本上限 (窗口外=客户端未下载该时段)
_OUT_OF_WINDOW_MINUTE_SAMPLES = 0


def _warn_minute_unparsed(symbol: str, raw: dict) -> None:
    """返回非空但整批解析 0 行 = 格式漂移最直接的信号。进程内限前 3 个标的。"""
    global _UNPARSED_MINUTE_SAMPLES
    if _UNPARSED_MINUTE_SAMPLES >= 3:
        return
    _UNPARSED_MINUTE_SAMPLES += 1
    sample: dict[str, object] = {}
    for key, values in list(raw.items())[:8]:
        if isinstance(values, (list, tuple)):
            sample[key] = [repr(v) for v in values[:2]]
        else:
            sample[key] = repr(values)[:40]
    logger.warning(
        "TdxQuantLocal 分钟K %s 返回 %d 行但解析为 0 行(疑似返回结构漂移), 字段样本: %s",
        symbol, len(raw.get("Date") or ()), sample,
    )


def _warn_minute_out_of_window(
    symbol: str, raw: dict, start_dt: datetime | None, end_dt: datetime,
    unfiltered: list[dict],
) -> None:
    """count 模式按 end_time 向前取数, 客户端未下载该时段时会返回更早的分钟线;
    窗口过滤后归零不代表源无数据, 而是该时段未下载。进程内限前 3 个标的。"""
    global _OUT_OF_WINDOW_MINUTE_SAMPLES
    if _OUT_OF_WINDOW_MINUTE_SAMPLES >= 3:
        return
    _OUT_OF_WINDOW_MINUTE_SAMPLES += 1
    dts = [row["datetime"] for row in unfiltered]
    logger.warning(
        "TdxQuantLocal 分钟K %s 返回 %d 行但均不在请求窗口 %s~%s 内, "
        "实际覆盖 %s~%s (客户端可能未下载该时段分钟线)",
        symbol, len(raw.get("Date") or ()), start_dt, end_dt, min(dts), max(dts),
    )


def _minute_rows(
    symbol: str, raw: dict, start_dt: datetime | None, end_dt: datetime | None,
    today_only: date | None = None,
) -> list[dict]:
    """HTTP 1m K线列式 dict → 内部分钟行(datetime 北京墙钟, volume 股→手, amount 万元→元)。

    today_only 非空时仅保留该交易日的行(修复轮用: count 模式尾部会带前一日余量)。
    """
    raw = _unwrap_value(raw)
    dates = raw.get("Date") or []
    times = raw.get("Time") or []
    out: list[dict] = []
    for i, compact in enumerate(dates):
        dt = _minute_dt(compact, times[i] if i < len(times) else None)
        if dt is None:
            continue
        if today_only is not None and dt.date() != today_only:
            continue
        if start_dt is not None and dt < start_dt:
            continue
        if end_dt is not None and dt > end_dt:
            continue

        def _col(name: str, idx: int = i) -> float | None:
            values = raw.get(name)
            return _to_float(values[idx]) if values and idx < len(values) else None

        close = _col("Close")
        if close is None:
            continue  # 停牌/无成交分钟, 不伪造
        open_ = _col("Open")
        high = _col("High")
        low = _col("Low")
        # 收盘集合竞价分钟的 open/close 可能略超 high/low (如指数 15:00 bar
        # close 比 high 高 1 个最小变动价位), 以开收价钳制高低价保证 OHLC 自洽,
        # 否则整行会被入库校验丢弃, 形成永远补不齐的缺口。
        if open_ is not None:
            if high is not None:
                high = max(high, open_, close)
            if low is not None:
                low = min(low, open_, close)
        volume = _col("Volume")
        amount = _col("Amount")
        out.append({
            "symbol": symbol, "datetime": dt,
            "open": open_, "high": high,
            "low": low, "close": close,
            "volume": float(math.floor(volume / 100.0)) if volume is not None else None,
            "amount": amount * 10_000.0 if amount is not None else None,
        })
    return out


def _minute_count_for_window(start_dt: datetime | None, end_dt: datetime) -> int:
    """窗口 → 单次 count 请求根数(交易日×240 + 两日余量, 封顶 _MINUTE_MAX_COUNT)。"""
    span_days = (end_dt.date() - start_dt.date()).days if start_dt else 30
    return max(240, min(_MINUTE_MAX_COUNT, int(span_days * 5 / 7 * _MINUTE_BARS_PER_DAY) + 480))


def _ref_price(
    prev_close: float, dividend: float, bonus: float, allot: float, allot_price: float
) -> float | None:
    """交易所除权参考价: (P - D + AR·AP) / (1 + S + AR), 四舍五入(half-up)保留 2 位。"""
    denom = 1.0 + bonus + allot
    if denom <= 0:
        return None
    x = (prev_close - dividend + allot * allot_price) / denom
    return math.floor(x * 100 + 0.5) / 100


def _price_limit(symbol: str) -> float:
    """按代码前缀给涨跌停幅度(自检容差用): 创业板/科创板 20%, 北交所 30%, 主板 10%。"""
    code = symbol.split(".")[0]
    if code.startswith(("300", "301", "302", "688", "689")):
        return 0.20
    if code.startswith(("8", "4", "92")):
        return 0.30
    return 0.10


class TdxQuantLocalProvider:
    """tdxquantlocal 数据源。daily/adj_factor/minute/full_minute 四项能力。"""

    name = "tdxquantlocal"
    builtin = True

    def __init__(self) -> None:
        self.config = _TdxLocalConfig()
        self._client: TdxLocalClient | None = None
        self._universe: list[str] = []
        self._universe_at = 0.0

    def close(self) -> None:  # loader.load_all 重建注册表时会对每个 provider 调 close
        if self._client is not None:
            with contextlib.suppress(Exception):
                self._client.close()
            self._client = None
        self._universe.clear()
        self._universe_at = 0.0

    def _get_client(self) -> TdxLocalClient:
        if self._client is None:
            self._client = TdxLocalClient()
        return self._client

    # ---- 股票池 (full_minute 增量轮 symbols 缺省时用) ----
    def _stock_universe(self) -> list[str]:
        now = time.time()
        if self._universe and now - self._universe_at < _UNIVERSE_TTL_S:
            return list(self._universe)
        codes = self._get_client().stock_universe()
        self._universe, self._universe_at = codes, now
        return list(codes)

    # ---- daily ----
    def get_daily(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        chunks = [
            df
            for df in self.iter_daily(
                symbols, start_time=start_time, end_time=end_time,
                asset_type=asset_type, on_chunk_done=on_chunk_done,
            )
            if not df.is_empty()
        ]
        return pl.concat(chunks, how="diagonal_relaxed") if chunks else pl.DataFrame(schema=_DAILY_SCHEMA)

    def iter_daily(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> Iterator[pl.DataFrame]:
        """批量 count 模式拉日K → 内部契约(原始价, volume 手, amount 元)。

        按 kline_batch_size(count) 切块(约100只/页 ∧ 2.4万根上限),
        每块一次 get_market_data; 深度受客户端盘后下载量限制, 只落实际返回。
        asset_type 支持 stock/index —— 指数代码 (.SH/.SZ) TDX 直接解析,
        实测 000001.SH=上证指数、399001.SZ=深证成指, 无需别名映射。
        """
        if not symbols or asset_type not in ("stock", "index"):
            if on_chunk_done:
                on_chunk_done(0, 0)
            return
        symbols = list(dict.fromkeys(symbols))
        start_d = start_time.date() if start_time else None
        end_d = end_time.date() if end_time else date.today()
        span = (end_d - start_d).days if start_d else _HIST_MAX_COUNT * 1.4
        count = _bars_for_window(int(span))
        batch = kline_batch_size(count)
        client = self._get_client()
        done = 0
        for i in range(0, len(symbols), batch):
            chunk = symbols[i : i + batch]
            try:
                raw_map = client.market_data(
                    chunk, period="1d", count=count,
                    end_time=end_param(end_d), dividend_type="none",
                )
            except TdxLocalUnavailableError:
                raise
            except TdxLocalError as e:
                logger.warning("TdxQuantLocal 日K批次失败(%d 只): %s", len(chunk), e)
                raw_map = {}
            rows: list[dict] = []
            for code in chunk:
                rows.extend(_kline_rows(code, raw_map.get(code) or {}, start_d, end_d))
            if rows:
                earliest = min(r["date"] for r in rows if r["date"] is not None)
                if start_d is not None and earliest > start_d:
                    logger.info("TdxQuantLocal 日K窗口起点 %s 之前无数据(客户端下载深度限制): 最早 %s",
                                start_d, earliest)
            yield pl.DataFrame(rows, schema=_DAILY_SCHEMA)
            done += len(chunk)
            if on_chunk_done:
                on_chunk_done(done, len(symbols))
            time.sleep(_HIST_INTERVAL_S)

    # ---- adj_factor ----
    def get_adj_factors(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        """除权因子 → 内部契约(symbol/trade_date/ex_factor, 单事件比值非累积)
        + 事件明细列(dividend/bonus/allot/allot_price/prev_close, 每股口径)。

        数据链: get_divid_factors 事件接口(每 10 股口径 → ÷10 转每股) → 同一标的
        一次 count 模式日K取齐窗口内收盘价 → 交易所公式推导 → 涨跌停自检剔除。
        """
        if not symbols or asset_type != "stock":
            return pl.DataFrame(schema=_ADJ_SCHEMA)
        client = self._get_client()
        start_d = start_time.date() if start_time else None
        end_d = end_time.date() if end_time else date.today()

        out_rows: list[dict] = []
        for i, symbol in enumerate(symbols):
            try:
                events = client.divid_factors(symbol, start_d, end_d + timedelta(days=_ADJ_FUTURE_DAYS))
            except TdxLocalError as e:
                # 失败不能当作「该股无除权」；由任务层标记失败，整轮不写入
                # 不完整因子，也避免客户端异常后继续请求其余数千只。
                logger.warning("TdxQuantLocal 除权事件 %s 拉取失败: %s", symbol, e)
                raise
            events = [ev for ev in events if _compact_date(ev.get("Date")) is not None]
            if events:
                events.sort(key=lambda ev: str(ev.get("Date")))
                first_ex = _compact_date(events[0]["Date"])
                closes = self._close_map(client, symbol, first_ex - timedelta(days=_ADJ_BACKDAYS), end_d)
                out_rows.extend(self._factor_rows(symbol, events, closes, start_d, end_d))
            if on_chunk_done:
                on_chunk_done(i + 1, len(symbols))
            time.sleep(_HIST_INTERVAL_S)
        if not out_rows:
            return pl.DataFrame(schema=_ADJ_SCHEMA)
        return (
            pl.DataFrame(out_rows, schema=_ADJ_SCHEMA)
            .unique(subset=["symbol", "trade_date"], keep="last")
            .sort(["symbol", "trade_date"])
        )

    def _close_map(self, client: TdxLocalClient, symbol: str, start_d: date, end_d: date) -> dict[date, float]:
        """一次 count 模式日K → {交易日: 原始收盘价}(推导前收盘与自检共用)。"""
        count = _bars_for_window((end_d - start_d).days)
        try:
            raw_map = client.market_data(
                [symbol], period="1d", count=count,
                end_time=end_param(end_d), dividend_type="none",
            )
        except TdxLocalError as e:
            logger.warning("TdxQuantLocal 除权配价 %s 日K失败: %s", symbol, e)
            raise
        raw = _unwrap_value(raw_map.get(symbol) or {})
        out: dict[date, float] = {}
        dates = raw.get("Date") or []
        closes = raw.get("Close") or []
        for i, compact in enumerate(dates):
            d = _compact_date(compact)
            close = _to_float(closes[i]) if i < len(closes) else None
            if d is not None and close is not None:
                out[d] = close
        return out

    def _factor_rows(
        self, symbol: str, events: list[dict], closes: dict[date, float],
        start_d: date | None, end_d: date,
    ) -> list[dict]:
        days = sorted(closes)
        rows: list[dict] = []
        for ev in events:
            exd = _compact_date(ev.get("Date"))
            if exd is None or exd > end_d + timedelta(days=_ADJ_FUTURE_DAYS):
                continue
            if start_d is not None and exd < start_d:
                continue
            # 每 10 股口径 → 每股 (Bonus=10派X元, ShareBonus=10送Y股, Allotment=10配Z股)
            dividend = (_to_float(ev.get("Bonus")) or 0.0) / 10.0
            bonus = (_to_float(ev.get("ShareBonus")) or 0.0) / 10.0
            allot = (_to_float(ev.get("Allotment")) or 0.0) / 10.0
            allot_price = _to_float(ev.get("AllotPrice"))
            prev_days = [d for d in days if d < exd]
            if not prev_days:
                continue  # 日K窗口未覆盖(远古事件或未来已公告事件)
            p = closes[prev_days[-1]]
            ref = _ref_price(p, dividend, bonus, allot, allot_price or 0.0)
            if ref is None or ref <= 0:
                logger.warning("TdxQuantLocal 除权因子: %s %s 参考价无法计算(P=%s D=%s S=%s AR=%s AP=%s), 跳过",
                               symbol, exd, p, dividend, bonus, allot, allot_price)
                continue
            factor = p / ref
            ex_days = [d for d in days if d >= exd]
            if ex_days:  # 涨跌停自检: 错误因子会令复权后除权日涨跌幅超出板限
                ret = closes[ex_days[0]] / (p / factor) - 1.0
                if abs(ret) > _price_limit(symbol) + 0.02:
                    logger.warning("TdxQuantLocal 除权因子自检剔除 %s %s: 复权后除权日涨跌幅 %.1f%% 超出涨跌停",
                                   symbol, exd, ret * 100)
                    continue
            rows.append({
                "symbol": symbol, "trade_date": exd, "ex_factor": factor,
                "dividend": dividend, "bonus": bonus, "allot": allot,
                "allot_price": allot_price, "prev_close": p,
            })
        return rows

    # ---- minute / full_minute ----
    def get_minute(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        freq: str = "1m",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        """分钟K → 内部契约(symbol/datetime 北京墙钟 naive/ohlcv/volume 手/amount 元)。

        period=1m count 模式批量拉取; freq 仅支持 1m, 其余空手而归还上层回退;
        深度 = 客户端已下载的分钟数据(本地模式通常需 Level2 支持)。
        asset_type 支持 stock/index —— 指数分时 (indices /minute) 走同一通道,
        指数代码 TDX 直接解析, 与日K同口径。
        """
        chunks = list(self.iter_minute(
            symbols, start_time=start_time, end_time=end_time,
            asset_type=asset_type, freq=freq, on_chunk_done=on_chunk_done,
        ))
        parts = [df for df in chunks if not df.is_empty()]
        return pl.concat(parts, how="diagonal_relaxed") if parts else pl.DataFrame(schema=_MINUTE_SCHEMA)

    def iter_minute(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        freq: str = "1m",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> Iterator[pl.DataFrame]:
        if not symbols or asset_type not in ("stock", "index") or freq != "1m":
            if on_chunk_done:
                on_chunk_done(0, 0)
            return
        symbols = list(dict.fromkeys(symbols))
        # 同步窗口来自 cn_now/单股 API, 可能带时区; 接口和返回列均用北京墙钟。
        if start_time is not None and start_time.tzinfo is not None:
            start_time = start_time.astimezone(_BEIJING).replace(tzinfo=None)
        end_dt = end_time or datetime.now(_BEIJING)
        if end_dt.tzinfo is not None:
            end_dt = end_dt.astimezone(_BEIJING).replace(tzinfo=None)
        count = _minute_count_for_window(start_time, end_dt)
        batch = kline_batch_size(count)
        client = self._get_client()
        done = 0
        parts: list[pl.DataFrame] = []
        pending_rows = 0
        for i in range(0, len(symbols), batch):
            chunk = symbols[i : i + batch]
            try:
                raw_map = client.market_data(
                    chunk, period="1m", count=count,
                    end_time=end_param(end_dt), dividend_type="none",
                )
            except TdxLocalUnavailableError:
                raise
            except TdxLocalError as e:
                logger.warning("TdxQuantLocal 分钟K批次失败(%d 只): %s", len(chunk), e)
                raw_map = {}
            rows: list[dict] = []
            for code in chunk:
                raw = raw_map.get(code) or {}
                parsed = _minute_rows(code, raw, start_time, end_dt)
                if not parsed and raw.get("Date"):
                    unfiltered = _minute_rows(code, raw, None, None)
                    if not unfiltered:
                        _warn_minute_unparsed(code, raw)  # 去掉窗口过滤仍 0 行才是解析失败
                    else:
                        _warn_minute_out_of_window(code, raw, start_time, end_dt, unfiltered)
                rows.extend(parsed)
            part = pl.DataFrame(rows, schema=_MINUTE_SCHEMA)
            if parts and pending_rows + part.height > _MINUTE_OUTPUT_ROWS:
                yield pl.concat(parts, how="diagonal_relaxed")
                parts, pending_rows = [], 0
            if not part.is_empty():
                parts.append(part)
                pending_rows += part.height
            if len(parts) >= _MINUTE_OUTPUT_SYMBOLS or pending_rows >= _MINUTE_OUTPUT_ROWS:
                yield pl.concat(parts, how="diagonal_relaxed")
                parts, pending_rows = [], 0
            done += len(chunk)
            if on_chunk_done:
                on_chunk_done(done, len(symbols))
            time.sleep(_MINUTE_INTERVAL_S)
        if parts:
            yield pl.concat(parts, how="diagonal_relaxed")

    def get_intraday_batch(
        self, symbols: list[str], count: int = 300, asset_type: str = "stock",
    ) -> pl.DataFrame:
        """全量分钟修复轮: 当日窗口批量拉取, 只保留今日 1m 行。

        count 模式尾部天然带前一日余量, 按 today_only 过滤; 批量端点按
        kline_batch_size(fetch) 切块, 全市场一轮为数十次本地请求。
        """
        if not symbols or asset_type != "stock":
            return pl.DataFrame(schema=_MINUTE_SCHEMA)
        client = self._get_client()
        now = cn_now().replace(tzinfo=None)
        today = now.date()
        fetch = max(_MINUTE_BARS_PER_DAY, min(count, 480)) + _MINUTE_BARS_PER_DAY
        batch = kline_batch_size(fetch)
        out: list[pl.DataFrame] = []
        failures = 0
        first_error = ""
        for i in range(0, len(symbols), batch):
            chunk = symbols[i : i + batch]
            try:
                raw_map = client.market_data(
                    chunk, period="1m", count=fetch,
                    end_time=end_param(now), dividend_type="none",
                )
            except TdxLocalError as e:
                failures += 1
                first_error = first_error or str(e)
                logger.debug("TdxQuantLocal 修复轮批次失败(%d 只): %s", len(chunk), e)
                continue
            rows: list[dict] = []
            for code in chunk:
                raw = raw_map.get(code) or {}
                parsed = _minute_rows(code, raw, None, None, today_only=today)
                if parsed:
                    rows.extend(parsed)
                elif raw.get("Date") and not _minute_rows(code, raw, None, None):
                    _warn_minute_unparsed(code, raw)  # 盘前返回全为前一日属正常, 仅解析失败才告警
            if rows:
                out.append(pl.DataFrame(rows, schema=_MINUTE_SCHEMA))
            time.sleep(_MINUTE_INTERVAL_S)
        if failures:
            logger.warning(
                "TdxQuantLocal 修复轮: %d/%d 批失败 (首个错误: %s)",
                failures, math.ceil(len(symbols) / batch), first_error,
            )
        return pl.concat(out, how="diagonal_relaxed") if out else pl.DataFrame(schema=_MINUTE_SCHEMA)

    def get_intraday_latest(self, symbols: list[str] | None = None, count: int = 3) -> pl.DataFrame:
        """全量分钟稳态增量轮: 每只标的最新 count 根 1m(symbols 缺省 = 全市场股票池)。

        股票池经 get_stock_list market='5' 枚举并 12h 缓存; 批量端点按
        kline_batch_size(count) 切块(最新根数少, 一批可到 100 只)。
        """
        client = self._get_client()
        targets = list(symbols) if symbols else []
        if not targets:
            targets = self._stock_universe()
        count = max(1, min(int(count), 30))
        batch = kline_batch_size(count)
        out: list[pl.DataFrame] = []
        failures = 0
        first_error = ""
        for i in range(0, len(targets), batch):
            chunk = targets[i : i + batch]
            try:
                raw_map = client.market_data(
                    chunk, period="1m", count=count, dividend_type="none",
                )
            except TdxLocalError as e:
                failures += 1
                first_error = first_error or str(e)
                logger.debug("TdxQuantLocal 增量轮批次失败(%d 只): %s", len(chunk), e)
                continue
            rows: list[dict] = []
            for code in chunk:
                raw = raw_map.get(code) or {}
                parsed = _minute_rows(code, raw, None, None)
                if parsed:
                    rows.extend(parsed)
                elif raw.get("Date"):
                    _warn_minute_unparsed(code, raw)
            if rows:
                out.append(pl.DataFrame(rows, schema=_MINUTE_SCHEMA))
            time.sleep(_MINUTE_INTERVAL_S)
        if failures:
            logger.warning(
                "TdxQuantLocal 增量轮: %d/%d 批失败 (首个错误: %s)",
                failures, math.ceil(len(targets) / batch), first_error,
            )
        return pl.concat(out, how="diagonal_relaxed") if out else pl.DataFrame(schema=_MINUTE_SCHEMA)

    # ---- 设置页试拉 ----
    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        if dataset in ("daily", "adj_factor"):
            syms = [s for s in (symbols or [])][:3] or ["000001.SZ"]
            try:
                if dataset == "daily":
                    df = self.get_daily(syms, datetime.now() - timedelta(days=30), datetime.now())
                else:
                    df = self.get_adj_factors(syms, datetime.now() - timedelta(days=365), datetime.now())
            except TdxLocalError as e:
                return {"provider": self.name, "dataset": dataset, "rows": 0, "error": str(e)}
            head = df.head(5).to_dicts()
            for row in head:  # date/datetime → ISO 字符串, 保证 JSON 可序列化
                for k, v in list(row.items()):
                    if isinstance(v, (date, datetime)):
                        row[k] = v.isoformat()
            return {"provider": self.name, "dataset": dataset, "rows": df.height,
                    "columns": df.columns, "preview": head}
        if dataset in ("minute", "full_minute"):
            syms = [s for s in (symbols or [])][:3] or ["600519.SH"]
            try:
                end = datetime.now()
                df = (self.get_intraday_batch(syms) if dataset == "full_minute"
                      else self.get_minute(syms, end - timedelta(days=3), end))
            except TdxLocalError as e:
                return {"provider": self.name, "dataset": dataset, "rows": 0, "error": str(e)}
            head = df.head(5).to_dicts()
            for row in head:
                for k, v in list(row.items()):
                    if isinstance(v, (date, datetime)):
                        row[k] = v.isoformat()
            return {"provider": self.name, "dataset": dataset, "rows": df.height,
                    "columns": df.columns, "preview": head}
        return {"provider": self.name, "dataset": dataset, "rows": 0,
                "error": f"tdxquantlocal 插件未接入 {dataset} 数据集(自动回退 TickFlow)"}


__all__ = [
    "TdxQuantLocalProvider",
    "availability",
    "endpoint_url",
]
