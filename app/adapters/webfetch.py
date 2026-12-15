"""限频抓取证书页：SSRF 防护（含重定向逐跳校验 + DNS 解析校验）、文本/图片提取。

安全设计：
- 只允许公网 http(s) 地址，拒绝内网/环回/链路本地字面量
- 域名解析出的每个 IP 都必须是公网（防 DNS 重绑定指向内网）
- 重定向不自动跟随：每一跳重新过公网校验，最多 3 跳
- 响应体限量读取；图片过滤明显的站点装饰资源
"""
import html as _html_lib
import ipaddress
import re
import socket
import time
from typing import Optional
from urllib.parse import urljoin, urlparse

import httpx

from ..config import FETCH_INTERVAL_SECONDS

_UA = {"User-Agent": "Mozilla/5.0 (compatible; QianbiMuseum/0.1; private museum archive)"}
_TIMEOUT = 15.0
_MAX_HTML_BYTES = 3_000_000
_MAX_IMG_BYTES = 8_000_000
_MAX_REDIRECTS = 3

_last_fetch = 0.0
_img_re = re.compile(
    r"""<img[^>]+src\s*=\s*["']([^"']+)["']""", re.I)
_junk_img = re.compile(
    r"(head|logo|icon|banner|btn|/bg|_bg|qrcode?|no-senditem|pjtz|wenhao|link-info|star-line"
    r"|tel\.|clock\.|home\.|xuaixan|weixin|beian|icp|\.svg(?:[?#]|$)"
    # 爱藏证书页：Next.js 静态资源、证书标题/印章/底纹、宣传文章图，全都不是藏品正反面
    r"|_next|subtitle|title|seal|bottom|/dc/|pj_article_images|acscm|more_standard|standard"
    r"|watermark|placeholder|loading|advert|article)", re.I)
# 评级公司高清正反面图的常见路径/命名；命中后优先于页面其他装饰图
_cert_img_hint = re.compile(
    r"(/pingji_images/|/objpic/|/cert_images/|/item_images/|[-_/]1\.jpg|[-_/]2\.jpg)",
    re.I)
_spa_tpl_re = re.compile(r"\{\{[^{}]{1,80}\}\}")
_spa_mount_re = re.compile(r"""<div\s+id\s*=\s*["']?(?:app|root)["']?\s*>\s*</div>""", re.I)


# 198.18.0.0/15 是基准测试网段，也是 Clash 等代理 fake-IP 模式给域名分配的
# 占位地址：NAS 开了 fake-IP 时，所有公网域名都解析到这个网段，再由代理
# 转发到真实站点。若按"非公网"拒绝，证书页和官方图会全部抓不到。
# 这个网段在真实网络里不承载内网服务，放行不构成内网探测通道。
_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _ip_is_public(ip) -> bool:
    if isinstance(ip, ipaddress.IPv4Address) and ip in _FAKE_IP_NET:
        return True
    # is_global 覆盖私网/环回/链路本地/CGNAT(100.64/10，含 Tailscale)/保留段
    return bool(ip.is_global) and not ip.is_multicast


def _host_ok(host: str) -> bool:
    if host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return _ip_is_public(ip)
    except ValueError:
        # 域名：解析出的每个 IP 都必须是公网（防 DNS 重绑定）
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return False
        if not infos:
            return False
        return all(_ip_is_public(ipaddress.ip_address(info[4][0])) for info in infos)


def _url_syntax_ok(url: str) -> bool:
    """只做语法层校验（不解析 DNS）：scheme 合法、主机不是内网字面量。

    提取图片 URL 时用它——真正下载前 fetch_image 还会做完整 DNS 校验，
    所以这里放宽不会打开 SSRF 通道，反而让提取不依赖当时 DNS 是否可用
    （fake-IP / 离线环境下也能正确提取，测试可真离线跑）。
    """
    try:
        u = urlparse(url)
    except Exception:
        return False
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    host = u.hostname.lower()
    if host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
        return False
    try:
        return _ip_is_public(ipaddress.ip_address(host))
    except ValueError:
        return True  # 域名：留给下载前的 DNS 校验


