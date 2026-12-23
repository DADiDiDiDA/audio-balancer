# -*- coding: utf-8 -*-
"""v1.8.9 回归：换输出设备真的会换 + 配置跨进程锁 + 还原不丢记录。

用法：python verify_device_switch.py
不启动引擎、不写真实配置、不改注册表（会建一个临时 Tk 窗口）。
"""
import json
import os
import queue
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import theme  # noqa: E402

theme.set_dpi_aware()

import muter as M  # noqa: E402
from config import Config  # noqa: E402

PASS, FAIL = 0, 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS  " + name)
    else:
        FAIL += 1
        print("  FAIL  " + name + ("  " + str(extra) if extra else ""))


TMP = tempfile.mkdtemp(prefix="ab_dev_")


def new_cfg(name="config.json", data=None):
    p = os.path.join(TMP, name)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data or {}, f)
    return Config(path=p)


print("== 1) 配置跨进程锁：两个实例并发保存不互相覆盖 ==")
p = os.path.join(TMP, "shared.json")
with open(p, "w", encoding="utf-8") as f:
    json.dump({"target_lufs": -18.0, "output_device": ""}, f)
a, b = Config(path=p), Config(path=p)
errs = []


def worker(cfg, key, val, n):
    for i in range(n):
        cfg.set(key, val(i))
        if not cfg.save():
            errs.append(cfg.save_error)


t1 = threading.Thread(target=worker, args=(a, "target_lufs", lambda i: -30.0 + i, 40))
t2 = threading.Thread(target=worker, args=(b, "output_device", lambda i: "设备%d" % i, 40))
t1.start()
t2.start()
t1.join()
t2.join()
disk = json.load(open(p, encoding="utf-8"))
check("两个键都在（没有整份覆盖）", "target_lufs" in disk and "output_device" in disk, disk)
check("两边最后写的值都落盘了",
      disk["target_lufs"] == -30.0 + 39 and disk["output_device"] == "设备39", disk)
check("保存过程没有报错", not errs, errs[:2])
check("锁文件建在配置旁边", os.path.exists(p + ".lock"), os.listdir(TMP))


print("== 2) 名单里删掉 + 重启后，靠 mute_state.json 还原 ==")


class FakeProc:
    def __init__(self, name):
        self._name = name

    def name(self):
        return self._name


class FakeVol:
    def __init__(self, v):
        self.v = float(v)

    def GetMasterVolume(self):
        return self.v

    def SetMasterVolume(self, v, ctx=None):
        self.v = float(v)


class FakeSess:
    def __init__(self, ident, pid, vol, name=None, break_set=False):
        self.InstanceIdentifier = ident
        self.ProcessId = pid
        self.DisplayName = ident
        self.SimpleAudioVolume = FakeVol(vol)
        self.Process = FakeProc(name or ident)
        self.break_set = break_set

    def __getattribute__(self, item):
        return object.__getattribute__(self, item)


cfg2 = new_cfg("mute.json", {"mute_games": []})
state = os.path.join(TMP, "mute_state.json")
with open(state, "w", encoding="utf-8") as f:
    json.dump({"volumes": {"game.exe": 0.42}}, f)
mt = M.Muter(cfg2)
M.foreground_info = lambda: ("", 0)
M._pid_alive = lambda pid: True            # 测试里的 pid 是编的，别被「进程已退出」清掉
s = FakeSess("game.exe", 4321, 0.0)
mt._sessions = [s]
mt._last_enum = time.time()                # 别在 tick 里重新枚举，覆盖掉注入的会话
mt.tick(time.time())
check("不在名单里也会用记录的音量还原（删名单后不再永久静音）",
      abs(s.SimpleAudioVolume.v - 0.42) < 0.02, s.SimpleAudioVolume.v)


