"""PATCH v4.67 —— 单话「AI 发布文案」的读取 / 生成 / 保存路由。

发布文案是**发布阶段**的交付物，与渲染链路完全解耦：

* 读取 (``GET``) 永远返回 200，缺档时 ``publish_copy`` 为 ``null``；
* 生成 (``POST .../generate``) 走 LLM，缺剧本 400、上游不可用 503、模型输出不合法 502；
* 保存 (``PUT``) 写入人工编辑稿并置 ``edited_by_user = True``，
  之后重跑 Stage 4 的自动生成**不会覆盖**它。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request

from core.publish_copy import (
    MIN_TAG_COUNT,
    PublishCopyError,
    build_episode_script_context,
    episode_character_names,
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
    FileResponse,
    HTTPException,
    PublishCopyUpdateRequest,
    PublishCoverGenerateRequest,
    load_series_config,
    render_publish_cover_image,
)

router = APIRouter()

#: 成品封面图的落盘目录（与成片同在 ``07_out/``）。
_PUBLISH_COVER_DIR = "07_out"
#: 封面元信息文件名（记录已确认标题、画幅、生成时间）。
_PUBLISH_COVER_META = "publish_cover_meta.json"
#: 竖屏 / 横屏成品封面画幅（发布用成品固定标准画幅，不跟随草稿档）。
_PUBLISH_COVER_SIZE: dict[str, tuple[int, int]] = {
    "portrait": (1080, 1920),
    "landscape": (1920, 1080),
}


def _publish_cover_dir(episode_dir: Any) -> Path:
    return Path(episode_dir) / _PUBLISH_COVER_DIR


def _publish_cover_file(episode_dir: Any, orientation: str) -> Path:
    return _publish_cover_dir(episode_dir) / f"publish_cover_{orientation}.png"


def _cover_layout_signature(branding: Any, orientation: str) -> str:
    """把影响封面排版的规格摘要成一个短指纹（Patch v4.74）。

    标题文字本身已由 ``meta["title"]`` 防呆；这里只管「位置 / 字号 / 颜色」，
    设置改过而封面还是旧图时，状态端点据此提示「请重新生成」。
    """
    is_landscape = orientation == "landscape"
    text = branding.cover_landscape_text if is_landscape else branding.cover_text
    title = branding.cover_landscape_title if is_landscape else branding.cover_title
    payload = {
        "text": text.model_dump(),
        "title": title.model_dump(),
        "orientation": orientation,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _load_cover_meta(episode_dir: Any) -> dict[str, Any]:
    """读封面元信息（自愈式：缺失/损坏都返回空 dict，绝不阻断端点）。"""
    path = _publish_cover_dir(episode_dir) / _PUBLISH_COVER_META
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _save_cover_meta(episode_dir: Any, meta: dict[str, Any]) -> None:
    directory = _publish_cover_dir(episode_dir)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / _PUBLISH_COVER_META).write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _safe_title_slug(title: str) -> str:
    """把标题清洗成安全文件名（保留中英文数字，压缩空白，限 40 字）。"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "", str(title or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:40] or "cover"


def _publish_cover_url(
    request: Request, series_id: str, series_dir: Path, image_path: Path
) -> str:
    """拼 ``/workspace/{sid}/...?v={mtime_ns}`` 防缓存 URL。"""
    rel = image_path.relative_to(series_dir).as_posix()
    return (
        f"/workspace/{series_id}/{rel}"
        f"?v={image_path.stat().st_mtime_ns}"
    )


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

    # Patch v4.78：从剧本取「可点名的角色」，标题/简介里的裸代词据此收敛。
    names, genders = episode_character_names(episode_dir)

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
            # Patch v4.78：发布文案点名需要本话角色作为消歧候选。
            character_names=names,
            character_genders=genders,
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


