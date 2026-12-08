"""PATCH v4.64 —— MiniMax 普通话 58 音色补齐 + 账户克隆音色同步。

覆盖四组契约（全部离线，绝不联网）：

1. **静态目录不变量**：条数、ID 唯一、必填字段、分组互斥且并集等于全集、
   童声 ``age_group``、默认音色在列且保持不变；
2. **普通话判定**：``Chinese (Mandarin)_*`` 收录，外语 / 粤语 / 英文彩蛋排除；
3. **动态同步与降级**：mock ``fetch_minimax_account_voices`` 验证同步接口能把
   克隆音色合并进 ``GET /api/tts/voices`` 与作品配音面板；剔除外语音色；
   未同步时默认接口保持离线确定性；API Key 缺失 / 网络异常时 ``degraded=True``
   且不抛 500；
4. **样例覆盖**：``manifest.json`` 覆盖全量静态音色且 ``.wav`` 可读；
5. **收口契约**：``base_resp.status_code`` 校验（HTTP 200 里的错误码）、
   同步结果的降级保留与工作区持久化、坏缓存文件容错。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

import web.server as server_module
import web.routes.tts_media as tts_media_route
from core.config import AppConfig, WorkspaceConfig
from providers import tts_minimax
from providers.tts_minimax import (
    DEFAULT_VOICE,
    MINIMAX_FEMALE_VOICE_IDS,
    MINIMAX_MALE_VOICE_IDS,
    MINIMAX_NARRATOR_VOICE_IDS,
    MINIMAX_VOICES,
    MINIMAX_VOICE_IDS,
    fetch_minimax_account_voices,
    fetch_minimax_voices,
    is_mandarin_system_voice,
)
from web.server import create_app

#: 2026-12-08 真机 ``POST /v1/get_voice`` 核准的中文普通话系统音色总数。
EXPECTED_MANDARIN_VOICES = 58

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "assets" / "voice_samples" / "minimax"
GET_VOICE_URL = "https://api.minimaxi.com/v1/get_voice"

#: 默认旁白音色（Patch v3.4 起固定为电台男主播）。
NARRATOR_VOICE = DEFAULT_VOICE


@pytest.fixture(autouse=True)
def _reset_synced_voices() -> Any:
    """每个用例前后都清空进程内同步缓存，避免用例互相污染。"""
    server_module.clear_synced_minimax_voices()
    yield
    server_module.clear_synced_minimax_voices()


def asyncio_run(coro: Any) -> Any:
    """跑一个协程（仓库没装 pytest-asyncio，异步用例统一走这里）。"""
    return asyncio.run(coro)


def _register_series(workspace: Path) -> str:
    """登记一个本地作品（走 Stage 0 的导入 + 注册流程）。"""
    from PIL import Image

    from stages import s0_catalog

    source = workspace / "src" / "ep_001"
    source.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (400, 600), (40, 80, 120)).save(source / "001.png")
    catalog = s0_catalog.import_local_catalog(workspace / "src")
    s0_catalog.CatalogRegistry(workspace).register(catalog)
    return catalog.series_id


# --------------------------------------------------------------------------
# 1. 静态目录不变量
# --------------------------------------------------------------------------
def test_static_catalog_covers_all_mandarin_voices() -> None:
    """静态目录 = 真机核准的 58 条中文普通话系统音色。"""
    assert len(MINIMAX_VOICES) == EXPECTED_MANDARIN_VOICES
    assert len(MINIMAX_VOICE_IDS) == EXPECTED_MANDARIN_VOICES


def test_static_catalog_ids_are_unique_and_complete() -> None:
    """ID 唯一，且五必填字段齐全非空。"""
    ids = [str(item["id"]) for item in MINIMAX_VOICES]
    assert len(ids) == len(set(ids))
    for item in MINIMAX_VOICES:
        for field in ("id", "name", "gender", "style", "recommended_for"):
            assert str(item[field]).strip(), f"{item.get('id')} 缺字段 {field}"
        assert item["gender"] in {"male", "female"}


def test_static_catalog_display_names_are_unique() -> None:
    """中文音色名两两不同（下拉里不能出现两个同名条目）。

    v4.64 补 30 条时曾与既有 ``female-tianmei``（甜美女声）撞名，
    把新增的 ``Chinese (Mandarin)_Sweet_Lady`` 改成「甜美淑女」区分。
    """
    names = [str(item["name"]) for item in MINIMAX_VOICES]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == []


def test_static_catalog_gender_groups_partition_catalog() -> None:
    """旁白 / 男声 / 女声三组两两互斥，并集严格等于全集。"""
    narrator = set(MINIMAX_NARRATOR_VOICE_IDS)
    male = set(MINIMAX_MALE_VOICE_IDS)
    female = set(MINIMAX_FEMALE_VOICE_IDS)
    every = set(MINIMAX_VOICE_IDS)

    assert not (narrator & male)
    assert not (narrator & female)
    assert not (male & female)
    assert narrator | male | female == every
    assert len(narrator) + len(male) + len(female) == len(every)


def test_static_catalog_defaults_unchanged() -> None:
    """默认模型音色与旁白音色的历史口径一字不改（向后兼容红线）。"""
    assert DEFAULT_VOICE == "Chinese (Mandarin)_Radio_Host"
    assert DEFAULT_VOICE == NARRATOR_VOICE
    assert DEFAULT_VOICE in set(MINIMAX_VOICE_IDS)


@pytest.mark.parametrize(
    ("voice_id", "gender"),
    [
        ("clever_boy", "male"),
        ("cute_boy", "male"),
        ("cartoon_pig", "male"),
        ("lovely_girl", "female"),
    ],
)
def test_child_voice_age_group_marked(voice_id: str, gender: str) -> None:
    """四条童声标 ``age_group="child"`` 且性别与官方定位一致。"""
    item = next(item for item in MINIMAX_VOICES if item["id"] == voice_id)
    assert item["age_group"] == "child"
    assert item["gender"] == gender


def test_adult_voices_default_age_group() -> None:
    """不含 ``age_group`` 的条目一律回退 adult（由载荷层补默认值）。"""
    child_ids = {item["id"] for item in MINIMAX_VOICES if item.get("age_group") == "child"}
    adults = [item for item in MINIMAX_VOICES if item["id"] not in child_ids]
    assert adults, "应该存在成年音色"
    assert all("age_group" not in item for item in adults)


# --------------------------------------------------------------------------
# 2. 普通话判定（排除外语 / 粤语 / 英文彩蛋）
# --------------------------------------------------------------------------
def test_mandarin_prefix_is_always_mandarin() -> None:
    """``Chinese (Mandarin)_*`` 无条件算普通话。"""
    assert is_mandarin_system_voice("Chinese (Mandarin)_Radio_Host")
    assert is_mandarin_system_voice("Chinese (Mandarin)_Kind-hearted_Antie")


@pytest.mark.parametrize(
    "voice_id",
    [
        "Cantonese_ProfessionalHost（F)",
        "English_Graceful_Lady",
        "English_radiant_girl",
        "Japanese_IntellectualSenior",
        "Korean_SweetGirl",
        "Spanish_SereneWoman",
        "Portuguese_ThoughtfulLady",
        "greek_male_1a_v1",
        "Santa_Claus",
        "Rudolph",
        "Grinch",
        "Arnold",
    ],
)
def test_foreign_and_easter_egg_voices_excluded(voice_id: str) -> None:
    """外语、粤语与英文节日彩蛋都不进中文漫剧候选池。"""
    assert not is_mandarin_system_voice(voice_id)


def test_pinyin_style_mandarin_included() -> None:
    """无语言前缀的中文拼音系音色仍属普通话（含中英混写的 ``Robot_Armor``）。"""
    for voice_id in ("male-qn-daxuesheng-jingpin", "bingjiao_didi", "Robot_Armor"):
        assert is_mandarin_system_voice(voice_id), voice_id


def test_empty_voice_id_rejected() -> None:
    """空串 / 纯空白不算任何音色。"""
    assert not is_mandarin_system_voice("")
    assert not is_mandarin_system_voice("   ")


def test_every_static_voice_passes_mandarin_filter() -> None:
    """静态目录里的每一条都必须过普通话判定（否则就是混进了外语）。"""
    offenders = [vid for vid in MINIMAX_VOICE_IDS if not is_mandarin_system_voice(vid)]
    assert offenders == []


# --------------------------------------------------------------------------
# 3. 账户同步 / 降级
# --------------------------------------------------------------------------
def _get_voice_payload(*system_voices: dict[str, str]) -> dict[str, Any]:
    """构造 ``POST /v1/get_voice`` 的成功响应体。"""
    return {
        "system_voice": list(system_voices),
        "voice_cloning": [],
        "voice_generation": [],
        "base_resp": {"status_code": 0, "status_msg": "success"},
    }


def test_sync_endpoint_requires_no_api_key_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未配置 API Key 时 ``degraded=True`` 且保留静态目录，绝不 500。"""
    from core.config import ConfigError

    def _raise(*args: Any, **kwargs: Any) -> str:
        raise ConfigError("MINIMAX_API_KEY 未配置")

    monkeypatch.setattr(tts_minimax, "resolve_minimax_api_key_with_env_file", _raise)
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    with TestClient(create_app(config)) as client:
        response = client.post("/api/tts/voices/sync")

    assert response.status_code == 200
    payload = response.json()
    assert payload["degraded"] is True
    assert "未配置" in payload["reason"]
    assert payload["synced_count"] == 0
    assert len(payload["minimax_voices"]) == EXPECTED_MANDARIN_VOICES


