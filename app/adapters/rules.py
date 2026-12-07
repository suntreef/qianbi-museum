"""规则解析（免费主干）：从证书页文本 / URL / 标签 OCR 文本提取字段。

三路解析：
1. 字段标签解析（藏品编号/名称/年代/面值/冠号/分数）——国内多数评级公司证书页是这种格式
2. 字典自动匹配——机构、券种、印刷厂的中英文名（aliases）做"最长命中"匹配
3. 通用正则——分数（MS 63 / 60EPQ / 美品78）、编号（纯数字 / 字母+数字）、纪年换算

解析不出的字段留空，交给确认卡人工补齐（宁空勿错）。
"""
import re
from typing import Optional

from ..models import get_conn
from ..services import years

# ---------- 分数 ----------
_GRADE_70 = re.compile(
    r"\b((?:CHOICE\s+)?(?:GEM ?BU|MS|UNC|AU|XF|EF|VF|F|VG|G|AG|PR|PF|SP))\s*-?\s*(\d{1,2})\b", re.I)
# 60EPQ / 62 EPO / 53 EPC（EPO/EPC 为 RapidOCR 对横排/竖排 EPQ 的常见误识）
_GRADE_BARE_EPQ = re.compile(r"\b(\d{1,2})\s*(EPQ|EPO|EPC|PPQ)\b", re.I)
# 华夏等标签 EPQ 竖排在大号分数右侧且上沿略高，OCR 排序后呈 "EPO 53" / "EPC 53"
_GRADE_EPQ_FIRST = re.compile(r"\b(EPQ|EPO|EPC|PPQ)\s*(\d{1,2})\b", re.I)
_GRADE_EN_DESC = re.compile(
    r"\b(\d{2})\s*(?:Choice\s+|Gem\s+)?(About\s*Un\w+|Uncirc\w*|Unc\w* circ\w*|Extremely\s*Fine|Very\s*Fine)",
    re.I)  # PMG / 闻德风格：53 About Uncirculated / 35 Choice Very Fine
_GRADE_CN_NUM = re.compile(r"(\d{2})\s*分")
_GRADE_CN_DESC = re.compile(r"(未使用|近未使用|极美品?|上美品|美品|上品|中品|普品|全品|真品)")
_EPQ = re.compile(r"\b(EPQ|EPO|EPC|PPQ)\b", re.I)
# 中文面值：圆/元/角允许汉字或阿拉伯数字；「分」仅限汉字数字或 1/2/5 分，严防误吞古钱「82分」等级！
_DENOM = re.compile(
    r"[壹贰叁肆伍陆柒捌玖拾佰仟万亿一二三四五六七八九十0-9]{1,8}\s*[圆元角]"
    r"|(?:[壹贰叁肆伍陆柒捌玖拾佰仟一二三四五六七八九十]{1,6}|(?<!\d)[125])\s*分(?![0-9])"
    r"|[壹贰叁肆伍陆柒捌玖拾佰仟一二三四五六七八九十]{1,6}\s*[厘文贯两]"
)
_YEAR = re.compile(
    r"((?:中华)?民国|洪武|永乐|嘉靖|万历|顺治|康熙|雍正|乾隆|嘉庆|道光|咸丰|同治|光绪|宣统)"
    r"\s*(元|\d{1,3}|[一二三四五六七八九十廿卅]+)\s*年|((?<!\d)(1[89]\d{2}|20[0-4]\d))\s*年")
# 英文标签常不写「年」字（如 PCGS "1934 10Cents"、PMG "1949 5 Cents"）
_EN_YEAR_BEFORE_DENOM = re.compile(
    r"(?<![0-9A-Za-z/-])(18[5-9]\d|19\d{2}|20[0-3]\d)(?=\s*\b\d+\s*(?:Cents?|Yuan|Dollars?)\b)",
    re.I)

