"""v0.10.0 扩展接口：工作台聚合 / 精选展厅 / 全库导出 / 备份状态 / 站内通知。

独立模块，尽量不改动既有 api.py，保证冒烟测试零回归。
"""
import os
import secrets as _secrets
import sqlite3 as _sqlite3
import tempfile as _tempfile
import zipfile
from datetime import datetime as _dt
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

from . import config as _config
from .auth import require_role
from .config import DATA_DIR, DB_PATH, PHOTO_DIR, PUB_TOKEN
from .models import get_conn, get_setting, set_setting
from .services import freeai
from .services import quality as services_quality
from .services import llm as services_llm
from .services import photos
from .services import reprocess as services_reprocess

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
    if PUB_TOKEN and not _secrets.compare_digest(
            request.query_params.get("t", ""), PUB_TOKEN):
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
        # 只展示已确认入库的藏品，草稿不进公开展厅
        where, vals = ["i.status IN ('in_stock','exhibited')"], []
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
        if tp:
            d["thumb"] = "/media/" + tp + (("?t=" + quote(PUB_TOKEN, safe="")) if PUB_TOKEN else "")
        else:
            d["thumb"] = None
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


# ---------- 历史档案重新整理（仅管理员） ----------

class _ReprocessPayload(BaseModel):
    fix_text: bool = True
    infer: bool = True
    intro: bool = False


@router.get("/admin/reprocess/preview")
def reprocess_preview(fix_text: bool = True, infer: bool = True,
                      intro: bool = False, _: dict = Depends(require_admin)):
    """只读预检：先告诉管理员有多少件待整理，绝不写库。"""
    with get_conn() as conn:
        s = services_reprocess.scan(conn, fix_text=fix_text,
                                    infer=infer, intro=intro)
    return {"ok": True, **s}


@router.post("/admin/reprocess")
def reprocess_run(p: _ReprocessPayload, user: dict = Depends(require_admin)):
    """执行整理：倒序文本转正 / 系列回填品类朝代 / 补缺失解说词。"""
    with get_conn() as conn:
        s = services_reprocess.run(conn, fix_text=p.fix_text, infer=p.infer,
                                   intro=p.intro,
                                   operator=user.get("username", "admin"))
    return {"ok": True, **s}


# ---------- 网页内 AI 接入配置（仅管理员） ----------

class _AIConfigPayload(BaseModel):
    api_key: str = ""       # 空 = 保持不变；"__CLEAR__" = 清空 Key
    base_url: str = ""
    model: str = ""
    use_env: bool = False   # 恢复为 docker-compose 环境变量配置
    free_ai: bool | None = None   # 内置免费 AI 开关；None = 不改


@router.get("/admin/ai-config")
def get_ai_config(_: dict = Depends(require_admin)):
    return {"ok": True, **services_llm.status()}


@router.post("/admin/ai-config")
def save_ai_config(p: _AIConfigPayload, _: dict = Depends(require_admin)):
    """保存到 setting 表并立即生效；重启后由 main.lifespan 恢复。"""
    if p.free_ai is not None:
        set_setting("free_ai_enabled", "1" if p.free_ai else "0")
        freeai.set_runtime_enabled(p.free_ai)
    if p.use_env:
        set_setting("llm_override", "0")
        services_llm.clear_override()
        return {"ok": True, "status": services_llm.status(),
                "msg": "已恢复为环境变量配置"}

    was_override = get_setting("llm_override", "") == "1"
    prev_key = (get_setting("llm_api_key", "") if was_override
                else _config.LLM_API_KEY)
    prev_base = (get_setting("llm_base_url", "") if was_override
                 else _config.LLM_BASE_URL)
    prev_model = (get_setting("llm_model", "") if was_override
                  else _config.LLM_MODEL)

    if p.api_key == "__CLEAR__":
        key = ""
    elif p.api_key.strip():
        key = p.api_key.strip()
    else:
        key = prev_key          # 输入框留空 = 沿用现有 Key（页面只显示掩码）
    base = p.base_url.strip() or prev_base
    model = p.model.strip() or prev_model

    set_setting("llm_api_key", key)
    set_setting("llm_base_url", base)
    set_setting("llm_model", model)
    set_setting("llm_override", "1")
    services_llm.configure(api_key=key, base_url=base, model=model)
    return {"ok": True, "status": services_llm.status(),
            "msg": "已保存并立即生效"}


