"""v1.9.2 回归：静音页输入提示 + 恢复默认名单时清理孤立设置。

离屏 Tk，不启动引擎、不写真实配置。
运行：python verify_mute_ui_192.py
"""
import os
import queue
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import theme

theme.set_dpi_aware()
import tkinter as tk

from config import Config, DEFAULTS
from gui import AppWindow

FAIL = []


def check(name, cond, extra=""):
    print(("  [OK] " if cond else "  [XX] ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


class FakeEngine:
    status = {"running": True, "error": None, "paused": None, "lufs": -20.0,
              "gain_db": 0.0, "pre_db": 0.0, "out_mode": "raw", "input": "CABLE",
              "output": "耳机", "waiting": False, "win_vol": 0.5, "block_ms": 15}

    def list_inputs(self):
        return ["CABLE In 16ch"]

    def list_outputs(self):
        return ["耳机"]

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
        return {"default": "CABLE", "virtual": "CABLE", "restored": 0,
                "error": None, "rdp": False}

    def stop(self):
        pass


tmp = tempfile.mkdtemp(prefix="ab_mute_")
cfg = Config(path=os.path.join(tmp, "config.json"))

# 名单里一个默认程序 + 一个自定义程序，两者都有单独音量与备注
custom = "MyCustomGame.exe"
cfg.set("mute_games", sorted(DEFAULTS["mute_games"][:1] + [custom], key=str.lower))
cfg.set("mute_fg_map", {custom.lower(): 0.4,
                        DEFAULTS["mute_games"][0].lower(): 0.8})
cfg.set("mute_note_map", {custom.lower(): "自定义备注",
                          DEFAULTS["mute_games"][0].lower(): "默认备注"})
cfg.save_now()

root = tk.Tk()
root.geometry("940x790+0+0")
app = AppWindow(root, cfg, FakeEngine(), FakeMuter(), queue.Queue(), guard=FakeGuard())
for _ in range(8):
    root.update()
    time.sleep(0.04)
app._goto("mute")
for _ in range(6):
    root.update()
    time.sleep(0.04)

print("== 1) 输入框占位提示 ==")
labels = []
for w in list(getattr(app.body, "_embedded", []) or []):
    try:
        if w.winfo_class() == "Label":
            labels.append((w, w.cget("text")))
    except Exception:
        pass
ph = [(w, t) for w, t in labels if t == "进程名，或粘贴 exe 路径"]
check("添加框有占位提示", len(ph) == 1, [t for _w, t in labels])
check("备注框有占位提示", any(t == "备注（可选）" for _w, t in labels),
      [t for _w, t in labels])

if ph:
    label, _t = ph[0]
    item = [i for i in app.body.find_all()
            if app.body.type(i) == "window" and app.body.itemcget(i, "window") == str(label)]
    state_before = app.body.itemcget(item[0], "state") if item else "?"
    check("空值时占位可见", state_before == "normal", state_before)
    app.var_newgame.set("Test.exe")
    root.update()
    state_after = app.body.itemcget(item[0], "state") if item else "?"
    check("有内容后占位隐藏", state_after == "hidden", state_after)

print("== 2) 恢复默认名单会清掉孤立设置 ==")
app._reset_games()
root.update()
check("名单回到默认", sorted(cfg.get("mute_games")) == sorted(DEFAULTS["mute_games"]),
      cfg.get("mute_games"))
fg = cfg.get("mute_fg_map") or {}
notes = cfg.get("mute_note_map") or {}
check("自定义程序的单独音量被清掉", custom.lower() not in fg, fg)
check("自定义程序的备注被清掉", custom.lower() not in notes, notes)
keep = DEFAULTS["mute_games"][0].lower()
check("默认程序自己的设置保留", keep in fg and keep in notes, (fg, notes))

print("== 3) 反复重绘不累积控件与回调 ==")
# 占位提示靠 var.trace_add 实现。每次重绘都会重建 entry，如果不先解绑旧
# trace，回调会越积越多，而且旧回调还握着已销毁的 label。
app._goto("loudness")
for _ in range(4):
    root.update()
    time.sleep(0.02)
app._goto("mute")
for _ in range(4):
    root.update()
    time.sleep(0.02)
n1 = len(app.var_newgame.trace_info())
emb1 = len(getattr(app.body, "_embedded", []) or [])
for _ in range(3):
    app._goto("loudness")
    for _ in range(3):
        root.update()
        time.sleep(0.02)
    app._goto("mute")
    for _ in range(3):
        root.update()
        time.sleep(0.02)
n2 = len(app.var_newgame.trace_info())
emb2 = len(getattr(app.body, "_embedded", []) or [])
check("重绘多次后变量回调数不变", n2 == n1, (n1, n2))
check("重绘多次后内嵌控件数不变", emb2 == emb1, (emb1, emb2))
ph_after = [w for w in (getattr(app.body, "_embedded", []) or [])
            if getattr(w, "winfo_class", lambda: "")() == "Label"
            and w.cget("text") == "进程名，或粘贴 exe 路径"]
check("重绘后占位提示仍只有一个", len(ph_after) == 1, len(ph_after))

print()
root.destroy()
if FAIL:
    print("失败 %d 项: %s" % (len(FAIL), FAIL))
    sys.exit(1)
print("全部通过")
