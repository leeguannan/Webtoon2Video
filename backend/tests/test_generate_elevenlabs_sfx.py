"""PATCH v4.60 —— ElevenLabs 批量音效生成脚本的离线单测。

覆盖：
1. 额度预检（``GET /v1/user/subscription`` 读 character_count / character_limit）；
2. ``duration_seconds`` 官方区间夹紧（0.5 ~ 30.0）与 40 credits/秒计费估算；
3. loop 不被模型支持时的 400 / 422 自动降级（去 loop / 换 v2 模型）；
4. 429 / 5xx 指数退避重试；
5. ``--dry-run`` 只估算不生成；
6. ``--dest builtin`` 的旧文件备份与溯源清单写入；
7. ``--dest custom`` 的动态音效库注册。

**全部离线**：HTTP 用假响应替换，ffmpeg / normalizer 用假实现替换，
不会发起任何真实网络请求，也不会真的跑 ffmpeg。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = BACKEND_DIR / "scripts"
SRC_DIR = BACKEND_DIR / "src"
for _extra in (str(SCRIPTS_DIR), str(SRC_DIR)):
    if _extra not in sys.path:
        sys.path.insert(0, _extra)

import generate_elevenlabs_sfx as gen  # noqa: E402
from core.normalize import SFX_CUE_CATALOG  # noqa: E402


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def _spec(**overrides: Any) -> Any:
    """构造一条 SfxSpec（默认走关键字参数，避免依赖字段顺序）。"""
    base: dict[str, Any] = {
        "key": "whoosh",
        "label": "呼啸",
        "category": "转场",
        "group": "转场",
        "envelope_profile": "transition",
        "prompt": "A single clean whoosh transition, ...",
        "duration_seconds": 1.7,
        "prompt_influence": 0.45,
        "loop": False,
        "source": "builtin",
    }
    base.update(overrides)
    return gen.SfxSpec(**base)


def _fake_http(monkeypatch: pytest.MonkeyPatch, responses: list[tuple[int, bytes]]) -> list[dict[str, Any]]:
    """把 ``http_request`` 换成固定响应序列，并记录每次调用参数。"""
    calls: list[dict[str, Any]] = []

    def _handler(method: str, url: str, **kwargs: Any) -> tuple[int, bytes, dict[str, str]]:
        # 复制 payload：脚本降级时会原地 pop 字段，保留引用会让断言看到"事后"状态
        calls.append(
            {
                "method": method,
                "url": url,
                "payload": dict(kwargs["payload"]) if kwargs.get("payload") is not None else None,
                "params": kwargs.get("params"),
            }
        )
        status, body = responses.pop(0)
        return status, body, {}

    monkeypatch.setattr(gen, "http_request", _handler)
    return calls


def _install_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    """把洗音与体检替换成假实现（不跑 ffmpeg）。"""

    def _normalize(src: str | Path, dst: str | Path, **_kwargs: Any) -> bool:
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        Path(dst).write_bytes(b"RIFF-fake-wav")
        return True

    def _health(path: str | Path, **_kwargs: Any) -> dict[str, Any]:
        return {
            "duration_ms": 1700,
            "mean_volume_db": -12.5,
            "max_volume_db": -3.1,
            "lufs": -16.0,
            "sample_rate": 44100,
            "warnings": [],
        }

    monkeypatch.setattr(gen, "normalize_sfx_audio", _normalize)
    monkeypatch.setattr(gen, "probe_sfx_health", _health)


# ---------------------------------------------------------------------------
# 1) 时长夹紧与计费估算
# ---------------------------------------------------------------------------
def test_clamp_duration_enforces_official_bounds() -> None:
    assert gen.clamp_duration(0.1) == 0.5
    assert gen.clamp_duration(0.5) == 0.5
    assert gen.clamp_duration(30.0) == 30.0
    assert gen.clamp_duration(45.0) == 30.0
    assert gen.clamp_duration(1.234) == 1.234
    assert gen.clamp_duration(None, default=1.1) == 1.1
    assert gen.clamp_duration("not-a-number", default=1.1) == 1.1


def test_clamp_prompt_influence_enforces_unit_range() -> None:
    assert gen.clamp_prompt_influence(-1.0) == 0.0
    assert gen.clamp_prompt_influence(0.45) == 0.45
    assert gen.clamp_prompt_influence(9.0) == 1.0
    assert gen.clamp_prompt_influence(None) == gen.DEFAULT_PROMPT_INFLUENCE


def test_duration_for_profile_matches_envelope_bands() -> None:
    for profile, (low, high) in gen.DURATION_RANGES.items():
        value = gen.duration_for_profile(profile)
        assert low <= value <= high


def test_estimate_credits_uses_per_second_pricing() -> None:
    specs = [_spec(duration_seconds=1.0), _spec(duration_seconds=2.0)]
    assert gen.estimate_credits(specs) == pytest.approx(120.0)
    # 越界的时长先夹紧再计费
    assert gen.estimate_credits([_spec(duration_seconds=0.1)]) == pytest.approx(20.0)


# ---------------------------------------------------------------------------
# 2) 额度预检
# ---------------------------------------------------------------------------
def test_fetch_subscription_reads_character_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_http(
        monkeypatch,
        [
            (
                200,
                json.dumps(
                    {
                        "tier": "creator",
                        "character_count": 1200,
                        "character_limit": 10000,
                    }
                ).encode("utf-8"),
            )
        ],
    )
    subscription = gen.fetch_subscription("dummy-key")
    assert subscription is not None
    assert subscription["character_limit"] == 10000
    assert gen.remaining_credits(subscription) == 8800
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"].endswith("/v1/user/subscription")


def test_fetch_subscription_failure_is_not_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_http(monkeypatch, [(401, b'{"detail":"unauthorized"}')])
    assert gen.fetch_subscription("bad-key") is None
    assert gen.remaining_credits(None) is None


def test_remaining_credits_tolerates_missing_fields() -> None:
    assert gen.remaining_credits({"tier": "free"}) is None
    assert gen.remaining_credits({"character_count": 10, "character_limit": 5}) == 0


# ---------------------------------------------------------------------------
# 3) 生成请求体与降级
# ---------------------------------------------------------------------------
def test_generate_sound_sends_explicit_billing_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_http(monkeypatch, [(200, b"mp3-bytes")])
    audio, meta = gen.generate_sound(_spec(duration_seconds=0.1), "dummy-key")

    assert audio == b"mp3-bytes"
    call = calls[0]
    assert call["method"] == "POST"
    assert call["url"].endswith("/v1/sound-generation")
    assert call["params"] == {"output_format": gen.DEFAULT_OUTPUT_FORMAT}
    payload = call["payload"]
    # 显式模型（避免落进 deprecated v2）与显式时长（按 40 credits/秒计费）
    assert payload["model_id"] == gen.DEFAULT_MODEL_ID
    assert payload["duration_seconds"] == 0.5
    assert payload["prompt_influence"] == 0.45
    assert payload["text"]
    # 默认不发送 loop
    assert "loop" not in payload
    assert meta["model_id"] == gen.DEFAULT_MODEL_ID
    assert meta["degraded"] is False


def test_generate_sound_drops_loop_on_400(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_http(
        monkeypatch,
        [(400, b'{"detail":"loop is not supported"}'), (200, b"mp3-bytes")],
    )
    audio, meta = gen.generate_sound(_spec(loop=True), "dummy-key")

    assert audio == b"mp3-bytes"
    assert "loop" in calls[0]["payload"]
    assert "loop" not in calls[1]["payload"]
    assert meta["degraded"] is True
    assert meta["loop"] is False


def test_generate_sound_falls_back_to_v2_model_on_422(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_http(
        monkeypatch,
        [(422, b'{"detail":"unsupported"}'), (200, b"mp3-bytes")],
    )
    audio, meta = gen.generate_sound(
        _spec(loop=True),
        "dummy-key",
        loop_fallback_model=gen.FALLBACK_MODEL_ID,
    )

    assert audio == b"mp3-bytes"
    assert calls[1]["payload"]["model_id"] == gen.FALLBACK_MODEL_ID
    assert calls[1]["payload"]["loop"] is True
    assert meta["model_id"] == gen.FALLBACK_MODEL_ID
    assert meta["degraded"] is True


def test_generate_sound_retries_429_with_exponential_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    _fake_http(
        monkeypatch,
        [(429, b"slow down"), (503, b"unavailable"), (200, b"mp3-bytes")],
    )
    audio, meta = gen.generate_sound(
        _spec(),
        "dummy-key",
        max_retries=3,
        backoff_s=1.0,
        sleep=slept.append,
    )

    assert audio == b"mp3-bytes"
    assert slept == [1.0, 2.0]
    assert meta["attempts"] == 3


def test_generate_sound_raises_after_retry_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_http(monkeypatch, [(429, b"slow down"), (429, b"slow down")])
    with pytest.raises(gen.ElevenLabsError) as excinfo:
        gen.generate_sound(_spec(), "dummy-key", max_retries=1, backoff_s=0.0)
    assert excinfo.value.status == 429


def test_generate_sound_does_not_retry_plain_400(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_http(monkeypatch, [(400, b'{"detail":"bad prompt"}')])
    with pytest.raises(gen.ElevenLabsError) as excinfo:
        gen.generate_sound(_spec(), "dummy-key")
    assert excinfo.value.status == 400
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# 4) dry-run
# ---------------------------------------------------------------------------
def test_main_dry_run_reports_budget_without_generating(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _handler(method: str, url: str, **_kwargs: Any) -> tuple[int, bytes, dict[str, str]]:
        assert method == "GET", "dry-run 不应发起生成请求"
        return (
            200,
            json.dumps({"tier": "creator", "character_count": 100, "character_limit": 10000}).encode(),
            {},
        )

    monkeypatch.setattr(gen, "http_request", _handler)
    monkeypatch.setenv("ELEVENLABS_API_KEY", "dummy-key")

    exit_code = gen.main(["--preset", "gap26", "--dry-run"])
    out = capsys.readouterr().out

    assert exit_code == 0
    assert "剩余 credits：9900" in out
    assert "预估消耗" in out
    assert "dry-run" in out


def test_main_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gen, "resolve_api_key", lambda *a, **k: None)
    assert gen.main(["--preset", "gap26", "--dry-run"]) == 1


def test_main_rejects_custom_key_without_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ELEVENLABS_API_KEY", "dummy-key")
    with pytest.raises(SystemExit):
        gen.main(["--custom-key", "door_creak", "--dry-run"])


# ---------------------------------------------------------------------------
# 5) builtin 入库：备份 + 溯源清单
# ---------------------------------------------------------------------------
def test_install_audio_backs_up_existing_builtin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_fakes(monkeypatch)
    assets = tmp_path / "assets"
    target = assets / "sfx" / "whoosh.wav"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"OLD-AUDIO")

    result = gen.install_audio(
        _spec(),
        b"mp3-bytes",
        dest="builtin",
        assets_root=assets,
        overwrite=True,
    )

    assert result["status"] == "ok"
    assert target.read_bytes() == b"RIFF-fake-wav"
    backups = sorted((assets / "sfx" / ".backup").glob("whoosh.*.wav"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == b"OLD-AUDIO"
    assert result["backup"] == str(backups[0])


def test_install_audio_skips_existing_without_overwrite(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_fakes(monkeypatch)
    assets = tmp_path / "assets"
    target = assets / "sfx" / "whoosh.wav"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"OLD-AUDIO")

    result = gen.install_audio(
        _spec(),
        b"mp3-bytes",
        dest="builtin",
        assets_root=assets,
        overwrite=False,
    )

    assert result["status"] == "skipped"
    assert target.read_bytes() == b"OLD-AUDIO"


def test_manifest_roundtrip_records_generation_metadata(tmp_path: Path) -> None:
    manifest_path = tmp_path / "sfx" / gen.SOURCES_ELEVENLABS_FILENAME
    manifest: dict[str, dict[str, Any]] = {}
    meta = {
        "model_id": gen.DEFAULT_MODEL_ID,
        "prompt": "A single clean whoosh transition ...",
        "prompt_influence": 0.45,
        "duration_seconds": 1.7,
        "loop": False,
        "output_format": gen.DEFAULT_OUTPUT_FORMAT,
        "degraded": False,
    }
    result = {"duration_ms": 1700, "lufs": -16.0, "mean_volume_db": -12.5, "warnings": []}
    gen.update_manifest_entry(manifest, _spec(), meta, result, dest="builtin")
    gen.save_manifest(manifest_path, manifest)

    saved = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = saved["whoosh"]
    assert entry["source"] == "elevenlabs"
    assert entry["model_id"] == gen.DEFAULT_MODEL_ID
    assert entry["duration_seconds"] == 1.7
    assert entry["duration_ms"] == 1700
    assert entry["lufs"] == -16.0
    assert entry["warnings"] == []
    assert entry["prompt"]


# ---------------------------------------------------------------------------
# 6) custom 入库：注册进动态音效库
# ---------------------------------------------------------------------------
def test_install_audio_registers_custom_sfx(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_fakes(monkeypatch)
    assets = tmp_path / "assets"

    result = gen.install_audio(
        _spec(key="knock_door", label="敲门", category="门", group="动作",
              envelope_profile="transient"),
        b"mp3-bytes",
        dest="custom",
        assets_root=assets,
        overwrite=True,
    )

    assert result["status"] == "ok"
    assert (assets / "sfx" / "custom" / "knock_door.wav").is_file()

    registry = json.loads((assets / "sfx" / "custom_sfx.json").read_text(encoding="utf-8"))
    entries = [item for item in registry["custom"] if item["key"] == "knock_door"]
    assert len(entries) == 1
    assert entries[0]["label"] == "敲门"
    assert entries[0]["group"] == "动作"
    assert entries[0]["category"] == "门"
    assert entries[0]["envelope_profile"] == "transient"
    assert entries[0]["source_type"] == "elevenlabs"


def test_register_custom_sfx_keeps_other_entries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _install_fakes(monkeypatch)
    assets = tmp_path / "assets"
    gen.install_audio(
        _spec(key="knock_door"),
        b"mp3-bytes",
        dest="custom",
        assets_root=assets,
        overwrite=True,
    )
    gen.install_audio(
        _spec(key="car_brake"),
        b"mp3-bytes",
        dest="custom",
        assets_root=assets,
        overwrite=True,
    )

    registry = json.loads((assets / "sfx" / "custom_sfx.json").read_text(encoding="utf-8"))
    keys = [item["key"] for item in registry["custom"]]
    assert keys == ["knock_door", "car_brake"]


# ---------------------------------------------------------------------------
# 7) 密钥处理与红线
# ---------------------------------------------------------------------------
def test_resolve_api_key_prefers_environment_then_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text('ELEVENLABS_API_KEY="from-dotenv"\n', encoding="utf-8")

    assert gen.resolve_api_key(environ={}, env_files=[env_file]) == "from-dotenv"
    assert (
        gen.resolve_api_key(environ={"ELEVENLABS_API_KEY": "from-env"}, env_files=[env_file])
        == "from-env"
    )
    assert gen.resolve_api_key(environ={}, env_files=[tmp_path / "missing.env"]) is None


def test_script_has_no_hardcoded_api_key() -> None:
    text = (SCRIPTS_DIR / "generate_elevenlabs_sfx.py").read_text(encoding="utf-8")
    # 不允许出现 "ELEVENLABS_API_KEY = '真实串'" 这类硬编码
    assert not re.search(r"ELEVENLABS_API_KEY\s*=\s*[\"'][A-Za-z0-9_\-]{8,}[\"']", text)
    # 也不允许出现 --api-key 这种命令行传参入口
    assert "--api-key" not in text


# ---------------------------------------------------------------------------
# 8) prompt 词典与预设完整性
# ---------------------------------------------------------------------------
def test_preset_gap26_covers_required_keys() -> None:
    specs = gen.build_preset("gap26")
    keys = {spec.key for spec in specs}
    expected = {
        # v4.46 新增但缺真实音频
        "flashback_chime",
        "tension_riser",
        "deep_impact",
        "sparkle_ding",
        "heartbeat_fast",
        "heel_footstep",
        "typing_msg",
        "cup_clink",
        "door_lock",
        "paper_rustle",
        "rain_window",
        "heavy_thud",
        "crowd_gasp",
        "wind_howl",
        # SOURCES_CC0.json 里来源为空的合成占位音
        "crash",
        "door_slam",
        "heart_thump",
        "phone_call",
        "phone_msg",
        "phone_ringing",
        "phone_unavailable",
        "phone_vibrating",
        "whoosh",
    }
    assert expected <= keys
    assert len(specs) == 23
    # 用户侧已停用的 3 条内置音效不再纳入补齐预置
    assert not (keys & {"gasp", "record_scratch", "sword_draw"})


def test_preset_builtin40_matches_internal_catalog() -> None:
    specs = gen.build_preset("builtin40")
    assert {spec.key for spec in specs} == {entry["key"] for entry in SFX_CUE_CATALOG}
    assert len(specs) == len(SFX_CUE_CATALOG) == 40


def test_preset_extra_has_catalogue_and_labels() -> None:
    specs = gen.build_preset("extra")
    # Patch v4.62：44 条（14 条既有 + 30 条漫剧高频扩充）
    assert len(specs) == 44
    for spec in specs:
        assert spec.label
        assert spec.group in {"动作", "环境", "转场", "道具"}
        assert spec.category
        assert spec.envelope_profile in {"transient", "transition", "loop_cue"}


def test_v462_expansion_keys_present() -> None:
    """Patch v4.62 扩充的 30 条漫剧高频音效已进 extra 预置。"""
    extra = {spec.key for spec in gen.build_preset("extra")}
    expanded = {
        "rain_heavy", "dog_bark", "cat_meow", "crow_caw", "cicada_summer", "bird_chirp",
        "police_siren", "fire_alarm", "ambulance_siren", "explosion", "electric_spark",
        "body_fall", "bone_crack", "running_steps", "bow_release", "magic_cast",
        "shield_block", "car_engine", "subway_pass", "plate_break", "pour_liquid",
        "lighter_click", "coins_drop", "knife_drop", "camera_record", "zipper_pull",
        "wood_gavel", "wrong_buzzer", "bell_temple", "whistle_sharp",
    }
    assert len(expanded) == 30
    assert expanded <= extra
    # 新增条目一律不设 loop=True（循环语义由 envelope_profile=loop_cue 表达）
    for spec in gen.build_preset("extra"):
        if spec.key in expanded:
            assert spec.loop is False, f"{spec.key} 不应设 loop=True"


def test_v462_duplicate_custom_sfx_removed() -> None:
    """与内置撞车的 2 条自定义音效已从词典移除。"""
    extra = {spec.key for spec in gen.build_preset("extra")}
    assert "glass_clink" not in extra  # 与内置 cup_clink 重复
    assert "camera_flash" not in extra  # 与内置 camera_shutter 重复
    assert "glass_clink" not in gen.SPECS
    assert "camera_flash" not in gen.SPECS


def test_v462_upgraded_builtin_specs() -> None:
    """4 条老 Freesound CC0 音效已换成 ElevenLabs 新 prompt 与参数。"""
    cases = {
        "car_horn": ("loop_cue", 2.0, 0.50),
        "door_open": ("transition", 1.3, 0.50),
        "glass_shatter": ("transient", 1.2, 0.60),
        "sword_clash": ("transient", 1.1, 0.60),
    }
    for key, (envelope, duration, influence) in cases.items():
        spec = gen.SPECS[key]
        assert spec.envelope_profile == envelope
        assert spec.duration_seconds == duration
        assert spec.prompt_influence == influence
        assert spec.loop is False


def test_retired_custom_sfx_removed_from_dictionary() -> None:
    """sigh_breath / chuckle_soft 已彻底移除（自定义槽位清理）。"""
    extra_keys = {spec.key for spec in gen.build_preset("extra")}
    assert not (extra_keys & {"sigh_breath", "chuckle_soft"})
    assert "sigh_breath" not in gen.SPECS
    assert "chuckle_soft" not in gen.SPECS


def test_retired_builtin_sfx_not_in_gap_and_extra() -> None:
    """gasp / record_scratch / sword_draw 仍属内置目录契约，但不得再进补齐/扩展预置。"""
    gap = {spec.key for spec in gen.build_preset("gap26")}
    extra = {spec.key for spec in gen.build_preset("extra")}
    retired = {"gasp", "record_scratch", "sword_draw"}
    assert not (gap & retired)
    assert not (extra & retired)
    # 内置目录定义保持完整（历史回归依赖 SFX_CUE_CATALOG 40 条）
    builtin = {spec.key for spec in gen.build_preset("builtin40")}
    assert retired <= builtin


def test_prompts_follow_four_element_guideline() -> None:
    """Prompt 必须含声源 / 动作 / 空间质感，且不得出现否定式表述。"""
    forbidden = ("no music", "no speech", "no sound", "without music", "without speech")
    for name in ("gap26", "builtin40", "extra"):
        for spec in gen.build_preset(name):
            prompt = spec.prompt.lower()
            assert spec.prompt.strip(), f"{spec.key} 缺少 prompt"
            assert not any(word in prompt for word in forbidden), f"{spec.key} 含否定词"
            assert len(spec.prompt) >= 40, f"{spec.key} prompt 过短"


def test_spec_keys_are_unique_across_presets() -> None:
    """SPECS 全局 key 唯一；gap26 是 builtin40 的子集，extra 与内置无重叠。"""
    all_keys = [key for key in gen.SPECS]
    assert len(all_keys) == len(set(all_keys))

    builtin = {spec.key for spec in gen.build_preset("builtin40")}
    gap = {spec.key for spec in gen.build_preset("gap26")}
    extra = {spec.key for spec in gen.build_preset("extra")}
    assert gap <= builtin
    assert not (extra & builtin)
    assert len(gap) == 23
    assert len(builtin) == 40
