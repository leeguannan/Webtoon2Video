"""PATCH v4.59 —— 作品与目录、配置与发音规则路由。

从 ``web/server.py`` 的 ``create_app()`` 内搬迁而来，行为逐字等价；
端点依赖一律经 ``request.app.state`` 取用（config / runner / view）。
"""

from __future__ import annotations

import base64
import binascii

from fastapi import APIRouter, Request

from core.config import CoverTextSpec, CoverTitleSpec
from stages import episode_source
from stages.episode_source import MAX_ZIP_BYTES as MAX_SOURCE_ZIP_BYTES
from typing import Any
from web.episode_locks import ensure_episode_idle_for_edit, episode_edit_lock
from web.schemas import EpisodeSourceImportRequest, EpisodeSourceUploadRequest
from web.server import (  # noqa: F401  门面：复用 server.py 的模块级符号
    ALL_BRANDING_SLOTS,
    BrandingUpdateRequest,
    BrandingUploadRequest,
    ConfigUpdateRequest,
    CoverPreviewRequest,
    DEFAULT_TTS_VOICE,
    HTTPException,
    Path,
    PronunciationRulesRequest,
    Response,
    SeriesCreateRequest,
    SeriesTTSConfigRequest,
    StyleProfileRequest,
    ValidationError,
    _BRANDING_SLOT_FIELDS,
    _collect_rules,
    _config_payload,
    _persist_branding,
    _resolve_catalog,
    _series_branding_payload,
    _series_style_profile_payload,
    _series_tts_payload,
    decode_base64_image,
    list_style_profiles,
    load_series_config,
    recommended_voice_for_tts_model,
    render_cover_image,
    render_publish_cover_image,
    resolve_voice_for_tts_model,
    save_branding_image,
    suggest_style_profile_from_url_or_genre,
    tempfile,
    yaml,
)

router = APIRouter()


@router.get("/api/series")
async def list_series(request: Request) -> list[dict[str, Any]]:
    view = request.app.state.view
    items: list[dict[str, Any]] = []
    for series_id in view.series_ids():
        try:
            items.append(view.series_item(series_id))
        except HTTPException:
            continue
    return items


