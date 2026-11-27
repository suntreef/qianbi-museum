"""v0.10.0 扩展接口：工作台聚合 / 精选展厅 / 全库导出 / 备份状态 / 站内通知。

独立模块，尽量不改动既有 api.py，保证冒烟测试零回归。
"""
import os
import sqlite3 as _sqlite3
import tempfile as _tempfile
import zipfile
from datetime import datetime as _dt
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from .auth import require_role
from .config import DATA_DIR, DB_PATH, PHOTO_DIR, PUB_TOKEN
from .models import get_conn, get_setting
from .services import photos

router = APIRouter(prefix="/api")

require_any = require_role()
require_admin = require_role("admin")

# 公开页字段白名单：绝不含价格 / 库位 / 来源凭证
PUB_FIELDS = ("item_code", "name", "category", "series", "dynasty", "bank",
              "note_type", "printer", "doc_type", "era", "denomination",
              "variety", "material", "year_text", "region",
              "grade_co", "grade_raw", "cert_no", "level", "catalog_ref",
              "intro_text")


def _pub_guard(request: Request) -> None:
    """设了导览口令时，公开接口也要求 ?t=口令（与导览页保持一致）。"""
    if PUB_TOKEN and request.query_params.get("t") != PUB_TOKEN:
        raise HTTPException(404, "未找到")


# ---------- 工作台聚合（一次请求拿全部概览，避免首屏 N 个并发） ----------

@router.get("/dashboard")
def dashboard(_: dict = Depends(require_any)):
    with get_conn() as conn:
        one = lambda sql, *a: conn.execute(sql, a).fetchone()[0]
        month = one("SELECT COUNT(*) FROM item WHERE "
                    "substr(created_at,1,7)=strftime('%Y-%m','now','localtime')")
        week = one("SELECT COUNT(*) FROM item WHERE "
                   "created_at >= datetime('now','localtime','-7 days')")
        total = one("SELECT COUNT(*) FROM item")
        draft = one("SELECT COUNT(*) FROM item WHERE status='draft'")
        no_photo = one(
            """SELECT COUNT(*) FROM item i
               WHERE i.status IN ('draft','in_stock')
                 AND NOT EXISTS(SELECT 1 FROM photo p WHERE p.item_id=i.id
                                AND p.origin='archive' AND p.shot_type='front')""")
        no_loc = one("SELECT COUNT(*) FROM item WHERE location_id IS NULL "
                     "AND status IN ('draft','in_stock')")
        photos_cnt = one("SELECT COUNT(*) FROM photo")
        pub_views = one("SELECT COALESCE(SUM(pub_views),0) FROM item")

        # 各库位分布（按顶层展柜聚合含子层的藏品）
        loc_rows = conn.execute(
            """SELECT l.id, l.name, l.code, COUNT(i.id) AS n
               FROM location l LEFT JOIN item i ON i.location_id = l.id
               WHERE l.parent_id IS NULL
               GROUP BY l.id ORDER BY n DESC, l.id LIMIT 10""").fetchall()
        by_loc = [{"id": r["id"], "name": r["name"], "code": r["code"],
                   "count": r["n"]} for r in loc_rows]

        # 状态分布
        by_status = {r[0] or "未填": r[1] for r in conn.execute(
            "SELECT status, COUNT(*) FROM item GROUP BY status")}

        # 最近入库 6 件（带缩略图）
        recent_rows = conn.execute(
            """SELECT i.id, i.item_code, i.name, i.status, i.grade_co, i.grade_raw,
                      i.created_at,
                      (SELECT p.file_path FROM photo p WHERE p.item_id=i.id
                        AND p.origin='archive'
                        ORDER BY CASE p.shot_type WHEN 'front' THEN 0
                                 WHEN 'back' THEN 1 ELSE 2 END, p.id LIMIT 1) AS tp
               FROM item i ORDER BY i.id DESC LIMIT 6""").fetchall()
        recent = []
        for r in recent_rows:
            d = dict(r)
            tp = photos.ensure_thumb(d.pop("tp")) if d.get("tp") else None
            d["thumb"] = f"/media/{tp}" if tp else None
            recent.append(d)

        # 批量任务（进行中 / 最近完成）
        jobs = conn.execute(
            "SELECT id, total, done, ok, dup, fail, status, created_at "
            "FROM batch_job ORDER BY id DESC LIMIT 5").fetchall()

        # 近 14 天每日入库趋势
        trend = conn.execute(
            """SELECT substr(created_at,1,10) AS d, COUNT(*) AS n
               FROM item WHERE created_at >= datetime('now','localtime','-14 days')
               GROUP BY d ORDER BY d""").fetchall()

    return {"ok": True, "total": total, "month": month, "week": week,
            "draft": draft, "no_photo": no_photo, "no_loc": no_loc,
            "photos": photos_cnt, "pub_views": pub_views,
            "by_loc": by_loc, "by_status": by_status,
            "recent": recent, "jobs": [dict(j) for j in jobs],
            "trend": [dict(t) for t in trend],
            "backup": _backup_status()}


