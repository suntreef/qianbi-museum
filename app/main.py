"""FastAPI 入口：API 路由 + 页面路由 + 静态资源 + 照片访问。"""
import secrets as _secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from . import models
from .api import router as api_router
from .auth import current_user, ensure_default_admin
from .auction import start_auto_sync
from .backup import start_daily
from .batch import start_worker
from .config import APP_VERSION, PHOTO_DIR, PUB_TOKEN, STATIC_DIR
from .extras import router as extras_router
from .models import get_conn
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
    start_auto_sync()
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
        # 公开照片可长缓存；凭证/标签照由 media 接口标 private，这里不覆盖
        resp.headers.setdefault("Cache-Control", "public, max-age=604800, immutable")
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


def _media_access(rel: str) -> str:
    """判定媒体文件公开级别：public（游客可看）/ login（登录可见）/ staff（录入及以上）。

    - 凭证附件（发票/协议，att_*）：staff，与档案接口的可见范围一致
    - 标签照（label*）：login，不进游客导览
    - 藏品展示照、缩略图、讲解音频、站点 Logo：public
      （含草稿的展示照，配合先打印展签后确认的流程；防遍历靠 PUB_TOKEN）
    - 数据库里查不到的孤儿文件：login（宁可多一道登录，不裸奔）
    """
    parts = Path(rel).parts
    name = parts[-1] if parts else ""
    if rel == "settings/logo.png":
        return "public"
    if name.startswith("att_"):
        return "staff"
    if name.startswith("label"):
        return "login"
    # 缩略图 {id}/thumbs/{原图名}.webp|jpg → 还原原图相对路径查库
    orig = rel
    if len(parts) == 3 and parts[1] == "thumbs":
        orig = f"{parts[0]}/{Path(name).stem}.jpg"
    try:
        with get_conn() as conn:
            row = conn.execute(
                """SELECT p.shot_type, i.status FROM photo p
                   JOIN item i ON i.id = p.item_id WHERE p.file_path = ?""",
                (orig,)).fetchone()
            if row:
                if row["shot_type"].startswith("label"):
                    return "login"
                return "public"
            if name == "intro.mp3" and parts[0].isdigit():
                r2 = conn.execute("SELECT status FROM item WHERE id = ?",
                                  (int(parts[0]),)).fetchone()
                if r2:
                    return "public"
                return "login"
            if conn.execute("SELECT 1 FROM attachment WHERE file_path = ?",
                            (rel,)).fetchone():
                return "staff"
    except Exception:
        return "login"
    return "login"


@app.get("/media/{rel:path}", include_in_schema=False)
def media_file(rel: str, request: Request):
    """照片/凭证/音频访问：按公开级别鉴权，不再整目录裸奔。

    公开文件在设了 PUB_TOKEN 时要求 ?t=口令（游客页接口已把口令带进 URL），
    已登录用户不受口令限制。
    """
    base = PHOTO_DIR.resolve()
    target = (base / rel).resolve()
    if base not in target.parents or not target.is_file():
        raise HTTPException(404, "文件不存在")
    level = _media_access(rel)
    user = current_user(request)
    if level == "staff" and not (user and user["role"] in ("admin", "staff")):
        raise HTTPException(404, "文件不存在")
    if level == "login" and not user:
        raise HTTPException(404, "文件不存在")
    if level == "public" and PUB_TOKEN and not user:
        if not _secrets.compare_digest(request.query_params.get("t", ""), PUB_TOKEN):
            raise HTTPException(404, "文件不存在")
    cache = ("public, max-age=604800, immutable" if level == "public"
             else "private, max-age=604800")
    return FileResponse(target, headers={"Cache-Control": cache})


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