def test_sync_endpoint_survives_network_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """网络异常时同样降级返回，不抛 500。"""
    monkeypatch.setattr(tts_minimax, "resolve_minimax_api_key_with_env_file", lambda *a, **k: "sk-test")

    async def _boom(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], str]:
        return [], "MiniMax get_voice 请求失败：boom"

    monkeypatch.setattr(tts_minimax, "fetch_minimax_account_voices", _boom)
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    with TestClient(create_app(config)) as client:
        response = client.post("/api/tts/voices/sync")

    assert response.status_code == 200
    payload = response.json()
    assert payload["degraded"] is True
    assert "boom" in payload["reason"]
    assert len(payload["minimax_voices"]) == EXPECTED_MANDARIN_VOICES


def test_sync_merges_cloned_voice_into_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """克隆音色经同步后出现在 ``/api/tts/voices`` 与作品配音面板。"""
    series_id = _register_series(tmp_path)
    monkeypatch.setattr(tts_minimax, "resolve_minimax_api_key_with_env_file", lambda *a, **k: "sk-test")

    async def _fake(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], str]:
        return [
            {
                "id": "my_clone_464",
                "name": "我的克隆音色",
                "gender": "unknown",
                "style": "温柔女声",
                "recommended_for": "女主角专属",
                "category": "cloned",
                "is_cloned": True,
            }
        ], ""

    monkeypatch.setattr(tts_minimax, "fetch_minimax_account_voices", _fake)

    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    with TestClient(create_app(config)) as client:
        sync_payload = client.post("/api/tts/voices/sync").json()
        voices_payload = client.get("/api/tts/voices").json()
        series_payload = client.get(f"/api/series/{series_id}/tts-config").json()

    assert sync_payload["degraded"] is False
    assert sync_payload["cloned_count"] == 1
    assert sync_payload["synced_count"] == 1

    for payload in (sync_payload["minimax_voices"], voices_payload["minimax_voices"], series_payload["minimax_voices"]):
        by_id = {item["voice_id"]: item for item in payload}
        assert "my_clone_464" in by_id
        cloned = by_id["my_clone_464"]
        assert cloned["category"] == "cloned"
        assert cloned["is_cloned"] is True
        assert cloned["sample_ready"] is False  # 无本地样例只禁用试听，不报错
        assert len(payload) == EXPECTED_MANDARIN_VOICES + 1


