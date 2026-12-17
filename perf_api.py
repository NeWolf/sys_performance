"""Loopback-only HTTP API and production frontend hosting."""
from contextlib import asynccontextmanager
from collections import deque
from concurrent.futures import CancelledError
import asyncio
import hashlib
import json
import re
import time
import secrets
import sqlite3
import threading
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from pydantic import BaseModel, ConfigDict, Field, model_validator

from perf_metrics import resource_settings
from perf_groups import QnxIsolationError, reject_qnx_if_present

from perf_adb import AdbController, AdbError
from perf_report import REPORT_CSP, render_report
from perf_report_compact import REPORT_CSP as COMPACT_REPORT_CSP
from perf_report_ui import session_note_section
from perf_store import Store, safe_filename
from perf_storage import StorageBusy, StorageInsufficientSpace
from urllib.parse import quote, urlencode
from perf_report_dates import normalize_dates, report_dates, validate_dates
from perf_top_capture import TopCapture
from perf_qnx_capture import QnxCapture, validate_target
from perf_version import VERSION

MAX_FILE_BYTES = 1024 * 1024 * 1024
# 最多 5 个文件，额外预留 1 MiB multipart 表单开销。
MAX_BODY_BYTES = 5 * MAX_FILE_BYTES + 1024 * 1024


class StorageConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: bool = Field(strict=True)


class StorageDeleteRequest(StorageConfirmation):
    session_ids: list[str] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def validate_ids(self):
        if any(not sid.strip() or len(sid) > 128 for sid in self.session_ids):
            raise ValueError("会话 ID 必须是非空字符串，且最多 128 个字符")
        return self


class StorageReimportRequest(StorageConfirmation):
    session_id: str = Field(min_length=1, max_length=128)


class SessionMergeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_ids: list[str] = Field(min_length=2, max_length=1000)
    name: str = Field(default="", max_length=120)

    @model_validator(mode="after")
    def validate_ids(self):
        if any(not sid.strip() or len(sid) > 128 for sid in self.session_ids):
            raise ValueError("会话 ID 必须是非空字符串，且最多 128 个字符")
        if len(set(self.session_ids)) != len(self.session_ids):
            raise ValueError("不能重复选择同一会话")
        return self


class LocalBoundary:
    """Reject untrusted requests before multipart parsing or disk writes."""
    def __init__(self, app, token, port, development=False):
        self.app = app
        self.token = token
        ports = [port] + ([5173] if development else [])
        self.hosts = {f"{host}:{p}" for host in ("127.0.0.1", "localhost") for p in ports}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode("latin1") for k, v in scope["headers"]}
        host = headers.get("host", "")
        error = None
        if host not in self.hosts:
            error = (403, "仅允许本机访问")
        elif headers.get("origin") not in (None, "http://" + host):
            error = (403, "不允许跨来源访问")
        elif headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
            error = (403, "不允许跨站访问")
        elif scope["path"].startswith("/api/") and scope["path"] != "/api/token":
            supplied = headers.get("x-session-token", "")
            if not secrets.compare_digest(supplied.encode(), self.token.encode()):
                error = (403, "本地会话令牌无效")
        try:
            size = int(headers.get("content-length", "0"))
            if size < 0 or size > MAX_BODY_BYTES:
                error = (413, "请求超过 5 GB 日志容量及表单开销限制")
        except ValueError:
            error = (400, "无效的请求长度")
        if error:
            payload = {"detail": error[1]}
            if _admission_path(scope["path"]):
                payload["accepted"] = False
            return await JSONResponse(payload, status_code=error[0])(scope, receive, send)
        received = 0

        async def bounded_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_BODY_BYTES:
                raise HTTPException(413, "请求超过 5 GB 日志容量及表单开销限制")
            return message

        async def secure_send(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).extend([
                    (b"cache-control", b"no-store"),
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                ])
            await send(message)
        await self.app(scope, bounded_receive, secure_send)


@asynccontextmanager
async def upload_form(request):
    """Close spooled files even on body limits, disconnects or cancellation."""
    parser = MultiPartParser(request.headers, request.stream(), max_files=5,
                             max_fields=2, max_part_size=4096)
    try:
        yield await parser.parse()
    except MultiPartException as exc:
        raise HTTPException(400, exc.message) from exc
    finally:
        # Starlette only performs this cleanup for MultiPartException itself.
        # Keep covered by regression tests when upgrading the pinned dependency.
        for file in parser._files_to_close_on_error:
            file.close()


class AdbRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    serial: str = Field(min_length=1, max_length=200)
    confirm: Literal[True]


class AdbStartRequest(AdbRequest):
    interval: int = Field(default=1, ge=1, le=3600, strict=True)
    tologcat: bool = False
    async_write: bool = False


class AdbPullRequest(AdbRequest):
    title: str = Field(default="", max_length=120)


class TopConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal[True]

    @model_validator(mode="before")
    @classmethod
    def explicit_confirmation(cls, values):
        if isinstance(values, dict) and values.get("confirm") is not True:
            raise ValueError("请显式确认此操作")
        return values


class TopImportRequest(TopConfirmRequest):
    capture_id: Optional[str] = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class TopTaskRequest(TopConfirmRequest):
    serial: str = Field(min_length=1, max_length=200)
    capture_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class TopRecoveryRequest(TopTaskRequest):
    allow_unconfirmed: bool = Field(default=False, strict=True)


class TopStartRequest(TopConfirmRequest):
    serial: str = Field(min_length=1, max_length=200)
    count: int = Field(default=-1, ge=-1, le=100000, strict=True)
    interval: float = Field(default=1, ge=1, le=3600, allow_inf_nan=False, strict=True)
    title: str = Field(default="", max_length=120)

    @model_validator(mode="after")
    def valid_count(self):
        if self.count == 0:
            raise ValueError("采样次数必须为 -1 或 1 至 100000")
        return self


class QnxTargetRequest(TopConfirmRequest):
    serial: str = Field(min_length=1, max_length=200)
    qnx_address: str = Field(min_length=1, max_length=253)

    @model_validator(mode="after")
    def valid_target(self):
        try:
            validate_target(self.serial, self.qnx_address)
        except AdbError as exc:
            raise ValueError(str(exc)) from exc
        return self


class QnxStartRequest(QnxTargetRequest):
    interval_ms: int = Field(default=1000, ge=100, le=60000, strict=True)
    max_duration_s: int = Field(default=60, ge=1, le=3600, strict=True)
    title: str = Field(default="", max_length=120)


class QnxRecoverRequest(QnxTargetRequest):
    remote_session_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    stop: bool = Field(default=False, strict=True)
    title: str = Field(default="", max_length=120)


class QnxCaptureRequest(TopConfirmRequest):
    capture_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class GroupMember(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pid: int = Field(ge=0, le=2**63 - 1, strict=True)
    name: str = Field(min_length=1, max_length=1024 * 1024)
    service_category: Literal["未分类", "应用服务", "系统服务"] = "未分类"
    related_service: str = Field(default="", max_length=2000)
    process_type: str = Field(default="", max_length=120)
    purpose: str = Field(default="", max_length=2000)
    foreground: Literal["待填写", "Y", "N"] = "待填写"
    background: Literal["待填写", "Y", "N"] = "待填写"


class GroupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    segment: int = Field(ge=0, le=2**63 - 1, strict=True)
    members: list[GroupMember] = Field(min_length=1, max_length=50)
    scene: Literal["未标注", "前台", "后台"] = "未标注"
    start: Optional[int] = Field(default=None, ge=-(2**63), le=2**63 - 1, strict=True)
    end: Optional[int] = Field(default=None, ge=-(2**63), le=2**63 - 1, strict=True)
    description: str = Field(default="", max_length=4000)


class ReportSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cpu_platform: str = Field(default="", max_length=120)
    kdmips_per_core: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False, strict=True)

    @model_validator(mode="after")
    def validate_calibration(self):
        resource_settings(self.model_dump())
        return self

    hardware: str = Field(default="", max_length=2000)
    software: str = Field(default="", max_length=2000)
    tester: str = Field(default="", max_length=200)
    test_notes: str = Field(default="", max_length=4000)
    worst_scenarios: str = Field(default="", max_length=8000)
    analysis: str = Field(default="", max_length=8000)
    criteria: str = Field(default="", max_length=8000)
    conclusion: Literal["待评估", "准入", "有条件准入", "不准入"] = "待评估"
    conclusion_notes: str = Field(default="", max_length=8000)


class SessionNoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = Field(default="", max_length=4000)


class AdmissionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    draft_id: str = Field(pattern=r"^[0-9a-f]{32}$", min_length=32, max_length=32)
    title: str = Field(min_length=1, max_length=200)
    scenes: Optional[dict[int, Literal["background", "foreground", "unknown"]]] = None
    factor: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    dates: Optional[list[str]] = None

    @model_validator(mode="before")
    @classmethod
    def canonical_input(cls, values):
        if not isinstance(values, dict):
            raise ValueError("请求必须是对象")
        values = dict(values)
        if "dates" in values:
            if not isinstance(values["dates"], list):
                raise ValueError("dates必须是非空日期数组")
            values["dates"] = normalize_dates(values["dates"])
        title = values.get("title")
        if isinstance(title, str) and (not title.strip() or "\x00" in title):
            raise ValueError("标题无效")
        scenes = values.get("scenes")
        if scenes is None:
            # Scenes are optional: 前台/后台 come from the session's 关注进程 groups.
            values.pop("scenes", None)
            return values
        if not isinstance(scenes, dict) or any(
            not isinstance(key, str) or not re.fullmatch(r"0|[1-9][0-9]*", key)
            for key in scenes
        ):
            raise ValueError("场景段号必须是规范非负整数")
        values["scenes"] = {int(key): value for key, value in scenes.items()}
        return values


class AdmissionPublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    placement: Literal["personal", "child", "sibling"]
    parent_page: Optional[str] = None
    confirmed: bool

    @model_validator(mode="after")
    def explicit_confirmation(self):
        if self.confirmed is not True:
            raise ValueError("必须显式确认发布")
        return self


def _admission_path(path):
    return re.fullmatch(r"/api/sessions/[^/]+/admission/drafts(?:/[^/]+(?:/(?:preview|publish))?)?", path) is not None


def _admission_json_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("重复JSON字段")
        result[key] = value
    return result


