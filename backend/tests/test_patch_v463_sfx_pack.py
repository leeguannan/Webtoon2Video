"""PATCH v4.63 —— ElevenLabs 官方扩展音包（pack_elevenlabs）纳入版本分发。

覆盖：
1. **清单读取**：``pack_manifest.json`` 缺失 / 损坏时返回空清单，不抛异常
   （历史单测用空 ``tmp_path`` 当盘面，必须 100% 兼容）；
2. **目录合并**：内置 40 条 → 扩展包 items → 用户 custom，同名时后者优先；
3. **默认停用**：``default_hidden`` 随仓库生效，``unhidden`` 能压回来；
4. **素材解析**：``custom/`` → ``sfx/`` → ``pack_elevenlabs/`` 三级优先级，
   回源链同样跑三档；
5. **曲库接口来源判定**：官方扩展包与 ElevenLabs 覆写的内置音效报
   ``elevenlabs``，不再误报 ``freesound_cc0``；
6. **停用 / 还原接口**：扩展包条目可停用，``default_hidden`` 条目可还原；
7. **生成脚本**：``--dest pack`` 落到扩展包目录并登记清单，
   ``--dest builtin`` 覆盖时摘掉过期的 CC0 溯源。

全部离线：纯函数 + TestClient + 临时盘面，不触网、不跑 ffmpeg。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from core.config import AppConfig, WorkspaceConfig
from core.normalize import (
    SFX_CUE_CATALOG,
    SFX_PACK_DIRNAME,
    SFX_PACK_MANIFEST_FILENAME,
    get_effective_sfx_catalog,
    get_effective_sfx_keys,
    is_known_sfx_key,
    is_valid_sfx_key,
    load_custom_sfx_config,
    load_elevenlabs_pack_manifest,
    load_pack_sfx_keys,
    save_custom_sfx_config,
)
from stages import s7_renderer
from stages.s7_parts.s7_audio_mix import resolve_sfx_asset
from web.server import create_app

BACKEND_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = BACKEND_DIR / "scripts"
SRC_DIR = BACKEND_DIR / "src"
for _extra in (str(SCRIPTS_DIR), str(SRC_DIR)):
    if _extra not in sys.path:
        sys.path.insert(0, _extra)

import generate_elevenlabs_sfx as gen  # noqa: E402

#: 一条内置音效键（用作扩展包条目 / 默认停用的参照）。
BUILTIN_KEY = "thunder"

#: 扩展包里自定义的两条键（不与内置 40 条重名）。
PACK_KEY_A = "pack_thunder_roll"
PACK_KEY_B = "pack_glass_crack"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
@pytest.fixture()
def assets(tmp_path: Path) -> Path:
    """一个干净的盘面目录（只含 sfx 子目录）。"""
    root = tmp_path / "assets"
    (root / "sfx").mkdir(parents=True, exist_ok=True)
    return root


def _write_pack_manifest(
    assets: Path,
    *,
    items: list[dict[str, Any]] | None = None,
    default_hidden: list[str] | None = None,
) -> None:
    """写一份官方扩展包清单（默认两条 entry）。"""
    pack_dir = assets / "sfx" / SFX_PACK_DIRNAME
    pack_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "source_type": "elevenlabs",
        "default_hidden": list(default_hidden or []),
        "items": items
        if items is not None
        else [
            {
                "key": PACK_KEY_A,
                "label": "扩展雷声滚",
                "category": "天气",
                "group": "环境",
                "fallback_key": "",
                "envelope_profile": "loop_cue",
            },
            {
                "key": PACK_KEY_B,
                "label": "扩展玻璃裂",
                "category": "碎裂",
                "group": "道具",
                "fallback_key": "",
                "envelope_profile": "transient",
            },
        ],
    }
    (pack_dir / SFX_PACK_MANIFEST_FILENAME).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _touch(path: Path) -> Path:
    """造一个空音频文件（解析只看文件名是否存在）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"RIFF")
    return path


