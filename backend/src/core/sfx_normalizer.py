"""Patch v4.46：音效素材标准化引擎。

统一的「入库预处理」与「体检」入口，供离线清洗脚本（
``backend/scripts/normalize_sfx_assets.py``）、Web 上传接口与
「一键标准化重整」接口共用：

* :func:`normalize_sfx_audio` —— 去前导/尾部静音 → 按包络档位裁剪到
  合理时长并加尾部淡出 → 归一到 ``-16 LUFS`` / ``TP=-1.5`` → 统一
  ``44100Hz / pcm_s16le``；
* :func:`probe_sfx_health` —— 量出时长、平均/峰值电平、LUFS 与采样率，
  并把 ``too_long`` / ``too_short`` / ``too_quiet`` / ``clipping_risk``
  四类异常标进 ``warnings``。

**为什么要有三档包络**：漫剧音效的「自然长度」差别极大——耳光/快门这类
瞬态只要一下，电话震动/心跳这类节奏信号需要 2 秒左右才听得出语义，转场
需要中间值。统一按同一个上限切会切坏两类；按档位切才不会把 30 秒素材整段
播进句中（旧库里有 33.2s 的手机震动，播出去会贯穿后续多句台词）。

本模块**只做纯工具**：不读写曲库 JSON、不依赖 schema、不关心 sfx key。
"""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

#: 瞬态冲击 / 道具（一下就没）：耳光、拳击、快门、摔门、玻璃碎、刀剑交击…
ENVELOPE_TRANSIENT = "transient"
#: 周期 / 持续动作（需要听出「在响」）：电话震动、心跳、钟表、雨中、掌声…
ENVELOPE_LOOP_CUE = "loop_cue"
#: 转场 / 短促连步（破空、闪回、脚步）：介于两者之间。
ENVELOPE_TRANSITION = "transition"

#: 全部包络档位（前端下拉与后端校验共用同一份取值）。
ENVELOPE_PROFILES: tuple[str, ...] = (
    ENVELOPE_TRANSIENT,
    ENVELOPE_LOOP_CUE,
    ENVELOPE_TRANSITION,
)
#: 未标注档位时的默认值：给瞬态是最保守的选择（不会拖长）。
DEFAULT_ENVELOPE_PROFILE = ENVELOPE_TRANSIENT

#: 每档的硬参数：
#: - ``cap_ms``：单次触发允许的最长时长（超过即截断）；
#: - ``fade_ms``：尾部淡出长度（硬切会「咔」一声）；
#: - ``head_fade_ms``：起音渐入长度（防数字首帧咔哒，同时不削瞬态冲击）。
ENVELOPE_SETTINGS: dict[str, dict[str, int]] = {
    ENVELOPE_TRANSIENT: {"cap_ms": 1400, "fade_ms": 120, "head_fade_ms": 3},
    ENVELOPE_LOOP_CUE: {"cap_ms": 2400, "fade_ms": 220, "head_fade_ms": 10},
    ENVELOPE_TRANSITION: {"cap_ms": 2000, "fade_ms": 180, "head_fade_ms": 5},
}

#: 入库响度基准（与 :data:`core.stages.s7_renderer._SFX_TARGET_LUFS` 对齐）。
TARGET_LUFS = -16.0
#: 真峰值上限（dBTP）：留 1.5dB 余量给后续混音与 AAC 编码。
TARGET_TRUE_PEAK = -1.5
#: 统一输出采样率（与 ``s7_renderer._AUDIO_RATE`` 一致）。
OUTPUT_SAMPLE_RATE = 44100
#: 统一输出声道数。
OUTPUT_CHANNELS = 2
#: 统一输出编码参数（16bit PCM）。
OUTPUT_CODEC_ARGS: tuple[str, ...] = ("-c:a", "pcm_s16le")
#: 按目标后缀挑编码器（Web 上传允许 mp3/m4a/ogg，不能一律写成 PCM）。
_CODEC_ARGS_BY_SUFFIX: dict[str, tuple[str, ...]] = {
    ".wav": ("-c:a", "pcm_s16le"),
    ".mp3": ("-c:a", "libmp3lame", "-b:a", "192k"),
    ".m4a": ("-c:a", "aac", "-b:a", "192k"),
    ".ogg": ("-c:a", "libvorbis", "-b:a", "160k"),
}

