"""Reference-inspired light report, sharing the original full-sample statistics."""
import base64
import hashlib

from perf_report_ui import (
    ASSETS, JS as BASE_JS, esc, grid, metric, number, prepare_display,
    report_data_scripts, integer, pid_label, time_label, pid_monitor,
)

CSS = (ASSETS / "report_compact.css").read_text(encoding="utf-8")
JS = (ASSETS / "report_compact.js").read_text(encoding="utf-8") + "\n;\n" + BASE_JS
REPORT_CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-" +
              base64.b64encode(hashlib.sha256(JS.encode("utf-8")).digest()).decode("ascii") +
              "'; base-uri 'none'; form-action 'none'")
CACHE_VERSION = "7:" + hashlib.sha256((CSS + "\0" + JS + "\0" + REPORT_CSP).encode()).hexdigest()


def chart(system, role, title):
    return '<div class="chart" id="' + esc(system["id"] + '-' + role) + '" data-chart="' + esc(role) + '" role="img" aria-label="' + esc(title) + '"></div>'


def segment_html(data, system):
    top_cycles = data["session"].get("summary", {}).get("source_format") == "top"
    chart_note = ("横轴显示小时:分钟:秒（本机时间，按原始周期等距），悬浮时间显示至秒并附周期。同秒连续周期不断线；时间倒退、重复或缺失周期、无效字段、PID变化处断线。"
                  if top_cycles else "每秒采集即可逐秒查看；时间异常、缺失周期处断线。")
    sample_note = "当前精确周期（附原始时间）" if top_cycles else "当前时刻"
    merged = system["segment"] is None
    processes = data["processes"] if merged else [p for p in data["processes"] if p["segment"] == system["segment"]]
    module_by_name = {}
    for item in data.get("required", []):
        module_by_name.setdefault(item["name"], item["module"])
    out = ['<section class="segment" id="' + esc(system["id"]) + '"><p>' + esc(time_label(system, data.get("merged_times"))) + '</p>']
    out.append('<section class="panel"><h2>总览 · 整机 CPU 与内存</h2><div class="cards">')
    out.append('<div class="card"><span>采样周期</span><strong>' + esc(integer(system["cycles"])) + '</strong></div>')
    for field, label, unit in (("cpu_total", "CPU", "%"), ("mem_used_mb", "已用内存", "MB")):
        for key, title in (("avg", "均值"), ("max", "峰值"), ("p95", "P95"), ("p99", "P99")):
            out.append('<div class="card"><span>' + label + ' ' + title + '</span><strong>' + esc(number(metric(system, field, key))) + '<small> ' + unit + '</small></strong></div>')
    out.append('</div><p class="note">CPU 单核满载 100%，整机可超过 100%；统计为全量有效样本，缺失不补零。保留全部采样点，' + chart_note + '可拖动底部滑块缩放；滚轮用于页面滚动。</p><div class="charts">')
    out.append(chart(system, "system-cpu", "整机 CPU") + chart(system, "memory", "整机已用内存") + '</div></section>')
    for role, title in (("combined-cpu", "CPU"), ("combined-memory", "内存")):
        out.append('<section class="panel"><h2>组合图 · 整机 vs 各进程 ' + title + '</h2><p class="note">仅按方括号名称过滤内核进程；其他已采集进程均保留。默认整机与本指标均值前 15 个进程，各曲线独立展示，不叠加求和。进程 RSS 不等于整机已用内存。整机固定保留；悬浮窗仅显示' + sample_note + '整机及已选进程的有效值，按数值降序，无数据不展示。点击“全屏查看”放大，按 Esc 或退出按钮恢复，保留选择和缩放。</p>')
        out.append('<div class="combination" data-role="' + role + '"><div class="legend-controls js-only"></div>' + chart(system, role, title + '组合图') + '</div></section>')
    out.append('<section class="panel"><h2>进程详情 · 点击查看折线图</h2><p class="note">点击行或按 Enter / 空格查看详情，点击表头排序。CPU、内存均使用全部有效观察周期（含有效零值），与标准报告的关注进程、全进程及排行榜口径一致，各字段缺失值独立排除、不补零；同段同名进程按周期合计，不跨段合并。内存逐观察周期将 RSS 按 1024 KB = 1 MB 换算并舍入后统计。</p>')
    headers = ["进程", "PID", "CPU有效周期", "CPU均值 %", "CPU峰值 %", "CPU P95 %", "CPU P99 %", "内存有效周期", "内存均值 MB", "内存峰值 MB", "内存 P95 MB", "内存 P99 MB"]
    rows = [[p["name"], pid_label(p), metric(p, "cpu1c", "count"),
             *[metric(p, "cpu1c", k) for k in ("avg", "max", "p95", "p99")],
             metric(p, "rss_mb", "count"),
             *[metric(p, "rss_mb", k) for k in ("avg", "max", "p95", "p99")]] for p in processes]
    out.append('<div class="process-detail" tabindex="-1"><h3 class="detail-title" aria-live="polite">请选择一个进程</h3><div class="charts">' + chart(system, "detail-cpu", "进程 CPU 及 P95/P99") + chart(system, "detail-memory", "进程内存及 P95/P99") + '</div></div>')
    out.append(grid(headers, rows, [p["id"] for p in processes], True, "compact-processes", search_terms=[', '.join(map(str, p["pids"])) for p in processes]))
    out.append('</section>')
    out.append(pid_monitor(processes, merged, module_by_name=module_by_name))
    out.append('</section>')
    return ''.join(out)


