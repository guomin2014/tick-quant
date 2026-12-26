"""TdxQuant 客户端 TQ HTTP 客户端 (POST <服务地址>/, 默认 192.168.3.223:27709)。

通达信客户端开启 TQ 支持后监听 HTTP 端口, method 为 tqcenter 函数名,
params 为关键字参数 dict, 响应 {"id":..,"result":{...}}, ErrorId != "0" 即失败。

实测约束 (2026-12, 参照官方 HTTP 文档与第三方实测):
  - get_market_data 的 stock_list 按约 100 只/页 (stock_page_size=100),
    一次请求最多返回 24000 条 K 线 → 本层自行切块, 不依赖服务端分页参数;
  - 数值字段全部是字符串, 由 provider 层统一 _to_float;
  - trust_env=False: 绕过系统代理, 否则 Clash/V2Ray 会劫持 localhost 请求。
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime

import httpx

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:17709"
BASE_URL_ENV = "TDXQUANT_LOCAL_URL"  # 环境变量覆盖 (部署在固定机器时用)
SECRETS_KEY = "tdxquantlocal_base_url"  # 设置页配置的地址存 secrets.json, 优先级高于 .env

_PAGE_STOCKS = 100            # 实测 stock_page_size≈100, 自行切块避免服务端分页
_MAX_BARS_PER_REQUEST = 24_000  # 实测单次响应上限 24000 根 (has_more 翻页), 各周期一致
_NO_COUNT_BATCH = 50          # count<=0 (区间模式) 无法预估根数, 保守切块
_UNIVERSE_TTL_S = 12 * 3600.0
_UNIVERSE_MARKET = "5"        # get_stock_list 分类码: 所有A股 (含北交所)


def kline_batch_size(count: int) -> int:
    """单次 get_market_data 请求的标的数上限 (页大小与 2.4 万根双约束取小)。

    provider 按同一粒度切块以对齐 on_chunk_done 进度; count<=0 区间模式
    根数不可预估, 保守 50 只/批。
    """
    if count and int(count) > 0:
        return max(1, min(_PAGE_STOCKS, _MAX_BARS_PER_REQUEST // int(count)))
    return _NO_COUNT_BATCH


class TdxLocalError(Exception):
    """接口返回错误或协议异常 (ErrorId != 0 / 非 JSON / HTTP 错误)。"""


class TdxLocalUnavailableError(TdxLocalError):
    """本地客户端未开启/不可达 (连接拒绝、超时) — availability 据此灰显。"""


def resolve_base_url() -> str:
    """生效服务地址: secrets.json (设置页配置) > 环境变量 > 默认值。"""
    from app import secrets_store

    return (
        secrets_store.load().get(SECRETS_KEY)
        or os.environ.get(BASE_URL_ENV)
        or DEFAULT_BASE_URL
    ).rstrip("/")


class TdxLocalClient:
    """本地 HTTP 桥接薄封装: call/股票池/批量K线/除权事件。"""

    def __init__(self, base_url: str | None = None, timeout: float = 30.0) -> None:
        url = (base_url or resolve_base_url()).strip()
        if url and "://" not in url:
            url = f"http://{url}"  # 兼容 "ip:port" 简写
        self.base_url = url.rstrip("/")
        self.base_url = url
        # trust_env=False: 系统代理会劫持 localhost (实测 502), 必须直连
        self._http = httpx.Client(base_url=url, trust_env=False, timeout=timeout)

    def close(self) -> None:
        self._http.close()

    def _call(self, method: str, **params) -> dict:
        """POST 一次调用, 返回 result dict; ErrorId != "0" 抛 TdxLocalError。"""
        body = {
            "id": 1,
            "method": method,
            "params": {k: v for k, v in params.items() if v is not None},
        }
        try:
            # logger.info(f"POST {self.base_url} {body}")
            resp = self._http.post("/", json=body)
            resp.raise_for_status()
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            raise TdxLocalUnavailableError(
                f"无法连接通达信本地服务 {self.base_url}: {e}"
            ) from e
        except httpx.HTTPError as e:
            raise TdxLocalError(f"{method} HTTP 请求失败: {e}") from e
        try:
            payload = resp.json()
            # logger.info(f"{method} 响应: {payload}")
        except ValueError as e:
            raise TdxLocalError(f"{method} 返回非 JSON: {resp.text[:200]}") from e
        result = payload.get("result")
        if not isinstance(result, dict):
            raise TdxLocalError(f"{method} 响应缺少 result: {str(payload)[:200]}")
        if str(result.get("ErrorId", "0")) != "0":
            raise TdxLocalError(
                f"{method}: {result.get('Error') or result.get('ErrorId') or '未知错误'}"
            )
        return result

    # ---- 探活 / 股票池 ----
    def ping(self) -> None:
        """轻量连通性探测 (availability 用): get_stock_list 是键值接口不分页。"""
        self._call("get_stock_list", market=_UNIVERSE_MARKET, list_type=0)

    def stock_universe(self) -> list[str]:
        """全 A 股票池 (get_stock_list market='5' list_type=0 → result.Value 代码列表)。"""
        result = self._call("get_stock_list", market=_UNIVERSE_MARKET, list_type=0)
        value = result.get("Value")
        codes = [c for c in (value if isinstance(value, list) else [])
                 if isinstance(c, str) and c]
        if not codes:
            raise TdxLocalError("get_stock_list 返回空代码列表")
        return codes

    # ---- K 线 ----
    def market_data(
        self,
        stock_list: list[str],
        period: str,
        count: int = -1,
        end_time: str = "",
        dividend_type: str = "none",
        field_list: list[str] | None = None,
    ) -> dict[str, dict]:
        """批量 K 线 → {code: 原始列式 dict(Date/Open/…/Time 各为等长 list)}。

        自动按「约 100 只/页」与「单次 2.4 万根」双上限切块; count<=0 区间模式
        根数不可预估, 保守 50 只/批。fill_data=False: 多标的批量时避免服务端
        向后填充制造无成交占位行(停牌语义由 provider 按空值剔除)。
        """
        codes = [c for c in dict.fromkeys(stock_list) if c]
        if not codes:
            return {}
        batch = kline_batch_size(count)
        out: dict[str, dict] = {}
        for i in range(0, len(codes), batch):
            chunk = codes[i : i + batch]
            result = self._call(
                "get_market_data",
                stock_list=chunk,
                period=period,
                count=count,
                end_time=end_time or None,
                dividend_type=dividend_type,
                field_list=field_list or None,
                fill_data=False,
            )
            value = result.get("Value")
            if isinstance(value, dict):
                for code in chunk:
                    sv = value.get(code)
                    if isinstance(sv, dict):
                        out[code] = sv
            # 自行切块后不应触发服务端分页; 触发说明页大小假设失效, 告警不静默丢股
            if result.get("has_more"):
                logger.warning(
                    "get_market_data %s has_more=true (chunk=%d只), 可能存在未返回标的",
                    period, len(chunk),
                )
        return out

    # ---- 除权事件 ----
    def divid_factors(
        self, code: str, start_d: date | None = None, end_d: date | None = None
    ) -> list[dict]:
        """单标的分红送配事件 → [{Date, Type, Bonus, AllotPrice, ShareBonus, Allotment}]。

        响应结构 {Date:[...], Type:[...], Value:[[bonus,allotprice,sharebonus,allotment],...]},
        金额/比例均为每 10 股口径 (与 tdxaidata get_cw_data 同形, provider 层 ÷10 转每股)。
        """
        result = self._call(
            "get_divid_factors",
            stock_code=code,
            start_time=f"{start_d:%Y%m%d}" if start_d else None,
            end_time=f"{end_d:%Y%m%d}" if end_d else None,
        )
        dates = result.get("Date") or []
        types = result.get("Type") or []
        values = result.get("Value") or []
        out: list[dict] = []
        for i, d in enumerate(dates):
            v = values[i] if i < len(values) and isinstance(values[i], list) else []
            padded = list(v) + [0] * max(0, 4 - len(v))
            out.append({
                "Date": str(d),
                "Type": types[i] if i < len(types) else "",
                "Bonus": padded[0],
                "AllotPrice": padded[1],
                "ShareBonus": padded[2],
                "Allotment": padded[3],
            })
        return out


def end_param(dt: datetime | date) -> str:
    """end_time 入参格式: 日K 'YYYYMMDD'; 分钟K 'YYYYMMDDHHMMSS'。"""
    if isinstance(dt, datetime):
        return f"{dt:%Y%m%d%H%M%S}"
    return f"{dt:%Y%m%d}"


__all__ = [
    "BASE_URL_ENV",
    "DEFAULT_BASE_URL",
    "SECRETS_KEY",
    "TdxLocalClient",
    "TdxLocalError",
    "TdxLocalUnavailableError",
    "end_param",
    "kline_batch_size",
    "resolve_base_url",
]
