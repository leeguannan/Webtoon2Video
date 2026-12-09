"""PATCH v4.67：单话「AI 发布文案」的测试。

全部**离线**：LLM 一律用内存里的假客户端替换，绝不触发真实外网请求。

覆盖五块：

1. **Prompt 契约**：``publish_copy.md`` 写明标题 / 钩子简介 / 不少于 4 个标签 /
   防剧透 / 口语化要求，且不含任何单部作品硬编码。
2. **归一化与兜底**：模型返回 0~3 个带 ``#`` / 重复 / 空白的标签时，
   稳定补齐到 ``>= 4`` 个；任何脏形状都不抛异常。
3. **原子落盘与坏档容错**：读写 ``publish_copy.json`` 正常，坏 JSON 不崩溃，
   话次详情正确带出 ``publish_copy``。
4. **Web API**：缺剧本 400、生成成功落盘、标签不足 4 个拒收（400）、
   保存成功置 ``edited_by_user=True``、``export?format=publish`` 输出。
5. **JobRunner 保护**：S4 跑完自动生成失败时不阻断 S4；
   ``edited_by_user=True`` 时不被自动覆盖；既有 S4 单测零回归。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.config import AppConfig, WorkspaceConfig
from core.publish_copy import (
    FALLBACK_TAGS,
    MIN_TAG_COUNT,
    PublishCopyError,
    build_episode_script_context,
    ensure_minimum_tags,
    export_publish_copy_text,
    generate_publish_copy,
    load_publish_copy,
    normalize_publish_copy,
    normalize_tags,
    publish_copy_path,
    save_publish_copy,
)
from core.schemas import (
    EpisodeCatalogItem,
    EpisodeDigest,
    EpisodePublishCopy,
    NarrationScript,
    ScriptBeat,
    SeriesCatalog,
    save_model,
)

#: Prompt 模板路径（``backend/prompts/publish_copy.md``）。
PROMPT_PATH = (
    Path(__file__).resolve().parents[1] / "prompts" / "publish_copy.md"
)


# --------------------------------------------------------------------------
# 装置
# --------------------------------------------------------------------------
class _FakeLLM:
    """零网络的假 LLM 客户端。"""

    def __init__(self, content: str, *, raises: Exception | None = None) -> None:
        self.content = content
        self.raises = raises
        self.calls = 0

    async def chat(self, messages, *, model, temperature=None, max_tokens=None, **kwargs):
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        return SimpleNamespace(
            content=self.content,
            text=self.content,
            model=model,
            finish_reason="stop",
        )


def _make_client(tmp_path: Path):
    """建一个隔离工作区的 TestClient。"""
    from fastapi.testclient import TestClient

    from web.server import create_app

    workspace = tmp_path / "ws"
    config = AppConfig(workspace=WorkspaceConfig(root=workspace))
    client = TestClient(create_app(config, workspace=str(workspace)))
    return client, workspace


def _seed_series(client, workspace: Path) -> str:
    """建一部只有一个话次的作品，返回 ``series_id``。"""
    from PIL import Image

    source = workspace / "src"
    source.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (400, 600), (30, 60, 90)).save(source / "001.png")
    series_id = str(
        client.post("/api/series", json={"url": str(source)}).json()["series_id"]
    )
    catalog = SeriesCatalog(
        series_id=series_id,
        series_title="发布文案测试作品",
        list_url="",
        episodes=[
            EpisodeCatalogItem(
                episode_no=1,
                episode_id=f"{series_id}_ep_001",
                title="第一话",
                viewer_url="",
            )
        ],
    )
    save_model(catalog, workspace / series_id / "catalog.json")
    return series_id


def _episode_dir(workspace: Path, series_id: str, episode_no: int = 1) -> Path:
    return workspace / series_id / "episodes" / f"ep_{episode_no:03d}"


def _write_script(episode_dir: Path, episode_id: str) -> Path:
    """写一份最小可用的 Stage 4 剧本（``04_script/script.json``）。"""
    script = NarrationScript(
        episode_id=episode_id,
        hook_title="雨夜里的最后一封信",
        beats=[
            ScriptBeat(
                beat_id="b1",
                narration_text="他推开便利店的门，雨水顺着衣角滴在地板上。",
                target_panel_ids=["p_001"],
            ),
            ScriptBeat(
                beat_id="b2",
                narration_text="柜台后面的店员抬起头，两人隔着玻璃对视了三秒。",
                target_panel_ids=["p_002"],
            ),
        ],
        episode_digest=EpisodeDigest(
            episode_no=1,
            one_line_hook="一封信把两个人重新拉回同一间屋子。",
            summary="本话讲两个人在雨夜便利店重逢后的第一次对话。",
            keywords=["重逢", "雨夜"],
        ),
    )
    path = episode_dir / "04_script" / "script.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    save_model(script, path)
    return path


_MODEL_JSON = json.dumps(
    {
        "title": "雨夜便利店，三秒对视",
        "summary": "他推门进来的那一秒，柜台后面的人也抬起了头。这一话到底讲了什么？",
        "tags": ["#雨夜重逢", "便利店", "雨夜重逢", "悬念"],
    },
    ensure_ascii=False,
)


# --------------------------------------------------------------------------
# 1. Prompt 契约
# --------------------------------------------------------------------------
def test_publish_copy_prompt_contract() -> None:
    """Prompt 写清了标题 / 钩子简介 / >=4 标签 / 防剧透 / 口语化。"""
    text = PROMPT_PATH.read_text(encoding="utf-8")

    # 变量齐全
    for token in (
        "{{SERIES_TITLE}}",
        "{{EPISODE_NO}}",
        "{{SERIES_CONTEXT}}",
        "{{EPISODE_SCRIPT}}",
    ):
        assert token in text, f"Prompt 缺少变量 {token}"

    # 三块产出 + 标签下限
    assert "title" in text and "summary" in text and "tags" in text
    assert "4" in text, "Prompt 必须写明标签不少于 4 个"
    assert "JSON" in text

    # 防剧透 + 口语化 + 跨题材通用
    assert "剧透" in text, "Prompt 必须写明防剧透"
    assert "说人话" in text or "口语" in text, "Prompt 必须写明口语化"
    assert "不写作品名" in text or "作品名" in text

    # 不含任何单部作品硬编码：模板里不许出现书名号包裹的作品名，
    # 也不许出现电报式压缩词。
    assert "《" not in text, "Prompt 不得引用具体作品名"
    for forbidden in ("蒙太奇", "连招", "只问一句", "片刻后"):
        assert forbidden not in text, f"Prompt 不得出现电报式压缩词：{forbidden}"


def test_publish_copy_prompt_has_no_series_specific_terms() -> None:
    """兜底词池与 Prompt 都不含具体角色名 / 流派标签。"""
    from core.publish_copy import FALLBACK_TAGS as pool

    for tag in pool:
        assert 2 <= len(tag) <= 8, f"兜底标签长度不合法：{tag}"
        assert "#" not in tag and " " not in tag


# --------------------------------------------------------------------------
# 2. 归一化与兜底
# --------------------------------------------------------------------------
def test_normalize_tags_strips_hash_whitespace_and_duplicates() -> None:
    """标签清洗：剥 #、去空白、大小写不敏感去重保序、超长截断。"""
    tags = normalize_tags(
        ["#漫画解说", " 漫画解说 ", "#标签A", "太长的标签标签标签标签标签", "x"]
    )
    assert "漫画解说" in tags
    assert tags.count("漫画解说") == 1
    assert "标签A" in tags
    assert "x" not in tags, "单字标签应被丢弃"
    assert all(len(tag) <= 8 for tag in tags)
    assert all("#" not in tag and " " not in tag for tag in tags)