# ---------- 编号 ----------
_CERT_DIGITS_TEXT = re.compile(r"(?<![A-Za-z0-9./])(\d{7,12})(?![0-9./])")
# 混合字母+数字评级编号：国标 DZB2607050045、闻德 ALN250901006013、保粹 B3735A3583、7788 70002207725F
# 限制总长 10~18 位且含至少 8 位数字，防止把公博无前缀纸币冠号（如 C1143490，8位7数字）误抓为评级编号
_CERT_ALNUM_TEXT = re.compile(
    r"\b((?=[A-Z0-9]{10,18}\b)(?=[A-Z0-9]*[A-Z])(?=(?:[A-Z]*\d){8})[A-Z0-9]{10,18})\b")
# 公博等纸币标签常直接印裸冠号（如 C 1143490，无「冠号：」前缀）
_BARE_NOTE_SN = re.compile(r"\b([A-Z]{1,2}\s?[0-9]{6,8})\b")
# PCGS 专属条码行：{品种号}.{分数}/{证书号}，如 1147710.45/88052280
_PCGS_BARCODE = re.compile(r"\b(\d{5,8})\.(\d{2})/(\d{7,10})\b")
_PCGS_GRADE_PFX = re.compile(r"\b(CHOICE|GEM)\s*(UNC|BU|AU|XF|EF|VF|F|VG)\b", re.I)
# 评级标签裸分数（如保粹 65、7788 60，不带 EPQ/UNC 后缀）：仅在确认有评级公司标识时启用
_CO_HINT = re.compile(r"(?:评级|GUARANTY|guarantee|BANKNOTE|PCGS|PMG|NGC|CCGA|WMGS|GBPM|GBCA|ACG|7788)", re.I)
_SHELDON_BARE = re.compile(r"(?:^|\s)(12|15|20|25|30|35|40|45|50|53|55|58|6[0-9]|70)(?=\s|$)")
_MING_QING_ERA = re.compile(r"^(洪武|永乐|嘉靖|万历|顺治|康熙|雍正|乾隆|嘉庆|道光|咸丰|同治|光绪|宣统)")
# 券种：爱藏证书页「藏品」栏常写成「1947年壹佰圆 地方流通券」
_NOTE_TYPE_TEXT = re.compile(
    r"(地方流通券|银元券|金圆券|法币|关金券|辅币券|兑换券|国币券|军用票|边币|省币|流通券)")

# ---------- 标签 OCR 与二维码证书页字段比对 ----------
_COMPARE_FIELDS = (
    "cert_no", "grade_co", "grade_raw", "bank", "denomination",
    "serial_no", "year_sort", "year_text", "note_type",
)
_FIELD_CN = {
    "cert_no": "证书编号", "grade_co": "评级公司", "grade_raw": "分数",
    "bank": "发行机构", "denomination": "面值", "serial_no": "冠号",
    "year_sort": "纪年", "year_text": "纪年", "note_type": "券种",
}

# ---------- 字段标签（国标 / 闻德等国内评级公司证书页通用格式） ----------
_LABELED = [
    ("cert_no", r"(?:藏品编号|认证编号)\s*[:：]?\s*([A-Za-z0-9\-]{4,24})"),
    ("name", r"藏品名称\s*[:：]?\s*(.+?)(?=\s*藏品|\s*数据|$)"),
    ("year_text", r"(?:藏品年代|发行年份)\s*[:：]?\s*([^\s（(]{2,16})"),
    ("denomination", r"(?:藏品面值|(?<!图案)面值)\s*[:：]?\s*([^\s]{1,12})"),
    ("serial_no", r"(?:藏品冠号|纸币冠号)\s*[:：]?\s*([A-Za-z0-9\-]{1,24})"),
    ("variety", r"图案内容\s*[:：]?\s*([^\s]{1,20})"),
    ("grade_raw", r"藏品分数\s*[:：]?\s*([A-Za-z0-9+\-]{1,10})"),
]

# 目录号（Pick#/S/M#，PMG/PCGS 标签标准）；支持省钞 S 前缀与小写版别后缀（Pick#S1139a）及粘连容错
_CATALOG = re.compile(r"(?i:Pick)\s*#?\s*([A-Z]?[0-9]{1,5}[a-z]?)(?![0-9])")
_CATALOG_SM = re.compile(
    r"(?i:S/M)\s*#?\s*([A-Z]{1,2}\s?[0-9]{1,4}(?:-(?:[0-9]{1,3}[a-z]|[0-9]{1,2}(?!\d)))?)")
