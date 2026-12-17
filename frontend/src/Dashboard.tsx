import { useCallback, useEffect, useRef, useState } from 'react'
import { assertReportPath, reportQuery } from './ReportDates'
import type { ReportDateScope } from './ReportDates'
import { formatNumber, formatTime, sessionPath, useResource, useAnalysisStream, apiResponse, api } from './api'
import { AnalysisProgress } from './Progress'
import type { Overview } from './api'
import { Groups } from './Groups'
import { ReportConfig } from './ReportConfig'
import { ViewPanel } from './ViewPanel'
import { AdmissionReport } from './AdmissionReport'

export type ReportStyle = 'default' | 'compact'
type DashboardProps = { id: string; disabled: boolean; view: string; reportStyle: ReportStyle; reportDates: ReportDateScope }

export function Dashboard({ id, disabled, view, reportStyle, reportDates }: DashboardProps) {
  const [revision, setRevision] = useState(0)
  const { data, error, loading } = useResource<Overview>(sessionPath(id), revision)
  if (loading) return <div className="panel loading-state" role="status">正在读取会话统计…</div>
  if (error) return <div className="banner error" role="alert">{error} <button disabled={disabled} onClick={() => setRevision((value) => value + 1)}>重试</button></div>
  if (!data) return null
  return <Analysis data={data} disabled={disabled} view={view} reportStyle={reportStyle} reportDates={reportDates} />
}

function Analysis({ data, disabled, view, reportStyle, reportDates }: { data: Overview; disabled: boolean; view: string; reportStyle: ReportStyle; reportDates: ReportDateScope }) {
  const [reportTab, setReportTab] = useState('groups')
  const [reportRevision, setReportRevision] = useState(0)
  const [segment, setSegment] = useState(data.segments[0]?.segment ?? 0)
  const isQnx = data.summary.source_format === 'qnx'
  return <>
    <ViewPanel active={view === 'analysis'}>
      <InteractiveReport key={data.id} id={data.id} name={data.name} segments={data.segments} disabled={disabled} reportStyle={isQnx ? 'default' : reportStyle} isQnx={isQnx} reportDates={reportDates} />
      <details className="panel diagnostics">
        <summary>日志质量与来源</summary>
        <p className="muted">{formatNumber(data.summary.cycles, 0)} 个{isQnx ? '时间点' : '周期'} · {data.summary.segments} 个时间段 · {formatTime(data.summary.first_ts)} → {formatTime(data.summary.last_ts)}</p>
        <div className="quality-row"><span>解析异常 <b>{data.summary.errors}</b></span><span>未知行 <b>{data.summary.unknown}</b></span>{!isQnx && <span>孤立周期 <b>{data.summary.orphan_cycles}</b></span>}</div>
        <details><summary>来源文件（{data.summary.files.length}）</summary><ul>{data.summary.files.map((file, index) => <li key={index}>{file}</li>)}</ul></details>
        <details><summary>解析异常明细（{data.summary.issues.length}）</summary><ul className="log-list">{data.summary.issues.map((item, index) => <li key={index}><strong>{item.source} : {item.line}</strong><span>{item.message}</span></li>)}</ul></details>
        <details><summary>日志事件（{data.summary.events.length}）</summary><ul className="log-list">{data.summary.events.map((item, index) => <li key={index}><strong>{item.source} : {item.line} · {formatTime(item.ts)}</strong><span>{item.message}</span></li>)}</ul></details>
      </details>
    </ViewPanel>
    {isQnx ? <ViewPanel active={view === 'report'}><p className="banner info">QNX 使用静态 SVG 报告，可在顶部下载 HTML；不支持图表缩放、组合图、Android 准入报告、进程组与人工分析配置。保留原单位；CPU 已是 8 核均值，不再除核数；DDR 为平台口径，模块间仅粗时间对齐。</p></ViewPanel> : <ViewPanel active={view === 'report'}>
      <p className="banner info">应用内性能分析与离线导出使用同一份报告。下方人工配置与进程组仅用于独立分析，不写入报告；下载不会保存或丢弃草稿。</p>
      <nav className="section-tabs" aria-label="分析配置分区">
        {[{ id: 'groups', label: '进程组分析设置' }, { id: 'content', label: '人工分析配置' }].map((item) => (
          <button key={item.id} aria-pressed={reportTab === item.id} className={reportTab === item.id ? 'active' : ''} onClick={() => setReportTab(item.id)}>{item.label}</button>
        ))}
      </nav>
      <ViewPanel active={view === 'report' && reportTab === 'groups'}>
        <Groups sourceFormat={data.summary.source_format} id={data.id} segment={segment} onSegment={setSegment} disabled={disabled} settingsRevision={reportRevision} merged={Boolean(data.summary.merge_sources?.length)} />
      </ViewPanel>
      <ViewPanel active={view === 'report' && reportTab === 'content'}>
        <ReportConfig id={data.id} disabled={disabled} onSaved={() => setReportRevision((value) => value + 1)} />
      </ViewPanel>
    </ViewPanel>}
  </>
}

async function loadReport(path: string, signal: AbortSignal, expected: string): Promise<string> {
  // Never send the session token to an external or differently scoped report URL.
  signal.throwIfAborted()
  assertReportPath(path, expected)
  const response = await apiResponse(path, { signal, redirect: 'error' })
  if (response.headers.get('content-type')?.split(';')[0]?.trim() !== 'text/html') {
    throw new Error('本地服务返回了无效报告格式，请重试。')
  }
  // Do not convert the document to text/JSON or pass it through React srcDoc.
  const blob = await response.blob()
  signal.throwIfAborted()
  if (!blob.size) throw new Error('本地服务返回了空报告，请重试。')
  return URL.createObjectURL(blob)
}