def is_public_url(url: str) -> bool:
    """只允许公网 http(s)：防二维码把内网地址喂给服务器（SSRF）。"""
    try:
        u = urlparse(url)
    except Exception:
        return False
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    return _host_ok(u.hostname.lower())


def _throttle() -> None:
    global _last_fetch
    wait = FETCH_INTERVAL_SECONDS - (time.time() - _last_fetch)
    if wait > 0:
        time.sleep(wait)
    _last_fetch = time.time()


def fetch_page(url: str, depth: int = 0) -> Optional[dict]:
    """限频抓取页面，返回 {url_final, html}；失败/非公网/重定向过深返回 None。"""
    if depth > _MAX_REDIRECTS or not is_public_url(url):
        return None
    _throttle()
    try:
        with httpx.Client(headers=_UA, timeout=_TIMEOUT,
                          follow_redirects=False) as c:
            resp = c.get(url)
            if resp.is_redirect:
                nxt = urljoin(url, resp.headers.get("location", ""))
                resp.close()
                return fetch_page(nxt, depth + 1)   # 每一跳重新过公网校验
            if resp.status_code != 200:
                return None
            html = resp.text
            if len(html) > _MAX_HTML_BYTES:
                html = html[:_MAX_HTML_BYTES]
        return {"url_final": str(resp.url), "html": html}
    except Exception:
        return None


def extract_text(html: str) -> str:
    """粗提取可见文本：去掉 script/style/标签，解码 HTML 实体（如闻德 &#x...;），折叠空白。"""
    cleaned = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    text = _html_lib.unescape(re.sub(r"(?s)<[^>]+>", " ", cleaned))
    return re.sub(r"\s+", " ", text).strip()


def is_spa_shell(text: str, html: str = "") -> bool:
    """识别纯前端动态渲染空壳页或强制登录跳板（华夏 {{QueryResult}}、公博 <div id=app></div>、保粹有证链、7788 h5登录）。"""
    if not text or len(text.strip()) < 10:
        return True
    if len(_spa_tpl_re.findall(text)) >= 2:
        return True
    if html and _spa_mount_re.search(html):
        body_only = re.sub(r"(?is)<head[^>]*>.*?</head>", " ", html)
        if len(extract_text(body_only)) < 15:
            return True
    return False


def extract_image_urls(html: str, base_url: str, limit: int = 6) -> list:
    """优先返回评级证书正反面高清图，再返回页面其他可疑图片。

    爱藏页面会把 subtitle/title 宣传图排在正反面图之前；旧逻辑只取前两张，
    会把品牌 Logo 当成藏品影像。此处先按路径/文件名识别 `-1.jpg`/`-2.jpg`
    等证书高清图并置顶，装饰资源由 `_junk_img` 排除。
    """
    urls = []
    for src in _img_re.findall(html):
        src = _html_lib.unescape(src)
        if src.startswith("data:") or _junk_img.search(src):
            continue
        full = urljoin(base_url, src)
        if _url_syntax_ok(full) and full not in urls:
            urls.append(full)
    official = [u for u in urls if _cert_img_hint.search(u)]
    if official:
        # 正反面图按 URL 中的 -1/-2 后缀稳定排序，避免页面 DOM 顺序变化
        official.sort(key=lambda u: (0 if re.search(r"[-_]1\.(?:jpg|jpeg|png)", u, re.I) else
                                     1 if re.search(r"[-_]2\.(?:jpg|jpeg|png)", u, re.I) else 2,
                                     u))
        return (official + [u for u in urls if u not in official])[:limit]
    return urls[:limit]


def fetch_image(url: str, depth: int = 0) -> Optional[bytes]:
    if depth > _MAX_REDIRECTS or not is_public_url(url):
        return None
    _throttle()
    try:
        with httpx.Client(headers=_UA, timeout=_TIMEOUT,
                          follow_redirects=False) as c:
            resp = c.get(url)
            if resp.is_redirect:
                nxt = urljoin(url, resp.headers.get("location", ""))
                resp.close()
                return fetch_image(nxt, depth + 1)
            if resp.status_code != 200 or len(resp.content) > _MAX_IMG_BYTES:
                return None
            return resp.content
    except Exception:
        return None
