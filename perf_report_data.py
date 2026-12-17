"""Exact, offline report payloads; no runtime spreadsheet or persistent writes.

build_report_data(store, session_id) requires Store.connect and Store._sample.
Only connection-local SQLite temporary tables are written. Public payload version 1.
"""
import hashlib
import itertools
import json
import math
import posixpath
import re
import time
import zlib
from concurrent.futures import CancelledError
from collections import Counter, defaultdict

from perf_groups import reject_qnx_session
from perf_metrics import (
    METHOD, metadata, to_kdmips, system_cpu_reference, cpu_reference_note,
    round_metric, scale_metric, subtract_metric, sum_metrics, register_metric_sql,
)


KDMIPS_PER_CORE = 28.75

# Bump when report data semantics change (statistics, process merge, peaks, etc.).
# Cached payloads from a different version are discarded and rebuilt.
DATA_CACHE_VERSION = "8"


EXCEL_SOURCE = {
    "file": "8255内部-资源分布策略.xlsx", "sheet": "Sheet1",
    "sha256": "joyspace-sheet-F3w6YLO1OSknUuaIp0Sg",
    "url": "https://joyspace.jd.com/sheets/F3w6YLO1OSknUuaIp0Sg",
    "columns": {"module": "A", "business": "B", "name": "C",
                "foreground_need": "D", "background_need": "E",
                "background_p95_pct": "F", "background_p95_k": "G",
                "background_peak_pct": "H", "background_peak_k": "I",
                "background_mem_mb": "J", "background_io_read": "K",
                "background_io_write": "L",
                "foreground_p95_pct": "M", "foreground_p95_k": "N",
                "foreground_peak_pct": "O", "foreground_peak_k": "P",
                "foreground_mem_mb": "Q", "foreground_io_read": "R",
                "foreground_io_write": "S"},
}


def _load_required_processes():
    """Load the required-process list from the JoySpace sheet cache.

    The cache is bundled at build time and refreshed at runtime when the
    remote sheet is reachable and changed. Falls back to the bundled copy
    when the network or JoySpace is unavailable.
    """
    try:
        from perf_joyspace import read_process_sheet
        rows = read_process_sheet(refresh=False)
        if not rows:
            raise ValueError("empty process list")
        return tuple(
            dict(excel_row=item["excel_row"], module=item["module"],
                 business=item["business"], name=item["name"],
                 budgets=item.get("budgets") or {},
                 truncated=item["name"].startswith("com.android.webview:"))
            for item in rows
        )
    except Exception:
        # Last resort: read the cache file directly without any JoySpace dependency.
        try:
            import json as _json
            import sys as _sys
            from pathlib import Path as _Path
            if getattr(_sys, "frozen", False):
                _base = _Path(getattr(_sys, "_MEIPASS", _Path(_sys.executable).parent / "_internal"))
            else:
                _base = _Path(__file__).resolve().parent
            cache = _base / "data" / "process_sheet_cache.json"
            with open(cache, "rb") as stream:
                data = _json.loads(stream.read().decode("utf-8"))
            rows = data.get("processes") if isinstance(data, dict) else None
            if not isinstance(rows, list) or not rows:
                raise ValueError("empty cache")
            return tuple(
                dict(excel_row=item["excel_row"], module=item["module"],
                     business=item["business"], name=item["name"],
                     budgets=item.get("budgets") or {},
                     truncated=item["name"].startswith("com.android.webview:"))
                for item in rows
            )
        except (OSError, ValueError, UnicodeError, KeyError, TypeError):
            raise RuntimeError("关注进程列表不可用：无法读取 JoySpace 表格且本地缓存缺失。") from None


REQUIRED_PROCESSES = _load_required_processes()

# Fold the JoySpace sheet version into the cache key so that any change to the
# sheet (add/remove/rename/module reassignment) automatically invalidates
# cached payloads without a manual DATA_CACHE_VERSION bump.
# The revision is a CONTENT hash of the process list, NOT the updated_at
# timestamp: JoySpace bumps updated_at on cosmetic edits (formatting, comments)
# that don't change the process definitions.  Only real content changes
# (module/business/name/row) produce a new revision and trigger the
# incremental required-rebuild.
def _sheet_cache_meta():
    """Return (updated_at, content_hash) from the process sheet cache file."""
    try:
        import json as _json
        import sys as _sys
        from pathlib import Path as _Path
        if getattr(_sys, "frozen", False):
            _base = _Path(getattr(_sys, "_MEIPASS", _Path(_sys.executable).parent / "_internal"))
        else:
            _base = _Path(__file__).resolve().parent
        with open(_base / "data" / "process_sheet_cache.json", "rb") as _stream:
            _data = _json.loads(_stream.read().decode("utf-8"))
        _updated = _data.get("updated_at") if isinstance(_data, dict) else ""
        if not isinstance(_updated, str):
            _updated = ""
    except Exception:
        _updated = ""
    _hash = hashlib.sha256(
        "|".join(
            f'{p["excel_row"]}:{p["module"]}:{p["business"]}:{p["name"]}:{json.dumps(p.get("budgets") or {}, sort_keys=True, separators=(",", ":"))}'
            for p in REQUIRED_PROCESSES
        ).encode("utf-8")
    ).hexdigest()[:12]
    return _updated, _hash


_SHEET_UPDATED_AT, _REQUIRED_HASH = _sheet_cache_meta()

# Minimum seconds between remote JoySpace pulls on report open.  Each report
# open triggers a pull only when this interval has elapsed since the last one.
_SHEET_PULL_INTERVAL = 180

# Track the last-seen cache file mtime so we only re-read when the file changed.
# The revision is the content hash; updated_at is tracked separately so the
# JoySpace pull logic can decide whether to re-fetch the remote sheet.
_sheet_meta_cache = {"mtime": 0, "revision": _REQUIRED_HASH, "updated_at": _SHEET_UPDATED_AT,
                     "last_pull": 0}


def _current_sheet_revision():
    """Return the current sheet content-hash revision.

    Called on every report open (build_report_data / render_report).  The
    remote JoySpace pull is triggered when the interval since the last pull
    exceeds _SHEET_PULL_INTERVAL seconds — so every report open eventually
    refreshes the sheet, but repeated opens within the interval skip the
    network round-trip.  read_process_sheet only rewrites the cache file
    when the remote content actually changed.

    The revision is the content hash of the process list (module/business/
    name/row).  An updated_at-only change (cosmetic edit) does NOT trigger
    a rebuild — only real content changes do.
    """
    global REQUIRED_PROCESSES
    import os as _os
    import sys as _sys
    import time as _time
    from pathlib import Path as _Path
    try:
        if getattr(_sys, "frozen", False):
            _base = _Path(getattr(_sys, "_MEIPASS", _Path(_sys.executable).parent / "_internal"))
        else:
            _base = _Path(__file__).resolve().parent
        _path = _base / "data" / "process_sheet_cache.json"
        _mtime = _os.path.getmtime(_path)
        _now = _time.monotonic()
        _pull_due = _now - _sheet_meta_cache.get("last_pull", 0) >= _SHEET_PULL_INTERVAL
        if _pull_due:
            _sheet_meta_cache["last_pull"] = _now
            # _load_required_processes → read_process_sheet(refresh=False)
            # pulls from JoySpace; the cache file is rewritten only when the
            # remote content differs from the local copy.
            try:
                REQUIRED_PROCESSES = _load_required_processes()
            except Exception:
                pass
            _mtime = _os.path.getmtime(_path)
        if _mtime != _sheet_meta_cache["mtime"]:
            _sheet_meta_cache["mtime"] = _mtime
            if not _pull_due:
                # Cache file changed externally (or first call) — reload from disk.
                try:
                    REQUIRED_PROCESSES = _load_required_processes()
                except Exception:
                    pass
            _updated, _hash = _sheet_cache_meta()
            _sheet_meta_cache["updated_at"] = _updated
            _sheet_meta_cache["revision"] = _hash
    except Exception:
        pass
    return _sheet_meta_cache["revision"]

