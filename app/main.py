"""FastAPI 入口：API 路由 + 页面路由 + 静态资源 + 照片访问。"""
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from . import models
from .api import router as api_router
from .auth import ensure_default_admin
from .backup import start_daily
from .batch import start_worker
from .config import APP_VERSION, PHOTO_DIR, STATIC_DIR
from .extras import router as extras_router
from .seeds.dict_seed import load_seeds
from .services import llm as services_llm
from .services import ocr
from .webui import router as web_router


@asynccontextmanager
async def lifespan(_: FastAPI):
    models.init_db()
    load_seeds()
    ensure_default_admin()
    services_llm.load_from_db()   # 恢复网页内 AI 配置（必须在 init_db 之后）
    start_worker()
    start_daily()
    yield


app = FastAPI(title="钱币博物馆藏品入库系统", lifespan=lifespan)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp: Response = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; "
        "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
        "manifest-src 'self'; worker-src 'self'; connect-src 'self'")
    # 藏品照片与缩略图内容不变，放心缓存一周；带版本号的静态资源同理
    # PWA 入口文件不缓存，避免新版本发布后手机一直用旧清单
    p = request.url.path
    if p.startswith("/media/"):
        resp.headers["Cache-Control"] = "public, max-age=604800, immutable"
    elif p in ("/manifest.webmanifest", "/sw.js", "/icon-192.png", "/icon-512.png"):
        resp.headers["Cache-Control"] = "no-cache"
    elif p.startswith("/static/"):
        resp.headers["Cache-Control"] = "public, max-age=604800"
    else:
        # 页面文档与 API 一律协商缓存：升级新版本后浏览器立即拿到新 HTML，
        # 不会出现「新版 HTML + 旧缓存 CSS」的样式错配（统计卡竖排重叠的根源）
        resp.headers.setdefault("Cache-Control", "no-cache")
    return resp


app.include_router(web_router)
app.include_router(api_router)
app.include_router(extras_router)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.mount("/media", StaticFiles(directory=str(PHOTO_DIR)), name="media")


# PWA：manifest / service worker / 图标放在根路径（同源作用域覆盖整站）
@app.get("/manifest.webmanifest", include_in_schema=False)
def pwa_manifest():
    from fastapi.responses import FileResponse
    return FileResponse(STATIC_DIR / "manifest.webmanifest",
                        media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
def pwa_sw():
    from fastapi.responses import FileResponse
    return FileResponse(STATIC_DIR / "sw.js", media_type="application/javascript")


@app.get("/icon-{size}.png", include_in_schema=False)
def pwa_icon(size: str):
    from fastapi.responses import FileResponse
    f = STATIC_DIR / f"icon-{size}.png"
    if size not in ("192", "512") or not f.exists():
        from fastapi import HTTPException
        raise HTTPException(404)
    return FileResponse(f, media_type="image/png")


@app.get("/api/health")
def health():
    """部署后先访问这个确认服务正常、API Key 已配置（可选）、OCR 可用。"""
    return {
        "status": "ok",
        "llm_configured": services_llm.is_enabled(),
        "ocr_available": ocr.available(),
    }