@pytest.fixture()
def client(assets: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """把「盘面」指到临时目录的 TestClient（三处 assets_root 都要改）。"""
    monkeypatch.setattr("core.config.assets_root", lambda: assets)
    monkeypatch.setattr("web.server.assets_root", lambda: assets)
    monkeypatch.setattr(s7_renderer, "assets_root", lambda: assets)
    config = AppConfig(workspace=WorkspaceConfig(root=tmp_path / "ws"))
    return TestClient(create_app(config))


# ---------------------------------------------------------------------------
# 1. 清单读取：缺失 / 损坏零报错
# ---------------------------------------------------------------------------
def test_pack_manifest_missing_returns_empty_manifest(assets: Path) -> None:
    manifest = load_elevenlabs_pack_manifest(assets)
    assert manifest["items"] == []
    assert manifest["default_hidden"] == []
    assert manifest["version"] == 0
    assert load_pack_sfx_keys(assets) == ()
    # 空盘面下生效曲库就是内置 40 条，一字不多。
    assert len(get_effective_sfx_catalog(assets)) == len(SFX_CUE_CATALOG)


def test_pack_manifest_broken_json_returns_empty(assets: Path) -> None:
    pack_dir = assets / "sfx" / SFX_PACK_DIRNAME
    pack_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / SFX_PACK_MANIFEST_FILENAME).write_text("{not json", encoding="utf-8")
    assert load_elevenlabs_pack_manifest(assets)["items"] == []
    assert len(get_effective_sfx_catalog(assets)) == len(SFX_CUE_CATALOG)


def test_pack_manifest_ignores_invalid_items(assets: Path) -> None:
    _write_pack_manifest(
        assets,
        items=[
            {"key": "bad key with space"},
            {"label": "没有 key"},
            {
                "key": PACK_KEY_A,
                "label": "扩展雷声滚",
                "category": "天气",
                "group": "环境",
            },
            {"key": PACK_KEY_A, "label": "重复键"},
        ],
    )
    keys = load_pack_sfx_keys(assets)
    assert keys == (PACK_KEY_A,)


# ---------------------------------------------------------------------------
# 2. 目录合并
# ---------------------------------------------------------------------------
def test_pack_items_merge_into_catalog(assets: Path) -> None:
    _write_pack_manifest(assets)
    catalog = get_effective_sfx_catalog(assets)
    keys = [entry["key"] for entry in catalog]
    assert len(catalog) == len(SFX_CUE_CATALOG) + 2
    assert PACK_KEY_A in keys and PACK_KEY_B in keys
    # 内置 40 条原样保留在前，扩展包追加在后。
    assert keys[: len(SFX_CUE_CATALOG)] == [entry["key"] for entry in SFX_CUE_CATALOG]

    entry = next(item for item in catalog if item["key"] == PACK_KEY_A)
    assert entry["label"] == "扩展雷声滚"
    assert entry["group"] == "环境"
    assert entry["envelope_profile"] == "loop_cue"

    # 扩展包键算「目录里存在」，也就能被剧本归一化认出来。
    assert is_known_sfx_key(PACK_KEY_A, assets)
    assert is_valid_sfx_key(PACK_KEY_A, assets)


def test_custom_entry_overrides_same_pack_key(assets: Path) -> None:
    """用户本机 custom 与扩展包同名时以用户为准（不被扩展包覆盖）。"""
    _write_pack_manifest(assets)
    config = load_custom_sfx_config(assets)
    config["custom"].append(
        {
            "key": PACK_KEY_A,
            "label": "用户改的雷",
            "category": "天气",
            "group": "环境",
            "fallback_key": "",
            "envelope_profile": "transient",
            "source_type": "custom_upload",
        }
    )
    save_custom_sfx_config(config, assets)

    catalog = get_effective_sfx_catalog(assets)
    entry = next(item for item in catalog if item["key"] == PACK_KEY_A)
    assert entry["label"] == "用户改的雷"
    assert entry["envelope_profile"] == "transient"
    # 同名只出现一次。
    assert [item["key"] for item in catalog].count(PACK_KEY_A) == 1


# ---------------------------------------------------------------------------
# 3. 默认停用 / 还原
# ---------------------------------------------------------------------------
def test_pack_default_hidden_applies(assets: Path) -> None:
    _write_pack_manifest(assets, default_hidden=[BUILTIN_KEY])
    keys = get_effective_sfx_keys(assets)
    assert BUILTIN_KEY not in keys
    # 「能不能选用」为 False，但「目录里存在」仍为 True（剧本归一化不漂移）。
    assert is_valid_sfx_key(BUILTIN_KEY, assets) is False
    assert is_known_sfx_key(BUILTIN_KEY, assets) is True