PROCESS_FIELDS = ("cpu", "cpu1c", "rss_kb", "rd_kb", "wr_kb", "rchar_kb", "wchar_kb")
SYSTEM_FIELDS = ("cpu_total", "cpu_user", "cpu_sys", "cpu_iow", "cpu_irq", "cpu_idle",
                 "mem_total_mb", "mem_avail_mb", "mem_free_mb", "mem_used_mb", "mem_percent")
SYSTEM_CPU_SINGLE_FIELDS = {field: "cpu_single_core" if field == "cpu_total" else field + "_single_core"
                            for field in SYSTEM_FIELDS if field.startswith("cpu")}
INCREMENTS = frozenset(PROCESS_FIELDS[3:])
FULL_CYCLE_SCHEMA = (
    "cycle", "ts", *PROCESS_FIELDS, "pids", "p_records",
)
# Per-event process attribution is ranked by delta then truncated to this many.
PEAK_PROCESSES_LIMIT = 50


def _number(value):
    return round_metric(value)


def _sum(values):
    return sum_metrics(values)


def _percent(count, total):
    return scale_metric(count, 100, total)


def _metric_metadata(field):
    if field in SYSTEM_CPU_SINGLE_FIELDS.values():
        original = next(key for key, value in SYSTEM_CPU_SINGLE_FIELDS.items() if value == field)
        return dict(_metric_metadata(original), note="单核口径，逐样本按满载值换算；无法换算留空")
    if field == "cpu_idle":
        return {"label": "空闲", "unit": "%", "note": "每条 S 样本按 100 - cpu_total 计算"}
    if field == "mem_remaining_mb":
        return {"label": "剩余内存（总量−已用）", "unit": "MB", "note": "逐样本按总内存−已用内存计算；sysmonitor 对应可用内存，Top 对应其 used 的剩余量，不等同于统一的 MemFree 口径"}
    if field == "mem_used_mb":
        return {"label": "已用内存", "unit": "MB", "note": "sysmonitor：MemTotal - MemAvailable，含不可回收部分，不把可回收 cache 算作已用；Top：直接使用 Mem 行的 used，不等同于 sysmonitor 口径"}
    if field == "mem_percent":
        return {"label": "系统内存使用率", "unit": "%", "note": "已用内存 / 总内存 × 100，仅 total > 0；sysmonitor 已用为 MemTotal - MemAvailable，Top 已用为 Mem 行的 used"}
    return metadata(field)


def _insert_values(db, scope, values, active=False):
    # Only finite, rounded metrics enter the connection-local statistics table.
    db.executemany("INSERT INTO report_values VALUES (?,?,?,?)",
                   ((scope, field, value, int(active))
                    for field, raw in values.items()
                    if (value := round_metric(raw)) is not None))


def _collect_values(scope, values, active=False):
    """Return a list of (scope, field, value, active) tuples for batch insert.

    Values are already rounded by _process_cycle/_build_system; no re-rounding.
    """
    a = int(active)
    return [(scope, field, value, a)
            for field, value in values.items()
            if value is not None]


def _statistics(db, scopes, active=False):
    """Statistics via index-ordered scans.

    One GROUP BY pass for count/min/avg/max/sum, then two OFFSET index range
    scans per (scope,field) pair for p95/p99.  The (scope,field,value) index
    makes both passes sort-free.

    When active=True, reads from report_active_values (a pre-filtered copy of
    report_values WHERE active=1) instead of scanning report_values with a
    WHERE clause.  This avoids re-scanning 39M+ rows to filter active=1.
    """
    result = {scope: {field: dict(_metric_metadata(field), count=0, min=None,
                                 avg=None, p95=None, p99=None, max=None,
                                 **({"total": None} if field in INCREMENTS else {}))
                      for field in fields} for scope, fields in scopes.items()}
    table = "report_active_values" if active else "report_values"
    # One GROUP BY pass for aggregates (index-ordered, no external sort).
    sum_col = ",SUM(value)" if any(f in INCREMENTS for fields in scopes.values() for f in fields) else ""
    for scope, field, count, low, avg, high, *rest in db.execute(
            f"SELECT scope,field,COUNT(*),MIN(value),AVG(value),MAX(value){sum_col} "
            f"FROM {table} GROUP BY scope,field"):
        if scope not in result or field not in result[scope]:
            continue
        metric = result[scope][field]
        metric.update(count=count, min=_number(low), avg=_number(avg), max=_number(high))
        if field in INCREMENTS and rest:
            metric["total"] = _number(rest[0])
    # Percentile offsets via index range scans; p95 and p99 in one query.
    for scope, fields in scopes.items():
        for field in fields:
            metric = result[scope][field]
            count = metric["count"]
            if not count:
                continue
            p95_rank = (95 * count + 99) // 100
            p99_rank = (99 * count + 99) // 100
            base = f"FROM {table} WHERE scope=? AND field=?"
            p95, p99 = db.execute(
                f"SELECT (SELECT value {base} ORDER BY value LIMIT 1 OFFSET ?),"
                f"       (SELECT value {base} ORDER BY value LIMIT 1 OFFSET ?)",
                (scope, field, p95_rank - 1, scope, field, p99_rank - 1)).fetchone()
            metric.update(p95=_number(p95), p99=_number(p99))
    return result


def _sample(store, points, count, fields):
    """Attach runs to the full stream BEFORE delegating to Store's sampler."""
    def marked():
        n_fields = len(fields)
        run_keys = ["_run_" + f for f in fields]
        runs = [0] * n_fields
        prev_segment = prev_cycle = prev_ts = None
        prev_vals = [None] * n_fields
        has_prev = False
        for index, point in enumerate(points):
            # point is a fresh dict from the caller's generator; mutate in place.
            segment = point["segment"]
            cycle = point["cycle"]
            ts = point.get("ts")
            if has_prev:
                consecutive = (segment == prev_segment and cycle == prev_cycle + 1
                               and ts is not None and prev_ts is not None and ts > prev_ts)
                for i in range(n_fields):
                    if not consecutive or point.get(fields[i]) is None or prev_vals[i] is None:
                        runs[i] += 1
                    point[run_keys[i]] = runs[i]
            else:
                for i in range(n_fields):
                    point[run_keys[i]] = 0
            point["_pre_rounded"] = True
            point["_id"] = index
            yield point
            prev_segment, prev_cycle, prev_ts = segment, cycle, ts
            prev_vals = [point.get(fields[i]) for i in range(n_fields)]
            has_prev = True
    extra = tuple(field for field in SYSTEM_CPU_SINGLE_FIELDS.values() if field in fields)
    return store._sample(marked(), count, 600, extra_metrics=extra, _id_key="_id")