@router.get("/admin/recognition-quality")
def recognition_quality_ep(days: int = 90, _: dict = Depends(require_admin)):
    """识别质量面板数据：完整率/冲突/AI补空/人工修正率（近 N 天）。"""
    days = max(7, min(int(days), 365))
    with get_conn() as conn:
        return {"ok": True, **services_quality.recognition_quality(conn, days)}


@router.post("/admin/ai-config/test")
def test_ai_config(_: dict = Depends(require_admin)):
    """用当前生效配置发一次最小请求，验证 Key / 地址 / 模型是否可用。"""
    return services_llm.test()


# ---------- v0.23 字典引用计数 / 内置域名 / 批量操作 / 到期提醒 ----------
_DICT_COLS = {"category": "category", "dynasty": "dynasty", "bank": "bank",
              "note_type": "note_type", "printer": "printer",
              "doc_type": "doc_type", "grade_co": "grade_co",
              "series": "series", "material": "material"}


@router.get("/dict-usage")
def dict_usage(_: dict = Depends(require_any)):
    from .adapters.registry import BUILTIN_DOMAINS
    usage = {}
    with get_conn() as conn:
        for dtype, col in _DICT_COLS.items():
            for r in conn.execute(
                    f"SELECT {col} AS v, COUNT(*) AS n FROM item "
                    f"WHERE {col} IS NOT NULL AND {col}<>'' GROUP BY {col}"):
                usage[f"{dtype}:{r['v']}"] = r["n"]
    builtin = [{"domain": d, "company": c}
               for d, c in sorted(BUILTIN_DOMAINS.items())]
    return {"usage": usage, "builtin_domains": builtin}


class BatchUpdatePayload(BaseModel):
    ids: list
    est_value: float | None = None
    location_id: int | None = None
    status: str | None = None
    tag: str | None = None
    due_date: str | None = None


@router.post("/items/batch-update")
def items_batch_update(p: BatchUpdatePayload,
                       user: dict = Depends(require_role("admin", "staff"))):
    ids = [int(i) for i in p.ids][:500]
    if not ids:
        raise HTTPException(400, "未选择藏品")
    sets, vals = [], []
    if p.est_value is not None:
        sets.append("est_value=?"); vals.append(p.est_value)
    if p.location_id is not None:
        sets.append("location_id=?"); vals.append(p.location_id or None)
    if p.status:
        sets.append("status=?"); vals.append(p.status)
    if p.due_date is not None:
        sets.append("due_date=?"); vals.append(p.due_date or None)
    if not sets and not p.tag:
        raise HTTPException(400, "没有要批量修改的字段")
    ph = ",".join("?" * len(ids))
    with get_conn() as conn:
        if p.est_value is not None:
            for r in conn.execute(
                    f"SELECT id, est_value FROM item WHERE id IN ({ph})", ids):
                if r["est_value"] != p.est_value:
                    conn.execute(
                        "INSERT INTO value_history(item_id, old_value, new_value,"
                        " source, operator) VALUES(?,?,?,?,?)",
                        (r["id"], r["est_value"], p.est_value, "批量改价",
                         user.get("username", "")))
        n = 0
        if sets:
            cur = conn.execute(
                f"UPDATE item SET {', '.join(sets)}, "
                f"updated_at=datetime('now','localtime') WHERE id IN ({ph})",
                vals + ids)
            n = cur.rowcount
        if p.tag:
            tag = p.tag.strip()
            for r in conn.execute(
                    f"SELECT id, tags FROM item WHERE id IN ({ph})", ids):
                cur_tags = [t for t in (r["tags"] or "").split(",") if t]
                if tag and tag not in cur_tags:
                    cur_tags.append(tag)
                    conn.execute("UPDATE item SET tags=? WHERE id=?",
                                 (",".join(cur_tags), r["id"]))
                    n += 1
    return {"ok": True, "updated": n}


@router.get("/due-reminders")
def due_reminders(_: dict = Depends(require_any)):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, item_code, name, status, due_date FROM item "
            "WHERE status IN ('lent','consigned') AND due_date IS NOT NULL "
            "AND due_date<>'' AND due_date <= date('now','localtime','+7 day') "
            "ORDER BY due_date").fetchall()
    return {"items": [dict(r) for r in rows]}


