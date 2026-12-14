"""核心数据契约（锁定版）。

对应规范 ``WEBTOON2VIDEO_DEV_SPEC.md`` 第 3 节，v2.4 已锁定：
字段名、字段类型与默认值**不得私自改动**；后续模块只能在此基础上扩展新模型，
不得重命名既有字段。新增模型请另起文件或在本文件末尾显式追加。

铁律提醒：字幕文本 ``narration_text`` 与 TTS 文本 ``tts_text`` 必须分离，
多音字替换只能进入 ``tts_text``。
"""

from __future__ import annotations

from enum import Enum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class CameraMotion(str, Enum):
    STATIC = "static"
    ZOOM_IN = "zoom_in"
    ZOOM_OUT = "zoom_out"
    PAN_DOWN = "pan_down"
    PAN_UP = "pan_up"
    #: Patch v4.28：真正的横向扫镜（左 / 右横扫），Stage 7 走 2x 超采样滑动 crop。
    PAN_LEFT = "pan_left"
    PAN_RIGHT = "pan_right"
    SHAKE = "shake"
    #: Patch v4.60：镜头微倾（左右小幅摇移）。
    #:
    #: Stage 7 走「OpenCV 亚像素缓动引擎」——按 quintic ease-in-out 逐帧做
    #: ``cv2.warpAffine``，取代 FFmpeg ``zoompan`` 的整数坐标步进，消除微抖与锯齿。
    TILT_LEFT = "tilt_left"
    TILT_RIGHT = "tilt_right"
    #: Patch v4.60：呼吸感微动（极小幅的推拉摆动），用于静态镜头避免死板。
    BREATHING = "breathing"


#: Patch v4.60：镜头间转场类型。
#:
#: 全部对应 FFmpeg ``xfade`` 的原生 transition 名（``none`` 表示硬切），
#: Stage 7 直接拼进滤镜图，不引入任何新依赖。
TransitionKind = Literal[
    "none",
    "fade",
    "fadeblack",
    "fadewhite",
    "dissolve",
    "wipeleft",
    "wiperight",
]


class StageStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class SeriesIndexItem(BaseModel):
    series_id: str                        # "wt_88201"
    series_title: str
    list_url: str
    total_episodes: int = 0
    done_episodes: int = 0


class EpisodeCatalogItem(BaseModel):
    episode_no: int
    episode_id: str                       # "wt_88201_ep_001"
    title: str
    viewer_url: str
    publish_date: str = ""
    is_locked: bool = False


class SeriesCatalog(BaseModel):
    series_id: str
    series_title: str
    list_url: str
    episodes: list[EpisodeCatalogItem]


class EpisodeMeta(BaseModel):
    episode_id: str
    source_url: str | None = None
    title_name: str = ""
    episode_title: str = ""
    raw_images: list[str]
    image_width: int
    total_raw_slices: int


class PanelMeta(BaseModel):
    panel_id: str
    image_path: str
    width: int
    height: int
    aspect_ratio: float
    source_slice_range: tuple[int, int]
    is_tall_panel: bool
    edge_density: float = 0.0


class DialogueBubble(BaseModel):
    speaker_guess: str
    text: str
    emotion: Literal["calm", "happy", "angry", "sad", "shocked", "whisper", "tense"] = "calm"
    #: Patch v4.76：气泡**原文**（原文语种逐字照录，不做繁简转换、不意译）。
    #:
    #: 唯一用途是让审核台「逐格检视器」把原句与 ``text`` 并排显示，供人工
    #: 对照核对译文；它是全链路**唯一允许残留外文**的字段。下游任何环节
    #: （Stage 4 剧本 / 旁白 / 字幕 / TTS）**不得**读取该字段——字幕与读音
    #: 仍只取 ``text``，双文本分离原则不变。
    #:
    #: 旧 ``vision.json`` 没有该键时按 ``""`` 处理（向后兼容），前端显示
    #: 「原文未采集」而不是空白。
    original_text: str = ""