def test_unhidden_overrides_pack_default_hidden(assets: Path) -> None:
    _write_pack_manifest(assets, default_hidden=[BUILTIN_KEY])
    config = load_custom_sfx_config(assets)
    config["unhidden"] = [BUILTIN_KEY]
    save_custom_sfx_config(config, assets)

    assert BUILTIN_KEY in get_effective_sfx_keys(assets)
    assert is_valid_sfx_key(BUILTIN_KEY, assets) is True


def test_local_hidden_still_applies_to_pack_items(assets: Path) -> None:
    """本机 hidden 也能停用扩展包条目。"""
    _write_pack_manifest(assets)
    config = load_custom_sfx_config(assets)
    config["hidden"] = [PACK_KEY_B]
    save_custom_sfx_config(config, assets)

    keys = get_effective_sfx_keys(assets)
    assert PACK_KEY_A in keys
    assert PACK_KEY_B not in keys


# ---------------------------------------------------------------------------
# 4. 素材解析三级优先级
# ---------------------------------------------------------------------------
def test_resolve_sfx_asset_prefers_custom_then_main_then_pack(assets: Path) -> None:
    pack_file = _touch(assets / "sfx" / SFX_PACK_DIRNAME / f"{PACK_KEY_A}.wav")
    assert resolve_sfx_asset(PACK_KEY_A, assets_dir=assets) == pack_file

    main_file = _touch(assets / "sfx" / f"{PACK_KEY_A}.wav")
    assert resolve_sfx_asset(PACK_KEY_A, assets_dir=assets) == main_file

    custom_file = _touch(assets / "sfx" / "custom" / f"{PACK_KEY_A}.wav")
    assert resolve_sfx_asset(PACK_KEY_A, assets_dir=assets) == custom_file


def test_resolve_sfx_asset_fallback_chain_reaches_pack(assets: Path) -> None:
    """主键没有素材时，按 fallback_key 回源同样能落到扩展包。"""
    # punch 的 fallback 是 crash（内置目录契约）。
    pack_crash = _touch(assets / "sfx" / SFX_PACK_DIRNAME / "crash.wav")
    assert resolve_sfx_asset("punch", assets_dir=assets) == pack_crash


# ---------------------------------------------------------------------------
# 5. 曲库接口的 source_type 判定
# ---------------------------------------------------------------------------
def _write_sources(assets: Path, name: str, payload: dict[str, Any]) -> None:
    (assets / "sfx" / name).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def test_library_payload_reports_pack_as_elevenlabs(
    client: TestClient, assets: Path
) -> None:
    _write_pack_manifest(assets)
    _touch(assets / "sfx" / SFX_PACK_DIRNAME / f"{PACK_KEY_A}.wav")
    _write_sources(
        assets,
        "SOURCES_ELEVENLABS.json",
        {PACK_KEY_A: {"dest": "pack", "prompt": "thunder roll"}},
    )

    payload = client.get("/api/sfx-library").json()
    item = next(entry for entry in payload["items"] if entry["key"] == PACK_KEY_A)
    assert item["source_type"] == "elevenlabs"
    assert item["is_builtin"] is True
    assert item["in_pack"] is True
    assert item["available"] is True
    assert item["cc0_source"] is None
    assert item["elevenlabs_source"]["dest"] == "pack"
    # 扩展包条目不能被当成「用户自定义」混进 custom_keys（避免被删 API 误处理）。
    assert PACK_KEY_A not in payload["custom_keys"]
    assert PACK_KEY_A in payload["pack_keys"]


def test_library_payload_upgraded_builtin_is_not_freesound_cc0(
    client: TestClient, assets: Path
) -> None:
    """内置素材被 ElevenLabs 覆写后，即便 CC0 清单还残留旧记录也报 elevenlabs。"""
    _touch(assets / "sfx" / f"{BUILTIN_KEY}.wav")
    _write_sources(
        assets,
        "SOURCES_ELEVENLABS.json",
        {BUILTIN_KEY: {"dest": "builtin", "prompt": "distant thunder"}},
    )
    # 故意留一条过期 CC0 记录，验证判定优先级压过它。
    _write_sources(
        assets,
        "SOURCES_CC0.json",
        {BUILTIN_KEY: {"sound_id": "123", "author": "old"}},
    )

    payload = client.get("/api/sfx-library").json()
    item = next(entry for entry in payload["items"] if entry["key"] == BUILTIN_KEY)
    assert item["source_type"] == "elevenlabs"
    assert item["cc0_source"] is None
    assert item["in_pack"] is False


