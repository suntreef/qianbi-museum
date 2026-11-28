"""讲解简介生成：LLM 优先（≤100 字），未配 Key 或调用失败时模板兜底。

入库确认（confirm_item）、Excel 导入与手动生成接口共用，
保证游客扫码看到的简介始终存在、且不超过 100 字。
"""
from typing import Tuple

from . import llm as services_llm

INTRO_LIMIT = 100      # 面向游客的简介字数上限


def _summary(d: dict) -> str:
    """把档案字段压成一段提要，供大模型参考。"""
    return "；".join(f"{k}：{v}" for k, v in {
        "名称": d.get("name"), "品类": d.get("category"), "系列": d.get("series"),
        "机构": d.get("bank"), "券种": d.get("note_type"), "年号": d.get("era"),
        "面值": d.get("denomination"), "纪年": d.get("year_text"),
        "印刷厂": d.get("printer"), "材质": d.get("material"), "版别": d.get("variety"),
        "评级": " ".join(str(x) for x in (d.get("grade_co"), d.get("grade_raw")) if x),
        "备注": d.get("notes"),
    }.items() if v)


def _template(d: dict) -> str:
    """无大模型插口时的模板兜底：由档案字段拼一段口语化介绍。"""
    parts = []
    if d.get("name"):
        parts.append(f"这件藏品是{d['name']}")
    era = d.get("year_text") or d.get("era")
    if era:
        parts.append(f"铸造发行于{era}")
    if d.get("bank"):
        parts.append(f"由{d['bank']}发行")
    if d.get("printer"):
        parts.append(f"{d['printer']}印制")
    if d.get("denomination"):
        parts.append(f"面值{d['denomination']}")
    if d.get("material"):
        parts.append(f"{d['material']}质")
    s = "，".join(parts)
    if s:
        s += "。"
    if d.get("variety"):
        s += f"版别特征：{d['variety']}。"
    if d.get("level"):
        s += f"本馆定级为{d['level']}。"
    return s


def generate(d: dict, use_llm: bool = True) -> Tuple[str, str]:
    """生成（简介文本, 来源）。LLM 失败 / 未启用自动回退模板，绝不抛异常。"""
    text = ""
    if use_llm and services_llm.is_enabled():
        try:
            prompt = (
                "你是钱币博物馆的讲解员。根据下面的藏品档案，写一段面向普通游客的"
                f"口语化简介，严格不超过{INTRO_LIMIT}字，讲来历和看点，"
                "不要罗列字段、不要客套的开头和结尾，直接给正文：\n" + _summary(d))
            text = services_llm.chat(prompt, None, 320).strip().strip('"').strip()
        except Exception:
            text = ""
    if text:
        return text[:INTRO_LIMIT], "AI生成"
    return _template(d)[:INTRO_LIMIT], "模板生成"