class PanelVisionInfo(BaseModel):
    panel_id: str
    scene_summary: str
    dialogues: list[DialogueBubble] = Field(default_factory=list)
    sfx_list: list[str] = Field(default_factory=list)
    focus_region: tuple[float, float, float, float] | None = None
    is_transition_blank: bool = False
    #: Patch v3.1 Patch 10：纯字卡标记——本格主体只是一块文字框/内心独白卡片，
    #: 没有角色表情与肢体动作。Stage 4B 会给这类分镜打上 ``[纯字卡]`` 标签并
    #: 尽量跳过，避免「白底黑字 PPT 朗读」。
    is_pure_text_card: bool = False
    #: Patch v2.5-1：非剧情内容标记（默认 "none"，向后兼容旧 JSON）。
    #: Patch v3.0 Patch 6：新增 ``sfx_only``——整格只有拟声词特效字/纯气氛背景、
    #: 没有人物动作与剧情对白的画面。
    non_story_type: Literal[
        "none",
        "transition_blank",
        "copyright_notice",
        "promo_banner",
        "sfx_only",
    ] = "none"
    #: Patch v4.44：动作向分镜标记 —— 本格没有对白、且是连续肢体搏斗 / 闪避 /
    #: 兵器碰撞等动作画面。动作风格据此把连续动作格合并成一条蒙太奇短句，
    #: 避免逐格招式播报。旧 vision.json 没有该字段时按 ``False`` 处理。
    is_action_beat: bool = False
    #: Patch v4.56：时空类型标记 —— 区分现在时间线 / 回忆闪回 / 梦境，
    #: 供 Stage 4 在分镜清单上打 ``[回忆/闪回]`` / ``[梦境]`` 标签，
    #: 防止回忆格中的年轻时代角色与当前时间线角色串名。
    #: 旧 vision.json 没有该字段时按 ``"present"`` 处理（向后兼容）。
    timeline_type: Literal["present", "flashback", "dream", "unknown"] = "present"
    #: Patch v4.58：Stage 3 后置核查告警（性别/外貌冲突、未出场说话人等），
    #: 旧 vision.json 缺省时为空列表。
    vision_warnings: list[str] = Field(default_factory=list)
    #: Patch v4.77：本格「画面出镜人物」——由人工在逐格检视器里标记的**确定角色名**
    #: （作品角色档案里的主名，不是「金发西装男子」这类描述性称呼）。
    #:
    #: 用途有三处，全部只增不改旧行为：
    #:   1. 检视器角色区显示——没有对白的画面格也能看到「这一格出现的是谁」；
    #:   2. Stage 4 撰稿 Prompt 打 ``[出镜：A、B]`` 标签，旁白可以直接用确定的名字；
    #:   3. ``s4_memory_sync`` 的角色在场判定——描述正文里出现主名同样会命中，
    #:      这个字段是显式版，避免只靠「名称是否出现在摘要字符串里」。
    #:
    #: Stage 3 的视觉 Prompt **不产出**该字段（旧话次不必重跑），缺省空列表。
    characters: list[str] = Field(default_factory=list)


class VisionWindowOutput(BaseModel):
    panels: list[PanelVisionInfo]


class StoryboardScene(BaseModel):
    """Stage 3b/4 镜头组（一幕连续剧情）。

    Patch v4.0 Patch 19：Scene-First 镜头组架构。一幕 = 一段连续剧情，
    对应 ``04_script/storyboard.json`` 里的一个镜头组。人工可以在
    ``user_note`` 里写编导要点、在 ``locked_quotes`` 里钉死必保原话，
    用 ``enabled`` 关掉不想要的幕、用 ``must_cover`` 标记必须讲到���幕。
    """

    scene_id: str
    scene_index: int
    title: str = ""
    location: str = ""
    panel_ids: list[str] = Field(..., min_length=1)
    enabled: bool = True
    must_cover: bool = True
    user_note: str = ""
    locked_quotes: list[str] = Field(default_factory=list)
    visual_recap: str = ""
    # Patch v4.7：按幕 BGM 配乐。旧 storyboard.json 缺这些键时全部走默认值。
    bgm_mood: str = ""
    bgm_suggestion: str = ""
    bgm: str | None = None
    bgm_gain_db: float | None = Field(default=None, ge=-30.0, le=6.0)