print("== 3) restore 只丢还原成功的记录 ==")
cfg3 = new_cfg("mute3.json", {"mute_games": []})
mt3 = M.Muter(cfg3)
ok_s = FakeSess("ok.exe", 5001, 0.0)
bad_s = FakeSess("bad.exe", 5002, 0.0)


def boom(v, ctx=None):
    raise RuntimeError("RPC_E_WRONG_THREAD")


bad_s.SimpleAudioVolume.SetMasterVolume = boom
mt3._sessions = [ok_s, bad_s]
mt3._orig = {"ok.exe": (0.8, 5001, "ok.exe"), "bad.exe": (0.6, 5002, "bad.exe")}
mt3._vol = {"ok.exe": 0.0, "bad.exe": 0.0}
mt3.restore()
check("成功的还原了", abs(ok_s.SimpleAudioVolume.v - 0.8) < 1e-6, ok_s.SimpleAudioVolume.v)
check("失败的记录留着等下一轮", "bad.exe" in mt3._orig, list(mt3._orig))
check("成功的记录清掉了", "ok.exe" not in mt3._orig, list(mt3._orig))


print("== 4) 找不到所选输出设备 → 有明确提示，而不是默默用别的 ==")
import engine as E  # noqa: E402

cfg4 = new_cfg("dev.json", {})
eng = E.Engine(cfg4)


class Spk:
    def __init__(self, name):
        self.name = name


class FakeSC:
    def all_speakers(self):
        return [Spk("扬声器 (Realtek(R) Audio)"), Spk("耳机 (2- Realtek(R) Audio)")]


E.sc = FakeSC()
eng._healthy_names = lambda: set()
cfg4.set("output_device", "耳机 (QCY H3S)")
got = eng._pick_output(cfg4)
check("回退到某个可用设备（不至于没声音）",
      got.name in ("扬声器 (Realtek(R) Audio)", "耳机 (2- Realtek(R) Audio)"), got.name)
check("状态里带「找不到所选设备」提示",
      "QCY" in (eng.status.get("device_warning") or ""), eng.status.get("device_warning"))
cfg4.set("output_device", "耳机 (2- Realtek(R) Audio)")
got = eng._pick_output(cfg4)
check("选中的设备能精确匹配", got.name == "耳机 (2- Realtek(R) Audio)", got.name)
check("精确匹配后提示清掉", not eng.status.get("device_warning"),
      eng.status.get("device_warning"))
cfg4.set("output_device", "realtek(r) audio")
got = eng._pick_output(cfg4)
check("名称大小写/空格不影响匹配", got.name == "扬声器 (Realtek(R) Audio)", got.name)


print("== 5) 界面：选了设备不会被 220ms 的配置轮询改回去 ==")
import tkinter as tk  # noqa: E402
import autostart  # noqa: E402
import gui as G  # noqa: E402

autostart.is_enabled = lambda: False
autostart.set_enabled = lambda v: None


class FakeEngine:
    def __init__(self):
        self.status = {"inputs": ["CABLE In 16ch (VB-Audio Virtual Cable)"],
                       "outputs": ["耳机 (2- Realtek(R) Audio)",
                                   "扬声器 (QCY H3S)"],
                       "output": "耳机 (2- Realtek(R) Audio)"}

    def list_inputs(self):
        return list(self.status["inputs"])

    def list_outputs(self):
        return list(self.status["outputs"])

    def request_reload(self):
        pass

    def start(self):
        pass

    def stop(self):
        pass


class FakeMuter:
    in_game = False
    foreground = ""
    controlled = 0
    muted = []

    def restore(self):
        pass


class FakeGuard:
    def status(self):
        return {}

    def stop(self):
        pass


cfg5 = new_cfg("ui.json", {"output_device": "耳机 (2- Realtek(R) Audio)"})
root = tk.Tk()
root.geometry("940x790+0+0")
app = G.AppWindow(root, cfg5, FakeEngine(), FakeMuter(), queue.Queue(),
                  guard=FakeGuard())
