"""PATCH v4.67 —— 单话「AI 发布文案」的读取 / 生成 / 保存路由。

发布文案是**发布阶段**的交付物，与渲染链路完全解耦：

* 读取 (``GET``) 永远返回 200，缺档时 ``publish_copy`` 为 ``null``；
* 生成 (``POST .../generate``) 走 LLM，缺剧本 400、上游不可用 503、模型输出不合法 502；
* 保存 (``PUT``) 写入人工编辑稿并置 ``edited_by_user = True``，
  之后重跑 Stage 4 的自动生成**不会覆盖**它。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from core.publish_copy import (
    MIN_TAG_COUNT,
    PublishCopyError,
    build_episode_script_context,
    build_series_context,
    generate_publish_copy,
    load_publish_copy,
    normalize_publish_summary,
    normalize_publish_title,
    normalize_tags,
    save_publish_copy,
)
from core.schemas import EpisodePublishCopy
from web.server import (  # noqa: F401  门面：复用 server.py 的模块级符号
    HTTPException,
    PublishCopyUpdateRequest,
)

router = APIRouter()


def _resolve_episode(request: Request, episode_id: str) -> tuple[str, int, Any]:
    """定位话次，返回 ``(series_id, episode_no, episode_dir)``。"""
    view = request.app.state.view
    located = view.find_episode(episode_id)
    if located is None:
        raise HTTPException(status_code=404, detail=f"找不到话次：{episode_id}")
    series_id, episode_no = located
    return series_id, episode_no, view.episode_dir(series_id, episode_no)


def _series_title(view: Any, series_id: str) -> str:
    """作品名（取不到就空串，不影响生成）。"""
    catalog = view.catalog(series_id)
    if catalog is None:
        return ""
    return str(getattr(catalog, "series_title", "") or "")


def _resolve_model(config: Any) -> str:
    """文案模型名：优先 ``models.script``，留空回退 ``models.story_model``。"""
    models = getattr(config, "models", None)
    for attr in ("script", "story_model"):
        name = str(getattr(models, attr, "") or "").strip()
        if name:
            return name
    return ""


@router.get("/api/episodes/{episode_id}/publish-copy")
async def get_episode_publish_copy(
    request: Request, episode_id: str
) -> dict[str, Any]:
    """读取本话发布文案（没有则 ``publish_copy`` 为 ``null``）。"""
    _series_id, _episode_no, episode_dir = _resolve_episode(request, episode_id)
    publish_copy = load_publish_copy(episode_dir)
    return {
        "episode_id": episode_id,
        "publish_copy": publish_copy.model_dump() if publish_copy else None,
    }


@router.post("/api/episodes/{episode_id}/publish-copy/generate")
async def generate_episode_publish_copy(
    request: Request, episode_id: str
) -> dict[str, Any]:
    """随时按需生成 / 重新生成本话发布文案（无需重跑 S4~S7）。"""
    view = request.app.state.view
    config = request.app.state.config
    series_id, episode_no, episode_dir = _resolve_episode(request, episode_id)
    series_dir = view.registry.series_dir(series_id)
    series_title = _series_title(view, series_id)

    # 先读剧本：没有 Stage 4 剧本直接 400，绝不白白消耗一次 LLM 调用。
    try:
        episode_script = build_episode_script_context(episode_dir)
    except PublishCopyError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    model = _resolve_model(config)
    if not model:
        raise HTTPException(
            status_code=503, detail="没有可用的文案模型，请先在系统配置里选择模型"
        )

    try:
        from providers.llm_bailian import BailianClient

        client = BailianClient(config=config)
    except Exception as exc:  # noqa: BLE001 - 没有 LLM 就直接拒绝
        raise HTTPException(
            status_code=503, detail=f"AI 文案模型不可用：{exc}"
        ) from exc

    try:
        publish_copy = await generate_publish_copy(
            client,
            model=model,
            series_title=series_title,
            episode_no=episode_no,
            series_context=build_series_context(
                series_dir, series_title=series_title
            ),
            episode_script=episode_script,
        )
    except PublishCopyError as exc:
        raise HTTPException(
            status_code=502, detail=f"AI 生成发布文案失败：{exc}"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - 上游网络 / 配额等异常统一转可读错误
        raise HTTPException(
            status_code=502, detail=f"AI 生成发布文案失败：{exc}"
        ) from exc

    save_publish_copy(episode_dir, publish_copy)
    return {"episode_id": episode_id, "publish_copy": publish_copy.model_dump()}


@router.put("/api/episodes/{episode_id}/publish-copy")
async def update_episode_publish_copy(
    request: Request, episode_id: str, payload: PublishCopyUpdateRequest
) -> dict[str, Any]:
    """保存人工编辑后的发布文案（置 ``edited_by_user = True``）。"""
    _series_id, _episode_no, episode_dir = _resolve_episode(request, episode_id)

    tags = normalize_tags(payload.tags)
    if len(tags) < MIN_TAG_COUNT:
        raise HTTPException(
            status_code=400,
            detail=f"发布标签至少保留 {MIN_TAG_COUNT} 个（当前 {len(tags)} 个）",
        )

    existing = load_publish_copy(episode_dir)
    publish_copy = EpisodePublishCopy(
        title=normalize_publish_title(payload.title),
        summary=normalize_publish_summary(payload.summary),
        tags=tags,
        generated_at=(
            existing.generated_at if existing is not None else ""
        ),
        model=existing.model if existing is not None else "",
        edited_by_user=True,
    )
    save_publish_copy(episode_dir, publish_copy)
    return {"episode_id": episode_id, "publish_copy": publish_copy.model_dump()}
