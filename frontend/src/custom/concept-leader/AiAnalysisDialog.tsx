import { useCallback, useEffect, useRef, useState } from 'react'
import { AlertCircle, RefreshCw, Sparkles, X } from 'lucide-react'
import {
  api,
  friendlyStreamError,
  type ConceptLeaderMappingRule,
  type ConceptLeaderStockMappingRule,
  type ConceptLeaderTab,
} from '@/lib/api'
import { MarkdownRenderer } from '@/components/financials/MarkdownRenderer'
import { Modal } from '@/components/Modal'
import { cn } from '@/lib/cn'

interface Props {
  tab: ConceptLeaderTab
  /** 与页面查询完全一致的统计参数 (已 sanitize / 仅含有效映射) */
  params: {
    windowDays: number
    recentDays: number
    leaderDays: number
    topN: number
    mappings: ConceptLeaderMappingRule[]
    excludedConcepts: string[]
    stockMappings?: ConceptLeaderStockMappingRule[]
  }
  /** 当前统计窗口结束日 (data.as_of), 与缓存 window_end 比较判断是否过期 */
  asOf: string
  onClose: () => void
}

interface CacheMeta {
  windowEnd: string | null
  generatedAt: string | null
}

/**
 * 概念龙头 AI 分析弹窗。
 * 打开时先读本地缓存: 命中直接展示; 未命中才发起 NDJSON 流式分析。
 * 缓存以统计窗口结束日为基线 —— 当前 as_of 晚于 window_end 时显示「重新分析」。
 */
