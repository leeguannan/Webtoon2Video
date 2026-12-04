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
# extra：16 条自定义新音效（source="custom"），与内置 key 无重叠。
# （原 18 条中的 sigh_breath / chuckle_soft 已按用户要求彻底移除。）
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
    "camera_flash",
    "metal_chain",
    "glass_clink",
    "crowd_murmur",
    "paper_crumple",
    "door_creak",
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
            "A wooden door swinging open on a dry hinge, latch turning over first then the "
            "panel creaking aside, close-mic studio foley, medium indoor room, single one-shot"
        ),
        duration_seconds=1.5, prompt_influence=0.45,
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
            "Two steel blades striking each other, bright ringing metallic clang then a short "
            "sliding scrape along the edge, wide cinematic space, single clean one-shot"
        ),
        duration_seconds=1.1, prompt_influence=0.55,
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
            "A pane of thin glass breaking on a hard floor, initial bright crack then a spray "
            "of small shards skittering away, close-mic studio foley, single clean one-shot"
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
            "A car horn blaring in traffic, two layered electronic horn tones holding steady "
            "with a slight buzz and engine wash underneath, wide street ambience, one-shot"
        ),
        duration_seconds=2.2, prompt_influence=0.45,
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
    "camera_flash": SfxSpec(
        key="camera_flash", label="相机闪光", category="相机", group="道具",
        envelope_profile="transient",
        prompt=(
            "A camera flash firing, capacitor whine rising then a bright electronic discharge "
            "snap with a faint click, tight close-mic studio foley, one-shot"
        ),
        duration_seconds=0.9, prompt_influence=0.45, source="custom",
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
    "glass_clink": SfxSpec(
        key="glass_clink", label="玻璃轻碰", category="器具", group="道具",
        envelope_profile="transient",
        prompt=(
            "Two thin drinking glasses touching, delicate crystal clink with a short high ring "
            "and a faint finger tap, tight indoor table, one-shot"
        ),
        duration_seconds=1.0, prompt_influence=0.45, source="custom",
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