_PROCESS_PARSED_FIELDS = ("f_cpu", "f_cpu1c", "f_rss_kb", "f_rd_kb", "f_wr_kb", "f_rchar_kb", "f_wchar_kb")


def _round_parsed(v):
    """Round a pre-extracted REAL value; None/NaN/Inf become None."""
    if v is None:
        return None
    t = type(v)
    if t is float:
        if not math.isfinite(v):
            return None
        r = round(v, 2)
        return (r or 0.0) if v == r and abs(v) < 1e15 else round_metric(v)
    if t is int:
        r = round(v, 2)
        return (float(r) or 0.0) if v == r and abs(v) < 1e15 else round_metric(v)
    return None


def _process_cycle(rows):
    """Merge one cycle's P/DP rows into a single aggregate sample.

    Fast path: the overwhelmingly common case is one PID with one P record.
    Detect that shape without building defaultdict/set/list intermediates and
    read the seven fields directly from pre-extracted columns (no json.loads).
    """
    n = len(rows)
    # Fast path: exactly one P row (no DP, no duplicates).
    if n == 1 and rows[0]["kind"] == "P":
        row = rows[0]
        pid = row["pid"]
        # Pre-extracted f_* columns; _round_parsed is the inline fast path.
        values = {field: _round_parsed(row[pf]) for field, pf in zip(PROCESS_FIELDS, _PROCESS_PARSED_FIELDS)}
        ts = row["ts"]
        return ([row["cycle"], ts, *values.values(),
                 [pid] if pid is not None else [], [], 1, 0,
                 row["id"], row["id"], False], values)
    members = defaultdict(list)
    p_count = dp_count = 0
    timestamps, ids = set(), []
    for row in rows:
        members[row["pid"]]  # DP-only members are observed, not invented P rows.
        timestamps.add(row["ts"])
        ids.append(row["id"])
        if row["kind"] == "P":
            p_count += 1
            members[row["pid"]].append(
                {field: _round_parsed(row[pf]) for field, pf in zip(PROCESS_FIELDS, _PROCESS_PARSED_FIELDS)})
        else:
            dp_count += 1
    pids = sorted(members, key=lambda pid: (pid is None, pid or 0))
    duplicates = [pid for pid in pids if len(members[pid]) > 1]
    values = {}
    for field in PROCESS_FIELDS:
        values[field] = None if duplicates or None in members else _sum(
            _number(records[0].get(field)) if records else None
            for records in members.values())
    ts = next(iter(timestamps)) if len(timestamps) == 1 else None
    return [rows[0]["cycle"], ts, *values.values(), pids, duplicates, p_count,
            dp_count, min(ids), max(ids), len(timestamps) != 1], values


def _required(processes, segments):
    by_segment = defaultdict(dict)
    for process in processes:
        by_segment[process["segment"]][process["name"]] = process
    required = []
    for entry in REQUIRED_PROCESSES:
        item = dict(entry, matches=[], candidates=[], segments=[])
        target = entry["name"]
        for segment in segments:
            names = by_segment[segment]
            matches, candidates, mode = [], [], None
            if target in names:
                matches, mode = [names[target]], "exact"
            elif entry["truncated"]:
                candidates = [p for name, p in names.items() if isinstance(name, str)
                              and "webview" in name and len(name) >= 15
                              and (name.startswith(target) or target.startswith(name))]
                mode = "candidate" if candidates else None
                # A spreadsheet prefix is not proof of identity. Only promote a
                # unique, complete service name; shorter/ambiguous names stay pending.
                if len(candidates) == 1 and re.fullmatch(
                        re.escape(target) + r"\.SandboxedProcessService[0-9]*(?::[0-9]+)?",
                        candidates[0]["name"]):
                    matches, candidates, mode = candidates, [], "prefix"
            else:
                base = posixpath.basename(target) if target.startswith("/") else target
                candidates = [p for name, p in names.items() if isinstance(name, str)
                              and (target.startswith("/") or name.startswith("/"))
                              and (posixpath.basename(name) if name.startswith("/") else name) == base]
                owners = [e for e in REQUIRED_PROCESSES if not e["truncated"]
                          and (posixpath.basename(e["name"]) if e["name"].startswith("/") else e["name"]) == base]
                # Exact ownership is never stolen by another row's basename alias.
                occupied = {e["name"] for e in REQUIRED_PROCESSES if e["name"] in names}
                if len(candidates) == len(owners) == 1 and candidates[0]["name"] not in occupied:
                    matches, candidates, mode = candidates, [], "basename"
                elif candidates:
                    mode = "ambiguous"
            status = ("collected" if any(p["p_records"] for p in matches) else
                      "dp_only" if matches else "pending_confirmation" if candidates else "missing")
            matched_ids = [p["id"] for p in matches]
            candidate_ids = [p["id"] for p in candidates]
            item["segments"].append(dict(segment=segment, status=status, match=mode,
                                         process_ids=matched_ids, candidate_ids=candidate_ids))
            item["matches"].extend(matched_ids)
            item["candidates"].extend(candidate_ids)
            for process in matches:
                process["required_rows"].append(entry["excel_row"])
        states = {s["status"] for s in item["segments"]}
        item["status"] = next((s for s in ("collected", "dp_only", "pending_confirmation") if s in states), "missing")
        item["missing"] = not bool(item["matches"])
        required.append(item)
    return required


def _prepare(db, session_id, dates=None):
    from perf_report_dates import date_filter
    predicate = date_filter(db, session_id, dates)
    register_metric_sql(db)
    # One session scan; indices/sorts live only in this connection's temp database.
    db.execute("CREATE TEMP TABLE report_source AS SELECT id,segment,cycle,ts,kind,pid,name,source,line,data FROM records WHERE session=?" + predicate, (session_id,))
    db.execute("CREATE INDEX temp.report_identity ON report_source(kind,segment,name,cycle,id)")
    db.execute("CREATE INDEX temp.report_segment_cycle ON report_source(segment,cycle,id)")
    # Pre-extract frequently-used JSON fields so the Python hot loops can skip
    # json.loads entirely.  One SQL pass replaces millions of per-row parses.
    db.execute(
        "CREATE TEMP TABLE report_parsed AS "
        "SELECT id,kind,segment,cycle,ts,pid,name,source,line,"
        "json_extract(data,'$.cpu') AS f_cpu,"
        "json_extract(data,'$.cpu1c') AS f_cpu1c,"
        "json_extract(data,'$.rss_kb') AS f_rss_kb,"
        "json_extract(data,'$.rd_kb') AS f_rd_kb,"
        "json_extract(data,'$.wr_kb') AS f_wr_kb,"
        "json_extract(data,'$.rchar_kb') AS f_rchar_kb,"
        "json_extract(data,'$.wchar_kb') AS f_wchar_kb,"
        "json_extract(data,'$.cpu_total') AS f_cpu_total,"
        "json_extract(data,'$.cpu_user') AS f_cpu_user,"
        "json_extract(data,'$.cpu_sys') AS f_cpu_sys,"
        "json_extract(data,'$.cpu_iow') AS f_cpu_iow,"
        "json_extract(data,'$.cpu_irq') AS f_cpu_irq,"
        "json_extract(data,'$.mem_total_mb') AS f_mem_total_mb,"
        "json_extract(data,'$.mem_avail_mb') AS f_mem_avail_mb,"
        "json_extract(data,'$.mem_free_mb') AS f_mem_free_mb,"
        "json_extract(data,'$.mem_used_mb') AS f_mem_used_mb,"
        "json_extract(data,'$.cpu_capacity') AS f_cpu_capacity,"
        "json_extract(data,'$.cpu_single_core') AS f_cpu_single_core,"
        "json_extract(data,'$.source_format') AS f_source_format "
        "FROM report_source WHERE kind IN ('P','DP','S')")
    db.execute("CREATE INDEX temp.report_parsed_identity ON report_parsed(kind,segment,name,cycle,id)")
    db.execute("CREATE INDEX temp.report_parsed_segment_cycle ON report_parsed(segment,cycle,id)")
    db.execute("CREATE TEMP TABLE report_values(scope TEXT,field TEXT,value REAL,active INTEGER)")
    db.execute("CREATE INDEX temp.report_values_scope_field ON report_values(scope,field,value)")
    db.execute("CREATE TEMP TABLE report_points(scope TEXT,id INTEGER,segment INTEGER,cycle INTEGER,data TEXT)")
    db.execute("CREATE INDEX temp.report_point_scope ON report_points(scope,id)")