class EpisodeStoryboard(BaseModel):
    """单话镜头编排清单（落盘于 04_script/storyboard.json）。

    Patch v4.0 Patch 19。``source == "human"`` 表示这份编排是人工编辑过的，
    自动重建流程**绝不覆写**它。
    """

    episode_id: str
    source: Literal["auto", "human"] = "auto"
    scenes: list[StoryboardScene] = Field(default_factory=list)
    #: Patch v4.21：这份编排是**怎么切出来的**。
    #:
    #: * ``""``——旧文件或来源未知（保持默认，旧 storyboard.json 照常读）；
    #: * ``"rule"``——规则切幕（前端预览首次落盘的占位），Stage 4 可自动升级一次；
    #: * ``"semantic"``——LLM 语义切幕（已是最终形态，不再重复重切）。
    auto_strategy: Literal["", "rule", "semantic"] = ""


class CharacterProfile(BaseModel):
    name: str
    aliases: list[str] = Field(default_factory=list)
    visual_traits: str
    current_status: str
    first_seen_ep: int
    last_seen_ep: int
    #: Patch v3.2 Patch 12：角色性别。未登记时为 ``"unknown"``，
    #: 下游据此给「未单独配置音色的角色」路由通用男声 / 通用女声。
    gender: Literal["male", "female", "unknown"] = "unknown"


class PlotThread(BaseModel):
    thread_id: str
    title: str
    description: str
    introduced_ep: int
    status: Literal["open", "resolved"] = "open"
    resolved_ep: int | None = None


class ArcSummary(BaseModel):
    arc_name: str
    ep_range: tuple[int, int]
    summary: str


class EpisodeDigest(BaseModel):
    episode_no: int
    one_line_hook: str
    summary: str
    keywords: list[str] = Field(default_factory=list)
    characters_present: list[str] = Field(default_factory=list)


class StoryBibleV2(BaseModel):
    series_id: str
    series_title: str
    narration_style: str = "热血悬疑漫评风格，节奏紧凑，口语化有代入感"
    characters: list[CharacterProfile] = Field(default_factory=list)
    plot_threads: list[PlotThread] = Field(default_factory=list)
    arc_summaries: list[ArcSummary] = Field(default_factory=list)
    episodes_index: list[EpisodeDigest] = Field(default_factory=list)
    pronunciation_overrides: dict[str, str] = Field(default_factory=dict)
    snapshots_ep_nos: list[int] = Field(default_factory=list)


class SfxSuggestion(BaseModel):
    """Patch v4.43：一句解说上的**音效建议**。

    方案 B（纯 ``[sfx:key]`` 单入口）下，音效不再由 beat 级 ``sfx_cue``
    粗粒度触发，而是由审核台上的「AI 音效建议栏」提示用户在送音文本的
    具体位置插入 ``[sfx:key]`` 标签。

    字段：

    * ``key`` —— 音效键（必须是当前生效曲库里的键，含用户自定义音效）；
    * ``reason`` —— 推荐理由（给人看的中文短句）；
    * ``source`` —— ``llm`` = 模型直接给的建议；``context_rule`` = 后端
      上下文规则补出来的建议；
    * ``anchor_text`` —— 锚点文本：建议把标签插在这段文字之前。
    """

    key: str
    reason: str = ""
    source: Literal["llm", "context_rule"] = "llm"
    anchor_text: str = ""