def _backup_status() -> dict:
    return {"last_at": get_setting("backup_last_at", ""),
            "last_ok": get_setting("backup_last_ok", ""),
            "last_size": get_setting("backup_last_size", ""),
            "count": get_setting("backup_last_count", "")}


@router.get("/backup/status")
def backup_status(_: dict = Depends(require_any)):
    return {"ok": True, **_backup_status()}


# ---------- 站内通知（草稿 / 待补拍 / 批量完成 / 备份告警） ----------

@router.get("/notices")
def notices(_: dict = Depends(require_any)):
    with get_conn() as conn:
        draft = conn.execute(
            "SELECT COUNT(*) FROM item WHERE status='draft'").fetchone()[0]
        running = conn.execute(
            "SELECT COUNT(*) FROM batch_job WHERE status='running'").fetchone()[0]
        last_job = conn.execute(
            "SELECT id, total, done, ok, dup, fail, status, created_at "
            "FROM batch_job WHERE status='done' ORDER BY id DESC LIMIT 1").fetchone()
    bk = _backup_status()
    return {"ok": True, "draft": draft, "running_jobs": running,
            "last_done_job": dict(last_job) if last_job else None,
            "backup_failed": bk["last_ok"] == "0"}


# ---------- 馆藏精选（公开展厅首页，免登录） ----------

@router.get("/pub/featured")
def pub_featured(request: Request, limit: int = 24, q: str = ""):
    _pub_guard(request)
    limit = max(1, min(limit, 60))
    with get_conn() as conn:
        where, vals = ["1=1"], []
        if q.strip():
            where.append("(name LIKE ? OR bank LIKE ? OR era LIKE ? OR item_code LIKE ?)")
            vals.extend([f"%{q.strip()}%"] * 4)
        rows = conn.execute(
            f"""SELECT i.*,
                   (SELECT p.file_path FROM photo p WHERE p.item_id=i.id
                     AND p.origin='archive'
                     ORDER BY CASE p.shot_type WHEN 'front' THEN 0
                              WHEN 'back' THEN 1 ELSE 2 END, p.id LIMIT 1) AS tp
                FROM item i WHERE {' AND '.join(where)}
                ORDER BY CASE i.level WHEN '镇馆之宝' THEN 0 WHEN '一级' THEN 1
                         WHEN '二级' THEN 2 WHEN '三级' THEN 3 ELSE 4 END,
                         i.pub_views DESC, i.id DESC LIMIT ?""",
            [*vals, limit]).fetchall()
    out = []
    for r in rows:
        d = {k: r[k] for k in PUB_FIELDS if r[k]}
        tp = photos.ensure_thumb(r["tp"]) if r["tp"] else None
        d["thumb"] = f"/media/{tp}" if tp else None
        d["item_code"] = r["item_code"]
        out.append(d)
    return {"ok": True, "items": out, "total": len(out)}


# ---------- 一键导出全库 ZIP（数据库一致性快照 + 全部照片） ----------

@router.get("/export/all")
def export_all(_: dict = Depends(require_admin)):
    """管理员一键打包：SQLite 一致性快照 + photos/ 全部文件 + 说明。
    照片已是 JPEG/WebP，ZIP_STORED 避免二次压缩浪费 CPU。"""
    fd, tmp = _tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    db_tmp = tmp + ".db"
    try:
        src = _sqlite3.connect(str(DB_PATH))
        dest = _sqlite3.connect(db_tmp)
        try:
            src.backup(dest)     # 在线一致性快照，不锁库
        finally:
            dest.close()
            src.close()

        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_STORED,
                            allowZip64=True) as z:
            z.write(db_tmp, "museum.db")
            readme = (
                "钱币博物馆 · 全库导出\n"
                f"导出时间：{_dt.now():%Y-%m-%d %H:%M:%S}\n\n"
                "museum.db  = SQLite 数据库一致性快照\n"
                "photos/    = 全部藏品照片与凭证附件\n\n"
                "恢复方式：把 museum.db 放到 data/ 目录，photos/ 整个覆盖 data/photos/，\n"
                "然后重启容器即可。\n")
            z.writestr("README.txt", readme.encode("utf-8"))
            if PHOTO_DIR.exists():
                for f in sorted(PHOTO_DIR.rglob("*")):
                    if f.is_file():
                        rel = f.relative_to(PHOTO_DIR).as_posix()
                        z.write(f, "photos/" + rel)
    except Exception as e:
        os.unlink(tmp)
        raise HTTPException(500, f"打包失败：{e}")
    finally:
        if os.path.exists(db_tmp):
            os.unlink(db_tmp)

    fname = quote(f"钱币博物馆_全库备份_{_dt.now():%Y%m%d_%H%M}.zip")
    return FileResponse(
        tmp, media_type="application/zip",
        headers={"Content-Disposition":
                f"attachment; filename=museum_all.zip; filename*=UTF-8''{fname}"},
        background=BackgroundTask(os.unlink, tmp))