#: loudnorm 的线性模式要求输入是 192kHz，故内部统一升采样测量与处理。
_LOUDNORM_SAMPLE_RATE = 192000
#: ``-1.5 dBTP`` 换算成线性幅度，供 alimiter 兜底（增益之后仍可能过冲）。
_LIMITER_LIMIT = math.pow(10.0, TARGET_TRUE_PEAK / 20.0)
#: 响度补偿的增益钳位：太小/太吵的素材都不该被一把推到极值（会把底噪抬起来）。
_GAIN_CLAMP_DB = 18.0
#: 低于该时长的素材不再做「去前后静音」——本来就只有一瞬，再削就没了。
_MIN_SILENCE_TRIM_S = 0.45

#: 体检阈值（与规范一致）。
HEALTH_LONG_MS = 2500
HEALTH_SHORT_MS = 350
HEALTH_QUIET_DB = -28.0
HEALTH_CLIP_DB = -0.3

_LOUDNORM_JSON_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.DOTALL)
_MEAN_VOLUME_RE = re.compile(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB")
_MAX_VOLUME_RE = re.compile(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB")


def envelope_settings(profile: str | None) -> dict[str, int]:
    """返回某个包络档位的参数副本；未知档位退回 :data:`DEFAULT_ENVELOPE_PROFILE`。"""
    key = str(profile or "").strip().lower()
    return dict(ENVELOPE_SETTINGS.get(key, ENVELOPE_SETTINGS[DEFAULT_ENVELOPE_PROFILE]))


def is_known_envelope_profile(profile: str | None) -> bool:
    """判断档位名是否合法（接口层用它做 400 校验）。"""
    return str(profile or "").strip().lower() in ENVELOPE_SETTINGS


def _pre_chain(profile: str | None, *, source_duration_s: float | None = None) -> str:
    """构造「去静音 + 裁剪 + 淡入淡出」滤镜链（不含响度处理）。

    * 前导静音：``silenceremove`` 直接削掉音头前的空白（阈值 -45dB）；
    * 时长：``atrim`` 硬截到档位上限，同时 ``afade`` 收尾；
    * 起音：按档位给 3~10ms 渐入，不削瞬态冲击但去掉首帧咔哒。

    **尾部不单独去静音**：规范只要求去前导静音；而且真实素材的尾音是衰减而非
    静音，按 -45dB 反削会把「冲击 + 长衰减」型素材（拳击 1.32s、剑击 1.17s）
    削成 0.26~0.32s 的残渣，反被判成 ``too_short``。尾部长度交给 ``atrim`` 上限
    + ``afade`` 兜底就够了。

    ``source_duration_s`` 已知且短于 :data:`_MIN_SILENCE_TRIM_S` 时**连前导静音也
    不裁**：0.3 秒的拳击本来就只有一瞬，再削就没了。
    """
    settings = envelope_settings(profile)
    cap_s = settings["cap_ms"] / 1000.0
    fade_s = settings["fade_ms"] / 1000.0
    head_s = settings["head_fade_ms"] / 1000.0
    # 淡出不该长过素材本身：0.35s 的脚步配 180ms 淡出会把后半段整段压掉
    # （实测 mean 从 -16.5dB 掉到 -20.8dB，听起来像「被掐断」）。
    if source_duration_s is not None:
        usable_s = min(cap_s, max(0.05, source_duration_s))
        fade_s = min(fade_s, max(0.03, usable_s * 0.35))
        out_start_s = max(0.0, usable_s - fade_s)
    else:
        out_start_s = max(0.0, cap_s - fade_s)
    parts: list[str] = []
    if source_duration_s is None or source_duration_s >= _MIN_SILENCE_TRIM_S:
        parts.append(
            "silenceremove=start_periods=1:start_silence=0.02:"
            "start_threshold=-45dB:detection=peak"
        )
    parts.extend(
        (
            f"atrim=0:{cap_s:.3f}",
            "asetpts=PTS-STARTPTS",
            f"afade=t=in:st=0:d={head_s:.3f}",
            f"afade=t=out:st={out_start_s:.3f}:d={fade_s:.3f}",
        )
    )
    return ",".join(parts)


def _gain_chain(gain_db: float) -> str:
    """把补偿增益拼成「增益 + 限幅」滤镜段。"""
    return (
        f"volume={gain_db:.2f}dB,"
        f"alimiter=limit={_LIMITER_LIMIT:.4f}:attack=5:release=50:level=false"
    )


def _gain_filter(*, target_lufs: float, measured: dict[str, str] | None) -> str | None:
    """按实测积分响度算补偿增益，再用 ``alimiter`` 削峰兜底。

    **为什么不用 loudnorm 的线性模式**：线性模式要同时满足目标响度与目标真峰值，
    遇到「峰值很高、均值很低」的尖峰型素材（钟表滴答、开门）时会被真峰值卡死——
    实测 ``clock_tick`` 的 ``input_i=-26.79``、``input_tp=-2.48``，最多只能提约
    1dB，归一后仍是 ``-25.79 LUFS``（远不到 -16）。所以这里改走规范允许的另一条
    路：**有效段增益对齐 + 限幅**，把均值拉到目标，超出的峰由 alimiter 削平。

    实测值不合法（读不到 JSON、``-inf``、静音素材）时返回 ``None``，由调用方
    退回单遍动态 loudnorm。
    """
    if not measured:
        return None
    try:
        input_i = float(str(measured.get("input_i", "")).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(input_i):
        return None
    gain_db = max(-_GAIN_CLAMP_DB, min(_GAIN_CLAMP_DB, target_lufs - input_i))
    return _gain_chain(gain_db)


def _measure_mean_volume(
    src: Path,
    *,
    pre_chain: str,
    ffmpeg_bin: str,
    timeout_s: float,
) -> float | None:
    """测平均电平（``volumedetect``），给「太短、积分响度量不出来」的素材兜底。

    LUFS 的积分窗口是 400ms，0.35s 的脚步/0.28s 的剑击测出来是 ``-inf``；
    这类素材改用 ``mean_volume`` 当近似基准，总比完全不归一要好。
    """
    result = _run(
        [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-nostats",
            "-i",
            str(src),
            "-af",
            f"{pre_chain},volumedetect",
            "-f",
            "null",
            "-",
        ],
        timeout_s=timeout_s,
    )
    if result is None or not result.stderr:
        return None
    match = _MEAN_VOLUME_RE.search(result.stderr)
    if not match:
        return None
    try:
        value = float(match.group(1))
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _probe_duration_s(
    src: Path,
    *,
    ffprobe_bin: str,
    timeout_s: float,
) -> float | None:
    """用 ffprobe 量源文件时长（秒）；探测失败返回 ``None``。"""
    result = _run(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(src),
        ],
        timeout_s=timeout_s,
    )
    if result is None or result.returncode != 0:
        return None
    try:
        value = float(result.stdout.strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value


def _loudnorm_filter(*, target_lufs: float, measured: dict[str, str] | None) -> str:
    """构造 loudnorm 滤镜：有实测值时走线性矫正，否则退化为单遍动态模式。"""
    base = f"loudnorm=I={target_lufs:.1f}:TP={TARGET_TRUE_PEAK:.1f}:LRA=11"
    if not measured:
        return f"{base}:linear=false"
    keys = ("input_i", "input_tp", "input_lra", "input_thresh", "offset")
    if not all(key in measured for key in keys):
        return f"{base}:linear=false"
    return (
        f"{base}:measured_I={measured['input_i']}:measured_TP={measured['input_tp']}:"
        f"measured_LRA={measured['input_lra']}:"
        f"measured_thresh={measured['input_thresh']}:offset={measured['offset']}:"
        "linear=true:print_format=summary"
    )


def _run(command: list[str], *, timeout_s: float) -> subprocess.CompletedProcess[str] | None:
    """跑一条子进程命令，非零退出/超时/缺二进制都返回 ``None``。"""
    try:
        return subprocess.run(  # noqa: S603 - 参数由本进程拼装，无 shell
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _measure_loudnorm(
    src: Path,
    *,
    pre_chain: str,
    target_lufs: float,
    ffmpeg_bin: str,
    timeout_s: float,
) -> dict[str, str] | None:
    """第一遍 loudnorm：只测量不改写，解析 stderr 里的 JSON 实测值。"""
    filter_chain = (
        f"{pre_chain},aresample={_LOUDNORM_SAMPLE_RATE},"
        f"loudnorm=I={target_lufs:.1f}:TP={TARGET_TRUE_PEAK:.1f}:LRA=11:print_format=json"
    )
    result = _run(
        [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-nostats",
            "-i",
            str(src),
            "-af",
            filter_chain,
            "-f",
            "null",
            "-",
        ],
        timeout_s=timeout_s,
    )
    if result is None or not result.stderr:
        return None
    matches = _LOUDNORM_JSON_RE.findall(result.stderr)
    if not matches:
        return None
    try:
        payload = json.loads(matches[-1])
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return {str(key): str(value) for key, value in payload.items()}


def _write_normalized(
    src: Path,
    dst: Path,
    *,
    filter_chain: str,
    ffmpeg_bin: str,
    timeout_s: float,
) -> bool:
    """按给定滤镜链编码成 ``44100Hz`` + 目标后缀对应编码器，成功返回 ``True``。"""
    codec_args = _CODEC_ARGS_BY_SUFFIX.get(dst.suffix.lower(), OUTPUT_CODEC_ARGS)
    result = _run(
        [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-af",
            filter_chain,
            "-ar",
            str(OUTPUT_SAMPLE_RATE),
            "-ac",
            str(OUTPUT_CHANNELS),
            *codec_args,
            str(dst),
        ],
        timeout_s=timeout_s,
    )
    if result is None or result.returncode != 0:
        return False
    return dst.is_file() and dst.stat().st_size > 0


def _refine_loudness(
    path: Path,
    *,
    target_lufs: float,
    ffmpeg_bin: str,
    timeout_s: float,
    passes: int = 2,
) -> None:
    """按实测响度再做 1~2 轮残差补偿。

    第一轮「增益 + 限幅」之后，被 alimiter 削掉的峰值会让实际积分响度仍低于目标
    （实测 ``clock_tick`` 从 -26.8 只提到 -20.2，``page_turn`` 停在 -18.6）。
    这里再量一次产物、补上残差，把落点收敛到 -16 LUFS 附近。任何一步测不出
    （极短素材的 ``-inf``）就直接放弃，不硬拉。
    """
    for _ in range(max(0, passes)):
        measured = _measure_loudnorm(
            path,
            pre_chain="anull",
            target_lufs=target_lufs,
            ffmpeg_bin=ffmpeg_bin,
            timeout_s=timeout_s,
        )
        if not measured:
            return
        try:
            current = float(str(measured.get("input_i", "")).strip())
        except (TypeError, ValueError):
            return
        if not math.isfinite(current):
            return
        delta_db = max(
            -_GAIN_CLAMP_DB, min(_GAIN_CLAMP_DB, target_lufs - current)
        )
        if abs(delta_db) < 1.0:
            return
        tmp = path.with_name(f".{path.stem}.loudness{path.suffix}")
        chain = (
            f"volume={delta_db:.2f}dB,"
            f"alimiter=limit={_LIMITER_LIMIT:.4f}:attack=5:release=50:level=false,"
            f"aresample={OUTPUT_SAMPLE_RATE}"
        )
        if not _write_normalized(
            path, tmp, filter_chain=chain, ffmpeg_bin=ffmpeg_bin, timeout_s=timeout_s
        ):
            tmp.unlink(missing_ok=True)
            return
        tmp.replace(path)


def normalize_sfx_audio(
    src: str | Path,
    dst: str | Path,
    *,
    category_profile: str = DEFAULT_ENVELOPE_PROFILE,
    target_lufs: float = TARGET_LUFS,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    timeout_s: float = 120.0,
) -> bool:
    """把一条音效标准化后写到 ``dst``。

    ``category_profile`` 决定时长上限与尾部淡出长度（见 :data:`ENVELOPE_SETTINGS`）。
    任何一步失败（缺 FFmpeg / 文件损坏 / 编码器不支持）都返回 ``False``，
    由调用方决定是「安全直存原始文件」还是报错——预处理不可用不该让整条音效作废。
    """
    source = Path(src)
    target = Path(dst)
    if not source.is_file():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)

    duration_s = _probe_duration_s(source, ffprobe_bin=ffprobe_bin, timeout_s=timeout_s)
    pre_chain = _pre_chain(category_profile, source_duration_s=duration_s)
    measured = _measure_loudnorm(
        source,
        pre_chain=pre_chain,
        target_lufs=target_lufs,
        ffmpeg_bin=ffmpeg_bin,
        timeout_s=timeout_s,
    )
    gain_filter = _gain_filter(target_lufs=target_lufs, measured=measured)
    if gain_filter is None:
        mean_db = _measure_mean_volume(
            source,
            pre_chain=pre_chain,
            ffmpeg_bin=ffmpeg_bin,
            timeout_s=timeout_s,
        )
        if mean_db is not None:
            gain_db = max(-_GAIN_CLAMP_DB, min(_GAIN_CLAMP_DB, target_lufs - mean_db))
            gain_filter = _gain_chain(gain_db)
    if gain_filter is not None:
        full_chain = f"{pre_chain},{gain_filter},aresample={OUTPUT_SAMPLE_RATE}"
        if _write_normalized(
            source,
            target,
            filter_chain=full_chain,
            ffmpeg_bin=ffmpeg_bin,
            timeout_s=timeout_s,
        ):
            _refine_loudness(
                target,
                target_lufs=target_lufs,
                ffmpeg_bin=ffmpeg_bin,
                timeout_s=timeout_s,
            )
            return True

    # 测不出有效响度（极短/近乎静音）或增益链不可用时，退化为单遍动态 loudnorm。
    limiter = f"alimiter=limit={_LIMITER_LIMIT:.4f}:attack=5:release=50:level=false"
    fallback_chain = (
        f"{pre_chain},{_loudnorm_filter(target_lufs=target_lufs, measured=None)},"
        f"{limiter},aresample={OUTPUT_SAMPLE_RATE}"
    )
    return _write_normalized(
        source, target, filter_chain=fallback_chain, ffmpeg_bin=ffmpeg_bin, timeout_s=timeout_s
    )


def probe_sfx_health(
    path: str | Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """量出一条音效的体检指标。

    返回 ``{"duration_ms", "mean_volume_db", "max_volume_db", "lufs",
    "sample_rate", "warnings"}``；探测不到的项为 ``None``，``warnings`` 里会
    带上原因（``missing`` / ``probe_failed`` 等），方便前端显示「未知」而不是假装正常。
    """
    audio = Path(path)
    report: dict[str, Any] = {
        "duration_ms": None,
        "mean_volume_db": None,
        "max_volume_db": None,
        "lufs": None,
        "sample_rate": None,
        "warnings": [],
    }
    warnings: list[str] = report["warnings"]
    if not audio.is_file():
        warnings.append("missing")
        return report

    probe = _run(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=sample_rate",
            "-of",
            "json",
            str(audio),
        ],
        timeout_s=timeout_s,
    )
    if probe is not None and probe.returncode == 0 and probe.stdout:
        try:
            payload = json.loads(probe.stdout)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            duration = (payload.get("format") or {}).get("duration")
            try:
                report["duration_ms"] = int(round(float(duration) * 1000))
            except (TypeError, ValueError):
                pass
            streams = payload.get("streams") or []
            if streams and isinstance(streams[0], dict):
                try:
                    report["sample_rate"] = int(streams[0].get("sample_rate"))
                except (TypeError, ValueError):
                    pass

    volume = _run(
        [
            ffmpeg_bin,
            "-hide_banner",
            "-nostats",
            "-i",
            str(audio),
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ],
        timeout_s=timeout_s,
    )
    if volume is not None and volume.stderr:
        mean_match = _MEAN_VOLUME_RE.search(volume.stderr)
        max_match = _MAX_VOLUME_RE.search(volume.stderr)
        if mean_match:
            report["mean_volume_db"] = float(mean_match.group(1))
        if max_match:
            report["max_volume_db"] = float(max_match.group(1))

    measured = _measure_loudnorm(
        audio,
        pre_chain="anull",
        target_lufs=TARGET_LUFS,
        ffmpeg_bin=ffmpeg_bin,
        timeout_s=timeout_s,
    )
    if measured and measured.get("input_i"):
        try:
            report["lufs"] = float(measured["input_i"])
        except (TypeError, ValueError):
            pass

    if report["duration_ms"] is None and report["mean_volume_db"] is None:
        warnings.append("probe_failed")
    duration_ms = report["duration_ms"]
    if duration_ms is not None:
        if duration_ms > HEALTH_LONG_MS:
            warnings.append("too_long")
        elif duration_ms < HEALTH_SHORT_MS:
            warnings.append("too_short")
    mean_db = report["mean_volume_db"]
    if mean_db is not None and mean_db < HEALTH_QUIET_DB:
        warnings.append("too_quiet")
    max_db = report["max_volume_db"]
    if max_db is not None and max_db > HEALTH_CLIP_DB:
        warnings.append("clipping_risk")
    return report


def ffmpeg_available(ffmpeg_bin: str = "ffmpeg", ffprobe_bin: str = "ffprobe") -> bool:
    """FFmpeg/FFprobe 是否都在 PATH 里（清洗脚本启动前自检用）。"""
    return bool(shutil.which(ffmpeg_bin)) and bool(shutil.which(ffprobe_bin))
