#!/usr/bin/env python3
"""ElevenLabs 批量音效生成工具（漫剧 / 条漫解说流水线）。

用 ElevenLabs **Sound Effects** API 批量生成音效，自动走完
「生成 → 洗音标准化 → 体检 → 入库 → 注册」整条链路，
产出可直接被 S4 音效推荐与审核台 ``[sfx:key]`` 选取的素材。

**与既有管线的关系**

* 洗音复用 :mod:`core.sfx_normalizer`：
  ``normalize_sfx_audio``（裁前导静音 / 按包络档位裁长 + 尾部淡出 /
  归一到 -16 LUFS、-1.5 dBTP、44100Hz 双声道 pcm_s16le）
  + ``probe_sfx_health``（时长 / 响度 / 告警体检）。
* 注册复用 :mod:`core.normalize`：
  ``load_custom_sfx_config`` / ``save_custom_sfx_config``
  把自定义条目挂进动态音效库。

**计费要点**（官方 Sound Effects 定价：40 credits / 秒）

* 必须显式传 ``duration_seconds``（0.5 ~ 30.0 秒），
  否则服务端按默认 **200 credits / 次** 计费；显式定时长按秒计费。
* 必须显式传 ``model_id``（默认 ``eleven_text_to_sound_v3``），
  否则会落到 deprecated 的 v2。
* ``loop`` 只有 ``eleven_text_to_sound_v2`` 支持；v3 收到 loop 会 4xx，
  本脚本会自动降级（去掉 loop 重试，或按 ``--loop-fallback v2`` 换模型重试）。

**密钥安全**

``ELEVENLABS_API_KEY`` 只从 **环境变量** 或 **本地 .env** 读取
（仓库根 ``.env`` → ``backend/.env`` → ``~/.env``），
**没有** 命令行传参入口，也**绝不**打印、写盘或进日志。

用法::

    # 1) 先看账户余额与本次预估消耗（不花钱）
    python backend/scripts/generate_elevenlabs_sfx.py --preset gap26 --dry-run

    # 2) 补齐 / 升级 26 条内置音效（覆盖前自动备份到 assets/sfx/.backup/）
    python backend/scripts/generate_elevenlabs_sfx.py --preset gap26 --dest builtin --overwrite

    # 3) 生成扩展漫剧音效并注册进动态音效库
    python backend/scripts/generate_elevenlabs_sfx.py --preset extra --dest custom --overwrite

    # 4) 单条自定义
    python backend/scripts/generate_elevenlabs_sfx.py \\
        --custom-key door_creak --custom-prompt "A single clean one-shot of ..." \\
        --dest custom --envelope transition
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

SCRIPT_PATH = Path(__file__).resolve()
BACKEND_DIR = SCRIPT_PATH.parent.parent
REPO_ROOT = BACKEND_DIR.parent
SRC_DIR = BACKEND_DIR / "src"
for _extra_path in (str(SRC_DIR), str(SCRIPT_PATH.parent)):
    if _extra_path not in sys.path:
        sys.path.insert(0, _extra_path)

from core.normalize import (  # noqa: E402
    load_custom_sfx_config,
    save_custom_sfx_config,
)
from core.sfx_normalizer import (  # noqa: E402
    DEFAULT_ENVELOPE_PROFILE,
    ENVELOPE_PROFILES,
    normalize_sfx_audio,
    probe_sfx_health,
)
from elevenlabs_sfx_prompts import SPECS, SfxSpec, build_preset  # noqa: E402,F401

# --------------------------------------------------------------------------
# 官方接口常量
# --------------------------------------------------------------------------
API_BASE = "https://api.elevenlabs.io"
SOUND_GENERATION_PATH = "/v1/sound-generation"
SUBSCRIPTION_PATH = "/v1/user/subscription"

#: 默认模型：v3（v2 已 deprecated，2027-03-01 下线）。
DEFAULT_MODEL_ID = "eleven_text_to_sound_v3"
#: loop 唯一支持的模型（v3 收到 loop 会 4xx）。
FALLBACK_MODEL_ID = "eleven_text_to_sound_v2"
#: 默认输出编码（44.1kHz / 128kbps mp3）。
DEFAULT_OUTPUT_FORMAT = "mp3_44100_128"

#: 官方 duration_seconds 合法区间。
MIN_DURATION_S = 0.5
MAX_DURATION_S = 30.0
#: 官方计费：40 credits / 秒（不传 duration 时按 200 credits / 次）。
CREDITS_PER_SECOND = 40
DEFAULT_CREDITS_PER_REQUEST = 200
#: 官方 prompt_influence 默认 0.3；本项目取 0.45 让生成更贴提示词。
DEFAULT_PROMPT_INFLUENCE = 0.45
#: 串行生成之间的默认间隔（秒）。
DEFAULT_DELAY_S = 0.4

#: 各包络档位的时长区间（与 core.sfx_normalizer 的 cap 对齐）。
DURATION_RANGES: dict[str, tuple[float, float]] = {
    "transient": (0.9, 1.4),
    "transition": (1.4, 2.0),
    "loop_cue": (2.0, 2.6),
}

#: 溯源清单文件名（与 SOURCES_CC0.json 并列，不污染 CC0 清单）。
SOURCES_ELEVENLABS_FILENAME = "SOURCES_ELEVENLABS.json"
#: CC0 溯源清单文件名（内置音效被 ElevenLabs 覆盖后要从这里摘掉）。
SOURCES_CC0_FILENAME = "SOURCES_CC0.json"
#: Patch v4.63：官方扩展音包子目录名（随仓库分发，与用户上传的 custom/ 分开）。
SFX_PACK_DIRNAME = "pack_elevenlabs"
#: Patch v4.63：官方扩展音包清单文件名。
SFX_PACK_MANIFEST_FILENAME = "pack_manifest.json"
#: 内置音效覆盖前的备份目录。
BACKUP_DIRNAME = ".backup"

USER_AGENT = "webtoon2video-elevenlabs-sfx/1.0 (asset generation tool)"

#: 自定义音效入库时写进注册表的来源标记。
CUSTOM_SOURCE_TYPE = "elevenlabs"


class ElevenLabsError(RuntimeError):
    """ElevenLabs API 调用失败（含 HTTP 状态码，便于上层判断是否降级）。"""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        body: str = "",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.body = body
        #: 网络层抖动（连接被重置 / 读超时）标记为可重试。
        self.retryable = retryable


# --------------------------------------------------------------------------
# .env / 密钥
# --------------------------------------------------------------------------
def parse_env_file(path: str | Path) -> dict[str, str]:
    """解析一个 ``KEY=VALUE`` 风格的 .env 文件（忽略注释与空行）。"""
    values: dict[str, str] = {}
    env_path = Path(path)
    if not env_path.is_file():
        return values
    try:
        content = env_path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def default_env_files() -> list[Path]:
    """默认的 .env 查找顺序：仓库根 → backend → 家目录。"""
    return [REPO_ROOT / ".env", BACKEND_DIR / ".env", Path.home() / ".env"]


def resolve_api_key(
    environ: Mapping[str, str] | None = None,
    *,
    env_files: Iterable[str | Path] | None = None,
) -> str | None:
    """读取 ``ELEVENLABS_API_KEY``；找不到返回 ``None``。

    顺序：环境变量 → 仓库根 ``.env`` → ``backend/.env`` → ``~/.env``。
    **返回值只应在发起请求时使用**，不要打印、不要写盘。
    """
    env = os.environ if environ is None else environ
    key = str(env.get("ELEVENLABS_API_KEY") or "").strip()
    if key:
        return key
    for path in env_files if env_files is not None else default_env_files():
        values = parse_env_file(path)
        key = str(values.get("ELEVENLABS_API_KEY") or "").strip()
        if key:
            return key
    return None


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def http_request(
    method: str,
    url: str,
    *,
    api_key: str,
    payload: Mapping[str, Any] | None = None,
    params: Mapping[str, str] | None = None,
    timeout: float = 180.0,
) -> tuple[int, bytes, dict[str, str]]:
    """发一个 HTTP 请求，返回 ``(status, body_bytes, headers)``。

    HTTP 错误状态**不抛异常**（返回状态码让调用方决定是否降级）；
    网络层异常（URLError）才抛 :class:`ElevenLabsError`。
    """
    full_url = url
    if params:
        full_url = f"{url}?{urllib.parse.urlencode(params)}"
    headers = {
        "xi-api-key": api_key,
        "accept": "application/json",
        "user-agent": USER_AGENT,
    }
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["content-type"] = "application/json"
    request = urllib.request.Request(full_url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            return int(response.status), body, dict(response.headers.items())
    except urllib.error.HTTPError as exc:  # 4xx / 5xx：交给上层判断
        body = exc.read() or b""
        headers_map = dict(exc.headers.items()) if exc.headers else {}
        return int(exc.code), body, headers_map
    except urllib.error.URLError as exc:
        raise ElevenLabsError(f"网络请求失败：{exc.reason}", retryable=True) from exc
    except (http.client.HTTPException, ConnectionError, TimeoutError, OSError) as exc:
        # 连接被对端重置（http.client.RemoteDisconnected）、读超时等网络层抖动：
        # 归类为可重试，避免整批音效生成被一条瞬时故障打断。
        raise ElevenLabsError(f"网络请求失败：{exc}", retryable=True) from exc


def fetch_subscription(api_key: str, *, timeout: float = 30.0) -> dict[str, Any] | None:
    """读取账户订阅信息；拿不到就返回 ``None``（**不阻断**后续流程）。"""
    try:
        status, body, _ = http_request(
            "GET",
            f"{API_BASE}{SUBSCRIPTION_PATH}",
            api_key=api_key,
            timeout=timeout,
        )
    except ElevenLabsError:
        return None
    if status != 200:
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def remaining_credits(subscription: Mapping[str, Any] | None) -> int | None:
    """按 ``character_limit - character_count`` 算剩余 credits；字段缺失返回 ``None``。"""
    if not isinstance(subscription, Mapping):
        return None
    limit = subscription.get("character_limit")
    used = subscription.get("character_count")
    if not isinstance(limit, int) or not isinstance(used, int):
        return None
    return max(0, limit - used)


# --------------------------------------------------------------------------
# 参数夹紧与计费估算
# --------------------------------------------------------------------------
def clamp_duration(value: float | int | None, *, default: float = 1.1) -> float:
    """把时长夹紧到官方合法区间 ``[0.5, 30.0]``。"""
    try:
        seconds = float(value) if value is not None else float(default)
    except (TypeError, ValueError):
        seconds = float(default)
    return round(max(MIN_DURATION_S, min(MAX_DURATION_S, seconds)), 3)


def clamp_prompt_influence(value: float | int | None, *, default: float = DEFAULT_PROMPT_INFLUENCE) -> float:
    """把 ``prompt_influence`` 夹紧到 ``[0.0, 1.0]``。"""
    try:
        influence = float(value) if value is not None else float(default)
    except (TypeError, ValueError):
        influence = float(default)
    return round(max(0.0, min(1.0, influence)), 3)


def duration_for_profile(profile: str | None) -> float:
    """按包络档位给一个默认时长（落在该档位区间中位附近）。"""
    low, high = DURATION_RANGES.get(profile or DEFAULT_ENVELOPE_PROFILE, (0.9, 1.4))
    return round((low + high) / 2, 3)


def estimate_credits(specs: Sequence[SfxSpec]) -> float:
    """按 40 credits/秒 估算一批音效的消耗。"""
    return round(
        sum(clamp_duration(spec.duration_seconds) * CREDITS_PER_SECOND for spec in specs),
        2,
    )


# --------------------------------------------------------------------------
# 生成
# --------------------------------------------------------------------------
def generate_sound(
    spec: SfxSpec,
    api_key: str,
    *,
    model_id: str = DEFAULT_MODEL_ID,
    output_format: str = DEFAULT_OUTPUT_FORMAT,
    prompt_influence: float | None = None,
    loop: bool | None = None,
    timeout: float = 180.0,
    max_retries: int = 3,
    backoff_s: float = 1.5,
    loop_fallback_model: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[bytes, dict[str, Any]]:
    """生成一条音效，返回 ``(音频字节, 元信息)``。

    * 429 / 5xx → 指数退避重试（``backoff_s * 2**(n-1)``），最多 ``max_retries`` 次；
    * 带 loop 时若服务端 400 / 422（v3 不支持 loop）→ 自动降级：
      指定了 ``loop_fallback_model`` 就换模型重试，否则去掉 loop 重试一次。
    """
    duration = clamp_duration(spec.duration_seconds)
    influence = clamp_prompt_influence(
        spec.prompt_influence if prompt_influence is None else prompt_influence
    )
    want_loop = bool(spec.loop) if loop is None else bool(loop)
    payload: dict[str, Any] = {
        "text": spec.prompt,
        "model_id": model_id,
        "duration_seconds": duration,
        "prompt_influence": influence,
    }
    if want_loop:
        payload["loop"] = True

    used_model = model_id
    degraded = False
    downgraded = False
    attempts = 0

    while True:
        attempts += 1
        try:
            status, body, _ = http_request(
                "POST",
                f"{API_BASE}{SOUND_GENERATION_PATH}",
                api_key=api_key,
                payload=payload,
                params={"output_format": output_format},
                timeout=timeout,
            )
        except ElevenLabsError as exc:
            # 网络层抖动（连接重置 / 超时）按指数退避重试，不丢弃整条音效。
            if not exc.retryable or attempts > max_retries:
                raise ElevenLabsError(
                    f"生成 {spec.key} 失败：{exc}" + (f"（已重试 {attempts - 1} 次）" if exc.retryable else ""),
                    status=exc.status,
                    body=exc.body,
                    retryable=exc.retryable,
                ) from exc
            sleep(backoff_s * (2 ** (attempts - 1)))
            continue
        if status == 200:
            meta = {
                "model_id": used_model,
                "output_format": output_format,
                "duration_seconds": duration,
                "prompt_influence": influence,
                "loop": bool(payload.get("loop", False)),
                "prompt": spec.prompt,
                "degraded": degraded,
                "attempts": attempts,
            }
            return body, meta

        if status in (400, 422) and payload.get("loop") and not downgraded:
            # 模型版本不支持 loop —— 降级重试一次，绝不因此丢掉整条音效。
            downgraded = True
            degraded = True
            if loop_fallback_model:
                used_model = loop_fallback_model
                payload["model_id"] = used_model
            else:
                payload.pop("loop", None)
            continue

        if status == 429 or 500 <= status < 600:
            if attempts > max_retries:
                raise ElevenLabsError(
                    f"生成 {spec.key} 失败：HTTP {status}（已重试 {attempts - 1} 次）",
                    status=status,
                    body=_safe_body_text(body),
                )
            sleep(backoff_s * (2 ** (attempts - 1)))
            continue

        raise ElevenLabsError(
            f"生成 {spec.key} 失败：HTTP {status}",
            status=status,
            body=_safe_body_text(body),
        )


def _safe_body_text(body: bytes) -> str:
    """把错误响应体压成可读文本（截断，避免日志爆炸）。"""
    try:
        text = body.decode("utf-8", errors="replace")
    except Exception:  # pragma: no cover - 理论上不会发生
        return ""
    return text[:400]


# --------------------------------------------------------------------------
# 入库
# --------------------------------------------------------------------------
def _ffprobe_bin(ffmpeg_bin: str) -> str:
    """按 ffmpeg 路径推导 ffprobe（找不到就退回 "ffprobe"）。"""
    if not ffmpeg_bin or ffmpeg_bin == "ffmpeg":
        return "ffprobe"
    candidate = Path(ffmpeg_bin).parent / "ffprobe"
    return str(candidate) if candidate.exists() else "ffprobe"


def backup_existing(path: Path, backup_dir: Path) -> Path | None:
    """覆盖前把旧文件备份到 ``backup_dir``（同名加时间戳）。"""
    if not path.is_file():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"{path.stem}.{stamp}{path.suffix}"
    shutil.copy2(path, target)
    return target


def load_manifest(path: Path) -> dict[str, dict[str, Any]]:
    """读溯源清单（缺失 / 损坏 → 空字典）。"""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {str(k): v for k, v in payload.items() if isinstance(v, dict)}


def save_manifest(path: Path, manifest: Mapping[str, Mapping[str, Any]]) -> None:
    """写溯源清单（原子写）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(
        json.dumps(dict(manifest), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def _dest_dir(assets_root: Path, dest: str) -> Path:
    """按入库位置解析目标目录（Patch v4.63 新增 ``pack``）。"""
    sfx_dir = assets_root / "sfx"
    if dest == "custom":
        return sfx_dir / "custom"
    if dest == "pack":
        return sfx_dir / SFX_PACK_DIRNAME
    return sfx_dir


def _pack_manifest_path(assets_root: Path) -> Path:
    """官方扩展音包清单的绝对路径。"""
    return assets_root / "sfx" / SFX_PACK_DIRNAME / SFX_PACK_MANIFEST_FILENAME


def _load_pack_manifest(path: Path) -> dict[str, Any]:
    """读扩展包清单（缺失 / 损坏时给一份空骨架）。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    items = [item for item in (raw.get("items") or []) if isinstance(item, Mapping)]
    return {
        "version": int(raw.get("version") or 1),
        "source_type": str(raw.get("source_type") or CUSTOM_SOURCE_TYPE),
        "default_hidden": [str(x) for x in (raw.get("default_hidden") or [])],
        "items": items,
    }


def register_pack_item(spec: SfxSpec, assets_root: Path) -> None:
    """把一条扩展音效登记进官方扩展包清单（Patch v4.63）。"""
    path = _pack_manifest_path(assets_root)
    manifest = _load_pack_manifest(path)
    items = [item for item in manifest["items"] if item.get("key") != spec.key]
    items.append(
        {
            "key": spec.key,
            "label": spec.label,
            "category": spec.category,
            "group": spec.group,
            "fallback_key": "",
            "envelope_profile": spec.envelope_profile,
        }
    )
    manifest["items"] = items
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def prune_cc0_source(sfx_key: str, assets_root: Path) -> bool:
    """从 CC0 溯源清单里摘掉一个已被 ElevenLabs 覆盖的键（Patch v4.63）。

    内置素材被重新生成为 ElevenLabs 音效后，旧的 Freesound CC0 溯源记录就是
    过期元数据；留着会让曲库接口把来源误报成 ``freesound_cc0``。
    返回是否真的删掉了一条。
    """
    path = assets_root / "sfx" / SOURCES_CC0_FILENAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(raw, dict) or sfx_key not in raw:
        return False
    raw.pop(sfx_key, None)
    tmp = path.with_name(f"{path.name}.tmp")
    tmp.write_text(
        json.dumps(raw, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)
    return True


def register_custom_sfx(spec: SfxSpec, assets_root: Path) -> None:
    """把自定义音效注册进动态音效库（key/label/category/group/envelope_profile/source_type）。"""
    config = load_custom_sfx_config(assets_root)
    entries = [entry for entry in config["custom"] if entry.get("key") != spec.key]
    entries.append(
        {
            "key": spec.key,
            "label": spec.label,
            "category": spec.category,
            "group": spec.group,
            "fallback_key": "",
            "envelope_profile": spec.envelope_profile,
            "source_type": CUSTOM_SOURCE_TYPE,
        }
    )
    config["custom"] = entries
    save_custom_sfx_config(config, assets_root)


def install_audio(
    spec: SfxSpec,
    audio_bytes: bytes,
    *,
    dest: str,
    assets_root: Path,
    ffmpeg_bin: str = "ffmpeg",
    overwrite: bool = False,
    tmp_dir: Path | None = None,
) -> dict[str, Any]:
    """洗音 → 体检 → 入库，返回一条结果记录。"""
    sfx_dir = assets_root / "sfx"
    target_dir = _dest_dir(assets_root, dest)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{spec.key}.wav"

    if target.exists() and not overwrite:
        return {
            "key": spec.key,
            "status": "skipped",
            "reason": "已存在（未加 --overwrite）",
            "path": str(target),
        }

    work_dir = Path(tmp_dir) if tmp_dir else Path(tempfile.mkdtemp(prefix="el_sfx_"))
    work_dir.mkdir(parents=True, exist_ok=True)
    raw = work_dir / f"{spec.key}.mp3"
    raw.write_bytes(audio_bytes)
    staged = work_dir / f"{spec.key}.normalized.wav"

    ok = normalize_sfx_audio(
        raw,
        staged,
        category_profile=spec.envelope_profile,
        ffmpeg_bin=ffmpeg_bin,
        ffprobe_bin=_ffprobe_bin(ffmpeg_bin),
    )
    if not ok:
        return {
            "key": spec.key,
            "status": "failed",
            "reason": "洗音标准化失败",
            "path": str(target),
        }

    health = probe_sfx_health(
        staged,
        ffmpeg_bin=ffmpeg_bin,
        ffprobe_bin=_ffprobe_bin(ffmpeg_bin),
    )
    warnings = [str(item) for item in (health.get("warnings") or [])]

    backup_path: str | None = None
    if target.exists():
        backup = backup_existing(target, sfx_dir / BACKUP_DIRNAME)
        backup_path = str(backup) if backup else None

    staged.replace(target)

    if dest == "custom":
        register_custom_sfx(spec, assets_root)
    elif dest == "pack":
        # Patch v4.63：官方扩展音包 —— 只写清单，不碰本机 custom 注册表。
        register_pack_item(spec, assets_root)

    if dest == "builtin":
        # Patch v4.63：内置素材被 ElevenLabs 覆盖后，旧的 CC0 溯源已过期。
        prune_cc0_source(spec.key, assets_root)

    return {
        "key": spec.key,
        "status": "ok",
        "path": str(target),
        "duration_ms": health.get("duration_ms"),
        "lufs": health.get("lufs"),
        "mean_volume_db": health.get("mean_volume_db"),
        "warnings": warnings,
        "backup": backup_path,
        "envelope_profile": spec.envelope_profile,
    }


def update_manifest_entry(
    manifest: dict[str, dict[str, Any]],
    spec: SfxSpec,
    meta: Mapping[str, Any],
    result: Mapping[str, Any],
    *,
    dest: str,
    stamp: bool = True,
) -> None:
    """把一条生成结果写进溯源清单。

    ``meta`` 里为 ``None`` 的字段**不会**覆盖清单中的旧值
    （清单同步模式只补实测值，不改写历史生成参数）。
    """
    entry = dict(manifest.get(spec.key) or {})
    entry.update(
        {
            "source": CUSTOM_SOURCE_TYPE,
            "dest": dest,
        }
    )
    for field in (
        "model_id",
        "prompt",
        "prompt_influence",
        "duration_seconds",
        "loop",
        "output_format",
        "degraded",
    ):
        value = meta.get(field)
        if value is not None:
            entry[field] = value
    entry.update(
        {
            "duration_ms": result.get("duration_ms"),
            "lufs": result.get("lufs"),
            "mean_volume_db": result.get("mean_volume_db"),
            "warnings": list(result.get("warnings") or []),
            "normalized": True,
        }
    )
    if stamp:
        entry["generated_at"] = datetime.now().isoformat(timespec="seconds")
    manifest[spec.key] = entry


def sync_manifest(
    specs: Sequence[SfxSpec],
    *,
    dest: str,
    assets_root: Path,
    manifest_path: Path,
    ffmpeg_bin: str = "ffmpeg",
) -> list[dict[str, Any]]:
    """清单同步模式：**不联网、不生成**，只按盘面已有文件补录实测数据。

    用于「素材早就入库、清单没写上」或「只想刷新体检结果」的场景。
    """
    target_dir = _dest_dir(assets_root, dest)
    manifest = load_manifest(manifest_path)
    rows: list[dict[str, Any]] = []
    for spec in specs:
        target = target_dir / f"{spec.key}.wav"
        if not target.is_file():
            rows.append({"key": spec.key, "status": "missing", "path": str(target)})
            continue
        health = probe_sfx_health(
            target,
            ffmpeg_bin=ffmpeg_bin,
            ffprobe_bin=_ffprobe_bin(ffmpeg_bin),
        )
        result = {
            "duration_ms": health.get("duration_ms"),
            "lufs": health.get("lufs"),
            "mean_volume_db": health.get("mean_volume_db"),
            "warnings": list(health.get("warnings") or []),
        }
        update_manifest_entry(
            manifest,
            spec,
            _manifest_meta_for_sync(spec, manifest.get(spec.key) or {}),
            result,
            dest=dest,
            stamp=spec.key not in manifest,
        )
        rows.append({"key": spec.key, "status": "ok", "path": str(target), **result})
    save_manifest(manifest_path, manifest)
    return rows


def _manifest_meta_for_sync(spec: SfxSpec, old: Mapping[str, Any]) -> dict[str, Any]:
    """清单同步用的元信息：**只补缺失项**，不覆盖已有历史生成参数。"""
    meta: dict[str, Any] = {"prompt": spec.prompt, "prompt_influence": spec.prompt_influence}
    defaults = {
        "model_id": DEFAULT_MODEL_ID,
        "duration_seconds": clamp_duration(spec.duration_seconds),
        "loop": bool(spec.loop),
        "output_format": DEFAULT_OUTPUT_FORMAT,
        "degraded": False,
    }
    for field, value in defaults.items():
        if old.get(field) is None:
            meta[field] = value
    return meta


# --------------------------------------------------------------------------
# 预设与参数
# --------------------------------------------------------------------------
def resolve_specs(args: argparse.Namespace) -> list[SfxSpec]:
    """按命令行参数算出待生成的音效清单。"""
    specs: list[SfxSpec] = []
    if args.preset:
        specs.extend(build_preset(args.preset))
    if args.keys:
        wanted = [item.strip() for item in args.keys if item.strip()]
        pool: dict[str, SfxSpec] = {}
        for name in ("gap26", "builtin40", "extra"):
            for spec in build_preset(name):
                pool[spec.key] = spec
        for key in wanted:
            if key not in pool:
                raise SystemExit(f"错误：未知音效键 {key}")
            specs.append(pool[key])
    if args.custom_key:
        profile = args.envelope or DEFAULT_ENVELOPE_PROFILE
        duration = args.duration if args.duration is not None else duration_for_profile(profile)
        spec = SfxSpec(
            key=args.custom_key,
            label=args.custom_label or args.custom_key,
            category=args.custom_category or "自定义",
            group=args.custom_group or "道具",
            envelope_profile=profile,
            prompt=args.custom_prompt or "",
            duration_seconds=duration,
            prompt_influence=args.prompt_influence,
            loop=bool(args.loop),
            source="custom",
        )
        specs.append(spec)

    # 去重（保留最后一次出现的定义）
    deduped: dict[str, SfxSpec] = {}
    for spec in specs:
        deduped[spec.key] = spec
    result = list(deduped.values())

    # 命令行覆盖
    overrides: list[SfxSpec] = []
    for spec in result:
        changes: dict[str, Any] = {}
        if args.envelope and args.envelope != spec.envelope_profile:
            changes["envelope_profile"] = args.envelope
        if args.duration is not None and args.duration != spec.duration_seconds:
            changes["duration_seconds"] = args.duration
        if args.prompt_influence is not None and args.prompt_influence != spec.prompt_influence:
            changes["prompt_influence"] = args.prompt_influence
        if args.loop:
            changes["loop"] = True
        overrides.append(replace(spec, **changes) if changes else spec)
    return overrides


def _split_keys(raw: Sequence[str] | None) -> list[str]:
    """把 ``--keys a,b --keys c`` 拆成 ``["a", "b", "c"]``。"""
    items: list[str] = []
    for chunk in raw or []:
        items.extend(part.strip() for part in str(chunk).replace(",", " ").split())
    return [item for item in items if item]


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="用 ElevenLabs Sound Effects 批量生成音效并入库（密钥只读环境变量 / .env）",
    )
    parser.add_argument(
        "--preset",
        choices=("gap26", "builtin40", "extra"),
        default=None,
        help="批量预设：gap26（优先补齐 26 条）/ builtin40（全部内置 40 条）/ extra（扩展 18 条）",
    )
    parser.add_argument(
        "--keys",
        action="append",
        default=[],
        help="指定音效键（可重复，逗号或空格分隔），与 --preset 可叠加",
    )
    parser.add_argument(
        "--dest",
        choices=("builtin", "pack", "custom"),
        default="builtin",
        help=(
            "入库位置：builtin=assets/sfx/<key>.wav（覆盖内置素材，"
            "并自动摘掉过期的 CC0 溯源）；"
            "pack=assets/sfx/pack_elevenlabs/<key>.wav（官方扩展音包，随仓库分发）；"
            "custom=assets/sfx/custom/<key>.wav（只进本机动态库，不入 git）"
        ),
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印余额与计费估算，不调用生成")
    parser.add_argument(
        "--sync-manifest",
        action="store_true",
        help="清单同步模式：不联网、不生成，只按盘面已有文件补录实测数据到溯源清单",
    )
    parser.add_argument("--overwrite", action="store_true", help="覆盖已有素材（覆盖前自动备份）")
    parser.add_argument("--model", default=DEFAULT_MODEL_ID, help="模型 ID（默认 eleven_text_to_sound_v3）")
    parser.add_argument(
        "--loop-fallback",
        choices=("none", "v2"),
        default="none",
        help="loop 不被支持时：none=去掉 loop 重试；v2=换 eleven_text_to_sound_v2 重试",
    )
    parser.add_argument("--prompt-influence", type=float, default=None, help="prompt_influence（0~1，默认取词典值 0.45）")
    parser.add_argument("--envelope", choices=ENVELOPE_PROFILES, default=None, help="覆盖包络档位")
    parser.add_argument("--duration", type=float, default=None, help="覆盖时长（秒，自动夹紧到 0.5~30）")
    parser.add_argument("--loop", action="store_true", help="强制所有条目 loop=True")
    parser.add_argument("--delay", type=float, default=DEFAULT_DELAY_S, help="串行生成的间隔秒数（默认 0.4）")
    parser.add_argument("--timeout", type=float, default=180.0, help="单次 HTTP 超时秒数")
    parser.add_argument("--max-retries", type=int, default=3, help="429/5xx 的最大重试次数")
    parser.add_argument("--ffmpeg-bin", default="ffmpeg", help="ffmpeg 可执行文件（洗音用）")
    parser.add_argument(
        "--assets-root",
        default=str(BACKEND_DIR / "assets"),
        help="资产根目录（默认 backend/assets；音效在 <root>/sfx 下）",
    )
    parser.add_argument("--custom-key", default="", help="单条自定义音效的键（配合 --custom-prompt）")
    parser.add_argument("--custom-prompt", default="", help="单条自定义音效的英文 prompt")
    parser.add_argument("--custom-label", default="", help="单条自定义音效的中文标签")
    parser.add_argument("--custom-category", default="", help="单条自定义音效的细分类")
    parser.add_argument("--custom-group", default="", help="单条自定义音效的一级大类（动作/环境/转场/道具）")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.keys = _split_keys(args.keys)

    if not args.preset and not args.keys and not args.custom_key:
        parser.error("至少要给一个 --preset / --keys / --custom-key")
    if args.custom_key and not args.custom_prompt:
        parser.error("--custom-key 必须配合 --custom-prompt")

    specs = resolve_specs(args)
    if not specs:
        parser.error("没有解析出任何音效条目")

    assets_root = Path(args.assets_root).expanduser()
    manifest_path = assets_root / "sfx" / SOURCES_ELEVENLABS_FILENAME

    if args.sync_manifest:
        # 清单同步模式：不联网、不生成，只按盘面已有文件补录实测数据。
        rows = sync_manifest(
            specs,
            dest=args.dest,
            assets_root=assets_root,
            manifest_path=manifest_path,
            ffmpeg_bin=args.ffmpeg_bin,
        )
        print(f"清单已同步：{manifest_path}")
        print()
        print("| key | 状态 | 时长 | LUFS | 告警 |")
        print("| :--- | :--- | ---: | ---: | :--- |")
        for row in rows:
            warnings = row.get("warnings") or []
            print(
                f"| {row.get('key')} | {row.get('status')} | "
                f"{row.get('duration_ms') if row.get('duration_ms') is not None else '-'}ms | "
                f"{row.get('lufs') if row.get('lufs') is not None else '-'} | "
                f"{','.join(warnings) if warnings else '-'} |"
            )
        return 0

    api_key = resolve_api_key()
    if not api_key:
        print(
            "错误：找不到 ELEVENLABS_API_KEY（环境变量或仓库根 / backend 的 .env）",
            file=sys.stderr,
        )
        return 1

    subscription = fetch_subscription(api_key, timeout=min(args.timeout, 30.0))
    credits_left = remaining_credits(subscription)
    tier = (subscription or {}).get("tier")
    print("=== ElevenLabs 账户 ===")
    if subscription is None:
        print("订阅信息读取失败（跳过额度校验，不阻断生成）")
    else:
        print(f"套餐：{tier or '未知'}")
        used = subscription.get("character_count")
        limit = subscription.get("character_limit")
        print(f"已用 credits：{used} / 上限：{limit}")
        print(f"剩余 credits：{'未知' if credits_left is None else credits_left}")

    estimate = estimate_credits(specs)
    print()
    print("=== 本次计划 ===")
    print(f"条目数：{len(specs)}    预估消耗：{estimate} credits")
    for spec in specs:
        print(
            f"  - {spec.key:<22} {spec.envelope_profile:<10} "
            f"{clamp_duration(spec.duration_seconds):>5.2f}s  "
            f"{clamp_duration(spec.duration_seconds) * CREDITS_PER_SECOND:>6.0f} credits  "
            f"{spec.label}"
        )
    if credits_left is not None and estimate > credits_left:
        print(
            f"！预计消耗 {estimate} > 剩余 {credits_left}，可能中途失败（脚本会逐条记录失败项）",
            file=sys.stderr,
        )

    if args.dry_run:
        print()
        print("dry-run：未发起任何生成请求")
        return 0

    manifest = load_manifest(manifest_path)
    results: list[dict[str, Any]] = []
    failed: list[str] = []
    spent = 0.0
    tmp_dir = Path(tempfile.mkdtemp(prefix="elevenlabs_sfx_"))

    try:
        for index, spec in enumerate(specs, start=1):
            prefix = f"[{index}/{len(specs)}] {spec.key}"
            if not spec.prompt:
                print(f"{prefix} 跳过：没有 prompt")
                failed.append(spec.key)
                continue
            try:
                audio, meta = generate_sound(
                    spec,
                    api_key,
                    model_id=args.model,
                    prompt_influence=args.prompt_influence,
                    timeout=args.timeout,
                    max_retries=args.max_retries,
                    loop_fallback_model=(
                        FALLBACK_MODEL_ID if args.loop_fallback == "v2" else None
                    ),
                )
            except ElevenLabsError as exc:
                print(f"{prefix} 生成失败：{exc}", file=sys.stderr)
                failed.append(spec.key)
                results.append({"key": spec.key, "status": "failed", "reason": str(exc)})
                continue

            spent += float(meta.get("duration_seconds") or 0.0) * CREDITS_PER_SECOND
            result = install_audio(
                spec,
                audio,
                dest=args.dest,
                assets_root=assets_root,
                ffmpeg_bin=args.ffmpeg_bin,
                overwrite=args.overwrite,
                tmp_dir=tmp_dir,
            )
            result["model_id"] = meta.get("model_id")
            result["degraded"] = meta.get("degraded")
            result["duration_seconds"] = meta.get("duration_seconds")
            results.append(result)

            if result.get("status") == "ok":
                update_manifest_entry(manifest, spec, meta, result, dest=args.dest)
                warn = ""
                if result.get("warnings"):
                    warn = f"  ⚠ {','.join(result['warnings'])}"
                print(
                    f"{prefix} ✓ {result.get('duration_ms')}ms "
                    f"{result.get('lufs')}LUFS{warn}"
                )
            else:
                failed.append(spec.key)
                print(f"{prefix} ✗ {result.get('reason')}", file=sys.stderr)

            if args.delay > 0 and index < len(specs):
                time.sleep(args.delay)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # 溯源清单对 builtin / custom 都写（dest 字段区分归属）。
    save_manifest(manifest_path, manifest)
    print()
    print(f"溯源清单已更新：{manifest_path}")

    ok_count = sum(1 for item in results if item.get("status") == "ok")
    print()
    print("=== 汇总 ===")
    print(f"生成成功：{ok_count} / {len(specs)}    预估消耗：{round(spent, 2)} credits")
    if failed:
        print(f"失败/跳过：{len(failed)}（{', '.join(failed)}）")

    print()
    print("| key | 状态 | 时长 | LUFS | 路径 |")
    print("| :--- | :--- | ---: | ---: | :--- |")
    for item in results:
        duration_ms = item.get("duration_ms")
        lufs = item.get("lufs")
        print(
            f"| {item.get('key')} | {item.get('status')} | "
            f"{duration_ms if duration_ms is not None else '-'}ms | "
            f"{lufs if lufs is not None else '-'} | {item.get('path') or '-'} |"
        )
    return 0 if not failed else 2


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    sys.exit(main())