def test_library_payload_keeps_custom_upload_priority(
    client: TestClient, assets: Path
) -> None:
    """用户上传音频的优先级最高，不能被打成 elevenlabs。"""
    _write_pack_manifest(assets)
    _touch(assets / "sfx" / SFX_PACK_DIRNAME / f"{PACK_KEY_A}.wav")
    _touch(assets / "sfx" / "custom" / f"{PACK_KEY_A}.wav")
    _write_sources(
        assets,
        "SOURCES_ELEVENLABS.json",
        {PACK_KEY_A: {"dest": "pack"}},
    )

    payload = client.get("/api/sfx-library").json()
    item = next(entry for entry in payload["items"] if entry["key"] == PACK_KEY_A)
    assert item["source_type"] == "custom_upload"
    assert item["has_custom_audio"] is True


def test_library_payload_plain_builtin_stays_cc0(client: TestClient, assets: Path) -> None:
    """既不在扩展包、也不在 ElevenLabs 清单里的内置音效保持原口径。"""
    payload = client.get("/api/sfx-library").json()
    item = next(
        entry for entry in payload["items"] if entry["key"] == SFX_CUE_CATALOG[0]["key"]
    )
    assert item["source_type"] == "builtin_cc0"
    assert item["elevenlabs_source"] is None


# ---------------------------------------------------------------------------
# 6. 停用 / 还原接口
# ---------------------------------------------------------------------------
def test_api_disable_then_restore_pack_item(client: TestClient, assets: Path) -> None:
    _write_pack_manifest(assets)
    _touch(assets / "sfx" / SFX_PACK_DIRNAME / f"{PACK_KEY_B}.wav")

    resp = client.delete(f"/api/sfx-library/{PACK_KEY_B}?mode=disable")
    assert resp.status_code == 200
    assert PACK_KEY_B not in [entry["key"] for entry in resp.json()["items"]]

    resp = client.post(f"/api/sfx-library/{PACK_KEY_B}/restore")
    assert resp.status_code == 200
    assert PACK_KEY_B in [entry["key"] for entry in resp.json()["items"]]


def test_api_cannot_delete_pack_item_directly(client: TestClient, assets: Path) -> None:
    """扩展包是官方资产：不能直接删，只能停用。"""
    _write_pack_manifest(assets)
    resp = client.delete(f"/api/sfx-library/{PACK_KEY_A}")
    assert resp.status_code == 400
    assert "不能直接删除" in resp.json()["detail"]


def test_api_restore_default_hidden_records_unhidden(
    client: TestClient, assets: Path
) -> None:
    _write_pack_manifest(assets, default_hidden=[BUILTIN_KEY])
    assert BUILTIN_KEY not in [entry["key"] for entry in get_effective_sfx_catalog(assets)]

    resp = client.post(f"/api/sfx-library/{BUILTIN_KEY}/restore")
    assert resp.status_code == 200
    items = [entry["key"] for entry in resp.json()["items"]]
    assert BUILTIN_KEY in items
    assert BUILTIN_KEY in resp.json()["unhidden_keys"]
    # 落盘的 unhidden 才是真的（重启后仍生效）。
    assert BUILTIN_KEY in load_custom_sfx_config(assets)["unhidden"]

    # 再点一次还原 —— 已经启用，应当 404 而不是重复写入。
    again = client.post(f"/api/sfx-library/{BUILTIN_KEY}/restore")
    assert again.status_code == 404


def test_api_disable_clears_unhidden(client: TestClient, assets: Path) -> None:
    _write_pack_manifest(assets, default_hidden=[BUILTIN_KEY])
    client.post(f"/api/sfx-library/{BUILTIN_KEY}/restore")
    assert BUILTIN_KEY in get_effective_sfx_keys(assets)

    client.delete(f"/api/sfx-library/{BUILTIN_KEY}?mode=disable")
    config = load_custom_sfx_config(assets)
    assert BUILTIN_KEY not in config["unhidden"]
    assert BUILTIN_KEY in config["hidden"]
    assert BUILTIN_KEY not in get_effective_sfx_keys(assets)


