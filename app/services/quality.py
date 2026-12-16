"""识别质量统计：基于 recognition / cert_fetch 落库记录聚合。

口径说明（面板上同步标注，避免误读）：
- 完整率：识别结果中关键字段非空的比例；
- 冲突：证书页与标签 OCR 不一致、或 AI 与已有值不一致的字段数；
- 人工修正率：已确认藏品的最终字段与当初识别字段不同的比例，
  是「识别错了被人工改掉」的近似指标（也含人工主动补充的同字段改写）。
历史记录没有 ai_attempted 标记时，AI 尝试数只统计新版记录。
"""
import json
from collections import Counter, defaultdict

KEY_FIELDS = ("name", "bank", "denomination", "year_text",
              "grade_raw", "cert_no", "serial_no", "catalog_ref")
FIELD_LABELS = {"name": "名称", "bank": "发行机构", "denomination": "面值",
                "year_text": "纪年", "grade_raw": "评级分数",
                "cert_no": "证书编号", "serial_no": "冠号",
                "catalog_ref": "目录编号", "grade_co": "评级公司",
                "variety": "版别", "era": "年号", "category": "品类"}


def _pct(n, d):
    return round(n * 100 / d, 1) if d else None


def recognition_quality(conn, days: int = 90) -> dict:
    rows = conn.execute(
        """SELECT r.id, r.item_id, r.engine, r.raw_json, r.created_at,
                  i.status, i.grade_co AS item_grade_co, i.name AS item_name,
                  i.bank, i.denomination, i.year_text, i.grade_raw,
                  i.cert_no, i.serial_no, i.catalog_ref
           FROM recognition r LEFT JOIN item i ON i.id = r.item_id
           WHERE r.engine != 'manual'
             AND r.created_at >= datetime('now','localtime',?)
           ORDER BY r.id DESC""", (f"-{int(days)} days",)).fetchall()

    total = len(rows)
    by_engine = Counter()
    by_company = {}
    field_filled = Counter()
    conflict_fields = Counter()
    ai_conflict_fields = Counter()
    corrected_fields = Counter()
    corrected_base = Counter()
    ai = {"attempted": 0, "succeeded": 0, "filled_fields": 0,
          "providers": Counter()}
    problems = []
    trend = defaultdict(lambda: {"n": 0, "filled": 0, "slots": 0})

    for row in rows:
        try:
            data = json.loads(row["raw_json"] or "{}")
        except (TypeError, ValueError):
            data = {}
        fields = data.get("fields") or {}
        engine = row["engine"] or "unknown"
        by_engine[engine] += 1
        company = fields.get("grade_co") or row["item_grade_co"] or "未知"
        comp = by_company.setdefault(company, {
            "n": 0, "filled": 0, "slots": 0, "conflicts": 0,
            "ai_filled": 0, "corrected": 0, "corrected_base": 0})
        comp["n"] += 1

        filled = 0
        for k in KEY_FIELDS:
            comp["slots"] += 1
            if fields.get(k) not in (None, ""):
                field_filled[k] += 1
                comp["filled"] += 1
                filled += 1
        day = (row["created_at"] or "")[:10]
        if day:
            trend[day]["n"] += 1
            trend[day]["filled"] += filled
            trend[day]["slots"] += len(KEY_FIELDS)

        fc = data.get("field_check") or {}
        conflicts = fc.get("conflicts") or []
        for c in conflicts:
            conflict_fields[c.get("field") or "?"] += 1
        comp["conflicts"] += len(conflicts)
        ai_conflicts = fc.get("ai_conflicts") or []
        for c in ai_conflicts:
            ai_conflict_fields[c.get("field") or "?"] += 1

        if data.get("ai_attempted"):
            ai["attempted"] += 1
        provider = data.get("ai_provider") or ""
        ai_filled = data.get("ai_filled")
        if ai_filled is None:
            # 旧记录：AI 字段与最终字段一致且 OCR/证书页没有，近似为补空
            base = {**(data.get("ocr_fields") or {}),
                    **(data.get("page_fields") or {})}
            ai_filled = [k for k, v in (data.get("ai_fields") or {}).items()
                         if not base.get(k) and fields.get(k) == v]
        if provider:
            ai["succeeded"] += 1
            ai["providers"][provider] += 1
        ai["filled_fields"] += len(ai_filled)
        comp["ai_filled"] += len(ai_filled)

        # 人工修正：已确认（非草稿）藏品最终值 vs 识别值
        if row["status"] and row["status"] != "draft":
            for k in KEY_FIELDS:
                if fields.get(k) not in (None, ""):
                    corrected_base[k] += 1
                    comp["corrected_base"] += 1
                    final = row[k] if k in row.keys() else None
                    if str(final or "").strip() != str(fields[k]).strip():
                        corrected_fields[k] += 1
                        comp["corrected"] += 1

        missing = [k for k in KEY_FIELDS if not fields.get(k)]
        if (conflicts or ai_conflicts or len(missing) >= 4) \
                and len(problems) < 20:
            problems.append({
                "item_id": row["item_id"], "company": company,
                "engine": engine, "created_at": row["created_at"],
                "name": fields.get("name") or row["item_name"] or "",
                "missing": [FIELD_LABELS.get(k, k) for k in missing],
                "conflicts": [FIELD_LABELS.get(c.get("field"), c.get("field"))
                              for c in conflicts],
                "ai_conflicts": [FIELD_LABELS.get(c.get("field"),
                                                 c.get("field"))
                                 for c in ai_conflicts],
            })

    fetch_rows = conn.execute(
        """SELECT adapter, COUNT(*) n, SUM(ok) ok FROM cert_fetch
           WHERE created_at >= datetime('now','localtime',?)
           GROUP BY adapter""", (f"-{int(days)} days",)).fetchall()
    cert_fetch = [{"adapter": r["adapter"] or "rules", "n": r["n"],
                   "ok": r["ok"] or 0, "rate": _pct(r["ok"] or 0, r["n"])}
                  for r in fetch_rows]

    return {
        "days": days, "total": total,
        "by_engine": [{"engine": k, "n": v, "rate": _pct(v, total)}
                      for k, v in by_engine.most_common()],
        "field_completeness": [
            {"field": k, "label": FIELD_LABELS[k],
             "filled": field_filled[k], "rate": _pct(field_filled[k], total)}
            for k in KEY_FIELDS],
        "by_company": sorted(
            ({"company": name, "n": c["n"],
              "completeness": _pct(c["filled"], c["slots"]),
              "conflicts": c["conflicts"], "ai_filled": c["ai_filled"],
              "correction_rate": _pct(c["corrected"], c["corrected_base"])}
             for name, c in by_company.items()),
            key=lambda x: -x["n"]),
        "conflict_fields": [
            {"field": k, "label": FIELD_LABELS.get(k, k), "n": v}
            for k, v in conflict_fields.most_common()],
        "ai_conflict_fields": [
            {"field": k, "label": FIELD_LABELS.get(k, k), "n": v}
            for k, v in ai_conflict_fields.most_common()],
        "correction_fields": [
            {"field": k, "label": FIELD_LABELS[k],
             "corrected": corrected_fields[k], "base": corrected_base[k],
             "rate": _pct(corrected_fields[k], corrected_base[k])}
            for k in KEY_FIELDS if corrected_base[k]],
        "ai": {"attempted": ai["attempted"], "succeeded": ai["succeeded"],
               "success_rate": _pct(ai["succeeded"], ai["attempted"]),
               "filled_fields": ai["filled_fields"],
               "providers": [{"name": k, "n": v}
                             for k, v in ai["providers"].most_common()]},
        "cert_fetch": cert_fetch,
        "trend": [{"day": d, "n": t["n"],
                   "completeness": _pct(t["filled"], t["slots"])}
                  for d, t in sorted(trend.items())][-14:],
        "problems": problems,
    }
