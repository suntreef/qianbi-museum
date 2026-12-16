"""识别流水线编排：拍标签 → 二维码/OCR → 抓证书页 → 规则解析 → 草稿档案。

照片规则（用户确认）：
- 证书页有照片 → 下载为「参考图」；
- 没有照片 → 用现场拍的正反面「档案图」（正反面都要拍）；
- 都没有/识别不出 → 手动添加修改，字段宁空勿错。
"""
import json
from datetime import datetime
from typing import Optional
from uuid import uuid4

from . import models
from .adapters import rules, webfetch
from .adapters.registry import company_for_url, is_non_cert_url, lookup_url_for
from .config import PHOTO_DIR
from .models import get_conn
from .services import intro as services_intro
from .services import llm as services_llm
from .services import textfix
from .services import ocr, photos, qr, years

# 确认时允许写入的字段白名单（与 item 表列一一对应）
FIELD_WHITELIST = [
    "item_code",
    "category", "dynasty", "bank", "note_type", "series", "printer", "doc_type",
    "name", "era", "denomination", "variety", "material",
    "year_text", "region", "grade_co", "cert_no", "cert_url",
    "grade_raw", "grade_scale", "serial_no",
    "source", "purchase_price", "purchase_date", "est_value", "est_date", "notes",
    "send_express", "send_fee",
    "level", "catalog_ref", "condition_st", "intro_text",
]


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


TEMP_SHOT_TYPES = {"front": "label_front", "back": "label_back"}


def _has_official_photo(conn, item_id: int, shot_type: str) -> bool:
    return bool(conn.execute(
        """SELECT 1 FROM photo
           WHERE item_id=? AND shot_type=? AND origin='archive'
             AND NULLIF(TRIM(COALESCE(source_url,'')),'') IS NOT NULL
           LIMIT 1""",
        (item_id, shot_type)).fetchone())


def _save_temp_capture(conn, item_id: int, data: bytes, position: str) -> bool:
    """保存现场标签照；有官方图时保留为 label_* 备查，无官方图时提升为正反面。"""
    meta = photos.save_image(data, item_id, TEMP_SHOT_TYPES[position], origin="archive")
    if not meta:
        return False
    conn.execute(
        """INSERT INTO photo(item_id, shot_type, origin, file_path, exif_time, phash)
           VALUES(?,?,?,?,?,?)""",
        (item_id, meta["shot_type"], meta["origin"], meta["file_path"],
         meta["exif_time"], meta["phash"]))
    return True


def _save_official_photo(conn, item_id: int, data: bytes,
                         shot_type: str, source_url: str) -> Optional[str]:
    """官网图作为正式档案图；source_url 是官方来源标记，用于逐面优先。"""
    if _has_official_photo(conn, item_id, shot_type):
        return None
    # 仍用 reference 分支过滤官网页面里的小图标，但入库后标记为 archive 正反面。
    meta = photos.save_image(data, item_id, shot_type, origin="reference")
    if not meta:
        return None
    conn.execute(
        """INSERT INTO photo(item_id, shot_type, origin, source_url,
           fetched_at, file_path, phash) VALUES(?,?,?,?,?,?,?)""",
        (item_id, shot_type, "archive", source_url, _now(),
         meta["file_path"], meta["phash"]))
    return meta["file_path"]


def _photo_state(conn, item_id: int) -> dict:
    row = conn.execute(
        """SELECT
             COALESCE(SUM(shot_type='front' AND origin='archive'
                          AND NULLIF(TRIM(COALESCE(source_url,'')),'') IS NOT NULL),0) AS official_front,
             COALESCE(SUM(shot_type='back' AND origin='archive'
                          AND NULLIF(TRIM(COALESCE(source_url,'')),'') IS NOT NULL),0) AS official_back,
             COALESCE(SUM(shot_type='front' AND origin='archive'),0) AS active_front,
             COALESCE(SUM(shot_type='back' AND origin='archive'),0) AS active_back
           FROM photo WHERE item_id=?""", (item_id,)).fetchone()
    return {k: bool(row[k]) for k in
            ("official_front", "official_back", "active_front", "active_back")}