root.update()

app.page = "device"
app.render()
root.update()

app.var_output.set("扬声器 (QCY H3S)")
app._follow_config()
check("轮询不会把用户刚选的设备改回旧值",
      app.var_output.get() == "扬声器 (QCY H3S)", app.var_output.get())

sent = []
G.ipc.set_event = lambda name: sent.append(name) or True
app._apply_device()
check("应用后写进配置", cfg5.get("output_device") == "扬声器 (QCY H3S)",
      cfg5.get("output_device"))
check("应用后立刻落盘（不必等 0.4 秒）",
      json.load(open(cfg5.path, encoding="utf-8"))["output_device"]
      == "扬声器 (QCY H3S)", json.load(open(cfg5.path, encoding="utf-8"))["output_device"])
check("应用后通知核心立刻重连", any("Reload" in str(x) for x in sent), sent)
app._follow_config()
check("应用后轮询也不再动它", app.var_output.get() == "扬声器 (QCY H3S)",
      app.var_output.get())

# 外部（设备守护 / 托盘）改了配置 → 界面要跟着变
cfg5.set("output_device", "耳机 (2- Realtek(R) Audio)")
app._follow_config()
check("外部改了设备，界面跟着换",
      app.var_output.get() == "耳机 (2- Realtek(R) Audio)", app.var_output.get())


print("== 6) 外观：可以手动固定深/浅 ==")
app._on_ui_theme(1)                      # 浅色
root.update()
check("选浅色后配置记住了", cfg5.get("ui_theme") == "light", cfg5.get("ui_theme"))
check("选浅色后界面真的变浅", app.dark is False and app.pal is theme.LIGHT, app.dark)
app._on_ui_theme(0)                      # 跟随系统
root.update()
check("跟随系统时按系统取值", app.dark == theme.system_dark(), app.dark)
check("配置回到 auto", cfg5.get("ui_theme") == "auto", cfg5.get("ui_theme"))

print("== 7) 读不到系统外观时沿用上一次，不闪成深色 ==")
v0 = theme.system_dark()
real_winreg = sys.modules.get("winreg")


class BadWinreg:
    HKEY_CURRENT_USER = 0

    def OpenKey(self, *a):
        raise OSError("boom")


sys.modules["winreg"] = BadWinreg()
check("异常时保持上一次的值", theme.system_dark() == v0, theme.system_dark())
if real_winreg is not None:
    sys.modules["winreg"] = real_winreg


print("== 9) 没配过输入设备时，优先监听「系统默认输出」那个端点 ==")


class FakeMIC:
    def __init__(self, name, loop=True):
        self.name = name
        self.isloopback = loop


class FakeSC2:
    def __init__(self, speakers, mics):
        self._sp = speakers
        self._mi = mics

    def all_speakers(self):
        return [Spk(n) for n in self._sp]

    def all_microphones(self, include_loopback=True):
        return [FakeMIC(n) for n in self._mi]


import device_guard as DG  # noqa: E402

two_ends = ["CABLE Input (VB-Audio Virtual Cable)",
            "CABLE In 16ch (VB-Audio Virtual Cable)"]
cfg6 = new_cfg("dev2.json", {})
eng2 = E.Engine(cfg6)
E.sc = FakeSC2(two_ends, two_ends)
eng2._healthy_names = lambda: set()
DG.current_default = lambda: ("{id}", "CABLE In 16ch (VB-Audio Virtual Cable)")
got = eng2._pick_input(cfg6)
check("空配置跟随系统默认端点（16ch），不会监听到另一个空端点",
      got.name == "CABLE In 16ch (VB-Audio Virtual Cable)", got.name)
cfg6.set("input_device", "cable input (vb-audio virtual cable)")
got = eng2._pick_input(cfg6)
check("配置值大小写不同也能精确匹配",
      got.name == "CABLE Input (VB-Audio Virtual Cable)", got.name)

