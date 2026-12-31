# -*- coding: utf-8 -*-
"""音频均衡器的 Qt 主窗口。

骨架与「自动化更新器」一致：无边框窗口 + 壁纸模糊背景 + 226px 侧栏 +
46px 标题行 + 页面栈。拖动 / 双击最大化 / Win+方向键贴边 / 四周缩放全部
由系统处理（Qt 的 FramelessWindowHint 仍然保留原生缩放与贴边）。

界面进程只读状态文件、写配置文件；音频链路在核心进程里。
"""

from __future__ import annotations

import ctypes
import os
import threading
import time

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, QTimer, Signal, QObject
from PySide6.QtGui import (QColor, QFont, QGuiApplication, QLinearGradient,
                           QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import (QAbstractSpinBox, QApplication, QHBoxLayout, QLabel,
                               QLineEdit, QPlainTextEdit, QPushButton,
                               QStackedWidget, QTextEdit, QVBoxLayout, QWidget)

import ipc
from config import sched_phase
from presets import APP_TITLE, VERSION, eq_spec_for
from .qt_backdrop import BACKDROP
from .qt_pages import (AboutPage, DevicePage, EqPage, LoudnessPage, MutePage,
                       ProgramPage)
from .qt_theme import THEME, build_qss, qc, rgba, tint
from .qt_widgets import NavButton, Toast

NAV = [("loudness", "volume", "响度均衡"),
       ("eq", "eq", "频率均衡"),
       ("mute", "mute", "自动静音"),
       ("program", "rocket", "程序增强"),
       ("device", "audio", "音频设备"),
       ("about", "info", "关于")]
NAV_ORDER = [k for k, _i, _t in NAV]
NAV_TITLE = {k: t for k, _i, t in NAV}

SIDE_W = 226
HEADER_H = 46


def set_rounded_corners(hwnd: int) -> None:
    """Win11 原生圆角（Win10 上调用无效，忽略即可）。"""
    try:
        pref = ctypes.c_int(2)      # DWMWCP_ROUND
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd), ctypes.c_int(33),
            ctypes.byref(pref), ctypes.sizeof(pref))
    except Exception:
        pass


