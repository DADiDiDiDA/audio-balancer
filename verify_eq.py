# -*- coding: utf-8 -*-
"""v1.9.0 回归：十段图形均衡（DSP 频响 / 平滑 / 稳定性 + 界面预设与推子）。

用法：python verify_eq.py
前半段只跑 numpy（不碰声卡），后半段建一个离屏 Tk 窗口点按钮。
"""
import json
import os
import queue
import sys
import tempfile
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import theme  # noqa: E402
theme.set_dpi_aware()

from config import Config, _norm_eq_gains  # noqa: E402
from dsp import EQ_BANDS, GraphicEQ, eq_band_label  # noqa: E402

PASS, FAIL = 0, 0
SR = 48000


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS  " + name)
    else:
        FAIL += 1
        print("  FAIL  " + name + ("  " + str(extra) if extra else ""))


def tone(f, n, ch=2):
    t = np.arange(n) / float(SR)
    s = np.sin(2.0 * np.pi * f * t)
    return np.stack([s] * ch, axis=1)


def gain_db(eq_obj, f, n=SR):
    """喂一段纯音，取稳态峰值比（等于该频率上的幅频响应）。"""
    x = tone(f, n)
    y = eq_obj.process(x)
    a = np.abs(x[n // 2:, 0]).max()
    b = np.abs(y[n // 2:, 0]).max()
    return 20.0 * np.log10(max(b, 1e-12) / max(a, 1e-12))


print("== 1) 频率响应：单段提升只影响那一段 ==")
eq = GraphicEQ(SR, 2)
g = [0.0] * 10
g[5] = 6.0                                   # 1 kHz +6
eq.set_targets(g, enabled=True)
eq.reset()
check("1 kHz 提升 6dB 实测 +6.0", abs(gain_db(eq, 1000.0) - 6.0) < 0.2,
      "%.2f" % gain_db(eq, 1000.0))
for f in (60.0, 120.0, 4000.0, 12000.0):
    d = gain_db(eq, f)
    check("%.0f Hz 基本不受影响（|%.2f| < 0.5）" % (f, d), abs(d) < 0.5, "%.2f" % d)

print("== 2) 衰减方向同样准确 ==")
eq2 = GraphicEQ(SR, 2)
g2 = [0.0] * 10
g2[3] = -9.0                                 # 250 Hz -9
eq2.set_targets(g2, enabled=True)
eq2.reset()
check("250 Hz 衰减 9dB 实测 -9.0", abs(gain_db(eq2, 250.0) + 9.0) < 0.25,
      "%.2f" % gain_db(eq2, 250.0))

print("== 3) 全平直 / 关闭 / 直通时都是原样直通 ==")
flat = GraphicEQ(SR, 2)
flat.set_targets([0.0] * 10, enabled=True)
flat.reset()
rnd = np.random.RandomState(0).randn(480, 2) * 0.1
check("平直时输出与输入逐位相同", np.array_equal(flat.process(rnd), rnd))
off = GraphicEQ(SR, 2)
off.set_targets([12.0] * 10, enabled=False)   # 值有，但开关关着
off.reset()
check("开关关闭时不处理", np.array_equal(off.process(rnd), rnd))
pt = GraphicEQ(SR, 2)
pt.set_targets([12.0] * 10, enabled=True, passthrough=True)
pt.reset()
check("直通模式下不处理", np.array_equal(pt.process(rnd), rnd))

print("== 4) 块边界不产生跳变（这是最容易做错的地方）==")
eq3 = GraphicEQ(SR, 2)
g3 = [0.0] * 10
g3[5] = 12.0
eq3.set_targets(g3, enabled=True)
eq3.reset()
n = 480 * 120
x = tone(1000.0, n)
out = np.concatenate([eq3.process(x[i:i + 480]) for i in range(0, n, 480)], axis=0)
seg = out[4800:, 0]
step = float(np.abs(np.diff(seg)).max())
amp = float(np.abs(seg).max())
ideal = 2.0 * np.pi * 1000.0 / SR * amp
check("相邻采样最大步进 ≈ 理论值（无块边界台阶）", step < ideal * 1.05,
      "实测 %.5f / 理论 %.5f" % (step, ideal))

print("== 5) 拖推子时的平滑：不瞬间跳到目标、也不过冲 ==")
eq4 = GraphicEQ(SR, 2)
eq4.set_targets([0.0] * 10, enabled=True)
eq4.reset()
sk = [0.0] * 10
sk[5] = 12.0
eq4.set_targets(sk, enabled=True)            # 一下子 +12
first = gain_db(eq4, 1000.0, n=480 * 12)     # 前 120ms
check("第一块没有直接跳到 +12（有平滑）", first < 11.0, "%.2f" % first)
eq4.set_targets(sk, enabled=True)
for _ in range(60):                          # 再跑 0.6 秒
    eq4.process(tone(1000.0, 480))
settled = gain_db(eq4, 1000.0, n=SR)
check("0.6 秒内收敛到 +12（不过冲超过 0.3dB）", 11.7 < settled < 12.3, "%.2f" % settled)

print("== 6) 极端设置与低采样率都不发散 ==")
eq5 = GraphicEQ(SR, 2)
eq5.set_targets([-12, 12] * 5, enabled=True)
eq5.reset()
for _ in range(40):
    y = eq5.process(np.random.RandomState(1).randn(480, 2) * 0.3)
check("±12 交替后输出有限", bool(np.all(np.isfinite(y))), str(np.abs(y).max()))
eq6 = GraphicEQ(32000, 2)
eq6.set_targets([0] * 9 + [12], enabled=True)     # 16k 段贴着 32k 的奈奎斯特
eq6.reset()
for _ in range(30):
    y6 = eq6.process(np.random.RandomState(2).randn(320, 2) * 0.2)
check("32kHz 下 16k 段仍然稳定", bool(np.all(np.isfinite(y6))), str(np.abs(y6).max()))

print("== 7) 关掉 EQ 是淡出到平直，之后才真正跳过 ==")
eq7 = GraphicEQ(SR, 2)
eq7.set_targets([6.0] * 10, enabled=True)
eq7.reset()
eq7.process(tone(1000.0, 480))
eq7.set_targets([0.0] * 10, enabled=True)          # 用户关掉（或点了归零）
first = gain_db(eq7, 1000.0, n=480 * 2)            # 关掉后的头 20ms
check("关掉瞬间不会直接掉到 0dB（有淡出）", first > 1.0, "%.2f" % first)
for _ in range(100):                                # 再跑 1 秒
    eq7.process(tone(1000.0, 480))
check("1 秒后确实回到平直", abs(gain_db(eq7, 1000.0, n=SR)) < 0.1,
      "%.2f" % gain_db(eq7, 1000.0, n=SR))
rnd2 = np.random.RandomState(3).randn(480, 2) * 0.1
check("平直后整条链路跳过（原样返回同一个数组）", eq7.process(rnd2) is rnd2)

print("== 8) 频点标签 ==")
check("频段就是 ISO 十段",
      [eq_band_label(b) for b in EQ_BANDS] ==
      ["31.5", "63", "125", "250", "500", "1k", "2k", "4k", "8k", "16k"],
      [eq_band_label(b) for b in EQ_BANDS])
from config import EQ_GAIN_LIMIT as CFG_LIMIT  # noqa: E402
from dsp import EQ_GAIN_LIMIT as DSP_LIMIT  # noqa: E402
check("config 与 dsp 的段增益上限一致", CFG_LIMIT == DSP_LIMIT,
      "%r vs %r" % (CFG_LIMIT, DSP_LIMIT))

print("== 9) 配置被写坏时 eq_gains 也要规整成十段 ==")
check("长度不足补 0", _norm_eq_gains([3.0]) == [3.0] + [0.0] * 9)
check("超长截断", len(_norm_eq_gains(list(range(20)))) == 10)
check("字符串/None 当 0", _norm_eq_gains(["abc", None, 2]) == [0.0, 0.0, 2.0] + [0.0] * 7)
check("超出 ±12 夹住", _norm_eq_gains([99, -99]) == [12.0, -12.0] + [0.0] * 8)
check("NaN 当 0", _norm_eq_gains([float("nan")]) == [0.0] * 10)
tmp = tempfile.mkdtemp(prefix="ab_eq_cfg_")
p = os.path.join(tmp, "config.json")
with open(p, "w", encoding="utf-8") as f:
    json.dump({"eq_gains": [1, "x", 3]}, f)
c = Config(path=p)
check("读盘后长度就是 10", len(c.get("eq_gains")) == 10, c.get("eq_gains"))
check("默认不启用（装上不会偷偷改音色）", c.get("eq_enabled") is False)

# ---------------------------------------------------------------- 界面
import tkinter as tk  # noqa: E402
import autostart  # noqa: E402
from gui import AppWindow, EQ_PRESETS, _eq_gain_text  # noqa: E402


class FakeEngine:
    def __init__(self):
        self.status = {"running": True, "error": None, "paused": None,
                       "lufs": -24.6, "gain_db": 6.6, "pre_db": 0.0, "out_mode": "raw",
                       "input": "CABLE", "output": "耳机", "waiting": False,
                       "win_vol": 0.35, "block_ms": 15, "out_tp_db": -1.3,
                       "out_gr_db": 0.0, "inputs": ["CABLE In 16ch"],
                       "outputs": ["耳机 (2- Realtek(R) Audio)"]}
    def list_inputs(self): return ["CABLE In 16ch"]
    def list_outputs(self): return ["耳机"]
    def request_reload(self): pass
    def start(self): pass
    def stop(self): pass


class FakeMuter:
    in_game = False
    foreground = ""
    controlled = 0
    muted = []
    def restore(self): pass


class FakeGuard:
    def status(self):
        return {"default": "", "virtual": "", "restored": 0, "error": None, "rdp": False}
    def stop(self): pass


autostart.is_enabled = lambda: False
autostart.set_enabled = lambda v: None

print("== 9.5) 多声道下混：不同声道数的布局不能错位 ==")
from dsp import downmix_to_stereo  # noqa: E402

_s = 0.70710678
_b4 = np.zeros((8, 4))
_b4[:, 3] = 1.0                                 # quad: BR
_o4 = downmix_to_stereo(_b4)
check("4ch 的 BR 折进右声道（不能丢）",
      abs(_o4[0, 0]) < 1e-9 and abs(_o4[0, 1] - _s) < 1e-6, _o4[0])
_b5 = np.zeros((8, 5))
_b5[:, 3] = 1.0
_b5[:, 4] = 1.0                  # 5ch: BL BR
_o5 = downmix_to_stereo(_b5)
check("5ch 的两个环绕分别折进左右",
      abs(_o5[0, 0] - _s) < 1e-6 and abs(_o5[0, 1] - _s) < 1e-6, _o5[0])
_b6 = np.zeros((8, 6))
_b6[:, 3] = 1.0                                 # 5.1 的 LFE
_o6 = downmix_to_stereo(_b6)
check("5.1 的 LFE 不计入（避免低频过载）",
      abs(_o6[0, 0]) < 1e-9 and abs(_o6[0, 1]) < 1e-9, _o6[0])
_b8 = np.zeros((8, 8))
_b8[:, 6] = 1.0
_b8[:, 7] = 1.0                # 7.1 侧环绕
_o8 = downmix_to_stereo(_b8)
check("7.1 的侧环绕折进左右",
      abs(_o8[0, 0] - _s) < 1e-6 and abs(_o8[0, 1] - _s) < 1e-6, _o8[0])
_b2 = np.zeros((8, 2))
_b2[:, 0] = 1.0
check("立体声直通不改动", np.allclose(downmix_to_stereo(_b2), _b2))

print("== 10) 界面：预设 / 归零 / 推子 ==")
check("预设都是十段且不超 ±12",
      all(len(s) == 10 and max(abs(x) for x in s) <= 12.0
          for _n, s, _d in EQ_PRESETS if s is not None))
check("第一档是「自定义」且不写数值", EQ_PRESETS[0][1] is None)

tmp2 = tempfile.mkdtemp(prefix="ab_eq_ui_")
cfg = Config(path=os.path.join(tmp2, "config.json"))
root = tk.Tk()
root.geometry("940x790+0+0")
app = AppWindow(root, cfg, FakeEngine(), FakeMuter(), queue.Queue(), guard=FakeGuard())
for _ in range(6):
    root.update()
    time.sleep(0.03)
app._goto("eq")
for _ in range(4):
    root.update()
    time.sleep(0.03)
check("导航到「频率均衡」", app.page == "eq", app.page)
check("十根推子都建出来了", len(app.eq_val_labels) == 10, len(app.eq_val_labels))

i_voice = [i for i, (n, _s, _d) in enumerate(EQ_PRESETS) if n == "人声"][0]
painter_before = app._painter
app._on_eq_preset(i_voice)
root.update()
check("点预设不整页重绘（painter 还是同一个）", app._painter is painter_before)
check("点预设后推子立即到位",
      [s.value for s in app.eq_sliders] == [float(x) for x in EQ_PRESETS[i_voice][1]],
      [s.value for s in app.eq_sliders])
check("点「人声」写入了十段增益", cfg.get("eq_gains")[7] == 3.0, cfg.get("eq_gains"))
check("点预设会自动启用", cfg.get("eq_enabled") is True, cfg.get("eq_enabled"))
check("预设名记下来了", cfg.get("eq_preset") == "人声", cfg.get("eq_preset"))
check("高亮跳到「人声」", app._eq_preset_index() == i_voice, app._eq_preset_index())

app._on_eq_flat()
root.update()
check("「全部归零」把十段清成 0", cfg.get("eq_gains") == [0.0] * 10, cfg.get("eq_gains"))
check("归零后高亮是「平直」", app._eq_preset_index() == 1, app._eq_preset_index())

cfg.set("eq_enabled", False)
app._on_eq_gain(2, 4.0)          # 拖第 3 段（125Hz）
check("拖推子写进配置", cfg.get("eq_gains")[2] == 4.0, cfg.get("eq_gains"))
check("拖推子自动启用", cfg.get("eq_enabled") is True, cfg.get("eq_enabled"))
check("拖推子后预设变「自定义」", app._eq_preset_index() == 0, app._eq_preset_index())
check("数值文字只在非 0 时显示", _eq_gain_text(0.0) == "" and _eq_gain_text(4.0) == "+4",
      _eq_gain_text(4.0))

# 切页后仍能点预设：不能把当前页（设备页）画回去，也不能重置下拉框
app._goto("device")
for _ in range(3):
    root.update()
    time.sleep(0.02)
app.var_output.set("耳机 (2- Realtek(R) Audio)")
root.update()
app._on_eq_preset(i_voice)
for _ in range(3):
    root.update()
    time.sleep(0.02)
check("在别的页触发 EQ 预设不会切页", app.page == "device", app.page)
check("也不会重置正在编辑的下拉框", app.var_output.get() == "耳机 (2- Realtek(R) Audio)",
      app.var_output.get())

# 脚注要能说清「为什么不生效」
app._goto("eq")
for _ in range(3):
    root.update()
    time.sleep(0.02)


def _foot_text():
    items = app.body.find_withtag("foot")
    return app.body.itemcget(items[0], "text") if items else ""


cfg.set("passthrough", True)
app._update_live()
check("直通时提示 EQ 不生效", "直通" in _foot_text(), _foot_text())
cfg.set("passthrough", False)
cfg.set("eq_enabled", False)
app._update_live()
check("未启用时提示拖推子会自动开启", "自动开启" in _foot_text(), _foot_text())

root.destroy()
app = None

print()
print("通过 %d · 失败 %d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