# 冠号：PMG S/N C072709；PCGS Serial#L0325587；国内 冠号 / 冠字编号 / 字冠号
_SN_PMG = re.compile(r"(?:S/N|Serial\s*#?)\s*([A-Z]{0,3}\s?[0-9]{4,10})", re.I)
_SN_ACG = re.compile(r"(?:冠字?编?号|纸币冠号|字冠号)\s*[：:]?\s*([A-Z]{0,3}[-—]?\s?[0-9A-Z-]{4,14})", re.I)
# 英文面值 → 中文（PMG/PCGS 标签；中国纸币 10/20/50 Cents 对应 壹角/贰角/伍角）
_EN_DENOM = [
    (re.compile(r"(\d+)\s*Cents?", re.I), "分"),
    (re.compile(r"(\d+)\s*Yuan", re.I), "圆"),
    (re.compile(r"(\d+)\s*Dollars?", re.I), "圆"),
]
_CENTS_JIAO = {"10": "壹角", "20": "贰角", "50": "伍角"}
_CN_NUM_MAP = {"1": "壹", "2": "贰", "3": "叁", "5": "伍", "10": "拾",
               "20": "贰拾", "50": "伍拾", "100": "壹佰",
               "500": "伍佰", "1000": "壹仟", "2000": "贰仟", "10000": "壹万"}

# 券种 → 时代系列 推断
_NT_SERIES = {
    "宝钞": "明清票券", "官票": "明清票券", "钱票": "明清票券",
    "法币": "民国纸币", "金圆券": "民国纸币", "银元券": "民国纸币",
    "关金券": "民国纸币", "国币券": "民国纸币", "兑换券": "民国纸币",
    "辅币券": "民国纸币", "军用票": "民国纸币",
    "边币": "边区·解放区",
}

_CN_NUM = re.compile(r"^[0-9]{1,2}$")


def _guess_scale(raw: str) -> Optional[str]:
    """从分数原文猜分数制。只做保守判断，猜不出留空。"""
    if not raw:
        return None
    if re.search(r"EPQ|PPQ", raw, re.I):
        return "70制"
    if re.match(r"^(GEM|CHOICE|MS|UNC|AU|XF|EF|VF|PR|PF|SP)", raw, re.I):
        return "70制"
    if _CN_NUM.match(raw) and int(raw) <= 70:
        return "70制"
    if "分" in raw:
        return "85制"
    if raw in ("未使用", "近未使用", "极美", "极美品", "上美品", "美品", "上品", "中品", "普品", "全品", "真品"):
        return "描述"
    return None


def _cands(name: str, aliases: Optional[str]) -> list:
    out = [name]
    if aliases:
        out += [a.strip() for a in aliases.split(",") if a.strip()]
    return out


def _hit_in_text(cand: str, text: str) -> bool:
    if not cand or cand not in text:
        return False
    # 短英文缩写（如 ACG/PMG/CPF/TTBC）须满足字母边界，防止网站备案号 ICP 误命中 CP 等子串
    if cand.isascii() and len(cand) <= 6 and cand.isalpha():
        return re.search(rf"(?<![A-Za-z]){re.escape(cand)}(?![A-Za-z])", text) is not None
    return True


def _best_match(rows, text: str):
    """挑"最长命中"的条目：避免 'Bank of China'（中国银行）抢走
    'Central Bank of China'（中央银行）、'PAPERMONEYGUARANTY' 抢走
    'GONGBOPAPERMONEYGUARANTY' 这种子串误匹配。等长时 sort 小者优先。"""
    best, best_key = None, None
    for r in rows:
        for c in _cands(r["name"], r["aliases"]):
            if _hit_in_text(c, text):
                key = (len(c), -(r["sort"] or 0))
                if best_key is None or key > best_key:
                    best, best_key = r, key
    return best