print("== 10) 回环查找容忍空格/大小写（驱动改名不再变哑巴） ==")
dev = Spk("CABLE In 16ch (VB-Audio Virtual Cable)")
E.sc = FakeSC2([], ["cable in 16ch (vb-audio virtual cable) "])
check("名字只差空格/大小写也能找到回环", E.find_loopback(dev) is not None)
E.sc = FakeSC2([], ["CABLE Input (VB-Audio Virtual Cable)"])
check("确实没有对应回环时返回 None", E.find_loopback(dev) is None)

print("== 11) 配置被写坏：留一份原件 + 用默认值 ==")
bad_path = os.path.join(TMP, "broken.json")
with open(bad_path, "w", encoding="utf-8") as f:
    f.write('{"target_lufs": -18.0, "enabled": tru')
bad = Config(path=bad_path)
check("读坏了会记下错误", bool(bad.load_error), bad.load_error)
check("坏文件被原样备份", any(n.startswith("broken.json.corrupt-")
                              for n in os.listdir(TMP)), os.listdir(TMP))
check("其余配置用默认值顶上", bad.get("target_lufs") == -18.0, bad.get("target_lufs"))

print("== 12) 首次压低某个程序时立刻写 mute_state.json ==")
cfg7 = new_cfg("mute7.json", {"mute_games": []})
mt7 = M.Muter(cfg7)
mt7._last_save = time.time()          # 刚写过盘（5 秒节流窗口内）
mt7._orig = {"fresh.exe": (0.7, 9999, "fresh.exe")}
mt7._remember(time.time())
state7 = json.load(open(os.path.join(TMP, "mute_state.json"), encoding="utf-8"))
check("新增记录不节流，立刻落盘",
      state7.get("volumes", {}).get("fresh.exe") == 0.7, state7)


print("== 13) 配色对比度（正文 ≥ 4.5，大字号 ≥ 3.0） ==")


