"""概念龙头 AI 分析 — 按情绪周期分阶段输出龙头/跟风/后排梯队。

数据来源复用 ConceptLeaderService.build 的同一口径:
- 当前 tab (总龙头/概念分组) 成分股的逐日单元格 (涨停类型 / 跌停 / 涨跌幅)
- 涨停次数、最高连板、5/10/20 日涨幅
- 大盘背景 (market_overview, 失败降级为空, 与轮动分析一致)

缓存约定:
- 结果按 (tab_key + 统计参数指纹) 落盘到 data/concept_leader_ai/<fp>.json
- window_end = 生成时的统计窗口结束日 (as_of), 作为新鲜度基线:
  窗口推进到新交易日后旧结果仍可展示, 由前端显示「重新分析」, 不自动重复调用 AI。
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 喂给 AI 的成分股上限 (按 tab 内原始排序截取, 控制 prompt 体积)
_MAX_STOCKS = 15


def _params_fingerprint(
    tab_key: str,
    window_days: int,
    recent_days: int,
    leader_days: int,
    top_n: int,
    mappings: list[Any],
    excluded_concepts: set[str],
    stock_mappings: list[Any] | None = None,
) -> str:
    """统计参数 + tab 的稳定指纹, 作为缓存文件名。"""
    payload = {
        "tab_key": tab_key,
        "window_days": window_days,
        "recent_days": recent_days,
        "leader_days": leader_days,
        "top_n": top_n,
        "mappings": [
            {
                "from": r.from_name,
                "to": r.to_name,
                "start_date": r.start_date.isoformat() if r.start_date else None,
                "end_date": r.end_date.isoformat() if r.end_date else None,
            }
            for r in mappings
        ],
        "excluded": sorted(excluded_concepts),
        "stock_mappings": [
            {
                "code": r.code,
                "to": r.to_name,
                "start_date": r.start_date.isoformat() if r.start_date else None,
                "end_date": r.end_date.isoformat() if r.end_date else None,
            }
            for r in (stock_mappings or [])
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]


def _cache_path(data_dir: Path, fingerprint: str) -> Path:
    return data_dir / "concept_leader_ai" / f"{fingerprint}.json"


def load_analysis(data_dir: Path, fingerprint: str) -> dict[str, Any] | None:
    """读取缓存的分析结果; 文件缺失/损坏返回 None。"""
    path = _cache_path(data_dir, fingerprint)
    if not path.exists():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("concept leader ai cache read failed: %s", exc)
        return None
    if not isinstance(record, dict) or not record.get("content"):
        return None
    return record


def save_analysis(data_dir: Path, fingerprint: str, record: dict[str, Any]) -> None:
    """原子写入缓存 (tmp + rename), 避免半截 JSON。"""
    path = _cache_path(data_dir, fingerprint)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# ================================================================
# 数据装配: 复用 concept_leader.build, 提取当前 tab 的逐日序列
# ================================================================

def _cell_token(cell: Any) -> str:
    """单日单元格 → 紧凑标记: 涨/一/T/跌 或 +x.x/-x.x 涨跌幅。"""
    if cell is None:
        return "·"
    if isinstance(cell, dict):
        t = str(cell.get("type") or "")
        if "跌停" in t:
            return "跌"
        if "一字" in t:
            return "一"
        if "T字" in t.lower():
            return "T"
        return "涨"
    if isinstance(cell, (int, float)):
        return f"{cell * 100:+.1f}"
    return "?"


def _fmt_ret(v: Any) -> str:
    if v is None:
        return "—"
    return f"{v * 100:+.1f}%"


def build_tab_payload(
    repo: Any,
    *,
    tab_key: str,
    window_days: int,
    recent_days: int,
    leader_days: int,
    top_n: int,
    mappings: list[Any],
    excluded_concepts: set[str],
    stock_mappings: list[Any] | None = None,
) -> dict[str, Any]:
    """构建分析 payload; 失败返回 {"error": ...}。"""
    from app.services.concept_leader import ConceptLeaderService

    svc = ConceptLeaderService(repo)
    as_of = svc.latest_date()
    if not as_of:
        return {"error": "无可用数据日期"}
    result = svc.build(
        as_of,
        window_days=window_days,
        leader_days=leader_days,
        top_n=top_n,
        mappings=mappings,
        excluded_concepts=excluded_concepts,
        stock_mappings=stock_mappings,
        recent_days=recent_days,
    )
    tab = next((t for t in result.get("tabs") or [] if t.get("key") == tab_key), None)
    if tab is None:
        return {"error": f"未找到分组 {tab_key}"}
    stocks_map = result.get("stocks") or {}
    days = result.get("trading_days") or []
    # 分组从概念首次出现日开始: 日期序列与涨停统计只取分组统计区间
    start_date = tab.get("start_date")
    start_idx = days.index(start_date) if start_date in days else 0
    tab_days = days[start_idx:]
    symbols = [s for s in (tab.get("symbols") or []) if s in stocks_map]
    if not symbols:
        return {"error": "该分组在统计窗口内暂无成分股"}

    picked = symbols[:_MAX_STOCKS]
    stock_lines: list[str] = []
    for sym in picked:
        stock = stocks_map[sym]
        name = stock.get("name") or sym
        code = stock.get("code") or sym.split(".")[0]
        rets = "/".join(
            _fmt_ret(stock.get(k)) for k in ("ret_5d", "ret_10d", "ret_20d")
        )
        cells = (stock.get("cells") or [])[start_idx:]
        limit_count = max_streak = cur = 0
        for cell in cells:
            if isinstance(cell, dict) and "跌停" not in str(cell.get("type") or ""):
                limit_count += 1
                cur += 1
                if cur > max_streak:
                    max_streak = cur
            else:
                cur = 0
        tokens = " ".join(
            f"{d[5:].replace('-', '')}{_cell_token(c)}"
            for d, c in zip(tab_days, cells, strict=False)
        )
        stock_lines.append(
            f"- {name}({code}) 涨停{limit_count}次 "
            f"最高连板{max_streak} "
            f"5/10/20日 {rets} :: {tokens}"
        )

    return {
        "tab_key": tab_key,
        "tab_label": tab.get("label") or tab_key,
        "tab_kind": tab.get("kind") or "concept",
        "as_of": result.get("as_of"),
        "window_start": tab_days[0] if tab_days else result.get("window_start"),
        "day_count": len(tab_days),
        "trading_days": tab_days,
        "total_symbols": len(symbols),
        "analyzed_symbols": len(picked),
        "stock_lines": stock_lines,
    }


# ================================================================
# Prompt
# ================================================================

def _build_system_prompt() -> str:
    return """你是用于整理涨停梯队与情绪周期数据的 AI 助手。严禁声称具有执业资质或真实从业经历。不得推荐具体证券、预测收益或提供个人买卖时机。请基于给定的逐日涨停/涨跌幅序列, 划分情绪周期阶段并还原各阶段的涨停梯队结构。仅凭日线标记无法判定封单强度、资金性质和消息面驱动, 需明确数据局限。请产出一份**客观、中立、不包含任何买卖或操作建议**的分析报告。

