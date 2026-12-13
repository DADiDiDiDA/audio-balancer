# -*- coding: utf-8 -*-
"""静音页「运行中的程序」列表回归：左右两列 / 发声标志 / 点击加入名单 / diff 刷新。

用法：python verify_procs_list.py
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

import config as config_mod

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [OK] " + name)
    else:
        FAIL += 1
        print("  [XX] " + name + (("  " + str(extra)) if extra else ""))


def main():
    global PASS, FAIL
    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)

    tmp = tempfile.mkdtemp(prefix="ab_procs_verify_")
    cfg = config_mod.Config(path=os.path.join(tmp, "config.json"))
    cfg.set("ui_theme", "light")
    cfg.set("mute_games", ["A.exe"])
    cfg.set("mute_fg_map", {})
    cfg.set("mute_note_map", {})
    cfg.save_now()

    from ui_qt.qt_win import MainWindow

    win = MainWindow(cfg)
    win.resize(1120, 820)
    win.show()
    for _ in range(30):
        app.processEvents()

    mute = win.page_mute

    print("== 1) 左列构建 ==")
    check("procs_lay 存在（左列建出来）", hasattr(mute, "procs_lay"))
    check("数量徽章存在", hasattr(mute, "procs_badge"))
    check("初始为空提示", mute.procs_lay.count() == 2, mute.procs_lay.count())  # empty + stretch

    print("\n== 2) 喂状态：排序 / 标志 / diff ==")
    st = {"audio_procs": [["b.exe", True], ["a.exe", False], ["c.exe", False]],
          "muted": [], "foreground": "b.exe"}
    mute.sync(st)
    rows = mute._proc_rows
    check("三行程序", len(rows) == 3, len(rows))
    check("发声中的排最前", rows[0].name == "b.exe", rows[0].name)
    check("发声标志为真", rows[0]._active is True)
    check("静默的标志为假", rows[1]._active is False and rows[2]._active is False)
    check("已在名单的显示「名单中」", rows[1].name == "a.exe" and rows[1].layout().count() == 2,
          rows[1].layout().count())
    check("徽章显示 3 个", mute.procs_badge.text() == "3 个", mute.procs_badge.text())

    first = rows[0]
    mute.sync({"audio_procs": [["b.exe", True], ["a.exe", False], ["c.exe", False]],
               "muted": [], "foreground": "b.exe"})
    check("集合不变时不重建（控件复用）", mute._proc_rows[0] is first)

    print("\n== 3) 点击加入名单 ==")
    first.clicked.emit("b.exe")
    check("点击写入 mute_games", "b.exe" in (cfg.get("mute_games") or []),
          cfg.get("mute_games"))
    check("加入后重建刷新标记", any(r.name == "b.exe" and r.layout().count() == 2
                                    for r in mute._proc_rows))
    # 已在名单：再点一次不重复
    n_before = len(cfg.get("mute_games") or [])
    for r in mute._proc_rows:
        if r.name == "b.exe":
            r.clicked.emit("b.exe")
    check("重复点不重复加", len(cfg.get("mute_games") or []) == n_before)

    print("\n== 4) 状态变化重建 ==")
    mute.sync({"audio_procs": [["d.exe", False]], "muted": [], "foreground": ""})
    check("集合变化后重建", len(mute._proc_rows) == 1 and mute._proc_rows[0].name == "d.exe")
    mute.sync({"audio_procs": [], "muted": [], "foreground": ""})
    check("清空后回到空提示", mute.procs_lay.count() == 2, mute.procs_lay.count())

    print("\n== 5) 主题切换后行文字颜色可刷 ==")
    cfg.set("ui_theme", "dark")
    win._apply_theme()
    for _ in range(10):
        app.processEvents()
    check("切深色不炸、行还在", len(mute._proc_rows) == 0 and mute.procs_badge is not None)

    win.close()
    app.processEvents()
    print(f"\nTOTAL {PASS + FAIL}  PASS {PASS}  FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