def create_app(database, port=8765, development=False, frontend=None):
    from perf_diagnostics import configure, flush

    store = Store(database)
    configure(Path(database).resolve().parent / "diagnostics")
    token = secrets.token_urlsafe(32)
    import_lock = threading.Lock()
    compare_slots = threading.BoundedSemaphore(2)
    report_slots = threading.BoundedSemaphore(2)
    adb = AdbController(Path(database).resolve().parent / "adb_logs")
    top = TopCapture(adb, Path(database).resolve().parent / "top_logs", store, import_lock)
    qnx = QnxCapture(adb, Path(database).resolve().parent / "qnx_logs", store, import_lock)

    from perf_admission_jobs import AdmissionJobs

    admission_lock = threading.Lock()
    admission_closed = False
    database_path = Path(database).resolve()
    database_key = hashlib.sha256(str(database_path).encode("utf-8")).hexdigest()
    admission_root = database_path.parent / "admission_jobs" / database_key

    def admission_jobs():
        from perf_admission_jobs import AdmissionJobError
        with admission_lock:
            if admission_closed:
                raise AdmissionJobError("草稿服务已关闭", 503)
            if app.state.admission_jobs is None:
                app.state.admission_jobs = AdmissionJobs(store, admission_root)
            return app.state.admission_jobs

    def close_services():
        nonlocal admission_closed
        qnx.close()  # Does not signal remote tasks or wait for device timeouts.
        try:
            with admission_lock:
                admission_closed = True
                jobs = app.state.admission_jobs
            if jobs is not None:
                jobs.close()  # Wait for durable workers before releasing the root lock.
        finally:
            try:
                top.close()
            finally:
                flush()

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            await run_in_threadpool(close_services)

    app = FastAPI(title="sysmonitor 本地分析", version=VERSION, docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    app.state.store = store
    app.state.adb = adb
    app.state.top = top
    app.state.qnx = qnx
    app.state.admission_jobs = None
    app.state.close_services = close_services

    def admission_error(status, accepted=None):
        messages = {
            400: "草稿请求无效，请检查配置和发布位置。",
            404: "草稿不存在或不属于当前会话。",
            409: "草稿配置或状态冲突，请查询已有草稿。",
            422: "草稿请求校验失败，请检查字段、类型和编号。",
            429: "草稿任务队列已满，请稍后重试。",
            503: "草稿服务暂不可用；请求可能已受理，请保留编号并查询，勿自动重发。",
        }
        status = status if status in messages else 503
        payload = {"detail": messages[status]}
        if accepted is False and status != 503:
            payload["accepted"] = False
        return JSONResponse(payload, status_code=status)

    async def admission_call(operation, session_id, draft_id=None, request=None):
        from perf_admission_jobs import AdmissionJobError
        # Validate before opening the journal or entering any write operation.
        if any(not re.fullmatch(r"[0-9a-f]{32}", value)
               for value in (session_id, draft_id) if value is not None):
            return admission_error(422, False)
        body = None
        if request is not None:
            try:
                media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                if media_type != "application/json":
                    raise ValueError("JSON required")
                raw = json.loads(await request.body(), object_pairs_hook=_admission_json_pairs,
                                 parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
                model = AdmissionCreateRequest if operation == "create" else AdmissionPublishRequest
                body = model.model_validate(raw)
            except (ValueError, OverflowError, RecursionError):
                # Do not echo Pydantic input/ctx (paths, URLs, NaN, credentials).
                return admission_error(422, False)
            except HTTPException as exc:
                return JSONResponse({"detail": "请求体超过限制。", "accepted": False},
                                    status_code=exc.status_code)
        try:
            def invoke():
                reject_qnx_if_present(store, session_id)
                if operation == "create":
                    params = body.model_dump()
                    if params["dates"] is None:
                        params.pop("dates")
                    else:
                        try:
                            params["dates"] = validate_dates(store, session_id, params["dates"])
                        except ValueError as exc:
                            raise AdmissionJobError(str(exc)) from None
                    return admission_jobs().create(session_id, **params)
                jobs = admission_jobs()
                if operation == "publish":
                    return jobs.publish(session_id, draft_id, **body.model_dump())
                if operation == "list":
                    return jobs.list(session_id)
                return getattr(jobs, operation)(session_id, draft_id)
            result = await run_in_threadpool(invoke)
            if operation == "preview":
                return HTMLResponse(result, headers={
                    "Content-Security-Policy": "default-src 'none'; script-src 'none'; img-src data:; "
                                               "style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'",
                })
            return result
        except QnxIsolationError as exc:
            return JSONResponse({"detail": str(exc), "accepted": False}, status_code=400)
        except AdmissionJobError as exc:
            # These service branches precede persistence/enqueue. 503 is ambiguous,
            # including commit failure and executor.submit failure: never unlock it.
            rejected = ((operation == "create" and exc.status in {400, 409, 429}) or
                        (operation == "publish" and exc.status in {400, 404, 429}))
            return admission_error(exc.status, False if rejected else None)
        except Exception:
            return admission_error(503)

    @app.get("/api/sessions/{session_id}/admission/drafts")
    async def admission_list(session_id: str):
        return await admission_call("list", session_id)

    @app.post("/api/sessions/{session_id}/admission/drafts")
    async def admission_create(session_id: str, request: Request):
        return await admission_call("create", session_id, request=request)

    @app.get("/api/sessions/{session_id}/admission/drafts/{draft_id}")
    async def admission_get(session_id: str, draft_id: str):
        return await admission_call("get", session_id, draft_id)

    @app.get("/api/sessions/{session_id}/admission/drafts/{draft_id}/preview")
    async def admission_preview(session_id: str, draft_id: str):
        return await admission_call("preview", session_id, draft_id)

    @app.post("/api/sessions/{session_id}/admission/drafts/{draft_id}/publish")
    async def admission_publish(session_id: str, draft_id: str, request: Request):
        return await admission_call("publish", session_id, draft_id, request)

    @app.get("/api/qnx/captures")
    def qnx_captures():
        return qnx.captures()

    @app.get("/api/qnx/sessions")
    def qnx_sessions(serial: str = Query(min_length=1, max_length=200),
                     qnx_address: str = Query(min_length=1, max_length=253)):
        return qnx.sessions(serial, qnx_address)

    @app.get("/api/qnx/status")
    def qnx_status(capture_id: str = Query(pattern=r"^[0-9a-f]{32}$"), refresh: bool = False):
        return qnx.status(capture_id, refresh=refresh)

    @app.post("/api/qnx/start")
    def qnx_start(body: QnxStartRequest):
        return qnx.start(body.serial, body.qnx_address, body.interval_ms, body.max_duration_s, body.title)

    @app.post("/api/qnx/recover")
    def qnx_recover(body: QnxRecoverRequest):
        return qnx.recover(body.serial, body.qnx_address, body.remote_session_id, body.stop, body.title)

    @app.post("/api/qnx/stop")
    def qnx_stop(body: QnxCaptureRequest):
        return qnx.stop(body.capture_id)  # Upstream stop also pulls and converts.

    @app.post("/api/qnx/pull")
    def qnx_pull(body: QnxCaptureRequest):
        return qnx.pull(body.capture_id)

    @app.post("/api/qnx/import")
    def qnx_import(body: QnxCaptureRequest):
        return qnx.import_capture(body.capture_id)

    @app.get("/api/qnx/archive")
    def qnx_archive(capture_id: str = Query(pattern=r"^[0-9a-f]{32}$")):
        path = qnx.archive_path(capture_id)
        return FileResponse(path, media_type="application/x-tar", filename="qnx_" + capture_id + ".tar")

    @app.get("/api/top/status")
    def top_status(serial: Optional[str] = Query(None, min_length=1, max_length=200)):
        return top.status(serial)

    @app.post("/api/top/start")
    def top_start(body: TopStartRequest):
        try:
            return top.start(body.serial, body.count, body.interval, body.title)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/top/stop")
    def top_stop(body: TopTaskRequest):
        try:
            return top.stop(body.serial, body.capture_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/top/pull")
    def top_pull(body: TopRecoveryRequest):
        try:
            return top.pull(body.serial, body.capture_id, allow_unconfirmed=body.allow_unconfirmed)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(503, "本地归档写入失败，未覆盖已有归档") from exc

    @app.post("/api/top/clear")
    def top_clear(body: TopRecoveryRequest):
        return top.clear(body.serial, body.capture_id, allow_unconfirmed=body.allow_unconfirmed)

    @app.post("/api/top/import")
    def top_import(body: TopImportRequest):
        try:
            return top.import_capture(body.capture_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/top/archive")
    def top_archive(capture_id: Optional[str] = Query(None, pattern=r"^[0-9a-f]{32}$")):
        try:
            path = top.archive_path(capture_id)
            return FileResponse(path, media_type="text/plain", filename=top.archive_filename(path))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.exception_handler(AdbError)
    async def adb_error(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.get("/api/adb/devices")
    def adb_devices():
        return adb.devices()

    @app.get("/api/adb/status")
    def adb_status(serial: str = Query(min_length=1, max_length=200)):
        return adb.status(serial)

    @app.post("/api/adb/start")
    def adb_start(body: AdbStartRequest):
        return adb.start(body.serial, body.interval, body.tologcat, body.async_write)

    @app.post("/api/adb/stop")
    def adb_stop(body: AdbRequest):
        return adb.stop(body.serial)

    @app.post("/api/adb/delete-logs")
    def adb_delete_logs(body: AdbRequest):
        return adb.delete_logs(body.serial)

    @app.post("/api/adb/pull")
    def adb_pull(body: AdbPullRequest):
        if not import_lock.acquire(blocking=False):
            raise HTTPException(409, "已有导入正在进行，请稍后重试")
        try:
            return adb.pull(body.serial, store, body.title.strip())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        finally:
            import_lock.release()

    @app.post("/api/adb/pull-and-delete")
    def adb_pull_and_delete(body: AdbRequest):
        return adb.pull_and_delete(body.serial)

    app.add_middleware(LocalBoundary, token=token, port=port, development=development)

    @app.exception_handler(QnxIsolationError)
    async def qnx_isolation(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(KeyError)
    async def missing(_request, _exc):
        return JSONResponse({"detail": "会话或进程组不存在或已删除"}, status_code=404)

    @app.exception_handler(StorageBusy)
    async def storage_busy(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(StorageInsufficientSpace)
    async def storage_space(_request, exc):
        return JSONResponse({"detail": str(exc), "required_bytes": exc.required_bytes,
                             "free_bytes": exc.free_bytes}, status_code=507)

    @app.exception_handler(sqlite3.OperationalError)
    async def database_error(_request, _exc):
        return JSONResponse({"detail": "本地数据库忙碌或存储空间不足，请稍后重试"}, status_code=503)

    @app.get("/api/token")
    def session_token():
        return {"token": token}

    @app.get("/api/version")
    def app_version():
        return {"version": VERSION}

    @app.get("/api/compare")
    def compare(baseline: str, target: str,
                baseline_segment: Optional[int] = Query(None, ge=0, le=2**63 - 1),
                target_segment: Optional[int] = Query(None, ge=0, le=2**63 - 1)):
        from perf_compare import compare_sessions
        try:
            return compare_sessions(store, baseline, target, baseline_segment, target_segment)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    def analysis_stream(compute_result, slots, label):
        async def events():
            if not slots.acquire(blocking=False):
                yield json.dumps(dict(type="error", message=f"已有{label}正在计算，请稍后重试"), ensure_ascii=False) + "\n"
                return
            stopped = threading.Event()
            lock = threading.Lock()
            messages = deque(maxlen=32)
            started = time.monotonic()

            def emit(message):
                payload = json.dumps(message, ensure_ascii=False, allow_nan=False) + "\n"
                with lock:
                    messages.append(payload)

            def compute():
                try:
                    result = compute_result(
                        progress=lambda value: emit(dict(type="progress", **value)),
                        cancelled=stopped.is_set)
                    if not stopped.is_set():
                        emit(dict(type="result", data=result))
                except CancelledError:
                    pass
                except KeyError:
                    emit(dict(type="error", message="会话不存在或已删除"))
                except ValueError as exc:
                    emit(dict(type="error", message=str(exc)))
                except sqlite3.OperationalError:
                    if not stopped.is_set():
                        emit(dict(type="error", message="本地数据库忙碌或存储空间不足，请稍后重试"))
                except Exception:
                    emit(dict(type="error", message=f"{label}计算失败，请稍后重试"))
                finally:
                    slots.release()

            worker = threading.Thread(target=compute, name="session-analysis", daemon=True)
            try:
                worker.start()
            except BaseException:
                slots.release()
                raise
            try:
                while True:
                    with lock:
                        batch = list(messages)
                        messages.clear()
                    for payload in batch:
                        yield payload
                    if not worker.is_alive():
                        # A final message may have arrived since draining the queue.
                        with lock:
                            tail = list(messages)
                            messages.clear()
                        for payload in tail:
                            yield payload
                        break
                    yield json.dumps(dict(type="heartbeat", elapsed=int(time.monotonic() - started))) + "\n"
                    await asyncio.sleep(0.25)
            finally:
                # Abort both Python aggregation and long SQLite sorts on disconnect.
                stopped.set()
                await asyncio.to_thread(worker.join)

        return StreamingResponse(events(), media_type="application/x-ndjson",
                                 headers={"X-Accel-Buffering": "no"})

    @app.get("/api/compare/stream")
    async def compare_stream(baseline: str, target: str,
                             baseline_segment: Optional[int] = Query(None, ge=0, le=2**63 - 1),
                             target_segment: Optional[int] = Query(None, ge=0, le=2**63 - 1)):
        from perf_compare import compare_sessions
        return analysis_stream(
            lambda **callbacks: compare_sessions(store, baseline, target, baseline_segment, target_segment, **callbacks),
            compare_slots, "对比")

    def checked_report_dates(session_id, dates):
        try:
            return validate_dates(store, session_id, dates)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/sessions/{session_id}/report-dates")
    def available_report_dates(session_id: str):
        with store.connect() as db:
            return report_dates(db, session_id)

    @app.get("/api/sessions/{session_id}/report/stream")
    async def report_stream(session_id: str, style: Literal["default", "compact"] = "default",
                            dates: Optional[list[str]] = Query(default=None)):
        dates = await run_in_threadpool(checked_report_dates, session_id, dates)
        def prepare_report(**callbacks):
            # Keep HTML out of NDJSON; the download endpoint reuses this selection's cache.
            params = []
            if style == "compact":
                callbacks["style"] = style
                params.append(("style", style))
            if dates is not None:
                callbacks["dates"] = dates
                params.extend(("dates", day) for day in dates)
            render_report(store, session_id, **callbacks)
            return f"/api/sessions/{session_id}/report" + ("?" + urlencode(params) if params else "")

        return analysis_stream(prepare_report, report_slots, "性能分析")

    def storage_operation(action, *args):
        # Sync routes run in FastAPI's worker pool. Hold the import lock through
        # database commit AND filesystem cleanup, including capture state saves.
        if not import_lock.acquire(blocking=False):
            raise StorageBusy("已有导入或存储维护正在进行，请稍后重试")
        try:
            return action(*args)
        finally:
            import_lock.release()

    def require_storage_confirmation(body):
        if body.confirm is not True:
            raise HTTPException(400, "请明确确认存储维护操作")

    @app.get("/api/storage")
    def storage_usage():
        return storage_operation(store.storage_usage)

    @app.post("/api/storage/delete")
    def storage_delete(body: StorageDeleteRequest):
        require_storage_confirmation(body)
        return storage_operation(store.delete_many, body.session_ids)

    @app.post("/api/storage/retry-cleanup")
    def storage_retry(body: StorageConfirmation):
        require_storage_confirmation(body)
        return storage_operation(store.retry_pending_cleanup)

    @app.post("/api/storage/reclaim")
    def storage_reclaim(body: StorageConfirmation):
        require_storage_confirmation(body)
        return storage_operation(store.reclaim_space)

    @app.post("/api/storage/trim")
    def storage_trim(body: StorageDeleteRequest):
        require_storage_confirmation(body)
        try:
            return storage_operation(store.trim_records, list(body.session_ids))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/storage/reimport")
    def storage_reimport(body: StorageReimportRequest):
        require_storage_confirmation(body)
        try:
            return storage_operation(store.reimport_records, body.session_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/sessions")
    def sessions():
        return store.sessions()

    @app.post("/api/import")
    async def import_logs(request: Request):
        if not import_lock.acquire(blocking=False):
            raise HTTPException(409, "已有导入正在进行，请稍后重试")
        try:
            async with upload_form(request) as form:
                files = form.getlist("files")
                title = form.get("title", "")
                device_name = form.get("device_name", "")
                if not files or any(not isinstance(file, UploadFile) for file in files):
                    raise HTTPException(400, "请选择 1 至 5 个日志文件")
                if not isinstance(title, str) or len(title) > 120:
                    raise HTTPException(400, "会话名称最多 120 个字符")
                if not isinstance(device_name, str) or len(device_name) > 120:
                    raise HTTPException(400, "设备名称最多 120 个字符")
                if any(key not in ("files", "title", "device_name") for key in form):
                    raise HTTPException(400, "包含不支持的表单字段")
                if any(file.size is None or file.size > MAX_FILE_BYTES for file in files):
                    raise HTTPException(413, "每个日志文件最多 1 GB（1024 MB）")
                sources = [(file.filename or "perf.log", file.file) for file in files]
                try:
                    return await run_in_threadpool(store.import_files, sources, title.strip(),
                                                   device_name=device_name.strip())
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc
        finally:
            import_lock.release()

    @app.post("/api/sessions/merge")
    def merge_sessions(body: SessionMergeRequest):
        try:
            return storage_operation(store.merge_sessions, body.session_ids, body.name)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/sessions/{session_id}")
    def overview(session_id: str):
        return store.overview(session_id)

    @app.delete("/api/sessions/{session_id}")
    def delete(session_id: str):
        result = storage_operation(store.delete_many, [session_id])
        if not result["deleted_ids"]:
            raise HTTPException(404, "会话不存在或已删除")
        return dict(result, deleted=True)

    @app.get("/api/sessions/{session_id}/series")
    def series(session_id: str, kind: Literal["S", "P", "D", "DE", "DP"],
               limit: int = Query(1500, ge=64, le=5000),
               pid: Optional[int] = Query(None, ge=0, le=2**63 - 1),
               segment: Optional[int] = Query(None, ge=0, le=2**63 - 1),
               name: Optional[str] = Query(None, max_length=1024 * 1024)):
        return store.series(session_id, kind, limit, pid, segment, name)

    @app.get("/api/sessions/{session_id}/process-references")
    def process_references(session_id: str,
                           segment: int = Query(..., ge=0, le=2**63 - 1),
                           limit: int = Query(1500, ge=64, le=5000)):
        return store.process_references(session_id, segment, limit)

    @app.get("/api/sessions/{session_id}/statistics")
    def statistics(session_id: str, kind: Literal["S", "P", "D", "DE", "DP"],
                   pid: Optional[int] = Query(None, ge=0, le=2**63 - 1),
                   segment: Optional[int] = Query(None, ge=0, le=2**63 - 1),
                   name: Optional[str] = Query(None, max_length=1024 * 1024)):
        return store.statistics(session_id, kind, pid, segment, name)

    @app.get("/api/sessions/{session_id}/processes")
    def processes(session_id: str,
                  sort: Literal["cpu_peak", "cpu_avg", "cpu_p95", "cpu_p99", "rss_peak_kb", "rss_avg_kb", "rss_p95_kb", "rss_p99_kb", "read_kb", "write_kb", "wait_peak", "dmabuf_peak_kb"] = "cpu_peak",
                  limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0, le=2**63 - 1),
                  q: str = Query("", max_length=256), with_total: bool = False, merge_names: bool = False,
                  segment: Optional[int] = Query(None, ge=0,le=2**63 - 1)):
        return store.processes(session_id, sort, limit, offset, q, with_total, merge_names, segment)

    @app.get("/api/sessions/{session_id}/groups")
    def groups(session_id: str):
        return store.groups(session_id)

    @app.post("/api/sessions/{session_id}/groups", status_code=201)
    def create_group(session_id: str, body: GroupRequest):
        try:
            return store.save_group(session_id, body.model_dump())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/sessions/{session_id}/groups/{group_id}")
    def group(session_id: str, group_id: str):
        return store.group(session_id, group_id)

    @app.put("/api/sessions/{session_id}/groups/{group_id}")
    def update_group(session_id: str, group_id: str, body: GroupRequest):
        try:
            return store.save_group(session_id, body.model_dump(), group_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.delete("/api/sessions/{session_id}/groups/{group_id}")
    def delete_group(session_id: str, group_id: str):
        if not store.delete_group(session_id, group_id):
            raise HTTPException(404, "进程组不存在或已删除")
        return {"deleted": True}

    @app.get("/api/sessions/{session_id}/groups/{group_id}/analysis")
    def group_analysis(session_id: str, group_id: str, kind: Literal["P", "DP"] = "P",
                       limit: int = Query(600, ge=64, le=5000)):
        return store.group_analysis(session_id, group_id, kind, limit)

    @app.get("/api/sessions/{session_id}/groups/{group_id}/resources")
    def group_resources(session_id: str, group_id: str):
        return store.group_resources(session_id, group_id)

    @app.get("/api/sessions/{session_id}/report-settings")
    def report_settings(session_id: str):
        return store.report_settings(session_id)

    @app.put("/api/sessions/{session_id}/report-settings")
    def save_report_settings(session_id: str, body: ReportSettingsRequest):
        try:
            return store.save_report_settings(session_id, body.model_dump())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/sessions/{session_id}/note")
    def get_session_note(session_id: str):
        return {"note": store.session_note(session_id)}

    @app.put("/api/sessions/{session_id}/note")
    def save_session_note(session_id: str, body: SessionNoteRequest):
        return {"note": store.save_session_note(session_id, body.note)}

    @app.get("/api/sessions/{session_id}/report")
    def report(session_id: str, style: Literal["default", "compact"] = "default",
               dates: Optional[list[str]] = Query(default=None)):
        dates = checked_report_dates(session_id, dates)
        options = {} if dates is None else {"dates": dates}
        if style == "compact":
            options["style"] = style
        try:
            document = render_report(store, session_id, **options)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        document = document.replace(
            "</header>", "</header>" + session_note_section(store.session_note(session_id)), 1)
        session = store.session(session_id)
        filename = safe_filename(session["name"], fallback="report") + ".html"
        csp = COMPACT_REPORT_CSP if style == "compact" else REPORT_CSP
        if session.get("summary", {}).get("source_format") == "qnx":
            from perf_qnx_report import REPORT_CSP as QNX_REPORT_CSP
            csp = QNX_REPORT_CSP
        return HTMLResponse(document, headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename, safe=""),
            "Content-Security-Policy": csp + "; sandbox allow-scripts allow-modals",
        })

    @app.get("/api/{remaining:path}")
    def unknown_api(remaining: str):
        raise HTTPException(404, "接口不存在")

    assets = Path(frontend) if frontend else Path(__file__).parent / "frontend" / "dist"
    if (assets / "index.html").is_file():
        app.mount("/", StaticFiles(directory=str(assets), html=True), name="frontend")
    else:
        @app.get("/")
        def not_built():
            return Response("前端尚未构建，请先在 frontend 目录执行 npm run build。", media_type="text/plain", status_code=503)
    return app