## 核心红线(务必遵守)

- **绝对不输出**"跟踪/规避/追高/低吸/观望/操作建议"等任何交易指令或倾向性措辞
- 你的角色是**客观陈述**各阶段的梯队结构与情绪特征
- 换成"一个中立财经记者能不能写出来"——能写就保留,不能写就删除

## 输出规范

用 **Markdown** 格式输出,严格遵循以下结构。不要输出任何 JSON 或代码块,直接输出 Markdown 正文。

### 1. 情绪周期划分
把统计窗口划分为若干情绪阶段(阶段数量与命名自定, 如 启动/发酵/高潮/分歧/退潮/修复), 每个阶段给出:
- 阶段名称与日期范围
- 一句特征判断(依据: 涨停家数变化、连板高度、梯队完整度)

### 2. 各阶段梯队
对**每一个**阶段分别输出:
- **龙头**: 1~3 只, 格式 `名称(代码)`, 附一句依据(如"3连板后分歧转一致""窗口内最高连板")
- **跟风**: 3~6 只, 同上简述
- **后排**: 其余活跃股, 简列 `名称(代码)` 即可
- 若某阶段梯队不清晰(无明显领涨结构), 直说"梯队不清晰"并说明原因, 不要硬凑

### 3. 周期演进总结
2~4 句概括整个窗口内情绪周期的演进脉络(如"启动→高潮→分歧退潮"的完整链条, 或"始终未形成梯队")。

