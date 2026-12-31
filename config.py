"""配置读写：单个 JSON 文件，原子写入，改完立即生效。

改动不再每次立刻写盘：拖动滑块时 0.4 秒内的所有改动会合并成一次写入
（内存里立刻生效，引擎/静音模块下一次取快照就看到了），程序退出时强制落盘。
"""
import contextlib
import copy
import ctypes
import json
import os
import re
import sys
import tempfile
import threading
import time

# 跨进程写锁。核心进程（设备守护）和界面进程各持一份完整快照，
# 两边都会「读盘 → 合并自己改的键 → 原子替换」；没有跨进程锁时这是典型的
# read-modify-write 竞态：界面刚把 output_device 写成新耳机，核心恰好在这
# 0.4 秒里写自己的 output_device，后写的一方把前一方整份覆盖掉。
# 表现就是「在界面里换了设备，过一会儿自己又变回去」。
try:
    import msvcrt as _msvcrt
except Exception:            # 非 Windows（只用于本地调试）
    _msvcrt = None
try:
    import fcntl as _fcntl
except Exception:
    _fcntl = None

_MISSING = object()      # 区分「键不存在」和「键的值是 None」

# 单段 EQ 的上限（dB）。和 dsp.EQ_GAIN_LIMIT 必须一致：
# config 负责"把写坏的配置夹回合法范围"，dsp 负责"把目标增益夹住"，
# 两边不一致就会出现"界面显示 +12、实际按 +15 算"这种鬼话。
# verify_eq.py 有一条断言盯着这两个常量。
EQ_GAIN_LIMIT = 12.0

# 输出设备音量的合法区间（与 engine.set_output_endpoint_volume 的夹取一致）。
# 下限 2%：设成 0 等于静音，用户会误以为处理没生效；上限 100%。
OUTPUT_VOL_MIN = 0.02
OUTPUT_VOL_MAX = 1.0