def test_sync_skips_foreign_system_voices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同步时把外语 / 粤语系统音色挡在中文候选池外。"""
    monkeypatch.setattr(tts_minimax, "resolve_minimax_api_key_with_env_file", lambda *a, **k: "sk-test")

    async def _fake(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], str]:
        return [
            {
                "id": "English_Graceful_Lady",
                "name": "Graceful Lady",
                "gender": "female",
                "style": "graceful",
                "recommended_for": "english",
                "category": "system",
            },
            {
                "id": "Chinese (Mandarin)_Brand_New_Voice",
                "name": "全新普通话",
                "gender": "male",
                "style": "清亮",
                "recommended_for": "少年",
                "category": "system",
            },
        ], ""

    monkeypatch.setattr(tts_minimax, "fetch_minimax_account_voices", _fake)

    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    with TestClient(create_app(config)) as client:
        payload = client.post("/api/tts/voices/sync").json()

    assert payload["extra_system_count"] == 1
    ids = {item["voice_id"] for item in payload["minimax_voices"]}
    assert "Chinese (Mandarin)_Brand_New_Voice" in ids
    assert "English_Graceful_Lady" not in ids


def test_static_metadata_wins_over_synced_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同步条目不得覆盖静态目录的元数据（静态永远权威）。"""
    monkeypatch.setattr(tts_minimax, "resolve_minimax_api_key_with_env_file", lambda *a, **k: "sk-test")

    async def _fake(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], str]:
        return [
            {
                "id": DEFAULT_VOICE,
                "name": "被劫持的名字",
                "gender": "female",
                "style": "hacked",
                "recommended_for": "hacked",
                "category": "cloned",
                "is_cloned": True,
            }
        ], ""

    monkeypatch.setattr(tts_minimax, "fetch_minimax_account_voices", _fake)

    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    with TestClient(create_app(config)) as client:
        payload = client.post("/api/tts/voices/sync").json()

    by_id = {item["voice_id"]: item for item in payload["minimax_voices"]}
    entry = by_id[DEFAULT_VOICE]
    assert entry["display_name"] == next(
        item["name"] for item in MINIMAX_VOICES if item["id"] == DEFAULT_VOICE
    )
    assert entry["is_cloned"] is False
    assert payload["synced_count"] == 0  # 已在静态目录，不重复缓存