def parse_labeled_fields(text: str) -> dict:
    """「藏品XX：值」字段标签解析（国标 / 闻德等国内公司证书页格式）。"""
    out = {}
    for key, pat in _LABELED:
        m = re.search(pat, text)
        if m:
            v = m.group(1).strip()
            if v:
                out[key] = v
    # 闻德证书页格式：「分值/描述： 58／Choice About Unc」+ 可选「EPQ： EPQ」
    if not out.get("grade_raw"):
        m_wd = re.search(r"分值/描述\s*[:：]\s*(\d{1,2})\s*[/／]", text)
        if m_wd:
            g_raw = m_wd.group(1)
            if re.search(r"EPQ\s*[:：]\s*(EPQ|PPQ)", text, re.I):
                g_raw += " EPQ"
            out["grade_raw"] = g_raw
            out["grade_scale"] = "70制"
    if out.get("year_text"):
        g = years.to_gregorian(out["year_text"])
        if g:
            out["year_sort"] = g
    if out.get("grade_raw") and not out.get("grade_scale"):
        scale = _guess_scale(out["grade_raw"])
        if scale:
            out["grade_scale"] = scale
    return out


def parse_label_extras(text: str) -> dict:
    """标签/证书文本里的目录号、冠号、版别特征、英文面值提取（真实样本实测补充）。"""
    out = {}
    m = _CATALOG.search(text)
    if m:
        ref = f"Pick# {m.group(1)}"
        m2 = _CATALOG_SM.search(text)
        if m2:
            ref += f"  S/M#{m2.group(1).replace(' ', '')}"
        out["catalog_ref"] = ref
    m = _SN_PMG.search(text)
    if m:
        out["serial_no"] = m.group(1).replace(" ", "")
    else:
        m = _SN_ACG.search(text)
        if m:
            out["serial_no"] = m.group(1).replace(" ", "")
    m_yr = re.search(r"(?<!藏品)年代\s*[:：]\s*([^\s（(]{2,16})", text)
    if m_yr:
        out["year_text"] = m_yr.group(1)
        g = years.to_gregorian(out["year_text"])
        if g:
            out["year_sort"] = g
    m_var = re.search(r"特征\s*[:：]\s*([^\s]{2,24})", text)
    if m_var:
        out["variety"] = m_var.group(1).strip("，,。;；")
    for pat, unit in _EN_DENOM:
        for m in pat.finditer(text):
            n = m.group(1)
            if len(n.lstrip("0")) > 4 or int(n) > 10000:
                continue   # OCR 粘连年份+面值的长串，宁空勿错
            if unit == "分" and n in _CENTS_JIAO:
                out["denomination"] = _CENTS_JIAO[n]
            else:
                cn = _CN_NUM_MAP.get(n, n)
                out["denomination"] = f"{cn}{unit}"
            break
        if out.get("denomination"):
            break
    return out


def match_dicts(text: str) -> dict:
    """把文本与字典做匹配，返回 {bank, note_type, printer, doc_type, grade_co?, series?, category?}。"""
    out: dict = {}
    if not text:
        return out
    with get_conn() as conn:
        bank_sort = None
        for ftype, key in (("bank", "bank"), ("note_type", "note_type"),
                           ("printer", "printer"), ("doc_type", "doc_type"),
                           ("grade_co", "grade_co")):
            rows = conn.execute(
                "SELECT name, aliases, sort FROM dict_entry WHERE type=? ORDER BY sort, id",
                (ftype,)).fetchall()
            if ftype == "grade_co":
                rows = [r for r in rows if r["name"] != "无"]  # 防单字「无」误命中普通文本
            hit = _best_match(rows, text)
            if hit:
                out[key] = hit["name"]
                if ftype == "bank":
                    bank_sort = hit["sort"]
        # 时代系列推断（机构分组 sort：1-53 民国，60-79 边区，100-102 明清）
        series = None
        if out.get("bank") == "中国人民银行":
            series = None  # 第几套人民币需人工选
        elif bank_sort is not None:
            if 100 <= bank_sort <= 102:
                series = "明清票券"
            elif 60 <= bank_sort <= 79:
                series = "边区·解放区"
            elif 1 <= bank_sort <= 53:
                series = "民国纸币"
        if not series and out.get("note_type"):
            series = _NT_SERIES.get(out["note_type"])
        if series:
            out["series"] = series
        if out.get("bank") or out.get("note_type") or out.get("printer"):
            out["category"] = "纸币"
        elif out.get("doc_type"):
            out["category"] = "契约票证"
    return out