def _merged_compact_processes(data):
    """Merge same-name processes across segments for compact display.

    chart_samples are already offset; merge them, recompute metrics from
    cpu1c/rss_kb values, and combine pids/pid_path/coverage.
    """
    from perf_report_ui import display_statistics
    from perf_metrics import scale_metric
    groups = {}
    order = []
    for p in data["processes"]:
        if p["name"] not in groups:
            groups[p["name"]] = []
            order.append(p["name"])
        groups[p["name"]].append(p)
    merged = []
    id_map = {}
    for idx, name in enumerate(order):
        members = groups[name]
        merged_id = "mp" + str(idx)
        for m in members:
            id_map[m["id"]] = merged_id
        if len(members) == 1:
            p = members[0]
            mp = dict(p)
            mp["id"] = merged_id
            mp["segment"] = None
            mp["merged_process"] = True
            merged.append(mp)
            continue
        # Multi-segment merge: combine chart_samples (already offset).
        chart_samples = []
        all_pids = set()
        pid_path = []
        p_records = dp_records = 0
        coverage_cycles = observed_cycles = p_cycles = 0
        active_cycles = 0
        for p in members:
            chart_samples.extend(p.get("chart_samples", []))
            all_pids.update(p.get("pids", []))
            pid_path.extend(p.get("pid_path", []))
            p_records += p.get("p_records", 0)
            dp_records += p.get("dp_records", 0)
            cov = p.get("coverage", {})
            coverage_cycles += cov.get("cycles", 0)
            observed_cycles += cov.get("observed_cycles", 0)
            p_cycles += cov.get("p_cycles", 0)
            active_cycles += p.get("active", {}).get("cycles", 0)
        chart_samples.sort(key=lambda row: (row[0] is None, row[0] if row[0] is not None else 0))
        pid_path.sort(key=lambda e: (e.get("cycle") is None, e.get("cycle") or 0))
        # Recompute metrics from merged chart_samples (cycle, ts, cpu1c, rss_kb[, pids]).
        metrics = {
            "cpu1c": dict(display_statistics(row[2] for row in chart_samples), label="CPU"),
        }
        display_metrics = {
            "rss_mb": dict(
                display_statistics(scale_metric(row[3], 1, 1024) for row in chart_samples),
                label="驻留内存 RSS", unit="MB"),
        }
        mp = dict(
            id=merged_id, segment=None, name=name, merged_process=True,
            required_rows=[], pids=sorted(all_pids, key=lambda pid: (pid is None, pid or 0)),
            pid_path=pid_path, pid_changes=max(0, len(pid_path) - 1),
            p_records=p_records, dp_records=dp_records, dp_only=p_records == 0,
            chart_samples=chart_samples, metrics=metrics, display_metrics=display_metrics,
            coverage=dict(
                cycles=coverage_cycles, observed_cycles=observed_cycles,
                p_cycles=p_cycles, missing_cycles=coverage_cycles - observed_cycles,
                missing_p_cycles=coverage_cycles - p_cycles,
                observed_percent=scale_metric(observed_cycles, 100, coverage_cycles),
                p_percent=scale_metric(p_cycles, 100, coverage_cycles)),
            active=dict(
                condition="valid merged cpu1c > 0", cycles=active_cycles,
                percent_of_segment=scale_metric(active_cycles, 100, coverage_cycles),
                note="仅完整有效单核 CPU > 0 的观察周期"),
            series=dict(points=[]))
        merged.append(mp)
    return merged, id_map