# ---------- v0.26 汇率参考 / 健康检查 / 拍卖批量忽略 / 备份校验 ----------
@router.get("/fx-usd")
def fx_usd(_: dict = Depends(require_any)):
    """美元兑人民币参考汇率（每日缓存，失败用上次/兜底值并标注）。"""
    import json as _json
    import urllib.request as _u
    from datetime import date as _date
    today = _date.today().isoformat()
    cached = get_setting("fx_usd_cache", "")
    if cached:
        try:
            d = _json.loads(cached)
            if d.get("date") == today:
                return d
        except Exception:
            pass
    rate, source = None, "兜底参考"
    try:
        req = _u.Request("https://api.frankfurter.app/latest?from=USD&to=CNY",
                         headers={"User-Agent": "qianbi-museum"})
        with _u.urlopen(req, timeout=8) as r:
            rate = float(_json.loads(r.read())["rates"]["CNY"])
        source = "frankfurter.app"
    except Exception:
        if cached:
            try:
                rate = float(_json.loads(cached)["rate"])
                source = "上次缓存"
            except Exception:
                pass
    if not rate:
        rate = 7.2
    out = {"rate": rate, "date": today, "source": source}
    set_setting("fx_usd_cache", _json.dumps(out))
    return out


@router.get("/health-checks")
def health_checks(_: dict = Depends(require_any)):
    """估值过期（>365天）+ 疑似重复（同名同公司）+ 拍卖自动同步状态。"""
    with get_conn() as conn:
        stale = [dict(r) for r in conn.execute(
            "SELECT id, item_code, name, est_value, est_date FROM item "
            "WHERE est_value IS NOT NULL AND status NOT IN ('sold','lost','retired') "
            "AND (est_date IS NULL OR est_date='' OR "
            "est_date <= date('now','localtime','-365 day')) ORDER BY est_date LIMIT 50")]
        dupes = [dict(r) for r in conn.execute(
            "SELECT name, grade_co, COUNT(*) AS n, GROUP_CONCAT(id) AS ids "
            "FROM item WHERE name<>'' AND status<>'retired' "
            "GROUP BY name, grade_co HAVING n>1 LIMIT 50")]
        pending_auction = conn.execute(
            "SELECT COUNT(*) FROM auction_record WHERE status='pending'"
        ).fetchone()[0] if conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='auction_record'").fetchone() else 0
    return {"stale_valuation": stale, "suspected_dupes": dupes,
            "auction_pending": pending_auction,
            "auction_auto_sync_at": get_setting("auction_auto_sync_at", ""),
            "auction_auto_sync_added": get_setting("auction_auto_sync_added", "")}


class AuctionBatchIgnore(BaseModel):
    ids: list


@router.post("/auction/records/batch-ignore")
def auction_batch_ignore(p: AuctionBatchIgnore,
                         _: dict = Depends(require_role("admin", "staff"))):
    ids = [int(i) for i in p.ids][:1000]
    if not ids:
        raise HTTPException(400, "未选择记录")
    ph = ",".join("?" * len(ids))
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE auction_record SET status='ignored' "
            f"WHERE id IN ({ph}) AND status='pending'", ids)
    return {"ok": True, "ignored": cur.rowcount}


@router.post("/backup/verify")
def backup_verify(_: dict = Depends(require_role("admin"))):
    """校验最新备份文件完整性（只读 integrity_check，不覆盖现库）。"""
    import sqlite3 as _sq
    from .config import DATA_DIR as _DD
    files = sorted((_DD / "backups").glob("museum_*.db"))
    if not files:
        return {"ok": False, "detail": "没有备份文件"}
    latest = files[-1]
    try:
        conn = _sq.connect(f"file:{latest}?mode=ro", uri=True)
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
        items = conn.execute("SELECT COUNT(*) FROM item").fetchone()[0]
        conn.close()
    except Exception as e:
        return {"ok": False, "detail": f"校验失败：{e}", "file": latest.name}
    return {"ok": result == "ok", "file": latest.name,
            "size": latest.stat().st_size, "items": items,
            "detail": "完整性校验通过" if result == "ok" else result}