@router.post("/api/series")
async def create_series(request: Request, payload: SeriesCreateRequest) -> dict[str, Any]:
    view = request.app.state.view
    source = payload.url.strip()
    if not source:
        raise HTTPException(status_code=400, detail="请填写漫画目录 URL 或本地目录")
    try:
        catalog = await _resolve_catalog(source)
    except Exception as exc:  # noqa: BLE001 - 抓取失败要回给前端
        raise HTTPException(status_code=502, detail=f"目录抓取失败：{exc}") from exc
    if payload.title:
        catalog = catalog.model_copy(update={"series_title": payload.title})
    view.registry.register(catalog, done_episodes=0)
    view.registry.save_catalog(catalog)
    # Patch v4.44：新建作品时一并落定风格预设（未知 id 直接忽略，
    # 严格校验在 PUT /api/series/{sid}/style-profile）。
    profile_id = str(payload.style_profile or "").strip()
    known = {str(item["id"]) for item in list_style_profiles()}
    if profile_id and profile_id in known:
        series_dir = view.registry.series_dir(catalog.series_id)
        series_dir.mkdir(parents=True, exist_ok=True)
        config_path = series_dir / "series_config.yaml"
        config_data: dict[str, Any] = {}
        if config_path.is_file():
            loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                config_data = loaded
        config_data["style_profile"] = profile_id
        config_path.write_text(
            yaml.safe_dump(config_data, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
    return view.series_item(catalog.series_id)


@router.get("/api/series/{series_id}")
async def get_series(request: Request, series_id: str) -> dict[str, Any]:
    view = request.app.state.view
    return view.series_item(series_id)


@router.get("/api/series/{series_id}/tts-config")
async def get_series_tts_config(request: Request, series_id: str) -> dict[str, Any]:
    """作品级配音设置 + 已识别角色清单。"""
    view = request.app.state.view
    return _series_tts_payload(request.app.state.config, view, series_id)


@router.put("/api/series/{series_id}/tts-config")
async def put_series_tts_config(
    request: Request,
    series_id: str, payload: SeriesTTSConfigRequest
) -> dict[str, Any]:
    """保存作品级配音设置（写 ``series_config.yaml``）。"""
    view = request.app.state.view
    series_dir = view.registry.series_dir(series_id)
    series_dir.mkdir(parents=True, exist_ok=True)
    path = series_dir / "series_config.yaml"
    data: dict[str, Any] = {}
    if path.is_file():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    tts: dict[str, Any] = {}
    if payload.narrator is not None:
        tts["narrator"] = payload.narrator.model_dump()
    if payload.default_male is not None:
        tts["default_male"] = payload.default_male.model_dump()
    if payload.default_female is not None:
        tts["default_female"] = payload.default_female.model_dump()
    if payload.character_voices is not None:
        tts["character_voices"] = {
            str(name): spec.model_dump() for name, spec in payload.character_voices.items()
        }
    if tts:
        data["tts"] = tts
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    return _series_tts_payload(request.app.state.config, view, series_id)


@router.get("/api/style-profiles")
async def get_style_profiles(request: Request) -> dict[str, Any]:
    """列出全部漫画风格预设（前端作品设置区下拉用）。"""
    return {"profiles": list_style_profiles()}


@router.get("/api/style-profiles/suggest")
async def suggest_style_profile(request: Request, url_or_genre: str = "") -> dict[str, Any]:
    """按来源 URL / 类型标签推荐风格预设（新建作品时自动预选）。"""
    return {
        "style_profile": suggest_style_profile_from_url_or_genre(url_or_genre)
    }


@router.get("/api/series/{series_id}/style-profile")
async def get_series_style_profile(request: Request, series_id: str) -> dict[str, Any]:
    """作品当前生效的风格预设（含解析后的完整数值）。"""
    view = request.app.state.view
    return _series_style_profile_payload(view, series_id)


@router.put("/api/series/{series_id}/style-profile")
async def put_series_style_profile(
    request: Request,
    series_id: str, payload: StyleProfileRequest
) -> dict[str, Any]:
    """保存作品级风格预设（写 ``series_config.yaml``）。

    未知预设直接 400 —— 绝不把拼错的 id 静默存进配置。
    """
    view = request.app.state.view
    series_dir = view.registry.series_dir(series_id)
    series_dir.mkdir(parents=True, exist_ok=True)
    path = series_dir / "series_config.yaml"
    data: dict[str, Any] = {}
    if path.is_file():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    if payload.style_profile is not None:
        profile_id = str(payload.style_profile).strip()
        known = {str(item["id"]) for item in list_style_profiles()}
        if profile_id not in known:
            raise HTTPException(
                status_code=400, detail=f"未知的漫画风格预设：{profile_id}"
            )
        data["style_profile"] = profile_id
    if payload.style_overrides is not None:
        data["style_overrides"] = dict(payload.style_overrides)
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    return _series_style_profile_payload(view, series_id)


@router.get("/api/series/{series_id}/branding")
async def get_series_branding(request: Request, series_id: str) -> dict[str, Any]:
    """读取作品片包配置 + 三张图片的静态 URL + 可用字体清单。"""
    view = request.app.state.view
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
    series_dir = view.registry.series_dir(series_id)
    return _series_branding_payload(series_id, series_dir)


@router.put("/api/series/{series_id}/branding")
async def put_series_branding(
    request: Request,
    series_id: str, payload: BrandingUpdateRequest
) -> dict[str, Any]:
    """更新片包配置（不含图片上传）；``*_image`` 字段不受影响。"""
    view = request.app.state.view
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
    series_dir = view.registry.series_dir(series_id)
    branding = load_series_config(series_dir).branding
    updates = payload.model_dump(exclude_unset=True, exclude_none=True)
    cover_text_patch = updates.pop("cover_text", None)
    if cover_text_patch is not None:
        try:
            branding.cover_text = branding.cover_text.model_copy(
                update=cover_text_patch
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=400, detail=f"封页文字参数不合法：{exc.errors()}"
            ) from exc
    # Patch v4.71：横屏封页文字规格（与竖屏各自独立，互不覆盖）。
    landscape_text_patch = updates.pop("cover_landscape_text", None)
    if landscape_text_patch is not None:
        try:
            # model_copy 不做校验，这里显式 validate 才能挡住脏值（如 font_size="很大"）。
            branding.cover_landscape_text = CoverTextSpec.model_validate(
                {**branding.cover_landscape_text.model_dump(), **landscape_text_patch}
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=400, detail=f"横屏封页文字参数不合法：{exc.errors()}"
            ) from exc
    # Patch v4.74：发布成品封面「标题」排版（竖屏 / 横屏各自独立）。
    # 用 ``model_fields_set`` 判定「显式传入」，因此 ``{"x_ratio": null}`` 这种
    # 恢复自动跟随时不会被 ``exclude_none`` 吞掉。``cover_text`` 的坐标同样
    # 作用于片头封页——两处共用一套「第X话」位置。
    for field_name, label in (
        ("cover_title", "发布封面标题排版"),
        ("cover_landscape_title", "横屏发布封面标题排版"),
    ):
        if field_name not in payload.model_fields_set:
            continue
        title_patch = getattr(payload, field_name)
        if title_patch is None:
            continue
        base_title = getattr(branding, field_name)
        try:
            # model_copy 不做校验，显式 validate 才能挡住脏值（如 y_ratio="很高"）。
            setattr(
                branding,
                field_name,
                CoverTitleSpec.model_validate(
                    {**base_title.model_dump(), **title_patch}
                ),
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=400, detail=f"{label}参数不合法：{exc.errors()}"
            ) from exc
        updates.pop(field_name, None)
    try:
        branding = branding.model_copy(update=updates)
    except ValidationError as exc:
        raise HTTPException(
            status_code=400, detail=f"片包配置不合法：{exc.errors()}"
        ) from exc
    _persist_branding(series_dir, branding)
    return _series_branding_payload(series_id, series_dir)


@router.post("/api/series/{series_id}/branding/upload")
async def upload_series_branding_image(
    request: Request,
    series_id: str, payload: BrandingUploadRequest
) -> dict[str, Any]:
    """解码 Base64 图片，规范化为 PNG 存入 ``assets/branding/{slot}.png``。"""
    view = request.app.state.view
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
    if payload.slot not in ALL_BRANDING_SLOTS:
        raise HTTPException(
            status_code=400,
            detail=f"非法图片槽位：{payload.slot}（可选：{', '.join(ALL_BRANDING_SLOTS)}）",
        )
    try:
        raw_bytes = decode_base64_image(payload.content_base64)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"图片解码失败：{exc}") from exc
    series_dir = view.registry.series_dir(series_id)
    branding_dir = series_dir / "assets" / "branding"
    branding_dir.mkdir(parents=True, exist_ok=True)
    out_path = branding_dir / f"{payload.slot}.png"
    try:
        save_branding_image(raw_bytes, out_path)
    except Exception as exc:  # noqa: BLE001 - Pillow 打开失败等统一转 400
        raise HTTPException(status_code=400, detail=f"图片无法识别：{exc}") from exc

    branding = load_series_config(series_dir).branding
    rel_path = f"assets/branding/{payload.slot}.png"
    setattr(branding, _BRANDING_SLOT_FIELDS[payload.slot], rel_path)
    _persist_branding(series_dir, branding)
    return _series_branding_payload(series_id, series_dir)


@router.delete("/api/series/{series_id}/branding/{slot}")
async def delete_series_branding_image(request: Request, series_id: str, slot: str) -> dict[str, Any]:
    """删除槽位 PNG 并把配置中的对应字段置空。"""
    view = request.app.state.view
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
    if slot not in ALL_BRANDING_SLOTS:
        raise HTTPException(
            status_code=400,
            detail=f"非法图片槽位：{slot}（可选：{', '.join(ALL_BRANDING_SLOTS)}）",
        )
    series_dir = view.registry.series_dir(series_id)
    image_path = series_dir / "assets" / "branding" / f"{slot}.png"
    image_path.unlink(missing_ok=True)
    branding = load_series_config(series_dir).branding
    setattr(branding, _BRANDING_SLOT_FIELDS[slot], None)
    _persist_branding(series_dir, branding)
    return _series_branding_payload(series_id, series_dir)


@router.post("/api/series/{series_id}/branding/cover-preview")
async def preview_series_cover(
    request: Request,
    series_id: str, payload: CoverPreviewRequest
) -> Response:
    """用已上传封面底图 + Pillow 实时渲染一张含真实文字的 PNG。"""
    view = request.app.state.view
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
    series_dir = view.registry.series_dir(series_id)
    branding = load_series_config(series_dir).branding
    # Patch v4.71：按 orientation 选槽位与文字规格；横屏绝不拿竖屏底图硬顶。
    # 未显式指定时自动判定：已上传横屏封面优先，否则回退竖屏（历史调用零改动）。
    if payload.orientation is None:
        is_landscape = bool(branding.cover_landscape_image)
    else:
        is_landscape = payload.orientation != "portrait"
    if is_landscape:
        slot_field, slot_label = "cover_landscape_image", "横屏封页底图"
        base_text = branding.cover_landscape_text
        target_width = int(request.app.state.config.video.width)
        target_height = int(request.app.state.config.video.height)
        if target_width <= target_height:  # 配置仍是竖屏时按 16:9 基准预览
            target_width, target_height = 1920, 1080
    else:
        slot_field, slot_label = "cover_image", "通用封页底图"
        base_text = branding.cover_text
        target_width = int(request.app.state.config.video.width)
        target_height = int(request.app.state.config.video.height)
        if target_width > target_height:
            target_width, target_height = 1080, 1920
    rel_slot_path = getattr(branding, slot_field)
    if not rel_slot_path:
        raise HTTPException(status_code=404, detail=f"尚未上传{slot_label}")
    cover_path = series_dir / rel_slot_path
    if not cover_path.is_file():
        raise HTTPException(status_code=404, detail=f"{slot_label}文件缺失，请重新上传")

    cover_text = base_text
    if payload.cover_text is not None:
        try:
            # Patch v4.74：显式 validate，脏值（如 font_size="很大"）直接 400，
            # 而不是带着非法值进 Pillow 变成 500。
            cover_text = CoverTextSpec.model_validate(
                {**base_text.model_dump(), **payload.cover_text}
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=400, detail=f"封页文字参数不合法：{exc.errors()}"
            ) from exc

    # Patch v4.74：发布封面预览的标题排版（只在 mode="publish" 时用）。
    base_title = branding.cover_landscape_title if is_landscape else branding.cover_title
    title_spec = base_title
    if payload.cover_title is not None:
        try:
            title_spec = CoverTitleSpec.model_validate(
                {**base_title.model_dump(), **payload.cover_title}
            )
        except ValidationError as exc:
            raise HTTPException(
                status_code=400, detail=f"标题排版参数不合法：{exc.errors()}"
            ) from exc

    with tempfile.NamedTemporaryFile(prefix="cover_preview_", suffix=".png", delete=False) as handle:
        tmp_path = Path(handle.name)
    try:
        if payload.mode == "publish":
            # 发布成品封面固定标准画幅，不跟随草稿档 / 全局视频配置。
            target_width, target_height = (1920, 1080) if is_landscape else (1080, 1920)
            render_publish_cover_image(
                cover_path,
                tmp_path,
                episode_no=int(payload.episode_no or 1),
                cover_text=cover_text,
                confirmed_title=(
                    (payload.publish_title or "").strip()
                    or "示例标题：她把藏了十年的秘密说出口"
                ),
                target_width=target_width,
                target_height=target_height,
                title_spec=title_spec,
            )
        else:
            render_cover_image(
                cover_path,
                tmp_path,
                episode_no=int(payload.episode_no or 1),
                cover_text=cover_text,
                override_text=payload.cover_text_override,
                width=target_width,
                height=target_height,
            )
        return Response(content=tmp_path.read_bytes(), media_type="image/png")
    finally:
        tmp_path.unlink(missing_ok=True)


# --------------------------------------------------------------------------
# Patch v4.75：单话「人工素材」导入（锁定话次的人工来源覆盖层）
# --------------------------------------------------------------------------
@router.get("/api/series/{series_id}/sources")
async def list_episode_sources(request: Request, series_id: str) -> dict[str, Any]:
    """列出作品下已人工导入素材的话次。"""
    view = request.app.state.view
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
    records = episode_source.list_sources(view.registry.series_dir(series_id))
    return {
        "series_id": series_id,
        "sources": [record.model_dump() for record in records.values()],
    }


def _require_catalog_episode(view: Any, series_id: str, episode_no: int) -> Any:
    """校验话次存在于目录（人工导入不新增话次，只覆盖已有话）。"""
    catalog = view.catalog(series_id)
    episode = None
    if catalog is not None:
        episode = next(
            (item for item in catalog.episodes if item.episode_no == episode_no), None
        )
    if episode is None:
        raise HTTPException(
            status_code=404, detail=f"目录中没有第 {episode_no} 话：{series_id}"
        )
    return episode


def _episode_id_for_source_edit(view: Any, series_id: str, episode_no: int) -> str:
    """取某话的 ``episode_id`` 用于加锁/运行态检查；目录缺该话时回落到约定命名。"""
    catalog = view.catalog(series_id)
    if catalog is not None:
        episode = next(
            (item for item in catalog.episodes if item.episode_no == episode_no), None
        )
        if episode is not None and getattr(episode, "episode_id", ""):
            return str(episode.episode_id)
    return f"{series_id}_ep_{episode_no:03d}"


@router.post("/api/series/{series_id}/episodes/{episode_no}/source")
async def import_episode_source(
    request: Request,
    series_id: str,
    episode_no: int,
    payload: EpisodeSourceImportRequest,
) -> dict[str, Any]:
    """导入某话的人工素材（本地目录 / 本机 ZIP）。``dry_run`` 只预检不落盘。

    导入成功即停止：**不触发**任何阶段任务，S2 之后由用户手动运行。
    """
    view = request.app.state.view
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
    episode = _require_catalog_episode(view, series_id, episode_no)
    path = payload.path.strip()
    if not path:
        raise HTTPException(status_code=400, detail="请填写本地目录或 ZIP 文件路径")
    episode_id = episode.episode_id
    runner = getattr(request.app.state, "runner", None)
    async with episode_edit_lock(episode_id):
        ensure_episode_idle_for_edit(runner, episode_id)
        try:
            result = episode_source.import_episode_source(
                view.registry.series_dir(series_id),
                episode_no,
                path,
                episode_id=episode.episode_id,
                dry_run=payload.dry_run,
                overwrite=payload.overwrite,
            )
        except episode_source.EpisodeSourceError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    body = result.to_payload()
    body["episode"] = view.episode_item(series_id, episode_no)
    return body


@router.post("/api/series/{series_id}/episodes/{episode_no}/source/upload")
async def upload_episode_source(
    request: Request,
    series_id: str,
    episode_no: int,
    payload: EpisodeSourceUploadRequest,
) -> dict[str, Any]:
    """从浏览器上传 ZIP 导入某话素材（base64，只用一次即删临时文件）。"""
    view = request.app.state.view
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
    episode = _require_catalog_episode(view, series_id, episode_no)
    try:
        data = base64.b64decode(payload.content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"ZIP 内容解码失败：{exc}") from exc
    if not data:
        raise HTTPException(status_code=400, detail="上传内容为空")
    if len(data) > MAX_SOURCE_ZIP_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"ZIP 超过 {MAX_SOURCE_ZIP_BYTES // (1024 * 1024)}MB 上限",
        )
    episode_id = episode.episode_id
    runner = getattr(request.app.state, "runner", None)
    async with episode_edit_lock(episode_id):
        ensure_episode_idle_for_edit(runner, episode_id)
        # 只取路径末段作为临时文件名，防止 filename 携带 ../ 或盘符逃出临时目录。
        safe_name = Path(
            (payload.filename or f"ep_{episode_no:03d}.zip").replace("\\", "/")
        ).name
        if not safe_name or safe_name in {".", ".."}:
            safe_name = f"ep_{episode_no:03d}.zip"
        with tempfile.TemporaryDirectory(prefix="w2v-source-zip-") as tmp:
            archive = Path(tmp) / safe_name
            archive.write_bytes(data)
            try:
                result = episode_source.import_episode_source(
                    view.registry.series_dir(series_id),
                    episode_no,
                    archive,
                    episode_id=episode.episode_id,
                    dry_run=payload.dry_run,
                    overwrite=payload.overwrite,
                )
            except episode_source.EpisodeSourceError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
    body = result.to_payload()
    body["episode"] = view.episode_item(series_id, episode_no)
    return body