export function AiAnalysisDialog({ tab, params, asOf, onClose }: Props) {
  const [content, setContent] = useState('')
  const [analyzing, setAnalyzing] = useState(false)
  const [error, setError] = useState('')
  const [cacheMeta, setCacheMeta] = useState<CacheMeta | null>(null)
  const [summary, setSummary] = useState('')
  const [elapsed, setElapsed] = useState(0)
  const scrollRef = useRef<HTMLDivElement>(null)
  const startedAtRef = useRef(0)

  const requestParams = useCallback(() => ({
    tabKey: tab.key,
    windowDays: params.windowDays,
    recentDays: params.recentDays,
    leaderDays: params.leaderDays,
    topN: params.topN,
    mappings: params.mappings,
    excludedConcepts: params.excludedConcepts,
    stockMappings: params.stockMappings,
  }), [tab.key, params])

  const runAnalysis = useCallback(async () => {
    setAnalyzing(true)
    setError('')
    setContent('')
    setSummary('')
    setElapsed(0)
    startedAtRef.current = Date.now()
    try {
      for await (const ev of api.conceptLeaderAiAnalyzeStream(requestParams())) {
        if (ev.type === 'meta') setSummary(ev.summary ?? '')
        else if (ev.type === 'delta') setContent(c => c + (ev.content ?? ''))
        else if (ev.type === 'error') setError(ev.message ?? '未知错误')
        else if (ev.type === 'done' && ev.window_end) {
          setCacheMeta({
            windowEnd: ev.window_end ?? null,
            generatedAt: new Date().toISOString(),
          })
        }
        // ping: 心跳, 忽略
      }
    } catch (e) {
      setError(friendlyStreamError(e instanceof Error ? e.message : String(e)))
    } finally {
      setAnalyzing(false)
    }
  }, [requestParams])

  // 挂载时先查缓存: 命中展示缓存并按 as_of 判断是否过期; 未命中自动发起分析
  useEffect(() => {
    let cancelled = false
    ;(async () => {
      try {
        const res = await api.conceptLeaderAiGet(requestParams())
        if (cancelled) return
        if (res.found && res.content) {
          setContent(res.content)
          setCacheMeta({
            windowEnd: res.window_end ?? null,
            generatedAt: res.generated_at ?? null,
          })
        } else {
          void runAnalysis()
        }
      } catch {
        if (!cancelled) void runAnalysis()
      }
    })()
    return () => { cancelled = true }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // 分析中: 每秒刷新已用时长
  useEffect(() => {
    if (!analyzing) return
    const timer = window.setInterval(() => {
      setElapsed(Math.floor((Date.now() - startedAtRef.current) / 1000))
    }, 1000)
    return () => window.clearInterval(timer)
  }, [analyzing])

  // 流式生成中自动滚到底部
  useEffect(() => {
    if (!analyzing) return
    const el = scrollRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [content, analyzing])

  const windowEnd = cacheMeta?.windowEnd ?? null
  const stale = Boolean(windowEnd && asOf && asOf > windowEnd)
  const generatedAt = cacheMeta?.generatedAt
    ? new Date(cacheMeta.generatedAt).toLocaleString('zh-CN', { hour12: false })
    : null

  return (
    <Modal
      onClose={onClose}
      labelledBy="concept-leader-ai-title"
      overlayClassName="fixed inset-0 z-50 flex items-center justify-center bg-black/50"
      panelClassName="w-[92vw] max-w-[900px] h-[85vh] bg-surface border border-border rounded-card shadow-xl flex flex-col"
    >
      {/* 标题栏 */}
      <div className="flex items-center justify-between px-4 py-2.5 border-b border-border shrink-0">
        <div className="flex items-center gap-2 min-w-0">
          <Sparkles className={cn('h-4 w-4 text-accent shrink-0', analyzing && 'animate-pulse')} />
          <span id="concept-leader-ai-title" className="text-sm font-medium text-foreground truncate">
            AI分析 · {tab.label}
          </span>
          {summary && (
            <span className="text-[11px] text-accent/80 truncate">{summary}</span>
          )}
          {windowEnd && (
            <span className="text-[11px] text-muted shrink-0">
              窗口截至 {windowEnd}
              {generatedAt && ` · 生成于 ${generatedAt}`}
            </span>
          )}
          {stale && (
            <span className="rounded-full bg-amber-400/15 px-2 py-0.5 text-[10px] font-medium text-amber-400 shrink-0">
              数据已更新
            </span>
          )}
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {stale && !analyzing && (
            <button
              onClick={() => void runAnalysis()}
              className="inline-flex items-center gap-1 px-2 py-1 rounded-btn text-[11px] bg-accent/10 text-accent border border-accent/30 hover:bg-accent/20 transition-colors cursor-pointer"
            >
              <RefreshCw className="h-3 w-3" />重新分析
            </button>
          )}
          <button aria-label="关闭" onClick={onClose} className="p-1 rounded hover:bg-elevated transition-colors cursor-pointer">
            <X className="h-4 w-4 text-muted" />
          </button>
        </div>
      </div>

      {/* 内容区 */}
      <div ref={scrollRef} className="flex-1 min-h-0 overflow-auto">
        {analyzing && (
          <div className="sticky top-0 z-10 flex items-center gap-2 border-b border-border/60 bg-surface/95 px-4 py-1.5 backdrop-blur">
            <span className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-accent" />
            <span className="text-[11px] text-muted">
              {content ? 'AI 正在生成分析报告…' : '正在请求 AI 分析，等待模型响应…'}
              {elapsed > 0 && `（已用时 ${elapsed}s）`}
            </span>
            {content && (
              <span className="ml-auto text-[10px] text-muted/60">{content.length} 字</span>
            )}
          </div>
        )}
        {error ? (
          <div className="flex items-center gap-2 px-4 py-4 text-[11px] text-danger">
            <AlertCircle className="h-3.5 w-3.5 shrink-0" />
            <span>{error}</span>
            <button
              onClick={() => void runAnalysis()}
              className="ml-auto text-accent hover:underline shrink-0 cursor-pointer"
            >重试</button>
          </div>
        ) : content || analyzing ? (
          <div className="px-4 py-3 text-[12px] leading-relaxed">
            <MarkdownRenderer content={content} />
            {analyzing && (
              <span className="inline-block w-1.5 h-3.5 bg-accent animate-pulse align-middle ml-0.5" />
            )}
          </div>
        ) : (
          <div className="flex items-center justify-center py-16">
            <div className="w-5 h-5 border-2 border-accent/30 border-t-accent rounded-full animate-spin" />
          </div>
        )}
      </div>

      {/* 底部说明 */}
      <div className="px-4 py-1.5 border-t border-border shrink-0">
        <span className="text-[10px] text-muted">
          按情绪周期分阶段的龙头/跟风/后排梯队分析 · 结果缓存在本地, 窗口推进后可手动重新分析
        </span>
      </div>
    </Modal>
  )
}
