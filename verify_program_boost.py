# -*- coding: utf-8 -*-
"""程序增强回归：枪战音效预设 / 前台自动切 EQ / 进程级回环（v1.10.16）。

用法：python verify_program_boost.py
不依赖真实播放：进程回环只验证激活与读接口（自身流=静音）。
"""
import os
import sys
import tempfile
import time
import unittest.mock as mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import numpy as np  # noqa: E402

import config as config_mod  # noqa: E402
import presets  # noqa: E402
import procloop  # noqa: E402
from engine import Engine  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS  " + name)
    else:
        FAIL += 1
        print("  FAIL  " + name + (("  " + str(extra)) if extra else ""))


tmp = tempfile.mkdtemp(prefix="ab_boost_verify_")

print("== 1) 枪战音效预设 ==")
spec = presets.EQ_PRESET_MAP.get("枪战音效")
check("EQ 预设表里有「枪战音效」", spec is not None)
if spec:
    check("10 段增益", len(spec) == 10, len(spec))
    check("每段都在 ±12 dB 内", all(abs(v) <= 12.0 for v in spec), spec)
    check("抬中频（脚步声）且不抬高频刺耳段",
          spec[5] > 0 and spec[6] > 0 and spec[8] <= 0 and spec[9] < 0, spec)
check("说明里有「脚步」",
      any("脚步" in d for n, _s, d in presets.EQ_PRESETS if n == "枪战音效"))

print("== 2) 引擎：前台程序绑定音效时自动切 EQ ==")
cfg = config_mod.Config(path=os.path.join(tmp, "config.json"))
eng = Engine(cfg)
fg = {"name": ""}
eng.set_foreground_getter(lambda: fg["name"])
view = cfg.view()
g, en = eng._eq_targets(view)
check("无前台：用用户自己的 EQ",
      g == view.get("eq_gains") and en == bool(view.get("eq_enabled")))
fg["name"] = "valorant-win64-shipping.exe"
g, en = eng._eq_targets(view)
check("无畏契约在前台：套「枪战音效」且强制启用",
      g == spec and en is True, (g, en))
fg["name"] = "chrome.exe"
g, en = eng._eq_targets(view)
check("其它程序前台：恢复用户 EQ", g == view.get("eq_gains"))
v_off = dict(view)
v_off["eq_enabled"] = False
fg["name"] = "valorant-win64-shipping.exe"
_g, en = eng._eq_targets(v_off)
check("用户关了 EQ 也照样为前台的它开音效", en is True)
v_bad = dict(view)
v_bad["program_effect_map"] = {"valorant-win64-shipping.exe": "不存在"}
g, en = eng._eq_targets(v_bad)
check("配置写坏（未知音效名）回退用户 EQ", g == view.get("eq_gains"))
eng.set_foreground_getter(None)
g, en = eng._eq_targets(view)
check("未接前台来源时回退用户 EQ", g == view.get("eq_gains"))

print("== 3) 自动静音关掉时前台仍持续更新（程序音效依赖） ==")
import muter as M  # noqa: E402
_old = M.foreground_info
M.foreground_info = lambda: ("valorant-win64-shipping.exe", 999)
try:
    c3 = config_mod.Config(path=os.path.join(tmp, "c3.json"))
    c3.set("mute_enabled", False, force=True)
    mu = M.Muter(c3)
    mu.foreground = ""
    _now = time.time()
    mu._last_meter = _now
    mu._last_enum = _now
    mu.tick(_now)
    check("mute_enabled=False 也更新 foreground",
          mu.foreground == "valorant-win64-shipping.exe", mu.foreground)
finally:
    M.foreground_info = _old

print("== 4) 进程级回环（Application Loopback） ==")
check("本机支持进程回环", procloop.available())
pid = os.getpid()
check("find_pids 能找到自己",
      pid in procloop.find_pids(os.path.basename(sys.executable)))
check("tree_pids 含自己", pid in procloop.tree_pids(pid))
if procloop.available():
    pl = procloop.ProcessLoopback(pid)
    ok = pl.start(2.5)
    check("进程回环激活并启动（自身，静音流）", ok, pl.error)
    arr = pl.read(1600)
    check("read 返回 (frames,2) float32",
          arr.shape == (1600, 2) and arr.dtype == np.float32, (arr.shape, arr.dtype))
    pl.stop()
    check("stop() 不抛异常", True)

print("== 5) BoostManager 选择逻辑 ==")
c5 = config_mod.Config(path=os.path.join(tmp, "c5.json"))
c5.set("program_boost_map", {"foo.exe": 150, "bar.exe": 100, "baz.exe": "bad"}, force=True)
mgr = procloop.BoostManager(c5)
with mock.patch.object(procloop, "find_pids",
                       side_effect=lambda n: [111] if n == "foo.exe" else []):
    want = mgr._desired()
check("只算 >100% 的条目且倍率 1.5", want == {111: ("foo.exe", 1.5)}, want)
check("没有增强时 take 返回 None", mgr.take(1600) is None)
check("没有目标时 has_targets 为 False", mgr.has_targets() is False)
mgr._caps[999] = {"pl": None, "scale": 1.5, "name": "foo", "tree": {999}}
check("有目标时 has_targets 为 True", mgr.has_targets() is True)
mgr._caps.clear()

print("== 6) 会话静音按会话标识记原状态（同 pid 多会话） ==")


class _Vol:
    def __init__(self, muted):
        self.muted = bool(muted)

    def GetMute(self):
        return 1 if self.muted else 0

    def SetMute(self, v, _ctx=None):
        self.muted = bool(v)


