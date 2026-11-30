#!/usr/bin/env python3
"""PATCH v4.46：把 ``backend/assets/sfx/`` 里的内置音效统一重整一次。

**这个脚本不参与线上出片流水线**：它只在素材入库/替换后人工（或交付前）
跑一次，把历史遗留的「超长整段录音 + 音量参差 + mp3/wav 混装」一次性收敛到
统一标准：

* 按曲库条目上的 ``envelope_profile`` 去前导/尾部静音、裁剪到档位上限、
  加尾部淡出（瞬态 ≤1.4s、节奏信号 ≤2.4s、转场 ≤2.0s）；
* 归一到 ``-16 LUFS`` / ``TP=-1.5``，统一输出 ``44100Hz`` 单声道→双声道
  ``pcm_s16le`` 的 ``.wav``；
* 删除同 key 的旧扩展名文件，保证 ``<key>.wav`` 唯一，``resolve_sfx_asset``
  不会命中两套同名素材；
* 回写 ``SOURCES_CC0.json``：标注 ``normalized: true`` 并记下实测
  ``duration_ms`` / 响度 / LUFS。

用法::

    # 先体检、不落盘（看哪些会被裁、会被判超长/偏轻）
    python backend/scripts/normalize_sfx_assets.py --dry-run

    # 真正重整全部内置素材
    python backend/scripts/normalize_sfx_assets.py

    # 只重整某几条
    python backend/scripts/normalize_sfx_assets.py --only phone_vibrating --only punch
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve()
BACKEND_DIR = SCRIPT_PATH.parent.parent
SRC_DIR = BACKEND_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from core.normalize import SFX_CUE_CATALOG  # noqa: E402
from core.sfx_normalizer import (  # noqa: E402
    DEFAULT_ENVELOPE_PROFILE,
    ffmpeg_available,
    normalize_sfx_audio,
    probe_sfx_health,
)

#: 盘面可能出现的音频后缀（按优先级查找，``.wav`` 优先）。
AUDIO_SUFFIXES: tuple[str, ...] = (".wav", ".mp3", ".m4a", ".ogg")


def _profile_map() -> dict[str, str]:
    """从曲库目录读出「音效键 → 包络档位」。"""
    return {
        entry["key"]: (entry.get("envelope_profile") or DEFAULT_ENVELOPE_PROFILE)
        for entry in SFX_CUE_CATALOG
    }


def _find_asset(assets_dir: Path, key: str) -> Path | None:
    """按后缀优先级找某 key 的现有素材。"""
    for suffix in AUDIO_SUFFIXES:
        candidate = assets_dir / f"{key}{suffix}"
        if candidate.is_file():
            return candidate
    return None


def _load_sources(path: Path) -> dict[str, dict[str, object]]:
    """读溯源清单；不存在或损坏时给空字典（不阻断重整）。"""
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {str(key): value for key, value in payload.items() if isinstance(value, dict)}


def _format_health(report: dict[str, object]) -> str:
    """把体检指标压成一行日志。"""
    duration = report.get("duration_ms")
    mean_db = report.get("mean_volume_db")
    lufs = report.get("lufs")
    warnings = report.get("warnings") or []
    duration_text = f"{int(duration) / 1000:.2f}s" if isinstance(duration, int) else "?"
    mean_text = f"{float(mean_db):.1f}dB" if isinstance(mean_db, (int, float)) else "?"
    lufs_text = f"{float(lufs):.1f}LUFS" if isinstance(lufs, (int, float)) else "?"
    warn_text = f" ⚠{','.join(str(item) for item in warnings)}" if warnings else ""
    return f"{duration_text} {mean_text} {lufs_text}{warn_text}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把内置音效素材统一重整为标准 wav（-16 LUFS / 44.1kHz / 档位裁剪）"
    )
    parser.add_argument(
        "--assets-dir",
        default=str(BACKEND_DIR / "assets" / "sfx"),
        help="音效资产目录（默认 backend/assets/sfx）",
    )
    parser.add_argument("--ffmpeg-bin", default="ffmpeg", help="ffmpeg 可执行文件名/路径")
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        help="只重整指定音效键（可重复；默认全部内置条目）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只体检、不写文件")
    parser.add_argument(
        "--allow-missing-ffmpeg",
        action="store_true",
        help="没有 ffmpeg 时不直接退出（只打印体检结果）",
    )
    args = parser.parse_args(argv)

    assets_dir = Path(args.assets_dir)
    if not assets_dir.is_dir():
        print(f"错误：资产目录不存在：{assets_dir}", file=sys.stderr)
        return 1
    if not ffmpeg_available(str(args.ffmpeg_bin)) and not args.allow_missing_ffmpeg:
        print("错误：找不到 ffmpeg/ffprobe，无法重整素材", file=sys.stderr)
        return 1

    profiles = _profile_map()
    keys = list(args.only) if args.only else sorted(profiles)
    sources_path = assets_dir / "SOURCES_CC0.json"
    sources = _load_sources(sources_path)

    changed = 0
    missing: list[str] = []
    failed: list[str] = []
    for key in keys:
        profile = profiles.get(key, DEFAULT_ENVELOPE_PROFILE)
        source = _find_asset(assets_dir, key)
        if source is None:
            missing.append(key)
            continue
        before = probe_sfx_health(source, ffmpeg_bin=str(args.ffmpeg_bin))
        print(f"[{key}] {profile} ← {source.name}  {_format_health(before)}")

        tmp = assets_dir / f".{key}.normalized.wav"
        ok = normalize_sfx_audio(
            source,
            tmp,
            category_profile=profile,
            ffmpeg_bin=str(args.ffmpeg_bin),
        )
        if not ok:
            failed.append(key)
            print(f"  ! 标准化失败，保留原文件：{source.name}", file=sys.stderr)
            tmp.unlink(missing_ok=True)
            continue

        after = probe_sfx_health(tmp, ffmpeg_bin=str(args.ffmpeg_bin))
        print(f"  → {_format_health(after)}")
        if args.dry_run:
            tmp.unlink(missing_ok=True)
            continue

        final = assets_dir / f"{key}.wav"
        # 先清掉同 key 的所有旧扩展名（含 .wav 自身），再落最终文件。
        for suffix in AUDIO_SUFFIXES:
            stale = assets_dir / f"{key}{suffix}"
            if stale.is_file() and stale != tmp:
                stale.unlink()
        tmp.replace(final)
        changed += 1

        entry = dict(sources.get(key) or {})
        entry.update(
            {
                "normalized": True,
                "normalized_at": datetime.now().isoformat(timespec="seconds"),
                "duration_ms": after.get("duration_ms"),
                "mean_volume_db": after.get("mean_volume_db"),
                "lufs": after.get("lufs"),
                "warnings": list(after.get("warnings") or []),
            }
        )
        sources[key] = entry

    if changed and not args.dry_run:
        sources_path.write_text(
            json.dumps(sources, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        print(f"溯源清单已更新：{sources_path}（{changed} 条）")

    if missing:
        print(
            f"提示：{len(missing)} 个条目盘面无素材（靠 fallback 回源）："
            + ", ".join(missing),
            file=sys.stderr,
        )
    if failed:
        print(f"警告：{len(failed)} 条标准化失败：{', '.join(failed)}", file=sys.stderr)
    print(f"完成：重整 {changed} 条" + ("（dry-run，未落盘）" if args.dry_run else ""))
    return 0 if not failed else 2


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    sys.exit(main())
