"""大模型插口（可选，默认关闭）。

配置来源优先级：
1. 网页「站点设置 → AI 接入」保存到 setting 表的配置（运行时可改，重启不丢）；
2. docker-compose.yml 的 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL 环境变量。

走 OpenAI 兼容协议，换厂商只改 BASE_URL / MODEL：
- 智谱免费档：https://open.bigmodel.cn/api/paas/v4 + glm-4v-flash
- 豆包 / 火山方舟：https://ark.cn-beijing.volces.com/api/v3 + Model ID / ep- 推理接入点
- 硅基流动：https://api.siliconflow.cn/v1
- 本地 Ollama：http://NAS_IP:11434/v1 + 本地模型名

注意：豆包 App / 网页版账号不是 API 账号，不能直接「登录」到本系统；
需到火山引擎「火山方舟」控制台实名认证、开通模型后创建 ARK_API_KEY。
不配置 Key 时系统全部走内置知识库 + 本地 OCR 的免费路径。
"""
import base64
from typing import Optional

from openai import OpenAI

from .. import config as _config

# None = 未启用网页覆盖；configure() 后置为 True 并填入完整三元组
_RUNTIME = {"override": False, "api_key": None, "base_url": None, "model": None}
_client: Optional[OpenAI] = None


def _eff() -> dict:
    """当前生效的配置。"""
    if _RUNTIME["override"]:
        return {"api_key": _RUNTIME["api_key"] or "",
                "base_url": _RUNTIME["base_url"] or _config.LLM_BASE_URL,
                "model": _RUNTIME["model"] or _config.LLM_MODEL}
    return {"api_key": _config.LLM_API_KEY or "",
            "base_url": _config.LLM_BASE_URL,
            "model": _config.LLM_MODEL}


def is_enabled() -> bool:
    """调用方必须先检查这个：未配置 Key 时所有功能走免费路径。"""
    return bool(_eff()["api_key"])


def configure(*, api_key: str, base_url: str, model: str) -> None:
    """应用网页内配置（持久化由调用方写 setting 表），立即生效并重建客户端。"""
    global _client
    _RUNTIME.update({"override": True, "api_key": api_key or "",
                     "base_url": base_url or "", "model": model or ""})
    _client = None


def clear_override() -> None:
    """恢复为使用环境变量配置。"""
    global _client
    _RUNTIME.update({"override": False, "api_key": None,
                     "base_url": None, "model": None})
    _client = None


def load_from_db() -> None:
    """应用启动时恢复网页配置，需在 models.init_db() 之后调用。"""
    try:
        from ..models import get_setting
        if get_setting("llm_override", "") == "1":
            configure(api_key=get_setting("llm_api_key", ""),
                      base_url=get_setting("llm_base_url", "") or _config.LLM_BASE_URL,
                      model=get_setting("llm_model", "") or _config.LLM_MODEL)
    except Exception:
        # 数据库尚未就绪时不阻断启动，回落到环境变量
        pass


def _mask(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return key[:2] + "****"
    return key[:4] + "****" + key[-4:]


def status() -> dict:
    """给设置页回显：密钥只给掩码，绝不回传明文。"""
    e = _eff()
    return {"enabled": bool(e["api_key"]),
            "source": "网页设置" if _RUNTIME["override"] else "环境变量",
            "api_key_masked": _mask(e["api_key"]),
            "base_url": e["base_url"],
            "model": e["model"],
            "has_override": _RUNTIME["override"],
            "has_env_key": bool(_config.LLM_API_KEY)}


def test() -> dict:
    """测试连接：发一个极小的请求，返回可读结果。"""
    if not is_enabled():
        return {"ok": False, "detail": "尚未配置 API Key"}
    try:
        reply = chat("只回复两个字：正常", max_tokens=16)
        return {"ok": True, "reply": (reply or "").strip()[:40]}
    except Exception as exc:
        return {"ok": False, "detail": str(exc)[:200]}


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        e = _eff()
        _client = OpenAI(api_key=e["api_key"], base_url=e["base_url"],
                         timeout=30.0, max_retries=0)
    return _client


def chat(prompt: str, image_paths: Optional[list] = None, max_tokens: int = 2000) -> str:
    """对话/视觉识别统一入口。调用前必须先确认 is_enabled() 为 True。"""
    content = [{"type": "text", "text": prompt}]
    for p in image_paths or []:
        with open(p, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
        })
    resp = _get_client().chat.completions.create(
        model=_eff()["model"],
        messages=[{"role": "user", "content": content}],
        max_tokens=max_tokens,
    )
    return resp.choices[0].message.content or ""
