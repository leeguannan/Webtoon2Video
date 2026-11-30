"""Patch v4.45：通用流水线加固（开放世界实体 / 双通道解耦 / 话轮状态机 / S2 几何）。

四类缺陷都用「与具体作品无关」的判据修掉，因此本文件的用例全部用抽象样本：

1. **开放世界实体**：S3b 整幕复核的提示词不得再出现某部漫画的人物名或剧情
   举例（「谁打谁」「谁在火中倒下」）；外貌与档案不吻合的新出场实体必须允许
   匿名占位（未登记男性 / 未登记女性 / 神秘角色），原话归属「未知角色」。
2. **视觉池与语义通道解耦**：有绘制载体的喊话格保留进视觉池；章节标题条
   继续被剔除（v4.20 契约不变）；被剔除纯字卡的文字以「画外参考」进入相邻
   分镜的解说上下文，而不是把 ``panel_id`` 塞回 ``target_panel_ids``。
3. **话轮状态机**：心理 / 回忆引导后的纯引号句锁定为旁白内心独白，单句混写
   与两句拆分写法结果一致，且不污染后续连续对白的说话人继承。
4. **S2 几何加固**：同一条分隔带的多路切点聚成一刀；带闭合漫画外框的矮格
   不被拟声碎片吸收；``merge_sfx_fragment_blocks`` 不传 ``image`` 时行为不变。

全部离线：不触网、不拉起 ffmpeg。
"""

from __future__ import annotations

from typing import Any

import cv2
import numpy as np

from core.normalize import (
    TURN_STATE_NARRATION,
    TURN_STATE_SPEECH,
    TURN_STATE_THOUGHT,
    apply_dialogue_turn_state_machine,
    resolve_dialogue_speaker_inheritance,
)
from core.schemas import CharacterProfile, PanelVisionInfo
from stages import s2_segmenter, s3_vision, s3b_scenes
from stages.s4_scriptwriter import (
    OFF_CAMERA_NOTE_HEADER,
    _off_camera_notes_block,
    collect_off_camera_text_notes,
    route_anonymous_speaker_beats,
    split_mixed_quote_beats,
)

#: 旧版 S3b 提示词里的具体作品剧情举例，v4.45 起一个字都不能留。
_DOMAIN_SPECIFIC_WORDS = (
    "恩彗",
    "道振",
    "谁打谁",
    "谁抓住谁",
    "谁在火中倒下",
    "最后露脸的是谁",
)

#: wt_5081 第 4 话实测的粉色章节标题条（v4.20 契约：必须继续被剔除）。
_PINK_TITLE_STRIP = (
    "浅粉色背景上显示一行黑体中文文字，内容为'在醫院裡看到的道振…'，"
    "无角色、无动作、无气泡。"
)

#: 没有人物的喊话格：白底 + 爆炸状喊叫框 + 台词。绘制载体在，属于「正式漫画
#: 对白 / 喊话绘制格」，必须留在视觉池里（v4.45 新契约）。
_SHOUT_CARRIER = "纯白背景上一个爆炸状喊叫框，框内写着“滚出去！”，没有人物。"


def _panel(
    panel_id: str,
    summary: str,
    *,
    dialogue: str | None = None,
    speaker: str = "画面文字",
    pure_text_card: bool = False,
    non_story_type: str = "none",
) -> PanelVisionInfo:
    return PanelVisionInfo.model_validate(
        {
            "panel_id": panel_id,
            "scene_summary": summary,
            "dialogues": (
                [{"speaker_guess": speaker, "text": dialogue, "emotion": "calm"}]
                if dialogue
                else []
            ),
            "sfx_list": [],
            "is_transition_blank": False,
            "is_pure_text_card": pure_text_card,
            "non_story_type": non_story_type,
        }
    )


def _character(name: str, *, aliases: list[str] | None = None) -> CharacterProfile:
    return CharacterProfile(
        name=name,
        aliases=list(aliases or []),
        visual_traits="",
        current_status="",
        first_seen_ep=1,
        last_seen_ep=1,
    )


def _beat(beat_id: str, text: str, speaker_role: str | None = None) -> dict[str, Any]:
    beat: dict[str, Any] = {
        "beat_id": beat_id,
        "narration_text": text,
        "tts_text": "",
        "target_panel_ids": ["p_001"],
        "audio_duration_ms": 0,
    }
    if speaker_role is not None:
        beat["speaker_role"] = speaker_role
    return beat


# ---------------------------------------------------------------------------
# 一、开放世界实体识别
# ---------------------------------------------------------------------------


def test_recap_prompt_has_no_domain_specific_examples() -> None:
    """整幕复核提示词只问结构化因果，不再带某部作品的剧情举例。"""
    prompt = s3b_scenes._recap_prompt()
    for word in _DOMAIN_SPECIFIC_WORDS:
        assert word not in prompt, f"提示词仍含域内举例：{word}"
    # 通用因果提问必须保留，否则模型不知道要回答什么。
    assert "动作发起方、动作对象、状态或空间变化" in prompt
    # 开放世界规则：没有档案时也不许臆测人名。
    assert "不要臆测、也不要虚构人物姓名" in prompt


