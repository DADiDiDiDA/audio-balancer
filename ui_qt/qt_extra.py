# -*- coding: utf-8 -*-
"""音频均衡器专属控件：浮点步进器、实时响度表、EQ 推子与曲线。

搬自更新器的那套 widgets 只覆盖通用控件（开关 / 分段 / 整数步进器），
这里补四个「音频才有」的：响度是浮点、EQ 是十段竖直推子、还要一条实时电平表。
全部自绘，颜色一律取自 THEME.p，不写死色值 —— 换主题（三套皮肤 × 明暗）时
自动跟着变。
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from .qt_theme import THEME, qc
from .qt_widgets import NumberStepper

EQ_LIMIT = 12.0          # 推子行程 ±12 dB，与 dsp.GraphicEQ 的增益范围一致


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
            return int(round(float(txt) * self._scale))
        except (TypeError, ValueError):
            return self._value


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

    自绘而不是 QSlider：要画 0 dB 中线和「已推起来」的那一段，QSS 做不到；
    而且十根并排时原生样式的滑轨宽度在 125% 缩放下会粗细不一。
    """

    valueChanged = Signal(float)

    def __init__(self, value: float = 0.0, label: str = "", parent=None):
        super().__init__(parent)
        self._v = max(-EQ_LIMIT, min(EQ_LIMIT, float(value)))
        self._label = label
        self._drag = False
        self.setFixedSize(42, 196)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)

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
        """返回 (中心 x, 顶, 底)。上下各留 22px 给刻度文字。"""
        r = QRectF(self.rect())
        return r.center().x(), r.top() + 22, r.bottom() - 22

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

    def leaveEvent(self, e) -> None:
        self._drag = False
        self.update()
        super().leaveEvent(e)

    # ---------- 绘制 ----------
    def paintEvent(self, _e) -> None:
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        cx, top, bot = self._track()

        # 轨道
        track = QPainterPath()
        track.addRoundedRect(QRectF(cx - 2.5, top, 5, bot - top), 2.5, 2.5)
        painter.fillPath(track, qc(p.text, 0.14))

        # 从 0 到当前值的那一段
        y0, yv = self._y(0.0), self._y(self._v)
        if abs(yv - y0) > 0.5:
            seg = QPainterPath()
            seg.addRoundedRect(QRectF(cx - 2.5, min(y0, yv), 5, abs(yv - y0)), 2.5, 2.5)
            painter.fillPath(seg, qc(p.accent, 0.80))

        # 0 dB 中线
        painter.setPen(QPen(qc(p.text, 0.26), 1.2))
        painter.drawLine(QPointF(cx - 11, y0), QPointF(cx + 11, y0))

        # 手柄
        hw, hh = (28.0, 15.0) if (self._drag or self.underMouse()) else (24.0, 13.0)
        knob = QPainterPath()
        knob.addRoundedRect(QRectF(cx - hw / 2, yv - hh / 2, hw, hh), 6, 6)
        grad = QLinearGradient(cx, yv - hh / 2, cx, yv + hh / 2)
        grad.setColorAt(0.0, qc(p.accent))
        grad.setColorAt(1.0, qc(p.accent, 0.82))
        painter.fillPath(knob, grad)
        painter.setPen(QPen(qc(p.accent_on, 0.55), 1))
        painter.drawPath(knob)

        # 频段名
        painter.setFont(_font(11 if len(self._label) <= 3 else 10))
        painter.setPen(QPen(qc(p.text_dim)))
        painter.drawText(QRectF(self.rect().left(), self.rect().bottom() - 16,
                                self.width(), 16), Qt.AlignCenter, self._label)
        painter.end()


class EQCurve(QWidget):
    """十段曲线：网格 + 折线 + 十个点。高度固定，宽度自适应。"""

    def __init__(self, gains=None, parent=None):
        super().__init__(parent)
        self._g = list(gains or [0.0] * 10)
        self.setFixedHeight(78)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_gains(self, gains) -> None:
        g = [max(-EQ_LIMIT, min(EQ_LIMIT, float(v))) for v in gains][:10]
        g += [0.0] * (10 - len(g))
        if g != self._g:
            self._g = g
            self.update()

    def paintEvent(self, _e) -> None:
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        # 左右不加内边距：这样 step = 宽度/10，点正好落在每格中心，
        # 与下面推子的中线严丝合缝（留了边距就差 5px，能看出来歪）。
        r = QRectF(self.rect()).adjusted(0, 8, 0, -8)
        mid = r.center().y()

        # 网格
        painter.setPen(QPen(qc(p.text, 0.07), 1))
        for f in (0.0, 0.25, 0.75, 1.0):
            y = r.top() + r.height() * f
            painter.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
        painter.setPen(QPen(qc(p.text, 0.16), 1))
        painter.drawLine(QPointF(r.left(), mid), QPointF(r.right(), mid))

        n = len(self._g)
        # 点落在「每格中心」而不是平均分两端：下面十根推子也是按格子等分的，
        # 这样曲线上的点正对推子中线，看起来是一体的。
        step = r.width() / max(1, n)
        pts = [QPointF(r.left() + (i + 0.5) * step,
                       mid - self._g[i] / EQ_LIMIT * (r.height() / 2)) for i in range(n)]

        # 折线下面的淡填充
        area = QPainterPath(QPointF(pts[0].x(), mid))
        for q in pts:
            area.lineTo(q)
        area.lineTo(QPointF(pts[-1].x(), mid))
        area.closeSubpath()
        painter.fillPath(area, qc(p.accent, 0.10))

        # 折线
        path = QPainterPath(pts[0])
        for q in pts[1:]:
            path.lineTo(q)
        painter.setPen(QPen(qc(p.accent), 2.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.drawPath(path)

        # 节点
        for q in pts:
            painter.setBrush(p.surface())
            painter.setPen(QPen(qc(p.accent), 1.6))
            painter.drawEllipse(q, 2.8, 2.8)
        painter.end()