#: Patch v4.47：MiniMax 语音合成的**稳定情绪枚举**。
#:
#: 这 8 个取值是 MiniMax ``t2a_v2`` 的 ``voice_setting.emotion`` 官方稳定集，
#: 前后端共用同一份白名单，避免「模型写了非法情绪 → 整句合成失败」。
#:
#: **严禁加入 ``whisper``**：MiniMax 收到该枚举会让音频发闷失真，
#: 因此这里只保留官方稳定集，任何非法值一律归一化为 ``None``（= 不传该字段）。
MINIMAX_STABLE_EMOTIONS: tuple[str, ...] = (
    "happy",
    "sad",
    "angry",
    "fearful",
    "disgusted",
    "surprised",
    "calm",
    "fluent",
)


#: Patch v4.47：MiniMax ``voice_modify.sound_effects`` 的稳定声场特效枚举。
#:
#: * ``lofi_telephone``——电话 / 手机语音；
#: * ``spacious_echo``——回忆、心声、脑内回响；
#: * ``auditorium_echo``——礼堂 / 空旷大厅；
#: * ``robotic``——系统弹窗 / 机械音。
MINIMAX_SOUND_EFFECTS: tuple[str, ...] = (
    "lofi_telephone",
    "spacious_echo",
    "auditorium_echo",
    "robotic",
)


#: Patch v4.47：可被人工锁定的 beat 字段（``manual_locks`` 取值域）。
#:
#: 被锁定的字段在「AI 一键校正」时整项保持原值，绝不被云端模型覆盖。
MANUAL_LOCK_FIELDS: tuple[str, ...] = (
    "emotion",
    "voice_effect",
    "tts_text",
    "sfx",
    "pause_after_ms",
    "motion",
)