def test_get_voices_is_offline_deterministic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """常规 GET 不发起任何外网请求（同步接口是唯一联网入口）。"""
    called = False

    async def _must_not_be_called(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], str]:
        nonlocal called
        called = True
        return [], ""

    monkeypatch.setattr(tts_minimax, "fetch_minimax_account_voices", _must_not_be_called)
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    with TestClient(create_app(config)) as client:
        first = client.get("/api/tts/voices").json()
        second = client.get("/api/tts/voices").json()

    assert called is False
    assert first == second


def test_synced_voices_are_cleared_by_helper(tmp_path: Path) -> None:
    """``clear_synced_minimax_voices`` 能彻底清空动态缓存。"""
    server_module.update_synced_minimax_voices(
        [
            {
                "id": "temp_clone",
                "name": "临时",
                "gender": "male",
                "style": "x",
                "recommended_for": "x",
                "category": "cloned",
                "is_cloned": True,
            }
        ]
    )
    assert {i["voice_id"] for i in server_module.minimax_voice_options_payload()} >= {"temp_clone"}
    server_module.clear_synced_minimax_voices()
    ids = {i["voice_id"] for i in server_module.minimax_voice_options_payload()}
    assert "temp_clone" not in ids


def test_update_synced_voices_ignores_blank_and_duplicate_ids() -> None:
    """写入缓存时丢弃空 ID、重复 ID 与静态已收录 ID。"""
    static_id = DEFAULT_VOICE

    def _voice(vid: str, category: str = "cloned") -> dict[str, Any]:
        return {
            "id": vid,
            "name": vid or "空",
            "gender": "male",
            "style": "x",
            "recommended_for": "x",
            "category": category,
            "is_cloned": category == "cloned",
        }

    kept = server_module.update_synced_minimax_voices(
        [_voice(""), _voice("dup"), _voice("dup"), _voice(static_id), _voice("ok")]
    )
    ids = [item["id"] for item in kept]
    assert ids == ["dup", "ok"]


# --------------------------------------------------------------------------
# 4. 真机 get_voice 解析（respx mock，不联网）
# --------------------------------------------------------------------------
@respx.mock
def test_fetch_account_voices_reports_success_reason() -> None:
    """成功拉取时 ``reason`` 为空串，且系统音色被解析成条目。"""
    respx.post(GET_VOICE_URL).mock(
        return_value=httpx.Response(
            200,
            json=_get_voice_payload(
                {"voice_id": "Chinese (Mandarin)_Radio_Host", "voice_name": "电台男主播"},
                {"voice_id": "male-qn-daxuesheng-jingpin", "voice_name": "精品大学生"},
            ),
        )
    )
    voices, reason = asyncio_run(
        fetch_minimax_account_voices(api_key="sk-test")
    )
    assert reason == ""
    ids = {str(item["id"]) for item in voices}
    assert {"Chinese (Mandarin)_Radio_Host", "male-qn-daxuesheng-jingpin"} <= ids