@router.delete("/api/series/{series_id}/episodes/{episode_no}/source")
async def delete_episode_source(
    request: Request, series_id: str, episode_no: int, purge_raw: bool = True
) -> dict[str, Any]:
    """删除某话的人工素材，回到「完全按站点目录判断」的状态。"""
    view = request.app.state.view
    if series_id not in view.series_ids():
        raise HTTPException(status_code=404, detail=f"作品不存在：{series_id}")
    episode_id = _episode_id_for_source_edit(view, series_id, episode_no)
    runner = getattr(request.app.state, "runner", None)
    async with episode_edit_lock(episode_id):
        ensure_episode_idle_for_edit(runner, episode_id)
        removed = episode_source.delete_source(
            view.registry.series_dir(series_id), episode_no, purge_raw=purge_raw
        )
    if not removed:
        raise HTTPException(status_code=404, detail=f"第 {episode_no} 话没有导入素材")
    return {"series_id": series_id, "episode_no": episode_no, "removed": True}


@router.get("/api/config")
async def get_config(request: Request) -> dict[str, Any]:
    return _config_payload(request.app.state.config)


@router.put("/api/config")
async def put_config(request: Request, payload: ConfigUpdateRequest) -> dict[str, Any]:
    reload_config = request.app.state.reload_config
    path = request.app.state.config_path
    data: dict[str, Any] = {}
    if path.is_file():
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    api = dict(data.get("api") or {})
    models = dict(data.get("models") or {})
    render = dict(data.get("render") or {})
    tts = dict(data.get("tts") or {})
    concurrency = dict(data.get("concurrency") or {})
    if payload.bailianBaseUrl:
        api["base_url"] = payload.bailianBaseUrl
    if payload.timeoutS is not None:
        api["timeout_s"] = float(payload.timeoutS)
    if payload.maxRetries is not None:
        api["max_retries"] = int(payload.maxRetries)
    if payload.visionModel:
        models["vision"] = payload.visionModel
    if payload.scriptModel:
        models["script"] = payload.scriptModel
    if payload.calibratorModel is not None:
        # Patch v4.47：AI 校正模型。留空字符串 = 显式「沿用脚本模型」，
        # 所以这里用 ``is not None`` 而不是真值判断。
        models["calibrator"] = payload.calibratorModel
    if payload.autoCalibrateAfterS4 is not None:
        # Patch v4.47c：S4 出稿后自动校正开关，落在 config.yaml 根键。
        data["auto_calibrate_after_s4"] = bool(payload.autoCalibrateAfterS4)
    if payload.requireMemoryConfirmation is not None:
        # Patch v4.57：跨话记忆确认门禁开关，落在 config.yaml 根键。
        data["require_memory_confirmation"] = bool(
            payload.requireMemoryConfirmation
        )
    if payload.videoEncoder is not None:
        # Patch v4.51：Stage 7 编码器策略（auto = 自动探测硬件编码并回退 libx264）。
        render["video_encoder"] = str(payload.videoEncoder).strip() or "auto"
    if payload.enableSegmentCache is not None:
        # Patch v4.51：分段级内容寻址增量缓存开关。
        render["enable_segment_cache"] = bool(payload.enableSegmentCache)
    if payload.ffmpegBin is not None:
        # Patch v4.60：FFmpeg 可执行文件路径。Homebrew 的 ffmpeg 与 ffmpeg-full 是
        # 两套独立 formula：默认的 /opt/homebrew/bin/ffmpeg **不带 libass**，
        # 要用 ass= 滤镜烧录动态字幕需指向 ffmpeg-full
        # （如 /opt/homebrew/opt/ffmpeg-full/bin/ffmpeg）。
        # 空串 = 沿用 PATH 里的 ffmpeg（落盘成 "ffmpeg"，避免空路径让子进程起不来）。
        render["ffmpeg_bin"] = str(payload.ffmpegBin).strip() or "ffmpeg"
    # ---- Patch v4.60：画面 / 运镜 / 字幕表现力增强（全部默认关 = 历史行为不变）----
    if payload.enableLocalFaceFocus is not None:
        # S3 本地面部焦点精修（本地 ONNX 漫画面部检测，给 focus_region 兜底纠偏）。
        render["enable_local_face_focus"] = bool(payload.enableLocalFaceFocus)
    if payload.localFaceModelPath is not None:
        # 权重路径：空串也要能落盘（= 清空路径、关闭本地检测），
        # 所以这里用 ``is not None`` 而不是真值判断。
        render["local_face_model_path"] = str(payload.localFaceModelPath).strip()
    if payload.localTextDetectorModelPath is not None:
        # 气泡检测权重路径（空串 = 不做气泡检测）。
        render["local_text_detector_model_path"] = str(
            payload.localTextDetectorModelPath
        ).strip()
    if payload.enableSceneTransitions is not None:
        # S7 幕间转场开关。
        render["enable_scene_transitions"] = bool(payload.enableSceneTransitions)
    if payload.sceneTransitionDefault is not None:
        # 跨幕默认转场类型（none / fade / fadeblack / fadewhite / dissolve）。
        render["scene_transition_default"] = str(payload.sceneTransitionDefault).strip()
    if payload.sceneTransitionDurationMs is not None:
        # 转场时长（毫秒）。越界直接 400，避免把转场拉成整段黑屏或负数。
        duration = int(payload.sceneTransitionDurationMs)
        if not 0 <= duration <= 5000:
            raise HTTPException(
                status_code=400,
                detail="sceneTransitionDurationMs 必须在 0~5000 之间（默认 250）",
            )
        render["scene_transition_duration_ms"] = duration
    if payload.enableSubpixelMotion is not None:
        # S7 亚像素平滑运镜（OpenCV 缓动引擎替代 FFmpeg zoompan）。
        render["enable_subpixel_motion"] = bool(payload.enableSubpixelMotion)
    if payload.enableDepthParallax is not None:
        # S7 2.5D 景深视差开关（需本地 Depth-Anything-V2-Small ONNX）。
        render["enable_depth_parallax"] = bool(payload.enableDepthParallax)
    if payload.depthModelPath is not None:
        # 深度模型路径（空串 = 清空路径、不启用视差）。
        render["depth_model_path"] = str(payload.depthModelPath).strip()
    if payload.depthParallaxStrength is not None:
        # 视差错位强度。越界直接 400，避免把画面拉成不可用的错位。
        strength = float(payload.depthParallaxStrength)
        if not 0.0 <= strength <= 0.05:
            raise HTTPException(
                status_code=400,
                detail="depthParallaxStrength 必须在 0~0.05 之间（默认 0.012）",
            )
        render["depth_parallax_strength"] = strength
    if payload.enableDynamicSubtitles is not None:
        # 动态逐字字幕（{\kf} 扫色高亮；需本机 ffmpeg 含 libass 才烧录）。
        render["enable_dynamic_subtitles"] = bool(payload.enableDynamicSubtitles)
    if payload.s4Chapters is not None:
        # Patch v4.51 收尾：Stage 4B 单话内章节 / 幕的并发拆拍上限。
        # 越界值直接 400，避免把单话并发开过猛拖垮模型端限流。
        chapters = int(payload.s4Chapters)
        if not 1 <= chapters <= 16:
            raise HTTPException(
                status_code=400,
                detail="s4Chapters 必须在 1~16 之间（默认 4）",
            )
        concurrency["s4_chapters"] = chapters
    if payload.storyModel:
        # Patch v3.3 Patch 15：4A 故事模型可在 Web 端切换（留空则回退 script）。
        models["story_model"] = payload.storyModel
    if payload.ttsModel:
        models["tts"] = payload.ttsModel
        # Patch v3.4 Patch 16：切换 TTS provider 时原音色可能属于另一家
        # （百炼音色发给 MiniMax 会直接 2013 invalid voice_id），不兼容时
        # 自动换成新模型的推荐旁白音色。
        if not payload.ttsVoice:
            # Patch v4.59：兜底音色来源改为「文件里没写就取当前生效配置」，
            # 再退到最后一级 provider 默认值。切模型前先判断旧音色是否兼容，
            # 不兼容才换成新模型推荐旁白（v3.4 契约不变）。
            current_voice = str(
                tts.get("default_voice")
                or request.app.state.config.tts.default_voice
                or DEFAULT_TTS_VOICE
            ).strip()
            if (
                current_voice
                and resolve_voice_for_tts_model(
                    current_voice, tts_model=payload.ttsModel
                )
                != current_voice
            ):
                tts["default_voice"] = recommended_voice_for_tts_model(payload.ttsModel)
    if payload.bgmDuckingDb is not None:
        render["bgm_gain_db"] = float(payload.bgmDuckingDb)
    if payload.ttsVoice:
        # Patch v3.1 Patch 11 A2：默认音色落在 ``tts.default_voice``，
        # 与 ``GET /api/config`` 的回显口径保持一致（保留已有 voice_cast）。
        tts["default_voice"] = payload.ttsVoice
    if api:
        data["api"] = api
    if models:
        data["models"] = models
    if render:
        data["render"] = render
    if tts:
        data["tts"] = tts
    if concurrency:
        data["concurrency"] = concurrency
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )
    updated = reload_config()
    return _config_payload(updated)


@router.get("/api/pronunciation-rules")
async def get_pronunciation_rules(request: Request) -> dict[str, Any]:
    view = request.app.state.view
    return {"rules": _collect_rules(request.app.state.config, view)}


@router.put("/api/pronunciation-rules")
async def put_pronunciation_rules(request: Request, payload: PronunciationRulesRequest) -> dict[str, Any]:
    view = request.app.state.view
    reload_config = request.app.state.reload_config
    mapping = {
        str(item.get("source") or ""): str(item.get("replacement") or "")
        for item in payload.rules
        if str(item.get("source") or "").strip()
    }
    if payload.scope == "global":
        path = request.app.state.config_path
        data: dict[str, Any] = {}
        if path.is_file():
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        data["pronunciation_overrides"] = mapping
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        # 全局词典写在配置文件里，刷新内存配置后才能立刻回显。
        reload_config()
    else:
        series_dir = view.registry.series_dir(payload.scope)
        series_dir.mkdir(parents=True, exist_ok=True)
        path = series_dir / "series_config.yaml"
        data = {}
        if path.is_file():
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        data["pronunciation_overrides"] = mapping
        path.write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
    return {"rules": _collect_rules(request.app.state.config, view)}
