"""New offline ECharts report; full statistics remain readable without scripts."""
import base64
import hashlib
import json
import math
import zlib
from html import escape
from pathlib import Path

from perf_metrics import round_metric, scale_metric, subtract_metric, pid_label

ASSETS = Path(__file__).resolve().parent / "report_assets"
CSS = (ASSETS / "report.css").read_text(encoding="utf-8")
# One fixed trusted script, never interpolated with session/log values.
JS = (ASSETS / "vendor/echarts.min.js").read_text(encoding="utf-8") + "\n;\n" + (ASSETS / "report.js").read_text(encoding="utf-8")
REPORT_CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-" +
              base64.b64encode(hashlib.sha256(JS.encode("utf-8")).digest()).decode("ascii") +
              "'; base-uri 'none'; form-action 'none'")
IO_FIELDS = (("rd_kb", "物理读"), ("wr_kb", "物理写"), ("rchar_kb", "逻辑读"), ("wchar_kb", "逻辑写"))
STATS = (("min", "最小"), ("avg", "均值"), ("p95", "P95"), ("p99", "P99"), ("max", "峰值"))


def esc(value):
    return escape("—" if value is None else str(value), quote=True)


def display_statistics(values):
    from decimal import Decimal, ROUND_HALF_UP, localcontext
    values = sorted(v for value in values if (v := round_metric(value)) is not None)
    count = len(values)
    with localcontext() as context:
        context.prec = 400
        total = sum((Decimal(str(v)) for v in values), Decimal(0))
        avg = float((total / count).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if count else None
    return dict(count=count, min=values[0] if count else None, avg=round_metric(avg),
                p95=values[(count * 95 + 99) // 100 - 1] if count else None,
                p99=values[(count * 99 + 99) // 100 - 1] if count else None,
                max=values[-1] if count else None, total=round_metric(float(total)) if count else None)


def number(value):
    if value is None:
        return "—"
    if isinstance(value, (int, float)):
        value = round_metric(value)
        if value is None:
            return "—"
        if value == 0:
            return "0"
        return format(value, ",.2f")
    return str(value)


def io_number(value, per_cycle=False):
    """Format KB increments only; retain original values for statistics and sorting."""
    value = round_metric(value)
    if value is None:
        return "—"
    if value == 0:
        return "0"
    units = ("KB", "MB", "GB", "TB", "PB")
    index = 0
    while abs(value) >= 1024 ** (index + 1) and index < len(units) - 1:
        index += 1
    return number(scale_metric(value, 1, 1024 ** index)) + " " + units[index]


def io_header(header):
    return "KB" in header and any(label in header for label in ("物理读", "物理写", "逻辑读", "逻辑写", "累计读", "累计写", "累计"))


def integer(value):
    if value is None or isinstance(value, float) and not math.isfinite(value):
        return "—"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def stamp(value, *, seconds=False):
    from perf_report import timestamp
    text = timestamp(value, local=True)
    if seconds:
        from datetime import datetime
        try:
            return datetime.fromisoformat(text).isoformat(timespec="seconds")
        except ValueError:
            pass
    return text


def prepare_precision(data):
    """Recompute display aggregates from full observations, never sampled charts."""
    from perf_report_data import SYSTEM_CPU_SINGLE_FIELDS
    if data.get("display_precision") == "half-up-2":
        return data
    schema = {name: i for i, name in enumerate(data.get("full_cycle_schema", []))}
    for process in data.get("processes", []):
        rows = process.get("full_cycles")
        if rows is None:
            continue
        cpu_index = schema.get("cpu1c")
        active = [row for row in rows if cpu_index is not None and
                  (round_metric(row[cpu_index]) or 0) > 0]
        for scope, observations in ((process, rows), (process.setdefault("active", {}), active)):
            for field, stats in scope.get("metrics", {}).items():
                if field in schema:
                    stats.update(display_statistics(row[schema[field]] for row in observations))
            scope.setdefault("display_metrics", {})["rss_mb"] = dict(
                display_statistics(scale_metric(row[schema["rss_kb"]], 1, 1024)
                                   for row in observations) if "rss_kb" in schema else display_statistics([]),
                label="驻留内存 RSS", unit="MB")
        process["active"]["cycles"] = len(active)
        cycles = process.get("coverage", {}).get("cycles", 0)
        process["active"]["percent_of_segment"] = scale_metric(len(active), 100, cycles)
    for system in data.get("systems", []):
        points = system.get("full_points")
        if points is not None:
            for field, stats in system["metrics"].items():
                source = SYSTEM_CPU_SINGLE_FIELDS.get(field, field)
                calculated = display_statistics(point.get(source) for point in points)
                stats.update({key: value for key, value in calculated.items() if key in stats})
        else:
            # Without full samples retain upstream aggregates; do not use downsampling.
            for stats in system["metrics"].values():
                for key in ("min", "avg", "p95", "p99", "max", "total"):
                    if key in stats:
                        stats[key] = round_metric(stats[key])
    data["display_precision"] = "half-up-2"
    data.setdefault("method", {})["precision"] = (
        "所有指标先将输入按十进制HALF_UP舍入至两位，再计算并舍入结果；正负对称，显示固定两位。"
        "单位换算使用精确十进制，RSS逐观察周期由KB换算为MB后统计，原KB数据结构保留。"
        "整数计数、周期、时间戳和标识符不按指标舍入；排序和标准比较使用显示精度。"
        "去重PID超过3个时显示PID变化N次（真实变更次数），不附加最后周期PID，搜索仍包含全部原始PID。")
    return data


# Processes whose CPU P95 is zero AND whose active (cpu1c>0) cycle count is at or
# below this threshold carry no chart-worthy signal — drop their full_cycles
# entirely to save payload size.  Statistics/coverage are already computed and
# retained.  The front end falls back to series.points for these processes.
LOW_VALUE_ACTIVE_CYCLES = 10


def _is_low_value_process(process):
    """True when a process carries no chart-worthy signal and full_cycles can be dropped.

    A process is low-value when its CPU P95 is zero (never meaningfully active) and
    its active cycle count (cpu1c > 0) is at or below LOW_VALUE_ACTIVE_CYCLES.
    Statistics, coverage, and series.points are already computed and retained, so
    the front end can still display the process table and a sampled chart.
    """
    cpu = process.get("metrics", {}).get("cpu1c")
    if not cpu or cpu.get("p95") != 0:
        return False
    active = process.get("active", {})
    return active.get("cycles", 0) <= LOW_VALUE_ACTIVE_CYCLES


def trim_full_cycles(data):
    """Drop full_cycles for low-value processes and remove redundant series.points.

    No row-count downsampling — column-delta encoding + zlib handles large
    full_cycles efficiently, and the front end uses ECharts sampling:'lttb'
    for chart rendering.  Only low-value processes (CPU P95=0 and barely
    active) have full_cycles dropped entirely; their series.points is kept
    so the front end can still render a sampled chart.
    """
    for process in data.get("processes", []):
        rows = process.get("full_cycles")
        if not (isinstance(rows, list) and rows):
            continue
        # Merged groups (memberIds) rely on series.points, not full_cycles.
        if process.get("memberIds"):
            continue
        if _is_low_value_process(process):
            process["full_cycles"] = []
            process["full_cycles_dropped"] = True
            # Keep series.points so the front end has a fallback for charting.
            continue
        # Front end uses full_cycles for charting when present; series.points
        # is redundant for non-merged processes.
        series = process.get("series")
        if isinstance(series, dict):
            series.pop("points", None)
    return data


def prepare_display(data):
    """Use full-sample single-core CPU statistics, modifying data in place."""
    from perf_report_data import SYSTEM_CPU_SINGLE_FIELDS
    if data.get("display_cpu_basis") == "system-and-process-single-core":
        return prepare_precision(data)
    data["display_cpu_basis"] = "system-and-process-single-core"
    memory_field = ("mem_free_mb" if data["session"].get("summary", {}).get("source_format") == "top"
                    else "mem_avail_mb")
    labels = {"cpu_total": "CPU 总占用", "cpu_user": "用户态占用", "cpu_sys": "内核态占用",
              "cpu_iow": "iowait 占用", "cpu_irq": "irq+softirq 占用", "cpu_idle": "空闲",
              "mem_total_mb": "总内存", memory_field: "空闲内存", "mem_used_mb": "已使用内存"}
    for system in data["systems"]:
        system["metrics"] = {field: dict(system["metrics"][SYSTEM_CPU_SINGLE_FIELDS.get(field, field)], label=label)
                             for field, label in labels.items()}
        for point in system["series"]["points"]:
            for field, source in SYSTEM_CPU_SINGLE_FIELDS.items():
                point[field] = point.get(source)
                point["_run_" + field] = point.get("_run_" + source)
    data["system_fields"] = list(labels)
    data["method"]["cpu"] = "整机与进程 CPU 均采用单核口径，一个核心满载100%，整机总占用可超过100%。整机逐样本按平台满载值换算，无法换算留空。进程仍使用cpu1c，缺失不回退；固定28.75 KDMIPS/核。"
    data["method"]["system"] = "每条原始S有效字段独立统计，重复S不去重；单核口径空闲=平台满载值−单核口径总占用。各字段均先逐样本换算，再用全量有效样本计算P95/P99。超标判断仍按整机满载100%口径，严格大于85/95/99%，分母为有效S样本，非时间占比。缺失字段留空。"
    data["method"]["memory"] = "内存单位为MB。sysmonitor：已用＝MemTotal−MemAvailable，含不可回收部分，不把可回收cache算作已用；任一字段缺失则已用缺失。Top：已用直接取Mem行的used，空闲直接取free，沿用设备top口径，不等同于sysmonitor；free不等于MemAvailable，不用free冒充可用内存。Swap不计入物理内存。"
    data["method"]["charts"] = "全进程 CPU、内存、IO 叠加图及进程趋势图每进程最多展示500个采样点，超长采集自动均匀降采样（保留首尾），统计仍为全量精确值。CPU P95 为 0 且活跃周期≤10 的进程不携带逐周期明细，图表仅展示采样概要，统计不受影响。其他趋势图每系列最多600点。缺值、缺周期及非递增时间处断线。全进程悬浮提示按各条目的精确时间与唯一周期取样，仅展示整机参照及已选进程的有效值，统一单位后降序排列，隐藏缺失或冲突记录，不使用邻近值、不补零；支持页面内全屏与 Esc 退出。精确统计与合并使用全量有效样本，不受图表降采样影响。"
    data["method"]["chart_time"] = "趋势横轴显示小时:分钟:秒（本机时间，与日志时间表一致），提示保留完整日期时间；虚线为整段全量P95/P99，缩放不重算。"
    if data["session"].get("summary", {}).get("source_format") == "top":
        data["method"]["charts"] = "Top 趋势图每进程最多展示500个实测周期，超长采集自动均匀降采样（保留首尾）并重算连线边界，不沿用时间降采样标记。CPU P95 为 0 且活跃周期≤10 的进程不携带逐周期明细，图表仅展示采样概要，统计不受影响。同秒连续周期不断线；时间倒退、重复或缺失周期、无效字段、跨段或PID变化处断线。悬浮按原始cycle精确取样并显示原始时间；缺失或冲突不补零，不使用邻近值。统计仍为全量有效值，不受图表降采样影响。"
        data["method"]["chart_time"] = "Top 横轴显示小时:分钟:秒（本机时间，按原始周期等距）；悬浮显示原始日期时间至秒并附周期，内部保留精确时间，不合并同秒样本、不插值时间。虚线为整段全量P95/P99，缩放不重算。"
    return prepare_precision(data)


def _duration_text(ms):
    if ms is None or not math.isfinite(ms):
        return "—"
    seconds = int(ms / 1000)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}h{minutes:02d}m{secs:02d}s"


def _stamp_text(value):
    from datetime import datetime
    try:
        return datetime.fromtimestamp(value / 1000).strftime("%Y年%m月%d日 %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return "—"


def _segment_span(system):
    """Duration in ms of a single system's own time span (from cycle_axis)."""
    times = [row[1] for row in system.get("cycle_axis", [])
             if isinstance(row[1], (int, float)) and math.isfinite(row[1])]
    if not times:
        return 0
    return max(times) - min(times)


def time_label(system, merged_times=None):
    if merged_times:
        start, end = merged_times.get("first_ts"), merged_times.get("last_ts")
        if start is None or end is None:
            return "开始采集时间：— · 结束采集时间：— · 采集时长：—"
        return (f"开始采集时间：{_stamp_text(start)} · 结束采集时间：{_stamp_text(end)}"
                f" · 采集时长：{_duration_text(merged_times.get('total_duration_ms'))}")
    times = [row[1] for row in system["cycle_axis"]
             if isinstance(row[1], (int, float)) and math.isfinite(row[1])]
    if not times:
        return "开始采集时间：— · 结束采集时间：— · 采集时长：—"
    start, end = min(times), max(times)
    elapsed = (end - start) / 1000
    return (f"开始采集时间：{_stamp_text(start)} · 结束采集时间：{_stamp_text(end)}"
            f" · 采集时长：{_duration_text(elapsed * 1000)}")


def metric(item, field, key="avg"):
    scope = item or {}
    stats = scope.get("display_metrics", {}).get(field, {}) if field == "rss_mb" else scope.get("metrics", {}).get(field, {})
    value = stats.get(key)
    return value if key == "count" else round_metric(value)


def scaled(value, divisor):
    return scale_metric(value, 1, divisor)


def grid(headers, rows, identities=None, searchable=False, role="", search_terms=None, modules=None):
    out = ['<div class="data-table" data-table="' + esc(role) + '">']
    if searchable:
        system_toggle = ('<label><input type="checkbox" class="show-system-processes">显示系统进程</label>'
                         '<button type="button" class="select-top15" title="按当前筛选范围内CPU 均值降序添加前15，保留已有选择">勾选前15（CPU均值）</button>'
                         '<button type="button" class="clear-selection" title="取消当前采集段全部进程的勾选，包括被搜索或系统进程筛选隐藏的选择">取消全部勾选</button>') if role == "all" else ''
        out.append('<div class="controls js-only"><label>搜索 <input type="search" class="table-search" placeholder="名称、PID、状态；点击表头排序" aria-label="搜索表格"></label>' + system_toggle + '<span class="table-count" aria-live="polite"></span></div>')
    out.append('<div class="scroll"><table><thead><tr>')
    out.extend('<th scope="col">' + esc(h.replace('KB/周期', '').replace('KB', '').strip() if io_header(h) else h) + '</th>' for h in headers)
    out.append('</tr></thead><tbody>')
    for index, row in enumerate(rows):
        identity = identities[index] if identities else None
        attrs = ' data-process="' + esc(identity) + '" tabindex="0" aria-selected="false"' if identity else ''
        if role == "all":
            name = str(row[1]).strip()
            is_system = not name.startswith('jkc') and (
                name.startswith(('android', 'com.android', '.', 'vendor',
                                 '/apex/com.android', '/system/', '/vendor/')) or
                (name.startswith('[') and name.endswith(']')) or '.' not in name)
            attrs += ' data-system-process="' + str(is_system).lower() + '"'
        if modules is not None and identity and index < len(modules):
            attrs += ' data-module="' + esc(modules[index]) + '"'
        if search_terms is not None:
            attrs += ' data-search="' + esc(search_terms[index]) + '"'
        out.append('<tr' + attrs + '>')
        for column, value in enumerate(row):
            if role == "cpu-peaks" and column == 1:
                valley, peak = value
                clocks = [v.split('T', 1)[1][:8] if 'T' in v else v for v in value]
                out.append('<td title="' + esc(valley + ' → ' + peak) + '" data-sort="' + esc(peak) + '">谷 ' + esc(clocks[0]) + '<br>峰 ' + esc(clocks[1]) + '</td>')
                continue
            if role == "cpu-peaks" and column == 7:
                valid_duration = isinstance(value, (int, float)) and math.isfinite(value)
                display = format(value, ",.3f").rstrip('0').rstrip('.') if valid_duration else '—'
                out.append('<td data-sort="' + esc(value if valid_duration else '') + '">' + esc(display) + '</td>')
                continue
            if role == "cpu-peaks" and column == 8:
                out.append('<td class="peak-process-cell">' + peak_process_html(value) + '</td>')
                continue
            if role == "cpu-drops" and column == 1:
                peak, low = value
                clocks = [v.split('T', 1)[1][:8] if 'T' in v else v for v in value]
                out.append('<td title="' + esc(peak + ' → ' + low) + '" data-sort="' + esc(low) + '">峰 ' + esc(clocks[0]) + '<br>谷 ' + esc(clocks[1]) + '</td>')
                continue
            if role == "cpu-drops" and column == 7:
                valid_duration = isinstance(value, (int, float)) and math.isfinite(value)
                display = format(value, ",.3f").rstrip('0').rstrip('.') if valid_duration else '—'
                out.append('<td data-sort="' + esc(value if valid_duration else '') + '">' + esc(display) + '</td>')
                continue
            if role == "cpu-drops" and column == 8:
                out.append('<td class="peak-process-cell">' + drop_process_html(value) + '</td>')
                continue
            if role == "all" and column == 1 and isinstance(value, str):
                value = value.lstrip()
            cls = ' class="name"' if isinstance(value, str) and len(value) > 22 else ''
            title = ' title="' + esc(value) + '"' if role == "all" and (column == 1 or headers[column] == "PID") else ''
            is_count = headers[column] in {"序号", "PID", "有效样本", "有效周期", "CPU有效周期", "内存有效周期", "PID变化", "样本数", "记录ID", "周期", "行号"}
            if not is_count and isinstance(value, (int, float)):
                value = round_metric(value)
            row_io = len(headers) > 1 and headers[1] == "单位" and row[1] == "KB/周期"
            is_io = io_header(headers[column]) or (row_io and column >= 3 and not is_count)
            per_cycle = "周期" in headers[column] or (row_io and "累计" not in headers[column])
            display = io_number(value, per_cycle) if is_io else integer(value) if is_count else number(value)
            if row_io and column == 1:
                display = ""
            io_attr = (' data-io-unit="' + ('cycle' if per_cycle else 'total') + '"') if is_io else ''
            sort_val = '0' if isinstance(value, (int, float)) and value == 0 else ('' if value is None else value)
            out.append('<td' + cls + title + io_attr + ' data-sort="' + esc(sort_val) + '">' + esc(display) + '</td>')
        out.append('</tr>')
    return ''.join(out) + '</tbody></table></div></div>'


def statistics(metrics, cycles=None, display_metrics=None):
    metrics = dict(metrics)
    if display_metrics and "rss_mb" in display_metrics:
        metrics.pop("rss_kb", None)
        metrics["rss_mb"] = display_metrics["rss_mb"]
    groups = []
    for category in ("cpu", "memory", "io"):
        rows = []
        headers = ["指标", "单位", "有效样本", "最小", "均值", "P95", "P99", "峰值"]
        if category == "io":
            headers += ["有效增量累计 KB"]
        elif category == "cpu":
            headers += ["P95K KDMIPS", "峰值K KDMIPS"]
        for field, m in metrics.items():
            if field == "cpu":
                continue
            kind = "io" if field in dict(IO_FIELDS) else "cpu" if field.startswith("cpu") else "memory"
            if kind != category:
                continue
            # Without per-observation MB statistics, retain KB rather than convert an aggregate.
            unit = "KB" if field == "rss_kb" else "MB" if field == "rss_mb" else "KB/周期" if kind == "io" else m.get("unit", "%")
            row = [m.get("label", field), unit, m.get("count", 0), *[round_metric(m.get(k)) for k, _ in STATS]]
            if kind == "io":
                row += [m.get("total")]
            elif kind == "cpu":
                row += [scale_metric(m.get(k), 28.75, 100) for k in ("p95", "max")]
            rows.append(row)
        if rows:
            groups.append(grid(headers, rows))
    return ''.join(groups)


def stat_cards(metrics):
    out = ['<div class="stat-grid">']
    for field, m in metrics.items():
        out.append('<div class="stat-item"><div class="stat-header"><span>' + esc(m.get("label", field)) + ' · ' + esc(m.get("unit", "%")) + '</span><strong>' + esc(number(m.get("avg"))) + '</strong></div><div class="stat-details">')
        for key, label in (("max", "最大"), ("min", "最小"), ("p95", "P95"), ("p99", "P99"), ("count", "有效样本")):
            out.append('<div><span>' + label + '</span><b class="' + key + '">' + esc(integer(m.get(key)) if key == "count" else number(m.get(key))) + '</b></div>')
        out.append('</div></div>')
    return ''.join(out) + '</div>'


PROCESS_HEADERS = ["序号", "原始进程名", "PID", "CPU有效周期", "CPU均值 %", "CPU P95 %", "CPU峰值 %", "CPU P95K KDMIPS", "CPU峰值K KDMIPS", "内存均值 MB", "内存 P95 MB", "内存峰值 MB", "累计读 KB", "累计写 KB"]
for _field, _label in IO_FIELDS:
    PROCESS_HEADERS += [_label + "均值 KB/周期", _label + "P95 KB/周期", _label + "峰值 KB/周期"]
    if _field not in ("rd_kb", "wr_kb"):
        PROCESS_HEADERS.append(_label + "累计 KB")
PROCESS_HEADERS += ["PID变化"]


def process_row(p, ordinal):
    p = p or {}
    cpu = lambda k: metric(p, "cpu1c", k)
    rows = [ordinal, p.get("name"), pid_label(p),
            cpu("count"),
            *[cpu(k) for k in ("avg", "p95", "max")],
            scale_metric(cpu("p95"), 28.75, 100), scale_metric(cpu("max"), 28.75, 100),
            *[metric(p, "rss_mb", k) for k in ("avg", "p95", "max")],
            metric(p, "rd_kb", "total"), metric(p, "wr_kb", "total")]
    for field, _ in IO_FIELDS:
        rows.extend(metric(p, field, k) for k in ("avg", "p95", "max"))
        if field not in ("rd_kb", "wr_kb"):
            rows.append(metric(p, field, "total"))
    return rows + [p.get("pid_changes")]




def budget_comparison(value, source, column):
    """Compare display-precision values against applicable budgets with matching units."""
    # IO measurements are MB/cycle, while source budgets are MB/s.
    if column in (5, 6):
        return "", ""

    def valid(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

    if source.get("D") == "Y":
        label, columns = "前台", "MNOPQRS"
    elif source.get("E") == "Y":
        label, columns = "后台", "FGHIJKL"
    else:
        return "", ""
    limit = source.get(columns[column])
    if not valid(value) or not valid(limit):
        return "", ""
    value, limit = round_metric(value), round_metric(limit)
    detail = label + '标准：' + number(limit)
    if value > limit:
        return "budget-high", "高于适用标准；" + detail
    if value < limit:
        return "budget-low", "低于适用标准；" + detail
    return "", ""


def required_table(data, segment):
    lookup = {p["id"]: p for p in data["processes"]}
    # When processes are merged (multisession report), original ids (p0, p1…) no
    # longer exist in data["processes"]; map them to the corresponding merged
    # process via the original-to-merged index built by _merged_processes.
    if data.get("merged_process_id_map"):
        id_map = data["merged_process_id_map"]
        merged_by_id = {p["id"]: p for p in data["processes"] if p.get("merged_process")}
        for orig_id, merged_id in id_map.items():
            if merged_id in merged_by_id:
                lookup[orig_id] = merged_by_id[merged_id]
    states = {"collected": "已匹配 / P实测", "dp_only": "DP-only / 无P", "missing": "缺失", "pending_confirmation": "候选 / 待确认"}
    headers = ["进程 / 模块 / 作用", "数据类型", "CPU P95\n%", "P95 K\nKDMIPS",
               "CPU 峰值\n%", "峰值 K\nKDMIPS", "内存峰值\nMB", "物理 IO 读\n实测峰值\n标准 MB/s", "物理 IO 写\n实测峰值\n标准 MB/s"]
    out = ['<div class="data-table" data-table="excel"><div class="controls js-only">'
           '<label>搜索 <input type="search" class="table-search" placeholder="进程、模块、作用、状态或 PID" aria-label="搜索关注进程"></label>'
           '<label><input type="checkbox" class="show-standards" checked>显示标准值</label>'
           '<span class="table-count" aria-live="polite"></span></div>'
           '<div class="scroll"><table class="focus-table"><thead><tr>']
    out.extend('<th scope="col">' + esc(h).replace('\n', '<br>') + '</th>' for h in headers)
    out.append('</tr></thead>')
    for item in data["required"]:
        if segment is None:
            status = next((s for s in item["segments"] if s.get("status") in ("collected", "dp_only", "pending_confirmation")), item["segments"][0] if item["segments"] else {})
        else:
            status = next((s for s in item["segments"] if s["segment"] == segment), {})
        matches = status.get("process_ids", [])
        p = lookup.get(matches[0]) if matches else None
        source = item.get("budgets") or {}
        state = states.get(status.get("status"), "缺失")
        name = p["name"] if p and status.get("match") in ("fallback", "prefix") else item["name"]
        search = ' '.join(str(v) for v in (name, item["module"], item["business"], state,
                                          ', '.join(map(str, (p or {}).get("pids", [])))))
        out.append('<tbody class="focus-group" data-search="' + esc(search) + '" data-module="' + esc(item["module"]) + '">')
        measured = [metric(p, "cpu1c", "p95"), scale_metric(metric(p, "cpu1c", "p95"), 28.75, 100),
                    metric(p, "cpu1c", "max"), scale_metric(metric(p, "cpu1c", "max"), 28.75, 100),
                    metric(p, "rss_mb", "max"),
                    scaled(metric(p, "rd_kb", "max"), 1024), scaled(metric(p, "wr_kb", "max"), 1024)]
        # Keep one shared identity cell; the visibility control moves it between rows.
        identity = ('<strong>' + esc(name) + '</strong><span>' + esc(item["module"]) +
                    ' · ' + esc(item["business"]) + '</span><span>前台需求 ' + esc(source.get("D")) +
                    ' / 后台需求 ' + esc(source.get("E")) + '</span><span>' + esc(state) +
                    ' · Excel 行 ' + esc(item["excel_row"]) + '</span><span class="process-pid">' + esc(pid_label(p)) + '</span>')
        for index, (label, kind, values) in enumerate((
                ("后台标准", "standard background", [source.get(c) for c in "FGHIJKL"]),
                ("前台标准", "standard foreground", [source.get(c) for c in "MNOPQRS"]),
                ("当前实测", "measured", measured))):
            attrs = (' data-process="' + esc(p["id"]) + '" tabindex="0" aria-selected="false"'
                     if index == 2 and p else '')
            out.append('<tr class="' + kind + '"' + attrs + '>')
            if index == 0:
                out.append('<td class="focus-identity" rowspan="3">' + identity + '</td>')
            out.append('<th scope="row">' + label + '</th>')
            for column, value in enumerate(values):
                if isinstance(value, (int, float)):
                    value = round_metric(value)
                color, hint = budget_comparison(value, source, column) if index == 2 else ("", "")
                comparison = (' class="' + color + '" title="' + esc(hint) + '"') if color else ''
                io_value = metric(p, ("rd_kb", "wr_kb")[column - 5], "max") if index == 2 and column >= 5 else None
                io_attrs = (' data-io-unit="cycle" data-io-kb="' + esc('' if io_value is None else io_value) + '"') if index == 2 and column >= 5 else ''
                display = io_number(io_value, True) if index == 2 and column >= 5 else number(value)
                sort_val = '0' if isinstance(value, (int, float)) and value == 0 else ('' if value is None else value)
                out.append('<td data-sort="' + esc(sort_val) + '"' + io_attrs + comparison + '>' + esc(display) + '</td>')
            out.append('</tr>')
        out.append('</tbody>')
    return ''.join(out) + '</table></div></div>'


def chart(system, role, title, size=""):
    return '<div class="chart ' + size + '" id="' + esc(system["id"] + '-' + role) + '" data-chart="' + role + '" role="img" aria-label="' + esc(title) + '"></div>'


def pid_monitor(processes, merged=False, module_by_name=None):
    """Show complete paths only for processes with observed PID set changes."""
    processes = [process for process in processes if len(process.get('pid_path', [])) > 1]
    empty_text = '未观察到 PID 集合变化。' if merged else '本采集段未观察到 PID 集合变化。'
    out = ['<details class="panel pid-monitor"><summary>PID 变化监测</summary>'
           '<details class="report-notes"><summary>查看说明</summary><p class="note">按进程名称或任一历史 PID 搜索（不区分大小写、包含匹配），仅显示发生过 PID 集合变化的进程，展示匹配进程的首次观察及完整变化轨迹。'
           '同段同名进程按 PID 集合比较，首次观察不计入变化次数；并发 PID 全部保留。'
           '时间为首次观察到该集合的本机时间，不代表精确启动或退出时间；缺周期、同 PID 复用不推断重启' + ('；各采集段独立比较，不跨段合并轨迹。' if merged else '，不跨采集段比较。') + '</p></details>'
           '<div class="controls js-only"><label>搜索进程 <input type="search" class="pid-search" '
           'placeholder="进程名称 / 历史 PID" aria-label="搜索 PID 变化进程"></label>'
           '<span class="pid-count" aria-live="polite"></span></div>'
           '<p class="pid-empty" data-merged' + (' hidden' if processes else '') + '>' + empty_text + '</p>'
           '<div class="scroll"><table><thead><tr>']
    out.extend('<th scope="col">' + title + '</th>' for title in
               ('进程', '观察时间（本机）', '周期', '事件', '变化前 PID', '当前 PID'))
    out.append('</tr></thead>')
    def pids_text(pids):
        return ', '.join('未知' if pid is None else str(pid) for pid in pids) or '—'
    def observation_time(value):
        from datetime import datetime
        if value is None:
            return '—'
        try:
            return datetime.fromtimestamp(value / 1000).strftime('%Y-%m-%d %H:%M:%S')
        except (ValueError, OverflowError, OSError):
            return stamp(value)
    for process in processes:
        search = process['name'] + ' ' + pids_text(process.get('pids', []))
        module_attr = ' data-module="' + esc((module_by_name or {}).get(process['name'], '')) + '"' if module_by_name is not None else ''
        out.append('<tbody data-pid-search="' + esc(search) + '"' + module_attr + '>')
        path = process.get('pid_path', [])
        for index, event in enumerate(path):
            values = (process['name'], observation_time(event.get('ts')), event.get('cycle'),
                      '首次观察' if index == 0 else 'PID 集合变化',
                      pids_text(path[index - 1]['pids']) if index else '—',
                      pids_text(event['pids']))
            out.append('<tr>' + ''.join('<td>' + esc(value) + '</td>' for value in values) + '</tr>')
        if not path:
            out.append('<tr><td>' + esc(process['name']) + '</td><td colspan="5">没有可用 PID 轨迹</td></tr>')
        out.append('</tbody>')
    out.append('</table></div></details>')
    return ''.join(out)


def peak_process_html(processes):
    """Render structured cells without accepting raw HTML from log values."""
    if not processes:
        return '无有效进程样本'
    out = ['<div class="peak-process-list">',
           '<div class="peak-process-row peak-process-head"><span>应用 / 进程及区间最高</span><span>PID</span><span>谷→峰 %</span><span>净增量 · 百分点</span></div>']
    for i, process in enumerate(processes, 1):
        delta = process['delta_cpu1c']
        change = ('+' if delta is not None and delta > 0 else '') + number(delta)
        high = ('区间最高 ' + number(process.get('interval_max_cpu1c')) + '% · ' +
                stamp(process.get('interval_max_ts'), seconds=True) + ' · 周期 ' + integer(process.get('interval_max_cycle')))
        name = '<span>' + esc(f'{i}. {process["name"]}') + '<small class="peak-process-max">' + esc(high) + '</small></span>'
        endpoints = '<span>' + esc(number(process.get('previous_cpu1c'))) + '<br>→ ' + esc(number(process['cpu1c'])) + '</span>'
        out.append('<div class="peak-process-row">' + name + '<span>' + esc(integer(process['pid'])) + '</span>' +
                   endpoints + '<span>' + esc(change) + '</span></div>')
    return ''.join(out) + '</div>'


def drop_process_html(processes):
    """Render structured cells for drop attribution without raw HTML."""
    if not processes:
        return '无有效进程样本'
    out = ['<div class="peak-process-list">',
           '<div class="peak-process-row peak-process-head"><span>应用 / 进程及区间最低</span><span>PID</span><span>峰→谷 %</span><span>降幅 · 百分点</span></div>']
    for i, process in enumerate(processes, 1):
        delta = process.get('delta_cpu1c')
        if delta is None:
            change = number(None)
        elif delta > 0:
            change = '下降 ' + number(abs(delta))
        elif delta < 0:
            change = '上升 ' + number(abs(delta))
        else:
            change = number(0)
        low = ('区间最低 ' + number(process.get('interval_min_cpu1c')) + '% · ' +
               stamp(process.get('interval_min_ts'), seconds=True) + ' · 周期 ' + integer(process.get('interval_min_cycle')))
        name = '<span>' + esc(f'{i}. {process["name"]}') + '<small class="peak-process-max">' + esc(low) + '</small></span>'
        endpoints = '<span>' + esc(number(process.get('peak_cpu1c'))) + '<br>→ ' + esc(number(process['cpu1c'])) + '</span>'
        out.append('<div class="peak-process-row">' + name + '<span>' + esc(integer(process['pid'])) + '</span>' +
                   endpoints + '<span>' + esc(change) + '</span></div>')
    return ''.join(out) + '</div>'


def cpu_peak_html(system):
    peaks = system.get("cpu_peaks", {})
    events = peaks.get("events", [])
    drops = peaks.get("drops", [])
    timeline = system["cpu_exceedances"].get("timeline", [])
    out = ['<details class="panel"><summary>峰值分析 · 谷底到峰顶与峰顶到谷底</summary>',
           chart(system, "cpu-peaks", "谷底到峰顶上涨与峰顶到谷底突降区间及系统 CPU 分项"),
           '<div class="peak-summary">上涨区间 ' + esc(peaks.get("rise_count", 0)) +
           ' 次；突降区间 ' + esc(peaks.get("drop_count", 0)) +
           ' 次；整段最高整机利用率 ' + esc(number(peaks.get("maximum"))) +
           '%。红色标记上涨峰顶，紫色标记整段最高点，蓝色标记突降谷底（并列取首个）。浅红区间已回落确认，浅黄虚线区间尚未确认，浅蓝区间为峰顶到谷底突降。支持全屏及底部滑块缩放；悬浮标记查看谷底→峰顶上涨或峰顶→谷底突降的变化与区间内进程 CPU。</div>',
           '<details class="report-notes"><summary>识别规则与归因限制</summary><p class="note">从前一个谷底累计上涨至少' + esc(number(peaks.get("rise_threshold", 20))) + '个百分点计为上涨事件；峰顶回落至少' + esc(number(peaks.get("fall_tolerance", 5))) + '个百分点确认分界，确认回落时峰顶到区间最低点降幅至少' + esc(number(peaks.get("drop_threshold", 20))) + '个百分点才计为突降事件（上涨与突降同口径，均为整机满载100%），允许小回落。谷底同值取最后，峰顶同值取首次；连续块结束但尚未回落确认的候选单独标注。突降区间为峰顶到确认回落时的最低点，回落未达突降阈值只确认分界不产出突降。仅连接同段、相邻唯一周期、时间不倒退且CPU容量一致的有效系统样本；缺值、缺周期、重复周期和容量变化不跨越。时长按实测时间计算，同秒采样可为0秒；无法发现采样间短暂尖峰。</p>',
           '<p class="note">曲线、进程、谷底及峰顶CPU采用单核口径；整机利用率增量另标满载100%口径。内核态指sys，中断irq+softirq及iowait单列，不强制凑成总量。进程按同名同PID比较谷底与峰顶，缺失或冲突不补零、不视为新启动，PID复用无法仅靠采样排除。上涨事件净增量降序，保留下降进程；端点不可比置后，按区间最高CPU降序。突降事件降幅降序（峰顶−谷底，正值为下降），保留上升进程；端点不可比置后，按区间最低CPU升序。净增量/降幅为零但中途冲高/下探的进程仍保留，只有端点相同且未中途冲高/下探才隐藏。</p>',
           '<p class="note">区间最高/最低CPU及时间用于发现中途冲高后回落或下探后回升的进程，各进程极值可能不同时发生，不能相加作为贡献。区间关联不能证明因果，也不能分摊内核负载；进程采样可能不完整，系统与进程统计窗口可能不同。确认原因需调用栈或调度跟踪。摘要最多展示前200个事件及各区间排序前5个关联进程，悬浮进程不限制数量；单周期变化仅作辅助。</p></details>']
    rows = []
    for event in events[:200]:
        point = timeline[event["index"]]
        valley_index = event.get("valley_index")
        valley = timeline[valley_index] if valley_index is not None else {}
        ranked = [p for p in event["processes"] if p.get("delta_cpu1c") != 0 or
                  (p.get("interval_max_cpu1c") is not None and p.get("cpu1c") is not None and
                   p["interval_max_cpu1c"] > max(p["cpu1c"], p.get("previous_cpu1c") or 0))][:5]
        state = ('已确认' if event.get("confirmed") else '未确认') if valley else '无可比谷底'
        rows.append([point["cycle"], (stamp(valley.get("ts"), seconds=True), stamp(point["ts"], seconds=True)),
                     ' / '.join(label for flag, label in ((event["is_rise"], '上涨'), (event["is_maximum"], '整段最高')) if flag) + ' · ' + state,
                     valley.get("cpu_single_core"), point["cpu_single_core"], event.get("delta_cpu1c"),
                     event["delta_total"], event.get("duration_seconds"), ranked])
    out.append(grid(["周期", "谷底 / 峰顶时间", "类型 / 状态", "谷底 CPU %", "峰顶 CPU %",
                     "净增量 · 单核百分点", "净增量 · 满载100%百分点", "上涨秒数", "区间关联进程前5名"],
                    rows, searchable=True, role="cpu-peaks"))
    drop_rows = []
    for drop in drops[:200]:
        low_point = timeline[drop["index"]]
        peak_point = timeline[drop["peak_index"]]
        ranked = [p for p in drop["processes"] if p.get("delta_cpu1c") != 0 or
                  (p.get("interval_min_cpu1c") is not None and p.get("cpu1c") is not None and
                   p["interval_min_cpu1c"] < p["cpu1c"] and
                   (p.get("peak_cpu1c") is None or p["interval_min_cpu1c"] < p["peak_cpu1c"]))][:5]
        drop_rows.append([low_point["cycle"], (stamp(peak_point["ts"], seconds=True), stamp(low_point["ts"], seconds=True)),
                          '突降 · 已确认',
                          peak_point["cpu_single_core"], low_point["cpu_single_core"], drop.get("delta_cpu1c"),
                          drop["drop_total"], drop.get("duration_seconds"), ranked])
    out.append(grid(["周期", "峰顶 / 谷底时间", "类型 / 状态", "峰顶 CPU %", "谷底 CPU %",
                     "降幅 · 单核百分点", "降幅 · 满载100%百分点", "突降秒数", "区间关联进程前5名"],
                    drop_rows, searchable=True, role="cpu-drops"))
    return ''.join(out) + '</details>'


def segment_html(data, system):
    # Decode encoded system data (from HTML payload) so downstream consumers
    # (cpu_peak_html, etc.) see original list formats. Work on a shallow copy
    # so the caller's data dict is not mutated.
    if (isinstance(system, dict) and
            (system.get("full_points_encoded") or
             (isinstance(system.get("cpu_exceedances"), dict) and system["cpu_exceedances"].get("timeline_encoded")) or
             system.get("cycle_axis_encoded"))):
        system = dict(system)
        if isinstance(system.get("cpu_exceedances"), dict):
            system["cpu_exceedances"] = dict(system["cpu_exceedances"])
        decode_system_data({"systems": [system]})
    top_cycles = data["session"].get("summary", {}).get("source_format") == "top"
    axis_note = ("横轴显示小时:分钟:秒（本机时间，按原始周期等距），悬浮显示原始时间；同秒连续周期不断线"
                 if top_cycles else "横轴为小时:分钟:秒（本机时间）")
    sample_note = ("可缩放逐周期查看；悬浮窗按当前精确周期展示参考值和已选进程的有效数据，保留原始时间"
                   if top_cycles else "可缩放逐秒查看；悬浮窗按当前精确时间展示参考值和已选进程的有效数据，各条目仅取唯一周期")
    segment = system["segment"]
    processes = data["processes"] if segment is None else [p for p in data["processes"] if p["segment"] == segment]
    # Build name→module map from required entries for module-based visibility filtering.
    module_by_name = {}
    for item in data.get("required", []):
        module_by_name.setdefault(item["name"], item["module"])
    process_modules = [module_by_name.get(p["name"], "") for p in processes]
    metrics = system["metrics"]
    cpu_metrics = {f: m for f, m in metrics.items() if f.startswith("cpu")}
    mem_metrics = {f: m for f, m in metrics.items() if f.startswith("mem")}
    out = ['<section class="segment" id="' + esc(system["id"]) + '" data-system="' + esc(system["id"]) + '">']
    out.append('<section class="panel overview"><h3>整体概览</h3>' + chart(system, "system-cpu", "单核口径整机CPU总占用、用户态、内核态、iowait、irq+softirq与空闲"))
    out.append(grid(["CPU指标", "均值", "P95", "峰值"], [[m["label"], m.get("avg"), m.get("p95"), m.get("max")] for m in cpu_metrics.values()], role="overview-cpu"))
    out.append('<h4>内存占用</h4>' + chart(system, "memory", "已使用内存、空闲内存及P95/P99"))
    out.append(grid(["内存指标", "均值", "P95", "峰值"],
                    [[m["label"], m.get("avg"),
                      m.get("p95") if field != "mem_total_mb" else None, m.get("max")]
                     for field, m in mem_metrics.items()], role="overview-memory"))
    out.append('<details class="overview-notes"><summary>查看统计口径与图表说明</summary><p class="note">单核满载为 100%，整机总占用可超过 100%；空闲 = 平台满载值 − 单核口径整机 CPU 总占用。' + esc(system.get("cpu_reference_note", "平台未知，不推定满载值。")) + '总占用曲线红色加粗。默认仅显示 CPU 总占用与已使用内存，点击图例可显示其他曲线。内存单位为 MB；sysmonitor 已使用内存 = MemTotal − MemAvailable，空闲内存指可用的 MemAvailable，已使用含不可回收部分、不把可回收 cache 算作已用。Top 已使用内存直接取 Mem 行的 used，空闲内存直接取 free，沿用设备 top 口径；free 不等于 MemAvailable，不用 free 冒充可用内存，Swap 不计入物理内存。总内存不绘图、不展示分位数。虚线为完整时段全量有效样本的 P95 / P99，缩放不重算；' + axis_note + '，缺失不补零。</p></details>')
    out.append('</section>')
    reference_note = '<p class="note">默认参照：系统 CPU 使用单核口径。' + esc(system.get("cpu_reference_note", "平台未知，不推定满载值。")) + '已使用内存：sysmonitor＝总内存−MemAvailable，Top＝Mem 行的 used。IO 按本周期已采集 P 进程分别汇总物理读、物理写、逻辑读、逻辑写；未采集进程不计入，各字段仅汇总有效值（可能不完整），无有效值时断线。</p>'
    out.append('<details class="panel" open><summary>全进程分析</summary><details class="report-notes"><summary>查看说明</summary><p class="note">点击行或按 Enter / 空格添加、移除叠加曲线；不改变统计。CPU 图默认展示系统总占用与中断（irq+softirq）参照，均为单核口径；中断已包含在系统总占用中，不重复相加。IO 图中已采集进程合计按物理读（红）、物理写（黄）、逻辑读（绿）、逻辑写（蓝）区分，图例与悬浮色标保持一致。“勾选前15”按当前搜索及系统进程筛选范围内的CPU 均值降序添加，保留已有选择，缺失均值不参与。全进程 CPU、内存、IO 叠加图保留全部采样周期，' + sample_note + '，统一单位后降序排列；无数据或记录冲突时隐藏，不使用邻近值、不补零。点击“全屏查看”放大图表，按 Esc 或退出按钮恢复，保留选择和缩放。默认隐藏名称以 android、com.android、.、vendor、/apex/com.android、/system/、/vendor/ 开头、以方括号包裹或不含英文句点（.）的系统进程，但以 jkc 开头的名称不归入系统进程；可通过开关展示系统进程；筛选不移除已选曲线。列表按约6行高度展示，其余滚动查看；名称完整展示并可换行；去重 PID 超过3个时显示真实变更次数和最后周期 PID，搜索包含全部原始 PID。全零 CPU 及 DP-only 身份完整保留；未启用 JavaScript 时展示全部进程。关注进程、全进程、排行榜和关联进程统计统一使用全部有效观察周期（含有效零值），各字段独立排除缺失，不补零；同名同周期不同 PID 先合计。CPU 使用单核口径；KDMIPS = 对应百分比 ÷ 100 × 28.75，为派生估算。均值为有效样本算术平均；P95 按有效样本升序取第 ceil(0.95 × 样本数) 项，峰值独立取最大值。全零有效 CPU 显示 0，无有效 CPU 才显示缺失。内存逐周期将 RSS 换算为 MB 并舍入后统计，IO 按有效周期增量统计。</p>' + reference_note + '</details>')
    out.append('<div class="selection-tags js-only" aria-live="polite"></div>')
    has_io = any((metric(p, field, "count") or 0) > 0
                 for p in processes for field, _ in IO_FIELDS)
    for role, title in (("overlay-cpu", "选中进程 CPU %"), ("overlay-rss", "选中进程 内存 MB"), ("overlay-io", "选中进程 IO 增量 KB/周期")):
        if role == "overlay-io" and not has_io:
            continue
        out.append('<h4>' + title + '</h4>' + chart(system, role, title))
    columns = list(range(len(PROCESS_HEADERS)))
    if not has_io:
        # IO 列从累计读开始连续排列，末尾 PID变化列仍需保留。
        columns = columns[:PROCESS_HEADERS.index("累计读 KB")] + columns[-1:]
    headers = [PROCESS_HEADERS[i] for i in columns]
    rows = [[row[i] for i in columns] for row in
            (process_row(p, n) for n, p in enumerate(processes, 1))]
    out.append(grid(headers, rows, [p["id"] for p in processes], True, "all", search_terms=[', '.join(map(str, p["pids"])) for p in processes], modules=process_modules))
    out.append('</details>')
    out.append(pid_monitor(processes, merged=segment is None, module_by_name=module_by_name))
    out.append('<details class="panel" open><summary>关注进程</summary><details class="report-notes"><summary>查看说明</summary><p class="note">独立核对全部49项；每个进程前两行为后台标准（蓝色）、前台标准（紫色），第三行为当前实测，可通过开关隐藏标准值。标准值照录源表预算，仅比较需求为Y的场景：仅前台或仅后台需求时按对应标准，双Y时仅按前台标准比较；高于适用标准标红、低于适用标准标绿。相等或标准不足以判断时保持原色，缺失实测不着色；颜色仅表示数值对比，不判定场景达标；点击指标表头按当前实测排序，点击实测行可叠加曲线。实测统一使用当前完整时段的全部有效观察周期（包含有效零值），各字段独立排除缺失、不补零，与全进程及排行榜一致；日志没有前后台场景标记，不推断场景。候选与截断名称不计入实测，DP-only不等于P采集成功。实测K固定按28.75 KDMIPS/核换算；源预算K照录，不修正源表不一致。RSS峰值不等同于源表所有内存口径。IO实测取当前时段有效物理读、写周期增量各自的峰值，源值为KB，按1024自适应显示KB/MB/GB/TB/PB，每项保留两位小数与千分位，单位为每周期增量，缺失不补零；源表IO标准仍为MB/s。两者单位不同，IO不做红绿比较，不推算速率。默认仅显示"应用服务"模块进程；长按右下角进程计数并输入密码可展示全部模块进程，该开关仅影响本表，不影响其他模块。</p></details>' + required_table(data, segment) + '</details>')
    merge_note = '仅同段合并，按本段全部周期对齐。' if segment is not None else '仅同采集段的进程可合并，按该段全部周期对齐，跨段不合并。'
    out.append('<details class="panel" open><summary>关联进程分析</summary><details class="report-notes"><summary>查看说明</summary><p class="note">选择两个或多个进程并计算后，可点击“添加到全进程曲线”，将合并组与单个进程或其他合并组叠加对比；同组重复添加不重复显示。更改或清空合并成员不影响已添加曲线，可在全进程标签中移除；仅当前页面有效，刷新后重置。合并组不计入原始进程排行或系统参照合计。' + merge_note + '任一成员行或字段缺失，则对应合计缺失；对合计后的全部有效观察周期统计（包含有效零值），与全进程和关注进程使用相同规则；均值不按时间加权，分位数按最近秩重算，不会相加分位数。可选及已选列表各显示4行，其余滚动查看。默认隐藏系统进程（与全进程分析一致：名称以 android、com.android、.、vendor、/apex/com.android、/system/、/vendor/ 开头、以方括号包裹或不含英文句点；以 jkc 开头的名称除外），可通过开关展示；搜索和隐藏不移除已选成员。</p>' + reference_note + '</details>')
    for role, title in (("merge-cpu", "合并 CPU"), ("merge-rss", "合并 内存 MB"), ("merge-io", "合并 IO 增量")):
        if role == "merge-io" and not has_io:
            continue
        out.append('<h4>' + title + '</h4>' + chart(system, role, title))
    out.append('<div class="js-only"><div class="merge-grid"><div class="merge-column"><h4>可选进程</h4><div class="controls"><label>搜索 <input class="merge-search" type="search" placeholder="名称 / PID" aria-label="搜索可合并进程"></label><label><input type="checkbox" class="merge-show-system-processes">显示系统进程</label></div><div class="candidate-list"></div></div><div class="merge-column"><h4>已选进程 <span class="merge-count">0</span></h4><button class="merge-clear" type="button">清空选择</button><div class="selected-list"></div></div></div><button class="merge-apply" type="button">计算全量合并统计</button> <button class="merge-add-overlay" type="button" disabled>添加到全进程曲线</button><p class="merge-status status" aria-live="polite"></p><div class="merge-result"></div></div>')

    out.append('</details>')
    out.append(cpu_peak_html(system))
    exceed = system["cpu_exceedances"]
    out.append('<details class="panel"><summary>CPU 超标分析 · 整机超过85%</summary>' + chart(system, "exceed", "CPU 超标时间分布"))
    out.append(grid(["严格阈值 · 整机 %", "样本数", "有效 S 样本占比 %"], [[t["threshold"], t["count"], t["percent"]] for t in exceed["thresholds"]]))
    limit = exceed["thresholds"][0]["threshold"]
    out.append('<details class="report-notes"><summary>查看说明</summary><p class="note">分母为有效系统CPU样本 ' + esc(exceed["valid_samples"]) + '；不是时间占比。超过 ' + esc(number(limit)) + '% 共 ' + esc(integer(exceed["total"])) + ' 条，显示前 ' + esc(len(exceed["details"])) + ' 条；' + ('明细已截断。' if exceed["truncated"] else '明细未截断。') + '</p>')
    out.append('<p class="note">时间图保留全部系统采样点，按采样顺序等距展示本机时间，同秒不同周期分别展示；仅整机超过85%的柱可悬停。黄色超过85%、橘红超过95%、深红超过99%。柱高及进程CPU使用单核口径，阈值按整机满载100%判断。悬浮窗展示全部有效进程，静态表仅保留前200条超标摘要及各时刻前5名。</p>')
    out.append('<p class="note">当时全进程 CPU：按同采集段、同原始周期及精确时间匹配，逐名称/PID 按单核 CPU 降序排列，包含系统进程，不受图表选择或列表筛选影响。同名不同 PID 分别排名；缺失或重复冲突记录不参与，不取邻近值，实测零值保留。仅代表当时已采集的有效进程。CPU超标明细为诊断信息，不受模块筛选影响，始终展示全部进程。</p></details>')
    rows = []
    for r in exceed["details"]:
        top = r.get("top_processes", [])
        ranking = '\n'.join(f'{i}. {p["name"]}（PID {p["pid"]}）：{number(p["cpu1c"])}%'
                            for i, p in enumerate(top, 1)) or '无有效进程样本'
        rows.append([r["record_id"], r["cycle"], stamp(r["ts"], seconds=True),
                     r["cpu_total"], ranking, r["source"], r["line"]])
    out.append(grid(["记录ID", "周期", "本机时间", "整机 CPU 总占用 · %",
                     "当时全进程 CPU 前5名 · 单核 %", "来源", "行号"],
                    rows, searchable=True, role="cpu-exceedances"))
    out.append('</details>')
    for role, title, field, key in (("cpu-top", "CPU Top30 · 全量有效均值", "cpu1c", "avg"), ("peak-top", "CPU 峰值 Top30 · 趋势", "cpu1c", "max"), ("rss-top", "内存均值 Top30", "rss_mb", "avg")):
        ranked = sorted((p for p in processes if metric(p, field, key) is not None), key=lambda p: (-metric(p, field, key), p["name"]))[:30]
        tag = "details"
        heading = '<summary>' + title + '</summary>'
        out.append('<' + tag + ' class="panel">' + heading + chart(system, role, title, "tall" if role != "peak-top" else ""))
        unit = "MB" if field == "rss_mb" else "%"
        headers = ["进程", "PID", "有效周期", *[label + " · " + unit for _, label in STATS]]
        rows = []
        for p in ranked:
            rows.append([p["name"], pid_label(p), metric(p, field, "count"),
                         *[metric(p, field, k) for k, _ in STATS]])
        ranked_modules = [module_by_name.get(p["name"], "") for p in ranked]
        out.append(grid(headers, rows, [p["id"] for p in ranked], True, role,
                        search_terms=[', '.join(map(str, p["pids"])) for p in ranked], modules=ranked_modules) + '</' + tag + '>')
    out.append('<details class="panel"><summary>物理 / 逻辑 IO · 有效增量及累计</summary><details class="report-notes"><summary>查看说明</summary><p class="note">KB/周期是计数增量，不是 KB/s 或 MB/s；累计只累加有效增量，缺失不补零。选择进程查看其独立曲线，默认展示物理 IO 有效累计靠前的进程。</p></details><div class="charts">')
    for role, title in (("io-physical", "物理 IO 增量"), ("io-logical", "逻辑 IO 增量"), ("io-physical-total", "物理 IO 累计"), ("io-logical-total", "逻辑 IO 累计")):
        out.append('<div><h4>' + title + '</h4>' + chart(system, role, title) + '</div>')
    io_headers = ["进程", "PID"] + [label + suffix for _, label in IO_FIELDS for suffix in ("均值 KB/周期", "P95 KB/周期", "峰值 KB/周期", "累计 KB")]
    io_processes = [p for p in processes if any(metric(p, f, k) is not None for f, _ in IO_FIELDS for k in ("avg", "p95", "max", "total"))]
    io_rows = [[p["name"], pid_label(p), *[metric(p, f, k) for f, _ in IO_FIELDS for k in ("avg", "p95", "max", "total")]] for p in io_processes]
    out.append('</div>' + grid(io_headers, io_rows, [p["id"] for p in io_processes], True, "io",
                               search_terms=[', '.join(map(str, p["pids"])) for p in io_processes],
                               modules=[module_by_name.get(p["name"], "") for p in io_processes]) + '</details>')
    return ''.join(out) + '</section>'


# Each JSON script is independently parseable, well below browser string limits.
REPORT_DATA_CHUNK_CHARS = 1024 * 1024


def session_note_section(note):
    """Serve-time note section injected after the report header; never cached."""
    escaped = esc(note)
    if note:
        return ('<section class="panel session-note" id="session-note" data-note="' + escaped + '">'
                '<details open><summary>备注</summary>'
                '<div class="note-static">' + escaped + '</div></details></section>')
    return ('<section class="panel session-note" id="session-note" hidden data-note="' + escaped + '">'
            '</section>')


def report_data_scripts(data):
    def encode(value):
        return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(',', ':')).replace(
            '<', '\\u003c').replace('>', '\\u003e').replace('&', '\\u0026')

    def script(value, identifier):
        return '<script type="application/json" id="' + identifier + '">' + value + '</script>'

    count = 0

    def bounded(value):
        pending = [value]
        budget = REPORT_DATA_CHUNK_CHARS // 12
        while pending and budget > 0:
            item = pending.pop()
            budget -= 1
            if isinstance(item, dict):
                if len(item) * 2 > budget:
                    return False
                pending.extend(item.keys())
                pending.extend(item.values())
            elif isinstance(item, list):
                if len(item) > budget:
                    return False
                pending.extend(item)
            else:
                budget -= len(str(item))
        return not pending and budget > 0

    def chunks(value, path):
        # Bound traversal before serialization, including nested single processes.
        if bounded(value):
            raw = encode([path, value])
            if len(raw) <= REPORT_DATA_CHUNK_CHARS:
                yield raw
                return
        if isinstance(value, dict):
            yield encode([path, {}])
            for key, child in value.items():
                yield from chunks(child, path + [key])
        elif isinstance(value, list):
            yield encode([path, []])
            for start in range(0, len(value), 2048):
                yield from array_chunks(value[start:start + 2048], path, start)
        elif isinstance(value, str):
            yield encode([path, ''])
            for start in range(0, len(value), REPORT_DATA_CHUNK_CHARS // 12):
                yield encode([path, 'text', value[start:start + REPORT_DATA_CHUNK_CHARS // 12]])
        else:
            raise ValueError('报告数据单值超出分块限制')

    def array_chunks(values, path, start):
        if bounded(values):
            raw = encode([path, start, values])
            if len(raw) <= REPORT_DATA_CHUNK_CHARS:
                yield raw
                return
        if len(values) > 1:
            middle = len(values) // 2
            yield from array_chunks(values[:middle], path, start)
            yield from array_chunks(values[middle:], path, start + middle)
        else:
            yield from chunks(values[0], path + [start])

    if bounded(data):
        raw = encode(data)
        if len(raw) <= REPORT_DATA_CHUNK_CHARS:
            yield script(raw, 'report-data')
            return
    # Compressed path: zlib + base64 shrinks large reports ~65% (JSON is highly repetitive).
    # DecompressionStream('deflate-raw') in browsers reads raw deflate (no zlib header).
    blob = encode(data)
    compressor = zlib.compressobj(1, zlib.DEFLATED, -zlib.MAX_WBITS)
    compressed = base64.b64encode(compressor.compress(blob.encode('ascii')) + compressor.flush()).decode('ascii')
    if len(compressed) < len(blob):
        yield script('{"report_compressed":1}', 'report-data')
        for start in range(0, len(compressed), REPORT_DATA_CHUNK_CHARS):
            count += 1
            yield script(compressed[start:start + REPORT_DATA_CHUNK_CHARS], 'report-chunk-' + str(count))
        yield script(str(count), 'report-chunk-count')
        return
    yield script('{"report_chunks":1}', 'report-data')
    for raw in chunks(data, []):
        count += 1
        yield script(raw, 'report-chunk-' + str(count))
    yield script(str(count), 'report-chunk-count')


def merged_session_html(data):
    """Build a single virtual system merging all segments for unified display."""
    systems = data["systems"]
    from perf_report_data import SYSTEM_CPU_SINGLE_FIELDS
    memory_field = ("mem_free_mb" if data["session"].get("summary", {}).get("source_format") == "top"
                    else "mem_avail_mb")
    labels = {"cpu_total": "CPU 总占用", "cpu_user": "用户态占用", "cpu_sys": "内核态占用",
              "cpu_iow": "iowait 占用", "cpu_irq": "irq+softirq 占用", "cpu_idle": "空闲",
              "mem_total_mb": "总内存", memory_field: "空闲内存", "mem_used_mb": "已使用内存"}
    # Merge cycle_axis / full_points / series points with per-segment cycle offsets so
    # merged cycle numbers are globally unique (different segments may repeat cycles).
    # Offset keeps intra-segment continuity; a +2 jump between segments marks the gap.
    cycle_axis = []
    full_points = []
    series_points = []
    timeline = []
    details = []
    next_start = 0
    segment_offsets = []  # (segment, offset) for gapInfo boundary computation
    for s in systems:
        axes = s["cycle_axis"]
        if axes:
            min_cycle = min(axis[0] for axis in axes)
            max_cycle = max(axis[0] for axis in axes)
        else:
            min_cycle = max_cycle = 0
        offset = next_start - min_cycle
        segment_offsets.append((s["segment"], offset))
        cycle_axis.extend([[axis[0] + offset, axis[1]] for axis in axes])
        full_points.extend(
            dict(point, cycle=point["cycle"] + offset) if point.get("cycle") is not None else point
            for point in s.get("full_points") or [])
        series_points.extend(
            dict(point, cycle=point["cycle"] + offset) if point.get("cycle") is not None else point
            for point in s["series"]["points"])
        exceed = s["cpu_exceedances"]
        timeline.extend(
            dict(event, cycle=event["cycle"] + offset) if event.get("cycle") is not None else event
            for event in exceed["timeline"])
        details.extend(
            dict(d, cycle=d["cycle"] + offset) if d.get("cycle") is not None else d
            for d in exceed["details"])
        next_start = max_cycle + offset + 2
    cpu_valid = sum(1 for event in timeline if event.get("cpu_total") is not None)
    counts = {t: 0 for t in (85, 95, 99)}
    for event in timeline:
        cpu = event.get("cpu_total")
        if cpu is not None:
            for t in (85, 95, 99):
                counts[t] += cpu > t
    exceedances = dict(
        valid_samples=cpu_valid,
        timeline=timeline,
        thresholds=[dict(threshold=t, count=counts[t],
                         percent=round_metric(counts[t] * 100 / cpu_valid) if cpu_valid else None)
                    for t in (85, 95, 99)],
        details=details[:200], total=counts[85], limit=200, truncated=counts[85] > 200)
    # Merge cpu_peaks: rebuild events/drops from merged timeline.
    merged_system = dict(
        id="merged", segment=None, cycles=sum(s["cycles"] for s in systems),
        samples=sum(s["samples"] for s in systems),
        full_points=full_points if full_points else None,
        cycle_axis=cycle_axis,
        series=dict(points=series_points),
        cpu_reference_note=systems[0].get("cpu_reference_note", "平台未知，不推定满载值。") if systems else "",
        cpu_peaks=_merged_cpu_peaks(systems),
        cpu_exceedances=exceedances)
    # Build merged metrics from full_points.
    # Zero-CPU samples (sysmonitor's first incomplete cycle) already have CPU fields
    # set to None in _build_system, so display_statistics skips them automatically.
    if full_points:
        merged_system["metrics"] = {field: dict(display_statistics(
            point.get(SYSTEM_CPU_SINGLE_FIELDS.get(field, field)) for point in full_points), label=label)
            for field, label in labels.items()}
    else:
        # Fall back to first system metrics if no full_points.
        merged_system["metrics"] = systems[0]["metrics"] if systems else {}
    # Expose the merged system so JS setupSegment uses it instead of per-segment systems.
    data["merged_system"] = merged_system
    data["merged_segment_offsets"] = segment_offsets
    # Merge same-name processes across segments into unified virtual processes.
    # Merged processes have segment=None and merged_process=True; their full_cycles
    # already carry cycle offsets so JS must not apply offsets again.
    data["processes"], data["merged_process_id_map"] = _merged_processes(data, segment_offsets)
    return segment_html(data, merged_system)


def _merged_processes(data, segment_offsets):
    """Merge same-name processes across segments into unified virtual processes.

    Each merged process gets an id like "mp0", segment=None, and
    merged_process=True so JS knows cycle offsets are already applied.
    """
    from perf_report_data import PROCESS_FIELDS
    schema = {name: i for i, name in enumerate(data.get("full_cycle_schema", []))}
    offsets_map = dict(segment_offsets)
    # Group original processes by name, preserving first-seen order.
    groups = {}
    order = []
    for p in data["processes"]:
        if p["name"] not in groups:
            groups[p["name"]] = []
            order.append(p["name"])
        groups[p["name"]].append(p)
    merged = []
    id_map = {}  # original process id → merged process id
    for idx, name in enumerate(order):
        members = groups[name]
        merged_id = "mp" + str(idx)
        for m in members:
            id_map[m["id"]] = merged_id
        if len(members) == 1:
            # Single-segment process: still needs offset applied to cycles.
            p = members[0]
            off = offsets_map.get(p["segment"], 0)
            mp = dict(p)
            mp["id"] = "mp" + str(idx)
            mp["segment"] = None
            mp["merged_process"] = True
            mp["full_cycles"] = [
                [row[0] + off if row[0] is not None else None, *row[1:]]
                for row in p["full_cycles"]]
            mp["pid_path"] = [
                dict(e, cycle=e["cycle"] + off) if e.get("cycle") is not None else e
                for e in p.get("pid_path", [])]
            # Merged groups have full_cycles; series.points is redundant (front end
            # uses full_cycles when memberIds is absent).
            mp.pop("series", None)
            merged.append(mp)
            continue
        # Multi-segment merge: combine full_cycles with per-segment offsets.
        full_cycles = []
        pid_path = []
        all_pids = set()
        p_records = dp_records = 0
        coverage_cycles = 0
        observed_cycles = 0
        p_cycles = 0
        duplicate_cycles = 0
        complete_cycles = 0
        active_cycles = 0
        concurrent_cycles = 0
        max_members = 0
        required_rows = []
        for p in members:
            off = offsets_map.get(p["segment"], 0)
            required_rows.extend(p.get("required_rows", []))
            full_cycles.extend(
                [row[0] + off if row[0] is not None else None, *row[1:]]
                for row in p["full_cycles"])
            pid_path.extend(
                dict(e, cycle=e["cycle"] + off) if e.get("cycle") is not None else e
                for e in p.get("pid_path", []))
            all_pids.update(p.get("pids", []))
            p_records += p.get("p_records", 0)
            dp_records += p.get("dp_records", 0)
            cov = p.get("coverage", {})
            coverage_cycles += cov.get("cycles", 0)
            observed_cycles += cov.get("observed_cycles", 0)
            p_cycles += cov.get("p_cycles", 0)
            duplicate_cycles += cov.get("duplicate_cycles", 0)
            complete_cycles += cov.get("complete_cycles", 0)
            active_cycles += p.get("active", {}).get("cycles", 0)
            concurrent_cycles += p.get("concurrent_cycles", 0)
            max_members = max(max_members, p.get("max_concurrent_pids", 0))
        full_cycles.sort(key=lambda row: (row[0] is None, row[0] if row[0] is not None else 0))
        pid_path.sort(key=lambda e: (e.get("cycle") is None, e.get("cycle") or 0))
        # Recompute metrics from merged full_cycles using display_statistics.
        metrics = {}
        for field in PROCESS_FIELDS:
            fi = schema.get(field)
            if fi is not None:
                metrics[field] = dict(display_statistics(row[fi] for row in full_cycles))
        display_metrics = {}
        rss_idx = schema.get("rss_kb")
        if rss_idx is not None:
            display_metrics["rss_mb"] = dict(
                display_statistics(scale_metric(row[rss_idx], 1, 1024) for row in full_cycles),
                label="驻留内存 RSS", unit="MB")
        mp = dict(
            id="mp" + str(idx), segment=None, name=name, merged_process=True,
            required_rows=sorted(set(required_rows)), pids=sorted(all_pids, key=lambda pid: (pid is None, pid or 0)),
            pid_path=pid_path, pid_changes=max(0, len(pid_path) - 1),
            concurrent=max_members > 1, concurrent_cycles=concurrent_cycles,
            max_concurrent_pids=max_members, p_records=p_records, dp_records=dp_records,
            dp_only=p_records == 0, full_cycles=full_cycles, metrics=metrics,
            display_metrics=display_metrics,
            coverage=dict(
                cycles=coverage_cycles, observed_cycles=observed_cycles,
                p_cycles=p_cycles, missing_cycles=coverage_cycles - observed_cycles,
                missing_p_cycles=coverage_cycles - p_cycles,
                duplicate_cycles=duplicate_cycles, complete_cycles=complete_cycles,
                observed_percent=scale_metric(observed_cycles, 100, coverage_cycles),
                p_percent=scale_metric(p_cycles, 100, coverage_cycles),
                complete_percent=scale_metric(complete_cycles, 100, coverage_cycles)),
            active=dict(
                condition="valid merged cpu1c > 0", cycles=active_cycles,
                percent_of_segment=scale_metric(active_cycles, 100, coverage_cycles),
                note="仅完整有效单核 CPU > 0 的观察周期；非存活时长或前后台场景"))
        merged.append(mp)
    return merged, id_map


def encode_full_cycles(data):
    """Compress process full_cycles into a compact column-delta format.

    Each process's full_cycles (list of [cycle, ts, cpu, cpu1c, rss_kb, rd_kb,
    wr_kb, rchar_kb, wchar_kb, pids, p_records] rows) is replaced by:
      fc_enc = {
        "dc": [delta_cycle, ...],      # cycle delta from previous active row
        "dt": [delta_ts, ...],          # ts delta from previous active row
        "cpu": [...], "cpu1c": [...],   # column-oriented metric values
        "rss_kb": [...], "rd_kb": [...], "wr_kb": [...],
        "rchar_kb": [...], "wchar_kb": [...],
        "dp": [pid_table_index, ...],   # only present when pid_table has >1 entry
        "dr": [p_records, ...],
        "ir": [[start_cycle, count], ...],  # inactive row ranges (all metrics zero/null)
        "p": [[pid, ...], ...],         # unique pid sets
        "f": [first_cycle, first_ts],   # first row's absolute cycle/ts
      }
    Inactive rows (all 7 metrics null/zero) are collapsed into ranges;
    their ts is interpolated by the front end from surrounding active rows.
    The front end decodes this back to the original row format before use.

    Returns a restore function that reverts the encoding (for use when the
    caller needs to keep the original data intact after serialization).
    """
    schema = data.get("full_cycle_schema") or []
    if not schema:
        return lambda: None
    midx = {f: schema.index(f) for f in schema if f in schema}
    metric_fields = ("cpu", "cpu1c", "rss_kb", "rd_kb", "wr_kb", "rchar_kb", "wchar_kb")
    if not all(f in midx for f in metric_fields):
        return lambda: None

    targets = []
    for process in data.get("processes", []):
        rows = process.get("full_cycles")
        if isinstance(rows, list) and rows:
            targets.append(process)

    if not targets:
        return lambda: None

    results = [_encode_one_process(p["full_cycles"], midx, metric_fields) for p in targets]

    saved = []
    for process, enc in zip(targets, results):
        if enc is None:
            continue
        saved.append((process, process["full_cycles"]))
        process["full_cycles"] = enc
        process["full_cycles_encoded"] = True
    data.setdefault("full_cycles_encoded", True)

    def restore():
        for process, rows in saved:
            process["full_cycles"] = rows
            process.pop("full_cycles_encoded", None)
        data.pop("full_cycles_encoded", None)

    return restore


def _encode_one_process(rows, midx, metric_fields):
    """Encode a single process's full_cycles rows into column-delta format.

    Returns the encoded dict, or None if rows are empty/invalid.
    Pure function: does not mutate the process dict.
    """
    pid_table, pid_index = [], {}
    dc, dt = [], []
    cols = {f: [] for f in metric_fields}
    dp, dr = [], []
    inactive_ranges = []
    prev_cycle = prev_ts = 0
    prev_inactive_start = None
    prev_inactive_count = 0
    prev_inactive_cycle = None
    prev_inactive_pid_idx = None
    prev_inactive_dr = []
    first_cycle = first_ts = None
    metric_idxs = [midx[f] for f in metric_fields]
    pr_idx = midx["p_records"]
    pids_idx = midx["pids"]

    prev_inactive_ts = None
    for row in rows:
        cycle, ts = row[0], row[1]
        if first_cycle is None:
            first_cycle, first_ts = cycle, ts
            prev_cycle, prev_ts = cycle, ts
        has_data = row[pr_idx] not in (None, 0)
        if not has_data:
            for i in metric_idxs:
                v = row[i]
                if v is not None and v != 0:
                    has_data = True
                    break
        raw_pids = row[pids_idx]
        pids_key = tuple(raw_pids) if isinstance(raw_pids, (list, tuple)) else raw_pids
        if pids_key not in pid_index:
            pid_index[pids_key] = len(pid_table)
            pid_table.append(row[midx["pids"]])
        row_pid_idx = pid_index[pids_key]
        if has_data:
            if prev_inactive_start is not None:
                inactive_ranges.append(
                    [prev_inactive_start, prev_inactive_count, prev_inactive_pid_idx, prev_inactive_dr, prev_inactive_dt])
                prev_inactive_start = None
                prev_inactive_count = 0
                prev_inactive_pid_idx = None
                prev_inactive_dr = []
                prev_inactive_dt = []
                prev_inactive_ts = None
            dc.append(cycle - prev_cycle)
            dt.append(ts - prev_ts)
            for f in metric_fields:
                cols[f].append(row[midx[f]])
            dp.append(row_pid_idx)
            dr.append(row[midx["p_records"]])
            prev_cycle, prev_ts = cycle, ts
        else:
            # Close the current range on gap or pid change.
            if prev_inactive_start is not None and (
                    cycle != prev_inactive_cycle + 1 or row_pid_idx != prev_inactive_pid_idx):
                inactive_ranges.append(
                    [prev_inactive_start, prev_inactive_count, prev_inactive_pid_idx, prev_inactive_dr, prev_inactive_dt])
                prev_inactive_start = cycle
                prev_inactive_count = 0
                prev_inactive_pid_idx = row_pid_idx
                prev_inactive_dr = []
                prev_inactive_dt = []
                # Keep prev_inactive_ts so the new range's first dt is
                # relative to the previous range's last ts (not prev_ts).
            if prev_inactive_start is None:
                prev_inactive_start = cycle
                prev_inactive_pid_idx = row_pid_idx
                prev_inactive_dr = []
                prev_inactive_dt = []
                prev_inactive_ts = None
            prev_inactive_dr.append(row[midx["p_records"]])
            prev_inactive_dt.append(ts - (prev_inactive_ts if prev_inactive_ts is not None else prev_ts))
            prev_inactive_count += 1
            prev_inactive_cycle = cycle
            prev_inactive_ts = ts

    if prev_inactive_start is not None:
        inactive_ranges.append(
            [prev_inactive_start, prev_inactive_count, prev_inactive_pid_idx, prev_inactive_dr, prev_inactive_dt])

    enc = {"dc": dc, "dt": dt, "ir": inactive_ranges, "p": pid_table,
           "f": [first_cycle, first_ts]}
    for f in metric_fields:
        enc[f] = cols[f]
    if len(pid_table) > 1:
        enc["dp"] = dp
    enc["dr"] = dr
    return enc


def encode_system_data(data):
    """Compress system full_points, timeline, and cycle_axis into column-delta format.

    full_points (list of dicts with ~17 keys) → column arrays with delta cycle/ts:
      fp_enc = {"dc":[...], "dt":[...], "rid":[...], "v":{field:[...]}, "f":[first_cycle,first_ts]}

    cpu_exceedances.timeline (list of dicts) → column arrays:
      tl_enc = {"dc":[...], "dt":[...], "rid":[...], "cpu_total":[...],
                "cpu_single_core":[...], "cpu_capacity":[...],
                "cpu_user_single_core":[...], "cpu_sys_single_core":[...],
                "cpu_irq_single_core":[...], "cpu_iow_single_core":[...],
                "proc_idx":[index_into_proc_table, ...],
                "proc_table":[[process,...],...],
                "f":[first_cycle,first_ts]}

    cycle_axis (list of [cycle, ts]) → delta arrays:
      ca_enc = {"dc":[...], "dt":[...], "f":[first_cycle,first_ts]}

    Returns a restore function that reverts the encoding (for use when the
    caller needs to keep the original data intact after serialization).
    """
    metric_fields = ("cpu_total", "cpu_user", "cpu_sys", "cpu_iow", "cpu_irq", "cpu_idle",
                     "mem_total_mb", "mem_avail_mb", "mem_free_mb", "mem_used_mb", "mem_percent",
                     "cpu_single_core", "cpu_user_single_core", "cpu_sys_single_core",
                     "cpu_irq_single_core", "cpu_iow_single_core", "cpu_idle_single_core",
                     "cpu_capacity")

    saved = []  # (system_or_merged, key, original_value)

    def _encode_full_points(container):
        points = container.get("full_points")
        if isinstance(points, list) and points and isinstance(points[0], dict):
            dc, dt, rid = [], [], []
            cols = {f: [] for f in metric_fields}
            sg = []
            prev_cycle = prev_ts = 0
            first_cycle = first_ts = None
            for point in points:
                cycle = point.get("cycle")
                ts = point.get("ts")
                if first_cycle is None:
                    first_cycle, first_ts = cycle, ts
                dc.append(cycle - prev_cycle)
                dt.append(ts - prev_ts)
                rid.append(point.get("record_id"))
                for f in metric_fields:
                    cols[f].append(point.get(f))
                sg.append(point.get("segment"))
                prev_cycle, prev_ts = cycle, ts
            enc = {"dc": dc, "dt": dt, "rid": rid, "f": [first_cycle, first_ts]}
            for f in metric_fields:
                enc[f] = cols[f]
            # Preserve segment: as a single value when uniform, or as a column
            # when it varies (e.g. merged_system spans multiple segments).
            unique_sg = set(sg)
            if len(unique_sg) == 1:
                enc["sg"] = sg[0]
            else:
                enc["sgl"] = sg
            for extra in ("cpu_platform", "cpu_detection"):
                if points and points[0].get(extra) is not None:
                    enc[extra] = points[0][extra]
            saved.append((container, "full_points", points))
            container["full_points"] = enc
            container["full_points_encoded"] = True

    def _encode_timeline(system):
        exceed = system.get("cpu_exceedances")
        if not isinstance(exceed, dict):
            return
        timeline = exceed.get("timeline")
        if isinstance(timeline, list) and timeline and isinstance(timeline[0], dict):
            dc, dt, rid = [], [], []
            ct, csc, ccap = [], [], []
            cusc, cssc, cisc, ciwc = [], [], [], []
            pk = []
            proc_table, proc_index = [], {}
            proc_idx = []
            prev_cycle = prev_ts = 0
            first_cycle = first_ts = None
            for event in timeline:
                cycle = event.get("cycle")
                ts = event.get("ts")
                if first_cycle is None:
                    first_cycle, first_ts = cycle, ts
                dc.append(cycle - prev_cycle)
                dt.append(ts - prev_ts)
                rid.append(event.get("record_id"))
                ct.append(event.get("cpu_total"))
                csc.append(event.get("cpu_single_core"))
                ccap.append(event.get("cpu_capacity"))
                cusc.append(event.get("cpu_user_single_core"))
                cssc.append(event.get("cpu_sys_single_core"))
                cisc.append(event.get("cpu_irq_single_core"))
                ciwc.append(event.get("cpu_iow_single_core"))
                pk.append(event.get("peak_comparable"))
                procs = event.get("processes")
                if procs:
                    key = json.dumps(procs, separators=(",", ":"), sort_keys=True)
                    if key not in proc_index:
                        proc_index[key] = len(proc_table)
                        proc_table.append(procs)
                    proc_idx.append(proc_index[key])
                else:
                    proc_idx.append(-1)
                prev_cycle, prev_ts = cycle, ts
            saved.append((exceed, "timeline", timeline))
            exceed["timeline"] = {
                "dc": dc, "dt": dt, "rid": rid,
                "cpu_total": ct, "cpu_single_core": csc, "cpu_capacity": ccap,
                "cpu_user_single_core": cusc, "cpu_sys_single_core": cssc,
                "cpu_irq_single_core": cisc, "cpu_iow_single_core": ciwc,
                "pk": pk,
                "pi": proc_idx, "pt": proc_table,
                "f": [first_cycle, first_ts],
            }
            exceed["timeline_encoded"] = True

    def _encode_cycle_axis(system):
        axis = system.get("cycle_axis")
        if isinstance(axis, list) and axis and isinstance(axis[0], list) and len(axis[0]) == 2:
            dc, dt = [], []
            prev_cycle = prev_ts = 0
            first_cycle = first_ts = None
            for row in axis:
                cycle, ts = row[0], row[1]
                if first_cycle is None:
                    first_cycle, first_ts = cycle, ts
                dc.append(cycle - prev_cycle)
                dt.append(ts - prev_ts)
                prev_cycle, prev_ts = cycle, ts
            saved.append((system, "cycle_axis", axis))
            system["cycle_axis"] = {"dc": dc, "dt": dt, "f": [first_cycle, first_ts]}
            system["cycle_axis_encoded"] = True

    for system in data.get("systems", []):
        _encode_full_points(system)
        _encode_timeline(system)
        _encode_cycle_axis(system)

    # Also encode merged_system if present
    ms = data.get("merged_system")
    if isinstance(ms, dict):
        _encode_full_points(ms)
        _encode_timeline(ms)
        _encode_cycle_axis(ms)

    def restore():
        for container, key, original in saved:
            container[key] = original
            flag_key = key + "_encoded"
            container.pop(flag_key, None)

    return restore


def decode_full_cycles(data):
    """Decode encoded process full_cycles in place (mirrors front-end decodeFullCycles)."""
    schema = data.get("full_cycle_schema") or []
    if not schema:
        return
    midx = {f: i for i, f in enumerate(schema)}
    metric_fields = ("cpu", "cpu1c", "rss_kb", "rd_kb", "wr_kb", "rchar_kb", "wchar_kb")
    if not all(f in midx for f in metric_fields):
        return
    for process in data.get("processes", []):
        enc = process.get("full_cycles")
        if not (isinstance(enc, dict) and isinstance(enc.get("dc"), list)):
            continue
        ranges = enc.get("ir") or []
        first = enc.get("f") or [0, 0]
        # Build active rows with absolute cycle/ts.
        # dc/dt are deltas relative to the previous *active* row, starting
        # from enc["f"] = [first_cycle, first_ts] (the first row of the process).
        active = []
        cycle, ts = first[0], first[1]
        for i in range(len(enc["dc"])):
            cycle += enc["dc"][i]
            ts += enc["dt"][i]
            row = [None] * len(schema)
            row[midx["cycle"]] = cycle
            row[midx["ts"]] = ts
            for f in metric_fields:
                row[midx[f]] = enc[f][i]
            row[midx["pids"]] = enc["p"][enc["dp"][i]] if "dp" in enc else enc["p"][0]
            row[midx["p_records"]] = enc["dr"][i]
            active.append(row)
        # Rebuild full row array, interleaving active rows and inactive ranges
        # in cycle order.  Inactive range ts is reconstructed from per-row dt
        # deltas (rng[4]) starting from the previous emitted row's ts.
        rows = []
        ai = 0
        prev_ts_val = first[1]
        for ri in range(len(ranges)):
            rng = ranges[ri]
            next_cycle = rng[0]
            while ai < len(active) and active[ai][midx["cycle"]] < next_cycle:
                rows.append(active[ai])
                prev_ts_val = active[ai][midx["ts"]]
                ai += 1
            start, count = rng[0], rng[1]
            rng_pids = enc["p"][rng[2]] if len(rng) > 2 and rng[2] < len(enc["p"]) else enc["p"][0]
            rng_dt = rng[4] if len(rng) > 4 else None
            rng_dr = rng[3] if len(rng) > 3 else None
            t = prev_ts_val
            for k in range(count):
                c = start + k
                if rng_dt and k < len(rng_dt):
                    t += rng_dt[k]
                row = [None] * len(schema)
                row[midx["cycle"]] = c
                row[midx["ts"]] = t
                for f in metric_fields:
                    row[midx[f]] = None
                row[midx["pids"]] = rng_pids
                row[midx["p_records"]] = rng_dr[k] if rng_dr and k < len(rng_dr) else 0
                rows.append(row)
            prev_ts_val = t
        while ai < len(active):
            rows.append(active[ai])
            ai += 1
        process["full_cycles"] = rows
        process.pop("full_cycles_encoded", None)
    data.pop("full_cycles_encoded", None)


def decode_system_data(data):
    """Decode encoded system data (full_points, timeline, cycle_axis) in place.

    Mirrors the front-end decodeSystemData: if a system's fields were encoded
    by encode_system_data (detected via *_encoded flags), restore them to the
    original list format. This lets callers like segment_html work with data
    extracted from an HTML payload (which contains the encoded form).
    """
    metric_fields = ("cpu_total", "cpu_user", "cpu_sys", "cpu_iow", "cpu_irq", "cpu_idle",
                     "mem_total_mb", "mem_avail_mb", "mem_free_mb", "mem_used_mb", "mem_percent",
                     "cpu_single_core", "cpu_user_single_core", "cpu_sys_single_core",
                     "cpu_irq_single_core", "cpu_iow_single_core", "cpu_idle_single_core",
                     "cpu_capacity")

    def _decode_points(enc):
        if not (isinstance(enc, dict) and isinstance(enc.get("dc"), list)):
            return None
        points = []
        cycle = ts = 0
        segment = enc.get("sg")
        sgl = enc.get("sgl")  # per-point segment list when segment varies
        extras = {k: enc[k] for k in ("cpu_platform", "cpu_detection") if k in enc}
        for i in range(len(enc["dc"])):
            cycle += enc["dc"][i]
            ts += enc["dt"][i]
            p = {"cycle": cycle, "ts": ts, "record_id": enc["rid"][i], "_pre_rounded": True}
            if sgl is not None:
                p["segment"] = sgl[i]
            elif segment is not None:
                p["segment"] = segment
            p.update(extras)
            for f in metric_fields:
                p[f] = enc[f][i]
            points.append(p)
        return points

    def _decode_timeline(enc):
        if not (isinstance(enc, dict) and isinstance(enc.get("dc"), list)):
            return None
        timeline = []
        cycle = ts = 0
        for i in range(len(enc["dc"])):
            cycle += enc["dc"][i]
            ts += enc["dt"][i]
            e = {"record_id": enc["rid"][i], "cycle": cycle, "ts": ts,
                 "cpu_total": enc["cpu_total"][i], "cpu_single_core": enc["cpu_single_core"][i],
                 "cpu_capacity": enc["cpu_capacity"][i],
                 "cpu_user_single_core": enc["cpu_user_single_core"][i],
                 "cpu_sys_single_core": enc["cpu_sys_single_core"][i],
                 "cpu_irq_single_core": enc["cpu_irq_single_core"][i],
                 "cpu_iow_single_core": enc["cpu_iow_single_core"][i],
                 "peak_comparable": enc["pk"][i] if "pk" in enc else False}
            pi = enc["pi"][i]
            if pi >= 0:
                e["processes"] = enc["pt"][pi]
            timeline.append(e)
        return timeline

    def _decode_axis(enc):
        if not (isinstance(enc, dict) and isinstance(enc.get("dc"), list)):
            return None
        axis = []
        cycle = ts = 0
        for i in range(len(enc["dc"])):
            cycle += enc["dc"][i]
            ts += enc["dt"][i]
            axis.append([cycle, ts])
        return axis

    def _decode_one(system):
        if not isinstance(system, dict):
            return
        if system.get("full_points_encoded"):
            points = _decode_points(system.get("full_points"))
            if points is not None:
                system["full_points"] = points
            system.pop("full_points_encoded", None)
        exceed = system.get("cpu_exceedances")
        if isinstance(exceed, dict) and exceed.get("timeline_encoded"):
            timeline = _decode_timeline(exceed.get("timeline"))
            if timeline is not None:
                exceed["timeline"] = timeline
            exceed.pop("timeline_encoded", None)
        if system.get("cycle_axis_encoded"):
            axis = _decode_axis(system.get("cycle_axis"))
            if axis is not None:
                system["cycle_axis"] = axis
            system.pop("cycle_axis_encoded", None)

    for system in data.get("systems", []):
        _decode_one(system)
    ms = data.get("merged_system")
    if isinstance(ms, dict):
        _decode_one(ms)


def _merged_cpu_peaks(systems):
    """Merge peak events across segments; indices reference the merged timeline."""
    timeline_offset = 0
    events = []
    drops = []
    maximum = None
    rise_count = 0
    drop_count = 0
    for s in systems:
        peaks = s.get("cpu_peaks", {})
        if maximum is None or (peaks.get("maximum") is not None and peaks["maximum"] > (maximum or 0)):
            maximum = peaks.get("maximum")
        for event in peaks.get("events", []):
            shifted = dict(event)
            shifted["index"] = event["index"] + timeline_offset
            if event.get("valley_index") is not None:
                shifted["valley_index"] = event["valley_index"] + timeline_offset
            events.append(shifted)
        for drop in peaks.get("drops", []):
            shifted = dict(drop)
            shifted["index"] = drop["index"] + timeline_offset
            if drop.get("peak_index") is not None:
                shifted["peak_index"] = drop["peak_index"] + timeline_offset
            drops.append(shifted)
        rise_count += peaks.get("rise_count", 0)
        drop_count += peaks.get("drop_count", 0)
        timeline_offset += len(s["cpu_exceedances"]["timeline"])
    first = systems[0].get("cpu_peaks", {}) if systems else {}
    return dict(rise_threshold=first.get("rise_threshold", 20),
                fall_tolerance=first.get("fall_tolerance", 5),
                drop_threshold=first.get("drop_threshold", 20),
                rise_count=rise_count, drop_count=drop_count,
                maximum=maximum, events=events, drops=drops)


def render_document(data):
    data = prepare_display(data)
    trim_full_cycles(data)
    title = str(data["session"].get("name") or "性能采集报告")
    merged_times = data.get("merged_times")
    multi = len(data["systems"]) > 1
    collection_times = []
    if data["session"].get("date_selection_note"):
        collection_times.append('<p>' + esc(data["session"]["date_selection_note"]) + '</p>')
    if multi:
        # Derive header times from all systems' cycle_axis (self-contained);
        # merged_times only drives chart gap annotations.
        all_times = [row[1] for s in data["systems"]
                     for row in s.get("cycle_axis", [])
                     if isinstance(row[1], (int, float)) and math.isfinite(row[1])]
        if all_times:
            start, end = min(all_times), max(all_times)
            total_ms = sum(_segment_span(s) for s in data["systems"])
            label = (f"开始采集时间：{_stamp_text(start)} · 结束采集时间：{_stamp_text(end)}"
                     f" · 采集时长：{_duration_text(total_ms)}")
        else:
            label = time_label({"cycle_axis": []})
    elif data["systems"]:
        label = time_label(data["systems"][0])
    else:
        label = time_label({"cycle_axis": []})
    collection_times.append('<div class="collection-time">' + ''.join(
        '<span>' + esc(part) + '</span>' for part in label.split(' · ')) + '</div>')
    out = ['<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="Content-Security-Policy" content="' + esc(REPORT_CSP) + '"><title>' + esc(title) + ' · 性能分析报告</title><style>' + CSS + '</style></head><body><main><header><h1>性能分析报告</h1><div class="collection-times">' + ''.join(collection_times) + '</div></header>']
    out.append('<noscript><p class="note">JavaScript 已禁用：静态统计、排行榜、关注进程表和全部进程仍可阅读；图表与交互不可用。</p></noscript>')
    if multi:
        out.append(merged_session_html(data))
    else:
        out.extend(segment_html(data, system) for system in data["systems"])
    if not data["systems"]:
        out.append('<section class="panel empty">没有可用采集段，未生成推测数据。</section>')
    out.append('<details class="panel" id="method"><summary>统计口径与数据来源</summary><dl class="method-list">')
    for key, value in data.get("method", {}).items():
        out.append('<dt>' + esc(key) + '</dt><dd>' + esc(value) + '</dd>')
    out.append('</dl><h3>Excel 配置来源</h3><pre>' + esc(json.dumps(data.get("required_source", {}), ensure_ascii=False, indent=2)) + '</pre></details><footer>离线自包含报告 · 图表仅用于观察趋势，精确统计使用全量有效数据</footer></main>')
    restore_fc = encode_full_cycles(data)
    restore_sys = encode_system_data(data)
    out.extend(report_data_scripts(data))
    restore_sys()
    restore_fc()
    out.append('<script>' + JS + '</script></body></html>')
    return ''.join(out)

