"""历史档案批量重新整理：把 v0.14.0 起的清洗 / 推断规则回溯到存量数据。

与 AGENTS.md「宁空勿错」一致的三条约束：
- 只纠正「确定是识别错误」的倒序文本，只给空字段补品类 / 朝代，
  绝不覆盖人工填写或已有非空值；
- 幂等：整理过的数据再跑一次不会产生新变更；
- 每件变更写 event 留痕，并同步 FTS5 全文索引。

批量补解说词强制使用内置知识库（不调大模型），避免 5000+ 件存量数据
在管理员点一次按钮时产生大量 API 调用与费用；单件想要 AI 文案可在
档案页点「重新生成介绍」。
"""
from datetime import datetime

from .. import models
from ..adapters import rules
from . import intro as services_intro
from . import textfix


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _blank(d: dict, key: str) -> bool:
    return not str(d.get(key) or "").strip()


def _plan(d: dict, *, fix_text: bool, infer: bool, intro: bool) -> dict:
    """算出这件藏品需要改哪些字段。intro_text 用 None 占位，执行阶段才生成正文。"""
    out = {}
    if fix_text:
        subset = {k: d.get(k) for k in textfix.TEXT_FIELDS}
        cleaned = textfix.clean_fields(subset)
        for k in textfix.TEXT_FIELDS:
            old, new = d.get(k), cleaned.get(k)
            if isinstance(new, str) and new and new != old:
                out[k] = new
    if infer:
        # 用清洗后的字段参与推断，避免倒序文本干扰
        tmp = dict(d)
        tmp.update(out)
        rules.infer_from_series(tmp)
        for k in ("category", "dynasty"):
            if _blank(d, k) and not _blank(tmp, k):
                out[k] = tmp[k]
    if intro and _blank(d, "intro_text"):
        out["intro_text"] = None
    return out


def _count(stats: dict, plan: dict) -> None:
    if any(k in textfix.TEXT_FIELDS for k in plan):
        stats["reversed"] += 1
    if "category" in plan:
        stats["category"] += 1
    if "dynasty" in plan:
        stats["dynasty"] += 1
    if "intro_text" in plan:
        stats["intro"] += 1


def _blank_stats() -> dict:
    return {"total": 0, "changed_items": 0, "reversed": 0,
            "category": 0, "dynasty": 0, "intro": 0, "samples": []}


def scan(conn, *, fix_text: bool = True, infer: bool = True,
         intro: bool = False, sample_limit: int = 12) -> dict:
    """只读预检：统计待整理件数，绝不写库。"""
    rows = conn.execute("SELECT * FROM item ORDER BY id").fetchall()
    stats = _blank_stats()
    stats["total"] = len(rows)
    for r in rows:
        d = dict(r)
        plan = _plan(d, fix_text=fix_text, infer=infer, intro=intro)
        if not plan:
            continue
        stats["changed_items"] += 1
        _count(stats, plan)
        if len(stats["samples"]) < sample_limit:
            stats["samples"].append({
                "id": d.get("id"),
                "code": d.get("item_code") or ("#" + str(d.get("id"))),
                "name": d.get("name") or "",
                "fields": sorted(plan.keys()),
            })
    return stats


def run(conn, *, fix_text: bool = True, infer: bool = True,
        intro: bool = False, operator: str = "admin",
        sample_limit: int = 12) -> dict:
    """执行整理并返回统计。整批在同一个事务里完成，失败自动回滚。"""
    rows = conn.execute("SELECT * FROM item ORDER BY id").fetchall()
    stats = _blank_stats()
    stats["total"] = len(rows)
    for r in rows:
        d = dict(r)
        plan = _plan(d, fix_text=fix_text, infer=infer, intro=intro)
        if not plan:
            continue
        stats["changed_items"] += 1
        _count(stats, plan)

        final, detail = {}, []
        for k, v in plan.items():
            if k == "intro_text":
                text, source = services_intro.generate(d, use_llm=False)
                v = text
                detail.append(f"补解说词（{source}）")
            elif k in ("category", "dynasty"):
                detail.append(f"补{k}={v}")
            else:
                detail.append(f"{k}倒序转正")
            final[k] = v

        sets = [f"{k}=?" for k in final]
        vals = list(final.values())
        sets.append("updated_at=?")
        vals.append(_now())
        vals.append(d["id"])
        conn.execute(f"UPDATE item SET {', '.join(sets)} WHERE id=?", vals)
        conn.execute(
            "INSERT INTO event(item_id, kind, detail, operator) VALUES(?,?,?,?)",
            (d["id"], "历史整理", "；".join(detail), operator))

        merged = dict(d)
        merged.update(final)
        models.fts_sync(conn, d["id"], merged)

        if len(stats["samples"]) < sample_limit:
            stats["samples"].append({
                "id": d.get("id"),
                "code": d.get("item_code") or ("#" + str(d.get("id"))),
                "name": d.get("name") or "",
                "fields": sorted(final.keys()),
            })
    return stats