@respx.mock
def test_fetch_account_voices_reports_http_error_reason() -> None:
    """HTTP 非 200 时给出可读原因，并降级回静态目录。"""
    respx.post(GET_VOICE_URL).mock(return_value=httpx.Response(503, text="nope"))
    voices, reason = asyncio_run(
        fetch_minimax_account_voices(api_key="sk-test")
    )
    assert "503" in reason
    assert len(voices) == EXPECTED_MANDARIN_VOICES


@respx.mock
def test_fetch_account_voices_reports_transport_error_reason() -> None:
    """连接异常时给出「请求失败」原因。"""
    respx.post(GET_VOICE_URL).mock(side_effect=httpx.ConnectError("boom"))
    voices, reason = asyncio_run(
        fetch_minimax_account_voices(api_key="sk-test")
    )
    assert "请求失败" in reason
    assert len(voices) == EXPECTED_MANDARIN_VOICES


def test_fetch_account_voices_without_key_degrades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无 API Key 时直接降级，不发起请求（必须离线，绝不读本机 .env）。"""
    from core.config import ConfigError

    def _raise(*args: Any, **kwargs: Any) -> str:
        raise ConfigError("MINIMAX_API_KEY 未配置")

    monkeypatch.setattr(tts_minimax, "resolve_minimax_api_key_with_env_file", _raise)
    voices, reason = asyncio_run(fetch_minimax_account_voices())
    assert "未配置" in reason
    assert len(voices) == EXPECTED_MANDARIN_VOICES


# --------------------------------------------------------------------------
# 5. 静态试听样例覆盖
# --------------------------------------------------------------------------
def test_sample_manifest_covers_every_static_voice() -> None:
    """``manifest.json`` 覆盖全量静态音色，且每个 ``.wav`` 真实存在。"""
    manifest = json.loads((SAMPLES_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["provider"] == "minimax"
    voices = manifest["voices"]
    assert set(voices) == set(MINIMAX_VOICE_IDS)

    missing = [
        voice_id
        for voice_id, entry in voices.items()
        if not (SAMPLES_DIR / str(entry["file"])).is_file()
    ]
    assert missing == []


def test_sample_file_is_readable_by_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GET /api/tts/samples/minimax/{voice_id}`` 能读到新补的样例。"""
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    with TestClient(create_app(config)) as client:
        payload = client.get("/api/tts/voices").json()
        ready = [item for item in payload["minimax_voices"] if item["sample_ready"]]
        assert len(ready) == EXPECTED_MANDARIN_VOICES

        voice_id = "clever_boy"  # v4.64 新增的童声
        response = client.get(f"/api/tts/samples/minimax/{quote(voice_id, safe='')}")

    assert response.status_code == 200
    assert response.content[:4] == b"RIFF"
    assert len(response.content) > 1000


def test_sample_manifest_duration_metadata_present() -> None:
    """每条样例都带 ``duration_ms``，且落在合理区间（1s ~ 20s）。"""
    manifest = json.loads((SAMPLES_DIR / "manifest.json").read_text(encoding="utf-8"))
    for voice_id, entry in manifest["voices"].items():
        duration = int(entry["duration_ms"])
        assert 1_000 <= duration <= 20_000, f"{voice_id} 时长异常：{duration}"


def test_tts_media_route_exposes_sync_handler() -> None:
    """路由模块确实导出了同步处理函数（防止被误删）。"""
    assert hasattr(tts_media_route, "sync_tts_voices")


# --------------------------------------------------------------------------
# 6. v4.64 收口：base_resp 状态码校验 / 同步结果持久化
# --------------------------------------------------------------------------
def _get_voice_error_payload(code: int, message: str) -> dict[str, Any]:
    """构造 HTTP 200 但 ``base_resp`` 报错的响应体（MiniMax 的常见形态）。"""
    return {
        "system_voice": [],
        "voice_cloning": [],
        "voice_generation": [],
        "base_resp": {"status_code": code, "status_msg": message},
    }


