# -*- coding: utf-8 -*-
"""音频均衡器专属控件：浮点步进器、实时响度表、EQ 推子与曲线。

搬自更新器的那套 widgets 只覆盖通用控件（开关 / 分段 / 整数步进器），
这里补四个「音频才有」的：响度是浮点、EQ 是十段竖直推子、还要一条实时电平表。
全部自绘，颜色一律取自 THEME.p，不写死色值 —— 换主题（三套皮肤 × 明暗）时
自动跟着变。
"""

from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QFont, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QLabel, QSizePolicy, QWidget

from .qt_theme import THEME, flat, qc, tint
from .qt_widgets import NumberStepper

EQ_LIMIT = 12.0          # 推子行程 ±12 dB，与 dsp.GraphicEQ 的增益范围一致

# 绘图区几何：曲线和推子排共用同一套常量，上下边界与 0 dB 线严格对齐，
# 并排放在一起时「曲线上第 i 个点」和「第 i 根推子的手柄」高度一致。
EQ_H = 248.0             # 控件总高
EQ_GUTTER = 32.0         # 左侧 dB 刻度沟
EQ_TOP = 12.0            # 顶部留白（手柄到 ±12 时也不出界）
EQ_BOTTOM = 44.0         # 底部两行文字：频率 + 数值


def _plot_rect(w: float, h: float) -> QRectF:
    """曲线 / 推子排共用的绘图区（dB 刻度线画在这里面）。"""
    return QRectF(EQ_GUTTER, EQ_TOP,
                  max(80.0, w - EQ_GUTTER - 8.0),
                  max(60.0, h - EQ_TOP - EQ_BOTTOM))


def _font(size: int, bold: bool = False) -> QFont:
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(size)
    if bold:
        f.setWeight(QFont.DemiBold)
    return f


class FloatStepper(NumberStepper):
    """浮点步进器。

    NumberStepper 内部按整数存值，这里用 scale 放大存放（0.5 dB 步进 → scale=10），
    对外仍然给浮点。只覆盖 _text / _edit_text / _parse 三个钩子，绘制逻辑完全复用。
    """

    fChanged = Signal(float)

    def __init__(self, value: float = 0.0, minimum: float = 0.0,
                 maximum: float = 100.0, step: float = 1.0, suffix: str = "",
                 width: int = 104, scale: int = 10, fmt=None, parent=None):
        self._scale = max(1, int(scale))
        self._fmt = fmt
        super().__init__(int(round(value * self._scale)),
                         int(round(minimum * self._scale)),
                         int(round(maximum * self._scale)),
                         max(1, int(round(step * self._scale))),
                         suffix, width, parent)
        self.valueChanged.connect(lambda iv: self.fChanged.emit(iv / self._scale))

    # ---------- 对外：浮点 ----------
    def fvalue(self) -> float:
        return self._value / self._scale

    def setFValue(self, v: float, emit: bool = False) -> None:
        self.setValue(int(round(float(v) * self._scale)), emit=emit)

    # ---------- 覆写格式钩子 ----------
    def _text(self) -> str:
        v = self.fvalue()
        return self._fmt(v) if self._fmt else f"{v:g}{self._suffix}"

    def _edit_text(self) -> str:
        return f"{self.fvalue():g}"

    def _parse(self, txt: str) -> int:
        try:
            v = float(txt)
            # inf/nan 是坏输入：inf 会让 int(round(...)) 抛 OverflowError，
            # 不拦住的话 Qt 吞异常后表现为"输入没反应"。
            if not math.isfinite(v):
                return self._value
            return int(round(v * self._scale))
        except (TypeError, ValueError, OverflowError):
            return self._value


