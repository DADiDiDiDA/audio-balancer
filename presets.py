# -*- coding: utf-8 -*-
"""界面共享的纯数据：版本号、预设表、频段标签。

Tk 界面（gui.py）与 Qt 界面（ui_qt/）都从这里取。放在独立模块是为了
「两套界面永远给同一组预设」——以前这些表写在 gui.py 里，新界面若复制一份，
以后改预设就得记得改两处，漏一处就是两个界面行为不一致。

本模块不 import 任何界面库（tkinter / PySide6）也不 import 引擎，
只放常量，谁都能安全地导入。
"""

APP_TITLE = "音频均衡器"
VERSION = "1.14.22"

# 音量均衡预设：一次把「目标 + 范围 + 上限 + 跟随快慢」整套设好。
# 顺序即界面顺序；None = 自定义（不写入任何值，只记录「当前是手动模式」）。
# 判定逻辑：配置里的 loud_preset 说了算（预设名 / "custom"）；老配置没这个键时
# 才按数值反推，保证从旧版本升级上来的人看到的还是原来那一档。
LOUD_PRESETS = [
    ("自定义", None,
     "手动模式：下面各项自己调；点上面任意预设可一键套用。"),
    ("人声", {"enabled": True, "level_mode": "auto",
              "target_lufs": -16.0, "target_range_db": 3.0,
              "max_boost_db": 15.0, "max_attenuation_db": 20.0,
              "gain_attack_ms": 60, "gain_release_ms": 500},
     "人声 / 播客：跟得快，小声说话也听得清（目标 −16 LUFS）。"),
    ("均衡", {"enabled": True, "level_mode": "auto",
              "target_lufs": -18.0, "target_range_db": 3.0,
              "max_boost_db": 12.0, "max_attenuation_db": 20.0,
              "gain_attack_ms": 120, "gain_release_ms": 900},
     "均衡：音乐 / 视频通用，动得不多，听起来最自然（目标 −18 LUFS）。"),
    ("电影", {"enabled": True, "level_mode": "auto",
              "target_lufs": -20.0, "target_range_db": 4.0,
              "max_boost_db": 10.0, "max_attenuation_db": 24.0,
              "gain_attack_ms": 150, "gain_release_ms": 1500},
     "电影 / 剧集：保住大动态，只收一收过响的部分（目标 −20 LUFS）。"),
    ("夜间", {"enabled": True, "level_mode": "auto",
              "target_lufs": -23.0, "target_range_db": 2.0,
              "max_boost_db": 18.0, "max_attenuation_db": 30.0,
              "gain_attack_ms": 40, "gain_release_ms": 300},
     "夜间 / 游戏：把动态压扁，音量不大也什么都听得见（目标 −23 LUFS）。"),
]

# 参与「预设是否还成立」判定的键。enabled 不算：它是总开关，
# 关掉均衡不该让预设高亮跳到「自定义」；其余这些才是预设真正定义的东西。
PRESET_KEYS = ("level_mode", "target_lufs", "target_range_db",
               "max_boost_db", "max_attenuation_db",
               "gain_attack_ms", "gain_release_ms")

# 十段图形均衡的预设（单位 dB，顺序同 dsp.EQ_BANDS：
# 31.5 / 63 / 125 / 250 / 500 / 1k / 2k / 4k / 8k / 16k）。
# 和响度预设一样，None = 自定义：不写入任何数值，只记录「当前是手动模式」。
EQ_PRESETS = [
    ("自定义", None,
     "手动模式：下面十根推子自己调；点上面任意预设可一键套用。"),
    ("平直", [0.0] * 10,
     "全部归零，完全不染色（也是出厂状态）。"),
    ("人声", [0.0, -1.0, -2.0, -1.0, 0.0, 1.0, 3.0, 3.0, 1.0, 0.0],
     "压掉 125~250Hz 的浑浊、抬起 2~4kHz 的清晰度：对白、播客、语音更清楚。"),
    ("低音增强", [5.0, 4.0, 3.0, 1.0, 0.0, 0.0, -1.0, -1.0, 0.0, 0.0],
     "只加 31~125Hz，中高频不动；整体响度会被响度均衡拉回来，不会变吵。"),
    ("高频柔化", [0.0, 0.0, 0.0, 0.0, 0.0, -1.0, -2.0, -3.0, -4.0, -5.0],
     "削 4kHz 以上：齿音、嘶声、劣质音源刺耳时用。"),
    ("枪战音效", [0.0, 0.0, 0.0, 1.0, 2.0, 3.0, 4.0, 1.0, -1.0, -2.0],
     "FPS 枪战：抬 250Hz~2kHz 的脚步声 / 换弹声，4kHz 只给一点清晰度；"
     "8~16kHz 轻压，枪声不炸耳。"),
]

# 预设名 → 增益表（不含「自定义」）；音效绑定的值必须是这里的名字。
EQ_PRESET_MAP = {n: s for n, s, _d in EQ_PRESETS if s is not None}

# 保留名：内置档位与「自定义」不能被用户保存的自定义预设占用，避免同名歧义。
RESERVED_EQ_PRESET_NAMES = frozenset({"自定义", "custom", *EQ_PRESET_MAP.keys()})

# 可绑定给「程序音效」的内置预设（不把「平直」「自定义」当音效，选「无」即可）。
# 枪战音效排最前（默认示例），其余按名称排。
BUILTIN_EFFECT_CHOICES = tuple(
    n for n, _spec, _d in sorted(
        (p for p in EQ_PRESETS if p[1] is not None and p[0] != "平直"),
        key=lambda p: (p[0] != "枪战音效", p[0])))


def effect_choices(custom_names=()):
    """程序音效可选列表：内置音效档 + 用户「我的预设」中的名称（去重保序）。"""
    out = list(BUILTIN_EFFECT_CHOICES)
    try:
        names = list(custom_names or ())
    except TypeError:
        names = []
    for n in names:
        s = str(n or "").strip()
        if s and s not in out:
            out.append(s)
    return tuple(out)


def eq_spec_for(name, custom_presets=None):
    """按名字取 10 段增益：内置预设优先，其次 eq_custom_presets 中的自定义预设。

    返回 10 个 float 的列表；名字不存在或数据不合法时返回 None。
    """
    if not isinstance(name, str) or not name:
        return None
    spec = EQ_PRESET_MAP.get(name)
    if spec is not None:
        return [float(x) for x in spec]
    if isinstance(custom_presets, dict):
        g = custom_presets.get(name)
        if isinstance(g, (list, tuple)) and len(g) == 10:
            try:
                vals = [float(x) for x in g]
            except (TypeError, ValueError):
                return None
            if all(v == v and abs(v) != float("inf") for v in vals):
                return [max(-12.0, min(12.0, v)) for v in vals]
    return None

# 推子下方的频段标签（与 dsp.EQ_BANDS 一一对应）
EQ_BAND_LABELS = ("31.5", "63", "125", "250", "500",
                  "1k", "2k", "4k", "8k", "16k")