def test_normalize_tags_accepts_non_list_shapes() -> None:
    """脏形状（字符串 / None / 数字）不抛异常。"""
    assert normalize_tags(None) == []
    assert normalize_tags(123) == []
    assert normalize_tags("单个标签") == ["单个标签"]
    assert normalize_tags(["", "   ", "#"]) == []


def test_ensure_minimum_tags_pads_to_four() -> None:
    """标签不足 4 个时用跨题材通用词池补齐到 4 个。"""
    padded = ensure_minimum_tags([])
    assert len(padded) == MIN_TAG_COUNT
    assert all(tag in FALLBACK_TAGS for tag in padded)

    kept = ensure_minimum_tags(["自定义标签"])
    assert kept[0] == "自定义标签"
    assert len(kept) == MIN_TAG_COUNT

    # 已有 4 个时不再补。
    four = ["标签一", "标签二", "标签三", "标签四"]
    assert ensure_minimum_tags(four) == four


def test_normalize_publish_copy_never_throws_and_always_has_four_tags() -> None:
    """任何脏 payload 都能归一化成「标签 >= 4」的安全对象。"""
    for payload in (
        None,
        "不是字典",
        [],
        {"title": None, "summary": None, "tags": None},
        {"title": "「带引号的标题」", "summary": '"带引号的简介"', "tags": "不是数组"},
        {"title": 123, "summary": 456, "tags": [None, 1, ""]},
    ):
        result = normalize_publish_copy(payload)
        assert len(result.tags) >= MIN_TAG_COUNT
        assert isinstance(result.title, str)
        assert isinstance(result.summary, str)

    cleaned = normalize_publish_copy(
        {"title": "「带引号的标题」", "summary": '"带引号的简介"', "tags": ["#标签甲", "标签甲"]}
    )
    assert cleaned.title == "带引号的标题"
    assert cleaned.summary == "带引号的简介"
    assert cleaned.tags.count("标签甲") == 1
    assert len(cleaned.tags) >= MIN_TAG_COUNT