class PercentSlider(QWidget):
    """百分比滑块（0–100%）：拖动、点击、滚轮、左右键都能调，右侧显示百分比。

    v1.14.9 用于「输出设备音量」：改完松手写回配置并让核心把输出端点的
    系统音量设为该值。自绘（轨道 + 已填段 + 圆手柄 + 数值），颜色全部取
    THEME.p，换皮肤 / 明暗自动跟随；拖动期间按 _THROTTLE 节流上报，
    松手强制补报最后值，既不刷爆写盘、又能在拖动途中实时听到变化。
    """

    fChanged = Signal(float)
    _THROTTLE = 0.12          # 拖动中两次上报的最小间隔（秒）

    def __init__(self, value: float = 30.0, minimum: float = 2.0,
                 maximum: float = 100.0, step: float = 1.0,
                 width: int = 240, parent=None):
        super().__init__(parent)
        self.lo = float(minimum)
        self.hi = float(maximum)
        self.step = max(0.01, float(step))
        self._v = self._snap(float(value))
        self._last_emit_v = self._v
        self._last_emit_t = 0.0
        self._drag = False
        self._hover = False
        self.setFixedSize(int(width), 30)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)

    # ---------- 数值 ----------
    def _snap(self, v: float) -> float:
        try:
            v = float(v)
        except (TypeError, ValueError):
            v = self.lo
        if not math.isfinite(v):
            v = self.lo
        v = min(max(v, self.lo), self.hi)
        if self.step > 0:
            v = round((v - self.lo) / self.step) * self.step + self.lo
        return round(min(max(v, self.lo), self.hi), 4)

    def fvalue(self) -> float:
        return self._v

    def setFValue(self, v: float, emit: bool = False) -> None:
        nv = self._snap(v)
        if abs(nv - self._v) < 1e-9:
            return
        self._v = nv
        self.update()
        if emit:
            self._emit(force=True)

    # ---------- 几何 ----------
    def _track_span(self) -> tuple[float, float]:
        # 右侧留 46px 显示「100%」；手柄半径 7，左右各留 8px 不外溢
        x0 = 8.0
        x1 = max(x0 + 20.0, self.width() - 46.0)
        return x0, x1

    def _value_at(self, x: float) -> float:
        x0, x1 = self._track_span()
        ratio = (float(x) - x0) / max(1.0, x1 - x0)
        ratio = min(max(ratio, 0.0), 1.0)
        return self._snap(self.lo + ratio * (self.hi - self.lo))

    # ---------- 上报（节流） ----------
    def _emit(self, force: bool = False) -> None:
        if abs(self._v - self._last_emit_v) < 1e-9:
            return
        now = time.monotonic()
        if not force and now - self._last_emit_t < self._THROTTLE:
            return
        self._last_emit_t = now
        self._last_emit_v = self._v
        self.fChanged.emit(self._v)

    # ---------- 交互 ----------
    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._drag = True
            self.setFValue(self._value_at(e.position().x()))
            self._emit(force=True)
            self.update()
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._drag:
            self.setFValue(self._value_at(e.position().x()))
            self._emit(force=False)
            e.accept()
            return
        hov = 0 <= e.position().x() <= self.width()
        if hov != self._hover:
            self._hover = hov
            self.update()
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self._drag:
            self._drag = False
            self._emit(force=True)          # 松手补报节流期间的最后值
            self.update()
            e.accept()
            return
        super().mouseReleaseEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        self.update()
        super().leaveEvent(e)

    def wheelEvent(self, e):
        dy = e.angleDelta().y()
        if dy:
            self.setFValue(self._v + (self.step if dy > 0 else -self.step))
            self._emit(force=True)
            e.accept()
            return
        super().wheelEvent(e)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Left:
            self.setFValue(self._v - self.step)
            self._emit(force=True)
            e.accept()
            return
        if e.key() == Qt.Key_Right:
            self.setFValue(self._v + self.step)
            self._emit(force=True)
            e.accept()
            return
        super().keyPressEvent(e)

    # ---------- 绘制 ----------
    def refresh_theme(self) -> None:
        self.update()

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        x0, x1 = self._track_span()
        cy = self.height() / 2.0
        ratio = (self._v - self.lo) / max(1e-9, self.hi - self.lo)
        cx = x0 + (x1 - x0) * min(max(ratio, 0.0), 1.0)

        # 轨道：底槽 + 已填段（圆角细条）
        painter.setPen(Qt.NoPen)
        painter.setBrush(qc(p.text, 0.16))
        painter.drawRoundedRect(QRectF(x0, cy - 2.0, x1 - x0, 4.0), 2.0, 2.0)
        painter.setBrush(qc(p.accent, 0.92 if (self._drag or self._hover) else 0.82))
        painter.drawRoundedRect(QRectF(x0, cy - 2.0, max(0.0, cx - x0), 4.0), 2.0, 2.0)

        # 手柄：实心强调色圆 + 一圈淡光晕（悬停/拖动时更明显）
        if self._drag or self._hover:
            painter.setPen(Qt.NoPen)
            painter.setBrush(qc(p.accent, 0.20))
            painter.drawEllipse(QPointF(cx, cy), 11.0, 11.0)
        painter.setPen(QPen(qc(p.card if p.card_alpha >= 0.5 else "#FFFFFF", 0.85), 1.6))
        painter.setBrush(qc(p.accent, 1.0))
        painter.drawEllipse(QPointF(cx, cy), 7.0, 7.0)

        # 右侧百分比数值
        painter.setFont(_font(11))
        painter.setPen(QPen(qc(p.text, 0.92)))
        painter.drawText(QRectF(x1 + 8.0, 0, self.width() - x1 - 10.0, self.height()),
                         Qt.AlignRight | Qt.AlignVCenter, "%.0f%%" % self._v)
        painter.end()