def _progress_reporter(progress=None, cancelled=None):
    last_stage, last_sent = None, 0

    def report(stage, completed=None, total=None):
        nonlocal last_stage, last_sent
        if cancelled is not None and cancelled():
            raise CancelledError()
        now = time.monotonic()
        if progress is not None and (stage != last_stage or now - last_sent >= 0.2 or
                                     (total is not None and completed == total)):
            progress(dict(stage=stage, completed=completed, total=total))
            last_stage, last_sent = stage, now
    return report


def build_report_data(store, session_id, progress=None, cancelled=None, include_full_system=False, *, dates=None):
    """Return JSON-safe session/systems/processes/required/method, schema_version=1.

    Statistics use all valid samples, charts are bounded, and full_cycles are not.
    See returned full_cycle_schema and method.merge for offline name selection.
    Record id ranges are scope-filtered locators in the source session, not an
    assertion that every intervening id belongs to that process.
    """
    report = _progress_reporter(progress, cancelled)
    report("prepare")
    # Deterministic cache key: same session + dates + full flag + version = same payload.
    dates_key = "" if dates is None else json.dumps(sorted(dates), separators=(",", ":"))
    # Re-read the sheet revision on every call so that a runtime sheet refresh
    # (read_process_sheet wrote a new cache file) can be detected.  The revision
    # is NOT part of the cache key — instead it is validated post-hit so that a
    # sheet change only rebuilds reports, without invalidating every session's
    # payload at once.
    cache_version = DATA_CACHE_VERSION
    sheet_rev = _current_sheet_revision()
    with store.connect() as db:
        cached = db.execute(
            "SELECT payload FROM report_data_cache WHERE session=? AND dates IS ? AND full=? AND version=?",
            (session_id, dates_key or None, int(include_full_system), cache_version)).fetchone()
    if cached is not None:
        try:
            report("read_data_cache")
            payload = json.loads(zlib.decompress(cached[0]).decode("utf-8"))
            if payload.get("_sheet_rev") == sheet_rev:
                # Sheet unchanged — serve the cached payload as-is.
                payload.pop("_sheet_rev", None)
                report("complete")
                return payload
            # Sheet changed but the heavy analysis (process/system statistics,
            # peaks, charts) is independent of the process list.  Re-derive only
            # the `required` section from the cached processes, avoiding a full
            # rebuild that can take minutes on large sessions.
            report("refresh_required")
            cached_processes = payload.get("processes") or []
            cached_segments = sorted({p["segment"] for p in cached_processes})
            # _required needs REQUIRED_PROCESSES (already reloaded by
            # _current_sheet_revision) plus per-process p_records/id/name/segment.
            # Reconstruct a lightweight view sufficient for matching.
            lightweight = [dict(segment=p["segment"], name=p["name"], id=p["id"],
                                p_records=p.get("p_records", 0),
                                required_rows=[]) for p in cached_processes]
            payload["required"] = _required(lightweight, cached_segments)
            payload["required_source"] = dict(EXCEL_SOURCE)
            payload["_sheet_rev"] = sheet_rev
            _save_payload_cache(store, session_id, dates_key, include_full_system,
                                cache_version, payload)
            payload.pop("_sheet_rev", None)
            report("complete")
            return payload
        except (zlib.error, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError):
            pass  # Corrupt/incompatible cache is discarded and rebuilt.
    with store.connect() as db:
        if cancelled is not None:
            db.set_progress_handler(lambda: int(cancelled()), 10000)
        db.execute("PRAGMA temp_store=FILE")
        db.execute("BEGIN")  # Read-consistent session and source snapshot.
        raw = db.execute("SELECT id,name,created,summary FROM sessions WHERE id=?", (session_id,)).fetchone()
        if raw is None:
            raise KeyError(session_id)
        session = dict(raw, summary=json.loads(raw["summary"]))
        reject_qnx_session(session)
        _prepare(db, session_id, dates)
        from perf_report_dates import selected_session
        session = selected_session(db, session, "report_source", dates)
        totals = dict(db.execute("SELECT kind,COUNT(*) FROM report_source GROUP BY kind"))
        completed = {"process": 0, "system": 0}
        totals = {"process": totals.get("P", 0) + totals.get("DP", 0), "system": totals.get("S", 0)}

        def advance(stage, count):
            completed[stage] += count
            report(stage, completed[stage], totals[stage])

        report("timeline")
        cycle_counts = dict(db.execute("SELECT segment,COUNT(DISTINCT cycle) FROM report_source GROUP BY segment ORDER BY segment"))
        processes, systems, scopes = [], [], {}
        report("process", 0, totals["process"])
        cursor = db.execute("SELECT * FROM report_parsed WHERE kind IN ('P','DP') ORDER BY segment,name,cycle,id")
        values_batch = []
        for (segment, name), rows in itertools.groupby(cursor, key=lambda r: (r["segment"], r["name"])):
            process = _build_process(db, store, len(processes), segment, name, rows, cycle_counts[segment], advance, values_batch)
            processes.append(process)
            scopes[process["id"]] = PROCESS_FIELDS
            # Flush periodically to bound memory; all values must land before _statistics.
            if len(values_batch) >= 100000:
                db.executemany("INSERT INTO report_values VALUES (?,?,?,?)", values_batch)
                values_batch.clear()
        if values_batch:
            db.executemany("INSERT INTO report_values VALUES (?,?,?,?)", values_batch)
        report("system", 0, totals["system"])
        # One full-table scan for all segments' P records, replacing one scan
        # per segment in _build_system/_build_cpu_peaks.
        exceedance_by_segment = _exceedance_index_all(db)
        for segment, cycles in cycle_counts.items():
            system = _build_system(db, store, segment, cycles, advance, include_full_system, exceedance_by_segment)
            systems.append(system)
            scopes[system["id"]] = (*SYSTEM_FIELDS, *SYSTEM_CPU_SINGLE_FIELDS.values())
        report("statistics")
        # Pre-filter active rows into a dedicated table so _statistics(active=True)
        # avoids re-scanning all 39M+ rows with WHERE active=1 on every query.
        db.execute("CREATE TEMP TABLE report_active_values AS SELECT scope,field,value FROM report_values WHERE active=1")
        db.execute("CREATE INDEX temp.report_active_scope_field ON report_active_values(scope,field,value)")
        statistics = _statistics(db, scopes)
        report("active_statistics")
        active = _statistics(db, {p["id"]: PROCESS_FIELDS for p in processes}, active=True)
        report("assemble")
        for item in systems + processes:
            item["metrics"] = statistics[item["id"]]
        for process in processes:
            process["active"]["metrics"] = active[process["id"]]
            for metrics in (process["metrics"], process["active"]["metrics"]):
                cpu = metrics["cpu1c"]
                cpu["p95k"] = to_kdmips(cpu["p95"], KDMIPS_PER_CORE)
                cpu["peakk"] = to_kdmips(cpu["max"], KDMIPS_PER_CORE)
            process["coverage"]["metrics"] = {
                field: dict(valid_cycles=m["count"], percent=_percent(m["count"], process["coverage"]["cycles"]))
                for field, m in process["metrics"].items()}
        required = _required(processes, cycle_counts)
        merged_times = _merged_times(db)
        # Drop processes that carry no valid P-record data (dp_only or all-duplicate).
        # They display as all-"—" rows and bloat the payload.  _required() already
        # used the full list to mark them as dp_only in the collection-requirement
        # module, so filtering here does not lose that information.
        visible_processes = [p for p in processes if p["p_records"] > 0]
        payload = _payload(session, systems, visible_processes, required, merged_times)
    # Persist the computed payload so repeat reports skip the full analysis.
    # Stamp the sheet revision so a future cache hit can detect staleness
    # without putting the revision in the key (which would invalidate all
    # sessions at once on a sheet change).
    payload["_sheet_rev"] = sheet_rev
    _save_payload_cache(store, session_id, dates_key, include_full_system,
                        cache_version, payload)
    payload.pop("_sheet_rev", None)  # Internal marker, not for consumers.
    report("complete")
    return payload