# ---------------------------------------------------------------------------
# Patch v4.71：发布封面图（竖屏 1080×1920 / 横屏 1920×1080）
# ---------------------------------------------------------------------------
@router.post("/api/episodes/{episode_id}/publish-covers/generate")
async def generate_episode_publish_covers(
    request: Request, episode_id: str, payload: PublishCoverGenerateRequest
) -> dict[str, Any]:
    """用**已确认的发布标题**生成竖屏 / 横屏成品封面图。

    标题来源是发布文案里的 ``title``（``PUT publish-copy`` 保存后即为确认稿）。
    标题为空直接 400——绝不拿「第x话」当标题糊过去。
    底图按画幅各取各的品牌槽位：横屏读 ``cover_landscape_image``、
    竖屏读 ``cover_image``，**绝不互裁、绝不拿一张硬顶另一张**。
    缺底图的画幅跳过并在 ``warning`` 里说明，两个都缺则 404。
    """
    view = request.app.state.view
    series_id, episode_no, episode_dir = _resolve_episode(request, episode_id)
    publish_copy = load_publish_copy(episode_dir)
    confirmed_title = normalize_publish_title(publish_copy.title if publish_copy else "")
    if not confirmed_title:
        raise HTTPException(
            status_code=400,
            detail="请先确认并保存本话发布标题后再生成封面图",
        )

    series_dir = view.registry.series_dir(series_id)
    branding = load_series_config(series_dir).branding
    if str(payload.orientation) == "both":
        targets = ["portrait", "landscape"]
    else:
        targets = [str(payload.orientation)]

    covers: dict[str, dict[str, Any] | None] = {"portrait": None, "landscape": None}
    warnings: list[str] = []
    meta = _load_cover_meta(episode_dir)
    meta["title"] = confirmed_title
    meta["episode_no"] = int(episode_no)

    for orientation in targets:
        is_landscape = orientation == "landscape"
        rel_source = (
            branding.cover_landscape_image if is_landscape else branding.cover_image
        )
        label = "横屏封页底图" if is_landscape else "竖屏封页底图"
        if not rel_source:
            warnings.append(f"未上传{label}，已跳过{orientation}版封面")
            continue
        source_path = series_dir / rel_source
        if not source_path.is_file():
            warnings.append(f"{label}文件缺失，已跳过{orientation}版封面")
            continue
        width, height = _PUBLISH_COVER_SIZE[orientation]
        out_path = _publish_cover_file(episode_dir, orientation)
        try:
            render_publish_cover_image(
                source_path,
                out_path,
                episode_no=int(episode_no),
                cover_text=(
                    branding.cover_landscape_text
                    if is_landscape
                    else branding.cover_text
                ),
                confirmed_title=confirmed_title,
                target_width=width,
                target_height=height,
                # Patch v4.74：标题独立排版，完全遵守作品级设置。
                title_spec=(
                    branding.cover_landscape_title
                    if is_landscape
                    else branding.cover_title
                ),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 渲染失败转可读 502
            raise HTTPException(
                status_code=502, detail=f"{orientation} 版封面渲染失败：{exc}"
            ) from exc
        generated_at = datetime.now().isoformat(timespec="seconds")
        meta[orientation] = {
            "path": str(out_path),
            "width": int(width),
            "height": int(height),
            "generated_at": generated_at,
            "title": confirmed_title,
            # Patch v4.74：记录当时的排版指纹，设置改过后提示重新生成。
            "layout": _cover_layout_signature(branding, orientation),
        }
        covers[orientation] = {
            "url": _publish_cover_url(request, series_id, series_dir, out_path),
            "width": int(width),
            "height": int(height),
            "generated_at": generated_at,
        }

    _save_cover_meta(episode_dir, meta)
    if all(value is None for value in covers.values()):
        raise HTTPException(
            status_code=404,
            detail="尚无可用的封页底图（请先上传竖屏或横屏封面底图）",
        )
    return {
        "episode_id": episode_id,
        "title": confirmed_title,
        "covers": covers,
        "warning": "；".join(warnings) if warnings else None,
    }


@router.get("/api/episodes/{episode_id}/publish-covers/status")
async def get_episode_publish_covers_status(
    request: Request, episode_id: str
) -> dict[str, Any]:
    """查询两版封面是否已生成（含防缓存 URL 与元信息）。"""
    view = request.app.state.view
    series_id, episode_no, episode_dir = _resolve_episode(request, episode_id)
    series_dir = view.registry.series_dir(series_id)
    meta = _load_cover_meta(episode_dir)
    branding = load_series_config(series_dir).branding
    covers: dict[str, dict[str, Any] | None] = {"portrait": None, "landscape": None}
    layout_stale = False
    for orientation in ("portrait", "landscape"):
        path = _publish_cover_file(episode_dir, orientation)
        if not path.is_file():
            continue
        info = meta.get(orientation) if isinstance(meta.get(orientation), dict) else {}
        covers[orientation] = {
            "url": _publish_cover_url(request, series_id, series_dir, path),
            "width": int(info.get("width") or _PUBLISH_COVER_SIZE[orientation][0]),
            "height": int(info.get("height") or _PUBLISH_COVER_SIZE[orientation][1]),
            "generated_at": str(info.get("generated_at") or ""),
        }
        stored_layout = str(info.get("layout") or "")
        # v4.74 之前生成的封面没有 layout 指纹（当时排版写死居中），
        # 一律视为旧版式，提示重新生成一次即可。
        if stored_layout != _cover_layout_signature(branding, orientation):
            layout_stale = True
    return {
        "episode_id": episode_id,
        "title": str(meta.get("title") or ""),
        "covers": covers,
        "layout_stale": layout_stale,
    }


@router.get("/api/episodes/{episode_id}/publish-covers/{orientation}")
async def download_episode_publish_cover(
    request: Request, episode_id: str, orientation: str
) -> FileResponse:
    """下载成品封面 PNG（文件名带话次、标题与画幅）。"""
    if orientation not in _PUBLISH_COVER_SIZE:
        raise HTTPException(
            status_code=400,
            detail=f"非法封面画幅：{orientation}（可选：portrait, landscape）",
        )
    _series_id, episode_no, episode_dir = _resolve_episode(request, episode_id)
    path = _publish_cover_file(episode_dir, orientation)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="该画幅封面尚未生成，请先生成")
    meta = _load_cover_meta(episode_dir)
    title = str(meta.get("title") or "") or "cover"
    filename = f"EP{int(episode_no):03d}_{_safe_title_slug(title)}_{orientation}.png"
    return FileResponse(path, media_type="image/png", filename=filename)