def test_recap_character_block_allows_anonymous_placeholders() -> None:
    """有角色档案时也允许匿名占位（外貌不符 / 身份未揭晓的新出场实体）。"""
    prompt = s3b_scenes._recap_prompt([_character("沈恩彗")])
    for placeholder in ("未登记男性", "未登记女性", "神秘角色", "未知角色"):
        assert placeholder in prompt
    # v4.19 契约：档案吻合时仍用角色本名（这句话被既有单测断言）。
    assert "角色本名" in prompt
    # 不得再出现「一律使用角色本名」的封闭世界措辞。
    assert "一律使用" not in prompt


def test_anonymous_speaker_never_falls_back_to_protagonist_voice() -> None:
    """匿名说话人按性别路由到通用声线，绝不退回主角音色。"""
    beats = [
        _beat("b1", "“滚出去。”", "未登记男性"),
        _beat("b2", "“别过来。”", "未登记女性"),
        _beat("b3", "“……”", "未知角色"),
        _beat("b4", "旁白一句。", "narrator"),
    ]
    routed = route_anonymous_speaker_beats(beats)
    assert routed[0]["speaker_role"] == "male_supporting"
    assert routed[0]["speaker_gender"] == "male"
    assert routed[1]["speaker_role"] == "female_supporting"
    assert routed[1]["speaker_gender"] == "female"
    # 性别不明的匿名角色退回旁白声线，而不是某个主角。
    assert routed[2]["speaker_role"] == "narrator"
    assert routed[2]["speaker_gender"] == "unknown"
    # 正常旁白不受影响。
    assert routed[3]["speaker_role"] == "narrator"


# ---------------------------------------------------------------------------
# 二、视觉池与语义通道解耦
# ---------------------------------------------------------------------------


def test_shout_carrier_panel_stays_in_visual_pool() -> None:
    """有绘制载体的喊话格不是标题条：不能因为「没有人物」被剔除。"""
    assert s3_vision.is_text_only_card(_panel("p_001", _SHOUT_CARRIER, dialogue="滚出去！")) is False
    # 进了视觉池自然也就进得了镜头组。
    assert s3b_scenes._is_usable_panel(_panel("p_001", _SHOUT_CARRIER)) is True


def test_pink_chapter_title_strip_is_still_stripped() -> None:
    """v4.20 契约不变：粉色章节标题条既不进镜头组，也不进有效分镜。"""
    strip = _panel("p_002", _PINK_TITLE_STRIP, dialogue="在醫院裡看到的道振…")
    assert s3_vision.is_text_only_card(strip) is True
    assert s3b_scenes._is_usable_panel(strip) is False
    assert s3b_scenes._is_usable_panel(strip, include_text_cards=True) is True


def test_off_camera_notes_carry_text_but_not_panel_id() -> None:
    """被剔除的纯字卡：文字进相邻分镜的画外参考，panel_id 不进分镜池。"""
    anchor = _panel("p_010", "恩彗站在病房窗前，手里攥着信纸。", dialogue="你来了。", speaker="恩彗")
    card = _panel(
        "p_011",
        "白底黑字旁白卡，写着“三年后”。",
        dialogue="三年后",
        pure_text_card=True,
    )
    noise = _panel("p_012", "版权声明页。", non_story_type="copyright_notice")

    notes = collect_off_camera_text_notes([anchor, card, noise], ["p_010"])
    # 平台噪声既不进画面也不进语义。
    assert notes == {"p_010": ["三年后"]}

    block = _off_camera_notes_block(notes, ["p_010"])
    assert block.startswith(OFF_CAMERA_NOTE_HEADER)
    assert "三年后" in block
    # 提示词层面明确禁止把 panel_id 写回 target_panel_ids。
    assert "严禁把其 panel_id 写入 target_panel_ids" in block
    # 画外参考只挂在相邻分镜上：没有分镜窗口时渲染为空串。
    assert _off_camera_notes_block(notes, ["p_099"]) == ""


def test_off_camera_notes_skip_text_cards_far_from_any_panel() -> None:
    """没有有效分镜可挂时，画外参考为空串——绝不凭空造一条上下文。"""
    card = _panel("p_011", "白底黑字旁白卡，写着“三年后”。", pure_text_card=True)
    notes = collect_off_camera_text_notes([card], [])
    assert notes == {}
    assert _off_camera_notes_block(notes, []) == ""


# ---------------------------------------------------------------------------
# 三、话轮状态机
# ---------------------------------------------------------------------------


