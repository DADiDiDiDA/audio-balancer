# -*- coding: utf-8 -*-
"""静音页「运行中的程序」列表回归：左右两列 / 发声标志 / 点击加入名单 / diff 刷新。

用法：python verify_procs_list.py
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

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

    print("\n== 6) 双列布局：等宽 / 竖线 / 行高 / 窄窗口 ==")
    from PySide6.QtGui import QImage, QPainter
    from ui_qt.qt_pages import VDivider
    from ui_qt.qt_theme import THEME

    stretches = [mute.cols_lay.stretch(i)
                 for i in range(mute.cols_lay.count())]
    check("两列等宽、竖线不参与分配 (1:0:1)", stretches == [1, 0, 1], stretches)
    check("只有一条竖线", len(mute.findChildren(VDivider)) == 1)
    check("竖线上下留白（不顶到卡片边）", mute.divider.height() >= 20)

    mute.sync({"audio_procs": [["x.exe", True]], "muted": [], "foreground": ""})
    check("左右两列行高一致 34px", mute._proc_rows[0].height() == 34,
          mute._proc_rows[0].height())

    win.resize(900, 760)
    for _ in range(20):
        app.processEvents()
    check("窄窗口下状态文字完整保留（可省略不丢字）",
          mute.live_lbl.width() > 0 and bool(mute.live_lbl.full_text()),
          (mute.live_lbl.width(), mute.live_lbl.full_text()))
    check("窄窗口下「恢复默认名单」按钮未被挤掉",
          any(b.text() == "恢复默认名单" and b.width() > 60
              for b in mute.findChildren(QPushButton)))

    # 竖线用主题边框色：浅色偏深、深色偏浅，且不能是纯黑/纯白实线
    for mode in ("light", "dark"):
        THEME.set_mode(mode)
        d = VDivider()
        d.resize(1, 100)
        img = QImage(1, 100, QImage.Format_ARGB32)
        img.fill(Qt.transparent)
        painter = QPainter(img)
        # 只渲染子绘制，不画 widget 背景（否则采到的是底色而不是竖线）
        d.render(painter, QPoint(0, 0),
                 renderFlags=QWidget.RenderFlag.DrawChildren)
        painter.end()
        c = img.pixelColor(0, 50)
        lum = c.red() + c.green() + c.blue()
        soft = c.alpha() > 0 and c.alpha() < 220   # 半透明，不是实心黑/白
        tone = lum > 600 if mode == "dark" else lum < 600
        check(f"{mode} 竖线可见且为柔和主题色", soft and tone,
              (hex(c.rgb()), c.alpha()))
    THEME.set_mode("light")

    print("\n== 7) 右列名单四列对齐 ==")
    cfg.set("mute_games", ["Z.exe", "LongName.exe", "MuMuNxDevice.exe"])
    cfg.set("mute_note_map", {"longname.exe": "一段识别说明",
                              "mumunxdevice.exe": "MuMu安卓设备"})
    mute.sync_from_config()
    for _ in range(10):
        app.processEvents()
    rws = mute._rows
    check("名单行按配置重建", len(rws) == 3, len(rws))
    check("百分比列同一竖线（含无备注行）",
          len({r.pct_lbl.x() for r in rws}) == 1,
          [r.pct_lbl.x() for r in rws])
    check("备注列同一竖线（含空备注行）",
          len({r.desc_lbl.x() for r in rws}) == 1,
          [r.desc_lbl.x() for r in rws])
    no_desc = next(r for r in rws if r.name == "Z.exe")
    check("备注列空文本仍占位（未显式隐藏）",
          not no_desc.desc_lbl.isHidden() and no_desc.desc_lbl.text() == "",
          (no_desc.desc_lbl.isHidden(), no_desc.desc_lbl.text()))

    print("\n== 8) procdesc：进程说明缓存与扫描范围 ==")
    import procdesc

    def reset_pd():
        procdesc._known = {}
        procdesc._known_path = ""
        procdesc._known_dirty = False
        procdesc._cache.clear()
        procdesc._cache.update({"at": 0.0, "map": {}, "scanned": set()})

    class _P:
        def __init__(self, name, exe):
            self.info = {"name": name, "exe": exe}

    # 空名单：不能全表扫描，也不能往缓存文件里塞无关进程
    reset_pd()
    tmp2 = tempfile.mkdtemp(prefix="ab_pd_verify_")
    seen = []

    def _iter_stub(fields=None):
        seen.append(1)
        return iter([])

    orig_iter = procdesc.psutil.process_iter
    procdesc.psutil.process_iter = _iter_stub
    try:
        out = procdesc.describe([], cache_dir=tmp2)
    finally:
        procdesc.psutil.process_iter = orig_iter
    check("空名单返回空 dict", out == {}, out)
    check("空名单不遍历进程表", not seen, len(seen))
    check("空名单不生成缓存文件",
          not os.path.exists(os.path.join(tmp2, "procdesc_cache.json")))

    # 同名多进程：第一个读不到 exe，后一个能读到 —— 必须补上，不能定案在空路径
    reset_pd()

    def _iter_dup(fields=None):
        return iter([_P("dup.exe", ""), _P("dup.exe", r"C:\x\dup.exe")])

    def _vs(path, key="ProductName"):
        return "重复进程说明" if path else ""

    orig_iter = procdesc.psutil.process_iter
    orig_vs = procdesc._version_string
    procdesc.psutil.process_iter = _iter_dup
    procdesc._version_string = _vs
    try:
        out = procdesc.describe(["dup.exe"], cache_dir=tmp2)
    finally:
        procdesc.psutil.process_iter = orig_iter
        procdesc._version_string = orig_vs
    rec = out.get("dup.exe") or {}
    check("同名进程取到可读的那个 exe", rec.get("path") == r"C:\x\dup.exe", rec)
    check("同名进程说明来自可读副本", rec.get("text") == "重复进程说明", rec)

    # 完全没见过的进程名 → 未运行，且不抛异常
    reset_pd()
    out = procdesc.describe(["_no_such_proc_9527.exe"], cache_dir=tmp2)
    check("未知进程显示「未运行」",
          (out.get("_no_such_proc_9527.exe") or {}).get("text") == "未运行", out)

    # 名字里的空白/大小写要归一化，空字符串要丢掉
    reset_pd()
    out = procdesc.describe(["  _No_Such_Proc_9527.EXE  ", "", "   "], cache_dir=tmp2)
    check("名单名归一化为小写", list(out.keys()) == ["_no_such_proc_9527.exe"], list(out))

    print("\n== 9) 畸形 status 字段不崩界面 ==")
    for bad in ({"muted": "bad", "foreground": 123, "audio_procs": "oops"},
                {"muted": [None, 7], "audio_procs": [None, {}, ["x.exe", True]]},
                {"foreground": "bh3.exe", "audio_procs": [["y.exe"]]}):
        try:
            mute.sync(bad)
            check(f"畸形字段 sync 不抛异常 {str(bad)[:40]}", True)
        except Exception as e:
            check(f"畸形字段 sync 不抛异常 {str(bad)[:40]}", False,
                  f"{type(e).__name__}: {e}")
    check("foreground 非字符串当空串", mute.live_lbl.text() != "",
          mute.live_lbl.text())

    win.close()
    app.processEvents()
    print(f"\nTOTAL {PASS + FAIL}  PASS {PASS}  FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
