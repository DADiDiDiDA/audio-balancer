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
check("没有增强时 take 返回 None", mgr.take(np.zeros((480, 2), np.float32)) is None)
check("没有目标时 has_targets 为 False", mgr.has_targets() is False)
mgr._caps[999] = {"pl": None, "scale": 1.5, "name": "foo", "hist": [],
                  "lag": 0, "sign": 0, "score": 0.0}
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
# v1.12.0 起增强不再静音原会话；但旧版（≤v1.11.1）可能留下静音账，升级后必须能还原
procloop._save_mute_state(c8, {"session-X": (4242, False), "session-Y": (5151, True)})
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

print("== 10) COM 生命周期：保活条目不能立刻回收 / _drop 异常也要清账 ==")
# (A) _prune_act_keep 只能在「回调完成 且 过了 TTL」之后回收。
#     以前一置位 done 就回收，但 done 只代表 GetResult 回调走完，Windows
#     还持着那套 handler/params，稍后销毁时才调 Release —— 条目已被 GC，
#     系统回头就是访问已释放内存：进程段错误，现场抓不到 Python 异常
#     （实测连续 3 轮启停采集器必崩）。
import time as _time
_keep_len = len(procloop._ACT_KEEP)
_now = _time.monotonic()


class _Ev:
    def __init__(self, on):
        self._on = on

    def is_set(self):
        return self._on


# 刚完成回调（TTL 内）：必须留着
procloop._ACT_KEEP[:] = [
    (None, None, None, None, None, None, None, None, _Ev(True), _now)]
procloop._prune_act_keep()
check("回调刚完成时保活条目不被回收（防 Windows 回头调已释放内存）",
      len(procloop._ACT_KEEP) == 1, len(procloop._ACT_KEEP))
# 完成回调且已过 TTL：可以回收
procloop._ACT_KEEP[:] = [
    (None, None, None, None, None, None, None, None, _Ev(True),
     _now - procloop._KEEP_TTL - 1)]
procloop._prune_act_keep()
check("完成回调且过了 TTL 才回收", len(procloop._ACT_KEEP) == 0,
      len(procloop._ACT_KEEP))
# 回调还没回来（done 未置位）：无论如何都要留着
procloop._ACT_KEEP[:] = [
    (None, None, None, None, None, None, None, None, _Ev(False),
     _now - procloop._KEEP_TTL - 999)]
procloop._prune_act_keep()
check("回调未返回的条目永不被回收", len(procloop._ACT_KEEP) == 1,
      len(procloop._ACT_KEEP))
# 硬上限仍在
procloop._ACT_KEEP[:] = [
    (None, None, None, None, None, None, None, None, _Ev(False), _now)
    for _ in range(procloop._MAX_KEEP + 7)]
procloop._prune_act_keep()
check("保活列表有硬上限（不会无界增长）",
      len(procloop._ACT_KEEP) == procloop._MAX_KEEP, len(procloop._ACT_KEEP))
procloop._ACT_KEEP[:] = [None] * 0
check("硬上限足够大（不频繁激活时不需要丢弃）", procloop._MAX_KEEP >= 128,
      procloop._MAX_KEEP)

print("== 11) 叠加式增强（v1.12.0）：对齐/极性/置信不足不叠加 ==")
import engine as _eng_mod


class _FakePl:
    """按预置序列输出副本块的假采集器（每块 (480,2) float32）。"""
    def __init__(self, blocks):
        self._blocks = list(blocks)
        self.error = ""
        self._thread = type("T", (), {"is_alive": lambda s: True})()

    def read(self, n):
        if self._blocks:
            return self._blocks.pop(0)
        return np.zeros((int(n), 2), np.float32)

    def stop(self, timeout=0.5):
        pass


rng = np.random.default_rng(1234)
p_blk = (rng.standard_normal((480, 2)) * 0.1).astype(np.float32)
# 实测：进程回环副本与主路径零延迟、极性相反（copy = -program）
mgrA = procloop.BoostManager(config_mod.Config(path=os.path.join(tmp, "cA.json")))
mgrA._caps[1] = {"pl": _FakePl([-p_blk] * 8), "scale": 1.5, "name": "x.exe",
                 "hist": type("D", (), {"append": lambda s, b: s.__dict__.setdefault("l", []).append(b),
                                        "__len__": lambda s: len(s.__dict__.get("l", [])),
                                        "__getitem__": lambda s, i: s.__dict__["l"][i]})(),
                 "lag": 0, "sign": 0, "score": 0.0}
# 用真正的 deque 承载历史
from collections import deque as _dq
mgrA._caps[1]["hist"] = _dq(maxlen=mgrA.HIST)
outs = []
for _ in range(4):
    outs.append(mgrA.take(p_blk))
last = outs[-1]
check("锁定极性/对齐后 take 返回 0.5×程序副本（1.5−1，反相副本被翻正）",
      last is not None and last.shape == (480, 2)
      and float(np.max(np.abs(last - 0.5 * p_blk))) < 1e-5,
      None if last is None else float(np.max(np.abs(last - 0.5 * p_blk))))
check("锁定后连续每块都是 0.5×程序副本（极性/对齐稳定）",
      all(o is not None and float(np.max(np.abs(o - 0.5 * p_blk))) < 1e-5 for o in outs),
      [None if o is None else round(float(np.max(np.abs(o - 0.5 * p_blk))), 6) for o in outs])

# 副本全零（程序没声音）→ 不叠加
mgrB = procloop.BoostManager(config_mod.Config(path=os.path.join(tmp, "cB.json")))
mgrB._caps[1] = {"pl": _FakePl([np.zeros((480, 2), np.float32)] * 6), "scale": 1.5,
                 "name": "x.exe", "hist": _dq(maxlen=mgrB.HIST),
                 "lag": 0, "sign": 0, "score": 0.0}
check("副本静音时不叠加", mgrB.take(p_blk) is None)

# 主混音与副本毫无相关（别的程序在响）：不叠加
mgrC = procloop.BoostManager(config_mod.Config(path=os.path.join(tmp, "cC.json")))
other = (rng.standard_normal((480, 2)) * 0.1).astype(np.float32)
mgrC._caps[1] = {"pl": _FakePl([other * 5] * 8), "scale": 1.5, "name": "x.exe",
                 "hist": _dq(maxlen=mgrC.HIST), "lag": 0, "sign": 0, "score": 0.0}
resC = [mgrC.take(p_blk) for _ in range(4)]
check("主/副本不相关（置信不足）→ 不叠加", all(r is None for r in resC), resC)

# H3：增强必须叠加在响度测量之后（源码顺序断言）
_src_eng = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "engine.py"),
                encoding="utf-8").read()
_i_lufs = _src_eng.index('state["lufs"] = float(meter.update(kw.process(x)))')
_i_take = _src_eng.index("extra = boost.take(main_ref)")
check("增强叠加在响度测量之后（AGC 看不到增强 → 不拉回）", _i_take > _i_lufs,
      (_i_lufs, _i_take))
check("叠加前副本经与主链同参数的 dc2/eq2 处理",
      _src_eng.index("dc2.process(e)") > _i_take and _src_eng.index("eq2.process(e)") > _i_take)

print()
print("通过 %d · 失败 %d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