class WinBtn(QPushButton):
    """自绘窗口按钮：最小化 / 最大化 / 关闭。"""

    def __init__(self, kind: str, tip: str, parent=None):
        super().__init__(parent)
        self.kind = kind
        self.setToolTip(tip)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(38, 28)
        self.setFlat(True)
        self.setFocusPolicy(Qt.NoFocus)
        self._hover = False

    def set_kind(self, kind: str) -> None:
        if kind != self.kind:
            self.kind = kind
            self.update()

    def enterEvent(self, e):
        self._hover = True
        self.update()

    def leaveEvent(self, e):
        self._hover = False
        self.update()

    def paintEvent(self, _e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(r, 6, 6)
        if self._hover:
            if self.kind == "close":
                painter.fillPath(path, qc(p.danger, 0.92))
            else:
                painter.fillPath(path, qc("#FFFFFF" if p.dark else "#000000", 0.10))

        # 三个图标都用几何图形画，不用 Segoe 图标字体：
        # 字体里 E921 / E922 / E711 各自的笔画粗细与字面尺寸并不一致（横线偏细、
        # 方框偏大），小字号下还会被 ClearType 染色，同一排按钮看起来有深有浅、
        # 有蓝边。这里统一 1.15px 圆头线 + 同一个颜色，三个按钮才是一套的。
        if self.kind == "close" and self._hover:
            col = QColor(p.accent_on)
        else:
            col = QColor(p.text if self._hover else p.text_dim)
        pen = QPen(col, 1.15)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        cx = r.center().x()
        cy = r.center().y()
        s = 4.2
        if self.kind == "min":
            painter.drawLine(QPointF(cx - s, cy + 0.6), QPointF(cx + s, cy + 0.6))
        elif self.kind == "max":
            painter.drawRect(QRectF(cx - s, cy - s, s * 2, s * 2))
        elif self.kind == "restore":
            painter.drawRect(QRectF(cx - s + 1.8, cy - s - 0.8,
                                    s * 2 - 1.8, s * 2 - 1.8))
            painter.drawRect(QRectF(cx - s - 0.8, cy - s + 1.8,
                                    s * 2 - 1.8, s * 2 - 1.8))
        elif self.kind == "close":
            painter.drawLine(QPointF(cx - s, cy - s), QPointF(cx + s, cy + s))
            painter.drawLine(QPointF(cx + s, cy - s), QPointF(cx - s, cy + s))
        painter.end()


class _Bridge(QObject):
    """后台线程 → 主线程的信号桥（Qt 控件只能在主线程碰）。"""

    show_requested = Signal()
    quit_requested = Signal()


class MainWindow(QWidget):
    def __init__(self, config, start_hidden: bool = False):
        super().__init__()
        self.cfg = config
        self.status: dict = {}
        self._quitting = False
        self._dragging = False
        self._drag_pos = QPoint()
        self._bg = None
        self._grace_until = time.time() + 12.0
        self._mtime = 0.0
        self._last_st = 0.0
        # 核心版本不一致只提示一次（每 250ms 弹一次会盖住真正的操作反馈）
        self._core_ver_warned = False

        THEME.set_preset(str(config.get("ui_preset", "acrylic") or "acrylic"))
        mode = str(config.get("ui_theme", "auto") or "auto")
        THEME.set_mode(mode if mode in ("auto", "light", "dark") else "auto")
        THEME.set_blur(True)

        self.setWindowTitle(APP_TITLE)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window | Qt.WindowMinMaxButtonsHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)

        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else None
        # 最小尺寸按「两列参数卡各留 400px」反推：226 侧栏 + 44 边距 + 2×400 + 10 间距
        # ≈ 1080，宽屏上允许多一点。原来是 940，是从 Tk 版抄来的，Qt 的控件内边距更大，
        # 同样的宽度会明显拥挤。
        self._min_w = min(1060, max(900, int(avail.width() * 0.9))) if avail else 1060
        self._min_h = min(700, max(560, int(avail.height() * 0.86))) if avail else 700
        self.setMinimumSize(self._min_w, self._min_h)
        w, h = self._saved_size()
        self.resize(w, h)
        if avail:
            self.move(avail.left() + (avail.width() - w) // 2,
                      avail.top() + max(0, (avail.height() - h) // 2))

        self._build_ui()
        self._sync_system_theme()
        self._apply_theme()
        try:
            QGuiApplication.styleHints().colorSchemeChanged.connect(self._on_system_scheme)
        except Exception:
            pass

        self.toast = Toast(self)

        # 状态轮询（250ms）与配置轮询（400ms）
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(250)
        self._poll_timer.timeout.connect(self._poll)
        self._poll_timer.start()
        self._cfg_timer = QTimer(self)
        self._cfg_timer.setInterval(400)
        self._cfg_timer.timeout.connect(self._poll_config)
        self._cfg_timer.start()

        # 定时情景（v1.14.17）：每 30 秒判断一次是否进入 / 离开预设窗口。
        # 启动后的第一次只记录相位、不补切 —— 半夜开机不该突然套用夜间档。
        self._sched_phase = None
        self._sched_timer = QTimer(self)
        self._sched_timer.setInterval(30_000)
        self._sched_timer.timeout.connect(self._sched_tick)
        self._sched_timer.start()

        self._bg_timer = QTimer(self)
        self._bg_timer.setSingleShot(True)
        self._bg_timer.setInterval(140)
        self._bg_timer.timeout.connect(self._rebuild_backdrop)

        self._bridge = _Bridge()
        self._bridge.show_requested.connect(self._on_show_requested)
        self._bridge.quit_requested.connect(self.close)
        threading.Thread(target=self._watch_events, daemon=True).start()

        QTimer.singleShot(300, self._poll)
        # 全局快捷键（v1.14.18）：配置变化时自动重注册（_poll 每拍幂等检查）
        from hotkeys import HotkeyManager
        self._hk = HotkeyManager(self)
        self._hk.triggered.connect(self._on_hotkey)
        self._hk_sig = None
        self._apply_hotkeys()
        if start_hidden:
            self.hide()

    # ---------------------------------------------------------------- 构建
    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 侧栏
        self.side = QWidget(self)
        self.side.setFixedWidth(SIDE_W)
        sl = QVBoxLayout(self.side)
        sl.setContentsMargins(14, 14, 10, 14)
        sl.setSpacing(4)

        brand = QWidget()
        bl = QHBoxLayout(brand)
        bl.setContentsMargins(6, 6, 6, 10)
        bl.setSpacing(10)
        self.logo = QLabel()
        self.logo.setFixedSize(30, 30)
        bl.addWidget(self.logo)
        bcol = QVBoxLayout()
        bcol.setSpacing(0)
        self.brand_name = QLabel(APP_TITLE)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(13)
        f.setWeight(QFont.DemiBold)
        self.brand_name.setFont(f)
        self.brand_ver = QLabel(f"v{VERSION}")
        f2 = QFont("Microsoft YaHei UI")
        f2.setPixelSize(11)
        self.brand_ver.setFont(f2)
        bcol.addWidget(self.brand_name)
        bcol.addWidget(self.brand_ver)
        bl.addLayout(bcol)
        bl.addStretch(1)
        sl.addWidget(brand)
        for w in [brand] + brand.findChildren(QWidget):
            w.installEventFilter(self)

        self.nav_group = []
        for key, icon, text in NAV:
            btn = NavButton(key, icon, text)
            btn.clicked.connect(self._on_nav)
            self.nav_group.append(btn)
            sl.addWidget(btn)
        sl.addStretch(1)

        self.side_status = QLabel("")
        fs = QFont("Microsoft YaHei UI")
        fs.setPixelSize(11)
        self.side_status.setFont(fs)
        self.side_status.setTextFormat(Qt.RichText)
        self.side_status.setWordWrap(True)
        self.side_status.setContentsMargins(10, 0, 6, 4)
        sl.addWidget(self.side_status)

        self.theme_btn = QPushButton("切换明暗")
        self.theme_btn.setObjectName("ghost")
        self.theme_btn.setCursor(Qt.PointingHandCursor)
        self.theme_btn.setFixedHeight(32)
        self.theme_btn.clicked.connect(self._toggle_quick_theme)
        sl.addWidget(self.theme_btn)
        root.addWidget(self.side)

        # 右侧
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)

        self.header = QWidget()
        self.header.setFixedHeight(HEADER_H)
        self.header.setMouseTracking(True)
        hl = QHBoxLayout(self.header)
        hl.setContentsMargins(22, 6, 6, 0)
        hl.setSpacing(2)
        self.page_title = QLabel(NAV_TITLE["loudness"])
        fpt = QFont("Microsoft YaHei UI")
        fpt.setPixelSize(15)
        fpt.setWeight(QFont.DemiBold)
        self.page_title.setFont(fpt)
        hl.addWidget(self.page_title)
        hl.addStretch(1)
        self.btn_min = WinBtn("min", "最小化")
        self.btn_max = WinBtn("max", "最大化")
        self.btn_close = WinBtn("close", "关闭")
        for b in (self.btn_min, self.btn_max, self.btn_close):
            hl.addWidget(b, 0, Qt.AlignTop)
        self.btn_min.clicked.connect(self.showMinimized)
        self.btn_max.clicked.connect(self._toggle_max)
        self.btn_close.clicked.connect(self.close)
        rl.addWidget(self.header)
        for w in [self.header, self.page_title]:
            w.installEventFilter(self)

        self.stack = QStackedWidget()
        rl.addWidget(self.stack, 1)
        root.addWidget(right, 1)

        self.page_loud = LoudnessPage(self)
        self.page_eq = EqPage(self)
        self.page_mute = MutePage(self)
        self.page_program = ProgramPage(self)
        self.page_device = DevicePage(self)
        self.page_about = AboutPage(self)
        self.pages = [self.page_loud, self.page_eq, self.page_mute,
                      self.page_program, self.page_device, self.page_about]
        for p in self.pages:
            self.stack.addWidget(p)

        self._on_nav("loudness")

    # ---------------------------------------------------------------- 主题
    def _sync_system_theme(self) -> None:
        try:
            dark = QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
        except Exception:
            dark = False
        THEME.set_system_dark(dark)

    def _on_system_scheme(self, scheme) -> None:
        THEME.set_system_dark(scheme == Qt.ColorScheme.Dark)
        if THEME.mode == "auto":
            self._apply_theme()

    def _toggle_quick_theme(self) -> None:
        nxt = {"auto": "light", "light": "dark", "dark": "auto"}.get(THEME.mode, "auto")
        THEME.set_mode(nxt)
        self.cfg.set("ui_theme", nxt)
        self._apply_theme()
        self.page_about.sync_from_config()

    def apply_theme(self) -> None:
        """供页面调用（关于页换皮肤 / 明暗）。"""
        self._apply_theme()

    def _apply_theme(self) -> None:
        p = THEME.p
        app = QApplication.instance()
        if app is not None:
            # 必须挂在 qApp 上：QToolTip 是原生弹层，挂在主窗口上读不到 QSS
            app.setStyleSheet(build_qss(p))
        mode_txt = {"auto": "跟随系统", "light": "浅色",
                    "dark": "深色"}.get(THEME.mode, "跟随系统")
        self.theme_btn.setText("主题：" + mode_txt)
        tint(self.brand_name, p.text)
        tint(self.brand_ver, p.text_muted)
        tint(self.page_title, p.text)
        tint(self.side_status, p.text_muted)
        for b in (self.btn_min, self.btn_max, self.btn_close):
            b.update()
        for nav in self.nav_group:
            nav.update()
        self._update_logo()
        for page in getattr(self, "pages", []):
            try:
                page.refresh_theme()
            except Exception:
                pass
        self._update_background()
        self.update()

    def _update_logo(self) -> None:
        """左上角品牌图标：矢量自绘（蓝色圆角方 + 三根白柱），与托盘 / exe
        图标同形同色。不用 QPixmap(ico) 缩放 —— ICO 是 256px 位图，缩到 30px
        又没按 DPR 放大，边缘就糊了（2026-12 反馈）。矢量画在逻辑坐标上，
        再按 DPR 放大画布，任何缩放级别都清晰。"""
        dpr = self.devicePixelRatioF() or 1.0
        size = 30
        # 画布按 DPR 放大（物理像素），内容仍按 30x30 逻辑坐标画，Qt 以
        # 矢量方式光栅化，边缘不会糊
        pm = QPixmap(int(size * dpr), int(size * dpr))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(0, 0, size, size)
        path = QPainterPath()
        path.addRoundedRect(rect, 8, 8)
        # 底：品牌固定蓝（与 icon.ico / 托盘图标同款，不随主题变色）
        g = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        g.setColorAt(0, QColor(76, 132, 255))
        g.setColorAt(1, QColor(37, 99, 235))
        painter.fillPath(path, g)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(255, 255, 255, 245))
        for x, top, bot in ((6.5, 12, 23), (13.0, 7, 23), (19.5, 10, 23)):
            painter.drawRoundedRect(QRectF(x, top, 4, bot - top), 1.6, 1.6)
        painter.end()
        self.logo.setPixmap(pm)

    # ---------------------------------------------------------------- 背景
    def _update_background(self) -> None:
        try:
            set_rounded_corners(int(self.winId()))
        except Exception:
            pass
        self._rebuild_backdrop()

    def _rebuild_backdrop(self) -> None:
        try:
            pos = self.mapToGlobal(QPoint(0, 0))
            self._bg = BACKDROP.render(THEME.p, (self.width(), self.height()), pos,
                                       THEME.blur_active)
        except Exception:
            self._bg = None
        self.update()

    def paintEvent(self, _e) -> None:
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, 16, 16)
        painter.setClipPath(path)
        if self._bg is not None:
            painter.drawPixmap(0, 0, self._bg)
        else:
            painter.fillPath(path, qc(p.bg))
        painter.fillRect(QRectF(0, 0, self.side.width(), self.height()),
                         qc(p.sidebar, 0.05 if p.dark else 0.5))
        painter.setClipping(False)
        painter.setPen(QPen(qc(p.border, 0.11 if p.dark else 0.08), 1))
        painter.drawPath(path)
        painter.end()

    def showEvent(self, e):
        super().showEvent(e)
        QTimer.singleShot(30, self._update_background)

    def moveEvent(self, e):
        super().moveEvent(e)
        if hasattr(self, "_bg_timer"):
            self._bg_timer.start()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if hasattr(self, "toast"):
            self.toast.move((self.width() - self.toast.width()) // 2,
                            self.height() - self.toast.height() - 26)
        if hasattr(self, "_bg_timer"):
            self._bg_timer.start()

    # ---------------------------------------------------------------- 窗口行为
    def changeEvent(self, e):
        super().changeEvent(e)
        # 最大化 / 还原图标跟着真实窗口状态走：不只是按钮点击（双击标题栏、
        # 系统菜单、开机直接以最大化启动都算），否则会出现「已经最大化了，
        # 右上角还是方框」这种对不上的状态。
        if e.type() == QEvent.WindowStateChange and hasattr(self, "btn_max"):
            self.btn_max.set_kind("restore" if self.isMaximized() else "max")

    def _toggle_max(self) -> None:
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()
        self.btn_max.set_kind("restore" if self.isMaximized() else "max")

    def eventFilter(self, obj, ev):
        t = ev.type()
        if t == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton:
            gp = ev.globalPosition().toPoint()
            if self.mapFromGlobal(gp).y() < HEADER_H + 2:
                self._dragging = True
                self._drag_pos = gp - self.frameGeometry().topLeft()
        elif t == QEvent.MouseMove and self._dragging:
            if not self.isMaximized():
                self.move(ev.globalPosition().toPoint() - self._drag_pos)
        elif t == QEvent.MouseButtonRelease:
            self._dragging = False
        elif t == QEvent.MouseButtonDblClick:
            gp = ev.globalPosition().toPoint()
            if self.mapFromGlobal(gp).y() < HEADER_H + 2:
                self._toggle_max()
                return True
        return super().eventFilter(obj, ev)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton and e.position().y() < HEADER_H + 2:
            self._dragging = True
            self._drag_pos = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._dragging and not self.isMaximized():
            self.move(e.globalPosition().toPoint() - self._drag_pos)
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._dragging = False
        super().mouseReleaseEvent(e)

    def mouseDoubleClickEvent(self, e):
        if e.position().y() < HEADER_H + 2:
            self._toggle_max()
        super().mouseDoubleClickEvent(e)

    # ---------------------------------------------------------------- 导航
    def _on_nav(self, key: str) -> None:
        if key not in NAV_ORDER:
            return
        self.stack.setCurrentIndex(NAV_ORDER.index(key))
        for nav in self.nav_group:
            nav.set_active(nav.key == key)
        self.page_title.setText(NAV_TITLE.get(key, ""))
        if key == "device":
            self.page_device.sync(self.status)
        elif key == "program":
            # 进入「程序增强」页时刷新音效下拉（可能刚在频率均衡页增删了自定义预设）
            try:
                self.page_program.sync_from_config()
            except Exception:
                pass

    # ---------------------------------------------------------------- 状态
    def _poll(self) -> None:
        try:
            st = ipc.read_status()
        except Exception:
            st = None
        if st:
            self.status = st
            self._check_core_version(st)
            for page in self.pages:
                try:
                    page.sync(st)
                except Exception:
                    pass
            self._update_side_status(st)
        # 判活必须无条件执行（v1.14.1 修复 H9）：旧逻辑挂在 `elif` 上，
        # 状态文件残留时 st 恒非空，age 永远不会被检查 —— 核心卡死/退出后
        # 界面会一直显示冻结状态。与 Tk 版 ui_main.py 的语义对齐。
        if time.time() > self._grace_until:
            try:
                age = ipc.status_age()
            except Exception:
                age = 0
            if age > 15:
                # 核心没了/卡死：界面跟着退（与 Tk 版一致）
                self.close()
        try:
            self._apply_hotkeys()      # 幂等：只在配置变化时重注册
        except Exception:
            pass

    # ------------------------------------------------------------ 全局快捷键
    def _apply_hotkeys(self) -> None:
        mapping = {}
        for k in ("hotkey_toggle", "hotkey_mute", "hotkey_next_preset"):
            v = str(self.cfg.get(k, "") or "").strip()
            if v:
                mapping[k] = v
        sig = tuple(sorted(mapping.items()))
        if sig == getattr(self, "_hk_sig", None):
            return
        self._hk_sig = sig
        self._hk.apply(mapping)
        got = set(self._hk.registered_names())
        failed = [mapping[k] for k in mapping if k not in got]
        if failed:
            self.notify("快捷键被系统占用或无效：%s" % "、".join(failed), ok=False)

    def _on_hotkey(self, name: str) -> None:
        if name == "hotkey_toggle":
            cur = bool(self.cfg.get("enabled", True))
            self.cfg.update({"enabled": not cur}, force=True)
            self.notify("响度均衡：%s" % ("已开启" if not cur else "已关闭"))
        elif name == "hotkey_mute":
            cur = bool(self.cfg.get("mute_enabled", True))
            self.cfg.update({"mute_enabled": not cur}, force=True)
            self.notify("自动静音：%s" % ("已开启" if not cur else "已关闭"))
        elif name == "hotkey_next_preset":
            self._cycle_eq_preset()

    def _cycle_eq_preset(self) -> None:
        """在全部 EQ 预设（内置 + 我的预设）间循环切换并开启频率均衡。"""
        from presets import EQ_PRESETS
        customs = self.cfg.get("eq_custom_presets")
        customs = customs if isinstance(customs, dict) else {}
        names = ([n for n, _s, _d in EQ_PRESETS if n != "自定义"]
                 + [str(k) for k in customs.keys()])
        if not names:
            return
        cur = str(self.cfg.get("eq_preset", "") or "")
        try:
            i = names.index(cur)
        except ValueError:
            i = -1
        name = names[(i + 1) % len(names)]
        spec = eq_spec_for(name, customs)
        if spec is None:
            spec = [0.0] * 10
        self.cfg.update({"eq_gains": list(spec), "eq_preset": name,
                         "eq_enabled": True}, force=True)
        self.notify("EQ 预设：%s" % name)

    def _check_core_version(self, st: dict) -> None:
        """界面与核心版本不一致时提示一次。

        升级覆盖 exe 时旧核心通常还在托盘里跑（它正持有 CABLE 设备），新界面
        连上去看到的是旧核心写的状态：新字段缺失、旧字段语义不同，用户看到
        的是「新功能点了没反应」。这里只做提示，不强制重启 —— 重启核心会打断
        正在处理的音频，什么时候重启交给用户决定。
        """
        if self._core_ver_warned:
            return
        ver = st.get("core_version")
        if not isinstance(ver, str) or not ver or ver == VERSION:
            return
        self._core_ver_warned = True
        try:
            self.toast.show_text("核心仍在运行旧版本 v%s，请从托盘退出后重新打开" % ver,
                                 ok=False)
        except Exception:
            pass

    def _update_side_status(self, st: dict) -> None:
        p = THEME.p
        running = bool(st.get("running"))
        err = st.get("error")
        paused = st.get("paused")
        if err:
            color, text = p.danger, "链路中断"
        elif paused == "rdp":
            color, text = p.warning, "远程桌面 · 已暂停（声音归本机）"
        elif not running:
            color, text = p.danger, "未运行"
        else:
            color, text = p.success, "运行中"
        lufs = st.get("lufs")
        sub = ""
        try:
            if running and lufs is not None:
                v = float(lufs)
                # 引擎在没有节目时返回 -70（门控下限）。直接显示「-70.0 LUFS」
                # 会让人以为链路坏了，这里换成「无节目」。
                sub = "无节目" if v <= -69.5 else f"{v:+.1f} LUFS"
        except (TypeError, ValueError):
            sub = ""
        if sub:
            text = f"{text}<br><span style='color:{rgba(p.text_muted, 1.0)}'>{sub}</span>"
        self.side_status.setText(
            f"<span style='color:{rgba(color, 1.0)}'>●</span> {text}")
        # 出错时把完整原因挂在提示里：侧栏只显示「链路中断」，悬停可看是哪个
        # 设备被独占 / 还是别的错误（状态文件里的 error 文本）。
        try:
            self.side_status.setToolTip(str(err) if err else "")
        except Exception:
            pass

    def _sched_tick(self) -> None:
        """定时情景：进入预设窗口套用开始预设，离开时套用结束预设。

        只在相位真正变化的那一刻动作；窗口内用户手动换预设不会被拉回去，
        下一次相位切换才再接管。时间串非法时不动作（等用户在界面改好）。
        """
        cfg = self.cfg
        if not bool(cfg.get("sched_enabled", False)):
            self._sched_phase = None
            return
        now = time.localtime()
        # 周末独立规则（v1.14.18）：开启且今天周六 / 周日时用 sched_weekend_* 这套
        wk = (bool(cfg.get("sched_weekend_enabled", False))
              and now.tm_wday >= 5)
        pfx = "sched_weekend_" if wk else "sched_"
        ph = sched_phase(now.tm_hour * 60 + now.tm_min,
                         str(cfg.get(pfx + "start", "") or ""),
                         str(cfg.get(pfx + "end", "") or ""))
        if ph is None or ph == self._sched_phase:
            return
        first = self._sched_phase is None
        self._sched_phase = ph
        if first:
            return                      # 启动只认相位，不补切
        key = pfx + ("start_preset" if ph == "night" else "end_preset")
        name = str(cfg.get(key, "") or "").strip()
        if not name:
            return                      # 该时刻没配预设 = 不切换
        spec = eq_spec_for(name, cfg.get("eq_custom_presets"))
        if spec is None:
            spec = [0.0] * 10           # 「平直」或配置里预设已被删 → 全零兜底
        try:
            cfg.update({"eq_gains": list(spec), "eq_preset": name}, force=True)
        except Exception:
            return
        self.notify("定时情景：已切换到「%s」" % name)

    def _poll_config(self) -> None:
        try:
            m = os.path.getmtime(self.cfg.path)
        except OSError:
            return
        if not self._mtime:
            self._mtime = m
            return
        if m == self._mtime:
            return
        # 自己还有没落盘的改动时先别重载：用户刚拖的滑块会被核心写出的旧值盖掉。
        # 注意这里**不能**先推进 _mtime——否则这次外部改动被吞掉，等改动落盘 /
        # 焦点离开后 mtime 已经相等，永远不再重载（界面一直停在旧值）。
        try:
            if self.cfg.is_dirty():
                return
        except Exception:
            pass
        # 正在输入框里打字时不要重设控件（会清掉用户没提交的内容）。
        # 只认真正的文本输入控件：QPushButton 等也有 .text() 方法，用 hasattr
        # 会把「刚点过按钮」误判成正在打字，导致热重载整个失效。
        fw = QApplication.focusWidget()
        if isinstance(fw, (QLineEdit, QPlainTextEdit, QTextEdit, QAbstractSpinBox)):
            return
        self._mtime = m
        try:
            if self.cfg.load():
                for page in self.pages:
                    try:
                        page.sync_from_config()
                    except Exception:
                        pass
        except Exception:
            pass

    # ---------------------------------------------------------------- 事件
    def _watch_events(self) -> None:
        show = ipc.create_event(ipc.EV_UI_SHOW)
        quit_ev = ipc.create_event(ipc.EV_UI_QUIT)
        if not show and not quit_ev:
            return
        k32 = ctypes.windll.kernel32
        k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        k32.WaitForSingleObject.restype = ctypes.c_uint
        while not self._quitting:
            try:
                for h, sig in ((show, self._bridge.show_requested),
                               (quit_ev, self._bridge.quit_requested)):
                    if h and k32.WaitForSingleObject(h, 0) == 0:
                        sig.emit()
            except Exception:
                pass
            time.sleep(0.05)

    def _on_show_requested(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    # ---------------------------------------------------------------- 尺寸
    def _saved_size(self) -> tuple[int, int]:
        raw = str(self.cfg.get("window_size", "") or "")
        try:
            w, h = raw.lower().split("x")
            w, h = int(w), int(h)
            if 600 <= w <= 6000 and 400 <= h <= 4000:
                # 低于新最小尺寸的值只可能来自 Tk 版（900x760 / 940x790）：
                # 那是它自己的下限，对 Qt 版偏窄，直接用默认尺寸，不硬拉。
                if w < self._min_w or h < self._min_h:
                    return self._default_size()
                # 外接大屏上存下的尺寸，拔掉屏 / 换小屏后可能整个超出可用区：
                # 自绘标题栏被顶到屏幕外就再也拖不回来了。夹回当前主屏。
                screen = QGuiApplication.primaryScreen()
                avail = screen.availableGeometry() if screen else None
                if avail is not None:
                    w = max(self._min_w, min(w, avail.width()))
                    h = max(self._min_h, min(h, avail.height()))
                return w, h
        except Exception:
            pass
        return self._default_size()

    def _default_size(self) -> tuple[int, int]:
        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry() if screen else None
        # 高度按「可用区 - 56」算：0.88 的系数在 864 高的屏上只有 730，
        # 设备页（约 800）得一路滚。留 56px 已经够露出窗口边缘和任务栏。
        w = min(1220, int(avail.width() * 0.86)) if avail else 1180
        h = min(868, max(700, avail.height() - 56)) if avail else 820
        return max(self._min_w, w), max(self._min_h, h)

    def _save_size(self) -> None:
        try:
            # 最大化 / 全屏时 width() 是屏幕尺寸，存下来的话下次启动会开出一个
            # 「不是最大化、但跟屏幕一样大」的怪窗口。这里统一存还原尺寸。
            if self.isMaximized() or self.isFullScreen():
                g = self.normalGeometry()
                w, h = g.width(), g.height()
            else:
                w, h = self.width(), self.height()
            if w > 0 and h > 0:
                self.cfg.set("window_size", f"{w}x{h}")
        except Exception:
            pass

    # ---------------------------------------------------------------- 通知 / 退出
    def notify(self, text: str, ok: bool = True) -> None:
        try:
            self.toast.show_text(text, ok)
        except Exception:
            pass

    def closeEvent(self, e) -> None:
        self._quitting = True
        # 先把各页「还没来得及提交」的输入收掉（备注框只在 editingFinished 存盘，
        # 用户打完字直接点关闭就会丢），再存尺寸与配置。
        for page in getattr(self, "pages", []):
            fn = getattr(page, "flush_edits", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
        self._save_size()
        try:
            self.cfg.save_now()
        except Exception:
            pass
        try:
            self.toast.hide()
        except Exception:
            pass
        super().closeEvent(e)
        QApplication.instance().quit()