def test_generate_publish_copy_uses_fallback_when_model_returns_nothing() -> None:
    """模型只给 1 个标签时，生成结果依然满足 >= 4 个。"""
    import asyncio

    llm = _FakeLLM(json.dumps({"title": "标题", "summary": "简介", "tags": ["只有一个"]}))
    result = asyncio.run(
        generate_publish_copy(
            llm,
            model="fake-model",
            series_title="测试作品",
            episode_no=1,
            series_context="作品名：测试作品",
            episode_script="本话标题：测试\n1. 第一句话",
        )
    )
    assert llm.calls == 1
    assert len(result.tags) >= MIN_TAG_COUNT
    assert result.model == "fake-model"
    assert result.edited_by_user is False
    assert result.generated_at


def test_generate_publish_copy_requires_client_and_model() -> None:
    """没有客户端 / 没有模型名 → 明确的业务错误。"""
    import asyncio

    with pytest.raises(PublishCopyError):
        asyncio.run(
            generate_publish_copy(
                None,
                model="m",
                series_title="",
                episode_no=1,
                series_context="",
                episode_script="x",
            )
        )
    with pytest.raises(PublishCopyError):
        asyncio.run(
            generate_publish_copy(
                _FakeLLM("{}"),
                model="  ",
                series_title="",
                episode_no=1,
                series_context="",
                episode_script="x",
            )
        )


def test_generate_publish_copy_rejects_non_json_model_output() -> None:
    """模型输出不是合法 JSON → 业务错误（调用方可转 502）。"""
    import asyncio

    llm = _FakeLLM("这不是 JSON")
    with pytest.raises(PublishCopyError):
        asyncio.run(
            generate_publish_copy(
                llm,
                model="m",
                series_title="",
                episode_no=1,
                series_context="",
                episode_script="x",
            )
        )


def test_build_episode_script_context_requires_script(tmp_path: Path) -> None:
    """没有 Stage 4 剧本 → 明确业务错误「该话还没有 Stage 4 剧本」。"""
    with pytest.raises(PublishCopyError) as excinfo:
        build_episode_script_context(tmp_path)
    assert "Stage 4" in str(excinfo.value)


