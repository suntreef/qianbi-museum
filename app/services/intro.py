"""展品讲解简介生成：入库即全自动生成，LLM 优先、内置知识库兜底。

- 配置 LLM_API_KEY 后由大模型撰写（历史背景 / 图案故事 / 收藏看点，约 250 字）；
- 未配置时用内置背景知识库生成同样分层的详细文案，零费用、离线可用；
- 所有入库链路（采集确认、手动录入确认、Excel 导入）共用，人工修改永不被覆盖。
"""
from typing import Tuple

from . import llm as services_llm

INTRO_LIMIT = 300      # 面向游客的解说词上限（手动改过的内容同样受此约束）


def _summary(d: dict) -> str:
    """把档案字段压成提要，供大模型参考。"""
    return "；".join(f"{k}：{v}" for k, v in {
        "名称": d.get("name"), "品类": d.get("category"), "系列": d.get("series"),
        "朝代": d.get("dynasty"), "机构": d.get("bank"), "券种": d.get("note_type"),
        "年号": d.get("era"), "面值": d.get("denomination"), "纪年": d.get("year_text"),
        "印刷厂": d.get("printer"), "材质": d.get("material"), "版别": d.get("variety"),
        "地域": d.get("region"), "冠号": d.get("serial_no"),
        "目录号": d.get("catalog_ref"), "等级": d.get("level"),
        "评级": " ".join(str(x) for x in (d.get("grade_co"), d.get("grade_raw")) if x),
        "备注": d.get("notes"),
    }.items() if v)


# 内置背景知识库：只写通行史实，不编造具体年份 / 人物 / 事件 / 数字
_BACKGROUNDS = {
    "明清票券": "明清时期白银与铜钱并行流通，官票、宝钞与民间钱票、银票承担大额结算与汇兑，是传统金融与商业信用的实物见证。",
    "民国纸币": "民国时期政局更迭、币制几经改革，国家银行、地方省银行与官银号都曾发行纸币；从法币到金圆券的更替，也折射出当时的经济动荡。",
    "边区·解放区": "抗战与解放战争时期，各根据地为打破经济封锁、保障军需民用，自建银行发行边币与抗币。大江银行、北海银行、浙东银行等机构的票券，是红色金融史最直接的实物。",
    "第一套人民币": "第一套人民币诞生于解放战争末期，为统一全国货币、恢复经济秩序而发行，面额跨度大、版别众多，流通时间短暂，存世尤为稀少。",
    "第二套人民币": "第二套人民币在新中国币制稳定后发行，首次系统采用汉、蒙、藏、维四种文字，印刷工艺与防伪水平明显提升。",
    "第三套人民币": "第三套人民币流通时间长达数十年，票面多取工农业生产与建设题材，是计划经济时期最广为人知的一套货币。",
    "第四套人民币": "第四套人民币增加了大面额券别，票面以民族人物与山河风光为主，见证改革开放后的经济活跃。",
    "第五套人民币": "第五套人民币采用国际通行的防伪技术与统一的主景设计，沿用至今。",
    "纪念钞": "纪念钞为重大事件或主题专门发行，印量有限、设计精美，兼具流通与收藏属性。",
    "连体钞": "连体钞由多张未裁切的钞票连成，属装帧发行，存世量小，是观察印钞整版工艺的特殊品类。",
    "外国纸币": "近代外商银行与各国在华机构发行纸币，票面多兼用中外文字，是研究近代中外金融往来的材料。",
    "龙洋系列": "清末各省引进机器造币，龙洋成为机制银元主流，币面蟠龙与满汉英文并存，见证中西货币文化的交汇。",
    "造币总厂系列": "清末中央设造币总厂，试图统一各省龙洋的成色与形制，是近代币制走向标准化的关键一步。",
    "大清银币系列": "宣统年间的大清银币是清代最后一次统一国币的尝试，龙图版别繁多，向为银元收藏的重头。",
    "袁大头系列": "民国初年为统一银元形制，以袁世凯像银币为主币大量铸造，因成色稳定、流通广泛，成为民国货币体系的基础。",
    "孙中山像系列": "民国中后期币制改革，孙像开国纪念币与船洋相继发行，币面多取肖像、帆船，记录法币改革前后的货币变迁。",
    "流通纪念币": "流通纪念币为重大事件与主题发行，可与同面额人民币等值流通，题材涵盖历史、人物、遗产与珍稀动物。",
    "熊猫贵金属币": "熊猫金银币自八十年代起逐年发行，图案年年更换，是世界五大投资币之一。",
    "五铢钱系": "五铢钱自汉代起行用七百余年，是中国历史上流通时间最长的铜钱形制，钱文与重量直接对应。",
    "开元通宝系": "唐代开元通宝确立了此后千年的「通宝」钱文体制，钱文不再记重，背月纹、会昌纪地等版别尤为藏家所重。",
    "套子钱": "套子钱按同一钱局、不同面值成套铸行，是研究清代铸币制度与钱局沿革的成套实物。",
    "五帝钱": "清代前五朝铜钱被民间合称五帝钱，常作民俗佩饰，也串联起清初至中期的铸币沿革。",
}
_BORDER_BANKS = ("大江银行", "北海银行", "浙东银行", "华中银行", "冀南银行",
                 "上党银行", "鲁西银行", "晋察冀边区银行", "陕甘宁边区银行",
                 "苏维埃国家银行", "东北银行")