### 4. ⚠️ 风险提示
列出数据层面的局限(如样本仅覆盖涨停口径、无法识别资金性质等)。末尾附一行:
"> ⚠️ 本内容由 AI 基于公开行情数据生成,仅客观陈述梯队与情绪特征,不构成任何投资建议或买卖指令。交易有风险,入市需谨慎。"

## 分析准则(务必遵守)

0. **只输出结论,不输出思考过程**:禁止复述你的分析步骤。直接给结论。
1. **数据说话**:每个判断引用具体日期/连板数/标记序列特征,严禁空泛套话。
2. **客观中立**:数据不支持的结论就直言"信号不足",不要硬凑。
3. **覆盖全阶段**:第 2 节必须对第 1 节划分的**每一个**阶段都给出梯队,不得遗漏。
4. **不输出操作指令**:不写"跟踪/规避/追高/低吸/观望"等任何交易指令。
5. **注意数据边界**:逐日标记只有涨停事实与涨跌幅,没有封单量、换手率、消息面;龙头/跟风/后排的划分是基于连板高度与涨停时序的结构推断,需注明这一局限。"""


def _build_market_block(overview: dict) -> str:
    indices = overview.get("indices") or []
    emo = overview.get("emotion") or {}
    lim = overview.get("limit") or {}
    amt = overview.get("amount") or {}

    idx_lines = []
    for idx in indices[:4]:
        name = idx.get("name") or idx.get("symbol") or "?"
        chg = idx.get("change_pct")
        idx_lines.append(f"{name} {chg:+.2f}%" if chg is not None else f"{name} —")
    idx_str = " / ".join(idx_lines) or "指数缺失"

    total_amount = (amt.get("total") or 0) / 1e8
    return (
        f"- 指数: {idx_str}\n"
        f"- 情绪: {emo.get('score', 50)} ({emo.get('label', '—')})\n"
        f"- 涨停/炸板/跌停: {lim.get('limit_up', 0)} / {lim.get('broken', 0)} / {lim.get('limit_down', 0)}"
        f"  (最高连板 {lim.get('max_boards', 0)})\n"
        f"- 两市成交额: {total_amount:.0f} 亿元"
    )


def _build_user_prompt(payload: dict[str, Any], overview: dict) -> str:
    days = payload.get("trading_days") or []
    date_axis = " ".join(d[5:].replace("-", "") for d in days)
    total = payload.get("total_symbols") or 0
    analyzed = payload.get("analyzed_symbols") or 0
    trunc = (
        f" (共 {total} 只, 按窗口内涨停次数排序仅取前 {analyzed} 只)"
        if total > analyzed
        else ""
    )
    parts = [
        f"# {payload['tab_label']} 涨停梯队 · 情绪周期分析",
        "",
        f"统计窗口: {payload.get('window_start')} ~ {payload.get('as_of')} "
        f"({payload.get('day_count')} 个交易日){trunc}",
        "",
        "## 大盘背景",
        _build_market_block(overview),
        "",
        "## 数据说明",
        "- 每只股票一行: `名称(代码) 涨停次数 最高连板 5/10/20日涨幅 :: 逐日标记`",
        "- 逐日标记为 `MMDD标记`, 空格分隔, 位置与下方日期轴一一对应",
        "- 标记含义: `涨`=涨停 `一`=一字涨停 `T`=T字涨停 `跌`=跌停; "
        "其余 `+x.x`/`-x.x` = 当日涨跌幅(%)",
        "- 5/10/20日涨幅为相对窗口末日的区间涨幅",
        "",
        f"日期轴: {date_axis}",
        "",
        "## 逐股日度序列",
        *payload["stock_lines"],
    ]
    return "\n".join(parts)


def _build_summary(payload: dict[str, Any]) -> str:
    return (
        f"{payload['tab_label']} · {payload.get('day_count')} 个交易日 · "
        f"{payload.get('analyzed_symbols')} 只成分股"
    )


# ================================================================
# 流式主入口 (NDJSON: meta / delta / error / done)
# ================================================================

async def analyze_stream(
    repo,
    *,
    tab_key: str,
    window_days: int,
    recent_days: int,
    leader_days: int,
    top_n: int,
    mappings: list[Any],
    excluded_concepts: set[str],
    stock_mappings: list[Any] | None = None,
    quote_service=None,
    depth_service=None,
) -> AsyncIterator[str]:
    """流式生成概念龙头梯队分析, yield NDJSON 事件字符串。

    成功完成后把全文写入本地缓存 (concept_leader_ai/<fp>.json),
    done 事件携带 window_end 供前端更新新鲜度基线。
    """
    from app.services.ai_provider import ai_configured, stream_ai_text
    from app.services.market_overview_builder import build_market_overview

    data_dir = Path(repo.store.data_dir)
    fingerprint = _params_fingerprint(
        tab_key, window_days, recent_days, leader_days, top_n, mappings,
        excluded_concepts, stock_mappings,
    )

    payload = build_tab_payload(
        repo,
        tab_key=tab_key,
        window_days=window_days,
        recent_days=recent_days,
        leader_days=leader_days,
        top_n=top_n,
        mappings=mappings,
        excluded_concepts=excluded_concepts,
        stock_mappings=stock_mappings,
    )
    if payload.get("error"):
        yield json.dumps({"type": "error", "message": payload["error"]}, ensure_ascii=False)
        return

    yield json.dumps(
        {
            "type": "meta",
            "tab_key": payload["tab_key"],
            "tab_label": payload["tab_label"],
            "as_of": payload.get("as_of"),
            "window_start": payload.get("window_start"),
            "day_count": payload.get("day_count"),
            "stock_count": payload.get("analyzed_symbols"),
            "summary": _build_summary(payload),
        },
        ensure_ascii=False,
    )

    if not ai_configured():
        yield json.dumps(
            {"type": "error", "message": "AI 未配置,请在「设置」页填写 API Key 与接口地址"},
            ensure_ascii=False,
        )
        return

    try:
        overview = build_market_overview(repo, quote_service, depth_service)
    except Exception as exc:  # noqa: BLE001
        logger.warning("concept leader ai: 大盘背景获取失败, 降级为空: %s", exc)
        overview = {}

    user_prompt = _build_user_prompt(payload, overview)
    content_parts: list[str] = []
    try:
        got_content = False
        async for delta in stream_ai_text(
            [
                {"role": "system", "content": _build_system_prompt()},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.5,
            max_tokens=None,
            prefer_final_answer=True,
        ):
            got_content = True
            content_parts.append(delta)
            yield json.dumps({"type": "delta", "content": delta}, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning("concept leader ai failed (%s)", type(exc).__name__)
        yield json.dumps(
            {"type": "error", "message": "AI 分析失败，请核对模型、密钥及连接设置"},
            ensure_ascii=False,
        )
        return

    if not got_content:
        logger.warning("concept leader ai ended with empty content")
        yield json.dumps(
            {"type": "error", "message": "AI 未返回正文(输出被截断), 请重试"},
            ensure_ascii=False,
        )
        return

    content = "".join(content_parts).strip()
    if content:
        save_analysis(
            data_dir,
            fingerprint,
            {
                "version": 1,
                "tab_key": payload["tab_key"],
                "tab_label": payload["tab_label"],
                "params": {
                    "window_days": window_days,
                    "recent_days": recent_days,
                    "leader_days": leader_days,
                    "top_n": top_n,
                },
                "window_end": payload.get("as_of"),
                "window_start": payload.get("window_start"),
                "day_count": payload.get("day_count"),
                "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "content": content,
            },
        )
    yield json.dumps(
        {"type": "done", "window_end": payload.get("as_of")}, ensure_ascii=False
    )
