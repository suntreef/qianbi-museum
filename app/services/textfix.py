"""OCR 竖排 / 镜像文字可能把整段中文字符读成倒序，自动检测并还原。

只做「整串字符级反转」这一类可判定错误；不改动正常文本。
检测依据：把文本反转后，常见馆藏词汇命中数明显更高，或出现「行银」「币纸」等
只可能来自倒序的组合。宁可漏判，不可误改人工填写的备注。
"""
import re

_CHINESE = re.compile(r"[\u4e00-\u9fff]")
# 「年五十二国民」这类年份在前、国字收尾，是整句倒序的典型形态
_YEAR_REVERSED = re.compile(r"^年[一二三四五六七八九十百零〇0-9]{1,8}国民")

_WORDS = (
    "中国人民银行", "中央银行", "中国银行", "交通银行", "中国农民银行",
    "大江银行", "北海银行", "浙东银行", "华中银行", "冀南银行", "上党银行",
    "鲁西银行", "晋察冀边区银行", "陕甘宁边区银行", "官银号", "省银行",
    "中国人民银行", "民国", "清代", "大清", "光绪", "宣统", "乾隆",
    "中华人民共和国", "解放区", "根据地", "边区", "苏维埃",
    "银行", "纸币", "银元", "铜钱", "钞票", "法币", "金圆券", "关金券",
    "辅币券", "兑换券", "人民币", "纪念币", "贵金属", "古钱",
    "发行", "印制", "印刷", "版别", "面值", "评级", "证书", "编号",
    "公司", "股份", "有限", "政府", "财政", "收藏", "品相", "冠号",
    "壹圆", "贰圆", "伍圆", "拾圆", "壹佰圆", "通宝", "元宝",
    "袁大头", "光绪元宝", "大清银币", "孙中山像", "龙洋",
)

# 这些组合在通顺中文里几乎不会出现，是字符倒序的强信号
_STRONG = ("行银", "币纸", "圆壹", "圆贰", "圆伍", "圆拾",
           "钞纸", "币银", "币铜", "行银央中", "行银国中",
           "国民", "币纸国民")

TEXT_FIELDS = ("notes", "variety", "name", "era", "year_text", "region",
               "serial_no", "printer", "bank", "note_type", "doc_type")


def _score(s: str) -> int:
    return sum(s.count(w) for w in _WORDS)


def maybe_fix_reversed(s):
    """疑似倒序则返回还原后的文本，否则原样返回。"""
    if not isinstance(s, str):
        return s
    t = s.strip()
    if len(t) < 4 or not _CHINESE.search(t):
        return s
    rev = t[::-1]
    a, b = _score(t), _score(rev)
    strong = any(w in t for w in _STRONG)
    # 常规判定：反转后常见词命中显著更多；短文本（如「年五十二国民」）用强信号 + 零命中兜底
    if b >= 2 and (b > a + 1 or (strong and b > a)):
        return rev
    if _YEAR_REVERSED.match(t):
        return rev
    if strong and a == 0 and b >= 1 and t[0] in "年圆币行票":
        return rev
    return s


def clean_fields(fields: dict) -> dict:
    """建档统一入口：清洗识别 / 手动 / 导入写入的自由文本字段。"""
    for k in TEXT_FIELDS:
        v = fields.get(k)
        if isinstance(v, str) and v:
            fields[k] = maybe_fix_reversed(v)
    return fields
