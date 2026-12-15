"""Routes for the password-protected temporary storage page: https://188.ms/188.ms"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.templating import Jinja2Templates

from .config import Config
from .temp_store_upload import receive_store_request
from .temp_store import (
    DEFAULT_EXPIRY, EXPIRY_OPTIONS, MAX_PASSWORD_LEN, TEXT_MAX_BYTES, Item, RateLimiter, TempStore,
    TempStoreError,
)
from .tron_stats import resolve_client_ip

LOGGER = logging.getLogger(__name__)
PAGE = "/188.ms"
CLEANUP_INTERVAL = 600  # seconds between expiry sweeps in the web process
FAIL_LIMIT, FAIL_WINDOW = 10, 600       # wrong-password attempts per IP per 10 minutes
STORE_LIMIT, STORE_WINDOW = 30, 3600    # uploads per IP per hour
FORM_OVERHEAD = 2 * 1024 * 1024         # multipart envelope + text + other fields


def content_disposition(filename: str) -> str:
    """attachment header with an ASCII fallback plus RFC 5987 filename* for Chinese names."""
    fallback = "".join(c if 32 <= ord(c) < 127 and c not in '"\\;%' else "_" for c in filename) or "file"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


def fmt_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{n}B"


def fmt_left(seconds: float) -> str:
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}天{hours}小时"
    if hours:
        return f"{hours}小时{minutes}分钟"
    return f"{max(1, minutes)}分钟"


def register_temp_store(app: FastAPI, config: Config, templates: Jinja2Templates) -> TempStore | None:
    if not config.temp_store:
        return None
    directory = Path(config.temp_store_dir) if config.temp_store_dir else config.db_path.parent / "temp_store"
    store = TempStore(
        directory, max_file_bytes=config.temp_store_max_mb * 1024 * 1024,
        total_cap_bytes=config.temp_store_total_mb * 1024 * 1024,
        min_free_bytes=config.temp_store_min_free_mb * 1024 * 1024,
    )
    fail_limiter = RateLimiter(FAIL_LIMIT, FAIL_WINDOW)
    store_limiter = RateLimiter(STORE_LIMIT, STORE_WINDOW)
    app.state.temp_store = store
    app.state.temp_fail_limiter = fail_limiter
    app.state.temp_store_limiter = store_limiter
    headers = {"Cache-Control": "no-store"}

    def client_key(request: Request) -> str:
        peer = request.client.host if request.client else None
        ip = resolve_client_ip(peer, request.headers.get("x-real-ip", ""), request.headers.get("x-forwarded-for", ""))
        return ip or "local"

    def render(request: Request, status: int = 200, **extra) -> HTMLResponse:
        context = {
            "request": request, "tab": "store", "message": "", "kind": "error", "item": None, "password": "",
            "text": "", "expiry": DEFAULT_EXPIRY, "expiry_options": [(k, v[0]) for k, v in EXPIRY_OPTIONS.items()],
            "max_file_mb": store.max_file_bytes // (1024 * 1024), "text_max_kb": TEXT_MAX_BYTES // 1024,
            "max_password": MAX_PASSWORD_LEN, "fmt_size": fmt_size,
        }
        context.update(extra)
        return templates.TemplateResponse(request=request, name="temp_store.html", context=context,
                                          status_code=status, headers=headers)

    def blocked_page(request: Request, wait: int, tab: str) -> HTMLResponse:
        minutes = max(1, (wait + 59) // 60)
        return render(request, 429, tab=tab, message=f"尝试次数太多，请约 {minutes} 分钟后再试")

    def item_view(request: Request, item: Item, password: str, message: str = "", kind: str = "success"):
        return render(
            request, tab="open", item=item, password=password, message=message, kind=kind,
            text=store.read_text(item), left=fmt_left(item.expires_at - time.time()),
        )

    async def read_form(request: Request):
        form = await request.form(max_files=1, max_fields=10, max_part_size=TEXT_MAX_BYTES * 2)
        return form

    def drop_stored(name: str) -> None:
        if name:
            store._remove_files(name)

    @app.get(PAGE, response_class=HTMLResponse)
    async def temp_store_home(request: Request, tab: str = "store"):
        return render(request, tab="open" if tab == "open" else "store")

    @app.post(PAGE + "/store", response_class=HTMLResponse)
    async def temp_store_save(request: Request):
        key = client_key(request)
        wait = max(store_limiter.retry_after(key), fail_limiter.retry_after(key))
        if wait:
            return blocked_page(request, wait, "store")
        try:
            length = int(request.headers.get("content-length") or 0)
        except ValueError:
            length = 0
        store_limiter.hit(key)
        try:
            got = await receive_store_request(
                store, request.headers.get("content-type", ""), request.stream(), length)
        except TempStoreError as exc:
            status = 413 if exc.code in ("too_big", "no_space") else 400
            return render(request, status, message=exc.message)
        except Exception:  # client went away / broken body: the parser already removed its partial file
            return render(request, 400, message="上传失败：连接中断或格式不对，请重试")
        password = got.fields.get("password", "")
        text = got.fields.get("text", "")
        expiry = got.fields.get("expiry") or DEFAULT_EXPIRY
        stored = (got.stored_name, got.file_size) if got.stored_name else None
        try:
            item = await asyncio.to_thread(
                store.store, password, text, None, got.file_name, expiry, stored,
            )
        except TempStoreError as exc:
            drop_stored(got.stored_name)
            if exc.code == "exists":
                fail_limiter.hit(key)  # "already used" tells an attacker a password is taken: count it as a guess
            status = 409 if exc.code == "exists" else (507 if exc.code == "no_space" else 400)
            shown_expiry = expiry if expiry in EXPIRY_OPTIONS else DEFAULT_EXPIRY
            return render(request, status, message=exc.message, text=text, expiry=shown_expiry)
        except BaseException:
            drop_stored(got.stored_name)
            raise
        return render(
            request, tab="stored", kind="success", item=item, password=password,
            left=fmt_left(item.expires_at - time.time()),
            expiry_label=EXPIRY_OPTIONS[expiry][0],
        )

    async def authed(request: Request, tab: str = "open"):
        """(password, item, error response). Counts failures per IP; blocked IPs get 429."""
        key = client_key(request)
        wait = fail_limiter.retry_after(key)
        if wait:
            return "", None, blocked_page(request, wait, tab)
        form = await request.form(max_fields=10, max_part_size=64 * 1024)
        password = str(form.get("password") or "")
        item = await asyncio.to_thread(store.lookup, password)
        if item is None:
            fail_limiter.hit(key)
            return password, None, render(request, 404, tab=tab, message="密码不对，或内容已过期/已被删除")
        return password, item, None

    @app.post(PAGE + "/open", response_class=HTMLResponse)
    async def temp_store_open(request: Request):
        password, item, error = await authed(request)
        if error is not None:
            return error
        return item_view(request, item, password)

    @app.post(PAGE + "/download")
    async def temp_store_download(request: Request):
        password, item, error = await authed(request)
        if error is not None:
            return error
        path = store.file_path(item)
        if path is None:
            return render(request, 404, message="这个密码下没有文件")
        return FileResponse(
            path, media_type="application/octet-stream",
            headers={"Content-Disposition": content_disposition(item.file_name or "file"),
                     "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @app.post(PAGE + "/delete", response_class=HTMLResponse)
    async def temp_store_delete(request: Request):
        password, item, error = await authed(request)
        if error is not None:
            return error
        await asyncio.to_thread(store.delete, password)
        return render(request, tab="store", kind="success", message="已删除，文字和文件都已从服务器清除")

    previous_lifespan = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(inner_app):
        async def loop() -> None:
            while True:
                try:
                    await asyncio.to_thread(store.purge_expired)
                except Exception:  # never let a sweep failure kill the task
                    LOGGER.exception("temp store cleanup failed")
                await asyncio.sleep(CLEANUP_INTERVAL)

        task = asyncio.create_task(loop())  # 后台定期清理过期内容（访问时也会清理）
        try:
            async with previous_lifespan(inner_app) as state:
                yield state
        finally:
            task.cancel()

    app.router.lifespan_context = lifespan

    return store
