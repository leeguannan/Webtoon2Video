"""Stage 7 音频链路：多幕 BGM 解析与合成、双源侧链压缩、两遍 -14 LUFS 母带。

本模块从 ``stages.s7_renderer`` 拆出，函数体逐字搬移，行为与原单体文件完全一致；
``stages.s7_renderer`` 继续以门面方式重导出这里的全部符号。

共享工具（``run_ffmpeg`` / ``probe_duration_ms`` / ``assets_root`` 等）仍定义在门面模块，
这里用「延迟转发代理」暴露同名全局名：调用时才去 ``stages.s7_renderer`` 取属性，
因此测试对门面的 ``monkeypatch.setattr`` 对本模块内部调用同样生效。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.config import AppConfig, SeriesConfig
from core.normalize import sfx_fallback_key
from core.schemas import (
    EpisodeStoryboard,
    RenderTimeline,
    SfxEvent,
    StoryboardScene,
    TimelineScene,
)
from stages.s7_parts.s7_filters import RenderError, _mix_labels


def _renderer_proxy(name: str):
    """返回一个转发到门面模块 ``stages.s7_renderer.<name>`` 的代理函数。

    代理不缓存目标，每次调用都重新取属性，保证 ``monkeypatch.setattr(
    stages.s7_renderer, name, fake)`` 之后本模块内部调用走的是替换后的实现。
    """

    def _forwarded(*args: Any, **kwargs: Any):
        from stages import s7_renderer

        return getattr(s7_renderer, name)(*args, **kwargs)

    _forwarded.__name__ = name
    _forwarded.__qualname__ = name
    return _forwarded


run_ffmpeg = _renderer_proxy("run_ffmpeg")
probe_duration_ms = _renderer_proxy("probe_duration_ms")
assets_root = _renderer_proxy("assets_root")
_resolve_audio_path = _renderer_proxy("_resolve_audio_path")
_measure_audio_lufs = _renderer_proxy("_measure_audio_lufs")

#: 内部音频统一参数：sidechaincompress 要求主/侧链采样率一致，所以先统一再闪避。
_AUDIO_RATE = 44100
_AUDIO_LAYOUT = "stereo"


#: BGM 闪避（``sidechaincompress``）参数（Patch v4.0 Patch 18：更晚、更缓地退让）。
#:
#: **threshold=0.06 / ratio=2.0**：Patch 18 起 BGM 抬到 -8.0dB，基线更高，
#: 闪避阈值跟着抬一点、压缩比降下来，说话时 BGM 只温和退让，配乐不会忽大忽小。
#:
#: **attack=30ms / release=350ms**：30ms 起压避免音节开头的泵感；350ms 释放让句间停顿
#: （250~400ms）结束时 BGM 自然托底，长句尾音里也不会频繁起伏。
_SIDECHAIN_THRESHOLD = 0.06
_SIDECHAIN_RATIO = 2.0
_SIDECHAIN_ATTACK_MS = 30
_SIDECHAIN_RELEASE_MS = 350

# --------------------------------------------------------------------------
# Patch v4.37：第 1 次音频升级
#   ① SFX 瞬时响度对齐（先量有效响度再校准，取代 dynaudnorm）
#   ② 双源侧链避让（人声 + 音效都能压 BGM）
#   ③ 整片 -14 LUFS 两遍母带（消除分段接缝的动态跳变）
# --------------------------------------------------------------------------
#: SFX 校准目标响度（LUFS）：每条音效先被校准到这个响度基线，再叠加渲染
#: 配置 / 事件增益（默认 -2.0dB），最终落在人声基准下方 2 LU。
_SFX_TARGET_LUFS = -16.0
#: SFX 校准增益的夹取范围（dB）：素材响度再离谱也不会被拉爆。
_SFX_CALIBRATION_LIMIT_DB = 12.0
#: 人声总线目标响度（LUFS）与允许偏差（LU）。
_VOICE_TARGET_LUFS = -16.0
_VOICE_LUFS_TOLERANCE = 1.2
#: 人声总线线性修正的夹取范围（dB）。
_VOICE_CORRECTION_LIMIT_DB = 6.0
#: 母带目标：整片 -14 LUFS、真峰 -1.5 dBTP、响度范围 9 LU。
_MASTER_TARGET_LUFS = -14.0
_MASTER_TRUE_PEAK = -1.5
_MASTER_LRA = 9
#: 母带总线限幅（预混阶段）。
_MASTER_LIMIT = "-1.0dB"
#: 单条音效限幅（整形阶段，防止爆音）。
_SFX_LIMIT = "-1.5dB"
#: Patch v4.46：单次触发的最大可播时长（毫秒）——入库标准化只保证「素材本身
#: 不超档」，但用户上传 / 旧素材仍可能超长，渲染期再兜一刀。句内内联音效与
#: 人声同段共存，压得更短（1.5s）；整句 beat 触发给 2.4s（与 loop_cue 档对齐）。
_SFX_MAX_PLAY_INLINE_MS = 1500
_SFX_MAX_PLAY_BEAT_MS = 2400
#: 超长音效被裁断时的尾部淡出长度（秒）：硬切会「咔」一声。
_SFX_PLAY_FADE_OUT_S = 0.180
#: 双源侧链闪避：触发轨里音效额外抬升量（dB），让强音效也能压住 BGM。
_DUCK_TRIGGER_SFX_BOOST_DB = 3.0
#: 双源侧链闪避参数（比旧 _SIDECHAIN_* 略快略狠，因为触发源含音效）。
_DUCK_THRESHOLD = 0.06
_DUCK_RATIO = 2.4
_DUCK_ATTACK_MS = 25
_DUCK_RELEASE_MS = 350

#: ``ebur128`` 逐帧行：``t: 0.1  M: -16.0 S: -17.0  I: -16.0 LUFS ...``
_EBUR128_FRAME_RE = re.compile(
    r"M:\s*(-?\d+(?:\.\d+)?)\s+S:\s*(-?\d+(?:\.\d+)?)\s+I:\s*(-?\d+(?:\.\d+)?)\s*LUFS"
)
#: ``ebur128`` 汇总块里的积分响度 ``I:``。
_EBUR128_SUMMARY_RE = re.compile(
    r"Integrated loudness:\s*\n\s*I:\s*(-?\d+(?:\.\d+)?)\s*LUFS"
)
#: ``loudnorm=print_format=json`` 打到 stderr 的 JSON 块。
_LOUDNORM_JSON_RE = re.compile(r"\{[^{}]*\}", re.S)


# --------------------------------------------------------------------------
# Patch v3.1 Patch 11 B：零版权素材（默认 BGM / 音效）
# --------------------------------------------------------------------------
#: 同名素材的解析优先级：压缩率高的格式优先（``.mp3`` > ``.m4a`` > ``.wav`` > ``.ogg``）。
ASSET_SUFFIX_PRIORITY: tuple[str, ...] = (".mp3", ".m4a", ".wav", ".ogg")

#: 素材根目录名（相对 ``backend/``）。
ASSETS_DIR_NAME = "assets"
#: 氛围音乐子目录名。
BGM_DIR_NAME = "bgm"
#: 音效子目录名。
SFX_DIR_NAME = "sfx"

#: Patch v4.43：用户上传 / 自定义音效的存放子目录（``<assets>/sfx/custom/``）。
#:
#: 命中顺序是「用户上传优先、仓库默认其次」：用户替换了某个内置音效的音频，
#: 成片里就应该响用户那一份；删掉 ``custom/`` 下的文件即可还原默认。
SFX_CUSTOM_AUDIO_DIRNAME = "custom"

#: Patch v4.63：官方扩展音包子目录（``<assets>/sfx/pack_elevenlabs/``）。
#:
#: ElevenLabs 精选扩展音效属于**产品内置资产**，随仓库分发；与用户上传的
#: ``custom/`` 分开存放，避免本机用户态与官方资产互相污染。
SFX_PACK_AUDIO_DIRNAME = "pack_elevenlabs"

#: 音效默认增益（dB）。Patch v3.2 Patch 14 从 -10dB 提升到 -3.5dB：
#: 旧值混入后心跳/甩门等音效几乎听不见；混入前另做 ``dynaudnorm`` 峰值归一防破音。
#: Patch v4.0 Patch 18 再抬到 -2.0dB：扇耳光 / 摔碎这类关键音效要听得见。
DEFAULT_SFX_GAIN_DB = -2.0

#: ``SfxEvent.gain_db`` 的 schema 默认值（``core/schemas.py`` 不在 Patch 14 的允许修改
#: 清单内，不能直接改它）。事件增益等于该值视为「未显式指定」，沿用渲染配置的
#: ``sfx_gain_db``；只有显式写成别的值才覆盖配置——否则 schema 默认的 -10.0 会让
#: 配置里的新默认值 -2.0dB 永远不生效。
_SFX_EVENT_SCHEMA_DEFAULT_GAIN = float(SfxEvent.model_fields["gain_db"].default)

#: Patch v4.41：句内内联音效（``tts_text`` 里的 ``[sfx:key]`` 标签）的默认增益（dB）。
#:
#: 为什么内联要更轻：内联音效落在解说正文**中间**，和这一句的人声同段共存；
#: 整句级音效落在句首/句末，前后是干净的空隙，可以给足音量。两者用同一档
#: 增益时，内联那声会压住正在念的字，听感「听不清词」。
DEFAULT_INLINE_SFX_GAIN_DB = -6.0


def resolve_audio_asset(
    directory: str | Path,
    name: str,
    *,
    suffixes: Sequence[str] = ASSET_SUFFIX_PRIORITY,
) -> Path | None:
    """在目录里按优先级找同名素材，返回命中的文件；找不到返回 ``None``。

    **为什么按后缀优先级找**：同名素材可能同时存在 ``.mp3`` 与 ``.wav``，
    优先用压缩率高的格式（``.mp3`` > ``.m4a`` > ``.wav`` > ``.ogg``），
    渲染时下载/解码开销更小。
    """
    stem = Path(str(name)).stem
    if not stem:
        return None
    root = Path(directory).expanduser()
    for suffix in suffixes:
        candidate = root / f"{stem}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def resolve_default_bgm(
    config: AppConfig | None = None,
    *,
    assets_dir: str | Path | None = None,
) -> Path | None:
    """按 ``render.default_bgm`` 找默认氛围音乐；找不到返回 ``None``。

    找不到同名素材时回退到 ``bgm/`` 目录里的第一个音频文件——
    这样「装了素材但没配名字」也能出片。

    ``render.auto_bgm`` 为 ``False`` 时**不启用**默认音乐（返回 ``None``）：
    用户显式关掉自动配乐时，不能偷偷铺一层氛围垫底。
    """
    settings = config or AppConfig()
    if not settings.render.auto_bgm:
        return None
    root = Path(assets_dir).expanduser() if assets_dir else assets_root()
    bgm_dir = root / BGM_DIR_NAME
    if not bgm_dir.is_dir():
        return None
    hit = resolve_audio_asset(bgm_dir, settings.render.default_bgm)
    if hit is not None:
        return hit
    for suffix in ASSET_SUFFIX_PRIORITY:
        for candidate in sorted(bgm_dir.glob(f"*{suffix}")):
            if candidate.is_file():
                return candidate
    return None


def resolve_sfx_asset(
    sfx_key: str,
    *,
    assets_dir: str | Path | None = None,
) -> Path | None:
    """按音效键找素材文件（``sfx/<key>.<ext>``）；找不到返回 ``None``。

    Patch v4.38：盘面暂时没有该 key 的真实素材时，按
    :data:`core.normalize.SFX_CUE_CATALOG` 里的 ``fallback_key`` **回源复用**
    通用音效（例如 ``slap`` 缺失 → 用 ``door_slam``；``punch`` 缺失 → 用
    ``crash``；``door_open`` 缺失 → 用 ``whoosh``）。

    Patch v4.43：兜底关系改查**动态生效曲库**，用户在全局音效资源库里给
    自定义音效配的兜底同样生效；自定义音效的素材文件就是
    ``sfx/<key>.<ext>``，按名字找的那一步天然支持。

    Patch v4.63：新增官方扩展音包 ``pack_elevenlabs/<key>.*``（随仓库分发），
    查找顺序变成**用户上传 → 主内置目录 → 官方扩展包**，回源链同样跑这三档。

    规则：

    * ``custom/<sfx_key>.*``（用户上传）有真实文件就**优先命中**；
    * 否则 ``<sfx_key>.*``（仓库默认 / 采编素材）命中；
    * 再否则 ``pack_elevenlabs/<sfx_key>.*``（官方扩展音包）命中；
    * 都没有就按 catalog 的 ``fallback_key`` 回源，回源同样跑上面三档；
    * 回源链最多两级（``fallback`` 的 fallback 不再追），且不会成环；
    * 三档都没有 → 返回 ``None``（成片里这一条音效就没有，不静默换别的）。
    """
    root = Path(assets_dir).expanduser() if assets_dir else assets_root()
    sfx_dir = root / SFX_DIR_NAME

    def _lookup(name: str) -> Path | None:
        """按「用户上传 → 主目录 → 官方扩展包」三档找一份素材。"""
        # Patch v4.43：用户上传的音频优先（可在资源库里替换内置音效的素材）。
        hit = resolve_audio_asset(sfx_dir / SFX_CUSTOM_AUDIO_DIRNAME, name)
        if hit is not None:
            return hit
        hit = resolve_audio_asset(sfx_dir, name)
        if hit is not None:
            return hit
        # Patch v4.63：官方扩展音包（随仓库分发的 ElevenLabs 精选音效）。
        return resolve_audio_asset(sfx_dir / SFX_PACK_AUDIO_DIRNAME, name)

    direct = _lookup(sfx_key)
    if direct is not None:
        return direct

    fallback = sfx_fallback_key(sfx_key, assets_dir=root)
    if not fallback:
        return None
    return _lookup(fallback)


# --------------------------------------------------------------------------
# Patch v4.7：按幕 BGM（曲库扫描 / 单幕解析 / 时间轴分幕 / 多轨平滑混音）
# --------------------------------------------------------------------------
#: 多幕 BGM 交叉淡化的默认重叠时长与静音侧的自身淡变上限（毫秒）。
DEFAULT_BGM_CROSSFADE_MS = 1400
_BGM_SILENT_FADE_MS = 700


def list_bgm_library(
    series_dir: str | Path | None,
    assets_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """扫描作品级与全局两个 BGM 曲库，返回曲目元数据列表。

    作品级目录 ``<series_dir>/assets/bgm`` 标记 ``scope="series"``，
    全局目录 ``<assets_dir>/bgm``（缺省取 :func:`assets_root`）标记
    ``scope="global"``；作品级排在前面，同名时前端可据此优先展示。
    只收 :data:`ASSET_SUFFIX_PRIORITY` 里的音频后缀。
    """
    tracks: list[dict[str, Any]] = []

    def _scan(root: Path, scope: str) -> None:
        if not root.is_dir():
            return
        for path in sorted(root.iterdir()):
            if not path.is_file() or path.suffix.lower() not in ASSET_SUFFIX_PRIORITY:
                continue
            tracks.append(
                {
                    "filename": path.name,
                    "scope": scope,
                    "path": path,
                    "size_bytes": path.stat().st_size,
                }
            )

    if series_dir is not None:
        _scan(Path(series_dir) / ASSETS_DIR_NAME / BGM_DIR_NAME, "series")
    global_root = Path(assets_dir).expanduser() if assets_dir else assets_root()
    _scan(global_root / BGM_DIR_NAME, "global")
    return tracks


def resolve_scene_bgm_path(
    scene: StoryboardScene,
    *,
    series_dir: Path,
    series_config: SeriesConfig,
    settings: AppConfig,
    assets_dir: str | Path | None = None,
) -> tuple[Path | None, float]:
    """解析单幕 BGM 的实际文件与增益，返回 ``(path | None, gain_db)``。

    决策顺序：

    1. ``scene.bgm`` 为 ``none``/``silent`` → 本幕显式静音 ``(None, gain)``；
    2. ``scene.bgm`` 是具体文件名 → 作品曲库优先、全局曲库兜底，再按裸路径；
    3. ``scene.bgm`` 为空（自动）→ 先按 ``bgm_mood`` 同名命中（如
       ``sad_piano.mp3``），否则回退作品级配置与全局默认 BGM。

    增益优先取幕级 ``bgm_gain_db``，缺省用渲染配置 ``render.bgm_gain_db``。
    """
    gain = (
        float(scene.bgm_gain_db)
        if scene.bgm_gain_db is not None
        else float(settings.render.bgm_gain_db)
    )
    series_bgm_dir = series_dir / ASSETS_DIR_NAME / BGM_DIR_NAME
    global_root = Path(assets_dir).expanduser() if assets_dir else assets_root()
    global_bgm_dir = global_root / BGM_DIR_NAME
    choice = (scene.bgm or "").strip()

    if choice.lower() in {"none", "silent"}:
        return None, gain

    if choice:
        hit = resolve_audio_asset(series_bgm_dir, choice)
        if hit is None:
            hit = resolve_audio_asset(global_bgm_dir, choice)
        if hit is None:
            candidate = Path(choice)
            hit = candidate if candidate.is_absolute() else series_dir / candidate
            if not hit.is_file():
                print(f"[s7] 警告：幕 {scene.scene_id} 指定的 BGM {choice!r} 不存在，回退自动配乐")
                hit = None
        if hit is not None:
            return hit, gain

    # 自动模式：先按情绪档同名命中（作品级优先，再全局）。
    mood = (scene.bgm_mood or "").strip()
    if mood:
        hit = resolve_audio_asset(series_bgm_dir, mood)
        if hit is None:
            hit = resolve_audio_asset(global_bgm_dir, mood)
        if hit is not None:
            return hit, gain

    configured = (series_config.bgm or "").strip() if series_config else ""
    if configured:
        candidate = Path(configured)
        hit = candidate if candidate.is_absolute() else series_dir / candidate
        if hit.is_file():
            return hit, gain
    default_hit = resolve_default_bgm(settings, assets_dir=assets_dir)
    return default_hit, gain


@dataclass(frozen=True, slots=True)
class BgmSpan:
    """正文时间轴上的一段 BGM（毫秒，相对正文 0 点；允许负起点覆盖封页）。"""

    start_ms: int
    end_ms: int
    bgm_path: Path | None
    gain_db: float


def load_beat_scene_map(episode_dir: Path) -> dict[str, str]:
    """读出「解说句 → 镜头组（幕）」映射（Patch v4.13）。

    幕编排与分句画面解耦后，同一格漫画可以被多句解说复用，BGM 归属幕必须
    以剧本显式记录的 ``scene_id`` 为准，否则改一下 ``target_panel_ids``
    就会让整幕的 BGM 串到隔壁去。读不到剧本时返回空表（上层回退按分镜归属）。
    """
    script_path = Path(episode_dir) / "04_script" / "script.json"
    if not script_path.is_file():
        return {}
    try:
        payload = json.loads(script_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    mapping: dict[str, str] = {}
    for beat in payload.get("beats") or []:
        if not isinstance(beat, dict):
            continue
        beat_id = str(beat.get("beat_id") or "").strip()
        scene_id = str(beat.get("scene_id") or "").strip()
        if beat_id and scene_id:
            mapping[beat_id] = scene_id
    return mapping


def build_scene_bgm_spans(
    storyboard: EpisodeStoryboard,
    timeline: RenderTimeline,
    *,
    series_dir: Path,
    series_config: SeriesConfig,
    settings: AppConfig,
    assets_dir: str | Path | None = None,
    cover_duration_ms: int = 0,
    outro_duration_ms: int = 0,
    beat_scene_map: dict[str, str] | None = None,
) -> list[BgmSpan]:
    """按启用幕把正文 ``[0, total_duration_ms]`` 连续切成若干 :class:`BgmSpan`。

    * ``timeline.scenes`` 的归属幕按 **beat → scene_id** 优先判定
      （Patch v4.13：幕与分句画面已解耦，同一分镜可被多句复用），
      没有 ``scene_id`` 时才回退到按 ``panel_id`` 命中幕；
    * 时间格对不上任何启用幕时归入相邻前幕（开头悬空归第一幕），保证区间无空洞；
    * 相邻幕若解析出同一文件且增益（保留 1 位小数）相同，自动合并；
    * 首段向前含封页时长（负起点）、末段向后含结尾时长，由混音环节夹取。
    """
    active_scenes = [
        scene
        for scene in storyboard.scenes
        if scene.enabled and scene.panel_ids
    ]
    if not active_scenes:
        return []

    panel_owner: dict[str, StoryboardScene] = {}
    for scene in active_scenes:
        for panel_id in scene.panel_ids:
            panel_owner.setdefault(panel_id, scene)

    scene_owner: dict[str, StoryboardScene] = {
        scene.scene_id: scene for scene in active_scenes
    }
    # Patch v4.13：解说句 → 幕（只保留真实存在的幕）。
    beat_owner: dict[str, StoryboardScene] = {}
    for beat_id, scene_id in (beat_scene_map or {}).items():
        scene = scene_owner.get(scene_id)
        if scene is not None:
            beat_owner[beat_id] = scene

    resolved: dict[str, tuple[Path | None, float]] = {
        scene.scene_id: resolve_scene_bgm_path(
            scene,
            series_dir=series_dir,
            series_config=series_config,
            settings=settings,
            assets_dir=assets_dir,
        )
        for scene in active_scenes
    }

    total_ms = max(0, int(timeline.total_duration_ms or 0))
    if total_ms <= 0:
        return []

    # 1) 时间格按出现顺序归组到 owner（None = 没对上任何启用幕）。
    raw: list[tuple[int, int, StoryboardScene | None]] = []
    for tl_scene in sorted(timeline.scenes or [], key=lambda item: int(item.start_ms)):
        owner = beat_owner.get(tl_scene.beat_id) or panel_owner.get(tl_scene.panel_id)
        start = max(0, int(tl_scene.start_ms))
        end = min(total_ms, int(tl_scene.end_ms))
        if end <= start:
            continue
        if raw and raw[-1][2] is owner:
            prev_start, _prev_end, prev_owner = raw[-1]
            raw[-1] = (prev_start, end, prev_owner)
        else:
            raw.append((start, end, owner))
    if not raw:
        return []

    # 2) 悬空段归并：开头的 None 归第一幕，其余 None 归前一幕。
    first_owner = next((owner for _, _, owner in raw if owner is not None), None)
    if first_owner is None:
        return []
    last_owner: StoryboardScene | None = None
    filled: list[tuple[int, int, StoryboardScene]] = []
    for start, end, owner in raw:
        if owner is None:
            owner = last_owner or first_owner
        filled.append((start, end, owner))
        last_owner = owner

    # 3) 用 owner 切换点把时间轴切成连续无空洞区间 [boundary[i], boundary[i+1])。
    boundaries: list[tuple[int, StoryboardScene]] = []
    current: StoryboardScene | None = None
    for start, _end, owner in filled:
        if owner is not current:
            boundaries.append((start, owner))
            current = owner

    spans: list[BgmSpan] = []
    for index, (start, owner) in enumerate(boundaries):
        end = boundaries[index + 1][0] if index + 1 < len(boundaries) else total_ms
        path, gain = resolved[owner.scene_id]
        spans.append(BgmSpan(start, end, path, gain))

    # 4) 相邻同曲同增益合并。
    merged: list[BgmSpan] = []
    for span in spans:
        if (
            merged
            and merged[-1].bgm_path == span.bgm_path
            and round(merged[-1].gain_db, 1) == round(span.gain_db, 1)
        ):
            prev = merged[-1]
            merged[-1] = BgmSpan(prev.start_ms, span.end_ms, prev.bgm_path, prev.gain_db)
        else:
            merged.append(span)

    # 5) 封页/结尾向外扩展。
    cover_ms = max(0, int(cover_duration_ms))
    outro_ms = max(0, int(outro_duration_ms))
    if merged:
        first = merged[0]
        merged[0] = BgmSpan(first.start_ms - cover_ms, first.end_ms, first.bgm_path, first.gain_db)
        last = merged[-1]
        merged[-1] = BgmSpan(last.start_ms, last.end_ms + outro_ms, last.bgm_path, last.gain_db)
    return merged


def _bgm_span_neighbours(
    spans: Sequence[BgmSpan], index: int
) -> tuple[BgmSpan | None, BgmSpan | None]:
    """取相邻 span（跳过不存在的索引）。"""
    prev_span = spans[index - 1] if index > 0 else None
    next_span = spans[index + 1] if index + 1 < len(spans) else None
    return prev_span, next_span


def synthesize_multi_bgm_wav(
    spans: Sequence[BgmSpan],
    *,
    total_s: float,
    out_path: Path,
    ffmpeg_bin: str = "ffmpeg",
    crossfade_ms: int = DEFAULT_BGM_CROSSFADE_MS,
) -> Path | None:
    """把多幕 BGM 按绝对时间轴预合成一条立体声 WAV。

    方案：每条非静音 :class:`BgmSpan` 独立成轨，在跨幕边界两侧各扩展半个
    重叠区并做 ``afade`` 淡入淡出，``adelay`` 落到绝对时间点后多路
    ``amix`` 混合；静音幕不生成轨道，混合后该时段自然无声。

    * 相邻都是非静音且曲目不同：单边扩展
      ``min(crossfade_ms, 邻段时长*0.35, 本段时长*0.35) // 2``；
    * 邻段是静音或位于片头片尾：本段做不超过 700ms 的自身淡变；
    * 全部 span 都静音时返回 ``None``，调用方按「无 BGM」处理。

    **响度归一为什么放在单文件预处理阶段**：``loudnorm`` 是「把整体响度拉到
    目标值」的滤镜，一旦放在多轨总线或各轨内部，各幕自己设的 ``volume``
    降增益会被重新拉回 -16 LUFS（实测 -14dB 被拉回 -15.3dB，直接盖过人声）；
    而放在轨内且其后紧跟 ``adelay`` 时，ffmpeg 9 收到有限流 EOF 会提前透传
    结束信号，导致大延迟轨的缓冲样本不被 flush（整轨丢失）。所以这里改为：
    每首曲目先**单独**做一次 ``loudnorm`` 预处理（无 ``adelay``，两个坑都避开），
    多轨阶段只做 ``volume`` / ``afade`` / ``adelay`` 成型，混合后不再归一化。
    """
    total_ms = max(1, int(round(total_s * 1000)))
    clipped: list[BgmSpan] = []
    for span in spans:
        start = max(0, int(span.start_ms))
        end = min(total_ms, int(span.end_ms))
        if end > start:
            clipped.append(BgmSpan(start, end, span.bgm_path, span.gain_db))
    if not clipped:
        return None
    if all(span.bgm_path is None for span in clipped):
        return None

    out_path.parent.mkdir(parents=True, exist_ok=True)

    # ---- 步骤一：去重后的每首曲目单独做一次响度归一预处理 ----
    unique_paths: list[Path] = []
    for span in clipped:
        if span.bgm_path is not None and span.bgm_path not in unique_paths:
            unique_paths.append(span.bgm_path)

    norm_dir = Path(
        tempfile.mkdtemp(dir=str(out_path.parent), prefix=".bgm_norm_")
    )
    try:
        norm_map: dict[Path, Path] = {}
        for index, source in enumerate(unique_paths):
            norm_path = norm_dir / f"norm_{index}.wav"
            run_ffmpeg(
                [
                    "-y",
                    "-hide_banner",
                    "-i",
                    str(source),
                    "-ar",
                    str(_AUDIO_RATE),
                    "-ac",
                    "2",
                    "-af",
                    "loudnorm=I=-16:TP=-1.5:LRA=11",
                    "-c:a",
                    "pcm_s16le",
                    str(norm_path),
                ],
                ffmpeg_bin=ffmpeg_bin,
            )
            norm_map[source] = norm_path

        # ---- 步骤二：多轨按绝对时间轴成型 ----
        args: list[str] = ["-y", "-hide_banner"]
        tracks: list[dict[str, float | int | str]] = []
        for index, span in enumerate(clipped):
            if span.bgm_path is None:
                continue
            prev_span, next_span = _bgm_span_neighbours(clipped, index)
            duration_ms = span.end_ms - span.start_ms

            def _half_extent(neighbour: BgmSpan | None) -> int:
                if neighbour is None or neighbour.bgm_path is None:
                    return 0
                neighbour_duration = max(1, neighbour.end_ms - neighbour.start_ms)
                return max(
                    0,
                    min(
                        int(crossfade_ms),
                        int(neighbour_duration * 0.35),
                        int(duration_ms * 0.35),
                    )
                    // 2,
                )

            left_ext = _half_extent(prev_span)
            right_ext = _half_extent(next_span)
            # 夹取到整片时间轴之内。
            left_ext = min(left_ext, span.start_ms)
            right_ext = min(right_ext, total_ms - span.end_ms)
            track_start = span.start_ms - left_ext
            track_end = span.end_ms + right_ext
            track_duration_ms = track_end - track_start

            # 淡变时长：跨曲重叠区两侧各 ext，总重叠 2*ext；静音/边界侧 <=700ms。
            fade_in_ms = (2 * left_ext) if left_ext > 0 else min(_BGM_SILENT_FADE_MS, duration_ms)
            fade_out_ms = (
                2 * right_ext if right_ext > 0 else min(_BGM_SILENT_FADE_MS, duration_ms)
            )
            fade_in_ms = min(fade_in_ms, track_duration_ms)
            fade_out_ms = min(fade_out_ms, track_duration_ms - fade_in_ms)

            args += ["-stream_loop", "-1", "-i", str(norm_map[span.bgm_path])]
            tracks.append(
                {
                    "index": len(tracks),
                    "delay": track_start,
                    "duration_s": track_duration_ms / 1000.0,
                    "fade_in_ms": fade_in_ms,
                    "fade_out_ms": fade_out_ms,
                    "gain_db": span.gain_db,
                }
            )

        chains: list[str] = []
        labels: list[str] = []
        for track in tracks:
            idx = int(track["index"])
            delay = int(track["delay"])
            duration_s = float(track["duration_s"])
            chain = (
                f"[{idx}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
                f"channel_layouts={_AUDIO_LAYOUT},atrim=0:{duration_s:.3f},"
                f"volume={float(track['gain_db']):.1f}dB"
            )
            fade_in_ms = int(track["fade_in_ms"])
            fade_out_ms = int(track["fade_out_ms"])
            if fade_in_ms > 0:
                chain += f",afade=t=in:st=0:d={fade_in_ms / 1000.0:.3f}"
            if fade_out_ms > 0:
                out_start = max(0.0, duration_s - fade_out_ms / 1000.0)
                chain += f",afade=t=out:st={out_start:.3f}:d={fade_out_ms / 1000.0:.3f}"
            chain += f",adelay={delay}|{delay},apad,atrim=0:{total_s:.3f}[bm{idx}]"
            chains.append(chain)
            labels.append(f"bm{idx}")

        mixed, mix_chains = _mix_labels(labels, prefix="bm")
        chains.extend(mix_chains)
        # 总线上**不再**做 loudnorm：各幕的降增益必须原样保留。
        chains.append(f"[{mixed}]apad,atrim=0:{total_s:.3f}[bgmout]")
        args += ["-filter_complex", ";".join(chains)]
        args += [
            "-map",
            "[bgmout]",
            "-c:a",
            "pcm_s16le",
            "-ar",
            str(_AUDIO_RATE),
            "-ac",
            "2",
            str(out_path),
        ]
        run_ffmpeg(args, ffmpeg_bin=ffmpeg_bin)
    finally:
        shutil.rmtree(norm_dir, ignore_errors=True)
    return out_path


def _beat_start_map(scenes: Sequence[TimelineScene], clips: Sequence[Any]) -> dict[str, int]:
    """beat_id → 音频起始毫秒（**只含有落点的 beat**）。

    **为什么从场景反推**：``AudioClipMeta`` 里没有绝对时间，
    但 Stage 6 保证「一个 beat 的所有场景共享同一个起点」，
    所以用该 beat 第一个场景的 ``start_ms`` 作为音频落点。

    **Patch v4.81（去掉兜底落点）**：旧实现会给「有音频条目、时间轴里却没有
    对应场景」的片段塞一个 cursor 兜底值（cursor 从 0 起算）——排在清单最前的
    那条就落在 **0 秒 = 片头**，于是这句旁白会凭空出现在成片开头：画面没有、
    字幕没有、它自己的位置还是静音，而整条链路一声不吭。
    现在这类片段**不进落点表**，由 :func:`_prepare_audio` 显式跳过 + 计数告警
    （宁可这句没声音，也不能插到片头）。
    """
    starts: dict[str, int] = {}
    for scene in scenes:
        starts.setdefault(str(scene.beat_id), int(scene.start_ms))
    return starts


def _measure_audio_lufs_impl(
    audio_path: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    cache: dict[str, float | None] | None = None,
) -> float | None:
    """测量音频的**有效响度**（LUFS）；完全测不出时返回 ``None``。

    **为什么必须先掐掉前导静音**：素材常带几百毫秒到几秒的静音，直接
    ``ebur128`` 会把静音算进积分窗口，响度被系统性拉低——于是「按目标
    响度校准」退化成「按静音占比乱校准」。长延迟的音效尤其明显：同一段
    素材落在不同时刻，电平会差出好几 dB。

    因此测量链固定为 ``silenceremove=start_periods=1:start_threshold=-45dB``
    + ``ebur128=peak=true``：先掐前导静音再量。

    * 优先取积分响度 ``I``；
    * 极短音频（积分窗口填不满）退回「最大瞬时响度 ``M``」；
    * **全静音 / 解析失败 / 文件缺失 → 返回 ``None``**（Patch v4.38 修正）。

    Patch v4.38 修正：以前这里回退 ``0.0``，而调用方把 ``0.0`` 当成「实测
    响度」去算校准增益，等于给一条**完全无声**的素材硬塞 ``-16dB`` 的偏置
    （等于把底噪放大）。现在改成返回 ``None``，调用方一律按「不校准」处理。

    ``cache`` 按文件路径缓存：同一次备音里同一条素材只测一次。
    """
    key = str(audio_path)
    if cache is not None and key in cache:
        return cache[key]

    measured: float | None = None
    try:
        completed = subprocess.run(
            [
                str(ffmpeg_bin), "-hide_banner", "-nostats",
                "-i", str(audio_path),
                "-af",
                "silenceremove=start_periods=1:start_threshold=-45dB,"
                "ebur128=peak=true",
                "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        stderr = completed.stderr or ""
        summary = _EBUR128_SUMMARY_RE.search(stderr)
        integrated = float(summary.group(1)) if summary else None
        moments = [
            float(match.group(1))
            for match in _EBUR128_FRAME_RE.finditer(stderr)
        ]
        max_momentary = max(moments) if moments else None
        if integrated is not None and integrated > -60.0:
            measured = integrated
        elif max_momentary is not None and max_momentary > -60.0:
            measured = max_momentary
    except (OSError, subprocess.SubprocessError, ValueError):
        measured = None

    if cache is not None:
        cache[key] = measured
    return measured


def _parse_loudnorm_stats(text: str) -> dict[str, float] | None:
    """解析 ``loudnorm=print_format=json`` 打到 stderr 的实测数据。

    解析不出来就返回 ``None``（调用方据此降级为「直接用预混结果」）。
    """
    if not text:
        return None
    for match in _LOUDNORM_JSON_RE.findall(text):
        try:
            payload = json.loads(match)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        stats: dict[str, float] = {}
        for key, value in payload.items():
            try:
                stats[str(key)] = float(value)
            except (TypeError, ValueError):
                continue
        if stats:
            return stats
    return None


def _prepare_audio(
    timeline: RenderTimeline,
    *,
    episode_dir: Path,
    work_dir: Path,
    total_s: float,
    bgm_path: Path | None,
    bgm_gain_db: float,
    ffmpeg_bin: str,
    sfx_events: Sequence[SfxEvent] = (),
    enable_sfx: bool = True,
    sfx_gain_db: float = DEFAULT_SFX_GAIN_DB,
    inline_sfx_gain_db: float = DEFAULT_INLINE_SFX_GAIN_DB,
    assets_dir: Path | None = None,
    audio_offset_ms: int = 0,
    bgm_fade_in_ms: int = 0,
    bgm_fade_out_ms: int = 0,
    bgm_pre_mixed: bool = False,
    report: dict[str, Any] | None = None,
) -> tuple[Path, Path | None, Path | None]:
    """调用 A「备音」：产出人声轨、BGM 轨与音效轨。

    返回 ``(voice.wav, bgm.wav | None, sfx.wav | None)``。

    **为什么先落盘再进成片调用**：``sidechaincompress`` 的侧链输入只能取自输入文件流，
    人声轨必须是真实文件才能作为闪避触发器。

    Patch v4.5：``audio_offset_ms`` 把所有人声/音效落点整体后移（给封页引导留白）；
    ``bgm_fade_in_ms`` / ``bgm_fade_out_ms`` 在 BGM 轨首尾加平滑 ``afade``。
    三个参数全为 0（默认）时滤镜链与历史行为完全一致。

    Patch v4.7：``bgm_pre_mixed=True`` 表示 ``bgm_path`` 已是多幕预合成的全长
    WAV（内含响度归一、分幕增益与交叉淡化），此时不再 ``-stream_loop``、
    不再重复施加 ``loudnorm`` / ``volume``，只保留格式规范与 v4.5 首尾淡变。
    """
    audio_offset_ms = max(0, int(audio_offset_ms))
    voice_path = work_dir / "voice.wav"
    bgm_norm_path = work_dir / "bgm.wav"
    sfx_norm_path = work_dir / "sfx.wav"

    clips = list(timeline.audios or [])
    starts = _beat_start_map(timeline.scenes or [], clips)

    usable: list[tuple[Path, int]] = []
    missing_scene: list[str] = []
    missing_file: list[str] = []
    for clip in clips:
        beat_id = str(getattr(clip, "beat_id", "") or "")
        start = starts.get(beat_id)
        if start is None:
            # Patch v4.81：时间轴里没有这条 beat 的场景 → 它没有合法落点。
            # 旧实现这里兜底成 0 秒，等于把这句旁白插到**片头**；现在跳过（静音），
            # 并在日志与 render_meta 里点名，绝不静默。
            missing_scene.append(beat_id or "?")
            continue
        resolved = _resolve_audio_path(getattr(clip, "audio_path", ""), episode_dir)
        if resolved is None:
            # 缺音频不阻断渲染：画面照常出片，只是这句没有配音。
            print(f"[s7] 警告：找不到音频 {getattr(clip, 'audio_path', '')!r}，该 beat 静音处理")
            missing_file.append(beat_id or "?")
            continue
        usable.append((resolved, int(start) + audio_offset_ms))

    if missing_scene:
        print(
            f"[s7] 警告：{len(missing_scene)} 条旁白在时间轴里没有画面落点"
            f"（{', '.join(missing_scene[:8])}{' …' if len(missing_scene) > 8 else ''}），"
            "已静音处理（不再兜底到片头）"
        )
    if report is not None:
        report["audio_without_scene"] = len(missing_scene)
        report["audio_missing_file"] = len(missing_file)
        report["audio_beats_without_scene"] = list(missing_scene[:20])

    # ---- 音效轨（Patch v3.1 Patch 11 B4）----
    sfx_inputs: list[tuple[Path, int, float, str]] = []
    if enable_sfx:
        for event in sfx_events or []:
            key = str(getattr(event, "sfx_key", "") or "").strip()
            if not key:
                continue
            asset = resolve_sfx_asset(key, assets_dir=assets_dir)
            if asset is None:
                print(f"[s7] 警告：找不到音效素材 {key!r}，该音效跳过")
                continue
            source = str(getattr(event, "source", "beat") or "beat")
            gain = sfx_gain_db
            event_gain = getattr(event, "gain_db", None)
            if (
                event_gain is not None
                and float(event_gain) != _SFX_EVENT_SCHEMA_DEFAULT_GAIN
            ):
                # 事件显式给了不同于 schema 默认值的音量就用它，否则以渲染配置为准。
                gain = float(event_gain)
            elif source == "inline":
                # Patch v4.41：句内内联音效降一档——它和人声同段共存。
                gain = inline_sfx_gain_db
            sfx_inputs.append(
                (
                    asset,
                    max(0, int(getattr(event, "start_ms", 0) or 0)) + audio_offset_ms,
                    float(gain),
                    source,
                )
            )

    # Patch 14：显性混音日志——bgm 文件名/增益与 sfx 实际可用数/事件总数一眼可查，
    # 素材缺失或 enable_sfx=False 时 usable 会小于 total，配合上方警告定位漏播音效。
    bgm_label = bgm_path.name if bgm_path is not None else "NONE"
    inline_count = sum(
        1
        for event in (sfx_events or ())
        if str(getattr(event, "source", "beat") or "beat") == "inline"
    )
    print(
        f"[s7] 音频混合：bgm={bgm_label} ({float(bgm_gain_db):.1f}dB), "
        f"sfx={len(sfx_inputs)}/{len(tuple(sfx_events or ()))} 条"
        + (f"（其中内联 {inline_count} 条按 {float(inline_sfx_gain_db):.1f}dB 降档）" if inline_count else "")
    )

    args: list[str] = ["-y", "-hide_banner"]
    for path, _ in usable:
        args += ["-i", str(path)]
    bgm_index = len(usable)
    if bgm_path is not None:
        if bgm_pre_mixed:
            # Patch v4.7：预合成 WAV 已是整片全长，直接顺序读取即可。
            args += ["-i", str(bgm_path)]
        else:
            # -stream_loop -1 让短 BGM 循环铺满整条片，末尾由 atrim 精确截断。
            args += ["-stream_loop", "-1", "-i", str(bgm_path)]
    sfx_base = len(usable) + (1 if bgm_path is not None else 0)
    for path, _start, _gain, _source in sfx_inputs:
        args += ["-i", str(path)]

    chains: list[str] = []
    labels: list[str] = []
    for index, (_, start) in enumerate(usable):
        chains.append(
            f"[{index}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
            f"channel_layouts={_AUDIO_LAYOUT},adelay={start}|{start},"
            f"apad,atrim=0:{total_s:.3f}[va{index}]"
        )
        labels.append(f"va{index}")

    if labels:
        mixed, mix_chains = _mix_labels(labels, prefix="v")
        chains.extend(mix_chains)
        chains.append(f"[{mixed}]apad,atrim=0:{total_s:.3f}[voice]")
    else:
        # 没有可用人声也要留一条静音轨，成片始终带 AAC 音轨。
        chains.append(f"anullsrc=r={_AUDIO_RATE}:cl={_AUDIO_LAYOUT}:d={total_s:.3f}[voice]")

    if bgm_path is not None:
        if bgm_pre_mixed:
            # Patch v4.7：多幕预合成轨已含 loudnorm/分幕增益/交叉淡化，
            # 这里只规范采样格式并截到整片时长，v4.5 首尾 afade 仍可叠加。
            bgm_filters = (
                f"[{bgm_index}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
                f"channel_layouts={_AUDIO_LAYOUT},apad,atrim=0:{total_s:.3f}"
            )
        else:
            # Patch 14：先 loudnorm 响度归一（统一各来源 BGM 的音量基线）再降增益，
            # 顺序保持「loudnorm → volume=bgm_gain_db → sidechaincompress」。
            # Patch v4.5：atrim 之后按需追加首尾 afade（封页渐入 / 结尾随画面同步淡出）。
            bgm_filters = (
                f"[{bgm_index}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
                f"channel_layouts={_AUDIO_LAYOUT},loudnorm=I=-16:TP=-1.5:LRA=11,"
                f"volume={float(bgm_gain_db):.1f}dB,"
                f"apad,atrim=0:{total_s:.3f}"
            )
        total_ms = max(1, int(round(total_s * 1000)))
        fade_in_ms = min(max(0, int(bgm_fade_in_ms)), total_ms // 2)
        fade_out_ms = min(max(0, int(bgm_fade_out_ms)), total_ms - fade_in_ms)
        if fade_in_ms > 0:
            bgm_filters += f",afade=t=in:st=0:d={fade_in_ms / 1000.0:.3f}"
        if fade_out_ms > 0:
            out_start_s = max(0.0, (total_ms - fade_out_ms) / 1000.0)
            bgm_filters += (
                f",afade=t=out:st={out_start_s:.3f}:d={fade_out_ms / 1000.0:.3f}"
            )
        bgm_filters += "[bgm]"
        chains.append(bgm_filters)

    sfx_labels: list[str] = []
    lufs_cache: dict[str, float | None] = {}
    for offset, (path, start, gain, source) in enumerate(sfx_inputs):
        # Patch v4.37：SFX 整形链改成「先量有效响度 → 校准 → 叠加配置增益
        # → 淡入保护 → 限幅防爆音 → 最后才 adelay 对齐事件时间点」。
        #
        # **为什么不再用 dynaudnorm**：旧链是「adelay → dynaudnorm → volume」，
        # dynaudnorm 会把前导静音当成「素材本身电平低」，于是越抬越响——同一条
        # 素材落在不同时刻的音量完全对不上（长延迟的音效能差出十几 dB）。
        # 现在改成「先量去静音后的有效响度再校准」，落点只影响时间、不影响电平。
        measured = _measure_audio_lufs(path, ffmpeg_bin=ffmpeg_bin, cache=lufs_cache)
        # Patch v4.38：测不出响度（无声素材 / 文件缺失）时**不做校准**，
        # 绝不能把 0.0 当成实测值去算 -16dB 的偏置（那等于放大底噪）。
        if measured is None:
            calibration = 0.0
        else:
            calibration = max(
                -_SFX_CALIBRATION_LIMIT_DB,
                min(_SFX_CALIBRATION_LIMIT_DB, _SFX_TARGET_LUFS - measured),
            )
        chain = (
            f"[{sfx_base + offset}:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
            f"channel_layouts={_AUDIO_LAYOUT},"
            f"volume={calibration:.1f}dB,volume={gain:.1f}dB,"
        )
        try:
            material_ms = probe_duration_ms(path, ffmpeg_bin=ffmpeg_bin)
        except (RenderError, OSError, subprocess.SubprocessError):
            material_ms = 0
        if material_ms > 20:
            # 5ms 淡入：去掉数字采样首帧的咔哒声。
            chain += "afade=t=in:st=0:d=0.005,"
        # Patch v4.46：单次触发时长护栏——超长素材（旧库里的整段录音 /
        # 用户上传的环境音）在限幅之前先裁断并加尾淡出，避免一个音效播穿
        # 后面好几句台词、把 BGM 和人声一起压住。
        max_play_ms = (
            _SFX_MAX_PLAY_INLINE_MS if source == "inline" else _SFX_MAX_PLAY_BEAT_MS
        )
        if material_ms > max_play_ms:
            trim_s = max_play_ms / 1000.0
            fade_s = min(_SFX_PLAY_FADE_OUT_S, trim_s * 0.5)
            chain += (
                f"atrim=0:{trim_s:.3f},asetpts=PTS-STARTPTS,"
                f"afade=t=out:st={max(0.0, trim_s - fade_s):.3f}:d={fade_s:.3f},"
            )
        chain += (
            f"alimiter=limit={_SFX_LIMIT}:attack=2:release=40,"
            f"adelay={start}|{start},"
            f"apad,atrim=0:{total_s:.3f}[sx{offset}]"
        )
        chains.append(chain)
        sfx_labels.append(f"sx{offset}")
    if sfx_labels:
        mixed_sfx, sfx_chains = _mix_labels(sfx_labels, prefix="s")
        chains.extend(sfx_chains)
        chains.append(f"[{mixed_sfx}]apad,atrim=0:{total_s:.3f}[sfx]")

    args += ["-filter_complex", ";".join(chains)]
    args += ["-map", "[voice]", "-c:a", "pcm_s16le", "-ar", str(_AUDIO_RATE), "-ac", "2", str(voice_path)]
    if bgm_path is not None:
        args += ["-map", "[bgm]", "-c:a", "pcm_s16le", "-ar", str(_AUDIO_RATE), "-ac", "2", str(bgm_norm_path)]
    if sfx_labels:
        args += ["-map", "[sfx]", "-c:a", "pcm_s16le", "-ar", str(_AUDIO_RATE), "-ac", "2", str(sfx_norm_path)]

    run_ffmpeg(args, ffmpeg_bin=ffmpeg_bin)

    # Patch v4.37：人声总线偏差校验。整话人声偏离 _VOICE_TARGET_LUFS 超过
    # _VOICE_LUFS_TOLERANCE 时线性微调并过限幅；正常范围内**保持原样**，
    # 不做无谓的二次重算（全片重算一次人声轨并不便宜）。
    voice_lufs = _measure_audio_lufs(voice_path, ffmpeg_bin=ffmpeg_bin, cache=lufs_cache)
    if (
        voice_lufs is not None
        and abs(voice_lufs - _VOICE_TARGET_LUFS) > _VOICE_LUFS_TOLERANCE
    ):
        correction = max(
            -_VOICE_CORRECTION_LIMIT_DB,
            min(_VOICE_CORRECTION_LIMIT_DB, _VOICE_TARGET_LUFS - voice_lufs),
        )
        corrected = work_dir / "voice_corrected.wav"
        run_ffmpeg(
            [
                "-y", "-hide_banner",
                "-i", str(voice_path),
                "-af",
                f"volume={correction:.2f}dB,"
                f"alimiter=limit={_SFX_LIMIT}:attack=2:release=40",
                "-c:a", "pcm_s16le", "-ar", str(_AUDIO_RATE), "-ac", "2",
                str(corrected),
            ],
            ffmpeg_bin=ffmpeg_bin,
        )
        shutil.copyfile(corrected, voice_path)
        print(
            f"[s7] 人声总线校准：实测 {voice_lufs:.1f} LUFS → 目标 "
            f"{_VOICE_TARGET_LUFS:.1f} LUFS（修正 {correction:+.2f}dB）"
        )

    return (
        voice_path,
        (bgm_norm_path if bgm_path is not None else None),
        (sfx_norm_path if sfx_labels else None),
    )


def _mix_and_master_audio(
    *,
    voice_path: Path,
    bgm_path: Path | None,
    sfx_path: Path | None,
    total_s: float,
    work_dir: Path,
    ffmpeg_bin: str = "ffmpeg",
    fast_draft: bool = False,
) -> Path:
    """把三条备音轨混成**一条整片母带**，返回 ``master.wav``。

    **为什么要有整片母带**：旧链路是「每个分段各自跑一次 sidechaincompress
    + 多路 amix」，分段与分段之间的闪避深度会随各段自身响度轻微跳变，听感
    上像「一段一段的」。整片只混一次，闪避曲线与总线动态在整条时间轴上连续。

    **双源侧链闪避**：人声 + 音效两路都能压 BGM。做法是先合成一条触发控制轨
    ``duck_trigger.wav``（人声 + 放大 3dB 的音效），再用它去闪避 BGM；没有
    音效时直接用人声当侧链。

    **两遍 loudnorm**：Pass 1 量出实测值（``print_format=json``），Pass 2 带
    ``linear=true`` 线性归一到 -14 LUFS。Pass 2 必须显式指定 ``-ar 44100
    -ac 2 -c:a pcm_s16le``——否则 loudnorm 会把采样率抬到 192kHz，文件体积
    直接翻几倍。

    全静音 / 解析异常时**平滑降级**：直接复制 ``pre_master.wav`` 为
    ``master.wav``，绝不抛异常把整条渲染打断。

    **Patch v4.52（草稿档）**：``fast_draft=True`` 时**跳过两遍 loudnorm**
    （那是整条链路里最慢的一步），直接把 ``pre_master.wav`` 复制为
    ``master.wav``。混音本身（人声 + 双源侧链 BGM + SFX + alimiter）照旧执行，
    因此草稿里仍能听清真实的配音、音效与 BGM 平衡——审片要听的正是这个。
    """
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    pre_master = work_dir / "pre_master.wav"
    master_path = work_dir / "master.wav"

    # ---- 1. 双源侧链：合成触发控制轨 ----
    trigger_path: Path | None = None
    bgm_source = bgm_path
    if bgm_path is not None:
        if sfx_path is not None:
            trigger_path = work_dir / "duck_trigger.wav"
            run_ffmpeg(
                [
                    "-y", "-hide_banner",
                    "-i", str(voice_path),
                    "-i", str(sfx_path),
                    "-filter_complex",
                    f"[0:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
                    f"channel_layouts={_AUDIO_LAYOUT}[v];"
                    f"[1:a]aformat=sample_fmts=fltp:sample_rates={_AUDIO_RATE}:"
                    f"channel_layouts={_AUDIO_LAYOUT},"
                    f"volume={_DUCK_TRIGGER_SFX_BOOST_DB:.1f}dB[s];"
                    f"[v][s]amix=inputs=2:duration=first:normalize=0[dt]",
                    "-map", "[dt]",
                    "-c:a", "pcm_s16le", "-ar", str(_AUDIO_RATE), "-ac", "2",
                    str(trigger_path),
                ],
                ffmpeg_bin=ffmpeg_bin,
            )
        else:
            trigger_path = voice_path

        # sidechaincompress 的侧链必须是**输入文件流**（图内 label 不接受），
        # 所以先把闪避结果落盘成真实 WAV。
        ducked = work_dir / "bgm_ducked.wav"
        run_ffmpeg(
            [
                "-y", "-hide_banner",
                "-i", str(bgm_path),
                "-i", str(trigger_path),
                "-filter_complex",
                f"[0:a][1:a]sidechaincompress=threshold={_DUCK_THRESHOLD}:"
                f"ratio={_DUCK_RATIO}:"
                # sidechaincompress 的 attack / release 单位是**毫秒**
                # （``ffmpeg -h filter=sidechaincompress``：attack 0.01~2000 默认 20，
                # release 0.01~9000 默认 250）。
                # Patch v4.38 修正：v4.37 误按「秒」换算传了 0.025 / 0.350，
                # 那是 25 微秒 / 0.35 毫秒——压得死但每个音节都在抽水。
                # 现在按毫秒原值传 25 / 350。
                f"attack={_DUCK_ATTACK_MS}:"
                f"release={_DUCK_RELEASE_MS}[out]",
                "-map", "[out]",
                "-c:a", "pcm_s16le", "-ar", str(_AUDIO_RATE), "-ac", "2",
                str(ducked),
            ],
            ffmpeg_bin=ffmpeg_bin,
        )
        bgm_source = ducked

    # ---- 2. 总线预混（人声 + 闪避后 BGM + SFX）+ 限幅 ----
    mix_args: list[str] = ["-y", "-hide_banner"]
    mix_labels: list[str] = []
    mix_args += ["-i", str(voice_path)]
    mix_labels.append("0:a")
    index = 1
    if bgm_source is not None:
        mix_args += ["-i", str(bgm_source)]
        mix_labels.append(f"{index}:a")
        index += 1
    if sfx_path is not None:
        mix_args += ["-i", str(sfx_path)]
        mix_labels.append(f"{index}:a")
        index += 1

    mix_chain = "".join(f"[{label}]" for label in mix_labels)
    mix_chain += f"amix=inputs={len(mix_labels)}:duration=first:normalize=0,"
    mix_chain += f"alimiter=limit={_MASTER_LIMIT}:attack=5:release=60[out]"
    mix_args += [
        "-filter_complex", mix_chain,
        "-map", "[out]",
        "-c:a", "pcm_s16le", "-ar", str(_AUDIO_RATE), "-ac", "2",
        str(pre_master),
    ]
    run_ffmpeg(mix_args, ffmpeg_bin=ffmpeg_bin)

    # ---- Patch v4.52：草稿档跳过两遍 loudnorm（单遍快速混音）----
    if fast_draft:
        print("[s7] 母带（草稿档）：跳过两遍 loudnorm，直接使用预混结果")
        shutil.copyfile(pre_master, master_path)
        return master_path

    # ---- 3. 两遍 loudnorm 母带 ----
    loudnorm_base = (
        f"loudnorm=I={_MASTER_TARGET_LUFS}:TP={_MASTER_TRUE_PEAK}:LRA={_MASTER_LRA}"
    )
    stats: dict[str, float] | None = None
    try:
        completed = subprocess.run(
            [
                str(ffmpeg_bin), "-hide_banner", "-nostats",
                "-i", str(pre_master),
                "-af", f"{loudnorm_base}:print_format=json",
                "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        stats = _parse_loudnorm_stats(completed.stderr or "")
    except (OSError, subprocess.SubprocessError):
        stats = None

    input_i = (stats or {}).get("input_i")
    if stats is None or input_i is None or input_i <= -60.0:
        # 全静音 / 解析失败：平滑降级，直接用预混结果当母带。
        print("[s7] 母带：实测响度不可用，退化为预混结果（不做 loudnorm 归一）")
        shutil.copyfile(pre_master, master_path)
        return master_path

    # measured_* 必须落在 loudnorm 允许的区间内，否则 ffmpeg 会直接报错。
    measured_i = max(-99.0, min(0.0, float(stats.get("input_i", _MASTER_TARGET_LUFS))))
    measured_tp = max(-99.0, min(0.0, float(stats.get("input_tp", _MASTER_TRUE_PEAK))))
    measured_lra = max(1.0, min(50.0, float(stats.get("input_lra", _MASTER_LRA))))
    measured_thresh = max(-99.0, min(0.0, float(stats.get("input_thresh", -70.0))))
    offset = float(stats.get("target_offset", 0.0))

    pass2 = (
        f"{loudnorm_base}"
        f":measured_I={measured_i:.2f}:measured_TP={measured_tp:.2f}"
        f":measured_LRA={measured_lra:.2f}:measured_thresh={measured_thresh:.2f}"
        f":offset={offset:.2f}:linear=true"
    )
    try:
        run_ffmpeg(
            [
                "-y", "-hide_banner",
                "-i", str(pre_master),
                "-af", pass2,
                # 关键：显式钉死采样率/声道/编码，避免 loudnorm 升频到 192kHz。
                "-ar", str(_AUDIO_RATE),
                "-ac", "2",
                "-c:a", "pcm_s16le",
                str(master_path),
            ],
            ffmpeg_bin=ffmpeg_bin,
        )
    except RenderError:
        print("[s7] 母带：loudnorm 第二遍失败，退化为预混结果")
        shutil.copyfile(pre_master, master_path)
        return master_path

    print(
        f"[s7] 母带完成：{_MASTER_TARGET_LUFS:.1f} LUFS "
        f"（实测 {input_i:.1f} LUFS，修正 {offset:+.2f}dB）"
    )
    return master_path
