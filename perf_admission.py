"""Isolated offline admission reports. No authentication, publishing or store writes.

The report is produced by writing measured values straight into a JoySpace
template that was read as a Slate block tree.  Nothing is converted through
Markdown, so the tables, merged cells, column widths and colours of the
template survive into the published page unchanged.
"""
from __future__ import annotations

from copy import deepcopy
import base64
import io
import json
import math
import os
from pathlib import Path

import perf_slate
from perf_groups import reject_qnx_if_present
from perf_metrics import round_metric, scale_metric
from perf_report_data import KDMIPS_PER_CORE, REQUIRED_PROCESSES, build_report_data

_SCENES = {"background", "foreground", "unknown"}
_GROUP_SCENES = {"前台": "foreground", "后台": "background"}


def _valid(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _values(points, field, divisor=1):
    values = (scale_metric(p.get(field), divisor=divisor) for p in points)
    return sorted(value for value in values if value is not None)


def _rank(values, percent):
    return values[(len(values) * percent + 99) // 100 - 1] if values else None


def _fmt(value):
    value = round_metric(value)
    return format(value, ".2f") if value is not None else ""


def _windows(store, session_id, segments, scenes):
    """Scene ranges come from 关注进程 groups; explicit scenes override a whole segment."""
    windows = {"background": [], "foreground": []}
    sources = []
    explicit = {} if scenes is None else scenes
    for segment in sorted(explicit):
        scene = explicit[segment]
        if scene in windows:
            windows[scene].append((segment, None, None))
        sources.append(f"segment {segment} 显式标注={scene}")
    for group in store.groups(session_id):
        segment = group["segment"]
        start, end = group.get("start"), group.get("end")
        label = group.get("scene", "未标注")
        scene = _GROUP_SCENES.get(label)
        if segment not in segments or segment in explicit or scene is None:
            continue
        windows[scene].append((segment, start, end))
        span = "整段" if start is None and end is None else \
            f"{'' if start is None else start}~{'' if end is None else end}ms"
        sources.append(f"segment {segment} 关注进程“{group['name']}”={label}（{span}）")
    return windows, sources


def _inside(windows, scene, segment, ts):
    for window, start, end in windows[scene]:
        if window != segment:
            continue
        if start is None and end is None:
            return True
        if not _valid(ts):
            continue
        if (start is None or ts >= start) and (end is None or ts <= end):
            return True
    return False


def _statistics(processes, schema, scene, windows, factor, plain=()):
    """Scene windows pick samples; segments in plain contribute every full cycle."""
    other = "foreground" if scene == "background" else "background"
    points = []
    for process in processes:
        for row in process["full_cycles"]:
            point = dict(zip(schema, row))
            if process["segment"] in plain or (
                    _inside(windows, scene, process["segment"], point.get("ts")) and
                    not _inside(windows, other, process["segment"], point.get("ts"))):
                points.append(point)
    cpu, memory = _values(points, "cpu1c"), _values(points, "rss_kb", 1024)
    p95, peak = _rank(cpu, 95), max(cpu) if cpu else None
    k = lambda value: scale_metric(value, factor, 100)
    # Match the focus-process table: physical IO peak in MB/cycle, not MB/s.
    reads, writes = _values(points, "rd_kb", 1024), _values(points, "wr_kb", 1024)
    return [p95, k(p95), peak, k(peak),
            max(memory) if memory else None,
            max(reads) if reads else None, max(writes) if writes else None]


def _chart_runs(points, field, divisor=1):
    """Time-axis runs; missing data and discontinuities never connect."""
    runs, run, previous = [], [], None
    for point in points:
        value = scale_metric(point.get(field), divisor=divisor)
        ts, cycle = point.get("ts"), point.get("cycle")
        valid = value is not None and _valid(ts) and _valid(cycle)
        continuous = (valid and previous is not None and run and
                      point.get("segment") == previous.get("segment") and
                      cycle == previous.get("cycle") + 1 and ts > previous.get("ts"))
        if not continuous and run:
            runs.append(run)
            run = []
        if valid:
            run.append((ts, value))
        previous = point if valid else None
    if run:
        runs.append(run)
    return runs


def _fmt_ts(ts):
    """Format a millisecond timestamp as HH:MM:SS."""
    import time
    return time.strftime("%H:%M:%S", time.localtime(ts / 1000))


def _cjk_font(size):
    """Load a system CJK-capable truetype font, falling back to Pillow default."""
    from PIL import ImageFont
    import sys
    candidates = []
    if sys.platform == "darwin":
        candidates = [
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
            "/Library/Fonts/Arial Unicode.ttf",
        ]
    elif sys.platform == "win32":
        windir = os.environ.get("WINDIR", r"C:\Windows")
        candidates = [
            os.path.join(windir, "Fonts", "msyh.ttc"),
            os.path.join(windir, "Fonts", "msyh.ttf"),
            os.path.join(windir, "Fonts", "simhei.ttf"),
            os.path.join(windir, "Fonts", "simsun.ttc"),
        ]
    else:
        candidates = [
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default(size=size)


def _chart_image(points, field, divisor, title, color, unit=""):
    # Pillow's bundled font keeps offline builds independent of system CJK fonts.
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (perf_slate.CHART_WIDTH, perf_slate.CHART_HEIGHT), "#ffffff")
    draw = ImageDraw.Draw(image)
    font = _cjk_font(14)
    heading = _cjk_font(22)
    small = _cjk_font(12)
    runs = _chart_runs(points, field, divisor)
    values = [value for run in runs for _, value in run]
    # Y axis: linear 0..max mapping (ensures P95/P99 reference lines align with tick labels).
    magnitude = max([0.0] + [abs(value) for value in values]) or 1.0
    low, high = 0.0, 1.0
    span = high - low
    left, top, right, bottom = 90, 60, 1160, 310
    # --- background panel ---
    draw.rectangle((left, top, right, bottom), fill="#fafbfd")
    # --- X axis: time domain from valid points ---
    ts_all = [p.get("ts") for p in points if _valid(p.get("ts"))]
    ts_min, ts_max = (min(ts_all), max(ts_all)) if ts_all else (0, 1)
    ts_span = ts_max - ts_min or 1.0
    # --- grid lines + Y labels ---
    for tick in range(6):
        y = bottom - (bottom - top) * tick / 5
        value = (low + (high - low) * tick / 5) * magnitude
        draw.line((left, y, right, y), fill="#e5eaf1", width=1)
        label = f"{value:.1f}" if value < 100 else f"{value:.0f}"
        draw.text((left - 8, y), label, fill="#526479", font=small, anchor="rm")
    draw.text((left - 8, top - 18), unit, fill="#526479", font=small, anchor="rm")
    # --- segment boundaries ---
    segments = []
    for point in points:
        seg = point.get("segment")
        if not segments or segments[-1][0] != seg:
            segments.append((seg, point.get("ts")))
    for seg, ts in segments[1:]:
        if not _valid(ts):
            continue
        x = left + (right - left) * (ts - ts_min) / ts_span
        draw.line((x, top, x, bottom), fill="#d0d5dd", width=1)
    # --- data lines ---
    position = lambda ts, value: (
        left + (right - left) * (ts - ts_min) / ts_span,
        bottom - (bottom - top) * (value / magnitude - low) / span if magnitude else bottom)
    for run in runs:
        coordinates = [position(ts, value) for ts, value in run]
        if len(coordinates) > 1:
            draw.line(coordinates, fill=color, width=2)
        else:
            x, y = coordinates[0]
            draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill=color)
    # --- peak annotation ---
    if values:
        peak = max(values)
        peak_ts = next(ts for run in runs for ts, value in run if value == peak)
        x, y = position(peak_ts, peak)
        draw.ellipse((x - 5, y - 5, x + 5, y + 5), outline=color, width=2)
        peak_label = f"峰值 {peak:.1f}" if peak < 100 else f"峰值 {peak:.0f}"
        text_w = draw.textlength(peak_label, font=small)
        tx = min(x + 10, right - text_w - 4)
        ty = max(y - 20, top + 2)
        draw.text((tx, ty), peak_label, fill="#172b4d", font=small)
    # --- P95 / P99 reference lines (drawn after data lines & peak so they stay visible) ---
    # Percentiles use the same sample set as the overall table (_values: value-only
    # filter), not the chart's _chart_runs subset (which also requires valid ts/cycle),
    # so the labels match the table exactly.
    stats_values = _values(points, field, divisor) if points else []
    if stats_values and magnitude:
        p95 = _rank(stats_values, 95)
        p99 = _rank(stats_values, 99)
        # Draw P99 first (higher, drawn under P95 label when close).
        y_p99 = None
        if p99 is not None and p99 != p95:
            y_p99 = bottom - (bottom - top) * (p99 / magnitude - low) / span
            for x_start in range(left, right, 8):
                draw.line((x_start, y_p99, x_start + 4, y_p99), fill="#ef4444", width=2)
        y_p95 = bottom - (bottom - top) * (p95 / magnitude - low) / span
        for x_start in range(left, right, 8):
            draw.line((x_start, y_p95, x_start + 4, y_p95), fill="#f59e0b", width=2)
        # Labels use _fmt (2-decimal) to match the overall table exactly.
        label95 = f"P95 {_fmt(p95)}"
        label99 = f"P99 {_fmt(p99)}" if p99 is not None else None
        # Stack labels at top-right; avoid overlap between P95 and P99.
        y_label95 = y_p95 - 18
        y_label99 = y_p99 - 18 if (label99 and y_p99 is not None) else None
        if y_label99 is not None and abs(y_label99 - y_label95) < 16:
            y_label99 = y_label95 - 16
        for label, y_label, color in ((label99, y_label99, "#dc2626"), (label95, y_label95, "#b45309")):
            if label is None or y_label is None:
                continue
            # White halo: draw text in white offset by 1px in 4 directions, then the color on top.
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                draw.text((right - 4 + dx, y_label + dy), label, fill="#ffffff", font=font, anchor="ra")
            draw.text((right - 4, y_label), label, fill=color, font=font, anchor="ra")
    # --- segment labels on X axis ---
    for seg, ts in segments:
        if not _valid(ts):
            continue
        x = left + (right - left) * (ts - ts_min) / ts_span
        draw.text((x + 4, bottom + 8), f"段{seg}", fill="#667085", font=small, anchor="lm")
    # --- X axis time ticks ---
    for tick in range(6):
        ts = ts_min + ts_span * tick / 5
        x = left + (right - left) * tick / 5
        draw.text((x, bottom + 28), _fmt_ts(ts), fill="#526479", font=small, anchor="mt")
    # --- title and footer ---
    draw.text((90, 16), title, fill="#172b4d", font=heading)
    if not values:
        draw.text((620, 185), "无有效样本", fill="#526479", font=heading, anchor="mm")
    sample_note = "时间轴（按采集时间戳线性映射）"
    if len(segments) > 1:
        sample_note += f"；共{len(segments)}段，竖线为段分界"
    if ts_all:
        duration = (ts_max - ts_min) / 1000
        if duration >= 60:
            sample_note += f"；总时长 {duration / 60:.1f} 分钟"
        else:
            sample_note += f"；总时长 {duration:.1f} 秒"
    draw.text((625, 372), sample_note, fill="#667085", font=small, anchor="mm")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return dict(type="image", src=perf_slate.PNG_PREFIX + base64.b64encode(buffer.getvalue()).decode("ascii"),
                width=perf_slate.CHART_WIDTH, height=perf_slate.CHART_HEIGHT, children=[{"text": ""}])


def _with_charts(layout, points):
    charts = [
        _chart_image(points, "cpu_single_core", 1, "总 CPU 占用（单核 %）", "#2563eb", "CPU %"),
        _chart_image(points, "mem_used_mb", 1024, "整机已用内存（GB）", "#059669", "GB"),
    ]
    placeholders = {"【折线图占位】各进程 CPU 占用 + 总 CPU 折线图", "【折线图占位】内存占用折线图"}
    result, inside = [], False
    for block in layout.blocks:
        if (block.get("type") == "list" and block.get("header") == 2 and
                perf_slate.label(perf_slate.text_of(block)) == perf_slate.label(perf_slate.H_PROCESS)):
            inside = False
        if inside and block.get("type") == "p" and perf_slate.text_of(block).strip() in placeholders:
            continue
        result.append(block)
        if block is layout.overall:
            result.extend(charts)
            inside = True
    return result


def _write(path, content):
    if path.is_symlink():
        raise ValueError("输出文件不能是符号链接")
    path.write_bytes(content)


def build_admission(store, session_id, template: list, output_dir: Path,
                    scenes: dict[int, str] | None = None, factor: float | None = None,
                    *, dates=None) -> dict:
    """Fill the template block tree and write report.json.

    Returns the filled blocks, a sandbox-safe preview and the warnings.

    Scenes are optional: foreground/background ranges are read from the session's
    关注进程 groups (scene 前台/后台 plus their millisecond range) and filled into
    section 5.2. An explicit scenes mapping still overrides a whole segment.
    Segments without any 前台/后台 label are not discarded: their full cycles are
    filed independently into each column group whose Excel requirement is Y
    (D=Y → 前台top-app, E=Y → 后台常驻服务); dual-Y rows fill both sides.
    Columns 4 and 5 transcribe those same Excel flags verbatim.
    Invalid templates, scenes or factors raise ValueError before output.
    K列采用与离线报告同一个默认系数（KDMIPS_PER_CORE），显式factor可覆盖；
    仅CPU缺失时K才留空，不以零代填。
    Group scene配置在独立快照中读取，样本仍来自同一份一致性报告数据。
    """
    reject_qnx_if_present(store, session_id)
    from perf_report_dates import validate_dates
    dates = validate_dates(store, session_id, dates)
    if factor is not None and (not _valid(factor) or factor <= 0):
        raise ValueError("factor必须是显式正有限数值或None")
    # K列不留空：未显式给出系数时沿用离线报告同一个常量，使5.2与“当前实测”逐行可比。
    default_factor = factor is None
    if default_factor:
        factor = KDMIPS_PER_CORE
    factor = round_metric(factor)
    if scenes is not None and (not isinstance(scenes, dict) or any(type(k) is not int for k in scenes) or
                               any(not isinstance(v, str) or v not in _SCENES for v in scenes.values())):
        raise ValueError("scenes可省略；给出时每段必须是background/foreground/unknown")
    names = [entry["name"] for entry in REQUIRED_PROCESSES]
    layout = perf_slate.validate_template(deepcopy(template))
    options = {} if dates is None else {"dates": dates}
    data = build_report_data(store, session_id, include_full_system=True, **options)
    segments = {s["segment"] for s in data["systems"]}
    if scenes is not None and set(scenes) - segments:
        raise ValueError("scenes包含未观测的segment，不允许额外段")
    if [r["name"] for r in data["required"]] != names:
        raise ValueError("报告可靠匹配清单版本不符")
    schema = data["full_cycle_schema"]
    if not {"cpu1c", "rss_kb", "cycle", "ts"}.issubset(schema):
        raise ValueError("全量进程周期schema缺少必要字段")
    windows, sources = _windows(store, session_id, segments, scenes)
    # Segments nobody labelled still carry real samples; they are filed by the
    # Excel 前台需求/后台需求 flags instead of being dropped. An explicit
    # scenes["unknown"] is a deliberate refusal to classify, so it stays out.
    labelled = {s for entries in windows.values() for s, _, _ in entries}
    unlabelled = segments - labelled - set(scenes or ())
    warnings = [
        "CPU采用单核口径，可超过100%；P95/P99按全量有效样本最近秩重算，不平均各段分位数。",
        "缺失指标留空，不以零、整机CPU或其他字段代填；内存按1024换算，进程使用RSS。",
        "IO读/写填物理IO周期增量峰值（rd_kb/wr_kb÷1024，MB/周期），与关注进程一致；"
        "模板IO列虽标为MB/S，实测并非速率，与标准MB/s单位不同，不做红绿阈值判定。",
        "场景取自关注进程分组的前台/后台标注及其时间范围，CPU活跃不代表前后台；"
        "已标注段内未被时间范围覆盖的区间不进入前后台统计，前后台重叠区间双向剔除。",
        "第4、5列前台需求/后台需求按Excel准入清单原样填入，不做推断；模板中已人工填写的单元格保持原样。",
        "进程有有效实测时，需求非Y的一侧填-；无有效实测保持空白，适用侧缺失指标仍留空。",
        "实测值按各侧对应标准比较：超标红色、低于标准绿色、等于标准或无数值标准保持默认色。",
        "峰值原因与准入结论保留人工判断，不自动推断。",
    ]
    warnings.append("场景来源：" + "；".join(sources) if sources else
                    "未检测到前台/后台场景标注。")
    if unlabelled:
        warnings.append(
            "未标注场景的段（" + "、".join(f"segment {s}" for s in sorted(unlabelled)) +
            "）按Excel需求列归档：后台需求Y计入后台常驻服务列，前台需求Y计入前台top-app列，"
            "双Y时同一段实测分别填入两侧；该段取整段全部周期，与离线报告“当前实测”同一算法。")
    both = sorted({s for s, _, _ in windows["background"]} & {s for s, _, _ in windows["foreground"]})
    if both:
        warnings.append("前后台标注共存的段：" + "、".join(f"segment {s}" for s in both) +
                        "；重叠时间点不计入任一场景。")
    warnings.append(f"K为派生估算：CPU/100×{factor}，不是独立实测；" +
                    (f"沿用离线报告默认系数{KDMIPS_PER_CORE}，未提供自定义系数。" if default_factor
                     else "该系数来自本次请求。"))
    full = [p for system in data["systems"] for p in system["full_points"]]
    overall_rows = perf_slate.rows_of(layout.overall)
    for row, field, divisor in ((overall_rows[1], "cpu_single_core", 1),
       (overall_rows[2], "mem_used_mb", 1024)):
        values = _values(full, field, divisor)
        perf_slate.write_row(row, [_fmt(_rank(values, q)) for q in (95, 99)], 1)
        warnings.append(f"系统{field}有效样本 {len(values)}/{len(full)}。")
    by_id = {p["id"]: p for p in data["processes"]}
    required_by_name = {r["name"]: r for r in data["required"]}
    # Index all processes by name per segment for template rows that are not
    # in the 81-process required list (e.g. legacy names kept in the template).
    processes_by_segment = {}
    for p in data["processes"]:
        processes_by_segment.setdefault(p["segment"], {})[p["name"]] = p
    matched = []
    for required in data["required"]:
        # dp_only processes are filtered from the payload; skip missing ids.
        processes = [by_id[pid] for pid in required["matches"] if pid in by_id]
        matched.append(processes)
    for name in layout.names:
        row = layout.process_row(name)
        required = required_by_name.get(name)
        if required is not None:
            processes = [by_id[pid] for pid in required["matches"] if pid in by_id]
            source = required.get("budgets") or {}
        else:
            # Template-only row (not in the 81-process list): find matching
            # processes across all segments by exact name.
            processes = [processes_by_segment[s][name] for s in sorted(processes_by_segment)
                         if name in processes_by_segment[s]]
            source = {}
        # Columns 4 and 5 transcribe Excel verbatim, but never overwrite a cell a
        # human already filled in the template.
        cells = perf_slate.cells_of(row)
        for column, key in ((perf_slate.FG_NEED_COLUMN, "D"),
                            (perf_slate.BG_NEED_COLUMN, "E")):
            if not perf_slate.text_of(cells[column]).strip():
                perf_slate.write_row(row, [source.get(key, "")], column)
        statistics = {
            scene: _statistics(processes, schema, scene, windows, factor, unlabelled)
            for scene in ("background", "foreground")
        }
        has_data = any(value is not None for values in statistics.values() for value in values)
        for scene, offset, requirement, columns in (
                ("background", perf_slate.BACKGROUND_OFFSET, "E", "FGHIJKL"),
                ("foreground", perf_slate.FOREGROUND_OFFSET, "D", "MNOPQRS")):
            # Template-only rows (no Excel budget) fill both sides with measured
            # values; the requirement flags are empty so neither side is excluded.
            applicable = source.get(requirement) == "Y" if source else True
            values = statistics[scene] if applicable else [None] * len(perf_slate.METRICS)
            texts = [_fmt(value) for value in values] if applicable or not has_data else ["-"] * len(values)
            colors = []
            for value, key in zip(values, columns):
                value, limit = round_metric(value), round_metric(source.get(key))
                color = None
                # IO budgets are MB/s, but measured peaks are MB/cycle.
                if key not in "KLRS" and _valid(value) and _valid(limit):
                    if value > limit:
                        color = perf_slate.HIGH_COLOR
                    elif value < limit:
                        color = perf_slate.LOW_COLOR
                colors.append(color)
            perf_slate.write_row(row, texts, offset, colors=colors)
    covered = sum(any(p["p_records"] for p in group) for group in matched)
    warnings.append(f"可靠匹配采集覆盖：{covered}/{len(data['required'])}；歧义候选不参与；WebView仅精确匹配或唯一完整服务名补全匹配参与统计。")
    missing = [r["name"] for r, group in zip(data["required"], matched) if not any(p["p_records"] for p in group)]
    if missing:
        warnings.append("未可靠采集：" + "、".join(missing))

    warnings.append("5.1趋势图依次为总CPU（单核%，可超过100%）和整机已用内存（MB÷1024，GB）；"
                    "横轴为采集时间戳（HH:MM:SS），按时间线性映射；缺值、缺周期、时间不递增及段间断线，不补零；"
                    "橙色虚线为P95参考，圆圈标注峰值。")
    if dates is not None:
        warnings.insert(0, data["session"]["date_selection_note"])
    blocks = _with_charts(layout, full) + perf_slate.note_blocks(warnings)
    perf_slate.validate_tree(blocks, allow_images=True)
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    _write(output_dir / "report.json",
           json.dumps(blocks, ensure_ascii=False, indent=2).encode("utf-8"))
    return dict(blocks=blocks, html=perf_slate.to_html(blocks), warnings=warnings)