def _norm_epq(raw_tag: str) -> str:
    t = raw_tag.upper()
    return "EPQ" if t in ("EPO", "EPC") else t


def parse_grade(text: str, has_company: bool = False) -> dict:
    out = {}
    m = _GRADE_70.search(text)
    if m:
        choice = "CHOICE " if (m.group(1) or "").upper().startswith("CHOICE") else ""
        core = (m.group(1) or "").replace("CHOICE", "").replace("choice", "").strip()
        raw = f"{choice}{core.upper()} {m.group(2)}"
        if _EPQ.search(text):
            raw += " EPQ"
        out.update({"grade_raw": raw, "grade_scale": "70制"})
        return out
    m = _GRADE_BARE_EPQ.search(text)
    if m and 1 <= int(m.group(1)) <= 70:
        out.update({"grade_raw": f"{m.group(1)} {_norm_epq(m.group(2))}",
                    "grade_scale": "70制"})
        return out
    m = _GRADE_EPQ_FIRST.search(text)
    if m and 1 <= int(m.group(2)) <= 70:
        out.update({"grade_raw": f"{m.group(2)} {_norm_epq(m.group(1))}",
                    "grade_scale": "70制"})
        return out
    m = _GRADE_EN_DESC.search(text)
    if m:
        raw = m.group(1)
        m_epq = _EPQ.search(text)
        if m_epq:
            raw += f" {_norm_epq(m_epq.group(1))}"
        out.update({"grade_raw": raw, "grade_scale": "70制"})
        return out
    m = _GRADE_CN_NUM.search(text)
    if m:
        out.update({"grade_raw": f"{m.group(1)}分", "grade_scale": "85制"})
        return out
    m = _GRADE_CN_DESC.search(text)
    if m:
        out.update({"grade_raw": m.group(1), "grade_scale": "描述"})
        return out
    # 保粹（65）、7788（60）、闻德竖排跨行（58 ... EPO）等：
    # 仅在确认有评级公司上下文时匹配独立 Sheldon 分数，剔除面值/纪年/目录号防误判
    if has_company or _CO_HINT.search(text):
        cleaned = re.sub(r"(?i:Pick)\s*#?\s*[A-Z0-9a-z-]+", " ", text)
        cleaned = re.sub(r"(?i:S/M)\s*#?\s*[A-Z0-9a-z-]+", " ", cleaned)
        cleaned = re.sub(r"\d+\s*(?:Cents?|Yuan|Dollars?|圆|元|角|分)", " ", cleaned, flags=re.I)
        cleaned = re.sub(r"(?:民国|光绪|宣统)\s*\d+\s*年", " ", cleaned)
        m = _SHELDON_BARE.search(cleaned)
        if m:
            raw = m.group(1)
            m_epq = _EPQ.search(text)
            if m_epq:
                raw += f" {_norm_epq(m_epq.group(1))}"
            out.update({"grade_raw": raw, "grade_scale": "70制"})
    return out


def _cert_no_from_url(url: str) -> Optional[str]:
    m = (re.search(r"(?:cert(?:ificate)?|sn|serial|number|no\.?|id)[=/#]([0-9]{4,16})",
                   url, re.I)
         or re.search(
             r"(?:order(?:num|no)?|moneyid|num|code|bh|q)[=/#]((?=(?:[A-Za-z]*\d){4})[A-Za-z0-9]{6,20})",
             url, re.I)
         or re.search(
             r"[/?#]((?=[A-Z0-9]{8,18}(?:[/?#&]|$))(?=[A-Z0-9]*[A-Z])(?=(?:[A-Z]*\d){6})[A-Z0-9]{8,18})(?:[/?#&]|$)",
             url)
         or re.search(r"[/?#](\d{6,16})(?:[/?#&]|$)", url))
    return m.group(1) if m else None