def _lum(h):
    c = [int(h[i:i + 2], 16) / 255.0 for i in (1, 3, 5)]
    c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def _cr(a, b):
    la, lb = _lum(a), _lum(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


for pal_name, pal in (("深色", theme.DARK), ("浅色", theme.LIGHT)):
    for fg_key, bg_key, lo in (("text", "bg", 4.5), ("sub", "card", 4.5),
                               ("dim", "card", 4.5), ("on_accent", "accent", 4.5)):
        r = _cr(pal[fg_key], pal[bg_key])
        check("%s %s/%s 对比度 %.2f ≥ %.1f" % (pal_name, fg_key, bg_key, r, lo),
              r >= lo, "%.2f" % r)

print("== 14) 设备匹配：名字优先、端点 ID 兜底 ==")
import engine as _eng  # noqa: E402


class _Dev:
    def __init__(self, name, did):
        self.name = name
        self.id = did


_devs = [_Dev("耳机 (Realtek)", "idA"), _Dev("扬声器 (Realtek)", "idB")]
d, how = _eng.match_device(_devs, "扬声器 (Realtek)", "idA")
check("同名优先：选扬声器就是扬声器（不被旧 ID 拉回头）", d.name == "扬声器 (Realtek)", d.name)
check("命中方式是名字", how == "name", how)
d, how = _eng.match_device(_devs, "耳机 (2)", "idA")
check("名字变了（蓝牙重连多一个 (2)）按 ID 认出来", d.name == "耳机 (Realtek)", d.name)
check("命中方式是 ID", how == "id", how)
d, how = _eng.match_device(_devs, "扬声", "")
check("半截名字也能命中（旧配置兼容）", d.name == "扬声器 (Realtek)", d.name)
d, how = _eng.match_device(_devs, "蓝牙耳机", "idZ")
check("彻底找不到时返回空（交给上层提示 + 回退）", d is None, d)
check("找不到时命中方式为空", how == "", how)
dupes = [_Dev("USB 声卡", "id1"), _Dev("USB 声卡", "id2")]
d, how = _eng.match_device(dupes, "USB 声卡", "id2")
check("同名端点按名字命中第一个（界面只给得出名字）", d.id == "id1", d.id)
d, how = _eng.match_device(dupes, "USB 声卡 (2)", "id2")
check("名字不存在时同名端点能按 ID 精确命中", d.id == "id2", d.id)

print("== 15) 每场会话一个独立的停止信号（旧线程不会复活）==")
_cfg = new_cfg("sess.json")
_e = _eng.Engine(_cfg)
_ev1, _ev2 = _e._stop, threading.Event()
check("初始就有一个停止信号", isinstance(_ev1, threading.Event))
_e._stop = _ev2
_e._wake.clear()
_e.request_reload()
check("request_reload 只停当前这一场", _ev2.is_set() and not _ev1.is_set(),
      (_ev1.is_set(), _ev2.is_set()))
check("request_reload 同时唤醒监督线程（退避/RDP 暂停时立刻重连）",
      _e._wake.is_set(), _e._wake.is_set())
_e._run = False

print("== 16) EV_RELOAD 事件即使 mtime 没变也要重读配置 ==")
_main_src = open("main.py", encoding="utf-8").read()
# 定位配置热重载分支：进入分支后必须无条件 config.load()，不能再套
# 「if new_mtime != mtime」（那样 wake 事件在 mtime 同tick时会被吞掉）。
_block = _main_src.split("if wake or new_mtime != mtime:", 1)
check("控制循环存在 wake/new_mtime 热重载分支", len(_block) == 2)
if len(_block) == 2:
    _body = _block[1][:600]
    _load_at = _body.find("config.load()")
    _nested = _body.find("if new_mtime != mtime:", 0, _load_at if _load_at >= 0 else 600)
    check("进入分支即无条件 re-load（不受 mtime 再判断限制）",
          _load_at >= 0 and _nested < 0, (_load_at, _nested))

print("== 17) 输出端点音量自动对齐（v1.14.2） ==")
import unittest.mock as _um  # noqa: E402
# 用假端点模拟 pycaw：GetAllDevices 返回渲染端点，EndpointVolume 能读能写
class _FakeEV:
    """可记录的仿 IAudioEndpointVolume。"""
    def __init__(self, muted=False, scalar=0.05):
        self.muted = muted
        self.scalar = scalar
        self.calls = []

    def GetMute(self):
        return self.muted

    def GetMasterVolumeLevelScalar(self):
        return self.scalar

    def SetMasterVolumeLevelScalar(self, v, _ctx):
        self.scalar = float(v)
        self.calls.append(("set", float(v)))

    def SetMute(self, v, _ctx):
        self.muted = bool(v)
        self.calls.append(("mute", bool(v)))


class _FakeEDev:
    def __init__(self, name, did, ev):
        self.FriendlyName = name
        self.id = did
        self.state = type("S", (), {"value": 1})()
        self.EndpointVolume = ev


def _mk_cfg(align=True, ref=0.2):
    pth = os.path.join(TMP, "align.json")
    with open(pth, "w", encoding="utf-8") as f:
        json.dump({"align_output_volume": align, "winvol_ref": ref}, f)
    return Config(path=pth)


_ev_cable = _FakeEV(muted=False, scalar=0.25)  # CABLE Input 25%（参照）
_ev_lo = _FakeEV(muted=False, scalar=0.05)     # 耳机端点 5%（偏小）
_ev_hi = _FakeEV(muted=False, scalar=0.6)      # H3S 端点 60%（健康）
_ev_mut = _FakeEV(muted=True, scalar=1.0)      # 被静音
_edev_cable = _FakeEDev("CABLE In 16ch (VB-Audio Virtual Cable)", "in-cable", _ev_cable)
_edev_lo = _FakeEDev("耳机 (2- Realtek(R) Audio)", "out-lo", _ev_lo)
_edev_hi = _FakeEDev("扬声器 (QCY H3S)", "out-hi", _ev_hi)
_edev_mut = _FakeEDev("扬声器 (静音测试)", "out-mut", _ev_mut)
_al_cfg = _mk_cfg(align=True, ref=0.2)
_eng_align = E.Engine(_al_cfg, log=lambda m: None)
_inCable = type("O", (), {"name": "CABLE In 16ch (VB-Audio Virtual Cable)",
                          "id": "in-cable"})()
# 所有场景都在 With 内执行，避免真实枚举系统设备（那会把真机端点音量改掉）
_patch_devs = lambda: _um.patch(
    "engine.AudioUtilities.GetAllDevices",
    return_value=[_edev_cable, _edev_lo, _edev_hi, _edev_mut])

# 场景 A：输出端点 5% < CABLE 25% → 抬到 25%（安全区间 clamp(0.25,0.2,0.6)）
with _patch_devs():
    _out = type("O", (), {"name": "耳机 (2- Realtek(R) Audio)",
                          "id": "out-lo"})()
    _eng_align._align_output_volume(_out, _inCable, _al_cfg.view())
check("5% 端点自动抬到 CABLE 的 25%",
      abs(_ev_lo.scalar - 0.25) < 1e-3, _ev_lo.scalar)
check("5% 端点调过音量（确实执行了 Set）",
      any(c[0] == "set" for c in _ev_lo.calls), _ev_lo.calls)

# 场景 B：健康端点（60% ≥ 50% 且 ≥ CABLE 25%）不动
with _patch_devs():
    _eng_align._align_output_volume(type("O", (), {"name": "扬声器 (QCY H3S)",
                                                   "id": "out-hi"})(),
                                    _inCable, _al_cfg.view())
check("健康端点（60%）音量不动", abs(_ev_hi.scalar - 0.6) < 1e-3, _ev_hi.scalar)
check("健康端点没有 Set 调用",
      not any(c[0] == "set" for c in _ev_hi.calls), _ev_hi.calls)

# 场景 C：被静音且音量 100% 的端点 → 解除静音并抬到 25%
with _patch_devs():
    _eng_align._align_output_volume(type("O", (), {"name": "扬声器 (静音测试)",
                                                   "id": "out-mut"})(),
                                    _inCable, _al_cfg.view())
check("静音端点解除静音", _ev_mut.muted is False, _ev_mut.muted)
check("静音端点音量对齐到 25%（原来 100%）",
      abs(_ev_mut.scalar - 0.25) < 1e-3, _ev_mut.scalar)

# 场景 D：对齐开关关闭 → 什么都不做
_ev_off = _FakeEV(muted=False, scalar=0.05)
_al2 = _mk_cfg(align=False, ref=0.2)
_eng_align2 = E.Engine(_al2, log=lambda m: None)
with _um.patch("engine.AudioUtilities.GetAllDevices",
               return_value=[type("O", (), {"FriendlyName": "耳机",
                                            "id": "x",
                                            "state": type("S", (), {"value": 1})(),
                                            "EndpointVolume": _ev_off})()]):
    _eng_align2._align_output_volume(type("O", (), {"name": "耳机", "id": "x"})(),
                                     type("O", (), {"name": "CABLE",
                                                    "id": "in"}), _al2.view())
check("开关关闭时不动端点音量", abs(_ev_off.scalar - 0.05) < 1e-3, _ev_off.scalar)

# 场景 E：配置默认值存在且为 True（DEFAULTS 是 config 模块级变量）
from config import DEFAULTS as _DEFAULTS  # noqa: E402
check("DEFAULTS 含 align_output_volume 且默认开",
      _DEFAULTS.get("align_output_volume", None) is True,
      _DEFAULTS.get("align_output_volume"))

root.destroy()
print()
print("通过 %d · 失败 %d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