class LevelMeter(QWidget):
    """实时响度表：大号 LUFS + 目标区间条 + 当前增益 + 链路状态。

    更新间隔 250ms（跟着状态轮询走），所以绘制要轻：条 + 文字 + 一个游标，
    不做动画、不建缓存图。
    """

    LO, HI = -45.0, -5.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(96)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._lufs = None
        self._gain = None
        self._target = -18.0
        self._range = 3.0
        self._limit = False           # 仅限制模式：不显示目标区间
        self._state = ("运行中", "ok")
        self._mode = "自动电平"

    def set_values(self, lufs=None, gain=None, target: float = -18.0,
                   rng: float = 3.0, limit_mode: bool = False,
                   state: tuple[str, str] = ("运行中", "ok"), mode: str = "") -> None:
        changed = (lufs != self._lufs or gain != self._gain
                   or target != self._target or rng != self._range
                   or limit_mode != self._limit or state != self._state
                   or (mode and mode != self._mode))
        self._lufs, self._gain = lufs, gain
        self._target, self._range = target, rng
        self._limit = limit_mode
        self._state = state
        if mode:
            self._mode = mode
        if changed:
            self.update()

    def _x(self, val: float, left: float, right: float) -> float:
        v = max(self.LO, min(self.HI, val))
        return left + (v - self.LO) / (self.HI - self.LO) * (right - left)

    def paintEvent(self, _e) -> None:
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0, 0, 0, 0)

        # 大号响度
        painter.setFont(_font(34, True))
        painter.setPen(QPen(qc(p.text if self._lufs is not None else p.text_muted)))
        txt = "--" if self._lufs is None else f"{self._lufs:+.1f}"
        painter.drawText(QRectF(r.left(), r.top() + 2, 132, 42),
                         Qt.AlignLeft | Qt.AlignVCenter, txt)
        painter.setFont(_font(11))
        painter.setPen(QPen(qc(p.text_muted)))
        painter.drawText(QRectF(r.left() + 3, r.top() + 48, 132, 18),
                         Qt.AlignLeft | Qt.AlignVCenter, "LUFS · 实时响度")

        # 中心刻度条
        left = r.left() + 150
        right = max(left + 80, r.right() - 150)
        bar_y = r.top() + 38
        bar_h = 7.0
        track = QPainterPath()
        track.addRoundedRect(QRectF(left, bar_y, right - left, bar_h), 3.5, 3.5)
        painter.fillPath(track, qc(p.text, 0.13))

        if not self._limit:
            x1 = self._x(self._target - self._range, left, right)
            x2 = self._x(self._target + self._range, left, right)
            band = QPainterPath()
            band.addRoundedRect(QRectF(x1, bar_y, max(2.0, x2 - x1), bar_h), 3.5, 3.5)
            painter.fillPath(band, qc(p.accent, 0.28))

        # 目标位置细线
        tx = self._x(self._target, left, right)
        painter.setPen(QPen(qc(p.accent, 0.75), 1.4))
        painter.drawLine(QPointF(tx, bar_y - 4), QPointF(tx, bar_y + bar_h + 4))

        # 当前值游标
        if self._lufs is not None:
            cx = self._x(self._lufs, left, right)
            knob = QPainterPath()
            knob.addRoundedRect(QRectF(cx - 2.5, bar_y - 5, 5, bar_h + 10), 2.5, 2.5)
            painter.fillPath(knob, qc(p.text, 0.92))

        # 刻度
        painter.setFont(_font(9))
        painter.setPen(QPen(qc(p.text_muted, 0.85)))
        for v in (-45, -35, -25, -15, -5):
            x = self._x(v, left, right)
            painter.drawText(QRectF(x - 16, bar_y + bar_h + 6, 32, 14),
                             Qt.AlignCenter, str(v))

        # 右侧：增益与状态
        gw = 148.0
        painter.setFont(_font(18, True))
        painter.setPen(QPen(qc(p.text)))
        gain = "--" if self._gain is None else f"{self._gain:+.1f} dB"
        painter.drawText(QRectF(r.right() - gw, r.top() + 12, gw, 26),
                         Qt.AlignRight | Qt.AlignVCenter, gain)
        painter.setFont(_font(11))
        painter.setPen(QPen(qc(p.text_muted)))
        painter.drawText(QRectF(r.right() - gw, r.top() + 38, gw, 18),
                         Qt.AlignRight | Qt.AlignVCenter, "当前增益")

        label, kind = self._state
        color = {"ok": p.success, "warn": p.warning,
                 "err": p.danger}.get(kind, p.text_muted)
        painter.setPen(QPen(qc(color)))
        painter.setFont(_font(11))
        # 状态与模式并成一行：原来三行堆在右侧（增益 / 状态 / 模式），
        # 在 1220 宽的窗口里显得碎。
        painter.drawText(QRectF(r.right() - gw, r.top() + 64, gw, 18),
                         Qt.AlignRight | Qt.AlignVCenter,
                         f"● {label} · {self._mode}")
        painter.end()