# 系列 → 品类 / 朝代 联动（只补空值，不覆盖证书页或人工已选结果）
# 值必须与 seeds/dict_seed.py 的 category / dynasty 字典一致，否则下拉选不中。
SERIES_INFER = {
    "明清票券": ("纸币", "清"),
    "民国纸币": ("纸币", "民国"),
    "边区·解放区": ("纸币", "民国"),
    "第一套人民币": ("纸币", "现代"), "第二套人民币": ("纸币", "现代"),
    "第三套人民币": ("纸币", "现代"), "第四套人民币": ("纸币", "现代"),
    "第五套人民币": ("纸币", "现代"), "纪念钞": ("纸币", "现代"),
    "连体钞": ("纸币", "现代"), "外国纸币": ("纸币", "现代"),
    "龙洋系列": ("银元", "清"), "造币总厂系列": ("银元", "清"),
    "大清银币系列": ("银元", "清"),
    "袁大头系列": ("银元", "民国"), "孙中山像系列": ("银元", "民国"),
    "流通纪念币": (None, "现代"), "生肖贺岁纪念币": (None, "现代"),
    "伟人纪念币": (None, "现代"), "珍稀动物纪念币": (None, "现代"),
    "文化遗产纪念币": (None, "现代"),
    "熊猫贵金属币": ("金银币", "现代"), "生肖贵金属币": ("金银币", "现代"),
    "重大事件贵金属币": ("金银币", "现代"),
    "五铢钱系": ("铜钱", "汉"), "开元通宝系": ("铜钱", "唐"),
    "套子钱": ("铜钱", "清"), "五帝钱": ("铜钱", "清"),
}


def infer_from_series(fields: dict) -> dict:
    """系列已识别（如「民国纸币」）时，自动带出品类与朝代，减少逐项手选。"""
    cat, dyn = SERIES_INFER.get(fields.get("series"), (None, None))
    if cat and not fields.get("category"):
        fields["category"] = cat
    if dyn and not fields.get("dynasty"):
        fields["dynasty"] = dyn
    return fields


def _finish(fields: dict) -> dict:
    text = fields.get("_text", "")
    if not fields.get("note_type"):
        m = _NOTE_TYPE_TEXT.search(text)
        if m:
            fields["note_type"] = m.group(1)
    if not fields.get("denomination"):
        m = _DENOM.search(text)
        if m:
            fields["denomination"] = m.group(0).replace(" ", "")
    if not fields.get("year_text"):
        m = _YEAR.search(text)
        if m:
            fields["year_text"] = (m.group(0) or m.group(3) and m.group(3) + "年")
            g = years.to_gregorian(m.group(0))
            if g:
                fields["year_sort"] = g
        else:
            m_en = _EN_YEAR_BEFORE_DENOM.search(text)
            if m_en:
                fields["year_text"] = f"{m_en.group(1)}年"
                fields["year_sort"] = int(m_en.group(1))
    # 跨清末民初机构（如交通银行、中国通商银行、四明银行）：若纪年明确为清代年号，归入「明清票券」
    if fields.get("series") == "民国纸币" and _MING_QING_ERA.search(fields.get("year_text") or ""):
        fields["series"] = "明清票券"
    # 中国人民银行早期券（1948-1955）确定性归入第一套人民币；
    # 1955 之后年份歧义大（二至五套/纪念钞），保持人工选择
    if fields.get("bank") == "中国人民银行" and not fields.get("series"):
        ys = fields.get("year_sort")
        if ys and 1948 <= ys <= 1955:
            fields["series"] = "第一套人民币"
    fields.pop("_text", None)
    if not fields.get("grade_raw"):
        fields.pop("grade_scale", None)
    if not fields.get("category"):
        if fields.get("catalog_ref") or re.search(r"\b(EPQ|PPQ)\b", fields.get("grade_raw") or ""):
            fields["category"] = "纸币"
    infer_from_series(fields)
    if not fields.get("name"):
        parts = [fields.get("bank"), fields.get("note_type"),
                 fields.get("denomination"), fields.get("era")]
        name = " ".join(str(p) for p in parts if p)
        if name:
            fields["name"] = name
    return fields


