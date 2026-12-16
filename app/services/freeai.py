"""内置免费 AI 模型链：免 API Key、免登录，开箱即用。

2026-12-16 实测（合成评级标签图）：
- free.ai（qwen-vl）：视觉可用，约 2~5 秒，逐行抄写准确；
- BlockRun（stepfun/step-5-preview 等）：接口可用但免费容量常满（429）；
- Kilo Gateway（kilo-auto/small）：视觉请求超时较多。
因此按 free.ai → BlockRun → Kilo 顺序逐个尝试，任一成功即返回；
失败的服务商进入 10 分钟冷却，避免每张照片都白等超时。

定位：只是识别流水线的「补空 + 互校」层。证书页/二维码字段永远权威，
AI 结果只填空字段，冲突只记录不覆盖（宁空勿错）。
照片会发送到上述第三方免费服务；可在「站点设置 → AI 接入」关闭，
或设环境变量 FREE_AI_ENABLED=0。免费服务可能限流、改规则或下线，
全部失败时系统自动回落本地 OCR，不影响入库。
"""
import base64
import io
import json
import os
import re
import time
from typing import Optional

from .. import config as _config

# (名称, OpenAI 兼容接口, 模型) —— 均为免 Key 公开接口
PROVIDERS = [
    ("free.ai", "https://api.free.ai/v1/chat/completions", "qwen-vl"),
    ("BlockRun", "https://blockrun.ai/api/v1/chat/completions",
     "stepfun/step-5-preview"),
    ("Kilo", "https://api.kilo.ai/api/gateway/chat/completions",
     "kilo-auto/small"),
]

_cooldown_until: dict = {}
import threading as _threading
_chat_lock = _threading.Semaphore(1)   # 免费接口排队：同一时刻只发一个请求
_last_call_at = [0.0]
_MIN_INTERVAL = 1.2                    # 两次调用至少间隔秒数，防限流
_runtime_enabled: Optional[bool] = None   # 网页开关覆盖；None = 用环境变量


def set_runtime_enabled(v: Optional[bool]) -> None:
    global _runtime_enabled
    _runtime_enabled = v


def is_enabled() -> bool:
    if _runtime_enabled is not None:
        return _runtime_enabled
    return bool(getattr(_config, "FREE_AI_ENABLED", True))


def status() -> dict:
    now = time.time()
    return {"enabled": is_enabled(),
            "providers": [p[0] for p in PROVIDERS],
            "cooling": [name for name, _, _ in PROVIDERS
                        if _cooldown_until.get(name, 0) > now]}


def _image_b64(image_path, max_dim: int = 1280) -> str:
    """发送前缩小图片：原图直发实测会超时，1280px 内识别质量足够。"""
    from PIL import Image, ImageOps
    with Image.open(image_path) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        if max(im.size) > max_dim:
            im.thumbnail((max_dim, max_dim), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=82)
    return base64.b64encode(buf.getvalue()).decode()


def chat(prompt: str, image_path=None, max_tokens: int = 800,
         timeout: float = 22.0) -> tuple:
    """依次尝试免费服务商，返回 (回复文本, 服务商名)；全部失败返回 ("", "")。"""
    if not is_enabled():
        return "", ""
    with _chat_lock:
        wait = _MIN_INTERVAL - (time.time() - _last_call_at[0])
        if wait > 0:
            time.sleep(wait)
        try:
            return _chat_locked(prompt, image_path, max_tokens, timeout)
        finally:
            _last_call_at[0] = time.time()


def _chat_locked(prompt, image_path=None, max_tokens=800, timeout=22.0):
    import httpx
    content = [{"type": "text", "text": prompt}]
    if image_path:
        try:
            b64 = _image_b64(image_path)
        except Exception:
            return "", ""
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    now = time.time()
    for name, url, model in PROVIDERS:
        if _cooldown_until.get(name, 0) > now:
            continue
        payload = {"model": model,
                   "messages": [{"role": "user", "content": content}],
                   "max_tokens": max_tokens, "temperature": 0}
        try:
            try:
                r = httpx.post(url, timeout=timeout, json=payload)
            except httpx.InvalidURL:
                # 个别环境 NO_PROXY 写法 httpx 解析不了；直连重试一次
                # （NAS 上若靠代理出网，正常环境变量不会走到这里）
                proxy = (os.environ.get("HTTPS_PROXY")
                         or os.environ.get("https_proxy") or None)
                with httpx.Client(timeout=timeout, trust_env=False,
                                  proxy=proxy) as cli:
                    r = cli.post(url, json=payload)
            if r.status_code != 200:
                _cooldown_until[name] = now + 600
                continue
            text = (r.json()["choices"][0]["message"]["content"] or "").strip()
            if text:
                return text, name
            _cooldown_until[name] = now + 600
        except Exception:
            _cooldown_until[name] = now + 600
    return "", ""


# AI 只允许回填这些字段；其余一律丢弃
AI_FIELDS = ("grade_co", "name", "bank", "denomination", "year_text",
             "grade_raw", "grade_scale", "cert_no", "serial_no",
             "catalog_ref", "variety", "era", "dynasty", "category",
             "material", "note_type", "series", "printer")
_DROP_VALUES = {"", "未知", "不确定", "无", "null", "none", "n/a", "-", "—"}


def sanitize_fields(data) -> dict:
    """清洗 AI 返回：白名单字段、去空话、限长、编号字符校验。宁空勿错。"""
    out = {}
    if not isinstance(data, dict):
        return out
    for k in AI_FIELDS:
        v = data.get(k)
        if v is None:
            continue
        v = str(v).strip().strip('"').strip()
        if v.lower() in _DROP_VALUES or len(v) > 80:
            continue
        if k in ("cert_no", "serial_no"):
            v = re.sub(r"\s+", "", v)
            if not re.fullmatch(r"[A-Za-z0-9\-]{4,32}", v):
                continue
        if k == "grade_raw" and not re.search(r"\d", v):
            continue
        out[k] = v
    return out


def parse_ai_json(raw: str) -> dict:
    if not raw:
        return {}
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return {}
    try:
        return sanitize_fields(json.loads(m.group(0)))
    except Exception:
        return {}


_LABEL_PROMPT = (
    "你是评级藏品标签识别助手。看图抄录标签上【实际可见】的文字信息，"
    "只输出一个 JSON 对象，不要解释。字段："
    '{"grade_co":"评级公司","name":"藏品名称","bank":"发行机构",'
    '"denomination":"面值","year_text":"纪年","grade_raw":"评级分数原文如65 EPQ",'
    '"grade_scale":"评级体系","cert_no":"证书编号","serial_no":"冠号/序列号",'
    '"catalog_ref":"目录编号如P-123","variety":"版别","era":"年号/时代",'
    '"dynasty":"朝代","category":"品类","material":"材质","note_type":"券种",'
    '"series":"系列","printer":"印刷厂"}。'
    "看不清或图上没有的字段填空字符串，绝不猜测、绝不补全编号。"
    "数字逐位核对，证书编号一个字符都不能错。"
)


def recognize_label(image_path, ocr_text: str = "") -> tuple:
    """视觉识别标签，返回 (fields, provider)。失败返回 ({}, "")。"""
    prompt = _LABEL_PROMPT
    if ocr_text:
        prompt += ("\n本地 OCR 已读到（可能有错，仅供对照，以图片为准）："
                   + ocr_text[:500])
    raw, provider = chat(prompt, image_path=image_path, max_tokens=600)
    return parse_ai_json(raw), provider
