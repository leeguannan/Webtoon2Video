"""PATCH v4.69：Naver Webtoon 原生抓取 + 全韩语/外语漫画识图直译护栏。

全部用例离线运行（HTML 为手写结构片段，HTTP 走 respx mock），不发起真实外网请求。
"""

from __future__ import annotations

import io
import logging
from pathlib import Path

import httpx
import pytest
from PIL import Image

from core.http_client import (
    DEFAULT_REFERER,
    DEFAULT_USER_AGENT,
    NAVER_REFERER,
    build_client,
    headers_for_url,
    is_naver_url,
    referer_for_url,
    user_agent_for_url,
)
from core.schemas import EpisodeCatalogItem, PanelVisionInfo
from stages.s0_catalog import (
    CatalogParser,
    fetch_series_catalog,
    normalize_catalog_url,
    series_id_from_url,
    series_title_from_url,
)
from stages.s1_crawler import crawl_episode, is_non_comic_static_url, parse_image_urls
from stages.s3_vision import (
    contains_hangul,
    panel_untranslated_hangul_fields,
    warn_untranslated_hangul,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROMPTS_DIR = BACKEND_DIR / "prompts"

DESKTOP_LIST = "https://comic.naver.com/webtoon/list?titleId=812381"
DESKTOP_DETAIL = "https://comic.naver.com/webtoon/detail?titleId=812381&no=1"
MOBILE_LIST = "https://m.comic.naver.com/webtoon/list?titleId=812381"
MOBILE_VIEWER = "https://m.comic.naver.com/webtoon/detail?titleId=812381&no=1"
NORMALIZED = "https://m.comic.naver.com/webtoon/list?titleId=812381&sortOrder=ASC"
PAGE2 = "https://m.comic.naver.com/webtoon/list?titleId=812381&sortOrder=ASC&page=2"

NAVER_BOILERPLATE = """
<div id="toonLayer">
  <img data-src="https://image-comic.pstatic.net/static/agerate/age_15_white.jpg">
  <img data-src="https://image-comic.pstatic.net/mobilewebimg/812381/1/aaa_001.jpg">
  <img data-src="https://image-comic.pstatic.net/mobilewebimg/812381/1/aaa_002.jpg">
</div>
"""

NAVER_LIST_HTML = f"""
<!doctype html>
<html><head>
  <meta property="og:title" content="귀비나리" />
  <title>귀비나리 :: 네이버웹툰</title>
</head><body>
  <ul class="section_episode_list">
    <li class="item" data-no="1">
      <a href="/webtoon/detail?titleId=812381&amp;no=1" class="link">
        <div class="title"><span class="name">1화 구비나리</span></div>
        <div class="date">2024.03.01</div>
      </a>
    </li>
    <li class="item" data-no="2">
      <a href="/webtoon/detail?titleId=812381&amp;no=2" class="link">
        <div class="title"><span class="name">2화</span></div>
        <div class="date">2024.03.08</div>
      </a>
    </li>
    <li class="item lock" data-no="3">
      <a href="#" class="link"><div class="title"><span class="name">3화 미리보기</span></div></a>
    </li>
  </ul>
  <div class="paging_type2"><a href="{PAGE2}" class="btn_next">다음</a></div>
  {NAVER_BOILERPLATE}
</body></html>
"""

NAVER_PAGE2_HTML = """
<!doctype html>
<html><head><title>귀비나리 :: 네이버웹툰</title></head><body>
  <ul class="section_episode_list">
    <li class="item" data-no="4">
      <a href="/webtoon/detail?titleId=812381&amp;no=4" class="link">
        <div class="title"><span class="name">4화</span></div>
        <div class="date">2024.03.15</div>
      </a>
    </li>
  </ul>
  <div class="paging_type2"><a href="#" class="btn_next disabled">다음</a></div>
</body></html>
"""


def png_bytes(color: tuple[int, int, int] = (255, 0, 0)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# --------------------------------------------------------------------------
# 改动一：域名识别与请求头派生
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "https://comic.naver.com/webtoon/list?titleId=812381",
        "https://m.comic.naver.com/webtoon/detail?titleId=812381&no=1",
        "https://today.comic.naver.com/",
        "https://image-comic.pstatic.net/mobilewebimg/812381/1/a_001.jpg",
        "https://shared-comic.pstatic.net/thumb/1.jpg",
    ],
)
def test_is_naver_url_true(url: str) -> None:
    assert is_naver_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "https://www.webtoons.com/en/fantasy/test-comic/list?title_no=95",
        "https://cdn.example.com/panel_001.png",
        "local:///tmp/comic",
        "",
        "https://notnaver.example.com/x",
    ],
)
def test_is_naver_url_false(url: str) -> None:
    assert is_naver_url(url) is False