function releaseReport(url: string) {
  URL.revokeObjectURL(url)
}

function InteractiveReport({ id, name, segments, disabled, reportStyle, isQnx, reportDates }: { id: string; name: string; segments: Overview['segments']; disabled: boolean; reportStyle: ReportStyle; isQnx: boolean; reportDates: ReportDateScope }) {
  const [revision, setRevision] = useState(0)
  const [expanded, setExpanded] = useState(false)
  const frameRef = useRef<HTMLIFrameElement>(null)
  const query = reportDates.canGenerate ? reportQuery(reportStyle, reportDates.data?.dates.length ? reportDates.selected : undefined) : ''
  const expected = `${sessionPath(id)}/report${query}`
  const resolve = useCallback((path: string, signal: AbortSignal) => loadReport(path, signal, expected), [expected])
  const result = useAnalysisStream<string>(reportDates.canGenerate ? `${sessionPath(id)}/report/stream${query}` : null, revision, resolve, releaseReport)
  useEffect(() => {
    if (!expanded) return
    const close = (event: KeyboardEvent) => { if (event.key === 'Escape') setExpanded(false) }
    window.addEventListener('keydown', close)
    return () => window.removeEventListener('keydown', close)
  }, [expanded])
  // When toggling fullscreen the CSS class changes the iframe size, but the
  // iframe may not fire a native resize for that. Notify the report so its
  // charts can re-fit after the new layout settles.
  useEffect(() => {
    if (!result.data) return
    const notify = () => frameRef.current?.contentWindow?.postMessage({ type: 'report-resize' }, '*')
    const raf = requestAnimationFrame(() => requestAnimationFrame(notify))
    return () => cancelAnimationFrame(raf)
  }, [expanded, result.data])
  useEffect(() => {
    function handleMessage(event: MessageEvent) {
      if (event.source !== frameRef.current?.contentWindow) return
      if (!event.data || event.data.type !== 'session-note-save') return
      const note = typeof event.data.note === 'string' ? event.data.note : ''
      if (note.length > 4000) {
        frameRef.current?.contentWindow?.postMessage({ type: 'session-note-error', error: '备注超过 4000 字限制' }, '*')
        return
      }
      void api<{ note: string }>(`${sessionPath(id)}/note`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ note }),
      }).then(
        () => frameRef.current?.contentWindow?.postMessage({ type: 'session-note-saved', note }, '*'),
        () => frameRef.current?.contentWindow?.postMessage({ type: 'session-note-error', error: '保存失败，请重试' }, '*'),
      )
    }
    window.addEventListener('message', handleMessage)
    return () => window.removeEventListener('message', handleMessage)
  }, [id])
  function reload() {
    if (!window.confirm(isQnx ? '确认重新加载 QNX 静态分析报告？' : '重新加载将清空报告内的搜索、曲线选择与合并结果，是否继续？')) return
    setRevision((value) => value + 1)
  }
  return <section className={`analysis-report${expanded ? ' analysis-report-expanded' : ''}`} aria-label={isQnx ? 'QNX 静态性能分析' : '交互性能分析'}>
    <div className="analysis-report-toolbar">
      <div><strong>{isQnx ? 'QNX 静态性能分析 · SVG 报告' : `交互性能分析 · ${reportStyle === 'compact' ? '简洁组合图' : '原版完整报告'}`}</strong><p>与导出报告一致 · 分析成功后自动缓存到本机，下次打开直接读取</p></div>
      <div className="actions">
        {!isQnx && <AdmissionReport id={id} name={name} segments={segments} disabled={disabled} reportDates={reportDates} />}
        <button disabled={disabled || result.loading || !reportDates.canGenerate} onClick={reload}>重新加载</button>
        {result.loading && <button onClick={result.cancel}>取消分析</button>}
        <button aria-pressed={expanded} onClick={() => setExpanded((value) => !value)}>{expanded ? '退出大屏' : '大屏查看'}</button>
      </div>
    </div>
    {result.loading && <AnalysisProgress progress={result.progress} elapsed={result.elapsed} report />}
    {result.cancelled && <div className="banner info" role="status">分析已取消 · 已用时 {result.elapsed} 秒<button disabled={disabled} onClick={() => setRevision((value) => value + 1)}>重试</button></div>}
    {result.error && <div className="banner error" role="alert">{result.error} · 已用时 {result.elapsed} 秒<button disabled={disabled} onClick={() => setRevision((value) => value + 1)}>重试</button></div>}
    {/* 保留报告自身 CSP；不授予同源、弹窗、下载或顶层导航权限。 */}
    {result.data && <iframe key={result.key} ref={frameRef} className="analysis-report-frame" title={`${name} · 性能分析`} sandbox="allow-scripts" referrerPolicy="no-referrer" src={result.data} />}
    <p className="analysis-report-note">{result.data && `分析报告已就绪 · 已用时 ${result.elapsed} 秒。`}{isQnx ? '静态 SVG，不支持缩放；原单位保留，CPU 已是 8 核均值，不再除核数，DDR按平台口径，模块间粗时间对齐；未采集保持缺失。' : '图表缩放不改变全量统计；未采集保持缺失。'}大屏模式可用顶部按钮或 Esc 退出。</p>
  </section>
}

// 报告文档在独立沙箱内运行，不向应用 DOM 注入日志或报告脚本。