class VerticalFader(QWidget):
    """EQ 推子：竖直拖动，上增下减，双击归零，滚轮微调。

    只画「轨道 + 已推起的一段 + 手柄」，刻度线和频段名由外面的 EQBank 统一画 ——
    十根推子共享同一套网格，才不会有十条参差不齐的短线。几何由 EQBank 摆，
    本控件不设固定尺寸。
    """

    valueChanged = Signal(float)

    TRACK_W = 4.0
    PAD = 6.0            # 手柄到顶/底时也不出界

    def __init__(self, value: float = 0.0, parent=None):
        super().__init__(parent)
        self._v = max(-EQ_LIMIT, min(EQ_LIMIT, float(value)))
        self._drag = False
        self._hover = False
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("拖动调整 · 双击归零 · 滚轮 0.5 dB")

    def value(self) -> float:
        return self._v

    def setValue(self, v: float, emit: bool = False) -> None:
        v = round(max(-EQ_LIMIT, min(EQ_LIMIT, float(v))) * 2) / 2.0
        if v == self._v:
            return
        self._v = v
        self.update()
        if emit:
            self.valueChanged.emit(v)

    # ---------- 几何 ----------
    def _track(self) -> tuple[float, float, float]:
        """返回 (中心 x, 顶, 底)。上下各留 PAD，手柄正好抵到 ±12 dB。"""
        r = QRectF(self.rect())
        return r.center().x(), r.top() + self.PAD, r.bottom() - self.PAD

    def _y(self, v: float) -> float:
        _, top, bot = self._track()
        return top + (EQ_LIMIT - v) / (EQ_LIMIT * 2) * (bot - top)

    def _value_at(self, y: float) -> float:
        _, top, bot = self._track()
        ratio = (bot - y) / max(1.0, bot - top)
        return -EQ_LIMIT + ratio * EQ_LIMIT * 2

    # ---------- 交互 ----------
    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self._drag = True
            self.setValue(self._value_at(e.position().y()), emit=True)

    def mouseMoveEvent(self, e) -> None:
        if self._drag:
            self.setValue(self._value_at(e.position().y()), emit=True)

    def mouseReleaseEvent(self, e) -> None:
        self._drag = False
        self.update()

    def mouseDoubleClickEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self.setValue(0.0, emit=True)

    def wheelEvent(self, e) -> None:
        step = 0.5 if e.angleDelta().y() > 0 else -0.5
        self.setValue(self._v + step, emit=True)

    def enterEvent(self, e):
        self._hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:
        self._drag = False
        self._hover = False
        self.update()
        super().leaveEvent(e)

    # ---------- 绘制 ----------
    def paintEvent(self, _e) -> None:
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        cx, top, bot = self._track()
        tw = self.TRACK_W

        # 轨道
        track = QPainterPath()
        track.addRoundedRect(QRectF(cx - tw / 2, top, tw, bot - top), tw / 2, tw / 2)
        painter.fillPath(track, qc(p.text, 0.14 if p.dark else 0.11))

        # 从 0 dB 到当前值的那一段
        y0, yv = self._y(0.0), self._y(self._v)
        if abs(yv - y0) > 0.5:
            seg = QPainterPath()
            seg.addRoundedRect(QRectF(cx - tw / 2, min(y0, yv), tw, abs(yv - y0)),
                               tw / 2, tw / 2)
            painter.fillPath(seg, qc(p.accent, 0.85))

        # 手柄：悬停/拖动时略微放大
        active = self._drag or self._hover
        hw = min(self.width() - 4.0, 28.0 if active else 24.0)
        hh = 15.0 if active else 13.0
        knob = QPainterPath()
        knob.addRoundedRect(QRectF(cx - hw / 2, yv - hh / 2, hw, hh), 6, 6)
        grad = QLinearGradient(cx, yv - hh / 2, cx, yv + hh / 2)
        grad.setColorAt(0.0, qc(p.accent))
        grad.setColorAt(1.0, qc(p.accent, 0.84))
        painter.fillPath(knob, grad)
        painter.setPen(QPen(qc(p.accent_on, 0.45), 1))
        painter.drawPath(knob)
        painter.end()