DEFAULTS = {
    # 均衡
    "enabled": True,
    # 处理方式：
    #   limit = 仅限制（只压超过目标的，安静内容原样通过）
    #   auto  = 自动电平（低于目标范围提上来、高于范围压下去、范围内不动）
    "level_mode": "auto",
    # 当前选中的音量均衡预设：预设名 / "custom" / ""（空 = 按数值反推，兼容旧配置）。
    # 为什么需要它：以前「选中哪一档」是靠数值反推的，点「自定义」不写任何值，
    # 反推回去还是原来那档 —— 表现为「点了自定义没反应，必须先改个数才行」。
    "loud_preset": "",
    "target_lufs": -18.0,
    # 目标是个范围：target ± range 之内不处理，超出才拉回边缘。
    # 只有自动电平模式用它（仅限制模式 range 视为 0）。
    "target_range_db": 3.0,
    # 自动电平最多往上提多少 dB（提太多会把底噪一起放大）
    "max_boost_db": 12.0,
    # 处理前衰减：送进增益/限幅之前先降低这么多 dB。
    # 最终响度 = 目标响度 - 该值，同时给限幅器留出余量。
    "pre_gain_db": 0.0,
    "max_attenuation_db": 20.0,
    "limiter_ceiling_db": -1.0,
    # 低电平拐点（护底噪）：比目标响度低 low_knee_db 以下的内容完全不提升，
    # 往上 low_knee_width_db 之内线性恢复。0 = 关闭（恢复旧的无差别提升）。
    # 为什么用它而不是噪声门：噪声门要检测、要开合过渡，反而更容易被听出来；
    # 拐点是在增益层面"不给提升"，没有开关动作。
    "low_knee_db": 34.0,
    "low_knee_width_db": 10.0,
    # 近期峰值提升护栏（v1.14.12）：记录最近 boost_guard_window_s 秒内出现过的
    # 最高短期响度（只记有声块），当前响度比这个峰值低超过 boost_guard_db 时，
    # 判定为「同一段节目里的安静片段」（BGM 垫底、对白间隙、剧情过场），正向
    # 提升封顶为 0（衰减照常）；整段内容本身偏小声时峰值同样偏低，仍照常提升。
    # boost_guard_db = 0 关闭护栏（恢复旧的无差别提升）。
    "boost_guard_db": 8.0,
    "boost_guard_window_s": 30.0,
    # 提升去抖与软起（v1.14.12）：确认要提升到 0 dB 以上之前先连续观察
    # boost_debounce_ms 毫秒；确认后的前 boost_ramp_ms 毫秒只走约 30% 的提升量。
    # 0 = 关闭。只影响正向提升，衰减与从衰减中恢复不受影响。
    "boost_debounce_ms": 500.0,
    "boost_ramp_ms": 500.0,
    "lufs_window_ms": 1000,
    # 采集/播放块长（毫秒）。越小延迟越低，越小也越容易被别的线程抢占导致咔哒声。
    # 端到端延迟 ≈ 块长 + 队列余量(≤1块) + WASAPI 缓冲(块长+10)。
    "block_ms": 15,
    "downmix": True,
    # WASAPI 输出缓冲（ms）。0 = 自动（两块 + 6ms）。手调低于两块会更容易「刺啦」，
    # 只在明确要极限低延迟时才动。
    "out_buffer_ms": 0,
    # 用 Windows 音量滑块（CABLE Input 那个）控制最终音量。
    # 启动时会把 CABLE 的音量设为 100%，之后滑块直接作为输出增益。
    "use_windows_volume": True,
    # 音量曲线：滑块 20% = 正常音量(1.0)，100% = 正常音量 + winvol_max_db。
    # 线性映射下 20% 只有 0.2 倍（几乎无声），改成对数刻度后低段更好用。
    "winvol_ref": 0.20,
    "winvol_max_db": 10.0,
    "silence_gate_lufs": -60.0,
    "dc_blocker_hz": 10.0,
    "gain_attack_ms": 120.0,
    "gain_release_ms": 900.0,
    # 直通：完全不做响度处理，只搬运（排查问题 / 只想要自动静音时用）
    "passthrough": False,
    # ---- 十段图形均衡（频率均衡，只改音色）----
    # 默认关、全平直：装上就能用，但不会偷偷改你的音色。
    "eq_enabled": False,
    # 十个段的增益（dB），顺序与 dsp.EQ_BANDS 一致：
    # 31.5 / 63 / 125 / 250 / 500 / 1k / 2k / 4k / 8k / 16k
    "eq_gains": [0.0] * 10,
    # 当前选中的 EQ 预设：名字 / "custom" / ""（空 = 按数值反推，兼容旧配置）
    "eq_preset": "",
    # 用户自己保存的 EQ 预设（v1.14.15）：{名称: [10 个 dB 值]}；名称不能与内置档位重名
    "eq_custom_presets": {},
    # 定时情景（v1.14.17）：界面程序运行时到点自动切换 EQ 预设。
    # 开始时刻套用 sched_start_preset，结束时刻套用 sched_end_preset；支持跨午夜窗口。
    # 预设名可以为内置档位或「我的预设」，空 = 到点不切换。
    "sched_enabled": False,
    "sched_start": "23:00",
    "sched_start_preset": "",
    "sched_end": "07:00",
    "sched_end_preset": "平直",
    # 周末独立规则（v1.14.18）：开启后周六 / 周日使用下面这套时刻与预设，其余同上。
    "sched_weekend_enabled": False,
    "sched_weekend_start": "23:00",
    "sched_weekend_start_preset": "",
    "sched_weekend_end": "07:00",
    "sched_weekend_end_preset": "平直",
    # 全局快捷键（v1.14.18）：如 "Ctrl+Alt+M"；空 = 不注册。界面进程注册。
    "hotkey_toggle": "",
    "hotkey_mute": "",
    "hotkey_next_preset": "",
    # 设备
    "input_device": "",
    "output_device": "",
    # 设备端点 ID（WASAPI endpoint id）。名字只是给人看的：蓝牙耳机重连后
    # Windows 常常把名字改成「XXX (2)」，用户也可能在系统里改名 —— 只按名字
    # 匹配就会「明明设备在，却提示找不到」。ID 由核心进程在真正选中设备后
    # 写回，界面换了设备会先把它清空（名字优先，ID 只做兜底）。
    "input_device_id": "",
    "output_device_id": "",
    # 自动接管：Windows 里换默认输出设备时，把它当作新的输出设备，
    # 再把系统默认改回虚拟声卡
    "auto_follow_default": True,
    # 输出设备（耳机/音箱）的 Windows 系统音量设定值（0..1，持久化）。
    # v1.14.9 起：界面「设置 → 系统音量 → 输出设备音量」可手动拖动修改，
    # 松手即写入本配置并让核心把当前输出端点的系统音量设为该值；
    # 开启「自动对齐输出设备音量」时，启动 / 切换 / 重连输出设备也按此值应用。
    "output_volume": 0.30,
    # 输出端点系统音量过低/静音时自动对齐到 CABLE 输入音量水平（v1.14.2）。
    # 引擎输出到真实端点时流仍受该端点系统音量控制，切到音量只有 5% 的
    # 端点会「声音偏小」；打开后自动抬到正常水平，统一由 CABLE 滑块控音量。
    # （v1.14.9 起对齐目标改为上面可手动设置的 output_volume，不再读 CABLE 音量）
    "align_output_volume": True,
    # 远程桌面（RDP）会话策略。
    #   "local_primary"（默认）：整机只允许本机（控制台会话）真正接管声音。
    #       在远程桌面里启动程序会直接退出（日志说明原因），避免远程会话抢走
    #       全局互斥量、把 UI 拉到远程桌面去、还让本机音频失去接管 ——
    #       这是「在本机点开界面却跑到远程桌面、本机没声音」的根治方案。
    #   "independent"：本机会话与远程桌面会话各自独立跑一套（互不干扰），
    #       互斥量按会话隔离，谁在哪个会话点开界面就在哪个会话显示。
    # 老配置里的 rdp_takeover 键被废弃（见 _OBSOLETE_KEYS）：
    #   打开过「在远程桌面中接管」的旧配置，升级后等价为 independent。
    "session_policy": "local_primary",
    # 自动静音
    "mute_enabled": True,
    # 列表里的程序在后台（最小化 / 挂机）时静音它自己 —— 默认开
    "mute_listed_in_background": True,
    # 只有这一条规则：列表程序在后台才静音。以前还有「游戏时压制其它程序」，
    # 会和「前台音量」互相打架，已删除（旧配置里的同名字段加载时自动丢弃）。
    # 前台时「丢弃手动音量，强制用固定音量」——默认关：前台音量会乘在
    # 用户自己调的音量上；打开后直接覆盖成固定值。
    "mute_force_fg": False,
    # 默认前台音量（没有单独设置的节目沿用这个）
    "mute_fg_volume": 1.0,
    "mute_bg_volume": 0.0,
    "mute_easing_ms": 500,
    "mute_ignore": [],
    # 单程序前台音量：{进程名小写: 0..1}；没有条目 = 用默认值
    "mute_fg_map": {},
    # 单程序备注：{进程名小写: 说明}；只用于界面上「这行是什么程序」
    # 默认给常见游戏填好中文名（进程名要小写）；含义不明的留空，用户自己补。
    "mute_note_map": {
        "yuanshen.exe": "原神",
        "bh3.exe": "崩坏3",
        "starrail.exe": "崩坏：星穹铁道",
        "zenlesszonezero.exe": "绝区零",
        "endfield.exe": "明日方舟：终末地",
        "langrisser.exe": "梦幻模拟战",
        "mecharashi.exe": "钢岚",
        "tdj.exe": "天地劫：幽城再临",
        "dragonheir.exe": "龙息：神寂",
        "warframe.x64.exe": "星际战甲",
        "valorant-win64-shipping.exe": "无畏契约",
        "雷索纳斯.exe": "雷索纳斯",
        "watcher of realms.exe": "潮汐守望者",
        "mumunxdevice.exe": "MuMu模拟器",
        "mumuplayer.exe": "MuMu模拟器",
        "ragnarokx.exe": "仙境传说RO：新启航",
        "arknights.exe": "明日方舟",
        "lumin.exe": "绿梦：时空之声",
        "petitplanet.exe": "星布谷地",
        "soc.exe": "铃兰之剑",
        "silverpalaceclient-win64-shipping.exe": "白银之城",
        "gameue_cpp-win64-shipping.exe": "伊瑟·重启日",
        "ywzh.exe": "遗忘之海",
    },
    # ---- 程序增强（单程序）----
    # 单程序额外提升音量（%）：{进程名小写: 100..150}；100 = 只登记不放大。
    # 实现：用 Windows 进程级回环（Application Loopback）单独采该程序的音频，
    # 把它从主混音里静音（SetMute，避免重复出声）后按比例混回主链路——只影响它。
    # 默认把无畏契约（VALORANT）提到 150%。
    "program_boost_map": {"valorant-win64-shipping.exe": 150},
    # 单程序音效：{进程名小写: EQ 预设名}。该程序在前台时自动套用这个 EQ 预设，
    # 离开前台恢复原本的 EQ 设置（不改你那套 eq_gains）。默认无畏契约 = 枪战音效。
    "program_effect_map": {"valorant-win64-shipping.exe": "枪战音效"},
    "mute_games": [
        "YuanShen.exe", "BH3.exe", "StarRail.exe", "ZenlessZoneZero.exe",
        "Endfield.exe", "Langrisser.exe", "Mecharashi.exe", "TDJ.exe",
        "Dragonheir.exe", "Warframe.x64.exe", "VALORANT-Win64-Shipping.exe",
        "雷索纳斯.exe", "Watcher of Realms.exe",
        "MuMuNxDevice.exe", "MuMuPlayer.exe",
        "lss.exe", "RagnarokX.exe", "dragonsoul.exe", "dragon.exe", "ywzh.exe",
    ],
    # 界面
    "start_minimized": False,
    # Tk 界面（TK_UI=1 回退模式）的边框样式：custom 自绘 / native 系统边框
    "ui_frame": "custom",
    # 外观：auto = 跟随系统「应用模式」；light / dark = 手动固定
    "ui_theme": "auto",
    # 配色皮肤（Qt 界面）：acrylic 亚克力 / monet 莫奈 / miuix 澎湃。
    # 与 ui_theme（明暗）正交：皮肤决定色板，明暗决定深浅。
    "ui_preset": "acrylic",
    "window_size": "940x790",
}