def test_psychological_lead_locks_thought_for_single_and_split_forms() -> None:
    """「他心想：“……”」单句写法与两句拆分写法最终都是旁白内心独白。"""
    single = apply_dialogue_turn_state_machine(
        split_mixed_quote_beats([_beat("b1", "他心想：“我不该来。”")])
    )
    split = apply_dialogue_turn_state_machine(
        [_beat("b1", "他心想：", "narrator"), _beat("b2", "“我不该来。”")]
    )

    def _shape(beats: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
        # 引导句的 speaker_gender 在两种写法里一个被显式补成 unknown、一个留空，
        # 都等价于「未知」；这里只比较说话人归属与话轮状态。
        return [
            (str(beat.get("speaker_role") or ""), beat.get("turn_state"))
            for beat in beats
        ]

    assert _shape(single) == _shape(split)
    assert single[0]["turn_state"] == TURN_STATE_NARRATION
    assert single[-1]["turn_state"] == TURN_STATE_THOUGHT
    # 内心活动固定用旁白声线，性别未知。
    assert single[-1]["speaker_role"] == "narrator"
    assert single[-1]["speaker_gender"] == "unknown"


def test_thought_turn_does_not_pollute_speaker_inheritance() -> None:
    """心理独白既不被连续对白覆盖，也不污染它之后的说话人继承。"""
    beats = [
        _beat("b1", "“滚出去。”", "道振"),
        _beat("b2", "他心想：", "narrator"),
        _beat("b3", "“我不该来。”"),
        _beat("b4", "“别走。”"),
    ]
    stated = apply_dialogue_turn_state_machine(beats)
    assert stated[2]["turn_state"] == TURN_STATE_THOUGHT
    inheritance = resolve_dialogue_speaker_inheritance(stated)
    # 内心独白不会被上一句的道振覆盖。
    assert "b3" not in inheritance
    # 它也不会把「道振」当成后续对白的来源。
    assert inheritance.get("b4", ("", ""))[0] != "道振"


def test_explicit_speech_lead_binds_next_untagged_quote() -> None:
    """显式说话引导 + 下一条未标角色的纯引号句 → 直接绑到该角色。"""
    beats = [_beat("b1", "道振说：", "narrator"), _beat("b2", "“滚出去。”")]
    stated = apply_dialogue_turn_state_machine(beats, characters=[_character("道振")])
    assert stated[1]["turn_state"] == TURN_STATE_SPEECH
    assert stated[1]["speaker_role"] == "道振"


def test_plain_narration_stays_narration() -> None:
    """没有引导语时不做任何猜测：纯旁白仍是旁白。"""
    stated = apply_dialogue_turn_state_machine([_beat("b1", "雨下了一整夜。", "narrator")])
    assert stated[0]["turn_state"] == TURN_STATE_NARRATION
    assert stated[0]["speaker_role"] == "narrator"


# ---------------------------------------------------------------------------
# 四、S2 通用几何 / 形态学加固
# ---------------------------------------------------------------------------


def test_nearby_cuts_merge_into_single_cut() -> None:
    """同一条分隔带被多路信号各报一次时只切一刀。"""
    cuts = s2_segmenter._cluster_cut_points([100, 110, 300, 305, 309, 700], min_distance=20)
    assert cuts == [105, 305, 700]


def test_cluster_cut_points_keeps_far_cuts() -> None:
    """间距不小于阈值的切点各自保留（不误合并真正相邻的两格）。"""
    cuts = s2_segmenter._cluster_cut_points([50, 90, 130], min_distance=20)
    assert cuts == [50, 90, 130]


def _framed_canvas(top: int, bottom: int, *, height: int = 500, width: int = 300) -> np.ndarray:
    """白底画布上画一条带闭合黑色外框的矮横格。"""
    canvas = np.full((height, width, 3), 252, np.uint8)
    cv2.rectangle(canvas, (1, top + 1), (width - 2, bottom - 2), (20, 20, 20), 3)
    return canvas


def test_closed_border_short_block_survives_fragment_merge() -> None:
    """有闭合漫画外框的矮格无论多矮都不被拟声碎片吞并。"""
    canvas = _framed_canvas(150, 250)
    gray = s2_segmenter.to_gray(canvas)
    assert s2_segmenter.has_closed_border_frame(gray[150:250]) is True

    blocks = [(0, 150), (150, 250)]
    protected = s2_segmenter.merge_sfx_fragment_blocks(
        blocks, img_width=300, fragment_height_ratio=0.4, image=canvas
    )
    assert len(protected) == 2
    # 受保护块的上下边界原样保留，只允许被重裁纯色边距。
    assert protected[1] == (150, 250)

    # 不传 image 时保持 v4.44 行为：矮横条仍然会被并入上方画面。
    legacy = s2_segmenter.merge_sfx_fragment_blocks(
        blocks, img_width=300, fragment_height_ratio=0.4
    )
    assert legacy == [(0, 250)]


def test_frameless_fragment_still_merges_with_image() -> None:
    """没有绘制外框的孤立碎片照旧被吸收（形态保护不能误伤正常合并）。"""
    canvas = np.full((500, 300, 3), 252, np.uint8)
    canvas[150:250, 20:280] = 90
    blocks = [(0, 150), (150, 250)]
    merged = s2_segmenter.merge_sfx_fragment_blocks(
        blocks, img_width=300, fragment_height_ratio=0.4, image=canvas
    )
    assert len(merged) == 1
    assert merged[0][1] == 250


def test_merge_signature_stays_backward_compatible() -> None:
    """旧调用（不传 image）仍按 v4.44 的三条判据合并。"""
    merged = s2_segmenter.merge_sfx_fragment_blocks([(0, 600), (600, 610)], img_width=1000)
    assert merged == [(0, 610)]