# ---------------------------------------------------------------------------
# 7. 生成脚本：--dest pack 与 CC0 溯源摘除
# ---------------------------------------------------------------------------
def _spec(key: str) -> Any:
    return gen.SfxSpec(
        key=key,
        label="扩展音效",
        category="天气",
        group="环境",
        envelope_profile="loop_cue",
        prompt="A rolling thunder cue",
        duration_seconds=2.0,
        prompt_influence=0.45,
        loop=False,
        source="custom",
    )


def test_parser_accepts_pack_dest() -> None:
    parser = gen.build_parser()
    args = parser.parse_args(["--preset", "extra", "--dest", "pack"])
    assert args.dest == "pack"


def _fake_normalize(raw: Path, staged: Path, **_kwargs: Any) -> bool:
    """假洗音：只落一个占位文件（install_audio 需要 staged 真实存在）。"""
    _touch(Path(staged))
    return True


def test_install_audio_dest_pack_writes_manifest(
    assets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gen, "normalize_sfx_audio", _fake_normalize)
    monkeypatch.setattr(
        gen,
        "probe_sfx_health",
        lambda *a, **k: {"duration_ms": 2000, "lufs": -16.0, "mean_volume_db": -18.0, "warnings": []},
    )

    result = gen.install_audio(
        _spec(PACK_KEY_A), b"fake", dest="pack", assets_root=assets
    )
    assert result["status"] == "ok"
    assert Path(result["path"]) == assets / "sfx" / SFX_PACK_DIRNAME / f"{PACK_KEY_A}.wav"
    assert Path(result["path"]).is_file()

    manifest = load_elevenlabs_pack_manifest(assets)
    assert [item["key"] for item in manifest["items"]] == [PACK_KEY_A]
    assert manifest["source_type"] == "elevenlabs"
    # 只落扩展包，不该顺手注册进本机 custom 注册表。
    assert load_custom_sfx_config(assets)["custom"] == []


def test_install_audio_dest_builtin_prunes_cc0_source(
    assets: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gen, "normalize_sfx_audio", _fake_normalize)
    monkeypatch.setattr(
        gen,
        "probe_sfx_health",
        lambda *a, **k: {"duration_ms": 1200, "lufs": -16.0, "mean_volume_db": -18.0, "warnings": []},
    )
    _write_sources(
        assets,
        "SOURCES_CC0.json",
        {"car_horn": {"sound_id": "1"}, "keep_me": {"sound_id": "2"}},
    )

    gen.install_audio(_spec("car_horn"), b"fake", dest="builtin", assets_root=assets)

    cc0 = json.loads((assets / "sfx" / "SOURCES_CC0.json").read_text(encoding="utf-8"))
    assert "car_horn" not in cc0
    assert "keep_me" in cc0


def test_prune_cc0_source_missing_key_is_noop(assets: Path) -> None:
    _write_sources(assets, "SOURCES_CC0.json", {"keep_me": {"sound_id": "2"}})
    assert gen.prune_cc0_source("nothing_here", assets) is False
    assert gen.prune_cc0_source("keep_me", assets) is True
    assert gen.prune_cc0_source("keep_me", assets) is False


def test_sync_manifest_reads_pack_dir(assets: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """清单同步模式也要认得扩展包目录。"""
    _touch(assets / "sfx" / SFX_PACK_DIRNAME / f"{PACK_KEY_A}.wav")
    monkeypatch.setattr(
        gen,
        "probe_sfx_health",
        lambda *a, **k: {"duration_ms": 2000, "lufs": -16.0, "mean_volume_db": -18.0, "warnings": []},
    )
    manifest_path = assets / "sfx" / "SOURCES_ELEVENLABS.json"

    rows = gen.sync_manifest(
        [_spec(PACK_KEY_A)],
        dest="pack",
        assets_root=assets,
        manifest_path=manifest_path,
    )
    assert rows[0]["status"] == "ok"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest[PACK_KEY_A]["dest"] == "pack"
