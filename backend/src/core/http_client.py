"""HTTP 访问策略（铁律一的唯一归属地）。

所有对 ``webtoons.com`` 的请求——目录页、观看页、图片直链——都必须携带
``Referer: https://www.webtoons.com/``，否则会被防盗链拦截。Stage 0 / Stage 1
统一从本模块取客户端与请求头，避免各处各写一份 Referer。

Patch v4.69 起同时支持 Naver Webtoon（``comic.naver.com`` / ``m.comic.naver.com``）
与其图床 ``image-comic.pstatic.net``：这些域名需要 ``Referer: https://m.comic.naver.com/``
与移动端 UA，由 :func:`headers_for_url` 按 URL 派生，调用方无需分支判断。

同时集中管理 ``local://`` 本地导入 URI 的编解码（Stage 0 登记本地目录、
Stage 1 按本地目录导入图片都走这一套）。
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlparse

import httpx

#: WEBTOON 防盗链要求的 Referer（规范第 0 节铁律一）。
DEFAULT_REFERER = "https://www.webtoons.com/"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

DEFAULT_TIMEOUT_S = 30.0

#: 本地目录导入 URI 的 scheme。
LOCAL_SCHEME = "local"

#: Patch v4.69：Naver Webtoon 的 Referer 是移动版站点（移动版为完整 SSR HTML，
#: 桌面版 comic.naver.com 是前端 SPA，直接抓只会拿到空壳）。
NAVER_REFERER = "https://m.comic.naver.com/"

#: Patch v4.69：Naver 移动版要求移动端 UA 才稳定返回完整 SSR HTML。
NAVER_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1"
)

#: Patch v4.69：Naver 漫画站点与图床的域名后缀（不带前导点）。
_NAVER_HOST_SUFFIXES = (
    "comic.naver.com",
    "image-comic.pstatic.net",
    "shared-comic.pstatic.net",
)


def is_naver_url(url: str) -> bool:
    """判断 URL 是否属于 Naver Webtoon 站点或 Naver 漫画图床。"""
    host = (urlparse(url).hostname or "").lower()
    if not host:
        return False
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in _NAVER_HOST_SUFFIXES)


def referer_for_url(url: str) -> str:
    """按域名返回 Referer：Naver 域名用移动版站点，其余沿用 WEBTOON 默认值。"""
    return NAVER_REFERER if is_naver_url(url) else DEFAULT_REFERER


def user_agent_for_url(url: str) -> str:
    """按域名返回 UA：Naver 用移动端 Safari UA，其余沿用默认桌面 UA。"""
    return NAVER_USER_AGENT if is_naver_url(url) else DEFAULT_USER_AGENT


def headers_for_url(url: str) -> dict[str, str]:
    """按域名派生单次请求要覆写的请求头。

    只有 Naver 域名才返回 ``Referer`` / ``User-Agent``（移动版站点与图床都需要），
    其余域名返回空字典——调用方不必区分，直接 ``client.get(url, headers=...)``。
    """
    if not is_naver_url(url):
        return {}
    return {"Referer": referer_for_url(url), "User-Agent": user_agent_for_url(url)}


def build_client(
    *,
    referer: str | None = DEFAULT_REFERER,
    timeout: float = DEFAULT_TIMEOUT_S,
    http2: bool = False,
    headers: dict[str, str] | None = None,
    target_url: str | None = None,
) -> httpx.AsyncClient:
    """创建携带 ``Referer`` 的异步 HTTP 客户端。

    ``referer=None`` 时不注入 ``Referer`` 头（百炼等非 WEBTOON 接口使用）。
    ``http2=True`` 需要额外安装 ``h2`` 包，否则 httpx 会抛 ``ImportError``；
    默认关闭以免引入未声明的依赖。

    ``target_url`` 缺省时行为与旧版完全一致；传入 Naver 站点 URL 时，自动把
    ``Referer`` / ``User-Agent`` 换成 Naver 移动版的那一套（显式传入的
    ``referer`` / ``headers`` 仍然优先）。
    """
    merged: dict[str, str] = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "*/*",
    }
    if referer:
        merged["Referer"] = referer
    if target_url:
        if referer == DEFAULT_REFERER:
            merged["Referer"] = referer_for_url(target_url)
        merged["User-Agent"] = user_agent_for_url(target_url)
    if headers:
        merged.update(headers)
    return httpx.AsyncClient(
        headers=merged,
        timeout=timeout,
        follow_redirects=True,
        http2=http2,
    )


def is_local_url(url: str) -> bool:
    """判断是否为 ``local://`` 本地导入 URI。"""
    return urlparse(url).scheme == LOCAL_SCHEME


def make_local_url(path: str | Path) -> str:
    """把本地目录路径编码成 ``local://`` URI（绝对路径）。"""
    resolved = Path(path).expanduser().resolve()
    return f"{LOCAL_SCHEME}://{resolved.as_posix()}"


def local_path_from_url(url: str) -> Path:
    """把 ``local://`` URI 解码回本地绝对路径。"""
    parsed = urlparse(url)
    if parsed.scheme != LOCAL_SCHEME:
        raise ValueError(f"不是 local:// URI：{url!r}")
    raw = parsed.path or ""
    if parsed.netloc:
        raw = f"/{parsed.netloc}{raw}"
    return Path(raw)
