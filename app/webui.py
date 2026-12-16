"""页面路由（Jinja2 服务端渲染，无前端构建步骤，NAS 友好）。"""
import secrets as _secrets
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from .auth import COOKIE, current_user, login_user, make_token
from .config import APP_VERSION, COOKIE_SECURE, PHOTO_DIR, PUB_TOKEN
from .models import get_setting

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _authed(request: Request) -> bool:
    return current_user(request) is not None


def _site() -> dict:
    """站点自定义信息：名称 / LOGO 印章字符 / LOGO 图片。"""
    return {"name": get_setting("site_name", "钱币博物馆"),
            "char": get_setting("logo_char", "泉"),
            "img": (PHOTO_DIR / "settings" / "logo.png").exists()}


def _ctx(request: Request, **kw) -> dict:
    return {"user": current_user(request), "site": _site(),
            "version": APP_VERSION, **kw}


@router.get("/")
def home(request: Request):
    return RedirectResponse("/dashboard" if _authed(request) else "/login", 303)


@router.get("/wishlist")
def wishlist_page(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", 303)
    return templates.TemplateResponse(request, "wishlist.html", _ctx(request))


@router.get("/dashboard")
def dashboard_page(request: Request):
    if not _authed(request):
        return RedirectResponse("/login", 303)
    return templates.TemplateResponse(request, "dashboard.html", _ctx(request))


@router.get("/pub")
def pub_gallery_page(request: Request):
    """馆藏精选展厅首页（免登录，展签扫码/馆内二维码可直接到达）。"""
    if PUB_TOKEN and not _secrets.compare_digest(
            request.query_params.get("t", ""), PUB_TOKEN):
        return RedirectResponse("/login", 303)
    return templates.TemplateResponse(request, "pub_gallery.html", _ctx(request))


@router.get("/login")
def login_page(request: Request):
    if _authed(request):
        return RedirectResponse("/dashboard", 303)
    return templates.TemplateResponse(request, "login.html", _ctx(request))


@router.post("/login")
def login_submit(request: Request, username: str = Form(""), password: str = Form("")):
    ip = request.client.host if request.client else "?"
    user = login_user(ip, username.strip(), password)
    if not user:
        return templates.TemplateResponse(
            request, "login.html", _ctx(request, error="用户名或口令不对（连续失败将临时锁定）"),
            status_code=401)
    resp = RedirectResponse("/dashboard", 303)
    resp.set_cookie(COOKIE, make_token(user["id"]), httponly=True,
                    samesite="lax", max_age=30 * 86400, secure=COOKIE_SECURE)
    return resp


@router.get("/capture")
def capture_page(request: Request):
    if not _authed(request):
        return RedirectResponse("/login", 303)
    return templates.TemplateResponse(request, "capture.html", _ctx(request))


@router.get("/items")
def items_page(request: Request):
    if not _authed(request):
        return RedirectResponse("/login", 303)
    return templates.TemplateResponse(request, "items.html", _ctx(request))


@router.get("/my")
def my_page(request: Request):
    """我的：个人中心 + 馆藏管理/系统入口聚合（对应底部 Tab「我的」）。"""
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", 303)
    return templates.TemplateResponse(request, "my.html", _ctx(request))


@router.get("/items/{item_id}")
def item_detail_page(item_id: int, request: Request):
    if not _authed(request):
        return RedirectResponse("/login", 303)
    return templates.TemplateResponse(request, "item_detail.html",
                                      _ctx(request, item_id=item_id, pub_token=PUB_TOKEN))


@router.get("/items/{item_id}/print")
def item_print_page(item_id: int, request: Request):
    if not _authed(request):
        return RedirectResponse("/login", 303)
    return templates.TemplateResponse(request, "item_print.html", _ctx(request, item_id=item_id))


@router.get("/locations")
def locations_page(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", 303)
    if user["role"] != "admin":
        return RedirectResponse("/items", 303)
    return templates.TemplateResponse(request, "locations.html", _ctx(request))


@router.get("/inventory")
def inventory_page(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", 303)
    if user["role"] not in ("admin", "staff"):
        return RedirectResponse("/items", 303)
    return templates.TemplateResponse(request, "inventory.html", _ctx(request))


@router.get("/batch")
def batch_page(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", 303)
    if user["role"] not in ("admin", "staff"):
        return RedirectResponse("/items", 303)
    return templates.TemplateResponse(request, "batch.html", _ctx(request))


@router.get("/checkup")
def checkup_page(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", 303)
    if user["role"] != "admin":
        return RedirectResponse("/items", 303)
    return templates.TemplateResponse(request, "checkup.html", _ctx(request))


@router.get("/logs")
def logs_page(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", 303)
    if user["role"] != "admin":
        return RedirectResponse("/items", 303)
    return templates.TemplateResponse(request, "logs.html", _ctx(request))


@router.get("/items/{item_id}/tag")
def item_tag_page(item_id: int, request: Request):
    if not _authed(request):
        return RedirectResponse("/login", 303)
    return templates.TemplateResponse(request, "item_tag.html",
                                      _ctx(request, item_id=item_id, pub_token=PUB_TOKEN))


@router.get("/pub/item/{code}")
def pub_item_page(code: str, request: Request):
    """游客导览页（免登录，内网可访问），只展示脱敏字段。"""
    if PUB_TOKEN and not _secrets.compare_digest(
            request.query_params.get("t", ""), PUB_TOKEN):
        return RedirectResponse("/login", 303)
    return templates.TemplateResponse(request, "pub_item.html", _ctx(request, code=code))


@router.get("/settings")
def settings_page(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", 303)
    if user["role"] != "admin":
        return RedirectResponse("/items", 303)
    return templates.TemplateResponse(request, "settings.html", _ctx(request))


@router.get("/dict")
def dict_page(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", 303)
    if user["role"] != "admin":
        return RedirectResponse("/items", 303)
    return templates.TemplateResponse(request, "dict.html", _ctx(request))


@router.get("/users")
def users_page(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", 303)
    if user["role"] != "admin":
        return RedirectResponse("/items", 303)
    return templates.TemplateResponse(request, "users.html", _ctx(request))


@router.get("/auction")
def auction_page(request: Request):
    if not _authed(request):
        return RedirectResponse("/login", 303)
    return templates.TemplateResponse(request, "auction.html", _ctx(request))
