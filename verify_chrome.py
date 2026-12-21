# -*- coding: utf-8 -*-
"""v1.9.3 回归：自绘标题栏（去系统标题栏但保留原生拖动/吸附/缩放）。

覆盖：
  1) 客户区铺满整个窗口（非客户区为 0），说明标题栏真的没有了；
  2) 命中测试：标题区 = HTCAPTION（可拖/可双击最大化/可贴边）、
     窗口按钮 = HTCLIENT（点得到）、四周 = HTLEFT/HTTOP…（原生缩放）；
  3) 最大化贴工作区：抹掉非客户区后系统给的外框是「屏幕外扩一圈」，
     必须改贴工作区，否则底部/侧边会被裁掉约 9px；
  4) 尺寸不漂：连续三次「启动 → 存尺寸」，配置里的值保持不变。

用法：python verify_chrome.py
"""
import ctypes
import os
import queue
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import theme

theme.set_dpi_aware()
import tkinter as tk  # noqa: E402

import chrome  # noqa: E402
import gui  # noqa: E402
from config import Config  # noqa: E402

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {extra}")


class FakeEngine:
    status = {"running": True, "error": None, "paused": None, "lufs": -24.6,
              "gain_db": 6.6, "pre_db": 0.0, "out_mode": "raw", "input": "CABLE",
              "output": "耳机", "waiting": False, "win_vol": 0.35, "block_ms": 15,
              "out_tp_db": -1.3, "out_gr_db": 0.0}

    def list_inputs(self):
        return ["CABLE In 16ch"]

    def list_outputs(self):
        return ["耳机 (Realtek)"]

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
        return {"default": "", "virtual": "", "restored": 0, "error": None, "rdp": False}

    def stop(self):
        pass


u = ctypes.windll.user32
u.SendMessageW.restype = ctypes.c_ssize_t
u.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
u.ClientToScreen.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.wintypes.POINT)]

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(HERE, "_chrome_cfg.json")


def boot(size="940x790"):
    cfg = Config(path=CFG)
    cfg.set("window_size", size)
    cfg.set("ui_theme", "light")
    root = tk.Tk()
    root.geometry("940x790+40+40")
    app = gui.AppWindow(root, cfg, FakeEngine(), FakeMuter(), queue.Queue(),
                        guard=FakeGuard())
    for _ in range(14):
        root.update()
        time.sleep(0.05)
    return root, app, cfg


print("== 1) 客户区铺满整窗 ==")
root, app, cfg = boot()
check("chrome 安装成功", app._frame_custom is True)
hwnd = chrome.toplevel_hwnd(root)
cw, ch = chrome.client_size(root)
ow, oh = chrome.window_size(root)
check("客户区 == 窗口（非客户区为 0）", (cw, ch) == (ow, oh), f"client={cw, ch} outer={ow, oh}")
check("窗口尺寸与请求一致（940x790 请求 → 958x837 实际，偏差固定）",
      (ow, oh) == (958, 837), (ow, oh))

print("== 2) 命中测试 ==")


def hit(cx, cy):
    pt = ctypes.wintypes.POINT(int(cx), int(cy))
    u.ClientToScreen(hwnd, ctypes.byref(pt))
    return u.SendMessageW(hwnd, 0x0084, 0, (pt.y << 16) | (pt.x & 0xFFFF))


check("标题区 = HTCAPTION（可拖动 / 双击最大化 / 拖到边缘吸附）",
      hit(300, 20) == 2, hit(300, 20))
check("品牌区也能拖", hit(60, 30) == 2, hit(60, 30))
check("内容区 = HTCLIENT", hit(400, 400) == 1, hit(400, 400))
check("左边缘 = HTLEFT（原生缩放）", hit(2, 400) == 10, hit(2, 400))
check("上边缘 = HTTOP（原生缩放）", hit(400, 2) == 12, hit(400, 2))
check("右下角 = HTBOTTOMRIGHT", hit(cw - 2, ch - 2) == 17, hit(cw - 2, ch - 2))
btns = app._winbtn_rects
check("三个窗口按钮都登记了", len(btns) == 3, btns)
for i, name in enumerate(("最小化", "最大化", "关闭")):
    bx = (btns[i][0] + btns[i][2]) // 2
    by = (btns[i][1] + btns[i][3]) // 2
    check(f"{name}按钮点得到（HTCLIENT）", hit(bx, by) == 1, hit(bx, by))
check("按钮不覆盖内容区标题（x 在窗口右半段）", btns[0][0] > cw * 0.7, btns[0])

print("== 3) 最大化贴工作区 ==")


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.wintypes.DWORD),
                ("rcMonitor", ctypes.wintypes.RECT),
                ("rcWork", ctypes.wintypes.RECT),
                ("dwFlags", ctypes.wintypes.DWORD)]


u.MonitorFromWindow.restype = ctypes.c_void_p
u.MonitorFromWindow.argtypes = [ctypes.c_void_p, ctypes.wintypes.DWORD]
u.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
root.state("zoomed")
for _ in range(10):
    root.update()
cw_m, ch_m = chrome.client_size(root)
mi = _MONITORINFO()
mi.cbSize = ctypes.sizeof(_MONITORINFO)
mon = u.MonitorFromWindow(ctypes.c_void_p(hwnd), 2)
check("取到显示器信息", bool(mon) and bool(u.GetMonitorInfoW(mon, ctypes.byref(mi))))
ww = mi.rcWork.right - mi.rcWork.left
wh = mi.rcWork.bottom - mi.rcWork.top
check("最大化客户区 == 工作区宽", cw_m == ww, f"client={cw_m} work={ww}")
check("最大化客户区 == 工作区高", ch_m == wh, f"client={ch_m} work={wh}")
root.state("normal")
for _ in range(8):
    root.update()
check("还原后尺寸与初始一致", chrome.window_size(root) == (958, 837),
      chrome.window_size(root))
check("还原后状态回到 normal", root.state() == "normal", root.state())

print("== 4) 尺寸不漂 ==")
saved = []
for i in range(3):
    w, h = app._save_size()
    saved.append((w, h))
    cfg.set("window_size", "%dx%d" % (w, h))
    root.destroy()
    if i < 2:
        root, app, cfg = boot("%dx%d" % (w, h))
check("三次启动存下来的尺寸完全一致", len(set(saved)) == 1, saved)
check("存下来就是请求的尺寸", saved[0] == (940, 790), saved[0])
try:
    root.destroy()
except Exception:
    pass          # 循环里已经销毁过最后一个窗口
try:
    os.remove(CFG)
except OSError:
    pass

print()
print(f"通过 {PASS} · 失败 {FAIL}")
sys.exit(1 if FAIL else 0)