# 历史上确实废弃过、且留在磁盘上会被误当作生效的键。
# 落盘时只清理这几个；其余未知键一律原样保留 —— 双进程和升级期间必然会出现
# 「旧核心 + 新界面」共存，旧进程若把所有不认识的键都删掉，新版刚写进去的
# 配置就被削平了（用户看到的是「升级后设置全丢」）。
_OBSOLETE_KEYS = frozenset({
    "mute_others_in_game",     # v1.9 起删除：与「前台音量」互相打架
    # v1.11 起用 session_policy 取代：打开过它 = 想要远程桌面也接管 = independent
    "rdp_takeover",
})


_SIZE_RE = re.compile(r"^\s*(\d{2,5})\s*[xX×*]\s*(\d{2,5})\s*$")


def window_size_ok(value):
    """window_size 是否是一个能直接交给 Tk 的几何串。

    为什么单独校验：`root.geometry(config.get("window_size"))` 拿到 "abc" /
    "940" / "" 会抛 TclError —— 而它发生在 __init__ 里，整个界面直接起不来，
    用户看到的是「双击没反应」。配置文件是纯文本，被脚本/同步软件改坏很正常，
    所以这里必须挡住，退回默认尺寸而不是崩掉。
    """
    m = _SIZE_RE.match(str(value or ""))
    if not m:
        return False
    w, h = int(m.group(1)), int(m.group(2))
    return 600 <= w <= 6000 and 500 <= h <= 4000


def _norm_eq_gains(value):
    """把 eq_gains 规整成「正好 10 个、都是 -12..+12 的有限数」。

    配置文件是纯文本，长度不对（手改少了几个）、元素是字符串/NaN 都可能出现；
    界面按下标取段、引擎按段算系数，长度不对会直接 IndexError。
    """
    out = [0.0] * 10
    for i in range(min(10, len(value or []))):
        try:
            x = float(value[i])
        except (TypeError, ValueError, IndexError):
            continue
        if x != x or x in (float("inf"), float("-inf")):
            continue
        out[i] = max(-EQ_GAIN_LIMIT, min(EQ_GAIN_LIMIT, x))
    return out


def _norm_custom_presets(value):
    """eq_custom_presets 归一化：{非空名称: 正好 10 个 -12..+12 的有限数}。

    丢弃与内置档位/「自定义」重名的条目（名称最多 12 字，避免界面分段按钮过宽）。
    """
    try:
        from presets import RESERVED_EQ_PRESET_NAMES
    except Exception:
        RESERVED_EQ_PRESET_NAMES = {"自定义", "custom"}
    out = {}
    if not isinstance(value, dict):
        return out
    for k, v in value.items():
        name = str(k or "").strip()
        if not name or len(name) > 12 or name in RESERVED_EQ_PRESET_NAMES:
            continue
        if not isinstance(v, (list, tuple)):
            continue
        out[name] = _norm_eq_gains(list(v))
    return out


BOOST_MIN = 100
BOOST_MAX = 150


def _norm_boost_map(value):
    """program_boost_map 归一化：只留 100..150 的整数百分比，键转小写。

    手改坏的值（字符串 / 数组 / 越界 / NaN）夹回或丢弃；100 = 只登记不放大。
    """
    out = {}
    if not isinstance(value, dict):
        return out
    for k, v in value.items():
        name = str(k or "").strip().lower()
        if not name or isinstance(v, bool):
            continue
        try:
            n = int(round(float(v)))
        except (TypeError, ValueError, OverflowError):
            continue
        out[name] = max(BOOST_MIN, min(BOOST_MAX, n))
    return out


def _norm_effect_map(value, custom_presets=None):
    """program_effect_map 归一化：值必须是内置 EQ 预设或「我的预设」里真实存在的名字。

    custom_presets 为已归一化的 eq_custom_presets（v1.14.16 起程序音效可绑定自定义预设）。
    """
    try:
        from presets import eq_spec_for
    except Exception:
        eq_spec_for = None
    out = {}
    if not isinstance(value, dict) or eq_spec_for is None:
        return out
    for k, v in value.items():
        name = str(k or "").strip().lower()
        v = v.strip() if isinstance(v, str) else ""
        if name and v and eq_spec_for(v, custom_presets) is not None:
            out[name] = v
    return out


# ---- 配置导出 / 导入（v1.14.16）：带走「我的预设」与程序增强相关项 ----
# 只含可迁移的音色/程序设置；设备、响度、主题等本机设置不随之搬走。
CONFIG_TRANSFER_KEYS = ("eq_enabled", "eq_gains", "eq_preset",
                        "eq_custom_presets", "program_effect_map", "program_boost_map")