def reconcile_photo_sides(conn, item_id: int) -> dict:
    """逐面执行「官方图优先，无官方图才展示采集照」。

    - 有官方图：同面的非官方正式图降级为 label_*，继续留档但不展示；
    - 无官方图：该面没有正式图时，把最早的一张 label_* 提升为 front/back；
    - 该面已有正式图时不重复提升，避免一张面出现多张主图。
    """
    for side in ("front", "back"):
        label_side = "label_" + side
        if _has_official_photo(conn, item_id, side):
            conn.execute(
                """UPDATE photo SET shot_type=?
                   WHERE item_id=? AND shot_type=? AND origin='archive'
                     AND NULLIF(TRIM(COALESCE(source_url,'')),'') IS NULL""",
                (label_side, item_id, side))
        else:
            formal = conn.execute(
                """SELECT 1 FROM photo
                   WHERE item_id=? AND shot_type=? AND origin='archive'
                     AND NULLIF(TRIM(COALESCE(source_url,'')),'') IS NULL
                   LIMIT 1""",
                (item_id, side)).fetchone()
            if not formal:
                conn.execute(
                    """UPDATE photo SET shot_type=?
                       WHERE id=(SELECT id FROM photo
                                 WHERE item_id=? AND shot_type=? AND origin='archive'
                                 ORDER BY id LIMIT 1)""",
                    (side, item_id, label_side))
    return _photo_state(conn, item_id)