def _compare_norm(field: str, value) -> str:
    """关键字段比对用的宽松归一化：只消除格式差异，不消除实质差异。"""
    if value in (None, ""):
        return ""
    s = str(value).strip()
    if field == "year_sort":
        try:
            return "Y" + str(int(float(s)))
        except (TypeError, ValueError):
            return "Y" + re.sub(r"[^0-9-]", "", s)
    if field in ("cert_no", "serial_no"):
        return re.sub(r"[^A-Z0-9]", "", s.upper())
    if field == "grade_raw":
        s = re.sub(r"\b(?:EPO|EPC)\b", "EPQ", s.upper())
        s = s.replace("分", "")
        return re.sub(r"\s+", "", s)
    if field == "denomination":
        return re.sub(r"\s+", "", s.replace("元", "圆").replace("圓", "圆"))
    if field in ("bank", "note_type", "grade_co"):
        s = re.sub(r"[\s·・（）()\[\]【】,，。]", "", s)
        return s.upper() if field == "grade_co" else s
    if field == "year_text":
        g = years.to_gregorian(s)
        return "Y" + str(g) if g else re.sub(r"\s+", "", s)
    return re.sub(r"\s+", "", s)


def reconcile_page_ocr(page_fields: dict, ocr_fields: dict) -> tuple[dict, dict]:
    """二维码证书页字段（权威）与标签 OCR 字段比对。

    一致：保留证书页值；冲突：按证书页校正并留痕；单侧有值：补进结果。
    返回 `(最终字段, 核对报告)`，供确认卡提示与 recognition 留档。
    """
    page_fields = page_fields or {}
    ocr_fields = ocr_fields or {}
    merged = {k: v for k, v in page_fields.items()
              if not k.startswith("_") and v not in (None, "")}
    report = {
        "compared": False,
        "source": "二维码证书页",
        "compared_fields": 0,
        "matches": 0,
        "conflicts": [],
        "filled_from_ocr": 0,
        "corrected_fields": [],
    }
    same_year = (
        _compare_norm("year_sort", page_fields.get("year_sort"))
        and _compare_norm("year_sort", page_fields.get("year_sort"))
        == _compare_norm("year_sort", ocr_fields.get("year_sort"))
    )
    for field in _COMPARE_FIELDS:
        pv = page_fields.get(field)
        ov = ocr_fields.get(field)
        if pv in (None, "") and ov in (None, ""):
            continue
        report["compared_fields"] += 1
        if pv not in (None, "") and ov not in (None, ""):
            pn, on = _compare_norm(field, pv), _compare_norm(field, ov)
            if pn == on:
                report["matches"] += 1
            elif same_year and field in ("year_text", "year_sort"):
                report["matches"] += 1
            else:
                corrected = pv not in (None, "")
                report["conflicts"].append({
                    "field": field,
                    "label": _FIELD_CN.get(field, field),
                    "ocr": str(ov),
                    "authority": str(pv),
                    "corrected": corrected,
                })
                if corrected:
                    merged[field] = pv
                    report["corrected_fields"].append(_FIELD_CN.get(field, field))
        elif pv not in (None, ""):
            merged[field] = pv
        elif ov not in (None, ""):
            merged[field] = ov
            report["filled_from_ocr"] += 1
    # 非关键但可补充的字段（目录号、版别、印刷厂等）只补空，不覆盖证书页。
    for k, v in ocr_fields.items():
        if (not k.startswith("_") and k not in merged
                and v not in (None, "")):
            merged[k] = v
    report["compared"] = report["compared_fields"] > 0
    return _finish(merged), report


