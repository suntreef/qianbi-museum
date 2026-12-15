"""环境变量配置——全部可在 docker-compose.yml 的 environment 里改。"""
import os
import secrets
from pathlib import Path

# 应用版本号：每次发布与 CHANGELOG / git tag 同步更新，全站页面展示。
APP_VERSION = "0.19.0"

# 数据目录：数据库 + 照片都在这里，备份 = 复制这个目录
DATA_DIR = Path(os.environ.get("DATA_DIR", "/app/data"))
PHOTO_DIR = DATA_DIR / "photos"
BATCH_DIR = DATA_DIR / "batch"
DB_PATH = DATA_DIR / "museum.db"

# 登录
APP_PASSWORD = os.environ.get("APP_PASSWORD", "changeme")


def _load_session_secret() -> str:
    """会话签名密钥：优先环境变量 SESSION_SECRET；未设时在 data/ 生成随机密钥并持久化。

    不再由 APP_PASSWORD 派生——改管理员口令、或 compose 里留着弱口令，
    都不该让登录 Cookie 可被伪造。密钥文件随 data/ 备份，权限 0600。
    升级到本版后旧 Cookie 失效一次，重新登录即可。
    """
    env = os.environ.get("SESSION_SECRET", "").strip()
    if env:
        return env
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    f = DATA_DIR / ".session_secret"
    try:
        v = f.read_text(encoding="utf-8").strip()
        if len(v) >= 32:
            return v
    except OSError:
        pass
    v = secrets.token_hex(32)
    try:
        f.write_text(v, encoding="utf-8")
        os.chmod(f, 0o600)
    except OSError:
        pass  # 只读数据盘等极端情况：退化为进程内随机密钥（重启后需重新登录）
    return v


SESSION_SECRET = _load_session_secret()

# 大模型（可选插口，OpenAI 兼容协议）：不填 Key 时全部走免费本地路径，
# 填了自动启用增强功能（难解析证书页兜底、OCR 提质、裸币识别）。
# 0 元方案：智谱免费档（glm-4v-flash 等）或硅基流动免费模型，任选其一填入。
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4")
LLM_MODEL = os.environ.get("LLM_MODEL", "glm-4v-flash")

# 内置免费 AI（免 Key/免登录，见 services/freeai.py）：默认开，
# 识别缺字段时自动补空互校；设 0 关闭，网页设置里也可开关。
FREE_AI_ENABLED = os.environ.get("FREE_AI_ENABLED", "1").strip() not in ("0", "false", "False")

# 证书页抓取限频（秒/次）
FETCH_INTERVAL_SECONDS = float(os.environ.get("FETCH_INTERVAL_SECONDS", "4"))

# 藏品编号前缀，如 M-2026-0001
ITEM_CODE_PREFIX = os.environ.get("ITEM_CODE_PREFIX", "M")

# 游客导览页口令：留空 = 内网直接可看（展柜扫码场景）；设了值则需 ?t=口令
PUB_TOKEN = os.environ.get("PUB_TOKEN", "")

# 部署了 HTTPS（如经反向代理）时设为 1，Cookie 加 Secure 标记
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "") == "1"

# 静态资源目录（随代码打包，不在数据盘）
STATIC_DIR = Path(__file__).parent / "static"

for _d in (DATA_DIR, PHOTO_DIR, BATCH_DIR):
    _d.mkdir(parents=True, exist_ok=True)