def _load_prior_front_ocr(conn, item_id: int) -> tuple[dict, str]:
    """取本次草稿正面标签的 OCR 结果；背面二维码字段要与正面文字比对。"""
    rows = conn.execute(
        "SELECT raw_json FROM recognition WHERE item_id=? ORDER BY id",
        (item_id,)).fetchall()
    fields, text = {}, ""
    for row in rows:
        try:
            data = json.loads(row["raw_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if data.get("position") == "front":
            fields = data.get("ocr_fields") or {}
            text = data.get("ocr_text") or ""
    return fields, text


def _merge_attached_fields(conn, item_id: int, fields: dict,
                           cert_url: Optional[str], ocr_text: Optional[str],
                           field_check: Optional[dict] = None) -> None:
    """背面归并：默认只补空字段；二维码证书页确认的冲突字段强制校正。"""
    row = conn.execute("SELECT * FROM item WHERE id=?", (item_id,)).fetchone()
    if not row:
        return
    conflicts = (field_check or {}).get("conflicts", [])
    corrections = [c for c in conflicts if c.get("corrected")]
    force_keys = {c.get("field") for c in corrections}
    merged = dict(row)
    sets, vals = [], []
    for key in FIELD_WHITELIST:
        if key == "notes":
            continue
        value = fields.get(key)
        should_set = key in force_keys or merged.get(key) in (None, "")
        if value not in (None, "") and should_set:
            sets.append(f"{key}=?")
            vals.append(value)
            merged[key] = value
    if cert_url and not merged.get("cert_url"):
        sets.append("cert_url=?")
        vals.append(cert_url)
        merged["cert_url"] = cert_url
    if ocr_text and not merged.get("notes"):
        sets.append("notes=?")
        vals.append(f"标签OCR原文：{ocr_text[:200]}")
        merged["notes"] = vals[-1]
    if sets:
        conn.execute(f"UPDATE item SET {', '.join(sets)} WHERE id=?", [*vals, item_id])
        models.fts_sync(conn, item_id, merged)
    if corrections:
        detail = "；".join(
            f"{c.get('label')} {c.get('ocr')}→{c.get('authority')}"
            for c in corrections)
        conn.execute(
            "INSERT INTO event(item_id, kind, detail, operator) VALUES(?,?,?,?)",
            (item_id, "证书页校正", detail[:500], "system"))


def ingest_label(image_bytes: bytes, dual_ocr: bool = False,
                 position: str = "front", attach_to: Optional[int] = None) -> dict:
    """处理一张评级标签照片。

    position=front 新建草稿；position=back + attach_to 归并到最近正面草稿。
    现场标签照始终入库：无官方图时提升为 front/back，有官方图时保留为
    label_front/label_back 备查且不进入展示层。
    """
    position = position if position in TEMP_SHOT_TYPES else "front"
    tmp_dir = PHOTO_DIR / "_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"{uuid4().hex}.jpg"
    tmp.write_bytes(image_bytes)
    try:
        fields: dict = {}
        parsed_from, cert_url, page_html, ocr_text = "none", None, None, None
        page_text, page_fields = "", {}
        ocr_fields, compare_ocr_fields, compare_ocr_text = {}, {}, ""
        ai_fields, ai_provider = {}, ""
        ai_attempted, ai_filled, indra_used = False, [], False
        field_check = {"compared": False, "conflicts": []}
        qr_url = qr.decode_qr(tmp)
        # 过滤背面公众号关注码（如闻德背面 weixin.qq.com/r/...），不作证书查询链接
        if qr_url and "weixin.qq.com/" in qr_url.lower():
            qr_url = None

        with get_conn() as conn:
            target = None
            if attach_to:
                target = conn.execute(
                    "SELECT * FROM item WHERE id=?", (attach_to,)).fetchone()
                if not target:
                    return {"ok": False, "error": "要归并的草稿不存在，请先拍标签正面"}

            # ① 二维码 → 证书页抓取 → 规则解析
            if qr_url and is_non_cert_url(qr_url):
                qr_url = None

            if qr_url and qr_url.startswith("http"):
                url_fields = rules.parse_cert_url(qr_url)
                page = webfetch.fetch_page(qr_url)
                if page:
                    final_u = page["url_final"]
                    for k, v in rules.parse_cert_url(final_u).items():
                        url_fields.setdefault(k, v)
                    if (("login" in final_u.lower() or "signin" in final_u.lower())
                            and webfetch.is_public_url(qr_url)):
                        cert_url = qr_url
                    else:
                        cert_url = final_u
                    page_text = webfetch.extract_text(page["html"])
                    text = page_text
                    if webfetch.is_spa_shell(text, page["html"]):
                        fields.update(url_fields)
                        parsed_from = "qr_url" if url_fields else "none"
                        conn.execute(
                            "INSERT INTO cert_fetch(item_id, adapter, url, ok, message) VALUES(?,?,?,?,?)",
                            (attach_to, "rules", cert_url, 0, "前端动态渲染空壳"
                             + ("，字段取自URL" if url_fields else "")))
                    else:
                        page_html = page["html"]
                        fields = rules.parse_cert_page(text, cert_url)
                        for k, v in url_fields.items():
                            fields.setdefault(k, v)
                        parsed_from = "qr_cert"
                        conn.execute(
                            "INSERT INTO cert_fetch(item_id, adapter, url, ok, message) VALUES(?,?,?,?,?)",
                            (attach_to, "rules", cert_url, 1, f"文本{len(text)}字"))
                else:
                    if webfetch.is_public_url(qr_url):
                        cert_url = qr_url
                    fields.update(url_fields)
                    parsed_from = "qr_url" if url_fields else "none"
                    conn.execute(
                        "INSERT INTO cert_fetch(item_id, adapter, url, ok, message) VALUES(?,?,?,?,?)",
                        (attach_to, "rules", qr_url, 0, "抓取失败或非公网地址"
                         + ("，字段取自URL" if url_fields else "")))

            # ② 域名台账 → 自动识别评级公司（二维码 URL 权威优先）。
            url_for_co = cert_url or (qr_url if qr_url and qr_url.startswith("http") else None)
            if url_for_co:
                gc = company_for_url(url_for_co)
                if gc:
                    fields["grade_co"] = gc
            elif fields.get("grade_co") == "PCGS" and fields.get("cert_no"):
                cert_url = f"https://www.pcgs.com/banknotecert/{fields['cert_no']}"

            # ③ 标签 OCR 与二维码证书页文字核对。
            # 二维码在背面时，应与「本次正面标签」的 OCR 比，而不是拿背面 Logo 文字去比。
            page_fields = {k: v for k, v in fields.items()
                           if not k.startswith("_") and v not in (None, "")}
            ocr_text = ocr.read_text(tmp)
            if ocr_text:
                ocr_fields = rules.parse_label_ocr(ocr_text)
            # Indra 第二引擎（快、英文拼写好）：字段只补空，文本拼入备查。
            # 此前 dual_ocr 参数从未真正生效，Indra 装了却没用上。
            try:
                indra_text, _conf = ocr.read_text_indra(tmp)
            except Exception:
                indra_text = None
            if indra_text:
                indra_used = True
                for k, v in rules.parse_label_ocr(indra_text).items():
                    ocr_fields.setdefault(k, v)
                if not ocr_text:
                    ocr_text = indra_text
            if attach_to:
                prior_ocr_fields, prior_ocr_text = _load_prior_front_ocr(conn, attach_to)
                if prior_ocr_fields:
                    compare_ocr_fields, compare_ocr_text = prior_ocr_fields, prior_ocr_text
            if not compare_ocr_fields:
                compare_ocr_fields, compare_ocr_text = ocr_fields, ocr_text or ""
            if page_fields:
                fields, field_check = rules.reconcile_page_ocr(
                    page_fields, compare_ocr_fields)
                # 只有 URL / SPA 空壳字段时，OCR 才是主要字段来源；保持旧版语义。
                if parsed_from in ("qr_url", "none") and ocr_fields:
                    parsed_from = "ocr_label"
            elif ocr_fields:
                fields = ocr_fields
                parsed_from = "ocr_label"

            # ③b AI 视觉补空互校：证书页字段齐全时不调（权威且省时）；
            # 缺关键字段或与 OCR 有冲突时才调。只填空、冲突只记录，
            # 绝不覆盖证书页/URL/OCR 已有值（宁空勿错）。
            _key_fields = ("name", "denomination", "year_text",
                           "grade_raw", "cert_no")
            _missing = [k for k in _key_fields if not fields.get(k)]
            if (_missing or field_check.get("conflicts")) \
                    and services_llm.ai_available():
                ai_attempted = True
                try:
                    ai_fields, ai_provider = services_llm.recognize_label(
                        tmp, ocr_text or "")
                except Exception:
                    ai_fields, ai_provider = {}, ""
                if ai_fields:
                    ai_conflicts = []
                    for k, v in ai_fields.items():
                        if not fields.get(k):
                            fields[k] = v
                            ai_filled.append(k)
                        elif str(fields[k]).strip() != str(v).strip():
                            ai_conflicts.append(
                                {"field": k, "current": fields[k], "ai": v})
                    if ai_conflicts:
                        field_check.setdefault("ai_conflicts", ai_conflicts)
                    if parsed_from == "none":
                        parsed_from = "ai_vision"

            # ④ 评级编号重复拦截；归并到自身时允许同一编号。
            cert_no = fields.get("cert_no")
            if cert_no:
                if target and target["cert_no"] and target["cert_no"] != cert_no:
                    return {"ok": False,
                            "error": f"二维码编号 {cert_no} 与当前草稿 {target['cert_no']} 不一致，未归并"}
                dup = conn.execute(
                    "SELECT id, item_code, name FROM item WHERE cert_no=? AND id<>?",
                    (cert_no, attach_to or 0)).fetchone()
                if dup:
                    return {"ok": False, "dupe": True, "cert_no": cert_no,
                            "existing": dict(dup)}

            quality = sum(1 for k in ("name", "bank", "denomination", "year_text",
                                      "grade_raw", "serial_no", "catalog_ref",
                                      "cert_no") if fields.get(k))
            # 正面信息过少时不建空草稿；背面即使信息少也必须归并保存。
            if not attach_to and quality < 2 and not fields.get("cert_no"):
                return {"ok": False, "low_quality": True,
                        "grade_co": fields.get("grade_co"),
                        "hint": "这张照片识别信息少，请先拍信息完整的一面"}

            # ⑤ 正面建草稿；背面归并到指定草稿，冲突字段按证书页校正。
            if attach_to:
                item_id = attach_to
                _merge_attached_fields(conn, item_id, fields, cert_url, ocr_text,
                                       field_check)
            else:
                cur = conn.execute(
                    """INSERT INTO item(status, cert_no, cert_url, grade_co, grade_raw, grade_scale, name,
                        category, dynasty, bank, note_type, series, printer, doc_type,
                        denomination, era, variety, year_text, year_sort, serial_no, catalog_ref, notes)
                        VALUES('draft',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (fields.get("cert_no"), cert_url, fields.get("grade_co"),
                     fields.get("grade_raw"), fields.get("grade_scale"), fields.get("name"),
                     fields.get("category"), fields.get("dynasty"), fields.get("bank"),
                     fields.get("note_type"), fields.get("series"), fields.get("printer"),
                     fields.get("doc_type"), fields.get("denomination"), fields.get("era"),
                     fields.get("variety"), fields.get("year_text"), fields.get("year_sort"),
                     fields.get("serial_no"), fields.get("catalog_ref"), None))
                item_id = cur.lastrowid
                if ocr_text:
                    conn.execute("UPDATE item SET notes=? WHERE id=?",
                                 (f"标签OCR原文：{ocr_text[:200]}", item_id))
                models.fts_sync(conn, item_id, fields)

            conn.execute(
                "INSERT INTO recognition(item_id, engine, raw_json) VALUES(?,?,?)",
                (item_id, parsed_from, json.dumps(
                    {"fields": fields, "page_fields": page_fields,
                     "ocr_fields": ocr_fields, "compared_ocr_fields": compare_ocr_fields,
                     "field_check": field_check, "qr_url": qr_url,
                     "ai_fields": ai_fields, "ai_provider": ai_provider,
                     "ai_attempted": ai_attempted, "ai_filled": ai_filled,
                     "indra_used": indra_used,
                     "position": position, "page_text": page_text[:2000],
                     "ocr_text": (ocr_text or "")[:2000],
                     "compared_ocr_text": (compare_ocr_text or "")[:2000]},
                    ensure_ascii=False)))

            # ⑥ 现场标签照先入库，再下载官方图，最后按面执行官方优先规则。
            capture_saved = _save_temp_capture(conn, item_id, image_bytes, position)
            ref_saved = 0
            ref_urls = []
            if page_html and cert_url:
                # 提取器已把正反面高清图置顶；仍按「哪一面缺」分配，
                # 单面图或某张下载失败时用后续候选补位，不再被前两张装饰图截断。
                for img_url in webfetch.extract_image_urls(page_html, cert_url, limit=6):
                    if ref_saved >= 2:
                        break
                    img = webfetch.fetch_image(img_url)
                    if not img:
                        continue
                    if not _has_official_photo(conn, item_id, "front"):
                        side = "front"
                    elif not _has_official_photo(conn, item_id, "back"):
                        side = "back"
                    else:
                        break
                    saved_path = _save_official_photo(conn, item_id, img, side, img_url)
                    if saved_path:
                        ref_saved += 1
                        thumb = photos.ensure_thumb(saved_path)
                        ref_urls.append(f"/media/{thumb or saved_path}")
            photo_state = reconcile_photo_sides(conn, item_id)

        lookup_url = None
        if parsed_from != "qr_cert":
            lookup_url = lookup_url_for(fields.get("grade_co"))

        return {"ok": True, "item_id": item_id, "fields": fields,
                "parsed_from": parsed_from, "cert_url": cert_url,
                "ref_photos": ref_saved, "ref_photo_urls": ref_urls,
                "qr_url": qr_url, "lookup_url": lookup_url,
                "position": position, "attached": bool(attach_to),
                "capture_saved": capture_saved, "photo_state": photo_state,
                "ai_provider": ai_provider or None,
                "field_check": field_check}
    finally:
        tmp.unlink(missing_ok=True)


def attach_photo(item_id: int, data: bytes, shot_type: str) -> dict:
    """给藏品挂现场照片（档案图），顺带做相似度查重提示。"""
    with get_conn() as conn:
        if not conn.execute("SELECT id FROM item WHERE id=?", (item_id,)).fetchone():
            return {"ok": False, "error": "藏品不存在"}
        meta = photos.save_image(data, item_id, shot_type, origin="archive")
        if not meta:
            return {"ok": False, "error": "图片无法识别"}
        similar = photos.find_similar(meta["phash"], item_id, conn=conn)
        conn.execute(
            """INSERT INTO photo(item_id, shot_type, origin, file_path, exif_time, phash)
               VALUES(?,?,?,?,?,?)""",
            (item_id, meta["shot_type"], meta["origin"], meta["file_path"],
             meta["exif_time"], meta["phash"]))
        photo_state = reconcile_photo_sides(conn, item_id)
        return {"ok": True, "similar": similar, "photo_state": photo_state}


def create_manual(fields: dict) -> int:
    """手动建档（员工模式"手动录入"）。识别结果 / 手动输入统一在此清洗倒序文字。"""
    fields = {k: fields.get(k) for k in FIELD_WHITELIST}
    fields = textfix.clean_fields(fields)
    with get_conn() as conn:
        cur = conn.execute(
            f"INSERT INTO item(status, {', '.join(FIELD_WHITELIST)}) "
            f"VALUES('draft', {', '.join('?' * len(FIELD_WHITELIST))})",
            [fields[k] for k in FIELD_WHITELIST])
        item_id = cur.lastrowid
        conn.execute("INSERT INTO recognition(item_id, engine, raw_json) VALUES(?,?,?)",
                     (item_id, "manual", "{}"))
        models.fts_sync(conn, item_id, fields)
        return item_id


# 馆藏定位：本系统藏品永不售出（销售走独立的自动售货机体系）。
# 藏品退出馆藏走「注销」（retired），需留痕；sold/consigned 仅作历史数据显示。
VALID_STATUS = ["draft", "in_stock", "reviewing", "exhibited",
                "lent", "lost", "retired"]
_NUMERIC_FIELDS = ("purchase_price", "est_value", "send_fee")


def _dict_code(conn, dtype: str, name) -> Optional[str]:
    """从字典取品类/时代编码（编号体系用）。"""
    if not name:
        return None
    r = conn.execute("SELECT code FROM dict_entry WHERE type=? AND name=?",
                     (dtype, name)).fetchone()
    return (r["code"] or "").strip() or None if r else None


def _gen_item_code(conn, category, series, dynasty) -> str:
    """馆内编号：品类码-时代码-入藏年-流水号，如 ZB-MG-2026-0012。
    品类/时代码挂在字典上（可后台改）；编号生成后不随分类修改而变化。"""
    cat = _dict_code(conn, "category", category) or "QT"
    era = (_dict_code(conn, "series", series)
           or _dict_code(conn, "dynasty", dynasty) or "XX")
    year = datetime.now().year
    base = f"{cat}-{era}-{year}-"
    n = conn.execute("SELECT COUNT(*) FROM item WHERE item_code LIKE ?",
                     (base + "%",)).fetchone()[0] + 1
    while True:
        code = f"{base}{n:04d}"
        if not conn.execute("SELECT 1 FROM item WHERE item_code=?",
                            (code,)).fetchone():
            return code
        n += 1


def confirm_item(item_id: int, fields: dict, confirm: bool,
                 operator: Optional[str] = None, status: Optional[str] = None,
                 location_id: Optional[int] = None) -> dict:
    """确认入库 / 保存修改（编辑页用）。确认时生成一物一码；支持状态流转与库位变更。"""
    fields = {k: v for k, v in (fields or {}).items() if k in FIELD_WHITELIST}
    for k in _NUMERIC_FIELDS:
        if k in fields:
            try:
                fields[k] = float(fields[k]) if fields[k] not in ("", None) else None
            except (TypeError, ValueError):
                fields[k] = None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, item_code, status, location_id, category, series, dynasty, "
            "bank, note_type, denomination, era, name, est_value "
            "FROM item WHERE id=?", (item_id,)).fetchone()
        if not row:
            return {"ok": False, "error": "藏品不存在"}

        # 手动改号：先校验唯一，改完留痕
        if fields.get("item_code") and fields["item_code"] != row["item_code"]:
            dupc = conn.execute(
                "SELECT id FROM item WHERE item_code=? AND id<>?",
                (fields["item_code"], item_id)).fetchone()
            if dupc:
                return {"ok": False,
                        "error": f"编号 {fields['item_code']} 已被另一件藏品使用"}

        sets, vals = [], []
        for k, v in fields.items():
            sets.append(f"{k}=?")
            vals.append(v)
        # 纪年 → 排序年（员工不用懂民国/年号纪年）
        yt = fields.get("year_text")
        if yt is not None and not fields.get("year_sort"):
            g = years.to_gregorian(str(yt))
            if g:
                sets.append("year_sort=?")
                vals.append(g)
        # 名称没填则自动拼一个
        if not fields.get("name"):
            parts = [fields.get("bank") or row["bank"],
                     fields.get("note_type") or row["note_type"],
                     fields.get("denomination") or row["denomination"],
                     fields.get("era") or row["era"]]
            name = " ".join(str(p) for p in parts if p)
            if name:
                sets.append("name=?")
                vals.append(name)

        # 状态流转
        new_status = None
        if confirm:
            new_status = status if status in VALID_STATUS else "in_stock"
        elif status in VALID_STATUS and status != row["status"]:
            new_status = status
        if new_status:
            sets.append("status=?")
            vals.append(new_status)

        # 库位变更
        if location_id is not None:
            loc_id = None if location_id in (0, "") else location_id
            if loc_id is not None and not conn.execute(
                    "SELECT id FROM location WHERE id=?", (loc_id,)).fetchone():
                loc_id = None
            if loc_id != row["location_id"]:
                sets.append("location_id=?")
                vals.append(loc_id)
                conn.execute(
                    "INSERT INTO event(item_id, kind, detail, operator) VALUES(?,?,?,?)",
                    (item_id, "位置变更",
                     f"{row['location_id'] or '无'} → {loc_id or '无'}", operator))

        # 估值变更留痕（估值历史）
        if "est_value" in fields and fields["est_value"] is not None:
            new_v, old_v = fields["est_value"], row["est_value"]
            if old_v is None or abs(new_v - old_v) > 1e-9:
                conn.execute(
                    "INSERT INTO value_history(item_id, old_value, new_value, "
                    "source, operator) VALUES(?,?,?,?,?)",
                    (item_id, old_v, new_v, "手动", operator))

        # 状态改为在库时补发一物一码（馆内编号体系：品类码-时代码-入藏年-流水）
        item_code = fields.get("item_code") or row["item_code"]
        if (confirm or new_status == "in_stock") and not item_code:
            item_code = _gen_item_code(
                conn,
                fields.get("category") or row["category"],
                fields.get("series") or row["series"],
                fields.get("dynasty") or row["dynasty"])
            sets.append("item_code=?")
            vals.append(item_code)
        # 手动改号留痕
        if fields.get("item_code") and fields["item_code"] != row["item_code"]:
            conn.execute(
                "INSERT INTO event(item_id, kind, detail, operator) VALUES(?,?,?,?)",
                (item_id, "编号变更",
                 f"{row['item_code'] or '（无）'} → {fields['item_code']}", operator))

        if sets:
            sets.append("updated_at=datetime('now','localtime')")
            conn.execute(f"UPDATE item SET {', '.join(sets)} WHERE id=?",
                         [*vals, item_id])
            row2 = conn.execute(
                "SELECT name, notes, region, variety, era, denomination, cert_no, "
                "item_code, intro_text, catalog_ref "
                "FROM item WHERE id=?", (item_id,)).fetchone()
            models.fts_sync(conn, item_id, dict(row2))

        # 入库即自动生成 ≤100 字游客简介：LLM 优先，未配 Key 模板兜底。
        # 已有简介（人工填写 / 导入自带）不覆盖；生成失败不阻断入库。
        if confirm or new_status == "in_stock":
            it_row = conn.execute(
                "SELECT intro_text FROM item WHERE id=?", (item_id,)).fetchone()
            if it_row and not (it_row["intro_text"] or "").strip():
                try:
                    full = dict(conn.execute(
                        "SELECT * FROM item WHERE id=?", (item_id,)).fetchone())
                    text, source = services_intro.generate(full)
                    conn.execute("UPDATE item SET intro_text=? WHERE id=?",
                                 (text, item_id))
                    conn.execute(
                        "INSERT INTO event(item_id, kind, detail, operator) "
                        "VALUES(?,?,?,?)",
                        (item_id, "介绍生成", f"{source}自动，{len(text)}字",
                         operator or "system"))
                    full["intro_text"] = text
                    models.fts_sync(conn, item_id, full)
                except Exception:
                    pass   # 简介是增强项，任何异常都不影响入库主流程

        if new_status and new_status != row["status"]:
            detail = f"{row['status']} → {new_status}"
            if confirm and item_code:
                detail += f"，编号 {item_code}"
            conn.execute(
                "INSERT INTO event(item_id, kind, detail, operator) VALUES(?,?,?,?)",
                (item_id, "入库" if confirm else "状态变更", detail, operator))
        return {"ok": True, "item_code": item_code if confirm else None}