def test_headers_for_url_naver_and_webtoon() -> None:
    headers = headers_for_url(MOBILE_VIEWER)
    assert headers["Referer"] == "https://m.comic.naver.com/"
    assert headers["User-Agent"] != DEFAULT_USER_AGENT
    assert "iPhone" in headers["User-Agent"]

    assert headers_for_url("https://www.webtoons.com/en/x/list?title_no=1") == {}
    assert referer_for_url(MOBILE_LIST) == NAVER_REFERER
    assert referer_for_url("https://www.webtoons.com/") == DEFAULT_REFERER
    assert user_agent_for_url(MOBILE_LIST) != DEFAULT_USER_AGENT
    assert user_agent_for_url("https://www.webtoons.com/") == DEFAULT_USER_AGENT


@pytest.mark.anyio
async def test_build_client_target_url_switches_naver_headers(respx_mock) -> None:
    respx_mock.get(MOBILE_LIST).mock(return_value=httpx.Response(200, text="ok"))
    async with build_client(target_url=MOBILE_LIST) as client:
        await client.get(MOBILE_LIST)
    call = respx_mock.calls[-1]
    assert call.request.headers["referer"] == NAVER_REFERER
    assert call.request.headers["user-agent"] != DEFAULT_USER_AGENT


@pytest.mark.anyio
async def test_build_client_default_behaviour_unchanged(respx_mock) -> None:
    url = "https://www.webtoons.com/en/fantasy/test-comic/list?title_no=95"
    respx_mock.get(url).mock(return_value=httpx.Response(200, text="ok"))
    async with build_client() as client:
        await client.get(url)
    call = respx_mock.calls[-1]
    assert call.request.headers["referer"] == "https://www.webtoons.com/"
    assert call.request.headers["user-agent"] == DEFAULT_USER_AGENT


# --------------------------------------------------------------------------
# 改动二：URL 归一化与 series_id
# --------------------------------------------------------------------------
@pytest.mark.parametrize("url", [DESKTOP_LIST, DESKTOP_DETAIL, MOBILE_LIST, MOBILE_VIEWER])
def test_normalize_catalog_url(url: str) -> None:
    assert normalize_catalog_url(url) == NORMALIZED


def test_normalize_catalog_url_keeps_non_naver_urls() -> None:
    webtoon = "https://www.webtoons.com/en/fantasy/test-comic/list?title_no=95"
    assert normalize_catalog_url(webtoon) == webtoon
    assert normalize_catalog_url("local:///tmp/comic") == "local:///tmp/comic"
    assert normalize_catalog_url("") == ""


def test_series_id_and_title_for_naver() -> None:
    assert series_id_from_url(DESKTOP_DETAIL) == "nv_812381"
    assert series_id_from_url(MOBILE_LIST) == "nv_812381"
    assert series_title_from_url(MOBILE_LIST) == "Naver Webtoon 812381"
    # 既有 webtoons.com 行为不变
    assert series_id_from_url("https://www.webtoons.com/en/fantasy/x/list?title_no=95") == "wt_95"
    assert (
        series_title_from_url("https://www.webtoons.com/en/fantasy/tower-of-god/list")
        == "Tower Of God"
    )
    # Naver 移动版观看页不再退化成 wt_detail
    assert series_id_from_url("https://m.comic.naver.com/webtoon/detail?titleId=812381&no=12") == (
        "nv_812381"
    )


# --------------------------------------------------------------------------
# 改动二：目录解析
# --------------------------------------------------------------------------
def test_parse_naver_series_title() -> None:
    assert CatalogParser.parse_series_title(NAVER_LIST_HTML) == "귀비나리"
    title_only = "<html><head><title>귀비나리 :: 네이버웹툰</title></head><body></body></html>"
    assert CatalogParser.parse_series_title(title_only) == "귀비나리"