def merged_session_html(data):
    """Build a single virtual system merging all segments for compact display."""
    systems = data["systems"]
    # Apply per-segment cycle offsets so merged cycle numbers are globally unique.
    cycle_axis = []
    chart_samples = []
    series_points = []
    next_start = 0
    segment_offsets = []
    offsets_map = {}
    for s in systems:
        axes = s["cycle_axis"]
        if axes:
            min_cycle = min(axis[0] for axis in axes)
            max_cycle = max(axis[0] for axis in axes)
        else:
            min_cycle = max_cycle = 0
        offset = next_start - min_cycle
        segment_offsets.append((s["segment"], offset))
        offsets_map[s["segment"]] = offset
        cycle_axis.extend([[axis[0] + offset, axis[1]] for axis in axes])
        chart_samples.extend(
            [[row[0] + offset if row[0] is not None else None, *row[1:]]
             for row in s.get("chart_samples", [])])
        series_points.extend(
            dict(point, cycle=point["cycle"] + offset) if point.get("cycle") is not None else point
            for point in s["series"]["points"])
        next_start = max_cycle + offset + 2
    # Offset process chart_samples and pid_path so tooltip cycle lookup matches merged system axis.
    for p in data["processes"]:
        off = offsets_map.get(p.get("segment"), 0)
        if off:
            p["chart_samples"] = [
                [row[0] + off if row[0] is not None else None, *row[1:]]
                for row in p.get("chart_samples", [])]
            p["pid_path"] = [
                dict(e, cycle=e["cycle"] + off) if e.get("cycle") is not None else e
                for e in p.get("pid_path", [])]
    # Merge same-name processes across segments into unified virtual processes.
    data["processes"], data["merged_process_id_map"] = _merged_compact_processes(data)
    merged_system = dict(
        id="merged", segment=None,
        cycles=sum(s["cycles"] for s in systems),
        samples=sum(s["samples"] for s in systems),
        chart_samples=chart_samples,
        cycle_axis=cycle_axis,
        series=dict(points=series_points),
        metrics=systems[0]["metrics"] if systems else {},
        cpu_exceedances=dict(timeline=[], details=[], thresholds=[], total=0),
        cpu_peaks=dict(events=[], drops=[]))
    data["merged_system"] = merged_system
    data["merged_segment_offsets"] = segment_offsets
    return segment_html(data, merged_system)


def render_document(data):
    data = prepare_display(data)
    data["method"]["charts"] = "CPU与内存曲线保留全部采样点，不降采样；缺失周期、无效值和非递增时间处断线，可缩放至逐秒查看。悬浮提示按各条目的精确时间与唯一周期取样，隐藏无效或冲突记录，不使用邻近值、不补零；组合图只显示整机及已选进程的有效值，统一单位后降序排列；支持页面内全屏及 Esc 退出。详情 CPU 图显示当前进程与整机。"
    title = str(data["session"].get("name") or "性能采集报告")
    top_cycles = data["session"].get("summary", {}).get("source_format") == "top"
    if top_cycles:
        data["method"]["charts"] = "Top 曲线保留全部实测周期；横轴显示时分秒并按原始周期等距，内部保留精确周期及时间，不合并同秒样本、不插值时间。同秒连续周期不断线；时间倒退、重复或缺失周期、无效字段、PID变化处断线。悬浮按周期精确取样并显示原始时间；缺失和冲突不补零。"
    # Top additionally retains per-cycle PID identities for line boundaries.
    # full_points retains the original CPU basis, unlike prepared series.points.
    for system in data["systems"]:
        full = system.pop("full_points", None)
        points = full if full is not None else system["series"]["points"]
        if full is None and system["samples"] > len(points):
            raise ValueError("简洁报告需要完整整机采样数据，请启用 include_full_system")
        cpu = "cpu_single_core" if full is not None else "cpu_total"
        # sysmonitor's first cycle often reports all-zero CPU (incomplete sample);
        # _build_system already set those CPU fields to None, so p.get(cpu) is None
        # and charts break the line naturally.
        system["chart_samples"] = [[p.get("cycle"), p.get("ts"), p.get(cpu), p.get("mem_used_mb")]
                                   for p in points]
    schema = {name: i for i, name in enumerate(data["full_cycle_schema"])}
    for process in data["processes"]:
        rows = process.pop("full_cycles", [])
        columns = ("cycle", "ts", "cpu1c", "rss_kb", "pids") if top_cycles else ("cycle", "ts", "cpu1c", "rss_kb")
        process["chart_samples"] = [[row[schema[f]] for f in columns] for row in rows]
    out = ['<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="Content-Security-Policy" content="' + esc(REPORT_CSP) + '"><title>' + esc(title) + ' · 简洁组合图</title><style>' + CSS + '</style></head><body data-report-style="compact"><header><h1>性能分析 · ' + esc(title) + '</h1><p>简洁组合图 · 离线交互报告</p></header><main>']
    if data["session"].get("date_selection_note"):
        out.append('<p>' + esc(data["session"]["date_selection_note"]) + '</p>')
    out.append('<noscript><p>JavaScript 已禁用：统计卡和完整进程表仍可阅读，图表及筛选不可用。</p></noscript>')
    if len(data["systems"]) > 1:
        out.append(merged_session_html(data))
    else:
        out.extend(segment_html(data, system) for system in data["systems"])
    if not data["systems"]:
        out.append('<section class="panel">没有可用采集段，未生成推测数据。</section>')
    out.append('<details class="panel"><summary>统计口径与数据来源</summary><dl>')
    for key, value in data.get("method", {}).items():
        out.append('<dt>' + esc(key) + '</dt><dd>' + esc(value) + '</dd>')
    out.append('</dl></details><footer>离线自包含 · 全量统计 · 缺失不补零</footer></main>')
    out.extend(report_data_scripts(data))
    out.append('<script>' + JS + '</script></body></html>')
    return ''.join(out)