@pytest.mark.parametrize(
    ("code", "message", "expected_hint"),
    [
        (1004, "authentication failed", "鉴权失败"),
        (1002, "rate limit exceeded(RPM)", "限流"),
        (2049, "invalid group id", "GroupId"),
        (1008, "insufficient balance", "余额不足"),
        (9999, "something odd", "未知错误码"),
    ],
)
@respx.mock
def test_fetch_account_voices_reads_base_resp_code(
    code: int, message: str, expected_hint: str
) -> None:
    """HTTP 200 但 ``base_resp.status_code != 0`` 时，必须给出可读的降级原因。

    这是模块顶部自己写下的约定：「MiniMax 常在 HTTP 200 的 JSON 里返回错误码，
    必须读 ``base_resp.status_code``」——只判 HTTP 状态码会把鉴权失败误报成
    「账户暂无克隆音色」。
    """
    respx.post(GET_VOICE_URL).mock(
        return_value=httpx.Response(200, json=_get_voice_error_payload(code, message))
    )
    voices, reason = asyncio_run(fetch_minimax_account_voices(api_key="sk-test"))

    assert reason, "HTTP 200 但 base_resp 报错必须返回非空 reason"
    assert expected_hint in reason
    assert str(code) in reason
    assert message in reason
    # 降级时回退静态目录，绝不抛异常。
    assert len(voices) == EXPECTED_MANDARIN_VOICES


@respx.mock
def test_fetch_account_voices_rejects_non_dict_payload() -> None:
    """响应不是 JSON 对象时降级，并说明结构异常。"""
    respx.post(GET_VOICE_URL).mock(return_value=httpx.Response(200, json=[1, 2, 3]))
    voices, reason = asyncio_run(fetch_minimax_account_voices(api_key="sk-test"))

    assert "结构异常" in reason
    assert len(voices) == EXPECTED_MANDARIN_VOICES


@respx.mock
def test_fetch_account_voices_rejects_unparsable_code() -> None:
    """``status_code`` 不是数字时降级，不因脏字段崩掉。"""
    payload = _get_voice_payload()
    payload["base_resp"] = {"status_code": "not-a-number", "status_msg": "?"}
    respx.post(GET_VOICE_URL).mock(return_value=httpx.Response(200, json=payload))

    voices, reason = asyncio_run(fetch_minimax_account_voices(api_key="sk-test"))

    assert "无法解析" in reason
    assert len(voices) == EXPECTED_MANDARIN_VOICES


def test_fetch_minimax_voices_signature_unchanged() -> None:
    """``fetch_minimax_voices`` 仍只返回列表（降级回退静态目录）。"""
    voices = asyncio_run(fetch_minimax_voices(api_key="sk-test"))
    assert isinstance(voices, list)
    assert len(voices) == EXPECTED_MANDARIN_VOICES


def _fake_clone(voice_id: str) -> dict[str, Any]:
    """构造一条克隆音色条目。"""
    return {
        "id": voice_id,
        "name": f"克隆 {voice_id}",
        "gender": "female",
        "style": "温柔女声",
        "recommended_for": "女主角专属",
        "category": "cloned",
        "is_cloned": True,
    }


def test_sync_endpoint_reports_base_resp_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``base_resp`` 报错时接口 ``degraded=True`` 且带上具体原因。"""
    monkeypatch.setattr(
        tts_minimax, "resolve_minimax_api_key_with_env_file", lambda *a, **k: "sk-test"
    )

    async def _fake(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], str]:
        return (
            [dict(item) for item in MINIMAX_VOICES],
            "MiniMax get_voice 返回错误码 1004：鉴权失败（API Key 无效或无权访问该接口）；"
            "authentication failed",
        )

    monkeypatch.setattr(tts_minimax, "fetch_minimax_account_voices", _fake)

    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    with TestClient(create_app(config)) as client:
        payload = client.post("/api/tts/voices/sync").json()

    assert payload["degraded"] is True
    assert "鉴权失败" in payload["reason"]
    assert "1004" in payload["reason"]
    assert len(payload["minimax_voices"]) == EXPECTED_MANDARIN_VOICES


def test_sync_keeps_previous_clones_when_degraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一次临时失败不得清空上次同步到的克隆音色（内存 + 磁盘都保留）。"""
    monkeypatch.setattr(
        tts_minimax, "resolve_minimax_api_key_with_env_file", lambda *a, **k: "sk-test"
    )

    async def _ok(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], str]:
        return [_fake_clone("my_clone_keep")], ""

    async def _fail(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], str]:
        return (
            [dict(item) for item in MINIMAX_VOICES],
            "MiniMax get_voice 返回错误码 1002：触发限流（RPM 超限，请稍后重试）",
        )

    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    with TestClient(create_app(config)) as client:
        monkeypatch.setattr(tts_minimax, "fetch_minimax_account_voices", _ok)
        first = client.post("/api/tts/voices/sync").json()
        assert first["degraded"] is False
        assert first["cloned_count"] == 1

        cache_file = tmp_path / "minimax_synced_voices.json"
        assert cache_file.is_file()
        persisted_before = cache_file.read_text(encoding="utf-8")

        monkeypatch.setattr(tts_minimax, "fetch_minimax_account_voices", _fail)
        second = client.post("/api/tts/voices/sync").json()
        voices = client.get("/api/tts/voices").json()

    assert second["degraded"] is True
    assert "限流" in second["reason"]
    # 降级不覆盖缓存、也不重写磁盘。
    assert second["synced_count"] == 1
    assert cache_file.read_text(encoding="utf-8") == persisted_before
    ids = {item["voice_id"] for item in voices["minimax_voices"]}
    assert "my_clone_keep" in ids