class ScriptBeat(BaseModel):
    beat_id: str
    narration_text: str = Field(..., min_length=2, max_length=120)
    tts_text: str | None = None
    emotion_instruction: str = "用自然、流畅且有代入感的漫评解说语气说出"
    speaker_role: str = "narrator"
    target_panel_ids: list[str] = Field(..., min_length=1)
    motion: CameraMotion = CameraMotion.ZOOM_IN
    #: Patch v3.2 Patch 12：默认停顿从 250ms 收紧到 150ms（提振整片节奏）。
    pause_after_ms: int = Field(default=150, ge=0, le=2000)
    #: Patch v2.6-5：镜头焦点提示。一格多句时，第 1 句讲黑框内心独白用
    #: ``top``，第 2 句讲人物口头台词用 ``bottom``；``full`` 表示整格取景
    #: （默认值，向后兼容旧剧本）。
    focus_hint: Literal["full", "top", "bottom", "center"] = "full"
    #: Patch v3.1 Patch 10：可选音效触发标签。仅在剧情高潮或明显物理动作点
    #: 输出一个标准 key（``heart_thump`` / ``door_slam`` / ``whoosh`` / ``gasp`` /
    #: ``phone_msg`` / ``footstep`` / ``crash``）；普通对话与叙述留空。
    #: Stage 6 会据此生成 :class:`SfxEvent`（全话最多 8 个、间隔 >= 6000ms）。
    sfx_cue: str | None = None
    #: Patch v4.40：音效在本句内的落点。
    #:
    #: * ``start``：句首（默认，与 Patch v3.1 的 beat 级 ``sfx_cue`` 行为一致）；
    #: * ``mid``：句中（该句音频时长的一半处）；
    #: * ``end``：句尾（该句音频结束前 150ms）。
    #:
    #: 与句内内联标签 ``[sfx:key]``（写在 ``tts_text`` 里）互补：内联标签
    #: 的落点是**按真实子段耗时**算出来的，精确到毫秒；本字段是「整句级」
    #: 的粗锚点，适合模型只想说「这一句末尾有声响」的场景。
    sfx_position: Literal["start", "mid", "end"] = "start"
    #: Patch v3.2 Patch 12：说话人性别。与 ``speaker_role`` 配套，
    #: 用于把「未在作品词典里单独指定音色的角色」路由到通用男声 / 通用女声。
    speaker_gender: Literal["male", "female", "unknown"] = "unknown"
    #: Patch v4.2：逐句指定音色（审核台分镜大图弹窗里设置）。空串 = 按角色解析
    #: （旁白 / 角色专属 / 通用男女声），非空则强制使用该音色 ID。
    voice_override: str = ""
    #: Patch v4.4：单句语速微调。``None`` = 跟随当前角色的默认语速；非 ``None``
    #: 时本句 TTS 合成强制使用该倍率（合成前仍经 ``normalize_speed`` 收敛到合法区间）。
    speed_override: float | None = Field(default=None, ge=0.5, le=2.0)
    #: Patch v4.13：本句归属的「镜头组（幕）」ID（形如 ``sc_001``）。
    #: 幕编排与分句画面彻底解耦——同一格漫画可以被多句解说复用，所以幕归属
    #: 不再由 ``target_panel_ids`` 推导。``None`` = 尚未归属（上层按分镜回退）。
    scene_id: str | None = None
    #: Patch v4.43：本句的**音效建议**（方案 B 的建议栏数据源）。
    #:
    #: 与 ``sfx_cue`` / ``sfx_position`` 互补：
    #:
    #: * ``sfx_cue`` + ``sfx_position`` 是**旧方案**（整句级锚点），保留兼容老剧本；
    #: * ``sfx_suggestions`` 是**新方案**——每条建议带推荐理由与锚点文本，
    #:   审核台可以一键把 ``[sfx:key]`` 插进送音文本的对应位置。
    #:
    #: 最多 3 条（见 ``core.normalize.normalize_sfx_suggestions``）。
    sfx_suggestions: list[SfxSuggestion] = Field(default_factory=list)
    #: Patch v4.47：**离散情绪**。``None`` / 空串 = 自动（不传该字段，
    #: 由 ``emotion_instruction`` 的关键词兜底推断）；非空时必须是
    #: :data:`MINIMAX_STABLE_EMOTIONS` 里的 8 个稳定取值之一，
    #: 非法值在归一化阶段一律收敛成 ``None``（绝不透传给 provider）。
    emotion: str | None = None
    #: Patch v4.47：这个情绪是谁给的——``auto`` = 靠指令关键词推断，
    #: ``llm`` = AI 校正模型给的，``manual`` = 人工在审核台选的。
    emotion_source: Literal["auto", "llm", "manual"] = "auto"
    #: Patch v4.47：MiniMax ``voice_modify.sound_effects`` 声场特效。
    #: ``None`` = 正常声场。取值见 :data:`MINIMAX_SOUND_EFFECTS`。
    tts_sound_effect: Literal[
        "lofi_telephone", "spacious_echo", "auditorium_echo", "robotic"
    ] | None = None
    #: Patch v4.47：声音爆发力度（``voice_modify.intensity``），``-100`` ~ ``100``。
    #: ``None`` = 不下发该参数。
    tts_intensity: int | None = Field(default=None, ge=-100, le=100)
    #: Patch v4.47：音高偏移（``voice_setting.pitch``），``-12`` ~ ``12``。
    #: ``None`` = 不下发该参数（provider 用默认 0）。
    tts_pitch: int | None = Field(default=None, ge=-12, le=12)
    #: Patch v4.47：人工锁定的字段清单（去重保序）。
    #: 「AI 一键校正」遇到被锁字段一律跳过，绝不覆盖人工成果。
    manual_locks: list[
        Literal["emotion", "voice_effect", "tts_text", "sfx", "pause_after_ms", "motion"]
    ] = Field(default_factory=list)

    @field_validator("emotion", mode="after")
    @classmethod
    def _normalize_emotion(cls, value: str | None) -> str | None:
        """非法情绪归一化为 ``None``（= 不下发该字段）。

        绝不让非法枚举透传到 provider——MiniMax 收到未知 ``emotion``
        会直接报错，整句合成就废了。
        """
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        if text not in MINIMAX_STABLE_EMOTIONS:
            return None
        return text

    @field_validator("manual_locks", mode="after")
    @classmethod
    def _dedupe_manual_locks(cls, value: list[str]) -> list[str]:
        """人工锁定字段去重保序（前端反复加锁不产生重复项）。"""
        seen: set[str] = set()
        ordered: list[str] = []
        for item in value:
            if item in seen:
                continue
            seen.add(item)
            ordered.append(item)
        return ordered