_STORY = ("这一时期的票券常以人物肖像、名胜建筑、农耕工商与祥瑞纹样入画，"
          "既是防伪设计，也留下当时的审美趣味；")
_STORY_COIN = ("金属货币的钱文、边齿、龙图与年号，既标明铸造来源，"
              "也体现当时的雕模、冲压与合金工艺，包浆与磨损则记录着流通岁月；")


def _background(d: dict) -> str:
    s = d.get("series") or ""
    for key, text in _BACKGROUNDS.items():
        if key in s:
            return text
    bank = str(d.get("bank") or "")
    if any(b in bank for b in _BORDER_BANKS):
        return _BACKGROUNDS["边区·解放区"]
    nt = str(d.get("note_type") or "")
    if any(k in nt for k in ("法币", "金圆券", "关金", "银元券", "辅币")):
        return _BACKGROUNDS["民国纸币"]
    if "人民币" in (s + nt + bank):
        return "人民币逐步统一全国币制，各套券别在防伪技术、印刷工艺与票面题材上各有时代印记。"
    return "这类货币的形制、材质与铭文，都保留着发行时代的制度信息与工艺特征，是研究货币史的一手材料。"


def _template(d: dict) -> str:
    """未配大模型时的分层详细文案：本体 → 历史背景 → 图案版别 → 收藏看点。"""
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
    s = "，".join(parts) + "。" if parts else "这是一件入藏的钱币实物。"

    s += _background(d)

    details = []
    if d.get("variety"):
        details.append(f"版别特征为{d['variety']}")
    if d.get("serial_no"):
        details.append(f"冠号{d['serial_no']}")
    if d.get("catalog_ref"):
        details.append(f"目录号{d['catalog_ref']}")
    is_coin = str(d.get("category") or "") in ("银元", "铜钱", "金银币", "镍铝币") or any(
        k in str(d.get("series") or "") for k in
        ("龙洋", "银币", "大头", "通宝", "五铢", "套子钱", "五帝钱", "贵金属", "纪念币"))
    story = _STORY_COIN if is_coin else _STORY
    if details:
        s += story + "就本件而言，" + "，".join(details) + "。"
    else:
        s += story

    look = []
    if d.get("grade_co") or d.get("grade_raw"):
        look.append("经" + " ".join(str(x) for x in
                    (d.get("grade_co"), d.get("grade_raw")) if x) + "评级")
    if d.get("level"):
        look.append(f"本馆定级为{d['level']}")
    if d.get("condition_st"):
        look.append(f"保存状况{d['condition_st']}")
    if look:
        s += "，".join(look) + "，品相与版别共同决定了它的研究价值与观赏看点。"
    else:
        s += "这类实物存世渐少，是研究货币制度、印刷工艺与时代审美的一手材料。"
    return s


def generate(d: dict, use_llm: bool = True) -> Tuple[str, str]:
    """生成（解说词, 来源）。LLM 失败 / 未启用自动回退内置知识库，绝不抛异常。"""
    text = ""
    if use_llm and services_llm.is_enabled():
        try:
            prompt = (
                "你是钱币博物馆的讲解员。请为下面这件藏品写一段面向普通游客的展品解说词，"
                "约 220~280 字，分三层自然衔接：\n"
                "① 先说清楚这是什么（名称、发行机构、年代、面值、材质）；\n"
                "② 讲历史背景：发行时代的经济金融环境、发行机构的沿革，可用通行史实，"
                "但不要编造具体年份、人物、事件或数字；\n"
                "③ 讲图案与版别故事：结合版别、印刷厂、冠号、评级等档案里确有的信息，"
                "说这类票券常见的图案题材与工艺特征，不要臆造没见过的图案细节；\n"
                "最后点一句收藏看点（品相、评级、存世情况）。\n"
                "口语化、连贯成段，不要罗列字段、不要客套的开头和结尾，直接给正文。\n"
                "档案：\n" + _summary(d))
            text = services_llm.chat(prompt, None, 800).strip().strip('"').strip()
        except Exception:
            text = ""
    if text:
        return text[:INTRO_LIMIT], "AI生成"
    return _template(d)[:INTRO_LIMIT], "模板生成"