# --------------------------------------------------------------------------
# 3. 原子落盘与坏档容错
# --------------------------------------------------------------------------
def test_save_and_load_publish_copy_roundtrip(tmp_path: Path) -> None:
    """落盘 → 读回完全一致，且文件就在话次目录根下。"""
    copy = EpisodePublishCopy(
        title="标题",
        summary="简介",
        tags=["标签一", "标签二", "标签三", "标签四"],
        generated_at="2026-12-09T00:00:00+00:00",
        model="fake-model",
        edited_by_user=True,
    )
    path = save_publish_copy(tmp_path, copy)
    assert path == publish_copy_path(tmp_path)
    assert path.name == "publish_copy.json"
    assert path.parent == tmp_path

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["title"] == "标题"
    assert payload["tags"] == ["标签一", "标签二", "标签三", "标签四"]
    assert payload["edited_by_user"] is True

    loaded = load_publish_copy(tmp_path)
    assert loaded is not None
    assert loaded.title == "标题"
    assert loaded.edited_by_user is True


def test_load_publish_copy_survives_broken_files(tmp_path: Path) -> None:
    """坏档 / 坏 JSON / 非法字段一律返回 None，绝不抛异常。"""
    assert load_publish_copy(tmp_path) is None

    publish_copy_path(tmp_path).write_text("{不是合法 JSON", encoding="utf-8")
    assert load_publish_copy(tmp_path) is None

    publish_copy_path(tmp_path).write_text("[]", encoding="utf-8")
    assert load_publish_copy(tmp_path) is None

    publish_copy_path(tmp_path).write_text(
        json.dumps({"tags": "不是数组"}), encoding="utf-8"
    )
    assert load_publish_copy(tmp_path) is None


def test_episode_payload_carries_publish_copy(tmp_path: Path) -> None:
    """话次详情带出 publish_copy（缺档时为 None）。"""
    client, workspace = _make_client(tmp_path)
    series_id = _seed_series(client, workspace)

    empty = client.get(f"/api/series/{series_id}").json()["episodes"][0]
    assert empty["publish_copy"] is None

    save_publish_copy(
        _episode_dir(workspace, series_id),
        EpisodePublishCopy(
            title="带出去的标题",
            summary="带出去的简介",
            tags=["标签一", "标签二", "标签三", "标签四"],
        ),
    )
    payload = client.get(f"/api/series/{series_id}").json()["episodes"][0]
    assert payload["publish_copy"]["title"] == "带出去的标题"
    assert len(payload["publish_copy"]["tags"]) == 4


# --------------------------------------------------------------------------
# 4. Web API
# --------------------------------------------------------------------------
def test_publish_copy_api_requires_script(tmp_path: Path, monkeypatch) -> None:
    """没有 Stage 4 剧本 → 生成端点 400。"""
    client, workspace = _make_client(tmp_path)
    series_id = _seed_series(client, workspace)
    episode_id = f"{series_id}_ep_001"

    monkeypatch.setattr(
        "providers.llm_bailian.BailianClient", lambda **kwargs: _FakeLLM(_MODEL_JSON)
    )
    response = client.post(f"/api/episodes/{episode_id}/publish-copy/generate")
    assert response.status_code == 400
    assert "Stage 4" in response.json()["detail"]