class NarrationScript(BaseModel):
    episode_id: str
    hook_title: str
    beats: list[ScriptBeat]
    episode_digest: EpisodeDigest
    character_updates: list[CharacterProfile] = Field(default_factory=list)
    new_plot_threads: list[PlotThread] = Field(default_factory=list)
    resolved_thread_ids: list[str] = Field(default_factory=list)


class StoryChapter(BaseModel):
    """Stage 4A「故事反写」的章节单元。

    一章 = 一段连续剧情，覆盖 ``panel_hint_range`` 指向的连续分镜区间
    （闭区间，两端都是真实分镜 ID）。

    Patch v3.0-7 起新增 ``chapter_title``（章节标题）与 ``panel_hint_range``
    （仅供 4B 缩小检索范围）；``panel_range`` / ``dramatic_intent`` 作为
    Patch v2.6-5 的旧字段保留，读取旧 ``story_draft.json`` 时自动映射。
    """

    chapter_index: int
    chapter_title: str = ""
    panel_hint_range: tuple[str, str] = ("", "")
    story_prose: str = ""
    #: 旧字段（Patch v2.6-5），保留只为兼容历史 story_draft.json。
    panel_range: tuple[str, str] = ("", "")
    #: 旧字段（Patch v2.6-5），保留只为兼容历史 story_draft.json。
    dramatic_intent: str = ""

    @model_validator(mode="before")
    @classmethod
    def _accept_legacy_fields(cls, data: Any) -> Any:
        """旧稿只有 ``panel_range`` / ``dramatic_intent`` 时自动补齐新字段。"""
        if not isinstance(data, dict):
            return data
        payload = dict(data)
        if not payload.get("panel_hint_range") and payload.get("panel_range"):
            payload["panel_hint_range"] = payload["panel_range"]
        if not payload.get("chapter_title") and payload.get("dramatic_intent"):
            payload["chapter_title"] = payload["dramatic_intent"]
        return payload


class EpisodeStoryDraft(BaseModel):
    """Stage 4A「全话通读 + 故事反写」的产物。

    Patch v3.0-7 起新增 ``hook_opening``（开篇钩子）与 ``full_story_markdown``
    （完整说书体正文，供人工审阅与 4B 拆拍使用）；
    ``overall_plot_arc`` 作为旧字段保留，读取旧 story_draft.json 时自动映射。

    章节必须按分镜时间顺序单调排列，首尾相接覆盖本话全部有效分镜；
    严禁把后半话的反转提前写进前半话段落（那是「剧透」，会让逐页讲述失去悬念）。
    """

    episode_id: str
    hook_opening: str = ""
    full_story_markdown: str = ""
    chapters: list[StoryChapter] = Field(default_factory=list)
    #: 旧字段（Patch v2.6-5），保留只为兼容历史 story_draft.json。
    overall_plot_arc: str = ""

    @model_validator(mode="before")
    @classmethod
    def _accept_legacy_fields(cls, data: Any) -> Any:
        """旧稿只有 ``overall_plot_arc`` 时把它当作全文正文。"""
        if not isinstance(data, dict):
            return data
        payload = dict(data)
        if not payload.get("full_story_markdown") and payload.get("overall_plot_arc"):
            payload["full_story_markdown"] = payload["overall_plot_arc"]
        return payload


class WordTimestamp(BaseModel):
    text: str
    start_ms: int
    end_ms: int


