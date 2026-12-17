"""Self-contained offline HTML report entry point."""
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from concurrent.futures import CancelledError
import threading
import zlib

import perf_report_compact
from perf_report_data import _progress_reporter, build_report_data
from perf_report_ui import CSS, JS, REPORT_CSP, render_document

# Bump when Python report/statistics semantics change; assets/CSP invalidate automatically.
REPORT_CACHE_VERSION = "45:" + hashlib.sha256(
    (CSS + "\0" + JS + "\0" + REPORT_CSP).encode("utf-8")).hexdigest()
# Bounded process-wide locks also coalesce requests through separate Store instances.
_REPORT_LOCKS = tuple(threading.Lock() for _ in range(64))

# Marker embedded in cached HTML so staleness can be detected without a version bump.
_SHEET_REV_META = '<meta name="sheet-rev" content="'


def esc_attr(value):
    """Escape a string for safe embedding in an HTML attribute."""
    return str(value).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")


def _cached_sheet_rev(document):
    """Extract the sheet revision stamped into a cached report, or '' if absent."""
    idx = document.find(_SHEET_REV_META)
    if idx < 0:
        return ""
    start = idx + len(_SHEET_REV_META)
    end = document.find('"', start)
    return document[start:end] if end > start else ""


def timestamp(value, *, local=False):
    if value is None:
        return "—"
    try:
        date = datetime.fromtimestamp(value / 1000, timezone.utc)
        if local:
            date = date.astimezone()
        return date.isoformat(timespec="milliseconds")
    except (ValueError, OverflowError, OSError):
        return str(value) + " ms"


def render_report(store, session_id, progress=None, cancelled=None, *, style="default", dates=None):
    """Reuse a durable complete report; only successful generation is published."""
    if style not in ("default", "compact"):
        raise ValueError("未知报告样式")
    table = "report_compact_cache" if style == "compact" else "report_cache"
    version = REPORT_CACHE_VERSION + ":" + perf_report_compact.CACHE_VERSION if style == "compact" else REPORT_CACHE_VERSION
    renderer = perf_report_compact.render_document if style == "compact" else render_document
    from perf_report_data import _current_sheet_revision
    sheet_rev = _current_sheet_revision()
    report = _progress_reporter(progress, cancelled)
    key = (str(store.path.resolve()), session_id)
    lock = _REPORT_LOCKS[hash(key) % len(_REPORT_LOCKS)]
    report("waiting")
    while not lock.acquire(timeout=0.2):
        report("waiting")
    try:
        report("cache")
        with store.connect() as db:
            session = db.execute("SELECT summary FROM sessions WHERE id=?", (session_id,)).fetchone()
            if session is None:
                raise KeyError(session_id)
            from perf_report_dates import date_filter, normalize_dates
            dates = normalize_dates(dates)
            if dates is not None:
                import os
                import time
                if cancelled is not None:
                    db.set_progress_handler(lambda: int(cancelled()), 10000)
                date_filter(db, session_id, dates)
                identity = [dates, os.environ.get("TZ"), time.tzname, time.timezone, time.altzone]
                version += ":dates:" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            options = {} if dates is None else {"dates": dates}
            is_qnx = json.loads(session["summary"]).get("source_format") == "qnx"
            if is_qnx:
                import perf_qnx_report
                version = version + ":" + perf_qnx_report.CACHE_VERSION
            cached = db.execute(
                f"SELECT document FROM {table} WHERE session=? AND version=?",
                (session_id, version)).fetchone()
        if cached:
            report("read_cache")
            try:
                document = zlib.decompress(cached[0]).decode("utf-8")
            except (zlib.error, UnicodeDecodeError):
                pass  # Interrupted/corrupt data is rebuilt, never served as a report.
            else:
                # Invalidate only when the JoySpace process list actually changed,
                # so untouched sessions keep their cached HTML.
                if _cached_sheet_rev(document) == sheet_rev:
                    report("complete")
                    return document
        if is_qnx:
            data = perf_qnx_report.build_report_data(store, session_id, progress=progress, cancelled=cancelled, **options)
            document = perf_qnx_report.render_document(data, style=style, progress=progress, cancelled=cancelled)
        else:
            # Both Android styles need the complete system stream for per-cycle overlays.
            data = build_report_data(store, session_id, progress=progress,
                                     cancelled=cancelled, include_full_system=True, **options)
            report("render")
            document = renderer(data)
        # Stamp the sheet revision so future cache hits can detect staleness.
        document = document.replace(
            "</head>", f'<meta name="sheet-rev" content="{esc_attr(sheet_rev)}"></head>', 1)
        report("compress")
        compressed = zlib.compress(document.encode("utf-8"), 1)
        report("save")
        with store.connect() as db:
            # One atomic replacement, guarded against concurrent session deletion.
            saved = db.execute(
                f"INSERT INTO {table}(session,version,document) "
                "SELECT id,?,? FROM sessions WHERE id=? "
                "ON CONFLICT(session) DO UPDATE SET version=excluded.version,document=excluded.document",
                (version, compressed, session_id))
            if not saved.rowcount:
                raise KeyError(session_id)
            report("save")  # Cancellation before commit leaves the previous cache intact.
        report("complete")
        return document
    except sqlite3.OperationalError:
        if dates is not None and cancelled is not None and cancelled():
            raise CancelledError() from None
        raise
    finally:
        lock.release()