def export_transfer(cfg):
    """导出可迁移配置：{app, schema, version, exported_at, data:{...}}。"""
    try:
        from presets import APP_TITLE, VERSION
    except Exception:
        APP_TITLE, VERSION = "音频均衡器", ""
    data = {k: copy.deepcopy(cfg.get(k, DEFAULTS.get(k)))
            for k in CONFIG_TRANSFER_KEYS}
    return {"app": APP_TITLE, "schema": 1, "version": VERSION,
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"), "data": data}


def _as_bool(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, int) and v in (0, 1):
        return bool(v)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return False


def _transfer_patch(cfg, obj):
    """校验导出文件并生成合并 patch + 摘要 + 变更明细（apply / preview 共用）。

    返回 (patch, notes, changes)；changes 为 [(标题, 旧值, 新值)]，旧值为 None 表示新增。
    文件格式不对或没有可合并项时抛 ValueError（中文提示，界面可直接展示）。
    """
    try:
        from presets import APP_TITLE, EQ_PRESET_MAP
    except Exception:
        APP_TITLE, EQ_PRESET_MAP = "音频均衡器", {}
    if not isinstance(obj, dict):
        raise ValueError("文件内容不是有效的配置对象")
    app = obj.get("app")
    if isinstance(app, str) and app.strip() and app.strip() != APP_TITLE:
        raise ValueError("这不是「%s」导出的配置文件（文件标识：%s）"
                         % (APP_TITLE, app.strip()[:20]))
    data = obj.get("data") if isinstance(obj.get("data"), dict) else None
    if data is None:
        if any(k in obj for k in CONFIG_TRANSFER_KEYS):
            data = obj
        else:
            raise ValueError("文件里没有可导入的配置内容（缺少 data 字段）")

    cur_customs = cfg.get("eq_custom_presets")
    cur_customs = dict(cur_customs) if isinstance(cur_customs, dict) else {}
    new_customs = (_norm_custom_presets(data.get("eq_custom_presets"))
                   if "eq_custom_presets" in data else {})
    all_customs = dict(cur_customs)
    all_customs.update(new_customs)

    patch = {}
    notes = {}
    changes = []

    def _fmt_gains(vals):
        try:
            return " ".join("%+.1f" % float(x) for x in list(vals)[:10])
        except (TypeError, ValueError):
            return "（无效）"

    if "eq_custom_presets" in data:
        patch["eq_custom_presets"] = all_customs
        notes["presets"] = len(new_customs)
        for name, spec in new_customs.items():
            old = cur_customs.get(name)
            if old is None:
                changes.append(("自定义预设「%s」" % name, None, _fmt_gains(spec)))
            elif any(abs(a - b) > 1e-9 for a, b in zip(old, spec, strict=True)):
                changes.append(("自定义预设「%s」（覆盖）" % name,
                                _fmt_gains(old), _fmt_gains(spec)))
    if "eq_gains" in data and isinstance(data.get("eq_gains"), (list, tuple)):
        patch["eq_gains"] = _norm_eq_gains(list(data.get("eq_gains")))
        notes["gains"] = True
    if "eq_enabled" in data:
        patch["eq_enabled"] = _as_bool(data.get("eq_enabled"))
    if "eq_preset" in data and isinstance(data.get("eq_preset"), str):
        p = data.get("eq_preset").strip()
        if p == "custom" or p in EQ_PRESET_MAP or p in all_customs:
            patch["eq_preset"] = p
    if "program_effect_map" in data:
        effects = _norm_effect_map(data.get("program_effect_map"), all_customs)
        cur_fx = cfg.get("program_effect_map")
        cur_fx = dict(cur_fx) if isinstance(cur_fx, dict) else {}
        patch["program_effect_map"] = dict(cur_fx)
        patch["program_effect_map"].update(effects)
        notes["effects"] = len(effects)
        for prog, pre in effects.items():
            old = cur_fx.get(prog)
            if old != pre:
                changes.append(("程序音效 %s" % prog, old or None, pre))
    if "program_boost_map" in data:
        boosts = _norm_boost_map(data.get("program_boost_map"))
        cur_bm = cfg.get("program_boost_map")
        cur_bm = dict(cur_bm) if isinstance(cur_bm, dict) else {}
        patch["program_boost_map"] = dict(cur_bm)
        patch["program_boost_map"].update(boosts)
        notes["boosts"] = len(boosts)
        for prog, db in boosts.items():
            old = cur_bm.get(prog)
            if old != db:
                changes.append(("程序增强 %s" % prog, old if old is not None else None,
                                "%+d dB" % db))
    # 增益 / 开关 / 当前预设：只在真的会变时才列入明细
    if "eq_gains" in patch:
        old = cfg.get("eq_gains")
        old = list(old) if isinstance(old, (list, tuple)) else None
        new = patch["eq_gains"]
        if old is None or any(abs(float(a) - float(b)) > 1e-9
                              for a, b in zip((old + [0.0] * 10)[:10], new, strict=True)):
            changes.append(("十段增益",
                            _fmt_gains(old) if old is not None else None,
                            _fmt_gains(new)))
    if "eq_enabled" in patch:
        old = bool(cfg.get("eq_enabled", False))
        if old != patch["eq_enabled"]:
            changes.append(("均衡开关", "开" if old else "关",
                            "开" if patch["eq_enabled"] else "关"))
    if "eq_preset" in patch:
        old = str(cfg.get("eq_preset", "") or "").strip()
        if old != patch["eq_preset"]:
            changes.append(("当前预设", old or "（空）", patch["eq_preset"]))
    if not patch:
        raise ValueError("文件里没有可合并的配置项")
    return patch, notes, changes


def apply_transfer(cfg, obj):
    """把导出文件内容合并进 cfg（同名预设以文件为准），返回摘要 dict。

    文件格式不对或没有可合并项时抛 ValueError（中文提示，界面可直接展示）。
    """
    patch, notes, _changes = _transfer_patch(cfg, obj)
    cfg.update(patch, force=True)
    try:
        cfg.save_now()
    except Exception:
        pass
    return notes


def preview_transfer(cfg, obj):
    """只看不改：返回（变更明细行列表, 摘要 dict），供导入前确认。

    校验规则与 apply_transfer 完全一致；文件没有可合并项同样抛 ValueError。
    """
    _patch, notes, changes = _transfer_patch(cfg, obj)
    rows = []
    for title, old, new in changes:
        if old is None:
            rows.append("%s：新增（%s）" % (title, new))
        else:
            rows.append("%s：%s → %s" % (title, old, new))
    return rows, notes


# ---- 定时情景（v1.14.17）：到点自动切换 EQ 预设 ----

def norm_hhmm(value):
    """把 "23:00" / "9:05" / 全角冒号「9：05」规整成 "HH:MM"；不合法返回 ""。"""
    if not isinstance(value, str):
        return ""
    s = value.strip().replace("：", ":")
    m = re.match(r"^(\d{1,2}):(\d{1,2})$", s)
    if not m:
        return ""
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh > 23 or mm > 59:
        return ""
    return "%02d:%02d" % (hh, mm)


def sched_phase(now_min, start, end):
    """判断 now_min（当天第几分钟）处于「定时情景」窗口内还是窗口外。

    窗口为 [start, end)：进入窗口算 'night'（套用开始预设），之外 'day'（恢复）。
    start / end 无效或 start == end 时返回 None（不做切换），此时界面侧应当跳过。
    支持跨午夜（如 23:00 → 07:00）。
    """
    s, e = norm_hhmm(start), norm_hhmm(end)
    if not s or not e:
        return None
    sm = int(s[:2]) * 60 + int(s[3:])
    em = int(e[:2]) * 60 + int(e[3:])
    if sm == em:
        return None
    if sm < em:                       # 不跨午夜：[start, end)
        inside = sm <= now_min < em
    else:                             # 跨午夜：[start, 24:00) ∪ [00:00, end)
        inside = now_min >= sm or now_min < em
    return "night" if inside else "day"


# 会话策略的合法取值。老配置的 rdp_takeover=True → 等价 independent。
SESSION_POLICIES = ("local_primary", "independent")


def session_policy_value(value):
    """把磁盘上的 session_policy 规整成合法取值；非法则回默认（本机优先）。"""
    if isinstance(value, str) and value in SESSION_POLICIES:
        return value
    return DEFAULTS["session_policy"]


def _coerce(default, value):
    """按默认值的类型校验磁盘上的值；类型不符返回 None（保留默认值）。

    配置文件被手工编辑/脚本写坏时（"block_ms": null、"target_lufs": "abc"），
    以前 get() 原样返回，界面 float() 直接抛异常 → 整页渲染失败、刷新链断掉。

    数值还要查「有限性」：json.load 按 Python 扩展接受 NaN / Infinity 字面量
    （不是标准 JSON），它们能通过 isinstance 检查却没有任何有效含义 ——
    放进配置后保存时 json.dump 会把 NaN 原样写回磁盘，文件就变成非法 JSON，
    其它工具（PowerShell / jq / 文本编辑器）再也读不了。这里对非有限值
    按类型错误处理：回退默认值，留 load_error 给界面提示。
    """
    if isinstance(default, bool):
        return value if isinstance(value, bool) else None
    if isinstance(default, (int, float)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            if not float(value) == float(value) \
                    or abs(float(value)) == float("inf"):
                return None
        except (TypeError, ValueError, OverflowError):
            return None
        return value
    if isinstance(default, str):
        return value if isinstance(value, str) else None
    if isinstance(default, list):
        return value if isinstance(value, list) else None
    if isinstance(default, dict):
        return value if isinstance(value, dict) else None
    return value


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


_CONFIG_DIR = ""


def config_dir():
    """配置目录：exe 同目录可写就放旁边（便携），否则回落 %APPDATA%\\AudioBalancer。

    程序放进 Program Files、只读盘或网络盘时，exe 目录写不进去 —— Config.save 会
    返回 False，用户调好的响度/均衡/静音名单重启后全部丢失且没有任何提示。
    探测结果缓存，运行期间目录不变。
    """
    global _CONFIG_DIR
    if _CONFIG_DIR:
        return _CONFIG_DIR
    fallback = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "AudioBalancer")
    for cand in (app_dir(), fallback):
        # 探测文件必须每个进程一个名字：核心和界面几乎同时启动，共用一个
        # ".write_test" 时后到者会先删掉前者刚建的文件 —— 前者 os.remove 抛
        # FileNotFoundError，被判成「目录不可写」而回落到 %APPDATA%。
        # 结果就是两个进程指着两份不同的 config.json，界面改什么都没反应。
        probe = os.path.join(cand, ".write_test_%d_%s"
                             % (os.getpid(), os.urandom(3).hex()))
        try:
            os.makedirs(cand, exist_ok=True)
            with open(probe, "w") as f:
                f.write("1")
        except Exception:
            continue
        try:
            os.remove(probe)
        except OSError:
            pass            # 删不掉不代表写不进去，留着也无害
        _CONFIG_DIR = cand
        return cand
    _CONFIG_DIR = app_dir()      # 都不可写：维持原路径，让上层照常报到日志
    return _CONFIG_DIR


# ---------------------------------------------------------------------------
# 独立运行（independent）下的「会话隔离」（v1.12.0）
#
# 产品语义：independent = 本机会话与远程桌面会话各跑一套、互不干扰。
# 所以状态 / 配置 / 静音记录都要按会话分开，否则两侧核心会互相覆盖：
# 实测过同一份 .audiobalancer_status.json 被两个会话的核心交替写入（健康态 ↔
# 「找不到 CABLE」错误态乱跳）、日志互插。
#
# 隔离规则：只有在 session_policy=independent 且「不是本机会话（非活动控制台
# 会话）」时才加 `.session<N>` 后缀；本机会话继续用原文件名（兼容现有配置与
# 所有既有路径假设）。session_policy 是全局开关：始终读主 config.json。
# ---------------------------------------------------------------------------

def _session_pair():
    """(当前进程会话 ID, 活动控制台会话 ID)；查询失败给 (-1, -1)。"""
    try:
        k32 = ctypes.windll.kernel32
        sid = ctypes.c_ulong(0xFFFFFFFF)
        ok = k32.ProcessIdToSessionId(k32.GetCurrentProcessId(), ctypes.byref(sid))
        con = int(k32.WTSGetActiveConsoleSessionId())
        return (int(sid.value) if ok else -1), con
    except Exception:
        return -1, -1


def _base_config_path():
    return os.path.join(config_dir(), "config.json")


def policy_value_raw():
    """全局 session_policy（永远读主 config.json，不读会话私有配置）。"""
    try:
        with open(_base_config_path(), "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if isinstance(data, dict):
            v = data.get("session_policy")
            if v in ("local_primary", "independent"):
                return v
    except Exception:
        pass
    return "local_primary"


def session_suffix():
    """independent 模式下非本机会话的文件名后缀（如 '.session2'）；否则 ''。"""
    sid, con = _session_pair()
    if sid <= 0 or sid == con:
        return ""
    if policy_value_raw() != "independent":
        return ""
    return ".session%d" % sid


def scoped_config_path():
    suf = session_suffix()
    if not suf:
        return _base_config_path()
    return os.path.join(config_dir(), "config" + suf + ".json")


def scoped_artifact_path(name):
    """状态/静音记录等落盘文件：独立模式非本机会话加 '.sessionN' 后缀隔离。"""
    suf = session_suffix()
    if not suf:
        return os.path.join(config_dir(), name)
    root, ext = os.path.splitext(name)
    return os.path.join(config_dir(), root + suf + ext)


@contextlib.contextmanager
def _file_lock(path, timeout=2.0):
    """给配置文件加一个跨进程独占锁（拿不到也继续，宁可竞争也别丢改动）。

    为什么要单独一个 .lock 文件：config.json 本身每次都是「写临时文件 + 原子替换」，
    文件句柄会被换成新的，锁在它身上等于没锁。
    """
    f = None
    try:
        f = open(path, "a+b")
    except Exception:
        yield
        return
    locked = False
    try:
        deadline = time.time() + max(0.0, float(timeout))
        while True:
            try:
                if _msvcrt is not None:
                    f.seek(0)
                    _msvcrt.locking(f.fileno(), _msvcrt.LK_NBLCK, 1)
                elif _fcntl is not None:
                    _fcntl.flock(f.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.time() >= deadline:
                    break
                time.sleep(0.01)
        yield
    finally:
        if locked:
            try:
                if _msvcrt is not None:
                    f.seek(0)
                    _msvcrt.locking(f.fileno(), _msvcrt.LK_UNLCK, 1)
                elif _fcntl is not None:
                    _fcntl.flock(f.fileno(), _fcntl.LOCK_UN)
            except Exception:
                pass
        try:
            f.close()
        except Exception:
            pass


# ---- 配置自动轮换备份（v1.14.18）----
BACKUP_COUNT = 3


def _rotate_backups(path):
    """保存前把旧配置轮转进 .bak1（最新）→ .bak2 → .bak3，丢最旧的。"""
    try:
        import shutil
        for i in range(BACKUP_COUNT, 0, -1):
            src = path if i == 1 else "%s.bak%d" % (path, i - 1)
            dst = "%s.bak%d" % (path, i)
            if os.path.exists(src):
                if i == BACKUP_COUNT and os.path.exists(dst):
                    try:
                        os.unlink(dst)
                    except OSError:
                        pass
                shutil.copy2(src, dst)
    except Exception:
        pass        # 备份失败不能挡住正常保存


def backup_paths(path):
    """现有备份文件列表（新 → 旧）。"""
    out = []
    for i in range(1, BACKUP_COUNT + 1):
        p = "%s.bak%d" % (path, i)
        if os.path.exists(p):
            out.append(p)
    return out


def restore_backup(path, index=1):
    """把 .bakN 恢复成配置文件（先 quarantined 现有文件由调用方决定）。

    成功返回 True；备份不存在 / 读不动返回 False。
    """
    src = "%s.bak%d" % (path, index)
    if not os.path.exists(src):
        return False
    try:
        with open(src, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return False
        import shutil
        shutil.copy2(src, path)
        return True
    except Exception:
        return False


class Config:
    def __init__(self, path=None, autosave_delay=0.4):
        # 会话隔离（v1.12.0）：independent 下非本机会话用自己的 config.sessionN.json。
        # 第一次启动时从主 config.json 播种一份（之后两侧互不影响）。
        self._scoped = False
        if path is None:
            suf = session_suffix()
            if suf:
                p = os.path.join(config_dir(), "config" + suf + ".json")
                self._scoped = True
                if not os.path.exists(p):
                    try:
                        with open(_base_config_path(), "r", encoding="utf-8-sig") as f:
                            raw = f.read()
                        tmp = p + ".seed.tmp"
                        with open(tmp, "w", encoding="utf-8") as f:
                            f.write(raw)
                        os.replace(tmp, p)
                    except Exception:
                        pass
                path = p
            else:
                path = _base_config_path()
        else:
            try:
                self._scoped = bool(re.match(r"^config\.session\d+\.json$",
                                             os.path.basename(str(path))))
            except Exception:
                self._scoped = False
        self.path = path
        self.save_error = None
        self.load_error = None
        self.saved_at = 0.0
        self._data = copy.deepcopy(DEFAULTS)
        self._lock = threading.RLock()
        self._version = 0
        self._timer = None
        self._dirty = False
        self._dirty_keys = set()      # 这次没落盘的键：保存时只把这些合并进磁盘
        # 每个脏键「变脏之前」的值。只合并自己改过的键还不够：
        # 核心进程在 t=0 把 output_device 写回自动选中的 A（0.4 秒后才落盘），
        # 用户在 t=0.2 在界面里选了 B 并已写盘 —— t=0.4 核心落盘时，
        # 它的脏键 output_device 还是 A，于是把用户刚选的 B 盖掉。
        # 落盘时拿「基线」和磁盘比：磁盘上的值已经不等于基线，说明别的进程
        # 在这之后改过，此时以磁盘为准，绝不覆盖。
        self._dirty_base = {}
        # 用户当面改的键：落盘时无条件覆盖磁盘（见 set(force=True)）
        self._forced = set()
        self._delay = float(autosave_delay)
        self.load()

    def load(self):
        """从磁盘重读。返回是否真的读到了不一样的值（界面用它决定要不要重绘）。"""
        changed = False
        try:
            # utf-8-sig：别人（编辑器 / PowerShell）保存时可能带 BOM，
            # 用 utf-8 读会直接抛异常 → 整个配置静默失效，绝不能这样。
            with open(self.path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.load_error = None
                # 会话私有配置（independent 下的远程会话）不保存 session_policy：
                # 这个开关是全局的，始终以主 config.json 为准（否则两个会话各改各的
                # 策略，谁都不知道该听谁的）。
                if self._scoped:
                    data = dict(data)
                    data["session_policy"] = policy_value_raw()
                with self._lock:
                    # 老配置升级：打开过「在远程桌面中接管」(rdp_takeover=True) 的用户
                    # 升级后默认就是「独立模式」——否则新默认「本机优先」会突然剥夺他们
                    # 在远程桌面里接管声音的能力（行为突变比 bug 更让人困惑）。
                    if data.get("rdp_takeover") is True and "session_policy" not in data:
                        self._data["session_policy"] = "independent"
                        self._dirty_keys.add("session_policy")
                        self._forced.add("session_policy")
                    # 程序音效校验需要知道当前配置里有哪些自定义 EQ 预设（v1.14.16）。
                    # 先按「本进程有没有改过该键」算好，避免受 JSON 键顺序影响。
                    try:
                        if "eq_custom_presets" in self._dirty_keys:
                            _cp_src = self._data.get("eq_custom_presets")
                        else:
                            _cp_src = _coerce(DEFAULTS["eq_custom_presets"],
                                              data.get("eq_custom_presets"))
                        _cp_for_fx = (_norm_custom_presets(_cp_src)
                                      if _cp_src is not None else {})
                    except Exception:
                        _cp_for_fx = {}
                    for k, v in data.items():
                        if k not in DEFAULTS:
                            continue
                        if k == "session_policy":
                            # 合法取值校验走专门函数（字符串枚举型，_coerce 只能查类型）
                            raw = v
                            v = session_policy_value(v)
                            if v != raw:
                                self.load_error = ("配置项 session_policy 非法（%r），"
                                                   "已改用默认值" % str(raw)[:40])
                                self._dirty_keys.add(k)
                                self._forced.add(k)
                            if self._data.get(k) != v:
                                self._data[k] = v
                                changed = True
                            continue
                        if k in self._dirty_keys:
                            # 本进程有还没落盘的改动：以内存为准。
                            # 否则设备守护刚把 output_device 改好，界面又写了一次配置，
                            # 热重载会把这边的改动盖回磁盘上的旧值。
                            continue
                        v = _coerce(DEFAULTS[k], v)
                        if v is None:
                            # 类型不对（含 NaN/Infinity 字面量）就保留默认值，
                            # 并记下来让界面提示。
                            self.load_error = "配置项 %s 的类型不对，已改用默认值" % k
                            # 标脏：下次保存把磁盘上的坏值清掉。只清内存不够 ——
                            # save() 以磁盘快照为底合并，坏键不在 dirty 键里就会
                            # 原样写回，NaN 残留成别的工具读不了的非法 JSON。
                            # 必须同时进 _forced：磁盘上的值是坏的，基线比对会把
                            # 内存修正值误判成「别人改过」而保留 NaN（无条件覆盖）。
                            self._dirty_keys.add(k)
                            self._forced.add(k)
                            continue
                        if k == "window_size" and not window_size_ok(v):
                            self.load_error = ("配置项 window_size 不是合法尺寸（%r），"
                                               "已改用默认值" % v)
                            self._dirty_keys.add(k)
                            self._forced.add(k)
                            continue
                        if k == "eq_gains":
                            raw = v
                            v = _norm_eq_gains(v)
                            if v != raw:      # 规整掉 NaN/越界后与原值不同 → 落盘修正
                                self._dirty_keys.add(k)
                                self._forced.add(k)
                        elif k == "eq_custom_presets":
                            raw = v
                            v = _norm_custom_presets(v)
                            if v != raw:      # 丢弃坏条目 / 重名条目后落盘修正
                                self._dirty_keys.add(k)
                                self._forced.add(k)
                        elif k == "output_volume":
                            # 输出设备音量设定值：越界/写坏夹回 0.02..1.0 并落盘修正
                            raw = v
                            v = max(OUTPUT_VOL_MIN, min(OUTPUT_VOL_MAX, float(v)))
                            if v != raw:
                                self._dirty_keys.add(k)
                                self._forced.add(k)
                        elif k == "program_boost_map":
                            raw = v
                            v = _norm_boost_map(v)
                            if v != raw:
                                self._dirty_keys.add(k)
                                self._forced.add(k)
                        elif k == "program_effect_map":
                            raw = v
                            v = _norm_effect_map(v, _cp_for_fx)
                            if v != raw:
                                self._dirty_keys.add(k)
                                self._forced.add(k)
                        elif k == "mute_note_map":
                            # 这个键从 v1.8.5 起就存在：老用户磁盘上已有自己的
                            # 备注表，直接替换默认值会让新增的中文名永远看不到。
                            # 合并：磁盘上已有的键（含手写成空串的清空意图）优先，
                            # 没写过的键用新版默认补齐。合并结果落盘后即为升级。
                            raw = v
                            merged = dict(DEFAULTS[k])
                            for nk, nv in v.items():
                                if isinstance(nv, str):
                                    merged[str(nk or "").strip().lower()] = nv
                            v = merged
                            if v != raw:
                                self._dirty_keys.add(k)
                                self._forced.add(k)
                        if self._data.get(k) != v:
                            self._data[k] = v
                            changed = True
                    if changed:
                        self._version += 1
            else:
                # 顶层不是对象（[] / "text" / null / 42）：手工编辑写坏，
                # 或者同步/备份软件把文件截断成了别的 JSON 片段。
                # 以前这里静默全用默认值 —— 用户只看到「所有设置莫名重置」，
                # 日志里一条线索都没有，原文件也会在下次保存时被整份覆盖。
                self.load_error = ("配置文件顶层不是对象（%s），已全部改用默认值"
                                   % type(data).__name__)
                self._quarantine()
        except FileNotFoundError:
            pass
        except Exception as exc:
            self.load_error = str(exc)
            # 文件被写坏（手工编辑少了逗号、磁盘/同步软件截断）时默认值会顶上来，
            # 下一次保存就会用默认值把原文件整份覆盖 —— 先原样留一份，用户还有救。
            self._quarantine()
            self.save_error = "配置文件读取失败（已用默认值）：%s" % exc
        return changed

    def _quarantine(self):
        """把读不动的配置文件原样复制一份（每个实例只做一次）。"""
        if getattr(self, "_quarantined", False):
            return None
        self._quarantined = True
        try:
            if not os.path.exists(self.path):
                return None
            import shutil
            dst = "%s.corrupt-%s.bak" % (self.path, time.strftime("%Y%m%d-%H%M%S"))
            shutil.copy2(self.path, dst)
            return dst
        except Exception:
            return None

    def save(self):
        with self._lock:
            data = copy.deepcopy(self._data)
            keys = set(self._dirty_keys)
            base = dict(self._dirty_base)
            forced = set(self._forced)
            ver = self._version
        exists = os.path.exists(self.path)
        # 没有改动就不用写盘：核心进程退出时曾用自己启动时读到的旧快照整份写回，
        # 把界面运行中改好的目标响度/增益/静音名单覆盖回旧值 —— 听感就是
        # 「运行中调好的，重启后又变了」。没脏键一律不写。
        if exists and not keys:
            return True
        conflicts = set()       # 磁盘上已被别的进程改过、这次不覆盖的键
        # 跨进程锁包住「读盘 → 合并 → 替换」整个过程：两个进程同时保存时，
        # 谁先读到旧文件、谁后替换，决定了另一边会不会被覆盖。
        with _file_lock(self.path + ".lock"):
            # 核心进程（设备守护）和界面进程各持一份完整快照。以前谁后写谁整份覆盖：
            # 守护刚把 output_device 改成新耳机，界面关窗时用旧快照又改回去了。
            # 现在只把自己改动过的键合并进磁盘上的最新内容，其余键以磁盘为准。
            if keys and exists:
                try:
                    with open(self.path, "r", encoding="utf-8-sig") as f:
                        disk = json.load(f)
                    if isinstance(disk, dict):
                        before = dict(disk)      # 合并之前磁盘上的原样
                        for k in keys:
                            if k not in data:
                                continue
                            if (k in base and k in disk and disk[k] != base[k]
                                    and k not in forced):
                                # 别人在这之后写过这个键：以磁盘（更新的意图）为准
                                conflicts.add(k)
                                data[k] = disk[k]
                                continue
                            disk[k] = data[k]
                        # 名字和端点 ID 是一对：名字被判成「别人改过」时，
                        # ID 也必须跟着以磁盘为准。否则会出现「名字是 B、
                        # ID 还是 A」的错配 —— 下次 B 一时枚举不到，就会顺着
                        # ID 兜底跳回 A，用户看到的是「设备自己跳回去了」。
                        for nk, ik in (("output_device", "output_device_id"),
                                       ("input_device", "input_device_id")):
                            if (nk in conflicts and ik in keys
                                    and ik not in forced):
                                conflicts.add(ik)
                                if ik in before:
                                    disk[ik] = before[ik]
                        # 只清理「这一版明确删掉的键」，不能把所有未知键都删掉：
                        # 双进程 + 升级期间很容易出现「旧核心 + 新界面」共存，
                        # 旧进程一落盘就把新版写的新键全删了（实测 brand_new_key
                        # 在旧进程 set() 一次后即消失），下次新版启动看到的是被
                        # 削平的配置 —— 用户会以为刚设的东西全丢了。
                        # 白名单显式列出历史上真正废弃的键，其余未知键原样保留。
                        data = {k: v for k, v in disk.items()
                                if k not in _OBSOLETE_KEYS}
                except Exception:
                    pass
            tmp = None
            try:
                folder = os.path.dirname(self.path) or "."
                fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                if os.path.exists(self.path):
                    _rotate_backups(self.path)
                os.replace(tmp, self.path)
                tmp = None
                with self._lock:
                    # 写盘期间别的线程又 set() 过（版本变了）：内存里是更新的
                    # 用户意图，绝不能用刚写出去的磁盘快照覆盖它，否则这次改动
                    # 就被静默吞掉（界面选的设备/参数「自己跳回去」且再也不生效）。
                    # 磁盘文件仍是这次写出的快照，下一轮 save 会把新改动写出去。
                    if self._version == ver:
                        # 冲突键：内存也改成磁盘上的值，否则下一次轮询又把它写回去，
                        # 用户就会看到设备「自己跳回来」。
                        for k in conflicts:
                            if self._dirty_base.get(k, _MISSING) == base.get(k, _MISSING):
                                if k in data and self._data.get(k) != data[k]:
                                    self._data[k] = data[k]
                                self._dirty_keys.discard(k)
                                self._dirty_base.pop(k, None)
                        self._dirty_keys.clear()
                        self._dirty_base.clear()
                        self._forced.clear()
                self.save_error = None
                self.saved_at = time.time()
                return True
            except Exception as exc:
                self.save_error = str(exc)
                return False
            finally:
                if tmp:
                    try:
                        os.unlink(tmp)
                    except Exception:
                        pass

    def get(self, key, default=None):
        with self._lock:
            return self._data.get(key, DEFAULTS.get(key, default))

    def _note_unknown(self, keys):
        """记下写进来的、DEFAULTS 里没有的键。

        这些键会被写进磁盘，但下次 load() 不认识就直接丢掉 —— 界面上看是
        「改了，重启又变回去」。典型原因是键名打错（loud_preset / loudness_preset）。
        不抛异常（热路径不能被一个拼写问题打断），但要留痕给自检脚本和日志抓。
        """
        bad = [k for k in keys if k not in DEFAULTS]
        if not bad:
            return
        unknown = getattr(self, "unknown_keys", None)
        if unknown is None:
            unknown = self.unknown_keys = set()
        unknown.update(bad)
        try:
            import logging
            logging.getLogger("audiobalancer.config").warning(
                "写入未定义的配置键：%s（重启后会丢失）", ", ".join(bad))
        except Exception:
            pass

    def set(self, key, value, force=False):
        """改一项：内存立即生效，磁盘写入合并到 0.4 秒后。

        force=True：这是用户当面点的（换设备、按"应用并重连"），落盘时
        无条件覆盖磁盘上的值。不加这个的话，用户刚选好 B，恰好碰上核心
        进程 0.2 秒前把自动选中的 C 写进磁盘 —— 基线比对会判定"磁盘更新"，
        把用户的选择丢掉，表现又是"选了新设备却还在用旧的"。
        """
        self._note_unknown((key,))
        with self._lock:
            if key not in self._dirty_base:
                # 记下「改之前」的值：落盘时用它判断磁盘是不是被别人抢先改了
                self._dirty_base[key] = self._data.get(key)
            if force:
                self._forced.add(key)
            self._data[key] = value
            self._dirty_keys.add(key)
            self._version += 1
        self._touch()

    def update(self, patch, force=False):
        self._note_unknown(tuple(patch))
        with self._lock:
            for k in patch:
                if k not in self._dirty_base:
                    self._dirty_base[k] = self._data.get(k)
                if force:
                    self._forced.add(k)
            self._data.update(patch)
            self._dirty_keys.update(patch)
            self._version += 1
        self._touch()

    def snapshot(self):
        with self._lock:
            return copy.deepcopy(self._data)

    def version(self):
        """配置版本号：热路径（音频每块）用它判断要不要重新取一次配置。

        每块都 deepcopy 一份配置在 100 块/秒时是纯粹的浪费；版本号没变就直接复用。
        """
        with self._lock:
            return self._version

    def view(self):
        """浅拷贝快照，给热路径用（比 deepcopy 便宜一个数量级）。

        引擎只读、不改里面的值；列表类配置（名单）它也不碰，浅拷贝足够安全。
        """
        with self._lock:
            return dict(self._data)

    # ---------- 自动保存 ----------
    def _touch(self):
        with self._lock:
            self._dirty = True
            if self._timer is not None:
                return
            t = threading.Timer(self._delay, self._flush)
            t.daemon = True
            self._timer = t
            t.start()

    def _flush(self):
        with self._lock:
            self._timer = None
            if not self._dirty:
                return
            ver = self._version
        ok = self.save()
        with self._lock:
            if ok and self._version == ver:
                # 只有"写盘期间没有新改动"才算干净；否则保留脏标记再写一次
                self._dirty = False
                return
            self._dirty = True
            if self._timer is None:
                t = threading.Timer(max(self._delay, 1.0), self._flush)
                t.daemon = True
                self._timer = t
                t.start()

    def save_now(self):
        """立即落盘（退出、点「立即保存」时用）。

        失败时必须保留脏标记：以前先清 dirty 再 save()，一次瞬时失败（文件被占用 /
        磁盘满）就让这次改动永久丢失，界面还显示「已保存」。
        """
        with self._lock:
            if self._timer is not None:
                try:
                    self._timer.cancel()
                except Exception:
                    pass
                self._timer = None
            ver = self._version
        ok = self.save()
        with self._lock:
            if ok and self._version == ver:
                self._dirty = False
            else:
                self._dirty = True
        return ok

    # ---------- 给界面看的状态 ----------
    @property
    def save_delay(self):
        return self._delay

    def is_dirty(self):
        """还有改动没落盘。界面右下角按钮靠它显示「保存中…/已保存」。"""
        with self._lock:
            return bool(self._dirty)