class EQCurve(QWidget):
    """响应曲线：dB 网格 + 折线 + 十个可拖动的点。

    点按列命中（每格一根频段），纵向拖动直接改该段增益 —— 与右侧推子是
    同一套坐标系，两边高度对得上，看起来是一个整体的「均衡面板」。
    """

    pointMoved = Signal(int, float)

    def __init__(self, gains=None, labels=None, parent=None):
        super().__init__(parent)
        self._g = [max(-EQ_LIMIT, min(EQ_LIMIT, float(v)))
                   for v in (list(gains) if gains else [0.0] * 10)][:10]
        self._g += [0.0] * (10 - len(self._g))
        self._labels = list(labels or [""] * 10)
        self._hover = -1
        self._drag = -1
        self.setFixedHeight(int(EQ_H))
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMouseTracking(True)
        self.setCursor(Qt.SizeVerCursor)
        self.setToolTip("拖动圆点也能调：一格一段")

    # ---------- 数据 ----------
    def set_gains(self, gains) -> None:
        g = [max(-EQ_LIMIT, min(EQ_LIMIT, float(v))) for v in list(gains)][:10]
        g += [0.0] * (10 - len(g))
        if any(abs(a - b) > 1e-6 for a, b in zip(g, self._g, strict=True)):
            self._g = g
            self.update()

    def set_labels(self, labels) -> None:
        self._labels = list(labels)[:10]
        self.update()

    # ---------- 几何 ----------
    def _plot(self) -> QRectF:
        return _plot_rect(self.width(), self.height())

    def _pt(self, i: int, r: QRectF | None = None) -> QPointF:
        r = r or self._plot()
        step = r.width() / 10.0
        return QPointF(r.left() + (i + 0.5) * step,
                       r.center().y() - self._g[i] / EQ_LIMIT * (r.height() / 2.0))

    def _band_at(self, x: float) -> int:
        r = self._plot()
        if x < r.left() - 1 or x > r.right() + 1:
            return -1
        return max(0, min(9, int((x - r.left()) / max(1.0, r.width() / 10.0))))

    def _in_plot(self, pos) -> bool:
        """只有绘图区里的按下才算「调这一段的增益」。

        不加纵向判断的话，点下面那行频率刻度（31.5 / 63 …）也会命中，
        而且 y 落在边界外会被夹成 −12 dB —— 想点标签却把一段拉到底。
        """
        r = self._plot()
        return (r.left() - 1 <= pos.x() <= r.right() + 1
                and r.top() - 6 <= pos.y() <= r.bottom() + 6)

    def _value_at(self, y: float) -> float:
        r = self._plot()
        v = (r.center().y() - y) / max(1.0, r.height() / 2.0) * EQ_LIMIT
        return max(-EQ_LIMIT, min(EQ_LIMIT, v))

    # ---------- 交互 ----------
    def mousePressEvent(self, e) -> None:
        if e.button() != Qt.LeftButton or not self._in_plot(e.position()):
            return
        i = self._band_at(e.position().x())
        if i >= 0:
            self._drag = i
            self._hover = i
            self.pointMoved.emit(i, self._value_at(e.position().y()))
            self.update()

    def mouseMoveEvent(self, e) -> None:
        if self._drag >= 0:
            self.pointMoved.emit(self._drag, self._value_at(e.position().y()))
            return
        i = self._band_at(e.position().x()) if self._in_plot(e.position()) else -1
        if i != self._hover:
            self._hover = i
            self.update()

    def mouseReleaseEvent(self, e) -> None:
        if self._drag >= 0:
            self._drag = -1
            self.update()

    def mouseDoubleClickEvent(self, e) -> None:
        if e.button() == Qt.LeftButton and self._in_plot(e.position()):
            i = self._band_at(e.position().x())
            if i >= 0:
                self.pointMoved.emit(i, 0.0)

    def leaveEvent(self, e) -> None:
        self._drag = -1
        self._hover = -1
        self.update()
        super().leaveEvent(e)

    # ---------- 绘制 ----------
    def paintEvent(self, _e) -> None:
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        r = self._plot()
        mid = r.center().y()

        _draw_panel(painter, self.rect(), p)
        _draw_grid(painter, r, p)

        # 折线 + 淡填充
        pts = [self._pt(i, r) for i in range(10)]
        area = QPainterPath(QPointF(pts[0].x(), mid))
        for q in pts:
            area.lineTo(q)
        area.lineTo(QPointF(pts[-1].x(), mid))
        area.closeSubpath()
        painter.fillPath(area, qc(p.accent, 0.10))

        path = QPainterPath(pts[0])
        for q in pts[1:]:
            path.lineTo(q)
        painter.setPen(QPen(qc(p.accent), 2.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.drawPath(path)

        # 节点：悬停/拖动的那个实心放大
        for i, q in enumerate(pts):
            if i == self._drag or i == self._hover:
                painter.setBrush(qc(p.accent))
                painter.setPen(QPen(qc(p.accent_on, 0.55), 1.4))
                painter.drawEllipse(q, 4.6, 4.6)
            else:
                painter.setBrush(p.surface())
                painter.setPen(QPen(qc(p.accent), 1.6))
                painter.drawEllipse(q, 3.0, 3.0)

        # 频率刻度（与推子列的列心对齐）
        step = r.width() / 10.0
        painter.setFont(_font(9))
        painter.setPen(QPen(qc(p.text_muted, 0.92)))
        for i, name in enumerate(self._labels[:10]):
            if not name:
                continue
            painter.drawText(QRectF(r.left() + i * step, r.bottom() + 4, step, 15),
                             Qt.AlignCenter, name)
        painter.end()


class EQBank(QWidget):
    """十段推子排：共享一套 dB 网格、左侧刻度、底部频率与数值。

    为什么不让每根推子自己画格子：十根各自画，0 dB 线会在控件边缘断开，看着
    像十段孤立的线。这里用一个父控件统一铺网格、统一排频段名与数值，
    推子只是浮在上面的手柄轨道。
    """

    changed = Signal(int, float)

    def __init__(self, gains=None, labels=None, parent=None):
        super().__init__(parent)
        self._g = [max(-EQ_LIMIT, min(EQ_LIMIT, float(v)))
                   for v in (list(gains) if gains else [0.0] * 10)][:10]
        self._g += [0.0] * (10 - len(self._g))
        self._labels = list(labels or [""] * 10)
        self.setFixedHeight(int(EQ_H))
        self.setMinimumWidth(340)
        self.setMaximumWidth(480)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

        self.faders: list[VerticalFader] = []
        self.val_labels: list[QLabel] = []
        for i in range(10):
            f = VerticalFader(self._g[i], self)
            f.valueChanged.connect(lambda v, k=i: self._on_fader(k, v))
            f.show()
            self.faders.append(f)

            lab = QLabel(self)
            lab.setAlignment(Qt.AlignCenter)
            fx = QFont("Microsoft YaHei UI")
            fx.setPixelSize(10)
            lab.setFont(fx)
            flat(lab)
            lab.show()
            self.val_labels.append(lab)
        self._paint_values()

    # ---------- 数据 ----------
    def value(self, i: int) -> float:
        return self._g[i]

    def gains(self) -> list[float]:
        return list(self._g)

    def set_gains(self, gains) -> None:
        g = [max(-EQ_LIMIT, min(EQ_LIMIT, float(v))) for v in list(gains)][:10]
        g += [0.0] * (10 - len(g))
        for f, v in zip(self.faders, g, strict=True):
            f.setValue(v)
        self._g = [f.value() for f in self.faders]
        self._paint_values()
        self.update()

    def set_value(self, i: int, v: float) -> None:
        """外部（曲线）改值：只移动手柄，不再发信号，避免回环。"""
        self.faders[i].setValue(v)
        self._g[i] = self.faders[i].value()
        self._set_value_label(i)
        self.update()

    def _on_fader(self, i: int, v: float) -> None:
        v = round(float(v) * 2) / 2.0
        if abs(v - self._g[i]) < 1e-9:
            return
        self._g[i] = v
        self._set_value_label(i)
        self.update()
        self.changed.emit(i, v)

    # ---------- 数值标签 ----------
    def _set_value_label(self, i: int) -> None:
        v = self._g[i]
        lab = self.val_labels[i]
        # 0 不写正号：「+0.0」铺满一行太吵，非零值才带符号以示「改动过」
        lab.setText("0.0" if abs(v) < 0.001 else f"{v:+.1f}")
        tint(lab, THEME.p.accent if abs(v) > 0.001 else THEME.p.text_muted)

    def _paint_values(self) -> None:
        for i in range(len(self.val_labels)):
            self._set_value_label(i)

    def refresh_theme(self) -> None:
        self._paint_values()
        for f in self.faders:
            f.update()
        self.update()

    # ---------- 布局 ----------
    def resizeEvent(self, e) -> None:
        r = _plot_rect(self.width(), self.height())
        step = r.width() / 10.0
        fw = max(22.0, min(38.0, step - 5.0))
        for i, f in enumerate(self.faders):
            cx = r.left() + (i + 0.5) * step
            f.setGeometry(int(round(cx - fw / 2)), int(round(r.top() - VerticalFader.PAD)),
                          int(round(fw)), int(round(r.height() + VerticalFader.PAD * 2)))
            self.val_labels[i].setGeometry(int(round(cx - step / 2)),
                                           int(round(r.bottom() + 21)),
                                           int(round(step)), 16)
        super().resizeEvent(e)

    # ---------- 绘制 ----------
    def paintEvent(self, _e) -> None:
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        r = _plot_rect(self.width(), self.height())

        _draw_panel(painter, self.rect(), p)
        _draw_grid(painter, r, p)

        step = r.width() / 10.0
        painter.setFont(_font(9))
        painter.setPen(QPen(qc(p.text_muted, 0.92)))
        for i, name in enumerate(self._labels[:10]):
            if not name:
                continue
            painter.drawText(QRectF(r.left() + i * step, r.bottom() + 4, step, 15),
                             Qt.AlignCenter, name)
        painter.end()


# ---------------------------------------------------------------- 绘图小件
def _draw_panel(painter: QPainter, rect, p) -> None:
    """曲线 / 推子排的浅色内嵌面板（不是纯白，靠明暗与卡片分开）。"""
    path = QPainterPath()
    path.addRoundedRect(QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5), 10, 10)
    painter.fillPath(path, qc(p.text, 0.045 if p.dark else 0.022))
    painter.setPen(QPen(qc(p.border if not p.dark else p.text, 0.055), 1))
    painter.drawPath(path)


def _draw_grid(painter: QPainter, r: QRectF, p) -> None:
    """dB 网格 + 左侧刻度。0 dB 线稍重，±12 是边界线。"""
    mid, half = r.center().y(), r.height() / 2.0
    for v in (12, 6, 0, -6, -12):
        y = mid - v / EQ_LIMIT * half
        strong = v == 0
        painter.setPen(QPen(qc(p.text, 0.20 if strong else 0.09),
                            1.3 if strong else 1.0))
        painter.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))

    painter.setFont(_font(9))
    painter.setPen(QPen(qc(p.text_muted, 0.95)))
    for v in (12, 6, 0, -6, -12):
        y = mid - v / EQ_LIMIT * half
        painter.drawText(QRectF(0, y - 8, EQ_GUTTER - 6, 16),
                         Qt.AlignRight | Qt.AlignVCenter,
                         "0" if v == 0 else f"{v:+d}")
