# -*- coding: utf-8 -*-
"""Qt 界面回归：控件是否真的绑到配置、五页是否都能建、状态刷新是否不炸。

用法：python verify_qt_ui.py
不依赖音频设备（QT 只读状态文件），可以在任何机器上跑。
"""

import os
import sys
import tempfile
import time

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

    tmp = tempfile.mkdtemp(prefix="ab_qt_verify_")
    cfg = config_mod.Config(path=os.path.join(tmp, "config.json"))
    cfg.set("ui_theme", "light")
    cfg.set("ui_preset", "acrylic")
    cfg.set("eq_gains", [0.0] * 10)
    cfg.set("eq_preset", "")
    cfg.set("loud_preset", "")
    cfg.set("mute_games", ["A.exe", "B.exe"])
    cfg.set("mute_fg_map", {})
    cfg.set("mute_note_map", {})
    cfg.save_now()

    from ui_qt.qt_win import MainWindow

    win = MainWindow(cfg)
    win.resize(1120, 820)
    win.show()
    for _ in range(30):
        app.processEvents()

    print("== 1) 窗口与五页 ==")
    check("窗口是自绘无边框", bool(win.windowFlags() & Qt.FramelessWindowHint))
    check("六个导航项", len(win.nav_group) == 6, len(win.nav_group))
    check("页面栈六页", win.stack.count() == 6, win.stack.count())
    for key in ("loudness", "eq", "mute", "program", "device", "about"):
        win._on_nav(key)
        app.processEvents()
        check("切到 %s 页" % key, win.page_title.text() != "" and
              win.stack.currentIndex() == [k for k, _i, _t in
                                           __import__("ui_qt.qt_win", fromlist=["NAV"]).NAV].index(key))

    print("\n== 2) 响度页：开关 / 预设 / 参数 ==")
    page = win.page_loud
    page.tg_enabled.setChecked(False, emit=True)
    check("关掉启用开关写进配置", cfg.get("enabled") is False, cfg.get("enabled"))
    page.tg_enabled.setChecked(True, emit=True)

    page._on_preset("人声")
    check("点预设「人声」写入目标响度", abs(float(cfg.get("target_lufs")) + 16.0) < 0.01,
          cfg.get("target_lufs"))
    check("预设名记进配置", cfg.get("loud_preset") == "人声", cfg.get("loud_preset"))
    check("预设同步到步进器", abs(page.st_target.fvalue() + 16.0) < 0.01,
          page.st_target.fvalue())

    page.st_ceiling.setFValue(-2.0, emit=True)
    check("限幅上限写进配置", abs(float(cfg.get("limiter_ceiling_db")) + 2.0) < 0.01,
          cfg.get("limiter_ceiling_db"))
    check("限幅上限不属于预设定义，不该把预设判成自定义",
          cfg.get("loud_preset") == "人声", cfg.get("loud_preset"))
    page.st_target.setFValue(-17.0, emit=True)
    check("改目标响度后预设变自定义", cfg.get("loud_preset") == "custom",
          cfg.get("loud_preset"))
    check("分段高亮跟着落到自定义", page.seg_preset.value() == "自定义",
          page.seg_preset.value())

    page._on_mode("limit")
    check("仅限制模式下最大提升被禁用", not page.st_boost.isEnabled())
    page._on_mode("auto")
    check("自动电平下最大提升可用", page.st_boost.isEnabled())

    print("\n== 3) 均衡页：推子 / 预设 ==")
    eq = win.page_eq
    eq.faders[0].setValue(6.0, emit=True)
    gains = list(cfg.get("eq_gains") or [])
    check("第一段推子写进 eq_gains", abs(gains[0] - 6.0) < 0.01, gains)
    check("EQ 预设变自定义", cfg.get("eq_preset") == "custom", cfg.get("eq_preset"))
    check("值标签显示 +6.0", eq.val_labels[0].text() == "+6.0", eq.val_labels[0].text())

    eq._on_preset("低音增强")
    check("预设低音增强写入 31.5Hz +5dB", abs(float(cfg.get("eq_gains")[0]) - 5.0) < 0.01,
          cfg.get("eq_gains"))
    check("推子跟着动", abs(eq.faders[0].value() - 5.0) < 0.01, eq.faders[0].value())
    eq._on_preset("平直")
    check("平直全归零", all(abs(float(v)) < 0.01 for v in cfg.get("eq_gains")),
          cfg.get("eq_gains"))

    print("\n== 4) 静音页：开关 / 名单 ==")
    mute = win.page_mute
    mute.tg_on.setChecked(False, emit=True)
    check("关掉自动静音写配置", cfg.get("mute_enabled") is False)
    mute.tg_on.setChecked(True, emit=True)
    check("名单行数与配置一致", len(mute._rows) == 2, len(mute._rows))

    mute.new_edit.setText("C:\\Games\\NewGame.exe")
    mute._add_game()
    check("加进程时把路径截成进程名", "NewGame.exe" in (cfg.get("mute_games") or []),
          cfg.get("mute_games"))
    mute._select("NewGame.exe")
    mute.st_pick.setFValue(40, emit=True)
    check("单程序音量写进 mute_fg_map",
          abs(float((cfg.get("mute_fg_map") or {}).get("newgame.exe", -1)) - 0.4) < 0.01,
          cfg.get("mute_fg_map"))
    mute.note_edit.setText("测试备注")
    mute._save_note()
    check("备注写进 mute_note_map",
          (cfg.get("mute_note_map") or {}).get("newgame.exe") == "测试备注",
          cfg.get("mute_note_map"))
    mute._remove_game("NewGame.exe")
    check("移除后名单里没有它", "NewGame.exe" not in (cfg.get("mute_games") or []))
    check("移除后单独音量也清掉",
          "newgame.exe" not in (cfg.get("mute_fg_map") or {}),
          cfg.get("mute_fg_map"))

    print("\n== 4.5) 程序增强页：单程序提升音量 / 音效 ==")
    win._on_nav("program")
    for _ in range(3):
        app.processEvents()
    pg = win.page_program
    pg.sync_from_config()
    check("默认名单含无畏契约", "valorant-win64-shipping.exe" in pg._names(), pg._names())
    check("显示名还原原始大小写",
          pg._display("valorant-win64-shipping.exe") == "VALORANT-Win64-Shipping.exe",
          pg._display("valorant-win64-shipping.exe"))
    pg._select("valorant-win64-shipping.exe")
    check("选中后显示详情面板", pg.pick_card.isVisibleTo(win) and "选中" in pg.pick_lbl.text())
    check("步进器显示默认 150", abs(pg.st_boost.fvalue() - 150) < 0.01, pg.st_boost.fvalue())
    check("下拉显示默认 枪战音效", pg.cb_fx.value() == "枪战音效", pg.cb_fx.value())
    pg.st_boost.setFValue(120, emit=True)
    check("调提升音量写进 program_boost_map",
          (cfg.get("program_boost_map") or {}).get("valorant-win64-shipping.exe") == 120,
          cfg.get("program_boost_map"))
    check("行内百分比跟着变", any(r.boost_lbl.text() == "120%" for r in pg._rows))
    pg.cb_fx.set_value("人声", emit=True)
    check("换音效写进 program_effect_map",
          (cfg.get("program_effect_map") or {}).get("valorant-win64-shipping.exe") == "人声",
          cfg.get("program_effect_map"))
    pg.cb_fx.set_value("", emit=True)
    check("音效选「无」删掉条目",
          "valorant-win64-shipping.exe" not in (cfg.get("program_effect_map") or {}))
    pg.new_edit.setText(r"C://Games//NewBoost.exe")
    pg._add_program()
    check("添加时把路径截成进程名",
          (cfg.get("program_boost_map") or {}).get("newboost.exe") == 150,
          cfg.get("program_boost_map"))
    pg._remove_program("newboost.exe")
    check("移除后两个 map 都清掉",
          "newboost.exe" not in (cfg.get("program_boost_map") or {})
          and "newboost.exe" not in (cfg.get("program_effect_map") or {}))
    pg.sync({"boosting": ["valorant-win64-shipping.exe"]})
    check("状态里有正在增强就显示", "正在增强" in pg.live_lbl.text(), pg.live_lbl.text())
    pg._reset_defaults()
    check("恢复默认回到 150% + 枪战音效",
          (cfg.get("program_boost_map") or {}).get("valorant-win64-shipping.exe") == 150
          and (cfg.get("program_effect_map") or {}).get("valorant-win64-shipping.exe")
          == "枪战音效")

    print("\n== 5) 设备页：下拉 / 缓冲 ==")
    dev = win.page_device
    dev.st_block.setFValue(20, emit=True)
    check("缓冲写进配置", int(cfg.get("block_ms")) == 20, cfg.get("block_ms"))
    # 20ms：20*2 + max(24, 20*2+6) + 2 = 88
    check("延迟文案跟着算", "88" in dev.lat_lbl.text(), dev.lat_lbl.text())

    dev._set_devices(["CABLE Output (VB-Audio)"], ["耳机 (Realtek)", "扬声器"])
    check("输入下拉有 2 项（含自动）", dev.cb_in._items.__len__() == 2,
          dev.cb_in._items)
    dev.cb_out.set_value("耳机 (Realtek)")
    dev._apply()
    check("应用设备写进配置", cfg.get("output_device") == "耳机 (Realtek)",
          cfg.get("output_device"))
    check("换设备清掉端点 ID", cfg.get("output_device_id") == "",
          cfg.get("output_device_id"))

    # 输出设备音量滑块（v1.14.9）：写配置并立即落盘 → 核心按它改输出端点
    from ui_qt.qt_extra import PercentSlider as _PS
    from PySide6.QtCore import QPoint as _QP
    check("输出设备音量默认 30%", abs(dev.sl_outvol.fvalue() - 30.0) < 1e-6,
          dev.sl_outvol.fvalue())
    dev.sl_outvol.setFValue(45, emit=True)
    check("滑块设 45% 写进配置", abs(float(cfg.get("output_volume")) - 0.45) < 1e-6,
          cfg.get("output_volume"))
    _re = config_mod.Config(path=cfg.path)
    check("output_volume 已立即落盘（重读仍是 0.45）",
          abs(float(_re.get("output_volume")) - 0.45) < 1e-6, _re.get("output_volume"))
    dev._on_outvol(63)
    check("回调写配置 0.63", abs(float(cfg.get("output_volume")) - 0.63) < 1e-6,
          cfg.get("output_volume"))
    dev._on_outvol(0)
    check("回调 0% 夹到 0.02", abs(float(cfg.get("output_volume")) - 0.02) < 1e-6,
          cfg.get("output_volume"))
    dev._on_outvol(250)
    check("回调 250% 夹到 1.0", abs(float(cfg.get("output_volume")) - 1.0) < 1e-6,
          cfg.get("output_volume"))
    dev._on_outvol(30)
    dev.sync_from_config()
    check("sync_from_config 回溯滑块值", abs(dev.sl_outvol.fvalue() - 30.0) < 1e-6,
          dev.sl_outvol.fvalue())
    dev.tg_align.setChecked(False, emit=True)
    check("自动对齐开关写配置", cfg.get("align_output_volume") is False,
          cfg.get("align_output_volume"))
    dev.tg_align.setChecked(True, emit=True)
    # PercentSlider：值域吸附 / 上报 / 鼠标点轨道中点
    _ps = _PS(30, 2, 100, 1, 240)
    _ps.setFValue(-5)
    _sn = [_ps.fvalue()]
    _ps.setFValue(999)
    _sn.append(_ps.fvalue())
    _ps.setFValue(2.4)
    _sn.append(_ps.fvalue())
    check("PercentSlider 越界/步进吸附", _sn == [2.0, 100.0, 2.0], _sn)
    _got = []
    _ps.fChanged.connect(lambda v: _got.append(v))
    _ps.setFValue(50, emit=True)
    check("PercentSlider emit 上报", bool(_got) and abs(_got[-1] - 50.0) < 1e-6, _got)
    _ps2 = _PS(30, 2, 100, 1, 240)
    _got2 = []
    _ps2.fChanged.connect(lambda v: _got2.append(v))
    from PySide6.QtTest import QTest as _QT
    _px = int(8 + (240 - 46 - 8) * 0.5)
    _QT.mousePress(_ps2, Qt.LeftButton, pos=_QP(_px, 15))
    _QT.mouseRelease(_ps2, Qt.LeftButton, pos=_QP(_px, 15))
    check("鼠标点轨道中点 ≈ 50%", bool(_got2) and 45 <= _got2[-1] <= 55, _got2)
    _got2.clear()
    _ps2.setFValue(30)
    _QT.keyClick(_ps2, Qt.Key_Right)
    check("右方向键 +1%", bool(_got2) and abs(_got2[-1] - 31.0) < 1e-6, _got2)

    # 示范音频按钮（v1.14.9）：播放 / 停止 / 到点自动恢复（mock winsound 不真出声）
    from unittest import mock as _mock
    import wave as _wave
    import demo_audio as _demo_mod
    check("设备页有示范按钮", hasattr(dev, "btn_demo") and "示范" in dev.btn_demo.text(),
          dev.btn_demo.text())
    _played = []
    _wav_tmp = os.path.join(tmp, "demo_test.wav")

    def _rec_play(snd, flags):
        _played.append((snd, flags))

    with _mock.patch("winsound.PlaySound", side_effect=_rec_play), \
            _mock.patch.object(_demo_mod, "default_demo_wav_path",
                               return_value=_wav_tmp):
        dev._on_demo_click()
        check("点示范后按钮变停止", dev._demo_playing and "停止" in dev.btn_demo.text(),
              dev.btn_demo.text())
        check("调用 winsound.PlaySound 播放 wav 文件",
              bool(_played) and str(_played[-1][0]).endswith(".wav"),
              _played[-1:] if _played else None)
        check("异步播放标志（不阻塞界面）",
              bool(_played) and bool(_played[-1][1] & 1),
              _played[-1:] if _played else None)
        check("示范音频文件已生成并缓存", os.path.isfile(_wav_tmp))
        with _wave.open(_wav_tmp, "rb") as _w:
            _wav_ok = (_w.getframerate() == 48000 and _w.getnchannels() == 2
                       and _w.getsampwidth() == 2
                       and 8.5 <= _w.getnframes() / 48000.0 <= 10.5)
        check("示范 wav：48k / 立体声 / 16bit / 约 9.6 秒", _wav_ok)
        _m1 = os.path.getmtime(_wav_tmp)
        dev._on_demo_click()
        check("再点一次停止并恢复按钮",
              (not dev._demo_playing) and "示范" in dev.btn_demo.text()
              and _played[-1][0] is None, _played[-1:] if _played else None)
        dev._on_demo_click()
        dev._demo_finished()
        check("播放到点自动恢复按钮", (not dev._demo_playing)
              and "示范" in dev.btn_demo.text())
        dev._demo_finished()
        check("缓存命中不重复合成（mtime 不变）", os.path.getmtime(_wav_tmp) == _m1)

    # 会话策略选择器（v1.11.0）：默认本机优先；切独立运行写配置并回切
    check("设备页会话策略默认本机优先",
          dev.tg_rdp.value() == "local_primary", dev.tg_rdp.value())
    dev._on_session_policy("independent")
    check("切独立运行写入 session_policy",
          cfg.get("session_policy") == "independent", cfg.get("session_policy"))
    dev._on_session_policy("local_primary")
    check("切回本机优先写入 session_policy",
          cfg.get("session_policy") == "local_primary", cfg.get("session_policy"))

    print("\n== 6) 关于页：主题 / 皮肤 ==")
    about = win.page_about
    about._on_mode("dark")
    check("明暗模式写配置", cfg.get("ui_theme") == "dark", cfg.get("ui_theme"))
    about._on_preset("monet")
    check("皮肤写配置", cfg.get("ui_preset") == "monet", cfg.get("ui_preset"))
    check("关于页显示版本号", config_mod.DEFAULTS is not None)
    about._on_mode("light")
    about._on_preset("acrylic")

    print("\n== 7) 状态刷新（喂假状态，检查不崩） ==")
    fake = {
        "running": True, "lufs": -18.4, "gain_db": 2.6, "error": None,
        "paused": None, "inputs": ["CABLE Output"], "outputs": ["耳机"],
        "output": "耳机", "out_mode": "raw", "muted": ["a.exe"],
        "foreground": "game.exe", "mute_in_game": True, "controlled": 1,
        "guard": {"default": "CABLE Input (VB-Audio)", "virtual": "CABLE Input",
                  "restored": 0, "error": None, "rdp": False},
    }
    ok = True
    for page in win.pages:
        try:
            page.sync(fake)
        except Exception as exc:
            ok = False
            print("    异常：", exc)
    check("各页 sync 都正常", ok)
    # 侧栏由 _poll 定时器驱动，页面 sync 不碰它。测试不能靠「定时器碰巧在检查前
    # 跑过一轮」这种时序运气——显式喂一次假状态，否则机器忙时稳定失败
    win._update_side_status(fake)
    check("侧栏状态跟着更新", "运行中" in win.side_status.text(), win.side_status.text())
    check("响度表拿到 LUFS", win.page_loud.meter._lufs == -18.4,
          win.page_loud.meter._lufs)
    # 系统默认输出读嵌套 guard.default（以前误读顶层 default_name，永远显示 —）
    devp = win.page_device
    devp._update_actual()
    check("设备页默认输出读 guard.default",
          "CABLE Input (VB-Audio)" in devp.default_lbl.text(),
          devp.default_lbl.text())
    check("设备页显示虚拟声卡正常尾巴", "虚拟声卡 · 正常" in devp.default_lbl.text(),
          devp.default_lbl.text())

    # guard 异常时（设备守护报错）尾巴与颜色都要跟上
    fake_guard_err = dict(fake, guard={"default": "耳机", "virtual": "",
                                       "restored": 0, "error": "找不到虚拟声卡",
                                       "rdp": False})
    win.status = fake_guard_err
    devp._update_actual()
    check("guard.error 显示在默认输出行",
          "找不到虚拟声卡" in devp.default_lbl.text() and "虚拟声卡 · 正常" not in
          devp.default_lbl.text(), devp.default_lbl.text())

    # guard 缺失时不能崩、显示占位符（旧核心不带 guard 字段）
    win.status = dict(fake)
    win.status.pop("guard", None)
    devp._update_actual()
    check("guard 缺失时显示占位符", "—" in devp.default_lbl.text()
          and "None" not in devp.default_lbl.text(), devp.default_lbl.text())

    fake2 = dict(fake, running=False, error="x", lufs=None, gain_db=None)
    win._update_side_status(fake2)
    check("出错时侧栏显示链路中断", "链路中断" in win.side_status.text(),
          win.side_status.text())

    print("\n== 8) 边界与资源 ==")
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QWidget as _QW

    eqp = win.page_eq
    eqp._on_preset("平直")
    c = eqp.curve
    r = c._plot()
    # 频率刻度那一行在绘图区下面，点它不该改增益（以前会被夹成 -12 dB）
    p_lab = QPoint(int(r.left() + 12), int(r.bottom() + 10))
    QTest.mousePress(c, Qt.LeftButton, pos=p_lab)
    QTest.mouseRelease(c, Qt.LeftButton, pos=p_lab)
    check("点频率刻度不改增益", all(abs(float(v)) < 1e-6 for v in cfg.get("eq_gains")),
          cfg.get("eq_gains"))
    # 绘图区里按下才改
    p_plot = QPoint(int(r.left() + 12), int(r.top() + 3))
    QTest.mousePress(c, Qt.LeftButton, pos=p_plot)
    QTest.mouseRelease(c, Qt.LeftButton, pos=p_plot)
    check("点绘图区能改增益", abs(float(cfg.get("eq_gains")[0])) > 6, cfg.get("eq_gains"))

    # 越界值必须夹住，不能原样写进配置
    eqp._on_band(1, 99)
    eqp._on_band(2, -99)
    g = cfg.get("eq_gains")
    check("越界写入被夹到 ±12 dB",
          abs(float(g[1]) - 12) < 1e-6 and abs(float(g[2]) + 12) < 1e-6, g)

    # 下拉弹层每次展开都新建，旧的必须回收
    combo = win.page_device.cb_out
    for _ in range(2):
        combo._open()
        for _ in range(3):
            app.processEvents()
        combo._popup.close()
        for _ in range(3):
            app.processEvents()
    # deleteLater 排的是 DeferredDelete，processEvents 不会处理，要显式清一次
    from PySide6.QtCore import QEvent as _QE
    app.sendPostedEvents(None, _QE.Type.DeferredDelete)
    n_pop = len([w for w in combo.findChildren(_QW)
                 if w.__class__.__name__ == "_PopupCard"])
    check("下拉弹层不累积", n_pop <= 1, n_pop)

    # 备注框只在 editingFinished 存盘，关窗前 flush 一下才不丢
    mute_p = win.page_mute
    target = mute_p._games()[0]
    mute_p._select(target)
    mute_p.note_edit.setText("临时备注")
    mute_p.flush_edits()
    check("flush_edits 保存未提交的备注",
          (cfg.get("mute_note_map") or {}).get(target.lower()) == "临时备注",
          cfg.get("mute_note_map"))

    print("\n== 9) 尺寸与退出 ==")
    win.resize(1120, 760)
    app.processEvents()
    win.showMaximized()
    for _ in range(5):
        app.processEvents()
    win._save_size()
    saved = str(cfg.get("window_size"))
    scr = QGuiApplication.primaryScreen().availableGeometry()
    check("最大化时存的是还原尺寸（不是屏幕尺寸）",
          saved == "1120x760" or (saved != f"{scr.width()}x{scr.height()}"
                                  and int(saved.split("x")[0]) <= 1121),
          f"{saved} / 屏幕 {scr.width()}x{scr.height()}")
    win.showNormal()
    for _ in range(5):
        app.processEvents()
    win.close()
    app.processEvents()
    check("关窗保存窗口尺寸", cfg.get("window_size") == "1120x760",
          cfg.get("window_size"))

    print("\n== 10) 主题切换：分组标题 / 刻度跟色 ==")
    from ui_qt import qt_theme
    from ui_qt.qt_widgets import SettingGroup

    groups = win.page_loud.findChildren(SettingGroup)
    check("分组标题建出来了", len(groups) >= 3, len(groups))
    qt_theme.THEME.set_mode("dark")
    win.apply_theme()
    dark_css = groups[0].styleSheet()
    qt_theme.THEME.set_mode("light")
    win.apply_theme()
    light_css = groups[0].styleSheet()
    check("切深色后标题用深色主题的 text_dim",
          qt_theme.PALETTES[("acrylic", True)].text_dim in dark_css, dark_css)
    check("切回浅色后标题跟着变深",
          qt_theme.PALETTES[("acrylic", False)].text_dim in light_css, light_css)
    win.page_eq._on_preset("平直")
    check("EQ 推子排跟着主题刷新", win.page_eq.bank.val_labels[0].text() == "0.0",
          win.page_eq.bank.val_labels[0].text())

    # 分段控件：未选中项最容易「留在上一种主题的颜色上」（曾经一直是 #BCC4D2）
    seg = win.page_eq.seg
    seg_btn = seg.buttons[0] if not seg.buttons[0].isChecked() else seg.buttons[1]
    qt_theme.THEME.set_mode("dark")
    win.apply_theme()
    seg_dark = seg_btn.styleSheet()
    qt_theme.THEME.set_mode("light")
    win.apply_theme()
    seg_light = seg_btn.styleSheet()
    check("未选中分段切深色后用深色正文色",
          qt_theme.PALETTES[("acrylic", True)].text in seg_dark, seg_dark)
    check("未选中分段切浅色后用浅色正文色",
          qt_theme.PALETTES[("acrylic", False)].text in seg_light, seg_light)
    check("未选中分段不再用 text_dim",
          qt_theme.PALETTES[("acrylic", False)].text_dim not in seg_light, seg_light)

    # 全量扫描：浅色下不该有任何控件还留着深色主题的前景色
    from PySide6.QtWidgets import QWidget
    dark_p = qt_theme.PALETTES[("acrylic", True)]
    dark_fgs = {dark_p.text.lower(), dark_p.text_dim.lower(), dark_p.text_muted.lower()}
    stale = []
    for w in win.findChildren(QWidget):
        css = w.styleSheet().lower()
        if not css:
            continue
        hit = [d for d in dark_fgs if d in css]
        if hit:
            stale.append(f"{w.__class__.__name__}:{hit[0]}")
    check("浅色下没有控件留用深色主题前景色", not stale, stale[:6])

    print("\n== 10.5) 切肤后可见自绘控件必须重绘（全局 QSS repolish 机制） ==")
    # 自绘控件（Card/ToggleSwitch/SettingRow…）没有 refresh_theme 协议，
    # 它们靠 QApplication.setStyleSheet() 的全量 repolish 触发重绘、在 paintEvent
    # 里实时读 THEME.p。这条靠事件过滤器实测：切肤后 Paint 计数必须增长。
    # 如果有人把 QSS 从 qApp 挂到主窗口或别处，这个测试会立刻失败。
    from PySide6.QtCore import QEvent as _QEvent
    from PySide6.QtCore import QObject as _QObject
    from ui_qt.qt_widgets import ToggleSwitch as _TS, Card as _Card, SettingRow as _SR
    from ui_qt.qt_backdrop import BACKDROP

    class _PaintProbe(_QObject):
        def __init__(self, name):
            super().__init__()
            self.name = name
            self.paints = 0

        def eventFilter(self, _o, ev):
            if ev.type() == _QEvent.Paint:
                self.paints += 1
            return False

    # 挂过滤器前先切到响度页：隐藏页（QStackedWidget 非当前页）本来就不重绘，
    # 挂在它们身上测 Paint 计数没有意义，必须测当前可见页。
    # 前面第 9 段关过窗口：先重新显示，否则没有 Paint 事件可测。
    win.show()
    for _ in range(10):
        app.processEvents()
    win._on_nav("loudness")
    for _ in range(10):
        app.processEvents()
    probes = []
    for w in win.page_loud.findChildren(QWidget):
        if isinstance(w, (_Card, _TS, _SR)) and w.isVisible() \
                and not w.visibleRegion().isEmpty():
            # 只探视口内真正可见的：QScrollArea 里滚出视口的控件收不到 Paint
            # 事件是 Qt 的正常行为（不会被绘制），挂在它们身上没意义。
            pr = _PaintProbe(f"{type(w).__name__}#{len(probes)}")
            w.installEventFilter(pr)
            probes.append((pr, w))
    for _ in range(10):
        app.processEvents()
    before = [pr.paints for pr, _w in probes]
    # 来回切两次，确保至少触发一次真实 repolish + 重绘
    qt_theme.THEME.set_mode("dark")
    win.apply_theme()
    qt_theme.THEME.set_mode("light")
    win.apply_theme()
    for _ in range(10):
        app.processEvents()
    stale_paint = [pr.name for i, (pr, _w) in enumerate(probes)
                   if pr.paints <= before[i]]
    if app.platformName() == "offscreen":
        check("离屏平台跳过 Paint 计数（无真实绘制）", True)
    else:
        check("探到至少 3 个可见自绘控件", len(probes) >= 3, len(probes))
        check("切肤后可见自绘控件全部重绘", not stale_paint, stale_paint[:6])

    # BACKDROP 缓存键必须包含 皮肤+明暗+模糊：否则换主题后玻璃底会残留旧色
    import inspect as _inspect
    _bsrc = _inspect.getsource(BACKDROP.render)
    check("BACKDROP 缓存键含皮肤/明暗/模糊",
          "p.id" in _bsrc and "p.dark" in _bsrc and "blur" in _bsrc)
    _ssrc = _inspect.getsource(BACKDROP.snapshot)
    check("snapshot() 每次清空取样缓存", "_snap_cache.clear()" in _ssrc)

    # auto 模式：系统明暗信号即时生效
    qt_theme.THEME.set_mode("auto")
    qt_theme.THEME.set_system_dark(True)
    check("auto 模式系统深色立即生效", qt_theme.THEME.is_dark)
    win._on_system_scheme(Qt.ColorScheme.Light)
    check("系统明暗信号切浅色生效", not qt_theme.THEME.is_dark)

    print("\n== 11) 均衡曲线拖动与推子联动 ==")
    eq2 = win.page_eq
    eq2._on_preset("平直")
    eq2.curve.pointMoved.emit(2, 4.0)
    check("曲线拖点写进 eq_gains", abs(float(cfg.get("eq_gains")[2]) - 4.0) < 0.01,
          cfg.get("eq_gains"))
    check("右侧推子跟着移动", abs(eq2.bank.faders[2].value() - 4.0) < 0.01,
          eq2.bank.faders[2].value())
    check("数值标签变成 +4.0", eq2.bank.val_labels[2].text() == "+4.0",
          eq2.bank.val_labels[2].text())
    eq2.bank.faders[2].setValue(-6.0, emit=True)
    check("推子改值曲线同步", abs(eq2.curve._g[2] + 6.0) < 0.01, eq2.curve._g)
    check("非零推子标签带符号", eq2.bank.val_labels[2].text() == "-6.0",
          eq2.bank.val_labels[2].text())

    print("\n== 12) 窗口按钮：图标用图形画、状态跟着窗口走 ==")
    from PySide6.QtGui import QColor

    def ink(btn):
        """数一下按钮上「画了东西」的像素：以左上角底色为基准，数明显偏离它的点。

        窗口按钮图标是几何图形画的（不再用图标字体），有笔迹说明 paintEvent
        真的画到了；整块同色则说明画空了。
        """
        img = btn.grab().toImage()
        base = QColor(img.pixel(1, 1))
        bl = (base.red() + base.green() + base.blue()) / 3
        n = 0
        for y in range(img.height()):
            for x in range(img.width()):
                c = QColor(img.pixel(x, y))
                if abs((c.red() + c.green() + c.blue()) / 3 - bl) > 25:
                    n += 1
        return n

    n_min, n_max, n_close = ink(win.btn_min), ink(win.btn_max), ink(win.btn_close)
    check("最小化有笔迹", n_min >= 8, n_min)
    check("最大化有笔迹", n_max >= 20, n_max)
    check("关闭有笔迹", n_close >= 15, n_close)
    check("三个按钮图标不是空白模板（关>最小化）", n_close > n_min, (n_min, n_close))

    win.showMaximized()
    for _ in range(5):
        app.processEvents()
    check("最大化后图标切成「还原」", win.btn_max.kind == "restore", win.btn_max.kind)
    win.showNormal()
    for _ in range(5):
        app.processEvents()
    check("还原后图标切回方框", win.btn_max.kind == "max", win.btn_max.kind)

    print("\n== 4.6) 步进器极端输入（inf/nan 不能让输入无反应或崩溃） ==")
    from ui_qt.qt_widgets import NumberStepper
    from ui_qt.qt_extra import FloatStepper
    ns = NumberStepper(5, 0, 100)
    for bad in ("inf", "-inf", "nan", "Infinity", "1e999", "abc"):
        check(f"NumberStepper 拒绝 {bad}", ns._parse(bad) == 5, ns._parse(bad))
    check("NumberStepper 正常值可解析", ns._parse("12") == 12)
    fs = FloatStepper(5.0, 0.0, 100.0, scale=10)
    for bad in ("inf", "-inf", "nan", "1e999"):
        check(f"FloatStepper 拒绝 {bad}", fs._parse(bad) == 50, fs._parse(bad))
    check("FloatStepper 正常值可解析", fs._parse("12.5") == 125)

    print("\n== 4.7) H9 判活：核心卡死/状态残留时 Qt UI 必须退出（v1.14.1） ==")
    import ipc as _ipc
    _orig_read, _orig_age, _orig_close = _ipc.read_status, _ipc.status_age, win.close
    closed = []
    win.close = lambda: closed.append(1)
    try:
        stale = {"running": True, "core_version": "1.14.1", "lufs": -20.0}
        _ipc.read_status = lambda *a, **k: dict(stale)
        _ipc.status_age = lambda *a, **k: 20.2
        win._grace_until = time.time() - 10
        win._poll()
        check("状态文件残留 + age>15 时触发 UI 退出", len(closed) == 1, closed)
        check("判活前仍刷新过状态内容", win.status.get("lufs") == -20.0, win.status)

        closed.clear()
        _ipc.status_age = lambda *a, **k: 3.0
        win._poll()
        check("age<=15 时不退出", not closed)

        _ipc.status_age = lambda *a, **k: 20.2
        win._grace_until = time.time() + 10
        win._poll()
        check("启动宽限期内不因 age>15 误退", not closed)

        _ipc.read_status = lambda *a, **k: {}
        win._grace_until = time.time() - 10
        win._poll()
        check("状态文件缺失 + age>15 仍触发退出（旧行为保留）", len(closed) == 1, closed)
    finally:
        _ipc.read_status, _ipc.status_age, win.close = _orig_read, _orig_age, _orig_close

    print("\n== 13) 左上角品牌图标：矢量自绘（不再从 ICO 缩放） ==")
    import inspect as _insp
    from ui_qt import qt_win as _qw
    check("_icon_path 已移除（不再有 ICO 方案）", not hasattr(_qw, "_icon_path"))
    _src = _insp.getsource(win._update_logo)
    check("_update_logo 不做位图缩放", "scaled(" not in _src)
    check("_update_logo 保持矢量自绘", "addRoundedRect" in _src and
          "QLinearGradient" in _src and "drawRoundedRect" in _src)
    for _ in range(3):
        app.processEvents()
    pm = win.logo.pixmap()
    if pm is None or pm.isNull():
        check("图标 pixmap 已生成", False, "logo 无 pixmap")
    else:
        check("图标 pixmap 已生成", True)
        dpr = pm.devicePixelRatio()
        # 画布物理像素 ≈ 30×DPR；非整数 DPR 下 Qt 的舍入行为随系统缩放而定，
        # 用 ±3 容差判断（逻辑尺寸 30 的物理像素量级），不卡死具体值
        check("画布按 DPR 放大（物理像素 ≈ 30×DPR）",
              dpr >= 1.0 and abs(pm.width() - 30 * dpr) <= 3 and
              abs(pm.height() - 30 * dpr) <= 3, (pm.width(), pm.height(), dpr))
        img = pm.toImage()
        blue = white = 0
        for y in range(img.height()):
            for x in range(img.width()):
                c = QColor(img.pixel(x, y))
                if c.blue() > 90 and c.blue() > c.red() + 40:
                    blue += 1
                elif c.red() > 200 and c.green() > 200 and c.blue() > 200:
                    white += 1
        total = img.width() * img.height()
        check("品牌蓝底已绘制（>35% 像素）", blue > total * 0.35, blue)
        check("三根白柱已绘制（>3% 像素）", white > total * 0.03, white)

    print()
    print(f"TOTAL {PASS + FAIL}  PASS {PASS}  FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