def parse_cert_url(url: str) -> dict:
    """从证书查询 URL 结构直接提取字段（页面被 Cloudflare 拦或为 SPA 空壳时，URL 拦不住）。
    实测：PMG certlookup/{编号}/{分数}；华夏 /c/{编号}；保粹有证链 /43/198/{编号}；7788 /c/{编号}。"""
    out = {}
    if not url:
        return out
    m = re.search(r"certlookup/([0-9]{6,15})(?:/([0-9]{1,2}))?", url, re.I)
    if m:
        out["cert_no"] = m.group(1)
        if m.group(2):
            out["grade_raw"] = m.group(2)
            out["grade_scale"] = "70制"
        return out
    cert_no = _cert_no_from_url(url)
    if cert_no:
        out["cert_no"] = cert_no
    return out


def parse_cert_page(text: str, url: str) -> dict:
    """证书页文本 + 最终 URL → 字段草稿。解析不出的留空。"""
    fields = {"_text": text}
    cert_no = _cert_no_from_url(url)
    if cert_no:
        fields["cert_no"] = cert_no
    fields.update(parse_labeled_fields(text))
    fields.update(parse_label_extras(text))
    fields.update(match_dicts(text))
    if not fields.get("grade_raw"):
        fields.update(parse_grade(text, has_company=bool(fields.get("grade_co"))))
    return _finish(fields)


def parse_label_ocr(text: str) -> dict:
    """标签 OCR 文本 → 字段草稿。评级编号从专属条码、字母+数字或长数字串里猜（排除纸币冠字号）。"""
    fields = {"_text": text}
    fields.update(parse_labeled_fields(text))
    fields.update(parse_label_extras(text))
    fields.update(match_dicts(text))
    # PCGS 专属条码行：{品种号}.{分数}/{证书号}（即使盾牌标 PCGS 被花纹干扰误识为 PGS/RGS 也能精准定位）
    m_pcgs = _PCGS_BARCODE.search(text)
    if m_pcgs and 1 <= int(m_pcgs.group(2)) <= 70:
        fields.setdefault("cert_no", m_pcgs.group(3))
        fields.setdefault("grade_co", "PCGS")
        if not fields.get("grade_raw"):
            m_pfx = _PCGS_GRADE_PFX.search(text)
            raw_g = f"{m_pfx.group(1).upper()} {m_pfx.group(2).upper()} {m_pcgs.group(2)}" if m_pfx else m_pcgs.group(2)
            if _EPQ.search(text):
                raw_g += " PPQ" if "PPQ" in text.upper() else " EPQ"
            fields.update({"grade_raw": raw_g, "grade_scale": "70制"})
    if not fields.get("grade_raw"):
        fields.update(parse_grade(text, has_company=bool(fields.get("grade_co"))))
    if not fields.get("cert_no"):
        cand_text = re.sub(
            r"(?:冠字?编?号\s*[:：]?|纸币冠号\s*[:：]?|字冠号\s*[:：]?|S/N|Serial\s*#?)\s*[A-Za-z0-9\-—]+",
            " ", text, flags=re.I)
        if fields.get("serial_no"):
            cand_text = cand_text.replace(fields["serial_no"], " ")
        m = _CERT_ALNUM_TEXT.search(cand_text) or _CERT_DIGITS_TEXT.search(cand_text)
        if m:
            cand = m.group(1)
            # 纯数字 8 位日期形（如 20230810 评级日期）不作编号——宁空勿错
            if not re.fullmatch(r"20(?:1[2-9]|2[0-5])[01][0-9][0-3][0-9]", cand):
                fields["cert_no"] = cand
    # 公博等纸币标签常直接印裸冠号（如 C 1143490，无前缀）：在已锁定纸币且排除 cert_no/Pick# 后补提
    if not fields.get("serial_no") and (fields.get("bank") or fields.get("note_type")):
        sn_cand = re.sub(r"(?i:Pick)\s*#?\s*[A-Z0-9a-z-]+", " ", text)
        sn_cand = re.sub(r"(?i:S/M)\s*#?\s*[A-Z0-9a-z-]+", " ", sn_cand)
        if fields.get("cert_no"):
            sn_cand = sn_cand.replace(fields["cert_no"], " ")
        m_sn = _BARE_NOTE_SN.search(sn_cand)
        if m_sn:
            fields["serial_no"] = m_sn.group(1).replace(" ", "")
    return _finish(fields)
