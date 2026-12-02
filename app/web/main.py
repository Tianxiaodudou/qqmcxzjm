"""FastAPI 应用装配：路由、静态 UI、全局异常处理、生命周期。"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import env, errors, security
from .context import manager, service

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("qqmusic.app")


@asynccontextmanager
async def lifespan(_: FastAPI):
    logger.info("QQ音乐下载器服务启动，数据目录 %s", env.DATA_DIR)
    try:
        await manager.start()
    except Exception as exc:  # noqa: BLE001
        logger.warning("任务队列启动失败：%s", security.sanitize_log(str(exc)))
    try:
        yield
    finally:
        await manager.stop()
        await service.close()
        logger.info("QQ音乐下载器服务已停止")


app = FastAPI(
    title="QQ音乐下载器",
    version=env.APP_VERSION,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)


# --------------------------------------------------------------------------
# 全局异常处理：凭证过期统一处理，其它错误统一错误码
# --------------------------------------------------------------------------
@app.exception_handler(errors.LoginExpiredError)
async def _handle_login_expired(_: Request, exc: errors.LoginExpiredError) -> JSONResponse:
    logger.info("登录已过期，已清空凭证")
    return JSONResponse(
        status_code=exc.status_code,
        content={"ok": False, "code": exc.code, "message": exc.message},
    )


@app.exception_handler(errors.AppError)
async def _handle_app_error(_: Request, exc: errors.AppError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"ok": False, "code": exc.code, "message": exc.message},
    )


@app.exception_handler(Exception)
async def _handle_unexpected(_: Request, exc: Exception) -> JSONResponse:
    reason = errors.classify(exc)
    safe_message = security.sanitize_log(f"{type(exc).__name__}: {exc}")
    logger.warning("未预期错误：%s", safe_message[:500])
    if reason == errors.CREDENTIAL_EXPIRED:
        from . import store

        store.clear_credentials()
        return JSONResponse(
            status_code=401,
            content={"ok": False, "code": errors.CREDENTIAL_EXPIRED, "message": "登录已过期，请重新登录"},
        )
    return JSONResponse(
        status_code=500,
        content={"ok": False, "code": "internal_error", "message": "服务内部错误，请稍后重试"},
    )


# --------------------------------------------------------------------------
# API 路由
# --------------------------------------------------------------------------
from .routers_music import router as music_router  # noqa: E402
from .routers_blocks import router as blocks_router  # noqa: E402
from .routers_local import router as local_router  # noqa: E402
from .routers_tasks import router as tasks_router  # noqa: E402

async def health() -> dict:
    from . import store

    return {
        "ok": True,
        "version": env.APP_VERSION,
        "gateway_prefix": env.GATEWAY_PREFIX,
        "logged_in": store.is_logged_in(),
    }


# 飞牛应用网关会把「网关前缀」原样透传给应用 socket（例如
# /app/qqmusic-downloader/api/health 到达应用时仍带前缀），
# 因此 API 必须同时在「网关前缀」与「根路径」下注册：
#   /app/qqmusic-downloader/api/*  ← 应用内 iframe / 桌面窗口
#   /api/*                          ← 网关已剥离前缀或直连场景
_API_PREFIXES: list[str] = []
for _candidate in (env.GATEWAY_PREFIX.rstrip("/"), ""):
    if _candidate not in _API_PREFIXES:
        _API_PREFIXES.append(_candidate)

for _p in _API_PREFIXES:
    _tag = _p.strip("/").replace("/", "-") or "root"
    # 顺序很重要：music 里有通配路由 GET /song/{songmid}，会吞掉
    # /song/byid、/song/stats、/song/similar；先注册 blocks 保证这三条命中自身。
    app.include_router(blocks_router, prefix=f"{_p}/api")
    app.include_router(music_router, prefix=f"{_p}/api")
    app.include_router(tasks_router, prefix=f"{_p}/api")
    app.include_router(local_router, prefix=f"{_p}/api")
    app.add_api_route(
        f"{_p}/api/health",
        health,
        methods=["GET"],
        name=f"api-health-{_tag}",
        include_in_schema=False,
    )


# --------------------------------------------------------------------------
# 静态 UI（同时兼容网关前缀与直连访问）
# --------------------------------------------------------------------------
_UI_DIR = env.UI_DIR if env.UI_DIR.exists() else Path(__file__).resolve().parent.parent / "ui"


class _VersionAwareStaticFiles(StaticFiles):
    """静态资源缓存策略（v1.3.4）。

    飞牛网关透传静态文件时不带 Cache-Control，浏览器会按 Last-Modified 启发式缓存
    style.css / app.js；升级后不手动强刷就一直吃旧界面，表现为「新版本没变化」。
    这里显式声明：带 ?v=<版本> 的 URL 可以长期缓存，其余每次都要回源校验。
    """

    async def get_response(self, path: str, scope):  # type: ignore[override]
        response = await super().get_response(path, scope)
        query = (scope.get("query_string") or b"").decode("latin-1")
        if "v=" in query:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


_INDEX_HTML = _UI_DIR / "index.html"
_ASSET_STAMP = f"?v={env.APP_VERSION}"


def _render_index() -> str:
    """返回注入了资源版本号的 index.html。

    资源 URL 带版本号后，升级必然取到新 css/js，不再依赖用户手动强刷。
    """
    html = _INDEX_HTML.read_text(encoding="utf-8")
    for asset in (
        "static/style.css",
        "static/mobile.css",
        "static/app.js",
        "static/images/donate-wx.png",
        "static/images/donate-ali.png",
    ):
        html = html.replace(f'"{asset}"', f'"{asset}{_ASSET_STAMP}"')
    return html


async def index():
    """返回前端入口页面（禁缓存，并让 css/js 带上版本号）。"""
    return HTMLResponse(
        _render_index(),
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


async def favicon():
    """返回应用图标。"""
    return FileResponse(_UI_DIR / "images" / "icon_64.png")


# 同时兼容「网关前缀访问」与「直连根路径访问」两种方式
_prefixes: list[str] = []
for _candidate in (env.GATEWAY_PREFIX, ""):
    if _candidate not in _prefixes:
        _prefixes.append(_candidate)

for _prefix in _prefixes:
    _suffix = _prefix.strip("/").replace("/", "-") or "root"
    app.mount(
        f"{_prefix}/static",
        _VersionAwareStaticFiles(directory=str(_UI_DIR)),
        name=f"ui-static-{_suffix}",
    )
    app.add_api_route(
        f"{_prefix}/",
        index,
        methods=["GET"],
        name=f"ui-index-{_suffix}",
        include_in_schema=False,
    )
    app.add_api_route(
        f"{_prefix}/favicon.ico",
        favicon,
        methods=["GET"],
        name=f"ui-favicon-{_suffix}",
        include_in_schema=False,
    )