def test_parse_naver_episodes() -> None:
    items = CatalogParser.parse_episodes(NAVER_LIST_HTML, list_url=NORMALIZED, series_id="nv_812381")
    assert [item.episode_no for item in items] == [1, 2, 3]
    first = items[0]
    assert first.episode_id == "nv_812381_ep_001"
    assert first.title == "1화 구비나리"
    assert first.publish_date == "2024.03.01"
    assert first.viewer_url == (
        "https://m.comic.naver.com/webtoon/detail?titleId=812381&no=1"
    )
    assert first.is_locked is False


def test_parse_naver_locked_episode_has_empty_viewer_url() -> None:
    items = CatalogParser.parse_episodes(NAVER_LIST_HTML, list_url=NORMALIZED, series_id="nv_812381")
    locked = items[2]
    assert locked.is_locked is True
    # 「#」绝不能被 urljoin 拼成目录页自身地址
    assert locked.viewer_url == ""


def test_parse_page_urls_merges_paging_type2_next() -> None:
    urls = CatalogParser.parse_page_urls(NAVER_LIST_HTML, NORMALIZED)
    assert urls == [PAGE2]
    # 末页的 disabled 按钮不得再被当成下一页
    assert CatalogParser.parse_page_urls(NAVER_PAGE2_HTML, PAGE2) == []


def test_parse_next_page_url_handles_btn_next_and_disabled() -> None:
    assert CatalogParser.parse_next_page_url(NAVER_LIST_HTML, NORMALIZED) == PAGE2
    assert CatalogParser.parse_next_page_url(NAVER_PAGE2_HTML, PAGE2) is None


@pytest.mark.anyio
async def test_fetch_series_catalog_naver_paginates_and_sets_headers(respx_mock) -> None:
    respx_mock.get(NORMALIZED).mock(return_value=httpx.Response(200, text=NAVER_LIST_HTML))
    respx_mock.get(PAGE2).mock(return_value=httpx.Response(200, text=NAVER_PAGE2_HTML))

    async with build_client() as client:
        catalog = await fetch_series_catalog(client, DESKTOP_DETAIL)

    assert catalog.series_id == "nv_812381"
    assert catalog.series_title == "귀비나리"
    assert catalog.list_url == NORMALIZED
    assert [item.episode_no for item in catalog.episodes] == [1, 2, 3, 4]
    assert catalog.episodes[2].is_locked is True
    assert catalog.episodes[2].viewer_url == ""
    assert respx_mock.calls
    for call in respx_mock.calls:
        assert call.request.headers["referer"] == NAVER_REFERER


# --------------------------------------------------------------------------
# 改动三：观看页抓图
# --------------------------------------------------------------------------
def test_parse_image_urls_from_naver_toon_layer() -> None:
    urls = parse_image_urls(f"<html><body>{NAVER_BOILERPLATE}</body></html>")
    assert urls == [
        "https://image-comic.pstatic.net/mobilewebimg/812381/1/aaa_001.jpg",
        "https://image-comic.pstatic.net/mobilewebimg/812381/1/aaa_002.jpg",
    ]


def test_non_comic_static_filter_only_for_naver() -> None:
    assert is_non_comic_static_url(
        "https://image-comic.pstatic.net/static/agerate/age_15_white.jpg"
    )
    assert not is_non_comic_static_url(
        "https://image-comic.pstatic.net/mobilewebimg/812381/1/aaa_001.jpg"
    )
    # 非 Naver 图床不受影响（既有 webtoons.com 行为不变）
    assert not is_non_comic_static_url("https://cdn.example.com/static/agerate/age_15_white.jpg")


@pytest.mark.anyio
async def test_crawl_locked_episode_makes_no_request(respx_mock, tmp_path) -> None:
    route = respx_mock.route().mock(return_value=httpx.Response(200, text="never"))
    async with build_client() as client:
        result = await crawl_episode(
            client,
            EpisodeCatalogItem(
                episode_no=3,
                episode_id="nv_812381_ep_003",
                title="3화",
                viewer_url="",
                is_locked=True,
            ),
            tmp_path,
        )
    assert result.ok is False
    assert result.saved == []
    assert "付费/锁定章节" in result.failures[0]["error"]
    assert not route.called