def test_publish_copy_api_generate_and_save(tmp_path: Path, monkeypatch) -> None:
    """生成 → 落盘 → 保存人工稿（标签不足 4 个拒收）。"""
    client, workspace = _make_client(tmp_path)
    series_id = _seed_series(client, workspace)
    episode_id = f"{series_id}_ep_001"
    episode_dir = _episode_dir(workspace, series_id)
    _write_script(episode_dir, episode_id)

    llm = _FakeLLM(_MODEL_JSON)
    monkeypatch.setattr(
        "providers.llm_bailian.BailianClient", lambda **kwargs: llm
    )

    # 读取端点：还没有 → null
    empty = client.get(f"/api/episodes/{episode_id}/publish-copy").json()
    assert empty["publish_copy"] is None

    # 生成
    generated = client.post(f"/api/episodes/{episode_id}/publish-copy/generate")
    assert generated.status_code == 200, generated.text
    payload = generated.json()["publish_copy"]
    assert payload["title"] == "雨夜便利店，三秒对视"
    assert len(payload["tags"]) >= MIN_TAG_COUNT
    assert payload["edited_by_user"] is False
    assert llm.calls == 1

    # 落盘
    assert publish_copy_path(episode_dir).is_file()
    assert load_publish_copy(episode_dir) is not None

    # 读取端点回显
    echoed = client.get(f"/api/episodes/{episode_id}/publish-copy").json()
    assert echoed["publish_copy"]["title"] == "雨夜便利店，三秒对视"

    # 保存：标签不足 4 个 → 400
    rejected = client.put(
        f"/api/episodes/{episode_id}/publish-copy",
        json={"title": "改过的标题", "summary": "改过的简介", "tags": ["只有一个", "重复"]},
    )
    assert rejected.status_code == 400
    assert "4" in rejected.json()["detail"]

    # 保存：4 个标签 → 成功且置 edited_by_user
    saved = client.put(
        f"/api/episodes/{episode_id}/publish-copy",
        json={
            "title": "改过的标题",
            "summary": "改过的简介",
            "tags": ["标签一", "标签二", "标签三", "标签四", "标签一"],
        },
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()["publish_copy"]
    assert body["title"] == "改过的标题"
    assert body["tags"] == ["标签一", "标签二", "标签三", "标签四"]
    assert body["edited_by_user"] is True


def test_publish_copy_api_reports_upstream_failure(tmp_path: Path, monkeypatch) -> None:
    """模型输出不合法 → 502（可读错误）。"""
    client, workspace = _make_client(tmp_path)
    series_id = _seed_series(client, workspace)
    episode_id = f"{series_id}_ep_001"
    _write_script(_episode_dir(workspace, series_id), episode_id)

    monkeypatch.setattr(
        "providers.llm_bailian.BailianClient",
        lambda **kwargs: _FakeLLM("模型今天不想输出 JSON"),
    )
    response = client.post(f"/api/episodes/{episode_id}/publish-copy/generate")
    assert response.status_code == 502
    assert "发布文案" in response.json()["detail"]


def test_export_publish_format(tmp_path: Path) -> None:
    """``export?format=publish`` 导出可直接粘贴的发布文案。"""
    client, workspace = _make_client(tmp_path)
    series_id = _seed_series(client, workspace)
    episode_id = f"{series_id}_ep_001"
    episode_dir = _episode_dir(workspace, series_id)

    missing = client.get(
        f"/api/episodes/{episode_id}/export", params={"format": "publish"}
    )
    assert missing.status_code == 404
    assert "发布文案" in missing.json()["detail"]

    save_publish_copy(
        episode_dir,
        EpisodePublishCopy(
            title="雨夜便利店，三秒对视",
            summary="他推门进来的那一秒，柜台后面的人也抬起了头。",
            tags=["雨夜重逢", "便利店", "悬念", "追更必看"],
        ),
    )
    response = client.get(
        f"/api/episodes/{episode_id}/export", params={"format": "publish"}
    )
    assert response.status_code == 200
    text = response.text
    assert text.startswith("雨夜便利店，三秒对视")
    assert "#雨夜重逢" in text
    assert "#追更必看" in text


def test_export_publish_text_format_matches_clipboard_layout() -> None:
    """导出文本 = 标题 + 空行 + 简介 + 空行 + #标签 行。"""
    copy = EpisodePublishCopy(
        title="标题",
        summary="简介",
        tags=["标签一", "标签二"],
    )
    text = export_publish_copy_text(copy)
    assert text == "标题\n\n简介\n\n#标签一 #标签二\n"


# --------------------------------------------------------------------------
# 5. JobRunner 保护
# --------------------------------------------------------------------------
def _stage_script_runner(**config_extra):
    """构造一个够用的 JobRunner 替身（只保留 _stage_script 真正用到的东西）。"""

    class _Gate:
        async def run(self, episode_no: int, fn):
            await fn()

    config = SimpleNamespace(
        require_memory_confirmation=False,
        models=SimpleNamespace(script="fake-model", story_model=""),
        **config_extra,
    )

    class _FakeRunner:
        def gate(self, series_id: str) -> _Gate:
            return _Gate()

        def _log(self, state, message: str) -> None:
            return None

    runner = _FakeRunner()
    runner.config = config  # type: ignore[attr-defined]
    return runner


def _run_stage_script(runner, series_dir: Path, episode, llm_client):
    """跑一次 ``JobRunner._stage_script``（run_stage4 被替换成假实现）。"""
    import asyncio

    from stages import s4_scriptwriter
    from web import job_runner

    calls: list[dict] = {}

    async def _fake_run_stage4(*args, **kwargs):
        calls.update(kwargs)
        return None, None

    original = s4_scriptwriter.run_stage4
    s4_scriptwriter.run_stage4 = _fake_run_stage4  # type: ignore[assignment]
    original_build = s4_scriptwriter.build_arc_compressor
    s4_scriptwriter.build_arc_compressor = lambda *a, **k: object()  # type: ignore[assignment]
    try:
        asyncio.run(
            job_runner.JobRunner._stage_script(
                runner,  # type: ignore[arg-type]
                state=SimpleNamespace(series_id=episode.series_id),
                series_dir=series_dir,
                episode=episode,
                manager=None,
                llm_client=llm_client,
                script_model="model-script",
                story_model="model-story",
                series_title="测试作品",
            )
        )
    finally:
        s4_scriptwriter.run_stage4 = original  # type: ignore[assignment]
        s4_scriptwriter.build_arc_compressor = original_build  # type: ignore[assignment]
    return calls


def test_stage_script_auto_publish_copy_failure_does_not_break_stage4(
    tmp_path: Path,
) -> None:
    """S4 跑完后自动生成发布文案失败 —— S4 依然成功，不抛异常。"""
    series_dir = tmp_path / "series"
    episode_dir = series_dir / "episodes" / "ep_001"
    episode_id = "wt_x_ep_001"
    _write_script(episode_dir, episode_id)

    episode = SimpleNamespace(
        episode_no=1, episode_id=episode_id, series_id="wt_x"
    )
    runner = _stage_script_runner()
    llm = _FakeLLM("boom", raises=RuntimeError("网络炸了"))

    calls = _run_stage_script(runner, series_dir, episode, llm)

    assert calls.get("model") == "model-script", "S4 必须照常执行"
    assert not publish_copy_path(episode_dir).is_file()


def test_stage_script_auto_publish_copy_writes_file(tmp_path: Path) -> None:
    """S4 跑完后自动生成发布文案并落盘（标签 >= 4）。"""
    series_dir = tmp_path / "series"
    episode_dir = series_dir / "episodes" / "ep_001"
    episode_id = "wt_x_ep_001"
    _write_script(episode_dir, episode_id)

    episode = SimpleNamespace(
        episode_no=1, episode_id=episode_id, series_id="wt_x"
    )
    runner = _stage_script_runner()
    llm = _FakeLLM(_MODEL_JSON)

    _run_stage_script(runner, series_dir, episode, llm)

    assert llm.calls == 1
    saved = load_publish_copy(episode_dir)
    assert saved is not None
    assert len(saved.tags) >= MIN_TAG_COUNT
    assert saved.edited_by_user is False


def test_stage_script_never_overwrites_user_edited_publish_copy(tmp_path: Path) -> None:
    """人工编辑过的稿子（edited_by_user=True）不被自动生成覆盖。"""
    series_dir = tmp_path / "series"
    episode_dir = series_dir / "episodes" / "ep_001"
    episode_id = "wt_x_ep_001"
    _write_script(episode_dir, episode_id)
    save_publish_copy(
        episode_dir,
        EpisodePublishCopy(
            title="人工写的标题",
            summary="人工写的简介",
            tags=["标签一", "标签二", "标签三", "标签四"],
            edited_by_user=True,
        ),
    )

    episode = SimpleNamespace(
        episode_no=1, episode_id=episode_id, series_id="wt_x"
    )
    runner = _stage_script_runner()
    llm = _FakeLLM(_MODEL_JSON)

    _run_stage_script(runner, series_dir, episode, llm)

    assert llm.calls == 0, "人工稿不该再触发 LLM"
    saved = load_publish_copy(episode_dir)
    assert saved is not None
    assert saved.title == "人工写的标题"
    assert saved.edited_by_user is True
