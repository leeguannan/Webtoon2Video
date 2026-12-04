"""ElevenLabs 音效 Prompt 词典（漫剧/条漫解说流水线）。

每条 prompt 遵循官方四要素：声源 + 材质/重量 + 动作动词 + 空间质感 + 官方声学术语。

本模块是**纯数据**：只声明 prompt 文本与生成参数，不做任何网络调用，
也不读取环境变量；API key 一律由调用方在运行时自行注入。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SfxSpec:
    key: str
    label: str          # 中文标签
    category: str       # 细分类（中文）
    group: str          # 一级大类，必须是 动作 / 环境 / 转场 / 道具 之一
    envelope_profile: str   # transient / transition / loop_cue
    prompt: str         # 英文 prompt
    duration_seconds: float
    prompt_influence: float
    loop: bool = False
    source: str = "builtin"   # builtin / custom


# ---------------------------------------------------------------------------
# 内置 40 条：key / label / category / group / envelope_profile 直接照抄
# ``core.normalize.SFX_CUE_CATALOG``（24 条旧 + 16 条 v4.46 新增）。
# ---------------------------------------------------------------------------

BUILTIN40_KEYS: tuple[str, ...] = (
    "heart_thump",
    "gasp",
    "door_slam",
    "door_open",
    "footstep",
    "slap",
    "punch",
    "sword_clash",
    "boom_hit",
    "crash",
    "glass_shatter",
    "thunder",
    "cloth_rustle",
    "whoosh",
    "applause",
    "clock_tick",
    "page_turn",
    "camera_shutter",
    "car_horn",
    "phone_msg",
    "phone_ringing",
    "phone_vibrating",
    "phone_call",
    "phone_unavailable",
    "flashback_chime",
    "tension_riser",
    "deep_impact",
    "record_scratch",
    "sparkle_ding",
    "heartbeat_fast",
    "heel_footstep",
    "typing_msg",
    "cup_clink",
    "door_lock",
    "paper_rustle",
    "rain_window",
    "sword_draw",
    "heavy_thud",
    "crowd_gasp",
    "wind_howl",
)

# ---------------------------------------------------------------------------
# gap26：内置 40 条的**子集**，优先补齐的槽位。
# 原 26 个槽位中 ``record_scratch`` / ``sword_draw`` / ``gasp`` 已由用户侧
# 停用（写进 custom_sfx.json 的 hidden 数组），不再纳入本预置，
# 因此当前为 23 条。内置 40 条的目录定义保持不变（见 BUILTIN40_KEYS）。
# ---------------------------------------------------------------------------

GAP26_KEYS: tuple[str, ...] = (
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
    "crash",
    "door_slam",
    "heart_thump",
    "phone_call",
    "phone_msg",
    "phone_ringing",
    "phone_unavailable",
    "phone_vibrating",
    "whoosh",
)

# ---------------------------------------------------------------------------
# extra：44 条自定义新音效（source="custom"），与内置 key 无重叠。
#
# 历史：原 18 条 → 移除 sigh_breath / chuckle_soft（用户要求彻底删除）→ 16 条；
# Patch v4.62：移除撞车的 camera_flash（与内置 camera_shutter 重复）、
# glass_clink（与内置 cup_clink 重复）→ 14 条，再扩充 30 条漫剧高频音效 → 44 条。
# ---------------------------------------------------------------------------

EXTRA_KEYS: tuple[str, ...] = (
    "knock_door",
    "car_brake",
    "gunshot",
    "knife_slash",
    "water_splash",
    "fire_ignite",
    "elevator_ding",
    "chair_scrape",
    "school_bell",
    "hospital_beep",
    "metal_chain",
    "crowd_murmur",
    "paper_crumple",
    "door_creak",
    # ---- Patch v4.62 扩充：30 条漫剧高频音效 ----
    "rain_heavy",
    "dog_bark",
    "cat_meow",
    "crow_caw",
    "cicada_summer",
    "bird_chirp",
    "police_siren",
    "fire_alarm",
    "ambulance_siren",
    "explosion",
    "electric_spark",
    "body_fall",
    "bone_crack",
    "running_steps",
    "bow_release",
    "magic_cast",
    "shield_block",
    "car_engine",
    "subway_pass",
    "plate_break",
    "pour_liquid",
    "lighter_click",
    "coins_drop",
    "knife_drop",
    "camera_record",
    "zipper_pull",
    "wood_gavel",
    "wrong_buzzer",
    "bell_temple",
    "whistle_sharp",
)


SPECS: dict[str, SfxSpec] = {
    # ---------------- 内置 40 条（顺序 = SFX_CUE_CATALOG）----------------
    "heart_thump": SfxSpec(
        key="heart_thump", label="心跳", category="生理", group="动作",
        envelope_profile="loop_cue",
        prompt=(
            "A single deep heartbeat thump from a human chest, soft internal body resonance, "
            "strikes once then settles into a short low decay, tight indoor room tone, one-shot"
        ),
        duration_seconds=2.3, prompt_influence=0.45,
    ),
    "gasp": SfxSpec(
        key="gasp", label="倒吸一口气", category="生理", group="转场",
        envelope_profile="transient",
        prompt=(
            "A sharp intake of breath through parted lips, light airy human voice timbre, "
            "sucking in then catching at the top of the inhale, dry close-mic studio foley, "
            "single clean one-shot"
        ),
        duration_seconds=1.1, prompt_influence=0.45,
    ),
    "door_slam": SfxSpec(
        key="door_slam", label="摔门", category="门", group="动作",
        envelope_profile="transient",
        prompt=(
            "A heavy steel door slamming shut in a tight indoor room, dense metal panel thud "
            "then a short rattle of the wooden frame, dry close-mic studio foley, "
            "single clean one-shot"
        ),
        duration_seconds=1.2, prompt_influence=0.50,
    ),
    "door_open": SfxSpec(
        key="door_open", label="开门", category="门", group="动作",
        envelope_profile="transition",
        prompt=(
            "A modern wooden bedroom door handle clicking down and swinging smoothly open, "
            "clean indoor latch release with gentle air sweep, close-mic studio foley"
        ),
        duration_seconds=1.3, prompt_influence=0.50,
    ),
    "footstep": SfxSpec(
        key="footstep", label="脚步", category="脚步", group="动作",
        envelope_profile="transition",
        prompt=(
            "Two crisp leather dress shoe footsteps walking steadily across a dry wooden hallway "
            "floor, clear heel-toe tap with subtle wood board resonance, close-mic studio foley, "
            "dry indoor room"
        ),
        duration_seconds=1.4, prompt_influence=0.50,
    ),
    "slap": SfxSpec(
        key="slap", label="耳光", category="击打", group="动作",
        envelope_profile="transient",
        prompt=(
            "One sharp dramatic open-palm face slap, crisp snapping skin impact with tight punchy "
            "mid-range crack and fast dry decay, close-mic anime drama foley, dry indoor room"
        ),
        duration_seconds=0.9, prompt_influence=0.60,
    ),
    "punch": SfxSpec(
        key="punch", label="拳击", category="击打", group="动作",
        envelope_profile="transient",
        prompt=(
            "One heavy bare-knuckle punch landing squarely, tight sub-bass body thud layered with "
            "a crisp flesh impact snap, dry close-mic studio foley, fast clean decay"
        ),
        duration_seconds=1.0, prompt_influence=0.60,
    ),
    "sword_clash": SfxSpec(
        key="sword_clash", label="刀剑交击", category="击打", group="动作",
        envelope_profile="transient",
        prompt=(
            "Two sharp steel swords clashing heavily together in combat, bright ringing metallic "
            "impact followed by brief blade slide, close-mic cinematic foley"
        ),
        duration_seconds=1.1, prompt_influence=0.60,
    ),
    "boom_hit": SfxSpec(
        key="boom_hit", label="轰击", category="爆炸", group="转场",
        envelope_profile="transient",
        prompt=(
            "Cinematic braam: a heavy sub-bass impact swelling then collapsing into a wide "
            "reverberant hall, slow decaying tail, single clean one-shot, low end dominant"
        ),
        duration_seconds=1.3, prompt_influence=0.60,
    ),
    "crash": SfxSpec(
        key="crash", label="撞击", category="爆炸", group="环境",
        envelope_profile="transient",
        prompt=(
            "A sudden heavy collision impact, solid wooden furniture and metallic clutter smashing "
            "together in one explosive burst followed by brief settling clatter, tight indoor room"
        ),
        duration_seconds=1.3, prompt_influence=0.60,
    ),
    "glass_shatter": SfxSpec(
        key="glass_shatter", label="玻璃碎裂", category="碎裂", group="环境",
        envelope_profile="transient",
        prompt=(
            "A large window pane shattering violently into sparkling shards falling onto a hard "
            "floor, sharp crisp breaking burst with bright glass debris scatter"
        ),
        duration_seconds=1.2, prompt_influence=0.60,
    ),
    "thunder": SfxSpec(
        key="thunder", label="雷声", category="爆炸", group="环境",
        envelope_profile="loop_cue",
        prompt=(
            "A dramatic close lightning crack followed immediately by a deep rolling thunder "
            "rumble echoing across storm clouds, clear high transient snap into heavy bass tail"
        ),
        duration_seconds=2.5, prompt_influence=0.50,
    ),
    "cloth_rustle": SfxSpec(
        key="cloth_rustle", label="衣料摩擦", category="摩擦", group="动作",
        envelope_profile="transition",
        prompt=(
            "Quick crisp movement of a cotton jacket sleeve and shirt fabric brushing sharply as "
            "someone turns suddenly, clean dry textile rustle, close-mic studio foley"
        ),
        duration_seconds=1.2, prompt_influence=0.55,
    ),
    "whoosh": SfxSpec(
        key="whoosh", label="破空", category="摩擦", group="转场",
        envelope_profile="transition",
        prompt=(
            "A fast object cutting through air, broad low whoosh building from a thin hiss to "
            "a heavy air swell, wide cinematic space, whoosh transition"
        ),
        duration_seconds=1.5, prompt_influence=0.45,
    ),
    "applause": SfxSpec(
        key="applause", label="掌声", category="人群", group="转场",
        envelope_profile="loop_cue",
        prompt=(
            "A polite small indoor audience clapping hands steadily, clear individual hand claps "
            "audible inside warm room acoustics, even medium tempo applause"
        ),
        duration_seconds=2.4, prompt_influence=0.50,
    ),
    "clock_tick": SfxSpec(
        key="clock_tick", label="钟表滴答", category="钟表", group="环境",
        envelope_profile="loop_cue",
        prompt=(
            "A clear vintage mechanical clock ticking steadily in a quiet room, crisp alternating "
            "tick and tock metallic escapement clicks at one second intervals, dry close-mic"
        ),
        duration_seconds=2.0, prompt_influence=0.55,
    ),
    "page_turn": SfxSpec(
        key="page_turn", label="翻页", category="纸页", group="环境",
        envelope_profile="transient",
        prompt=(
            "A single sheet of paper lifted and turned, crisp dry paper edge sliding across the "
            "sheet then snapping flat, dry close-mic studio foley, one-shot"
        ),
        duration_seconds=1.0, prompt_influence=0.45,
    ),
    "camera_shutter": SfxSpec(
        key="camera_shutter", label="快门", category="相机", group="道具",
        envelope_profile="transient",
        prompt=(
            "A classic DSLR mechanical camera shutter click, crisp two-stage metallic mirror slap "
            "and shutter release snap, dry close-mic studio foley, single clean shot"
        ),
        duration_seconds=0.8, prompt_influence=0.60,
    ),
    "car_horn": SfxSpec(
        key="car_horn", label="鸣笛", category="交通", group="道具",
        envelope_profile="loop_cue",
        prompt=(
            "Two short crisp modern sedan car horn honks from a city street, clean dual-tone "
            "horn blast in open urban air"
        ),
        duration_seconds=2.0, prompt_influence=0.50,
    ),
    "phone_msg": SfxSpec(
        key="phone_msg", label="短信提示", category="通讯", group="道具",
        envelope_profile="transient",
        prompt=(
            "A smartphone message alert chiming in a pocket, bright two-tone message ping "
            "with a soft plastic body tap, close-mic studio foley, single clean one-shot"
        ),
        duration_seconds=1.0, prompt_influence=0.45,
    ),
    "phone_ringing": SfxSpec(
        key="phone_ringing", label="电话铃响", category="通讯", group="道具",
        envelope_profile="loop_cue",
        prompt=(
            "A clear classic digital telephone ringtone ringing twice, bright dual-tone electronic "
            "bell trill repeating cleanly in a quiet indoor office"
        ),
        duration_seconds=2.4, prompt_influence=0.55,
    ),
    "phone_vibrating": SfxSpec(
        key="phone_vibrating", label="手机震动", category="通讯", group="道具",
        envelope_profile="loop_cue",
        prompt=(
            "A smartphone vibrating twice on a wooden desk, distinct rhythmic low-frequency haptic "
            "buzz bursts resonating briefly against solid wood, close-mic indoor"
        ),
        duration_seconds=2.0, prompt_influence=0.55,
    ),
    "phone_call": SfxSpec(
        key="phone_call", label="通话接通", category="通讯", group="道具",
        envelope_profile="loop_cue",
        prompt=(
            "Picking up a phone call on a smartphone, a soft short button tap followed by a crisp "
            "electronic connect chime beep and clean receiver click"
        ),
        duration_seconds=1.4, prompt_influence=0.55,
    ),
    "phone_unavailable": SfxSpec(
        key="phone_unavailable", label="忙音", category="通讯", group="道具",
        envelope_profile="loop_cue",
        prompt=(
            "A telephone busy signal in a small office, flat repeated electronic beep and buzz "
            "cutting through a narrow line hiss, close indoor room, loopable ambience"
        ),
        duration_seconds=2.3, prompt_influence=0.40,
    ),
    "flashback_chime": SfxSpec(
        key="flashback_chime", label="回忆闪回", category="闪回", group="转场",
        envelope_profile="transition",
        prompt=(
            "A memory flashback chime, shimmering glass bell tone blooming then fading with a "
            "soft reverse shimmer tail, wide cinematic space, transition cue"
        ),
        duration_seconds=1.6, prompt_influence=0.45,
    ),
    "tension_riser": SfxSpec(
        key="tension_riser", label="悬疑升调", category="张力", group="转场",
        envelope_profile="loop_cue",
        prompt=(
            "A rising tension cue, low bowed string drone ascending in slow steps with a thin "
            "metallic overtone creeping in, wide cinematic space, loopable ambience"
        ),
        duration_seconds=2.4, prompt_influence=0.40, loop=True,
    ),
    "deep_impact": SfxSpec(
        key="deep_impact", label="真相重击", category="爆炸", group="转场",
        envelope_profile="transition",
        prompt=(
            "A deep cinematic impact revealing a truth, huge sub-bass drop with a short air "
            "compression snap then a reverberant hall tail, wide cinematic space, one-shot"
        ),
        duration_seconds=1.6, prompt_influence=0.50,
    ),
    "record_scratch": SfxSpec(
        key="record_scratch", label="吐槽急停", category="摩擦", group="转场",
        envelope_profile="transition",
        prompt=(
            "A record scratch stop, spinning vinyl dragging into a hard stop then wobbling with "
            "a rough surface crackle, close-mic studio foley, transition cue"
        ),
        duration_seconds=1.4, prompt_influence=0.45,
    ),
    "sparkle_ding": SfxSpec(
        key="sparkle_ding", label="灵光一现", category="提示", group="转场",
        envelope_profile="transient",
        prompt=(
            "A bright idea chime, tiny crystalline bell ping with a clean glassy tail and a "
            "light sparkle shimmer, close-mic studio foley, single clean one-shot"
        ),
        duration_seconds=1.0, prompt_influence=0.45,
    ),
    "heartbeat_fast": SfxSpec(
        key="heartbeat_fast", label="急促心跳", category="生理", group="动作",
        envelope_profile="loop_cue",
        prompt=(
            "A fast heartbeat, urgent pulsing double thump repeating in quick rhythm with a "
            "tight low body thud, close indoor room, loopable ambience"
        ),
        duration_seconds=2.3, prompt_influence=0.45, loop=True,
    ),
    "heel_footstep": SfxSpec(
        key="heel_footstep", label="高跟鞋步", category="脚步", group="动作",
        envelope_profile="transition",
        prompt=(
            "High heel steps on a polished floor, sharp stiletto heel clicking with a crisp "
            "staccato echo in a narrow hall, close-mic studio foley, one-shot"
        ),
        duration_seconds=1.6, prompt_influence=0.45,
    ),
    "typing_msg": SfxSpec(
        key="typing_msg", label="打字连音", category="通讯", group="道具",
        envelope_profile="loop_cue",
        prompt=(
            "Rapid typing on a flat membrane keyboard, small plastic key clicks repeating in "
            "quick bursts with a light case rattle, close-mic studio foley, loopable ambience"
        ),
        duration_seconds=2.2, prompt_influence=0.40, loop=True,
    ),
    "cup_clink": SfxSpec(
        key="cup_clink", label="碰杯轻响", category="器具", group="道具",
        envelope_profile="transient",
        prompt=(
            "Two ceramic cups meeting in a toast, delicate porcelain clink with a brief high "
            "ring and a soft liquid tilt, tight indoor room, one-shot"
        ),
        duration_seconds=1.0, prompt_influence=0.45,
    ),
    "door_lock": SfxSpec(
        key="door_lock", label="门锁咔哒", category="门", group="动作",
        envelope_profile="transient",
        prompt=(
            "A deadbolt turning in a steel lock, heavy metal bolt sliding into the strike plate "
            "then clicking over, dry close-mic studio foley, single clean one-shot"
        ),
        duration_seconds=0.9, prompt_influence=0.45,
    ),
    "paper_rustle": SfxSpec(
        key="paper_rustle", label="翻动纸张", category="纸页", group="环境",
        envelope_profile="transition",
        prompt=(
            "Several sheets of paper being turned over, dry crisp edges sliding and fanning "
            "against each other with a light static brush, tight indoor room, one-shot"
        ),
        duration_seconds=1.6, prompt_influence=0.45,
    ),
    "rain_window": SfxSpec(
        key="rain_window", label="雨打窗户", category="天气", group="环境",
        envelope_profile="loop_cue",
        prompt=(
            "Steady gentle rain tapping lightly against a glass windowpane from inside a cozy "
            "quiet room, crisp clear individual raindrop ticks on glass with soft muffled rain "
            "outside"
        ),
        duration_seconds=2.6, prompt_influence=0.50,
    ),
    "sword_draw": SfxSpec(
        key="sword_draw", label="利刃出鞘", category="击打", group="动作",
        envelope_profile="transition",
        prompt=(
            "A steel blade drawn from a scabbard, long metallic slide along the sheath then a "
            "bright ring of steel leaving the throat, close-mic studio foley, one-shot"
        ),
        duration_seconds=1.5, prompt_influence=0.45,
    ),
    "heavy_thud": SfxSpec(
        key="heavy_thud", label="重物砸地", category="击打", group="动作",
        envelope_profile="transient",
        prompt=(
            "A heavy weight dropping onto concrete, dense low thud with a short wooden knock "
            "and a gritty dust settle, wide interior hall, single clean one-shot"
        ),
        duration_seconds=1.3, prompt_influence=0.55,
    ),
    "crowd_gasp": SfxSpec(
        key="crowd_gasp", label="众人惊愕", category="人群", group="转场",
        envelope_profile="transient",
        prompt=(
            "A crowd gasping together, many breath intakes overlapping in staggered timing then "
            "a collective inhale holding, wide hall ambience, single clean one-shot"
        ),
        duration_seconds=1.3, prompt_influence=0.45,
    ),
    "wind_howl": SfxSpec(
        key="wind_howl", label="冷风呼啸", category="天气", group="环境",
        envelope_profile="loop_cue",
        prompt=(
            "Cold wind howling through a narrow gap, airy tonal whistle swelling and dipping "
            "with a low hollow moan, wide exterior ambience, loopable ambience"
        ),
        duration_seconds=2.6, prompt_influence=0.35, loop=True,
    ),
    # ---------------- 自定义新增 16 条（source="custom"）----------------
    "knock_door": SfxSpec(
        key="knock_door", label="敲门", category="门", group="动作",
        envelope_profile="transient",
        prompt=(
            "Knuckles rapping on a wooden door, three firm hollow knocks with a slight board "
            "flex between each hit, tight indoor hallway, close-mic studio foley, one-shot"
        ),
        duration_seconds=1.1, prompt_influence=0.45, source="custom",
    ),
    "car_brake": SfxSpec(
        key="car_brake", label="汽车刹车", category="交通", group="道具",
        envelope_profile="transition",
        prompt=(
            "Car brakes squealing under pressure, high pitched rubber screech rising then "
            "releasing into a low mechanical engine hum, wide street ambience, one-shot"
        ),
        duration_seconds=1.6, prompt_influence=0.45, source="custom",
    ),
    "gunshot": SfxSpec(
        key="gunshot", label="枪声", category="爆炸", group="动作",
        envelope_profile="transient",
        prompt=(
            "A rifle shot firing, sharp muzzle blast cracking then a low body thump with a fast "
            "decaying tail, wide exterior space, single clean one-shot"
        ),
        duration_seconds=1.1, prompt_influence=0.60, source="custom",
    ),
    "knife_slash": SfxSpec(
        key="knife_slash", label="刀刃划过", category="击打", group="动作",
        envelope_profile="transition",
        prompt=(
            "A light metallic knife blade slicing across open air, close-mic studio foley, thin "
            "swishing whoosh transition with a bright cutting edge and a faint leather graze"
        ),
        duration_seconds=1.5, prompt_influence=0.50, source="custom",
    ),
    "water_splash": SfxSpec(
        key="water_splash", label="水花飞溅", category="水", group="环境",
        envelope_profile="transition",
        prompt=(
            "Water breaking against a wet tiled surface, heavy liquid splash scattering "
            "droplets then a short gurgling settle, close indoor pool ambience, one-shot"
        ),
        duration_seconds=1.8, prompt_influence=0.45, source="custom",
    ),
    "fire_ignite": SfxSpec(
        key="fire_ignite", label="火苗燃起", category="火", group="环境",
        envelope_profile="loop_cue",
        prompt=(
            "A match striking and a small flame catching, quick scrape then a soft whoosh as the "
            "fire settles into a gentle crackle, close-mic studio foley, loopable ambience"
        ),
        duration_seconds=2.4, prompt_influence=0.40, source="custom",
    ),
    "elevator_ding": SfxSpec(
        key="elevator_ding", label="电梯到站", category="通讯", group="道具",
        envelope_profile="transient",
        prompt=(
            "An elevator arrival chime, clean bright bell ding carrying a short ringing decay "
            "inside a metal shaft, tight indoor lobby, single clean one-shot"
        ),
        duration_seconds=1.1, prompt_influence=0.45, source="custom",
    ),
    "chair_scrape": SfxSpec(
        key="chair_scrape", label="挪动椅子", category="家具", group="动作",
        envelope_profile="transition",
        prompt=(
            "A wooden chair dragged across a hard floor, long leg scrape with a gritty texture "
            "and a slow easing to a stop, wide indoor room, one-shot"
        ),
        duration_seconds=1.7, prompt_influence=0.45, source="custom",
    ),
    "school_bell": SfxSpec(
        key="school_bell", label="校园铃声", category="铃", group="转场",
        envelope_profile="loop_cue",
        prompt=(
            "A school bell ringing across a courtyard, bright clanging brass tone repeating "
            "with a shimmering metallic tail, wide exterior courtyard ambience, one-shot"
        ),
        duration_seconds=2.4, prompt_influence=0.45, source="custom",
    ),
    "hospital_beep": SfxSpec(
        key="hospital_beep", label="监护仪滴声", category="器械", group="环境",
        envelope_profile="loop_cue",
        prompt=(
            "A patient bedside monitor beep, steady electronic pulse tone marking each "
            "heartbeat in a quiet hospital ward, close indoor room, loopable ambience"
        ),
        duration_seconds=2.2, prompt_influence=0.40, loop=True, source="custom",
    ),
    "metal_chain": SfxSpec(
        key="metal_chain", label="铁链拖动", category="金属", group="动作",
        envelope_profile="transition",
        prompt=(
            "Heavy iron chain dragging over a concrete floor, linked rings scraping and clanking "
            "in a rough dragging roll, medium interior space, one-shot"
        ),
        duration_seconds=1.8, prompt_influence=0.45, source="custom",
    ),
    "crowd_murmur": SfxSpec(
        key="crowd_murmur", label="人群低语", category="人群", group="环境",
        envelope_profile="loop_cue",
        prompt=(
            "A crowd murmuring in a busy hall, layered overlapping voices blending into a "
            "continuous low speech babble, wide indoor ambience, loopable ambience"
        ),
        duration_seconds=2.6, prompt_influence=0.40, source="custom",
    ),
    "paper_crumple": SfxSpec(
        key="paper_crumple", label="揉皱纸张", category="纸页", group="动作",
        envelope_profile="transient",
        prompt=(
            "A sheet of paper being crumpled in the hand, sharp crinkling folds compressing "
            "into a dense crackling wad, dry close-mic studio foley, one-shot"
        ),
        duration_seconds=1.2, prompt_influence=0.45, source="custom",
    ),
    "door_creak": SfxSpec(
        key="door_creak", label="门轴吱呀", category="门", group="环境",
        envelope_profile="transition",
        prompt=(
            "An old door hinge creaking as the panel swings, dry wooden groan rising in pitch "
            "with a slow rubbing friction, wide empty hallway, one-shot"
        ),
        duration_seconds=1.8, prompt_influence=0.45, source="custom",
    ),
    # ------------------------------------------------------------------
    # Patch v4.62 扩充：30 条漫剧高频音效（source="custom"）
    # 全部为 one-shot 提示（不设 loop=True），可循环条目由 envelope_profile
    # 的 ``loop_cue`` 表达「适合循环铺底」的语义，交给 Stage 7 去裁。
    # ------------------------------------------------------------------
    "rain_heavy": SfxSpec(
        key="rain_heavy", label="室外暴雨", category="天气", group="环境",
        envelope_profile="loop_cue",
        prompt=(
            "Heavy outdoor rainstorm pouring steadily onto pavement and leaves, dense roaring "
            "downpour ambience in an open courtyard"
        ),
        duration_seconds=2.6, prompt_influence=0.45, source="custom",
    ),
    "dog_bark": SfxSpec(
        key="dog_bark", label="犬吠", category="动物", group="动作",
        envelope_profile="transient",
        prompt=(
            "A medium guard dog barking twice fiercely outdoors, sharp resonant vocal barks "
            "with brief pause between each bark, clear yard acoustics"
        ),
        duration_seconds=1.4, prompt_influence=0.55, source="custom",
    ),
    "cat_meow": SfxSpec(
        key="cat_meow", label="猫叫", category="动物", group="动作",
        envelope_profile="transient",
        prompt=(
            "A domestic cat letting out one clear expressive meow indoors, gentle melodic "
            "feline voice, close-mic quiet room"
        ),
        duration_seconds=1.2, prompt_influence=0.55, source="custom",
    ),
    "crow_caw": SfxSpec(
        key="crow_caw", label="乌鸦叫", category="动物", group="转场",
        envelope_profile="transition",
        prompt=(
            "Two dry cawing calls from a lone crow in still outdoor air, rough raspy bird caw "
            "echoing faintly across quiet open sky"
        ),
        duration_seconds=1.6, prompt_influence=0.55, source="custom",
    ),
    "cicada_summer": SfxSpec(
        key="cicada_summer", label="夏夜蝉鸣", category="动物", group="环境",
        envelope_profile="loop_cue",
        prompt=(
            "Warm summer evening cicadas buzzing steadily in distant trees, continuous "
            "nostalgic outdoor night insect chorus"
        ),
        duration_seconds=2.5, prompt_influence=0.40, source="custom",
    ),
    "bird_chirp": SfxSpec(
        key="bird_chirp", label="清晨鸟鸣", category="动物", group="环境",
        envelope_profile="loop_cue",
        prompt=(
            "Cheerful morning songbirds chirping lightly outside an open window, bright clean "
            "trills in peaceful dawn air"
        ),
        duration_seconds=2.2, prompt_influence=0.45, source="custom",
    ),
    "police_siren": SfxSpec(
        key="police_siren", label="警笛", category="警报", group="转场",
        envelope_profile="loop_cue",
        prompt=(
            "An emergency police car wail siren sounding loudly down a city street, clear "
            "oscillating two-tone siren echoing off urban buildings"
        ),
        duration_seconds=2.5, prompt_influence=0.55, source="custom",
    ),
    "fire_alarm": SfxSpec(
        key="fire_alarm", label="火警铃", category="警报", group="环境",
        envelope_profile="loop_cue",
        prompt=(
            "An indoor building fire alarm bell ringing rapidly in urgent metal clangs, bright "
            "pulsing emergency evacuation bell inside a hallway"
        ),
        duration_seconds=2.4, prompt_influence=0.55, source="custom",
    ),
    "ambulance_siren": SfxSpec(
        key="ambulance_siren", label="救护车笛", category="警报", group="转场",
        envelope_profile="loop_cue",
        prompt=(
            "An ambulance hi-lo emergency siren passing along an avenue, alternating two-tone "
            "horn wail with slight urban street echo"
        ),
        duration_seconds=2.5, prompt_influence=0.55, source="custom",
    ),
    "explosion": SfxSpec(
        key="explosion", label="剧烈爆炸", category="爆炸", group="动作",
        envelope_profile="transition",
        prompt=(
            "A powerful cinematic explosion detonating outdoors, massive low boom blast "
            "followed by fiery crackle and scattering rubble tail"
        ),
        duration_seconds=1.8, prompt_influence=0.60, source="custom",
    ),
    "electric_spark": SfxSpec(
        key="electric_spark", label="电流短路", category="电", group="动作",
        envelope_profile="transient",
        prompt=(
            "High voltage electrical short circuit sparking sharply, snappy electric arc zap "
            "and sizzling static crackle, tight indoor room"
        ),
        duration_seconds=1.3, prompt_influence=0.55, source="custom",
    ),
    "body_fall": SfxSpec(
        key="body_fall", label="人物倒地", category="摔倒", group="动作",
        envelope_profile="transient",
        prompt=(
            "A person collapsing heavily onto a wooden floor, dull heavy body thud followed by "
            "limp limbs settling, close-mic indoor room"
        ),
        duration_seconds=1.2, prompt_influence=0.55, source="custom",
    ),
    "bone_crack": SfxSpec(
        key="bone_crack", label="骨裂关节响", category="击打", group="动作",
        envelope_profile="transient",
        prompt=(
            "Sharp dry knuckle and joint cracking snap in a quiet room, tight crisp organic "
            "crunch with a short hollow resonance trailing off, close-mic studio foley"
        ),
        duration_seconds=1.4, prompt_influence=0.60, source="custom",
    ),
    "running_steps": SfxSpec(
        key="running_steps", label="急促奔跑", category="脚步", group="动作",
        envelope_profile="transition",
        prompt=(
            "Someone running hurriedly in sneakers across concrete pavement, rapid rhythmic "
            "footsteps accelerating down a corridor"
        ),
        duration_seconds=2.0, prompt_influence=0.50, source="custom",
    ),
    "bow_release": SfxSpec(
        key="bow_release", label="拉弓射箭", category="武器", group="动作",
        envelope_profile="transient",
        prompt=(
            "A taut bowstring snapping upon release as an arrow shoots cleanly through air, "
            "crisp string twang into fast arrow whoosh"
        ),
        duration_seconds=1.1, prompt_influence=0.55, source="custom",
    ),
    "magic_cast": SfxSpec(
        key="magic_cast", label="法术施放", category="奇幻", group="转场",
        envelope_profile="transition",
        prompt=(
            "Arcane magical energy gathering and bursting outward, bright crystalline chime "
            "swelling with airy shimmer whoosh, wide fantasy space"
        ),
        duration_seconds=1.6, prompt_influence=0.50, source="custom",
    ),
    "shield_block": SfxSpec(
        key="shield_block", label="重击格挡", category="击打", group="动作",
        envelope_profile="transient",
        prompt=(
            "A heavy impact striking a thick metal shield, dense dull metallic thud with tight "
            "resonant ring absorption, cinematic combat foley"
        ),
        duration_seconds=1.1, prompt_influence=0.55, source="custom",
    ),
    "car_engine": SfxSpec(
        key="car_engine", label="汽车发动", category="交通", group="道具",
        envelope_profile="transition",
        prompt=(
            "A sports sedan engine starting up with a crisp ignition crank and revving smoothly "
            "forward, clean exterior driveway perspective"
        ),
        duration_seconds=2.2, prompt_influence=0.50, source="custom",
    ),
    "subway_pass": SfxSpec(
        key="subway_pass", label="地铁进站", category="交通", group="环境",
        envelope_profile="loop_cue",
        prompt=(
            "A city subway train rushing past an underground station platform, rhythmic steel "
            "rail clatter and low wind whoosh"
        ),
        duration_seconds=2.5, prompt_influence=0.45, source="custom",
    ),
    "plate_break": SfxSpec(
        key="plate_break", label="碗碟摔碎", category="碎裂", group="动作",
        envelope_profile="transient",
        prompt=(
            "A ceramic dinner plate smashing onto a tiled kitchen floor, sharp porcelain crack "
            "and spinning broken shards settling"
        ),
        duration_seconds=1.2, prompt_influence=0.60, source="custom",
    ),
    "pour_liquid": SfxSpec(
        key="pour_liquid", label="倒水倒酒", category="液体", group="道具",
        envelope_profile="transition",
        prompt=(
            "Clear liquid pouring smoothly from a bottle into a glass cup, crisp rising glug and "
            "gentle splash inside a quiet room"
        ),
        duration_seconds=1.8, prompt_influence=0.50, source="custom",
    ),
    "lighter_click": SfxSpec(
        key="lighter_click", label="打火机点火", category="火", group="道具",
        envelope_profile="transient",
        prompt=(
            "A metal flip lighter snapping open, flint wheel sparking once and a soft flame "
            "puffing lit, tight close-mic studio foley"
        ),
        duration_seconds=0.9, prompt_influence=0.60, source="custom",
    ),
    "coins_drop": SfxSpec(
        key="coins_drop", label="硬币散落", category="金属", group="道具",
        envelope_profile="transient",
        prompt=(
            "Several metal coins dropping onto a hard wooden table, bright jingling metallic "
            "clinks scattering and settling quickly"
        ),
        duration_seconds=1.2, prompt_influence=0.55, source="custom",
    ),
    "knife_drop": SfxSpec(
        key="knife_drop", label="器物落地", category="金属", group="动作",
        envelope_profile="transient",
        prompt=(
            "A stainless steel kitchen knife clattering onto a tile floor, sharp metallic ring "
            "and two quick bounces before stopping"
        ),
        duration_seconds=1.1, prompt_influence=0.55, source="custom",
    ),
    "camera_record": SfxSpec(
        key="camera_record", label="录像提示", category="通讯", group="道具",
        envelope_profile="transient",
        prompt=(
            "A compact camcorder starting recording, crisp two-tone electronic beep followed by "
            "a faint mechanical button click, close-mic"
        ),
        duration_seconds=0.9, prompt_influence=0.55, source="custom",
    ),
    "zipper_pull": SfxSpec(
        key="zipper_pull", label="拉链拉开", category="服饰", group="动作",
        envelope_profile="transient",
        prompt=(
            "A metal jacket zipper sliding up quickly in one smooth zip, crisp fine toothed "
            "metallic buzz, dry close-mic foley"
        ),
        duration_seconds=0.9, prompt_influence=0.55, source="custom",
    ),
    "wood_gavel": SfxSpec(
        key="wood_gavel", label="法槌拍案", category="敲击", group="动作",
        envelope_profile="transient",
        prompt=(
            "A heavy wooden gavel striking a courtroom sounding block twice firmly, crisp "
            "authoritative wood knock in a quiet hall"
        ),
        duration_seconds=1.0, prompt_influence=0.60, source="custom",
    ),
    "wrong_buzzer": SfxSpec(
        key="wrong_buzzer", label="出错蜂鸣", category="提示", group="转场",
        envelope_profile="transient",
        prompt=(
            "A short game show wrong answer buzzer sound, clean flat low electronic buzz tone "
            "signaling error, studio dry"
        ),
        duration_seconds=1.0, prompt_influence=0.55, source="custom",
    ),
    "bell_temple": SfxSpec(
        key="bell_temple", label="古寺钟声", category="铃", group="转场",
        envelope_profile="loop_cue",
        prompt=(
            "A large ancient bronze temple bell struck once deeply, warm low resonant hum "
            "booming slowly across quiet mountain air"
        ),
        duration_seconds=2.6, prompt_influence=0.50, source="custom",
    ),
    "whistle_sharp": SfxSpec(
        key="whistle_sharp", label="尖锐哨声", category="铃", group="动作",
        envelope_profile="transient",
        prompt=(
            "A crisp pea whistle blown sharply once by a coach or traffic officer, bright "
            "piercing trill stopping cleanly outdoors"
        ),
        duration_seconds=1.0, prompt_influence=0.55, source="custom",
    ),
}


#: 预置名 → key 序列（顺序稳定）。
_PRESETS: dict[str, tuple[str, ...]] = {
    "gap26": GAP26_KEYS,
    "builtin40": BUILTIN40_KEYS,
    "extra": EXTRA_KEYS,
}


def build_preset(name: str) -> list[SfxSpec]:
    """按预置名返回音效规格列表（顺序稳定）。

    :param name: ``"gap26"`` / ``"builtin40"`` / ``"extra"``。
    :raises ValueError: 预置名未知。
    """
    keys = _PRESETS.get(str(name))
    if keys is None:
        raise ValueError(
            f"未知音效预置 {name!r}，可选：{'、'.join(sorted(_PRESETS))}"
        )
    return [SPECS[key] for key in keys]


__all__ = [
    "SfxSpec",
    "BUILTIN40_KEYS",
    "GAP26_KEYS",
    "EXTRA_KEYS",
    "SPECS",
    "build_preset",
]