@pytest.mark.anyio
async def test_crawl_episode_naver_sends_referer(respx_mock, tmp_path) -> None:
    image_1 = "https://image-comic.pstatic.net/mobilewebimg/812381/1/aaa_001.jpg"
    image_2 = "https://image-comic.pstatic.net/mobilewebimg/812381/1/aaa_002.jpg"
    respx_mock.get(MOBILE_VIEWER).mock(return_value=httpx.Response(200, text=NAVER_LIST_HTML))
    respx_mock.get(image_1).mock(return_value=httpx.Response(200, content=png_bytes((1, 2, 3))))
    respx_mock.get(image_2).mock(return_value=httpx.Response(200, content=png_bytes((4, 5, 6))))

    async with build_client() as client:
        result = await crawl_episode(
            client,
            EpisodeCatalogItem(
                episode_no=1,
                episode_id="nv_812381_ep_001",
                title="1화",
                viewer_url=MOBILE_VIEWER,
            ),
            tmp_path,
        )

    assert result.ok is True
    assert [path.name for path in sorted(result.saved)] == ["001.png", "002.png"]
    # 分级提示图不得落盘
    assert all("agerate" not in path.name for path in result.saved)
    assert respx_mock.calls
    for call in respx_mock.calls:
        assert call.request.headers["referer"] == NAVER_REFERER
        assert call.request.headers["user-agent"] != DEFAULT_USER_AGENT


# --------------------------------------------------------------------------
# 改动四：韩文残留检测 + prompt 约束
# --------------------------------------------------------------------------
def test_contains_hangul() -> None:
    assert contains_hangul("귀비나리") is True
    assert contains_hangul("안녕하세요") is True
    assert contains_hangul("ㄱ") is True
    assert contains_hangul("简体中文") is False
    assert contains_hangul("日本語テキスト") is False
    assert contains_hangul("") is False


def test_panel_untranslated_hangul_fields() -> None:
    panel = PanelVisionInfo(
        panel_id="p_007",
        scene_summary="귀비나리 앞에 선다",
        dialogues=[
            {"speaker_guess": "귀비", "text": "안녕", "emotion": "calm"},
            {"speaker_guess": "旁白", "text": "夜风很冷", "emotion": "calm"},
        ],
        sfx_list=["咚", "쿵"],
    )
    fields = panel_untranslated_hangul_fields(panel)
    assert "scene_summary" in fields
    assert "dialogues[0].text" in fields
    assert "dialogues[0].speaker_guess" in fields
    assert "sfx_list[1]" in fields
    assert "dialogues[1].text" not in fields


def test_panel_untranslated_hangul_fields_clean_panel() -> None:
    panel = PanelVisionInfo(
        panel_id="p_008",
        scene_summary="病房内，少女攥紧拳头盯着门口",
        dialogues=[{"speaker_guess": "少女", "text": "是谁", "emotion": "tense"}],
        sfx_list=["咚"],
    )
    assert panel_untranslated_hangul_fields(panel) == []


def test_warn_untranslated_hangul_logs_without_raising(caplog) -> None:
    panel = PanelVisionInfo(
        panel_id="p_009",
        scene_summary="안녕",
        dialogues=[],
        sfx_list=[],
    )
    with caplog.at_level(logging.WARNING):
        flagged = warn_untranslated_hangul([panel])
    assert flagged == [("p_009", "scene_summary")]
    assert any("p_009" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("filename", ["vision_extract.md", "vision_extract_batch.md"])
def test_vision_prompts_carry_kr_translation_rules(filename: str) -> None:
    text = (PROMPTS_DIR / filename).read_text(encoding="utf-8")
    for keyword in (
        "外语原版漫画",
        "零外文残留",
        "外文拟声词本地化",
        "角色译名与专有名词锁定",
        "谚文",
        "네이버웹툰",
        "NAVER WEBTOON",
        "15세 이상",
        "copyright_notice",
        "promo_banner",
        "is_transition_blank",
    ):
        assert keyword in text, f"{filename} 缺少关键约束 {keyword}"
    # 原有简体规则与既有断言不能丢
    assert "简体中文" in text
    assert "轉寫" not in text
    assert "這裡" in text