class InlineSfxOffset(BaseModel):
    """Patch v4.40：句内内联音效的落点。

    ``offset_ms`` 是**这条 beat 音频内部**的毫秒偏移（从音频开头算起），
    由 Stage 5 按各子段的**真实合成时长**累加得出——所以「音效正好落在
    「他一拳挥出」那一段台词的后面」是算出来的，不是估的。
    """

    sfx_key: str
    offset_ms: int = Field(default=0, ge=0)


class AudioClipMeta(BaseModel):
    beat_id: str
    audio_path: str
    duration_ms: int
    pause_after_ms: int
    word_timestamps: list[WordTimestamp] = Field(default_factory=list)
    #: Patch v4.40：句内内联音效落点（``[sfx:key]`` 标签解析的产物）。
    #: 空列表 = 这一句没有内联音效（只有 beat 级 ``sfx_cue``）。
    inline_sfx: list[InlineSfxOffset] = Field(default_factory=list)


class TimelineScene(BaseModel):
    scene_index: int
    beat_id: str
    panel_id: str
    image_path: str
    start_ms: int
    end_ms: int
    duration_ms: int
    motion: CameraMotion
    focus_region: tuple[float, float, float, float] | None = None
    #: Patch v2.6-5：``focus_region`` 是否是「取景带」。
    #: True = 由 ``ScriptBeat.focus_hint``（top/bottom/center）推导的取景带，
    #: Stage 7 应当据此裁切前景（镜头偏移到上/下/中部）；
    #: False = Stage 3 给出的主体框，仅作参考，不改变「原图完整居中」的构图。
    focus_band: bool = False
    #: Patch v4.30：接力扫镜区间（0~1 的相对行程比例）。
    #:
    #: Stage 6 在「连续共享同一分镜且均为平移运镜」的相邻场景组里，
    #: 按各句时长比例把整条行程切成若干区间，逐句写入本字段；
    #: Stage 7 据此让镜头从自己那一段的起点出发、首尾相接，
    #: 长图就不会被「一句一甩」地割裂。``None`` 表示不接力，按整段行程扫。
    pan_start_ratio: float | None = None
    pan_end_ratio: float | None = None
    #: Patch v4.60：本镜头**入点**转场（跨幕衔接）。
    #:
    #: 由 Stage 6 在「自动幕间转场」开启时分配，Stage 7 用 FFmpeg ``xfade``
    #: 原生滤镜衔接（零新依赖）。默认 ``none`` = 硬切，与历史行为逐字一致。
    transition_in: TransitionKind = "none"
    #: Patch v4.60：转场时长（毫秒）。
    #:
    #: 默认 0；Stage 6 分配 ``transition_in != "none"`` 时一并写入实际时长，
    #: Stage 7 用它精确补偿 xfade 的重叠帧，保证音画毫秒级对齐不漂移。
    transition_duration_ms: int = 0


class SubtitleLine(BaseModel):
    index: int
    beat_id: str
    text: str
    start_ms: int
    end_ms: int


class SfxEvent(BaseModel):
    """Patch v3.1 Patch 10：时间轴上的音效事件。

    Stage 6 依据 ``ScriptBeat.sfx_cue``（或 ``vision.json`` 里的 ``sfx_list``
    关键词兜底）生成，Stage 7 用它把 ``assets/sfx/<sfx_key>.wav`` 混进成片。

    Patch v4.41：新增 ``source`` 区分**来源**——
    ``beat`` 是整句级 ``sfx_cue`` 兜底（粗锚点），``inline`` 是句内 ``[sfx:key]``
    内联标签（毫秒级精确落点）。两者在 Stage 7 走**不同增益档**：内联音效更轻，
    避免在解说正文中压住人声。旧 timeline.json 没有该字段时按 ``beat`` 处理。
    """

    sfx_key: str
    start_ms: int
    gain_db: float = -10.0
    #: Patch v4.41：音效来源（``beat`` = 整句级兜底，``inline`` = 句内精确落点）。
    source: Literal["beat", "inline"] = "beat"


