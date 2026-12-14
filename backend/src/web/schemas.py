"""Web 层 Pydantic 请求体（PATCH v4.59 第二轮整理，从 ``web/server.py`` 拆出）。

拆出动机：``server.py`` 原本 6300+ 行，请求体定义散落在 4 处（446 / 676 / 1672 / 3048），
读路由实现时要来回跳。这里集中收纳全部 ``BaseModel`` 请求体，``server.py`` 通过
``from web.schemas import (...) 门面重导出，旧测试与旧 import 路径保持可用。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from core.schemas import DialogueBubble


class SeriesCreateRequest(BaseModel):
    """``POST /api/series`` 请求体。"""

    url: str
    title: str = ""
    #: Patch v4.44：漫画风格预设 id（空串 = 用默认 drama_suspense）。
    style_profile: str = ""


class CharacterRenameSync(BaseModel):
    """Patch v4.26：角色主名改动的同步描述。"""

    #: 改名前的角色主名。
    from_name: str
    #: 改名后的角色主名。
    to_name: str


class MemoryUpdateRequest(BaseModel):
    """``PUT /api/series/{series_id}/memory`` 请求体。"""

    narration_style: str | None = None
    characters: list[dict[str, Any]] | None = None
    plot_threads: list[dict[str, Any]] | None = None
    arc_summaries: list[dict[str, Any]] | None = None
    #: Patch v4.26：本次提交里发生的角色主名改动。用于迁移专属音色键
    #: （``series_config.yaml`` 的 ``tts.character_voices``）并同步按话快照。
    character_renames: list[CharacterRenameSync] = Field(default_factory=list)
    #: Patch v4.26：本次提交里被删除的角色主名（快照同步时一并剔除）。
    deleted_character_names: list[str] = Field(default_factory=list)
    #: Patch v4.26：是否把改动同步到 ``bible_snapshots/ep_*.json``。
    sync_snapshots: bool = True
    #: Patch v4.56：分集详摘整表（与 view.story_bible 的 recent_digests 同构）。
    episodes_index: list[dict[str, Any]] | None = None
    #: Patch v4.56：分集详摘的别名入参（与 episodes_index 同传时后者优先）。
    recent_digests: list[dict[str, Any]] | None = None


class MemoryRefreshRequest(BaseModel):
    """``POST /api/episodes/{episode_id}/memory/refresh`` 请求体（Patch v4.56）。"""

    #: True 时调用 LLM 基于定稿重归纳记忆五字段；False 只跑零 LLM 确定性收口。
    use_llm: bool = True
    #: Patch v4.57：默认 False——刷新只更新待确认草稿，不绕过门禁直接写库；
    #: 显式传 True 时才经 StoryBibleManager 回写 story_bible.json 与按话快照。
    apply_to_bible: bool = False


class MemoryDraftUpdateRequest(BaseModel):
    """``PUT /memory-draft`` 请求体：单话记忆草稿的内联微调字段（均可选）。"""

    hook_title: str | None = None
    episode_digest: dict[str, Any] | None = None
    character_updates: list[dict[str, Any]] | None = None
    new_plot_threads: list[dict[str, Any]] | None = None
    resolved_thread_ids: list[str] | None = None


class MemoryConfirmRequest(MemoryDraftUpdateRequest):
    """``POST /memory/confirm`` 请求体：草稿编辑字段 + 是否忽略错误强制入库。"""

    force_ignore_errors: bool = False


class JobBatchRequest(BaseModel):
    """``POST /api/jobs/batch`` 请求体。"""

    items: list[dict[str, Any]] = Field(default_factory=list)
    mode: str = "phase1_only"
    #: Patch v4.52：出片画质（final = 正式高清；draft = 540×960 审片草稿）。
    quality: Literal["final", "draft"] = "final"


class RerunRequest(BaseModel):
    """``POST /api/episodes/{ep_id}/rerun`` 请求体。"""

    from_stage: str = "s1_crawler"
    mode: str = "phase1_only"
    #: Patch v4.52：出片画质（final = 正式高清；draft = 540×960 审片草稿）。
    quality: Literal["final", "draft"] = "final"
    #: Patch v4.53：可选终点阶段 —— 跑到这一阶段就停（如 s5_tts → s5_tts 只重跑配音）。
    to_stage: str | None = None


class EpisodeResetRequest(BaseModel):
    """``POST /api/episodes/{ep_id}/reset`` 请求体（Patch v4.1 Patch 21）。"""

    from_stage: str
    include_human_storyboard: bool = False


class BeatRegenerateTTSRequest(BaseModel):
    """``POST /api/episodes/{eid}/beats/{bid}/regenerate-tts`` 请求体（Patch v4.12）。"""

    #: 当前编辑的单条 beat（可选）：给出时先按 PUT /script 同款合并策略落盘再重配。
    beat: dict[str, Any] | None = None
    #: 重配成功后是否顺带从 S6 提交整条重跑出片任务。
    rerun_from_s6: bool = False


class BeatAuditionRequest(BaseModel):
    """``POST /api/episodes/{eid}/beats/{bid}/audition`` 请求体（Patch v4.49）。"""

    #: 前端表格当前草稿 beat（可选）；仅内存覆盖试听，不写回 script.json。
    beat: dict[str, Any] | None = None


class ScriptUpdateRequest(BaseModel):
    """``PUT /api/episodes/{ep_id}/script`` 请求体。"""

    beats: list[dict[str, Any]] = Field(default_factory=list)
    from_stage: str | None = None
    #: Patch v4.53：可选终点阶段（保存后重跑只跑到这一阶段）。
    to_stage: str | None = None
    mode: str = "full_video"
    #: Patch v4.52：保存后重跑出片的画质（final = 正式高清；draft = 审片草稿）。
    quality: Literal["final", "draft"] = "final"
    #: Patch v4.23：人工保存**默认不**强制恢复角色名（用户改的写法原样落盘）；
    #: 只有显式打开这个开关才按规范名归一。
    auto_unify_characters: bool = False
    #: Patch v4.25：用户勾选的「角色档案同步」动作。**默认为空 = 绝不动档案**。
    #: 每项形如 ``{"action": "add_alias"|"promote_canonical"|"register_character",
    #: "found_name": "南道振", "target_canonical": "道振"}``。
    sync_character_updates: list[dict[str, Any]] = Field(default_factory=list)


class CharacterCheckRequest(BaseModel):
    """``POST /api/episodes/{ep_id}/script/check-characters`` 请求体（Patch v4.23）。"""

    #: 待检查的草稿句子；缺省时检查已落盘的 ``script.json``。
    beats: list[dict[str, Any]] | None = None


class StoryboardUpdateRequest(BaseModel):
    """``PUT /api/episodes/{ep_id}/storyboard`` 请求体。"""

    scenes: list[dict[str, Any]] = Field(default_factory=list)


class StoryboardGenerateRequest(BaseModel):
    """``POST /api/episodes/{ep_id}/storyboard/generate`` 请求体。"""

    scenes: list[dict[str, Any]] | None = None
    mode: str = "phase1_only"


class CalibrateRequest(BaseModel):
    """``POST /api/episodes/{ep_id}/calibrate`` 请求体（Patch v4.47）。"""

    #: 只校正这些字段；缺省 = 全部 6 项。
    fields: list[str] | None = None
    #: 是否尊重人工锁定（``manual_locks``）。默认尊重。
    respect_locks: bool = True
    #: 临时指定校正模型；缺省用配置的「AI 校正模型」（再缺省沿用脚本模型）。
    model: str | None = None


class PanelDialoguePatch(BaseModel):
    """``PATCH /api/episodes/{ep_id}/panels/{panel_id}`` 单条对白补丁（Patch v4.58）。"""

    speaker_guess: str
    text: str
    emotion: Literal[
        "calm", "happy", "angry", "sad", "shocked", "whisper", "tense"
    ] = "calm"
    #: Patch v4.76：气泡原文。人工只改译文时原文要原样带回，否则一次保存
    #: 就把校对用的原文弄丢了。缺省空串表示这格本来就没采集到原文。
    original_text: str = ""


class PanelReviewRequest(BaseModel):
    """``PATCH /api/episodes/{ep_id}/panels/{panel_id}/review`` 请求体（Patch v4.76）。

    只记录「人工是否已逐格核对过这一格」，不动 ``vision.json`` 任何内容。
    """

    reviewed: bool = True


class PanelNarrationRequest(BaseModel):
    """``PUT /api/episodes/{ep_id}/panels/{panel_id}/narration`` 请求体（Patch v4.79）。

    空串是合法值：表示「这一格要讲，但话由 AI 来写」。撤销标注请调 DELETE。
    """

    text: str = ""


class PanelFlagRequest(BaseModel):
    """``PATCH /api/episodes/{ep_id}/panels/{panel_id}`` 请求体（Patch v4.58 扩展）。"""

    is_transition_blank: bool | None = None
    scene_summary: str | None = None
    dialogues: list[PanelDialoguePatch] | None = None
    #: Patch v4.77：人工标记的「画面出镜人物」（作品角色档案里的确定名字）。
    #: 传空列表 = 显式清空；不传 = 保持原值。
    characters: list[str] | None = None
    clear_warnings: bool = False


class PanelCropRequest(BaseModel):
    """``POST /api/episodes/{ep_id}/panels/{panel_id}/crop`` 请求体（Patch v4.70）。

    ``box`` 是归一化坐标 ``[x1, y1, x2, y2]``（相对当前原图的宽高），
    由前端在预览容器里拖框得出。越界与「裁完不足 32px」由服务端再校验一次。
    """

    box: tuple[float, float, float, float]


class PanelSplitRequest(BaseModel):
    """``POST /api/episodes/{ep_id}/panels/{panel_id}/split`` 请求体（Patch v4.70）。

    ``split_y`` 是归一化的纵向切分点（0 = 顶边，1 = 底边），允许区间 0.03~0.97。
    """

    split_y: float


class VisionReplaceSpeakerRequest(BaseModel):
    """``POST /api/episodes/{ep_id}/vision/replace-speaker`` 请求体（Patch v4.58）。"""

    from_name: str = Field(..., min_length=1)
    to_name: str = Field(..., min_length=1)
    panel_ids: list[str] = Field(default_factory=list)
    replace_in_summary: bool = True


class VoiceSpecRequest(BaseModel):
    """作品级配音设置里的一项（音色 + 语速）。"""

    voice: str = "Elias"
    speed: float = 1.08


class SeriesTTSConfigRequest(BaseModel):
    """``PUT /api/series/{sid}/tts-config`` 请求体（字段均可选）。"""

    narrator: VoiceSpecRequest | None = None
    default_male: VoiceSpecRequest | None = None
    default_female: VoiceSpecRequest | None = None
    character_voices: dict[str, VoiceSpecRequest] | None = None


class StyleProfileRequest(BaseModel):
    """``PUT /api/series/{sid}/style-profile`` 请求体（字段均可选）。"""

    style_profile: str | None = None
    style_overrides: dict[str, Any] | None = None


class ConfigUpdateRequest(BaseModel):
    """``PUT /api/config`` 请求体（字段均可选）。"""

    bailianBaseUrl: str | None = None
    visionModel: str | None = None
    scriptModel: str | None = None
    #: Patch v4.47：AI 校正模型（留空则回退 Stage 4 的脚本模型）。
    calibratorModel: str | None = None
    #: Patch v4.47c：S4 出稿后是否自动跑 AI 校正（默认关，人工改完再手动触发）。
    autoCalibrateAfterS4: bool | None = None
    #: Patch v4.57：跨话推进前是否要求人工确认上一话记忆（默认开）。
    requireMemoryConfirmation: bool | None = None
    #: Patch v4.51：Stage 7 视频编码器（auto / libx264 / h264_videotoolbox / h264_nvenc）。
    videoEncoder: str | None = None
    #: Patch v4.51：Stage 7 分段级内容寻址增量缓存开关（07_out/_seg_cache/）。
    enableSegmentCache: bool | None = None
    #: Patch v4.51 收尾：Stage 4B 单话内章节 / 幕的并发拆拍上限（1~16，默认 4）。
    s4Chapters: int | None = None
    #: Patch v4.60：S3 本地面部焦点精修开关。
    enableLocalFaceFocus: bool | None = None
    localFaceModelPath: str | None = None
    localTextDetectorModelPath: str | None = None
    #: Patch v4.60：S7 幕间转场。
    enableSceneTransitions: bool | None = None
    sceneTransitionDefault: str | None = None
    sceneTransitionDurationMs: int | None = None
    #: Patch v4.60：S7 亚像素运镜 / 2.5D 景深视差。
    enableSubpixelMotion: bool | None = None
    enableDepthParallax: bool | None = None
    depthModelPath: str | None = None
    #: Patch v4.60：2.5D 景深视差的错位强度（归一化画面比例，0~0.05，默认 0.012）。
    depthParallaxStrength: float | None = None
    ffmpegBin: str | None = None
    #: Patch v4.60：动态逐字字幕。
    enableDynamicSubtitles: bool | None = None
    #: Patch v3.3 Patch 15：Stage 4A 说书体模型（qwen4-max / qwen3.8-max …）。
    storyModel: str | None = None
    ttsModel: str | None = None
    ttsVoice: str | None = None
    maxImageLongEdge: int | None = None
    aspectRatio: str | None = None
    bgmDuckingDb: float | None = None
    timeoutS: float | None = None
    maxRetries: int | None = None


class PronunciationRulesRequest(BaseModel):
    """``PUT /api/pronunciation-rules`` 请求体。"""

    scope: str = "global"
    rules: list[dict[str, Any]] = Field(default_factory=list)


class BrandingUpdateRequest(BaseModel):
    """``PUT /api/series/{sid}/branding`` 请求体（字段均可选，只改传入项）。"""

    cover_text: dict[str, Any] | None = None
    #: Patch v4.71：横屏封页文字规格（与竖屏各自独立保存）。
    cover_landscape_text: dict[str, Any] | None = None
    #: Patch v4.74：发布成品封面「标题」排版（竖屏）。
    cover_title: dict[str, Any] | None = None
    #: Patch v4.74：发布成品封面「标题」排版（横屏）。
    cover_landscape_title: dict[str, Any] | None = None
    cover_duration_ms: int | None = None
    cover_fade_in_ms: int | None = None
    cover_fade_out_ms: int | None = None
    outro_duration_ms: int | None = None
    outro_fade_in_ms: int | None = None
    outro_fade_out_ms: int | None = None
    default_outro_mode: Literal["none", "continue", "final"] | None = None


class BrandingUploadRequest(BaseModel):
    """``POST /api/series/{sid}/branding/upload`` 请求体。"""

    slot: str
    content_base64: str
    filename: str | None = None


class EpisodeSourceImportRequest(BaseModel):
    """``POST /api/series/{sid}/episodes/{no}/source`` 请求体（Patch v4.75）。

    只收**本机路径**：本地目录，或已下载到本机的 ZIP 文件。浏览器里拖进来的
    ZIP 走 ``.../source/upload``（base64，与作品图片上传同口径）。
    ``dry_run`` 缺省为 ``True``：先预检张数 / 格式 / 分辨率，用户确认后再真正落盘。
    """

    path: str = ""
    dry_run: bool = True
    overwrite: bool = False


class EpisodeSourceUploadRequest(BaseModel):
    """``POST /api/series/{sid}/episodes/{no}/source/upload`` 请求体。

    只接受 ZIP（不做多图拖拽上传）。``content_base64`` 为 ZIP 文件内容。
    """

    filename: str = ""
    content_base64: str
    dry_run: bool = True
    overwrite: bool = False


class CoverPreviewRequest(BaseModel):
    """``POST /api/series/{sid}/branding/cover-preview`` 请求体。

    Patch v4.71：``orientation`` 决定用哪一套封页槽位与文字规格——
    ``landscape`` 读横屏三槽位 + ``cover_landscape_text``，``portrait`` 读旧竖屏
    槽位 + ``cover_text``。**缺省 ``None`` 时自动判定**：已上传横屏封面则走横屏，
    否则回退竖屏（历史调用零改动）。

    Patch v4.74：``mode="publish"`` 时按「发布成品封面」渲染（话次 + 标题两段，
    尺寸固定 1080×1920 / 1920×1080），``publish_title`` 为预览用标题，
    ``cover_title`` 为当前编辑中的标题排版。
    """

    episode_no: int | None = None
    cover_text: dict[str, Any] | None = None
    cover_text_override: str | None = None
    orientation: Literal["portrait", "landscape"] | None = None
    mode: Literal["video", "publish"] = "video"
    publish_title: str | None = None
    cover_title: dict[str, Any] | None = None


class BgmUploadRequest(BaseModel):
    """``POST /api/series/{sid}/bgm-library/upload`` 请求体（JSON+Base64）。"""

    filename: str
    content_base64: str
    mood_slot: str | None = None


class SfxUploadRequest(BaseModel):
    """音效素材上传（Patch v4.38 / v4.46 加包络档）。"""

    sfx_key: str
    filename: str = ""
    content_base64: str
    # Patch v4.46：用户在弹窗里选的「音效类型」，决定入库裁剪上限。
    envelope_profile: str = ""


class SfxCreateRequest(BaseModel):
    """新增一个自定义音效（Patch v4.43）。"""

    key: str
    label: str = ""
    group: str = ""
    category: str = ""
    fallback_key: str = ""
    filename: str = ""
    content_base64: str = ""
    # Patch v4.46：包络档位（瞬态打击 / 节奏信号 / 转场）。
    envelope_profile: str = ""


class SfxUpdateRequest(BaseModel):
    """修改音效元数据（Patch v4.43）。"""

    label: str | None = None
    group: str | None = None
    category: str | None = None
    fallback_key: str | None = None
    # Patch v4.46：包络档位。
    envelope_profile: str | None = None


class PublishCopyUpdateRequest(BaseModel):
    """``PUT /api/episodes/{episode_id}/publish-copy`` 请求体（Patch v4.67）。

    前端把人工编辑后的发布标题 / 介绍文案 / 发布标签原样提交；
    标签会在服务端做去重与清洗，**不足 4 个直接 400 拒收**。
    """

    title: str = ""
    summary: str = ""
    tags: list[str] = Field(default_factory=list)


class PublishCoverGenerateRequest(BaseModel):
    """``POST /api/episodes/{episode_id}/publish-covers/generate`` 请求体（Patch v4.71）。

    ``orientation`` 缺省 ``both`` = 竖屏 1080×1920 与横屏 1920×1080 一次各出一张。
    **生成前必须已确认发布标题**（服务端读发布文案里的 ``title``，空则 400）。
    """

    orientation: Literal["portrait", "landscape", "both"] = "both"


class _VisionPayload(BaseModel):
    """Stage 3 面板结果的最小读取模型。"""

    panel_id: str
    scene_summary: str = ""
    dialogues: list[DialogueBubble] = Field(default_factory=list)
    sfx_list: list[str] = Field(default_factory=list)
    focus_region: list[float] | None = None
    is_transition_blank: bool = False
    #: Patch v4.58：时空类型（回忆/闪回/梦境），旧 vision.json 缺省为 present。
    timeline_type: str = "present"
    #: Patch v4.58：Stage 3 后置核查告警（性别/外貌冲突、未出场说话人等）。
    vision_warnings: list[str] = Field(default_factory=list)
    #: Patch v4.76：非剧情页类型与纯字卡标记——逐格检视器要据此解释
    #: 「这一格为什么会被下游跳过」。旧 vision.json 缺省为 none / False。
    non_story_type: str = "none"
    is_pure_text_card: bool = False
    #: Patch v4.77：人工标记的出镜人物。缺了这个读取字段，即便 vision.json
    #: 已经写入 characters，payload 也会静默回落成空列表（v4.76 踩过同样的坑）。
    characters: list[str] = Field(default_factory=list)