class _Sess:
    def __init__(self, pid, key, muted):
        self.ProcessId = pid
        self.Process = None
        self.InstanceIdentifier = key
        self.DisplayName = key
        self.SimpleAudioVolume = _Vol(muted)


s1, s2 = _Sess(111, "session-A", True), _Sess(111, "session-B", False)
with mock.patch.object(procloop, "_iter_sessions", return_value=[s1, s2]):
    saved = procloop.mute_sessions([111])
    check("两个会话分别记录原静音值",
          len(saved) == 2 and sorted(rec[1] for rec in saved.values()) == [False, True],
          saved)
    procloop.restore_sessions(saved)
    check("原本静音的仍静音", s1.SimpleAudioVolume.muted is True)
    check("原本未静音的被还原", s2.SimpleAudioVolume.muted is False)

s3 = _Sess(111, "session-recreated", True)
with mock.patch.object(procloop, "_iter_sessions", return_value=[s3]):
    procloop.restore_sessions({"session-A": (111, True), "session-B": (111, False)})
    check("会话标识变了按 pid 兜底还原",
          s3.SimpleAudioVolume.muted is False)
s4 = _Sess(111, "session-recreated", True)
with mock.patch.object(procloop, "_iter_sessions", return_value=[s4]):
    procloop.restore_sessions({"a": (111, True), "b": (111, True)})
    check("原来全部静音的兜底仍保持静音", s4.SimpleAudioVolume.muted is True)

print("== 7) 激活保活对象回收 ==")
check("激活后 _ACT_KEEP 不留已完成条目",
      len(procloop._ACT_KEEP) <= 1, len(procloop._ACT_KEEP))

print("== 8) 崩溃恢复：静音状态落盘 / 启动还原 ==")
c8 = config_mod.Config(path=os.path.join(tmp, "c8.json"))
c8.set("program_boost_map", {"self.exe": 150}, force=True)
mgr8 = procloop.BoostManager(c8)
mgr8._muted["session-X"] = (4242, False)   # 我们静音的
mgr8._muted["session-Y"] = (5151, True)    # 用户原本就静音的
mgr8._persist()
state8 = procloop._load_mute_state(c8)
check("只把「我们静音的」写进恢复记录",
      set(state8) == {"session-X"} and state8["session-X"] == (4242, False), state8)
s8 = _Sess(4242, "session-X", True)
with mock.patch.object(procloop, "_iter_sessions", return_value=[s8]):
    n8 = procloop.restore_leftover_mutes(c8)
check("启动还原遗留静音", n8 == 1 and s8.SimpleAudioVolume.muted is False)
check("还原后状态文件被清掉", procloop._load_mute_state(c8) == {})
# 自身与父进程（PyInstaller bootloader）不能被当成增强目标
_self = os.path.basename(sys.executable)
with mock.patch.object(procloop, "find_pids",
                       side_effect=lambda n: [os.getpid(), os.getppid(), 999]
                       if n == _self.lower() else []):
    c8.set("program_boost_map", {_self: 150}, force=True)
    check("自身与 bootloader 父进程被跳过",
          procloop.BoostManager(c8)._desired() == {999: (_self.lower(), 1.5)})

# 链路停止/暂停/异常后 boosting 状态必须清空（boost 线程已 stop，界面不能还显示"正在增强"）
_e = Engine.__new__(Engine)
_e.status = {"running": True, "boosting": ["valorant.exe"]}
_e.on_status = None
_e._publish(running=False)
check("running=False 时清空 boosting", _e.status["boosting"] == [], _e.status)
_e.status["boosting"] = ["a.exe"]
_e._publish(running=False, boosting=["b.exe"])
check("显式 boosting 不被覆盖", _e.status["boosting"] == ["b.exe"], _e.status)
_e._publish(running=True)
check("running=True 不改 boosting", _e.status["boosting"] == ["b.exe"], _e.status)

print("\n== 9) 采集线程死亡后 _sync 自动重建 ==")
_dead_pl = procloop.ProcessLoopback(1, 48000, 2)     # 从未 start：线程为 None = 死亡
c9 = config_mod.Config(path=os.path.join(tmp, "c9.json"))
mgr9 = procloop.BoostManager(c9)
mgr9._caps[12345] = {"pl": _dead_pl, "scale": 1.5, "name": "x.exe", "tree": [12345]}
check("_capture_dead 识别死线程", mgr9._capture_dead(_dead_pl))
_live = procloop.ProcessLoopback(1, 48000, 2)
import threading as _th
_live._thread = _th.Thread(target=lambda: _th.Event().wait(2), daemon=True)
_live._thread.start()
check("_capture_dead 不误判活线程", not mgr9._capture_dead(_live))
_live._thread.join(1.0)
# fake pid 的激活可能成功（采到静音）也可能失败，核心断言：死条目必须先被 drop、
# 再被新条目替换（新的 pl 对象），绝不能继续用死采集器
with mock.patch.object(mgr9, "_desired", return_value={12345: ("x.exe", 1.5)}):
    mgr9._sync()
ent9 = mgr9._caps.get(12345)
check("死采集条目被 drop 后重建（换成新采集器）",
      ent9 is not None and ent9["pl"] is not _dead_pl
      and mgr9._capture_dead(ent9["pl"]) is False,
      "ent=%s" % ("新对象" if ent9 and ent9["pl"] is not _dead_pl else ent9))

print()
print("通过 %d · 失败 %d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