def test_sync_persists_and_survives_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """成功后原子落盘；新建 ``create_app`` 实例无需再点同步即可读到克隆音色。"""
    monkeypatch.setattr(
        tts_minimax, "resolve_minimax_api_key_with_env_file", lambda *a, **k: "sk-test"
    )

    async def _ok(*args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], str]:
        return [_fake_clone("my_clone_restart")], ""

    monkeypatch.setattr(tts_minimax, "fetch_minimax_account_voices", _ok)

    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))
    with TestClient(create_app(config)) as client:
        client.post("/api/tts/voices/sync")

    cache_file = tmp_path / "minimax_synced_voices.json"
    assert cache_file.is_file()
    stored = json.loads(cache_file.read_text(encoding="utf-8"))
    assert stored["version"] == 1
    assert [item["id"] for item in stored["voices"]] == ["my_clone_restart"]

    # 模拟进程重启：清空内存态后重新建 app，应自动从工作区恢复。
    server_module.clear_synced_minimax_voices()
    with TestClient(create_app(config)) as client:
        payload = client.get("/api/tts/voices").json()
        sync_needed = client.post("/api/tts/voices/sync")

    ids = {item["voice_id"] for item in payload["minimax_voices"]}
    assert "my_clone_restart" in ids
    assert len(payload["minimax_voices"]) == EXPECTED_MANDARIN_VOICES + 1
    assert sync_needed.status_code == 200


def test_cache_file_lives_in_workspace_not_repo(tmp_path: Path) -> None:
    """落盘路径必须在工作区内，绝不能写进会被 git 跟踪的 backend/assets。"""
    path = server_module.synced_minimax_voices_path(tmp_path)
    assert path == tmp_path / "minimax_synced_voices.json"
    server_module.persist_synced_minimax_voices(tmp_path, [_fake_clone("x")])
    assert path.is_file()

    repo_assets = Path(__file__).resolve().parent.parent / "assets"
    assert repo_assets not in path.parents


@pytest.mark.parametrize(
    "raw",
    [
        "{not json at all",
        "[]",
        '{"voices": "not-a-list"}',
        '{"version": 1, "voices": [1, 2, 3]}',
        "",
    ],
)
def test_broken_cache_file_is_ignored_on_startup(
    raw: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """坏 JSON / 结构异常静默跳过，启动照常成功且只剩静态目录。"""
    (tmp_path / "minimax_synced_voices.json").write_text(raw, encoding="utf-8")
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path))

    with TestClient(create_app(config)) as client:
        response = client.get("/api/tts/voices")

    assert response.status_code == 200
    payload = response.json()
    assert len(payload["minimax_voices"]) == EXPECTED_MANDARIN_VOICES


def test_dirty_cache_entries_are_filtered_on_load(tmp_path: Path) -> None:
    """缓存里的空 ID / 重复 ID / 静态已收录 ID 在加载时被白名单清理。

    口径与 :func:`web.server.update_synced_minimax_voices` 一致：空 ID 与静态
    已收录条目**丢弃**，重复 ID 只保留**第一条**。
    """
    dirty = {
        "version": 1,
        "voices": [
            {"id": "", "name": "空 ID"},
            {"id": "Chinese (Mandarin)_Radio_Host", "name": "静态已收录"},
            _fake_clone("dup_id"),
            _fake_clone("dup_id"),
            _fake_clone("kept_id"),
        ],
    }
    (tmp_path / "minimax_synced_voices.json").write_text(
        json.dumps(dirty, ensure_ascii=False), encoding="utf-8"
    )

    loaded = server_module.load_synced_minimax_voices(tmp_path)

    assert [item["id"] for item in loaded] == ["dup_id", "kept_id"]