class RenderTimeline(BaseModel):
    episode_id: str
    #: Patch v4.71：画幅放开为 16:9 / 9:16。**默认仍是 1080×1920**——
    #: Stage 6 一定会把 ``config.video.width/height`` 显式写进时间轴，
    #: 这里的默认值只服务于手写/旧档兼容，不能跟着 VideoConfig 一起改默认，
    #: 否则「不传宽高的旧时间轴 + 竖屏素材」会拼出尺寸不一致的滤镜图。
    aspect_ratio: Literal["9:16", "16:9"] = "9:16"
    width: int = 1080
    height: int = 1920
    fps: int = 30
    total_duration_ms: int
    scenes: list[TimelineScene]
    audios: list[AudioClipMeta]
    subtitles: list[SubtitleLine]
    #: Patch v3.1 Patch 10：音效事件（默认空列表，旧 timeline.json 照常反序列化）。
    sfx_events: list[SfxEvent] = Field(default_factory=list)
    #: Patch v4.60：动态字幕 ASS 文件路径（可选）。
    #:
    #: Stage 6 在「动态逐字字幕」开启时生成标准 ASS（带 ``{\\kf...}`` 逐字扫色），
    #: 落盘后把路径写回本字段；Stage 7 探测到 ffmpeg 支持 libass 时用单个
    #: ``ass=`` 滤镜烧录整段动态字幕，否则回退 Pillow PNG overlay 路径。
    #: ``None`` = 没有动态字幕文件（默认，与历史行为一致）。
    subtitle_ass_path: str | None = None
    #: Patch v4.83：未进成片的音效清单（额度 / 间隔 / 让位被丢弃）。
    #:
    #: 作者在送音文本里显式写的 ``[sfx:key]`` 如果没能排进时间轴，
    #: 这里会记下是哪个音效、什么时间、什么原因被丢——避免「加了音效但成片没有」
    #: 变成一桩查无实据的悬案。旧 timeline.json 没有该字段时按空列表处理。
    sfx_dropped: list[dict[str, Any]] = Field(default_factory=list)
    #: Patch v4.81：剧本内容指纹（beat id + 正文 + 目标分镜的 sha256 前 16 位）。
    #:
    #: Stage 6 写盘时落进去，Stage 7 出片前拿它与 ``04_script/script.json``
    #: 现算的指纹比对——不一致就说明**时间轴是上一版剧本的**，出片会音画错位
    #: （旧时间轴里的落点套到新剧本上，个别旁白甚至被兜底到片头）。
    #: 旧档时间轴没有这个字段（空串）→ 只告警不拦，保持历史产物可出片。
    script_hash: str = ""


class EpisodePublishCopy(BaseModel):
    """Patch v4.67：单话「AI 发布文案」（标题 / 介绍文案 / 发布标签）。

    这是**发布阶段**的交付物，**不参与渲染链路**：Stage 4~7 的任何产物都不依赖它。
    缺档 / 坏档一律安全降级为 ``None``，绝不阻断话次列表与详情读取。

    字段：

    * ``title`` —— 概括本话核心冲突 / 转折 / 看点的发布标题（12~26 字）；
    * ``summary`` —— 含开头钩子与结尾关注钩子的介绍文案（60~140 字）；
    * ``tags`` —— 发布标签（纯词条、不含前导 ``#``），**严格不少于 4 个**；
    * ``generated_at`` —— 生成时间（ISO 8601 字符串）；
    * ``model`` —— 生成时实际使用的模型名；
    * ``edited_by_user`` —— 人工在前端编辑并保存后置 ``True``；
      重跑 Stage 4 触发的自动生成遇到它就跳过，**绝不覆盖人工稿**。
    """

    title: str = ""
    summary: str = ""
    tags: list[str] = Field(default_factory=list)
    generated_at: str = ""
    model: str = ""
    edited_by_user: bool = False


def save_model(model: BaseModel, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(model.model_dump_json(indent=2), encoding="utf-8")


def load_model(model_cls: type[BaseModel], path: Path):
    return model_cls.model_validate_json(path.read_text(encoding="utf-8"))