def _save_payload_cache(store, session_id, dates_key, include_full_system,
                        cache_version, payload):
    """Persist a report payload blob; failures never break report generation."""
    try:
        compressed = zlib.compress(
            json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8"), 1)
        with store.connect() as db:
            db.execute(
                "INSERT INTO report_data_cache(session,dates,full,version,payload) VALUES(?,?,?,?,?) "
                "ON CONFLICT(session,dates,full) DO UPDATE SET version=excluded.version,payload=excluded.payload",
                (session_id, dates_key or None, int(include_full_system), cache_version, compressed))
    except Exception:
        pass


def _build_process(db, store, index, segment, name, rows, cycles, advance=None, values_batch=None):
    scope = "p" + str(index)
    full, path, all_pids = [], [], set()
    batch = []
    p_records = dp_records = duplicate_cycles = p_cycles = active_cycles = 0
    concurrent_cycles = complete_cycles = max_members = 0
    for cycle, group in itertools.groupby(rows, key=lambda r: r["cycle"]):
        row, values = _process_cycle(list(group))
        pids, duplicates, p_count, dp_count = row[9:13]
        full.append([row[0], row[1], *row[2:9], pids, p_count])
        if advance is not None:
            advance("process", p_count + dp_count)
        all_pids.update(pids)
        p_records += p_count
        dp_records += dp_count
        p_cycles += bool(p_count)
        duplicate_cycles += bool(duplicates)
        concurrent_cycles += len(pids) > 1
        max_members = max(max_members, len(pids))
        complete_cycles += all(v is not None for v in values.values())
        is_active = values["cpu1c"] is not None and values["cpu1c"] > 0
        active_cycles += is_active
        batch.extend(_collect_values(scope, values, is_active))
        if not path or path[-1]["pids"] != pids:
            path.append(dict(cycle=cycle, ts=row[1], pids=pids))
    if batch:
        if values_batch is not None:
            values_batch.extend(batch)
        else:
            db.executemany("INSERT INTO report_values VALUES (?,?,?,?)", batch)
    def points():
        for row in full:
            yield dict(segment=segment, cycle=row[0], ts=row[1],
                       **dict(zip(PROCESS_FIELDS, row[2:9])))
    return dict(
        id=scope, segment=segment, name=name, required_rows=[],
        pids=sorted(all_pids, key=lambda pid: (pid is None, pid or 0)),
        pid_path=path, pid_changes=max(0, len(path) - 1),
        concurrent=max_members > 1, concurrent_cycles=concurrent_cycles,
        max_concurrent_pids=max_members, p_records=p_records, dp_records=dp_records,
        dp_only=p_records == 0, full_cycles=full,
        coverage=dict(cycles=cycles, observed_cycles=len(full), p_cycles=p_cycles,
                      missing_cycles=cycles - len(full), missing_p_cycles=cycles - p_cycles,
                      duplicate_cycles=duplicate_cycles, complete_cycles=complete_cycles,
                      observed_percent=_percent(len(full), cycles),
                      p_percent=_percent(p_cycles, cycles), complete_percent=_percent(complete_cycles, cycles)),
        active=dict(condition="valid merged cpu1c > 0", cycles=active_cycles,
                    percent_of_segment=_percent(active_cycles, cycles),
                    note="仅完整有效单核 CPU > 0 的观察周期；非存活时长或前后台场景"),
        series=_sample(store, points(), len(full), PROCESS_FIELDS),
    )


def _exceedance_index_all(db):
    """Prefetch all P records across every segment and index by (segment, cycle).

    Returns {segment: {cycle: {(name,pid): row-or-None}}}; None marks a duplicate
    identity, matching the original per-sample query's len(records) != 1 rejection.
    One full-table scan replaces one scan per segment.
    """
    by_segment = {}
    for row in db.execute("SELECT * FROM report_source WHERE kind='P'"):
        if row["pid"] is None:
            continue
        by_cycle = by_segment.setdefault(row["segment"], {})
        identities = by_cycle.setdefault(row["cycle"], {})
        identity = (row["name"], row["pid"])
        identities[identity] = None if identity in identities else row
    return by_segment


def _exceedance_processes_at(by_cycle, cycle, ts):
    """Rank observed PID identities at this exact sample from a prefetched index."""
    ranked = []
    for identity, row in by_cycle.get(cycle, {}).items():
        # Never choose an arbitrary duplicate or borrow a neighbouring timestamp.
        if row is None or ts is None or row["ts"] != ts:
            continue
        cpu = round_metric(json.loads(row["data"]).get("cpu1c"))
        if cpu is not None:
            ranked.append(dict(name=row["name"], pid=row["pid"], cpu1c=cpu))
    ranked.sort(key=lambda p: (-p["cpu1c"], p["name"], p["pid"]))
    return dict(processes=ranked, top_processes=ranked[:5], valid_processes=len(ranked))


def _exceedance_processes(db, segment, cycle, ts):
    """Rank observed PID identities at this exact sample, independent of UI filters."""
    by_segment = _exceedance_index_all(db)
    return _exceedance_processes_at(by_segment.get(segment, {}), cycle, ts)


def _build_cpu_peaks(db, segment, timeline, *, rise_threshold=20, fall_tolerance=5, drop_threshold=20, by_cycle=None):
    """Hysteresis over continuous samples; endpoint deltas are not attribution.

    Detection and interval traversal are linear. Process rows are fetched once;
    only the requested per-event identity ranking requires sorting.
    """
    for name, value in (("rise_threshold", rise_threshold), ("fall_tolerance", fall_tolerance),
                        ("drop_threshold", drop_threshold)):
        try:
            valid_parameter = type(value) in (int, float) and math.isfinite(value) and value > 0
        except OverflowError:
            valid_parameter = False
        if not valid_parameter:
            raise ValueError(name + " must be a positive finite number")
    cycle_counts = Counter(p["cycle"] for p in timeline)
    cpus = [_number(p["cpu_total"]) for p in timeline]
    capacities = [_number(p["cpu_capacity"]) for p in timeline]
    maximum = max((cpu for cpu in cpus if cpu is not None), default=None)
    maximum_index = next((i for i, cpu in enumerate(cpus)
                          if cpu is not None and cpu == maximum), None)
    events_by_index = {}

    def emit(peak, valley, confirmed):
        delta = subtract_metric(cpus[peak], cpus[valley]) if valley is not None else None
        is_rise = delta is not None and delta >= rise_threshold
        if not is_rise and peak != maximum_index:
            return
        point = timeline[peak]
        before = timeline[valley] if valley is not None else {}
        current_cpu = _number(point.get("cpu_single_core"))
        prior_cpu = _number(before.get("cpu_single_core"))
        events_by_index[peak] = dict(
            index=peak, record_id=point["record_id"], is_rise=is_rise,
            is_maximum=peak == maximum_index, previous_index=valley, valley_index=valley,
            cpu1c=current_cpu, previous_cpu1c=prior_cpu,
            delta_cpu1c=subtract_metric(current_cpu, prior_cpu), delta_total=delta,
            delta_user=subtract_metric(point["cpu_user_single_core"], before.get("cpu_user_single_core")),
            delta_sys=subtract_metric(point["cpu_sys_single_core"], before.get("cpu_sys_single_core")),
            duration_seconds=(point["ts"] - before["ts"]) / 1000 if valley is not None else None,
            confirmed=confirmed,
            previous_sample_delta_total=(subtract_metric(cpus[peak], cpus[peak - 1])
                                         if point["peak_comparable"] else None))

    drops = []

    def emit_drop(peak_index, low_index):
        # A confirmed fall records the peak→low interval; the low becomes the
        # next cycle's valley. delta fields use peak−low so positive = dropped.
        peak_point, low_point = timeline[peak_index], timeline[low_index]
        peak_cpu = _number(peak_point.get("cpu_single_core"))
        low_cpu = _number(low_point.get("cpu_single_core"))
        drops.append(dict(
            index=low_index, record_id=low_point["record_id"],
            peak_index=peak_index, peak_record_id=peak_point["record_id"],
            confirmed=True, peak_cpu1c=peak_cpu, cpu1c=low_cpu,
            delta_cpu1c=subtract_metric(peak_cpu, low_cpu),
            drop_total=subtract_metric(cpus[peak_index], cpus[low_index]),
            delta_user=subtract_metric(peak_point["cpu_user_single_core"],
                                       low_point["cpu_user_single_core"]),
            delta_sys=subtract_metric(peak_point["cpu_sys_single_core"],
                                      low_point["cpu_sys_single_core"]),
            duration_seconds=(low_point["ts"] - peak_point["ts"]) / 1000))

    valley = peak = post_peak_low = None
    for index, point in enumerate(timeline):
        previous = timeline[index - 1] if index else None
        comparable = bool(previous is not None and cycle_counts[point["cycle"]] == 1
                          and cycle_counts[previous["cycle"]] == 1
                          and point["cycle"] == previous["cycle"] + 1
                          and point["ts"] is not None and previous["ts"] is not None
                          and point["ts"] >= previous["ts"]
                          and cpus[index] is not None and cpus[index - 1] is not None
                          and capacities[index] is not None and capacities[index] > 0
                          and capacities[index] == capacities[index - 1])
        point["peak_comparable"] = comparable
        if not comparable:
            if peak is not None:
                emit(peak, valley, False)
            valley, peak, post_peak_low = index, None, None
            continue
        cpu = cpus[index]
        if peak is None:
            if cpu <= cpus[valley]:
                valley = index  # Last equal valley; never use a future valley.
            else:
                peak, post_peak_low = index, None
        elif cpu > cpus[peak]:
            peak, post_peak_low = index, None  # Equal peaks retain their first sample.
        else:
            if post_peak_low is None or cpu <= cpus[post_peak_low]:
                post_peak_low = index
            if subtract_metric(cpus[peak], cpu) >= fall_tolerance:
                emit(peak, valley, True)
                # fall_tolerance only confirms the peak boundary; a drop event
                # additionally requires the peak→low fall to reach drop_threshold,
                # mirroring rise_threshold so rises and drops share one yardstick.
                if subtract_metric(cpus[peak], cpus[post_peak_low]) >= drop_threshold:
                    emit_drop(peak, post_peak_low)
                valley, peak, post_peak_low = post_peak_low, None, None
            elif cpu <= cpus[valley] and subtract_metric(cpus[peak], cpus[valley]) < rise_threshold:
                emit(peak, valley, False)
                valley, peak, post_peak_low = index, None, None
    if peak is not None:
        emit(peak, valley, False)
    if maximum_index is not None and maximum_index not in events_by_index:
        emit(maximum_index, None, False)
    events = [events_by_index[i] for i in range(len(timeline)) if i in events_by_index]
    # One segment query, not one table scan per event. Count identities before
    # timestamp/value filtering so an invalid duplicate cannot become unique.
    # Reuse a caller's prefetched index when available (_exceedance_index has
    # the same shape); cpu1c is parsed lazily only for needed cycles.
    if by_cycle is None:
        by_cycle = {}
    if events and not by_cycle:
        for row in db.execute("SELECT * FROM report_source WHERE segment IS ? AND kind='P'", (segment,)):
            if cycle_counts[row["cycle"]] != 1 or row["pid"] is None:
                continue
            identities = by_cycle.setdefault(row["cycle"], {})
            identity = (row["name"], row["pid"])
            identities[identity] = None if identity in identities else row
    # Collect only the timeline indices whose process data is actually needed:
    # event endpoints, drop endpoints, and every index inside their intervals.
    needed_indices = set()
    for event in events:
        start = event["valley_index"]
        end = event["index"]
        needed_indices.update(range(start if start is not None else end, end + 1))
    for drop in drops:
        needed_indices.update(range(drop["peak_index"], drop["index"] + 1))
    samples = {}
    if needed_indices:
        # Map cycle → list of (index, point) for needed indices only.
        cycle_to_indices = {}
        for index in needed_indices:
            point = timeline[index]
            if cpus[index] is not None and point["ts"] is not None:
                cycle_to_indices.setdefault(point["cycle"], []).append((index, point))
        for cycle, index_points in cycle_to_indices.items():
            if cycle_counts[cycle] != 1:
                continue
            identities = by_cycle.get(cycle)
            if not identities:
                continue
            for index, point in index_points:
                sample = {}
                for identity, row in identities.items():
                    if row is None or row["ts"] != point["ts"]:
                        continue
                    cpu = round_metric(json.loads(row["data"]).get("cpu1c"))
                    if cpu is not None:
                        sample[identity] = dict(name=row["name"], pid=row["pid"], cpu1c=cpu)
                samples[index] = sample
    for event in events:
        end, start = event["index"], event["valley_index"]
        before = samples.get(start, {}) if start is not None else {}
        current = samples.get(end, {})
        maxima = {}
        # Rise intervals are disjoint; the extra whole-segment maximum, if any,
        # is a singleton. Thus all interval visits together remain linear.
        for index in range(start if start is not None else end, end + 1):
            for identity, process in samples.get(index, {}).items():
                if identity not in maxima or process["cpu1c"] > maxima[identity][1]["cpu1c"]:
                    maxima[identity] = (index, process)
        ranked = []
        for identity, (index, process) in maxima.items():
            cpu = current.get(identity, {}).get("cpu1c")
            prior = before.get(identity, {}).get("cpu1c")
            # Provenance describes the peak endpoint when present, otherwise the
            # interval maximum; explicit interval coordinates remove ambiguity.
            ranked.append(dict(current.get(identity, process), cpu1c=cpu,
                               previous_cpu1c=prior, delta_cpu1c=subtract_metric(cpu, prior),
                               interval_max_cpu1c=process["cpu1c"], interval_max_index=index,
                               interval_max_ts=timeline[index]["ts"],
                               interval_max_cycle=timeline[index]["cycle"]))
        ranked.sort(key=lambda p: (p["delta_cpu1c"] is None,
                                  -p["delta_cpu1c"] if p["delta_cpu1c"] is not None else -p["interval_max_cpu1c"],
                                  p["name"], p["pid"]))
        if len(ranked) > PEAK_PROCESSES_LIMIT:
            event["processes_total"] = len(ranked)
            ranked = ranked[:PEAK_PROCESSES_LIMIT]
        event["processes"] = ranked
    for drop in drops:
        start, end = drop["peak_index"], drop["index"]
        before, current = samples.get(start, {}), samples.get(end, {})
        minima = {}
        # Drop intervals are disjoint (each confirmed fall resets the state
        # machine), so all drop interval visits together stay linear.
        for index in range(start, end + 1):
            for identity, process in samples.get(index, {}).items():
                if identity not in minima or process["cpu1c"] < minima[identity][1]["cpu1c"]:
                    minima[identity] = (index, process)
        ranked = []
        for identity, (index, process) in minima.items():
            peak_cpu = before.get(identity, {}).get("cpu1c")
            low_cpu = current.get(identity, {}).get("cpu1c")
            ranked.append(dict(current.get(identity, process), cpu1c=low_cpu,
                               peak_cpu1c=peak_cpu,
                               delta_cpu1c=subtract_metric(peak_cpu, low_cpu),
                               interval_min_cpu1c=process["cpu1c"], interval_min_index=index,
                               interval_min_ts=timeline[index]["ts"],
                               interval_min_cycle=timeline[index]["cycle"]))
        ranked.sort(key=lambda p: (p["delta_cpu1c"] is None,
                                  -p["delta_cpu1c"] if p["delta_cpu1c"] is not None else p["interval_min_cpu1c"],
                                  p["name"], p["pid"]))
        if len(ranked) > PEAK_PROCESSES_LIMIT:
            drop["processes_total"] = len(ranked)
            ranked = ranked[:PEAK_PROCESSES_LIMIT]
        drop["processes"] = ranked
    return dict(rise_threshold=rise_threshold, fall_tolerance=fall_tolerance, drop_threshold=drop_threshold,
                rise_count=sum(p["is_rise"] for p in events), drop_count=len(drops),
                maximum=maximum, events=events, drops=drops)


def _build_system(db, store, segment, cycles, advance=None, include_full_system=False, exceedance_by_segment=None):
    scope = "s" + str(segment)
    counts = Counter()
    details, timeline, samples, cpu_valid = [], [], 0, 0
    profiles = set()
    batch, point_batch = [], []
    cursor = db.execute("SELECT * FROM report_source WHERE kind='S' AND segment IS ? ORDER BY cycle,id", (segment,))
    # Prefetched P records for all exceedance rankings, not one query per sample.
    exceedance_index = exceedance_by_segment.get(segment) if exceedance_by_segment is not None else None
    for row in cursor:
        data = json.loads(row["data"])
        values = {field: round_metric(data.get(field)) for field in SYSTEM_FIELDS[:-1]}
        total, available = values["mem_total_mb"], values["mem_avail_mb"]
        if data.get("source_format") == "top":
            used = values["mem_used_mb"]
        else:
            used = subtract_metric(total, available)
        values["mem_used_mb"] = used
        cpu = values["cpu_total"]
        values["cpu_idle"] = subtract_metric(100, cpu)
        values["mem_percent"] = scale_metric(used, 100, total) if total is not None and total > 0 else None
        reference = system_cpu_reference(data)
        capacity = reference["cpu_capacity"]
        for field, target in SYSTEM_CPU_SINGLE_FIELDS.items():
            value = values[field]
            values[target] = (reference["cpu_single_core"] if field == "cpu_total" else
                              subtract_metric(capacity, reference["cpu_single_core"]) if field == "cpu_idle" else
                              scale_metric(value, capacity, 100))
        # sysmonitor's first cycle often reports all-zero CPU (incomplete sample);
        # treat CPU fields as missing so statistics and peaks exclude it.
        zero_cpu = cpu == 0 and values["cpu_user"] == 0 and values["cpu_sys"] == 0
        if zero_cpu:
            for field in (*SYSTEM_CPU_SINGLE_FIELDS, *SYSTEM_CPU_SINGLE_FIELDS.values()):
                values[field] = None
            cpu = None
        batch.extend(_collect_values(scope, values))
        samples += 1
        if advance is not None:
            advance("system", 1)
        event = dict(record_id=row["id"], cycle=row["cycle"], ts=row["ts"],
                     cpu_total=cpu, cpu_single_core=None if zero_cpu else reference["cpu_single_core"],
                     cpu_capacity=capacity,
                     **{field: values[field] for field in (
                         "cpu_user_single_core", "cpu_sys_single_core",
                         "cpu_irq_single_core", "cpu_iow_single_core")})
        if cpu is not None:
            cpu_valid += 1
            for threshold in (85, 95, 99):
                counts[threshold] += cpu > threshold
            if cpu > 85:
                ranking = _exceedance_processes_at(exceedance_index or {}, row["cycle"], row["ts"])
                event["processes"] = ranking["processes"]
                if len(details) < 200:
                    details.append(dict(record_id=row["id"], cycle=row["cycle"], ts=row["ts"],
                                        source=row["source"], line=row["line"], cpu_total=cpu,
                                        top_processes=ranking["top_processes"],
                                        valid_processes=ranking["valid_processes"]))
        timeline.append(event)
        profiles.add((reference["cpu_platform"], reference["cpu_capacity"]))
        point = dict(ts=row["ts"], record_id=row["id"], **(values | reference))
        if zero_cpu:
            for field in (*SYSTEM_CPU_SINGLE_FIELDS, *SYSTEM_CPU_SINGLE_FIELDS.values()):
                point[field] = None
        point_batch.append((scope, samples, segment, row["cycle"], json.dumps(point, allow_nan=False)))
    if batch:
        db.executemany("INSERT INTO report_values VALUES (?,?,?,?)", batch)
    if point_batch:
        db.executemany("INSERT INTO report_points VALUES (?,?,?,?,?)", point_batch)
    def points():
        for row in db.execute("SELECT * FROM report_points WHERE scope=? ORDER BY id", (scope,)):
            point = dict(json.loads(row["data"]), segment=row["segment"], cycle=row["cycle"])
            point["_pre_rounded"] = True
            yield point
    cycle_axis = [list(row) for row in db.execute(
        "SELECT cycle,CASE WHEN MIN(ts)=MAX(ts) THEN MIN(ts) END FROM report_source WHERE segment IS ? GROUP BY cycle ORDER BY cycle", (segment,))]
    return dict(id=scope, segment=segment, cycles=cycles, samples=samples,
                **({"full_points": list(points())} if include_full_system else {}),
                cycle_axis=cycle_axis,
                series=_sample(store, points(), samples, (*SYSTEM_FIELDS, *SYSTEM_CPU_SINGLE_FIELDS.values())),
                cpu_reference_note=cpu_reference_note(profiles),
                cpu_peaks=_build_cpu_peaks(db, segment, timeline, by_cycle=exceedance_index),
                cpu_exceedances=dict(valid_samples=cpu_valid, timeline=timeline,
                    thresholds=[dict(threshold=t, count=counts[t], percent=_percent(counts[t], cpu_valid))
                                for t in (85, 95, 99)],
                    details=details, total=counts[85], limit=200, truncated=counts[85] > len(details)))


def _merged_times(db):
    """Derive per-segment time ranges and inter-segment gaps from report_source.

    total_duration_ms sums each segment's own span (excluding gaps); gaps list
    the interval between consecutive segments for chart annotation.
    """
    segments = []
    for row in db.execute(
            "SELECT segment,MIN(ts) AS first_ts,MAX(ts) AS last_ts FROM report_source "
            "WHERE ts IS NOT NULL GROUP BY segment ORDER BY segment"):
        first, last = row["first_ts"], row["last_ts"]
        duration = (last - first) if first is not None and last is not None else None
        segments.append(dict(segment=row["segment"], first=first, last=last,
                             duration_ms=duration))
    gaps = []
    for i in range(1, len(segments)):
        prev, curr = segments[i - 1], segments[i]
        if prev["last"] is not None and curr["first"] is not None:
            gap_ms = curr["first"] - prev["last"]
            if gap_ms > 0:
                gaps.append(dict(after=prev["segment"], before=curr["segment"],
                                 start=prev["last"], end=curr["first"], ms=gap_ms))
    total_duration = sum(s["duration_ms"] for s in segments if s["duration_ms"] is not None)
    first_ts = segments[0]["first"] if segments else None
    last_ts = segments[-1]["last"] if segments else None
    return dict(first_ts=first_ts, last_ts=last_ts,
                total_duration_ms=total_duration if total_duration else None,
                segments=segments, gaps=gaps)


def _payload(session, systems, processes, required, merged_times=None):
    return dict(
        schema_version=1, session=session, systems=systems, processes=processes,
        required=required, required_source=dict(EXCEL_SOURCE),
        merged_times=merged_times,
        full_cycle_schema=list(FULL_CYCLE_SCHEMA), cycle_axis_schema=["cycle", "ts"],
        process_fields=list(PROCESS_FIELDS), system_fields=list(SYSTEM_FIELDS),
        cpu_basis=dict(primary="cpu1c", reference="cpu", kdmips_per_core=KDMIPS_PER_CORE),
        method=dict(
            cpu="进程以单核 cpu1c 为主，可超过100%；整机 cpu / cpu_total 仅参考，不替代单核缺值。P95K=单核P95/100×28.75，峰值K=单核峰值/100×28.75，单位KDMIPS；固定系数派生估算，非独立实测。",
            statistics=METHOD,
            process="同 segment+原始 name 分组；同 cycle 不同 PID 先求和，再对有效周期统计。",
            missing="仅观察到的成员参与；当周期任一 P/DP 成员缺 P 或字段缺失，该字段为 null。缺周期不补零；不能证明未观察成员不存在。",
            duplicates="同 cycle 同 PID/name 多条 P：整个名称该周期全部指标为 null；DP 不作为 P 数值来源。",
            coverage="cycles 是该段全部记录类型的去重周期数；complete_cycles 要求七字段全有效。P 覆盖率不等于字段有效覆盖率。",
            report_scope="关注进程、全进程、排行榜与关联进程均按全部有效观察周期统计，包含有效零值，各字段独立排除缺失、不补零；不使用仅 CPU 大于零的周期统计。",
            pid="pid_path 按已观察周期列出 PID 集合变化（含 DP）；pid_changes 不跨段，不推断缺周期的退出/重启及同 PID 复用。",
            system="每条原始 S 有效字段独立统计，重复 S 不去重；超标严格大于整机 85/95/99%；超标时间图保留全部系统采样点，悬浮按精确周期与时间展示全部有效进程，分母是有效 cpu_total 样本数，非时间占比。没有系统任务总量。",
            peaks="整机CPU迟滞状态机（上涨确认阈值20%，峰后回落确认阈值5%，均为满载100%口径）。谷底→峰顶上涨事件按整机CPU上涨量确认，关联进程按单核CPU上涨量排序并展示区间最高值及时间；峰顶→谷底突降事件在回落确认时产出，关联进程按单核CPU下降量（峰顶−谷底，正值为下降）排序并展示区间最低值及时间。端点缺失的进程保留有效值不补零，下降为零仍保留。每事件/突降仅保留前50个关联进程，超出时标注总数。",
            charts="有 full_cycles 的进程直接用 full_cycles 重建图表点（前端标记 _run_），不再保留 series.points；每进程 full_cycles 超过500行时均匀降采样至500行（保留首尾）。CPU P95 为 0 且活跃周期≤10 的低价值进程清空 full_cycles 并保留 series.points 作为图表降级，统计不受影响，无法参与精确合并。仅同段同run且字段非null可连接；run已覆盖缺值、缺周期、非递增ts。不得用图表点计算精确统计或合并。",
            merge="使用 full_cycles（schema见 full_cycle_schema），仅选择同 segment 的不同原始 name；按该段全部 cycle 对齐。缺任一选中名称的行或字段则对应合计为null，否则求和；对全量合计有效周期重算最近秩统计。不要相加各进程p95/p99，严禁跨段求和。",
            provenance="full_cycles 保留 cycle/ts/七字段/pids/p_records；结合 session+segment+name+cycle 查询 records 可追溯所有 P/DP source/line；范围可能穿插其他记录。系统明细直接附 source/line。",
            matching="Excel原名逐字优先；仅绝对路径可退化basename，歧义仅列候选。WebView优先精确匹配，否则仅唯一完整SandboxedProcessService名称可补全匹配；短名称及多候选仍待确认。required按每段标记，无采集为missing；dp_only不是P采集成功。",
            precision="指标输入先按十进制HALF_UP舍入至两位，合计、均值及派生计算使用共享十进制函数，结果保留两位；整数计数、时间戳、标识符及原始records不改。统计临时表使用SQLite REAL，大整数可能有IEEE754舍入。full_cycles 超过2000行时均匀降采样用于图表展示，统计不受影响。",
        ),
    )



