# -*- coding: utf-8 -*-
"""音频均衡器的 Qt 页面：响度均衡 / 频率均衡 / 自动静音 / 音频设备 / 关于。

结构照更新器：内容区 margins (22, 4, 22, 18)，每组一个 SettingGroup 小标题 +
若干 SettingRow（每行一张圆角卡），行距 8。密集程度与更新器一致。

页面只做三件事：读配置 → 摆控件、把用户操作写回配置、按时刷新实时数值。
音频链路在核心进程里，这里不 import engine / dsp / soundcard。
"""

from __future__ import annotations

import json
import os
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QKeySequence, QPainter, QPainterPath, QShortcut
from PySide6.QtWidgets import (QFileDialog, QFrame, QGridLayout, QHBoxLayout, QInputDialog,
                               QLabel, QLineEdit, QMessageBox, QPushButton, QScrollArea,
                               QSizePolicy, QVBoxLayout, QWidget)

import autostart
import diag
import ipc
import procdesc
from config import DEFAULTS, apply_transfer, export_transfer, preview_transfer
from presets import (EQ_BAND_LABELS, EQ_PRESETS, LOUD_PRESETS, PRESET_KEYS,
                     RESERVED_EQ_PRESET_NAMES, VERSION, effect_choices)
from .qt_extra import EQBank, EQCurve, FloatStepper, LevelMeter, PercentSlider
from .qt_theme import THEME, rgba, tint
from .qt_widgets import (Badge, Card, ElideLabel, SegmentedControl, SettingGroup,
                        SettingRow, ThemedCombo, ToggleSwitch)

EQ_LIMIT = 12.0
LOUD_BY_NAME = {n: spec for n, spec, _d in LOUD_PRESETS}
LOUD_DESC = {n: d for n, _s, d in LOUD_PRESETS}
EQ_BY_NAME = {n: spec for n, spec, _d in EQ_PRESETS}
EQ_DESC = {n: d for n, _s, d in EQ_PRESETS}
# 可绑定给「程序音效」的内置预设（从预设表派生；自定义预设由 ProgramPage 动态追加）。
EFFECT_CHOICES = effect_choices()
# 进程名小写 → 原样大小写（VALORANT-Win64-Shipping.exe 这种显示用）
_ORIG_CASE = {str(g).lower(): str(g)
              for g in (DEFAULTS.get("mute_games") or []) if isinstance(g, str)}


# ---------------------------------------------------------------- 小工具
def _f(v, d: float = 0.0) -> float:
    try:
        x = float(v)
        return x if x == x and abs(x) != float("inf") else d
    except (TypeError, ValueError):
        return d


def _b(v, d: bool = False) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return d if v is None else bool(v)


def _st_str(st: dict, key: str) -> str:
    """状态文件里的文本字段：手改坏 / 旧版写入的数字等一律当空串，别让 .strip() 抛异常。"""
    v = (st or {}).get(key)
    return v.strip() if isinstance(v, str) else ""


def _st_list(st: dict, key: str) -> list:
    """状态文件里的列表字段：非列表（字符串/数字/对象）一律当空列表。"""
    v = (st or {}).get(key)
    return list(v) if isinstance(v, (list, tuple)) else []


def _lbl(text: str, size: int = 13, key: str = "text", bold: bool = False,
         wrap: bool = False) -> QLabel:
    from .qt_widgets import WrapLabel
    lbl = WrapLabel(text) if wrap else QLabel(text)
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(size)
    if bold:
        f.setWeight(QFont.DemiBold)
    lbl.setFont(f)
    if not wrap:
        lbl.setWordWrap(False)
    lbl.setProperty("_fg_key", key)
    tint(lbl, getattr(THEME.p, key))
    return lbl


def refresh_labels(root: QWidget) -> None:
    """主题切换后重刷所有用 _lbl 建出来的文字颜色（QSS 管不到 tint 设的色）。"""
    p = THEME.p
    for lbl in root.findChildren(QLabel):
        key = lbl.property("_fg_key")
        if key:
            try:
                tint(lbl, getattr(p, key))
            except Exception:
                pass


def _two(a: QWidget, b: QWidget) -> QWidget:
    """两列并排（参数项成对出现，一列排下来太长）。"""
    w = QWidget()
    h = QHBoxLayout(w)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(8)
    for card in (a, b):
        # 说明文字行数不同会让两张卡一高一矮；改成 Preferred 后
        # QBoxLayout 会把同一行的两张按较高的那张拉齐。
        card.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
    h.addWidget(a, 1)
    h.addWidget(b, 1)
    return w


def _vsp(h: int) -> QWidget:
    w = QWidget()
    w.setFixedHeight(h)
    return w


class ListRow(QWidget):
    """名单里的一行：名称 + 识别说明 + 该程序的前台音量，点击选中。"""

    clicked = Signal(str)
    removed = Signal(str)

    def __init__(self, name: str, desc: str, pct: int, note: str, parent=None):
        super().__init__(parent)
        self.name = name
        self._sel = False
        self._hover = False
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(34)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 0, 8, 0)
        lay.setSpacing(10)

        # 四列固定对齐：名称 | 备注/识别说明 | 百分比 | 移除。
        # 空备注仍保留占位（不 setVisible(False)），否则百分比会跟着名字长短左右跳动。
        self.name_lbl = _elide_lbl(name, 12, "text")
        self.name_lbl.setToolTip(name)
        lay.addWidget(self.name_lbl, 4)
        tail = desc or note
        self.desc_lbl = _elide_lbl(tail[:40], 11, "text_muted")
        self.desc_lbl.setToolTip(tail)
        lay.addWidget(self.desc_lbl, 3)
        self.pct_lbl = _lbl(f"{pct}%", 11, "text_dim")
        self.pct_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.pct_lbl.setFixedWidth(56)
        lay.addWidget(self.pct_lbl, 0)

        self.del_btn = QPushButton("移除")
        # 小号样式：#sm 自带 11px 字与 4px 上下内边距，26 高刚好。
        # 用 #ghost + 24 高会把中文上下切掉（用户截图里的那一整列）。
        self.del_btn.setObjectName("sm")
        self.del_btn.setCursor(Qt.PointingHandCursor)
        self.del_btn.setFixedSize(52, 28)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(11)
        self.del_btn.setFont(f)
        self.del_btn.clicked.connect(lambda: self.removed.emit(self.name))
        lay.addWidget(self.del_btn, 0)

    def set_selected(self, on: bool) -> None:
        if on != self._sel:
            self._sel = on
            self.update()

    def enterEvent(self, e):
        self._hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        self.update()
        super().leaveEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit(self.name)
        super().mousePressEvent(e)

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0, 1, 0, -1)
        if self._sel or self._hover:
            path = QPainterPath()
            path.addRoundedRect(r, 8, 8)
            painter.fillPath(path, qc_alpha(p.accent if self._sel else p.text,
                                            0.13 if self._sel else 0.05))
        painter.end()
        super().paintEvent(e)


def qc_alpha(color: str, alpha: float):
    from .qt_theme import qc
    return qc(color, alpha)


def _elide_lbl(text: str, size: int = 10, key: str = "text_muted"):
    """可省略的单行说明文字：窄窗口下让位于标题与按钮，而不是把它们挤掉。"""
    lbl = ElideLabel(text)
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(size)
    lbl.setFont(f)
    lbl.setProperty("_fg_key", key)
    tint(lbl, getattr(THEME.p, key))
    return lbl


class VDivider(QWidget):
    """两列之间的主题感知竖线：1px、上下各留 10px，不顶到卡片边界。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedWidth(1)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(qc_alpha(p.border, min(0.20, p.border_alpha + 0.06)))
        painter.drawRoundedRect(QRectF(0, 10, 1, max(0, self.height() - 20)), 0.5, 0.5)
        painter.end()


class ProgRow(QWidget):
    """「运行中的程序」一行：左侧圆点亮=正在发声，点击把进程名加入名单。"""

    clicked = Signal(str)

    def __init__(self, name: str, active: bool, in_list: bool, parent=None):
        super().__init__(parent)
        self.name = name
        self._active = bool(active)
        self._hover = False
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(34)          # 与右侧名单行一致，两列基线对齐
        lay = QHBoxLayout(self)
        # 左边距留出圆点位置（圆心 x≈14）
        lay.setContentsMargins(26, 0, 10, 0)
        lay.setSpacing(8)
        self.name_lbl = ElideLabel(name)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(12)
        self.name_lbl.setFont(f)
        # 同步主题键：切皮肤时 refresh_labels 按 _fg_key 重刷，漏了程序名会保留旧主题色
        self.name_lbl.setProperty("_fg_key", "text")
        tint(self.name_lbl, THEME.p.text)
        self.name_lbl.setToolTip(name)
        lay.addWidget(self.name_lbl, 1)
        if in_list:
            lay.addWidget(_lbl("名单中", 11, "text_dim"), 0)

    def enterEvent(self, e):
        self._hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        self.update()
        super().leaveEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit(self.name)
        super().mousePressEvent(e)

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        if self._hover:
            path = QPainterPath()
            path.addRoundedRect(QRectF(self.rect()).adjusted(0, 1, 0, -1), 8, 8)
            painter.fillPath(path, qc_alpha(p.text, 0.05))
        # 发音标志：发声中亮绿色圆点，只挂着音频会话但静默的用灰点
        painter.setBrush(qc_alpha(p.success if self._active else p.text_muted,
                                  1.0 if self._active else 0.30))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QPointF(14, 17), 3.5, 3.5)
        painter.end()
        super().paintEvent(e)


class EnhRow(QWidget):
    """程序增强名单的一行：名称 + 说明 + 提升音量 + 音效 + 移除。"""

    clicked = Signal(str)
    removed = Signal(str)

    def __init__(self, key: str, name: str, desc: str, pct: str, fx: str, parent=None):
        super().__init__(parent)
        self.key = key
        self.name = name
        self._sel = False
        self._hover = False
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(34)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 0, 8, 0)
        lay.setSpacing(10)

        self.name_lbl = _elide_lbl(name, 12, "text")
        self.name_lbl.setToolTip(name)
        lay.addWidget(self.name_lbl, 4)
        self.desc_lbl = _elide_lbl(desc or "", 11, "text_muted")
        self.desc_lbl.setToolTip(desc or "")
        lay.addWidget(self.desc_lbl, 3)
        self.boost_lbl = _lbl(pct, 11, "text_dim")
        self.boost_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.boost_lbl.setFixedWidth(72)
        self.boost_lbl.setToolTip("额外提升音量（100% 为不提升）")
        lay.addWidget(self.boost_lbl, 0)
        self.fx_lbl = _lbl(fx, 11, "text_dim")
        self.fx_lbl.setFixedWidth(84)
        self.fx_lbl.setToolTip("该程序在前台时自动套用的 EQ 预设")
        lay.addWidget(self.fx_lbl, 0)

        self.del_btn = QPushButton("移除")
        self.del_btn.setObjectName("sm")
        self.del_btn.setCursor(Qt.PointingHandCursor)
        self.del_btn.setFixedSize(52, 28)
        f = QFont("Microsoft YaHei UI")
        f.setPixelSize(11)
        self.del_btn.setFont(f)
        self.del_btn.clicked.connect(lambda: self.removed.emit(self.key))
        lay.addWidget(self.del_btn, 0)

    def set_boost(self, text: str) -> None:
        self.boost_lbl.setText(text)

    def set_fx(self, text: str) -> None:
        self.fx_lbl.setText(text)

    def set_selected(self, on: bool) -> None:
        if on != self._sel:
            self._sel = on
            self.update()

    def enterEvent(self, e):
        self._hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self._hover = False
        self.update()
        super().leaveEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit(self.key)
        super().mousePressEvent(e)

    def paintEvent(self, e):
        p = THEME.p
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0, 1, 0, -1)
        if self._sel or self._hover:
            path = QPainterPath()
            path.addRoundedRect(r, 8, 8)
            painter.fillPath(path, qc_alpha(p.accent if self._sel else p.text,
                                            0.13 if self._sel else 0.05))
        painter.end()
        super().paintEvent(e)


# ---------------------------------------------------------------- 基类
class Page(QWidget):
    def __init__(self, host):
        super().__init__()
        self.host = host
        self.cfg = host.cfg
        self._loading = False
        outer = QVBoxLayout(self)
        outer.setContentsMargins(22, 4, 22, 18)
        outer.setSpacing(0)
        area = QScrollArea(self)
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        self.v = QVBoxLayout(body)
        self.v.setContentsMargins(0, 0, 0, 0)
        self.v.setSpacing(8)
        area.setWidget(body)
        outer.addWidget(area, 1)

    # ---------- 布局辅助 ----------
    def head(self, desc: str, right: QWidget | None = None) -> QWidget:
        box = QWidget()
        h = QHBoxLayout(box)
        h.setContentsMargins(2, 0, 2, 6)
        h.setSpacing(10)
        h.addWidget(_lbl(desc, 12, "text_muted", wrap=True), 1)
        if right is not None:
            h.addWidget(right, 0, Qt.AlignVCenter)
        return box

    def group(self, text: str) -> None:
        self.v.addWidget(SettingGroup(text))

    def row(self, icon: str, title: str, desc: str, control=None,
            content=None) -> SettingRow:
        r = SettingRow(icon, title, desc, control, content)
        self.v.addWidget(r)
        return r

    def add(self, w: QWidget) -> QWidget:
        self.v.addWidget(w)
        return w

    def spacer(self, h: int = 6) -> None:
        self.v.addWidget(_vsp(h))

    # ---------- 配置 ----------
    def _set(self, key, value) -> None:
        if self._loading:
            return
        self.cfg.set(key, value)

    def _update(self, patch: dict, force: bool = True) -> None:
        if self._loading:
            return
        self.cfg.update(patch, force=force)

    # ---------- 子类接口 ----------
    def sync(self, st: dict) -> None:
        pass

    def sync_from_config(self) -> None:
        pass

    def refresh_theme(self) -> None:
        refresh_labels(self)
        # 按「有没有 refresh_theme()」统一刷，不再写死类型白名单。
        # 白名单漏掉一个（前两轮的分组标题、分段控件都是这么漏的），异常又被
        # except 吞掉，表现就是「某些字一直是上一种主题的颜色」。
        for w in self.findChildren(QWidget):
            fn = getattr(w, "refresh_theme", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass


# ---------------------------------------------------------------- 响度均衡
class LoudnessPage(Page):
    def __init__(self, host):
        super().__init__(host)
        self._build()
        self.v.addStretch(1)
        self.sync_from_config()

    # ---------- 预设状态 ----------
    def _preset_name(self) -> str:
        sel = str(self.cfg.get("loud_preset", "") or "")
        if sel == "custom":
            return "自定义"
        if sel in LOUD_BY_NAME:
            return sel
        # 老配置没有这个键：按数值反推（与 Tk 版一致）
        for name, spec, _d in LOUD_PRESETS:
            if spec is None:
                continue
            if all(abs(_f(self.cfg.get(k), _f(spec[k])) - _f(spec[k])) < 0.05
                   for k in PRESET_KEYS):
                return name
        return "自定义"

    def _mark_custom(self) -> None:
        """手动改了参数：当前预设不再成立就落到「自定义」（显式写配置）。"""
        if self._loading:
            return
        cur = self._preset_name()
        if cur == "自定义":
            if str(self.cfg.get("loud_preset", "") or "") not in ("custom",):
                self.cfg.set("loud_preset", "custom")
            return
        spec = LOUD_BY_NAME.get(cur) or {}
        if any(abs(_f(self.cfg.get(k)) - _f(spec.get(k))) > 0.001
               for k in PRESET_KEYS if k in spec):
            self.cfg.set("loud_preset", "custom")
            self._guard = True
            self.seg_preset.set_value("自定义")
            self.preset_desc.setText(LOUD_DESC["自定义"])
            self._guard = False

    # ---------- 构建 ----------
    def _build(self):
        self._guard = False
        self.v.addWidget(self.head(
            "把所有声音拉到同一个响度上：小的提起来、大的压下去，"
            "切换视频 / 游戏时不用再反复拧音量。"))

        # 实时表
        mc = Card(padding=14)
        self.meter = LevelMeter()
        mc.lay.addWidget(self.meter)
        self.v.addWidget(mc)

        # 预设
        self.group("音量均衡预设")
        pc = Card(padding=14)
        items = [(n, n) for n in LOUD_BY_NAME]
        self.seg_preset = SegmentedControl(items, "均衡")
        self.seg_preset.changed.connect(self._on_preset)
        prow = QHBoxLayout()
        prow.setContentsMargins(0, 0, 0, 0)
        prow.addWidget(self.seg_preset, 0)
        prow.addStretch(1)
        pc.lay.addLayout(prow)
        self.preset_desc = _lbl(LOUD_DESC["均衡"], 11, "text_muted", wrap=True)
        pc.lay.addWidget(self.preset_desc)
        self.v.addWidget(pc)

        # 处理
        self.group("处理")
        self.tg_enabled = ToggleSwitch(_b(self.cfg.get("enabled", True)))
        self.tg_enabled.toggled.connect(self._on_enabled)
        self.row("volume", "启用响度均衡",
                 "关掉后不做电平调整；自动静音不受影响。",
                 self.tg_enabled)

        self.seg_mode = SegmentedControl(
            [("limit", "仅限制"), ("auto", "自动电平")],
            str(self.cfg.get("level_mode", "auto") or "auto"))
        self.seg_mode.changed.connect(self._on_mode)
        self.row_mode = self.row(
            "settings", "处理方式",
            "自动电平：低了提、高了压；仅限制：只压超过目标的部分，安静内容原样通过。",
            self.seg_mode)

        # 目标
        self.group("目标")
        self.st_target = FloatStepper(
            _f(self.cfg.get("target_lufs"), -18), -30, -8, 0.5, " LUFS", 132,
            fmt=lambda v: "%.1f LUFS" % v)
        self.st_target.fChanged.connect(self._on_target)
        self.row_target = self.row(
            "funnel", "目标响度",
            "希望听到的平均响度。−18 LUFS ≈ 常见视频音量；数值越接近 0 越响。",
            self.st_target)
        self.st_range = FloatStepper(
            _f(self.cfg.get("target_range_db"), 3), 0, 8, 0.5, " dB", 132,
            fmt=lambda v: "±%.1f dB" % v)
        self.st_range.fChanged.connect(self._on_range)
        self.row_range = self.row(
            "settings", "目标范围",
            "落在这个范围内就不动手，避免一直微调带来的呼吸感。",
            self.st_range)
        self.add(_two(self.row_target, self.row_range))

        # 限制与余量
        self.group("限制与余量")
        self.st_att = FloatStepper(
            _f(self.cfg.get("max_attenuation_db"), 20), 0, 36, 1, " dB", 132,
            fmt=lambda v: "−%.0f dB" % v)
        self.st_att.fChanged.connect(lambda v: self._on_num("max_attenuation_db", v))
        row_att = self.row("chevron_down", "最大衰减",
                           "最多压下去多少 dB。小一点更保动态，大一点更平。",
                           self.st_att)
        self.st_boost = FloatStepper(
            _f(self.cfg.get("max_boost_db"), 12), 0, 24, 1, " dB", 132,
            fmt=lambda v: "+%.0f dB" % v)
        self.st_boost.fChanged.connect(lambda v: self._on_num("max_boost_db", v))
        self.row_boost = self.row(
            "chevron_up", "最大提升",
            "最多提上来多少 dB；提得越多底噪也会被放大（很小的声音不提升）。", self.st_boost)
        self.add(_two(row_att, self.row_boost))

        # 安静段落保护（v1.14.12）：BGM 垫底 / 过场 / 对白间隙这类「节目内安静片段」
        # 不再被当成整体偏小声而拉大；整段内容本身偏小声时峰值同样偏低，照常提升。
        self.st_guard = FloatStepper(
            _f(self.cfg.get("boost_guard_db"), 8), 0, 24, 1, " dB", 132,
            fmt=lambda v: ("关闭" if v <= 0 else "%.0f dB" % v))
        self.st_guard.fChanged.connect(lambda v: self._on_num("boost_guard_db", v))
        self.row_guard = self.row(
            "funnel", "安静段落保护",
            "比最近峰值低超过这么多时视为安静片段（BGM 垫底、过场、对白间隙），"
            "不再向上提升；整段偏小声仍照常提升。0 = 关闭。",
            self.st_guard)
        self.st_guardwin = FloatStepper(
            _f(self.cfg.get("boost_guard_window_s"), 30), 2, 120, 5, " 秒", 132,
            fmt=lambda v: "最近 %.0f 秒" % v)
        self.st_guardwin.fChanged.connect(
            lambda v: self._on_num("boost_guard_window_s", v))
        self.row_guardwin = self.row(
            "clock", "峰值记忆时长",
            "保护回看的最长时间；越长越保守。",
            self.st_guardwin)
        self.add(_two(self.row_guard, self.row_guardwin))

        self.st_ceiling = FloatStepper(
            _f(self.cfg.get("limiter_ceiling_db"), -1), -6, 0, 0.5, " dBTP", 132,
            fmt=lambda v: "%.1f dBTP" % v)
        self.st_ceiling.fChanged.connect(lambda v: self._on_num("limiter_ceiling_db", v))
        row_cei = self.row(
            "stop", "限幅上限",
            "输出峰值的绝对天花板（真峰值）。留 −1 dB 给重编码余量。",
            self.st_ceiling)
        self.st_pre = FloatStepper(
            _f(self.cfg.get("pre_gain_db"), 0), -24, 0, 1, " dB", 132,
            fmt=lambda v: "%+.0f dB" % v)
        self.st_pre.fChanged.connect(lambda v: self._on_num("pre_gain_db", v))
        row_pre = self.row("chevron_down", "处理前降低",
                           "先整体降这么多再处理，等于给限幅器留更多余量。",
                           self.st_pre)
        self.add(_two(row_cei, row_pre))

        self.tg_pass = ToggleSwitch(_b(self.cfg.get("passthrough", False)))
        self.tg_pass.toggled.connect(self._on_pass)
        self.row("restore", "直通",
                 "跳过响度均衡原样送出（系统音量仍生效）。",
                 self.tg_pass)

    # ---------- 回调 ----------
    def _on_preset(self, name: str):
        if self._guard:
            return
        if name == "自定义":
            self.cfg.set("loud_preset", "custom")
            self.preset_desc.setText(LOUD_DESC["自定义"])
            return
        spec = LOUD_BY_NAME.get(name)
        if not spec:
            return
        self._update(dict(spec))
        self.cfg.set("loud_preset", name)
        self.preset_desc.setText(LOUD_DESC.get(name, ""))
        self.sync_from_config()

    def _on_enabled(self, on: bool):
        self._set("enabled", bool(on))
        self._refresh_mode_state()

    def _on_mode(self, mode: str):
        self._set("level_mode", mode)
        self._mark_custom()
        self._refresh_mode_state()

    def _on_target(self, v: float):
        self._set("target_lufs", round(float(v), 2))
        self._mark_custom()

    def _on_range(self, v: float):
        self._set("target_range_db", round(float(v), 2))
        self._mark_custom()

    def _on_num(self, key: str, v: float):
        self._set(key, round(float(v), 2))
        self._mark_custom()

    def _on_pass(self, on: bool):
        self._set("passthrough", bool(on))
        self._refresh_mode_state()

    def _refresh_mode_state(self):
        auto = str(self.cfg.get("level_mode", "auto")) == "auto"
        on = _b(self.cfg.get("enabled", True))
        pas = _b(self.cfg.get("passthrough", False))
        for w in (self.st_range, self.seg_mode):
            w.setEnabled(on and not pas)
        for w in (self.st_target, self.st_att, self.st_ceiling, self.st_pre):
            w.setEnabled(on and not pas)
        self.st_boost.setEnabled(on and not pas and auto)
        self.st_guard.setEnabled(on and not pas and auto)
        self.st_guardwin.setEnabled(on and not pas and auto)
        self.row_boost.set_desc(
            "最多提上来多少 dB；提得越多底噪也会被放大（很小的声音不提升）。"
            + ("" if auto else "（仅自动电平模式生效）"))
        self.row_guard.set_desc(
            "比最近峰值低超过这么多时视为安静片段（BGM 垫底、过场、对白间隙），"
            "不再向上提升；整段偏小声仍照常提升。0 = 关闭。"
            + ("" if auto else "（仅自动电平模式生效）"))
        self.row_range.set_desc(
            "落在这个范围内就不动手，避免一直微调带来的呼吸感。"
            + ("" if auto else "（仅自动电平模式生效）"))

    # ---------- 同步 ----------
    def sync_from_config(self):
        self._loading = True
        try:
            name = self._preset_name()
            self.seg_preset.set_value(name)
            self.preset_desc.setText(LOUD_DESC.get(name, ""))
            self.tg_enabled.setChecked(_b(self.cfg.get("enabled", True)))
            self.seg_mode.set_value(str(self.cfg.get("level_mode", "auto") or "auto"))
            self.st_target.setFValue(_f(self.cfg.get("target_lufs"), -18))
            self.st_range.setFValue(_f(self.cfg.get("target_range_db"), 3))
            self.st_att.setFValue(_f(self.cfg.get("max_attenuation_db"), 20))
            self.st_boost.setFValue(_f(self.cfg.get("max_boost_db"), 12))
            self.st_guard.setFValue(_f(self.cfg.get("boost_guard_db"), 8))
            self.st_guardwin.setFValue(_f(self.cfg.get("boost_guard_window_s"), 30))
            self.st_ceiling.setFValue(_f(self.cfg.get("limiter_ceiling_db"), -1))
            self.st_pre.setFValue(_f(self.cfg.get("pre_gain_db"), 0))
            self.tg_pass.setChecked(_b(self.cfg.get("passthrough", False)))
        finally:
            self._loading = False
        self._refresh_mode_state()
        self.meter.update()

    def sync(self, st: dict):
        running = bool(st.get("running"))
        err = st.get("error")
        paused = st.get("paused")
        pas = _b(self.cfg.get("passthrough", False))
        enabled = _b(self.cfg.get("enabled", True))
        if err:
            state = ("链路中断", "err")
        elif paused == "rdp":
            state = ("远程桌面 · 已暂停", "warn")
        elif not running:
            state = ("未运行", "err")
        elif not enabled:
            state = ("已关闭", "warn")
        elif pas:
            state = ("直通中", "warn")
        else:
            state = ("运行中", "ok")
        mode = "直通" if pas else ("仅限制" if str(
            self.cfg.get("level_mode", "auto")) == "limit" else "自动电平")
        lufs = st.get("lufs")
        gain = st.get("gain_db")
        self.meter.set_values(
            lufs=_f(lufs, None) if lufs is not None else None,
            gain=_f(gain, None) if gain is not None else None,
            target=_f(self.cfg.get("target_lufs"), -18),
            rng=_f(self.cfg.get("target_range_db"), 3),
            limit_mode=(str(self.cfg.get("level_mode", "auto")) == "limit") or pas,
            state=state, mode=mode)


# ---------------------------------------------------------------- 频率均衡
class EqPage(Page):
    def __init__(self, host):
        super().__init__(host)
        self._undo_stack = []       # 撤销栈：变更前的 eq_gains 快照（v1.14.18）
        self._redo_stack = []
        self._undo_ts = 0.0         # 同一推子 0.8s 内的连续拖动算一步
        self._undo_band = None
        self._build()
        for seq, fn in (("Ctrl+Z", self._undo),
                        ("Ctrl+Shift+Z", self._redo),
                        ("Ctrl+Y", self._redo)):
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.WidgetWithChildrenShortcut)
            sc.activated.connect(fn)
        self.v.addStretch(1)
        self.sync_from_config()
        self._refresh_undo_btns()

    def _gains(self) -> list[float]:
        raw = self.cfg.get("eq_gains", None)
        out = [0.0] * 10
        if isinstance(raw, (list, tuple)):
            for i in range(min(10, len(raw))):
                out[i] = max(-EQ_LIMIT, min(EQ_LIMIT, _f(raw[i])))
        return out

    def _custom_presets(self) -> dict:
        """用户保存的 EQ 预设（名称 → 10 段增益）；配置被写坏时按空表处理。"""
        raw = self.cfg.get("eq_custom_presets", {})
        if not isinstance(raw, dict):
            return {}
        out = {}
        for k, v in raw.items():
            name = str(k or "").strip()
            if name and isinstance(v, (list, tuple)) and len(v) >= 10:
                out[name] = [max(-EQ_LIMIT, min(EQ_LIMIT, _f(v[i]))) for i in range(10)]
        return out

    def _desc_for(self, name: str) -> str:
        if name in self._custom_presets():
            return "我的预设「%s」：应用后十段增益回到保存时的设定。" % name
        return EQ_DESC.get(name, EQ_DESC["自定义"])

    def _preset_name(self) -> str:
        sel = str(self.cfg.get("eq_preset", "") or "")
        if sel == "custom":
            return "自定义"
        if sel in EQ_BY_NAME:
            return sel
        customs = self._custom_presets()
        if sel in customs:
            return sel
        gains = self._gains()
        for name, spec, _d in EQ_PRESETS:
            if spec is None:
                continue
            if all(abs(spec[i] - gains[i]) < 0.05 for i in range(10)):
                return name
        for name, spec in customs.items():
            if all(abs(spec[i] - gains[i]) < 0.05 for i in range(10)):
                return name
        return "自定义"

    def _mark_custom(self):
        if self._loading:
            return
        gains = self._gains()
        cur = self._preset_name()
        if cur == "自定义":
            if str(self.cfg.get("eq_preset", "") or "") != "custom":
                self.cfg.set("eq_preset", "custom")
            return
        spec = EQ_BY_NAME.get(cur)
        if spec is None:
            spec = self._custom_presets().get(cur)
        if spec is not None and any(abs(spec[i] - gains[i]) > 0.001 for i in range(10)):
            self.cfg.set("eq_preset", "custom")
            self._guard = True
            self.seg.set_value("")
            self.seg_custom.set_value("")
            self.desc.setText(EQ_DESC["自定义"])
            self._guard = False
            self.btn_eq_del.setEnabled(False)

    def _build(self):
        self._guard = False
        self.v.addWidget(self.head(
            "十段图形均衡：只改音色，不改响度。默认关、全平直，装上不会偷偷改你的声音。"))

        self.tg = ToggleSwitch(_b(self.cfg.get("eq_enabled", False)))
        self.tg.toggled.connect(self._on_enabled)
        self.row("eq", "启用频率均衡",
                 "关掉时推子仍可预设，但不参与处理；响度均衡与自动静音不受影响。",
                 self.tg)

        self.group("均衡预设")
        c = Card(padding=14)
        self.seg = SegmentedControl([(n, n) for n in EQ_BY_NAME], "平直")
        self.seg.changed.connect(self._on_preset)
        h = QHBoxLayout()
        h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(self.seg, 0)
        h.addStretch(1)
        c.lay.addLayout(h)
        self.desc = _lbl(EQ_DESC["平直"], 11, "text_muted", wrap=True)
        c.lay.addWidget(self.desc)
        self.v.addWidget(c)

        # 我的预设：保存当前十段增益为命名预设，可一键切回 / 删除（v1.14.15）
        self.group("我的预设")
        cm = Card(padding=14)
        hm = QHBoxLayout()
        hm.setContentsMargins(0, 0, 0, 0)
        hm.setSpacing(8)
        self.seg_custom = SegmentedControl([], "")
        self.seg_custom.changed.connect(self._on_custom_preset)
        hm.addWidget(self.seg_custom, 0)
        self.lbl_custom_empty = _lbl(
            "调好十根推子后点「保存当前…」，以后可一键切回这套曲线。", 11,
            "text_muted", wrap=True)
        hm.addWidget(self.lbl_custom_empty, 1)
        self.btn_eq_save = QPushButton("保存当前…")
        self.btn_eq_save.setObjectName("soft")
        self.btn_eq_save.setFixedHeight(30)
        self.btn_eq_save.setCursor(Qt.PointingHandCursor)
        self.btn_eq_save.setToolTip("把当前十段增益保存成一个命名预设")
        self.btn_eq_save.clicked.connect(self._save_custom_preset)
        hm.addWidget(self.btn_eq_save, 0)
        self.btn_eq_del = QPushButton("删除")
        self.btn_eq_del.setObjectName("soft")
        self.btn_eq_del.setFixedHeight(30)
        self.btn_eq_del.setCursor(Qt.PointingHandCursor)
        self.btn_eq_del.setEnabled(False)
        self.btn_eq_del.setToolTip("删除当前选中的自定义预设（不改动当前增益）")
        self.btn_eq_del.clicked.connect(self._delete_custom_preset)
        hm.addWidget(self.btn_eq_del, 0)
        cm.lay.addLayout(hm)
        self.v.addWidget(cm)
        self._rebuild_custom()

        # 定时情景（v1.14.17）：到点自动切换预设（界面程序运行时生效）
        self.group("定时情景")
        cs = Card(padding=14)
        self.tg_sched = ToggleSwitch(_b(self.cfg.get("sched_enabled", False)))
        self.tg_sched.toggled.connect(self._on_sched_enabled)
        cs.lay.addWidget(SettingRow(
            "timer", "到点自动切换",
            "界面程序运行时到点生效：开始时刻套用开始预设，结束时刻恢复结束预设；"
            "支持跨午夜（如 23:00 → 07:00）。",
            self.tg_sched))
        gs = QGridLayout()
        gs.setHorizontalSpacing(10)
        gs.setVerticalSpacing(8)
        gs.addWidget(_lbl("开始时刻", 11, "text_muted"), 0, 0)
        self.ed_sched_start = QLineEdit(str(self.cfg.get("sched_start", "") or ""))
        self.ed_sched_start.setFixedSize(64, 30)
        self.ed_sched_start.setAlignment(Qt.AlignCenter)
        self.ed_sched_start.setPlaceholderText("23:00")
        self.ed_sched_start.editingFinished.connect(
            lambda: self._on_sched_time("sched_start", self.ed_sched_start))
        gs.addWidget(self.ed_sched_start, 0, 1)
        gs.addWidget(_lbl("套用", 11, "text_muted"), 0, 2)
        self.cb_sched_start = ThemedCombo([], "", width=140)
        self.cb_sched_start.changed.connect(
            lambda name: self._set("sched_start_preset", name))
        gs.addWidget(self.cb_sched_start, 0, 3)
        gs.addWidget(_lbl("结束时刻", 11, "text_muted"), 1, 0)
        self.ed_sched_end = QLineEdit(str(self.cfg.get("sched_end", "") or ""))
        self.ed_sched_end.setFixedSize(64, 30)
        self.ed_sched_end.setAlignment(Qt.AlignCenter)
        self.ed_sched_end.setPlaceholderText("07:00")
        self.ed_sched_end.editingFinished.connect(
            lambda: self._on_sched_time("sched_end", self.ed_sched_end))
        gs.addWidget(self.ed_sched_end, 1, 1)
        gs.addWidget(_lbl("恢复", 11, "text_muted"), 1, 2)
        self.cb_sched_end = ThemedCombo([], "", width=140)
        self.cb_sched_end.changed.connect(
            lambda name: self._set("sched_end_preset", name))
        gs.addWidget(self.cb_sched_end, 1, 3)
        gs.setColumnStretch(4, 1)
        hm2 = QHBoxLayout()
        hm2.setContentsMargins(12, 2, 2, 4)
        hm2.addLayout(gs, 0)
        hm2.addStretch(1)
        cs.lay.addLayout(hm2)
        # 周末独立规则（v1.14.18）：周六 / 周日使用另一套时刻与预设
        wbar = QHBoxLayout()
        wbar.setContentsMargins(12, 4, 2, 0)
        wbar.setSpacing(8)
        self.tg_sched_wk = ToggleSwitch(
            _b(self.cfg.get("sched_weekend_enabled", False)))
        self.tg_sched_wk.toggled.connect(self._on_sched_wk)
        wbar.addWidget(self.tg_sched_wk, 0)
        wbar.addWidget(_lbl("周末（周六 / 周日）使用独立规则", 11, "text_muted"), 0)
        wbar.addStretch(1)
        cs.lay.addLayout(wbar)
        gws = QGridLayout()
        gws.setHorizontalSpacing(10)
        gws.setVerticalSpacing(8)
        gws.addWidget(_lbl("开始时刻", 11, "text_muted"), 0, 0)
        self.ed_wk_start = QLineEdit(
            str(self.cfg.get("sched_weekend_start", "") or ""))
        self.ed_wk_start.setFixedSize(64, 30)
        self.ed_wk_start.setAlignment(Qt.AlignCenter)
        self.ed_wk_start.setPlaceholderText("23:00")
        self.ed_wk_start.editingFinished.connect(
            lambda: self._on_sched_time("sched_weekend_start", self.ed_wk_start))
        gws.addWidget(self.ed_wk_start, 0, 1)
        gws.addWidget(_lbl("套用", 11, "text_muted"), 0, 2)
        self.cb_wk_start = ThemedCombo([], "", width=140)
        self.cb_wk_start.changed.connect(
            lambda name: self._set("sched_weekend_start_preset", name))
        gws.addWidget(self.cb_wk_start, 0, 3)
        gws.addWidget(_lbl("结束时刻", 11, "text_muted"), 1, 0)
        self.ed_wk_end = QLineEdit(
            str(self.cfg.get("sched_weekend_end", "") or ""))
        self.ed_wk_end.setFixedSize(64, 30)
        self.ed_wk_end.setAlignment(Qt.AlignCenter)
        self.ed_wk_end.setPlaceholderText("07:00")
        self.ed_wk_end.editingFinished.connect(
            lambda: self._on_sched_time("sched_weekend_end", self.ed_wk_end))
        gws.addWidget(self.ed_wk_end, 1, 1)
        gws.addWidget(_lbl("恢复", 11, "text_muted"), 1, 2)
        self.cb_wk_end = ThemedCombo([], "", width=140)
        self.cb_wk_end.changed.connect(
            lambda name: self._set("sched_weekend_end_preset", name))
        gws.addWidget(self.cb_wk_end, 1, 3)
        gws.setColumnStretch(4, 1)
        hm3 = QHBoxLayout()
        hm3.setContentsMargins(12, 2, 2, 4)
        hm3.addLayout(gws, 0)
        hm3.addStretch(1)
        cs.lay.addLayout(hm3)
        self.lbl_sched = _lbl(
            "预设想清空成「不切换」即可跳过该时刻；只切换预设，不改「启用频率均衡」开关。"
            "周末规则开启后，周六 / 周日改用周末这套时刻与预设。",
            11, "text_muted", wrap=True)
        cs.lay.addWidget(self.lbl_sched)
        self.v.addWidget(cs)

        self.group("频段增益")
        c2 = Card(padding=16)
        # 撤销 / 重做（v1.14.18）：拖点与推子误操作可回退
        ub = QHBoxLayout()
        ub.setContentsMargins(2, 0, 2, 0)
        ub.setSpacing(8)
        self.btn_undo = QPushButton("撤销")
        self.btn_undo.setObjectName("ghost")
        self.btn_undo.setFixedHeight(28)
        self.btn_undo.setToolTip("撤销上一步增益调整（Ctrl+Z）")
        self.btn_undo.clicked.connect(self._undo)
        ub.addWidget(self.btn_undo, 0)
        self.btn_redo = QPushButton("重做")
        self.btn_redo.setObjectName("ghost")
        self.btn_redo.setFixedHeight(28)
        self.btn_redo.setToolTip("重做（Ctrl+Shift+Z / Ctrl+Y）")
        self.btn_redo.clicked.connect(self._redo)
        ub.addWidget(self.btn_redo, 0)
        ub.addStretch(1)
        c2.lay.addLayout(ub)
        # 左右分栏：左边看响应曲线（也能直接拖点），右边是推子排。
        # 原来曲线在上、十根推子限宽 700 居中，1220 窗口下两侧各空出一大片，
        # 看着像「一窄条漂在卡片中间」。分栏后两块各自撑满，网格与 0 dB 线还对齐。
        panel = QHBoxLayout()
        panel.setContentsMargins(0, 0, 0, 0)
        panel.setSpacing(14)
        self.curve = EQCurve(self._gains(), EQ_BAND_LABELS)
        self.bank = EQBank(self._gains(), EQ_BAND_LABELS)
        self.curve.pointMoved.connect(self._on_band)
        self.bank.changed.connect(self._on_band)
        panel.addWidget(self.curve, 1)
        panel.addWidget(self.bank, 0)
        c2.lay.addLayout(panel)
        self.v.addWidget(c2)

        # 供校验脚本使用
        self.faders = self.bank.faders
        self.val_labels = self.bank.val_labels

        self.note = _lbl("", 11, "text_muted", wrap=True)
        self.v.addWidget(self.note)

    # ---------- 回调 ----------
    def _on_enabled(self, on: bool):
        self._set("eq_enabled", bool(on))
        self._refresh_note()

    def _rebuild_custom(self, select: str = ""):
        """按配置重建「我的预设」分段按钮（名称未变时只更新选中态，不重建控件）。"""
        customs = self._custom_presets()
        names = list(customs.keys())
        if not select or select not in customs:
            select = ""
        if names != list(self.seg_custom.keys):
            self.seg_custom.set_items([(n, n) for n in names], select)
        else:
            self.seg_custom.set_value(select)
        self.seg_custom.setVisible(bool(names))
        self.lbl_custom_empty.setVisible(not names)
        self.btn_eq_del.setEnabled(bool(select))

    def _on_preset(self, name: str):
        if self._guard:
            return
        if name == "自定义":
            self.cfg.set("eq_preset", "custom")
            self.desc.setText(EQ_DESC["自定义"])
            self.seg_custom.set_value("")
            self.btn_eq_del.setEnabled(False)
            return
        spec = EQ_BY_NAME.get(name)
        if spec is None:
            return
        self.cfg.update({"eq_gains": list(spec), "eq_preset": name}, force=True)
        self.desc.setText(EQ_DESC.get(name, ""))
        self.seg_custom.set_value("")
        self.btn_eq_del.setEnabled(False)
        self._sync_gains()

    def _on_custom_preset(self, name: str):
        if self._guard:
            return
        spec = self._custom_presets().get(name)
        if spec is None:
            return
        self.cfg.update({"eq_gains": list(spec), "eq_preset": name}, force=True)
        self.seg.set_value("")
        self.desc.setText(self._desc_for(name))
        self._sync_gains()

    def _save_custom_preset(self):
        name, ok = QInputDialog.getText(
            self, "保存为预设", "给这套均衡曲线起个名字（最多 12 个字）：")
        if not ok:
            return
        name = (name or "").strip()
        if not name:
            return
        if name in RESERVED_EQ_PRESET_NAMES:
            QMessageBox.information(
                self, "名称不可用", "「%s」是内置预设名，请换一个名字。" % name)
            return
        if len(name) > 12:
            QMessageBox.information(self, "名称太长", "预设名称最多 12 个字。")
            return
        customs = dict(self._custom_presets())
        if name in customs:
            ret = QMessageBox.question(
                self, "覆盖预设", "已经有叫「%s」的预设，用当前均衡设置覆盖它吗？" % name)
            if ret != QMessageBox.Yes:
                return
        customs[name] = [float(x) for x in self._gains()]
        self._update({"eq_custom_presets": customs, "eq_preset": name}, force=True)
        self.seg.set_value("")
        self._rebuild_custom(select=name)
        self.desc.setText(self._desc_for(name))

    def _delete_custom_preset(self):
        cur = self._preset_name()
        customs = dict(self._custom_presets())
        if cur not in customs:
            QMessageBox.information(self, "删除预设", "请先选中一个自定义预设。")
            return
        ret = QMessageBox.question(
            self, "删除预设",
            "删除自定义预设「%s」？当前十段增益不会改变。" % cur)
        if ret != QMessageBox.Yes:
            return
        customs.pop(cur, None)
        patch = {"eq_custom_presets": customs}
        if str(self.cfg.get("eq_preset", "") or "") == cur:
            patch["eq_preset"] = "custom"
        # 绑定了这个预设的程序音效一并解除，避免指向已不存在的预设（v1.14.16）
        fm = self.cfg.get("program_effect_map")
        unbound = 0
        if isinstance(fm, dict) and any(v == cur for v in fm.values()):
            kept = {k: v for k, v in fm.items() if v != cur}
            unbound = len(fm) - len(kept)
            patch["program_effect_map"] = kept
        self._update(patch, force=True)
        self._rebuild_custom()
        self._sync_gains()
        self.host.notify("已删除预设「%s」" % cur
                         + ("，并解除 %d 个程序的音效绑定" % unbound if unbound else ""))

    def _on_sched_enabled(self, on: bool):
        self._set("sched_enabled", bool(on))

    def _on_sched_wk(self, on: bool):
        self._set("sched_weekend_enabled", bool(on))

    def _sched_choices(self):
        """定时情景可选预设：不切换 + 全部内置档位 + 我的预设。"""
        customs = list(self._custom_presets().keys())
        return ([("", "不切换")]
                + [(n, n) for n in EQ_BY_NAME if n != "自定义"]
                + [(n, n) for n in customs])

    def _on_sched_time(self, key: str, le: QLineEdit):
        from config import norm_hhmm
        v = norm_hhmm(le.text())
        if not v:
            self.host.notify("时间格式应为 HH:MM（如 23:00）", ok=False)
            le.setText(str(self.cfg.get(key, "") or ""))
            return
        if str(self.cfg.get(key, "") or "") != v:
            self._set(key, v)
            le.setText(v)

    def _sync_sched(self):
        self._loading = True
        try:
            self.tg_sched.setChecked(_b(self.cfg.get("sched_enabled", False)))
            self.ed_sched_start.setText(str(self.cfg.get("sched_start", "") or ""))
            self.ed_sched_end.setText(str(self.cfg.get("sched_end", "") or ""))
            self.tg_sched_wk.setChecked(
                _b(self.cfg.get("sched_weekend_enabled", False)))
            self.ed_wk_start.setText(
                str(self.cfg.get("sched_weekend_start", "") or ""))
            self.ed_wk_end.setText(
                str(self.cfg.get("sched_weekend_end", "") or ""))
            items = self._sched_choices()
            for cb, key in ((self.cb_sched_start, "sched_start_preset"),
                            (self.cb_sched_end, "sched_end_preset"),
                            (self.cb_wk_start, "sched_weekend_start_preset"),
                            (self.cb_wk_end, "sched_weekend_end_preset")):
                cur = str(self.cfg.get(key, "") or "")
                cb.set_items(items)
                cb.set_value(cur if cur in dict(items) else "")
        finally:
            self._loading = False

    def _on_band(self, i: int, v: float):
        """曲线拖点与推子共用的入口：写配置 + 同步另一侧控件。"""
        # 夹到 ±12 dB 再落盘：控件自己会夹，但凡是从外面（脚本 / 旧配置 /
        # 以后接的其它入口）进来的越界值，不该被原样写进配置文件让核心去解析。
        try:
            v = float(v)
        except (TypeError, ValueError):
            return
        v = max(-EQ_LIMIT, min(EQ_LIMIT, round(v * 2) / 2.0))
        if not (0 <= i < 10):
            return
        gains = self._gains()
        if abs(gains[i] - v) < 1e-6:
            return
        self._push_undo(gains, i)       # 变更前快照（同一推子连续拖动合并成一步）
        gains[i] = v
        self._set("eq_gains", gains)
        self.bank.set_value(i, v)
        self.curve.set_gains(gains)
        self._mark_custom()
        self._refresh_undo_btns()

    # ---------- 撤销 / 重做（v1.14.18） ----------
    def _push_undo(self, before: list, band=None):
        now = time.time()
        if (self._undo_stack and now - self._undo_ts < 0.8
                and band is not None and band == self._undo_band):
            self._undo_ts = now          # 同一推子连续拖动：保留最早的快照
            self._redo_stack.clear()
            return
        self._undo_stack.append(list(before))
        if len(self._undo_stack) > 50:
            self._undo_stack.pop(0)
        self._undo_ts = now
        self._undo_band = band
        self._redo_stack.clear()

    def _apply_gains(self, gains: list):
        gains = [max(-EQ_LIMIT, min(EQ_LIMIT, float(x))) for x in gains[:10]]
        while len(gains) < 10:
            gains.append(0.0)
        self.cfg.update({"eq_gains": gains, "eq_preset": "custom"}, force=True)
        self.bank.set_gains(gains)
        self.curve.set_gains(gains)
        self._mark_custom()

    def _undo(self):
        if not self._undo_stack:
            return
        self._undo_band = None
        self._redo_stack.append(self._gains())
        self._apply_gains(self._undo_stack.pop())
        self._refresh_undo_btns()

    def _redo(self):
        if not self._redo_stack:
            return
        self._undo_band = None
        self._undo_stack.append(self._gains())
        self._apply_gains(self._redo_stack.pop())
        self._refresh_undo_btns()

    def _refresh_undo_btns(self):
        if hasattr(self, "btn_undo"):
            self.btn_undo.setEnabled(bool(self._undo_stack))
        if hasattr(self, "btn_redo"):
            self.btn_redo.setEnabled(bool(self._redo_stack))

    def _sync_gains(self):
        gains = self._gains()
        cur = self._preset_name()
        customs = self._custom_presets()
        self._rebuild_custom(select=cur if cur in customs else "")
        self._loading = True
        try:
            self.bank.set_gains(gains)
            self.seg.set_value(cur if cur in EQ_BY_NAME else "")
            self.seg_custom.set_value(cur if cur in customs else "")
            self.desc.setText(self._desc_for(cur))
            self.tg.setChecked(_b(self.cfg.get("eq_enabled", False)))
            self.btn_eq_del.setEnabled(cur in customs)
        finally:
            self._loading = False
        self.curve.set_gains(gains)
        self._refresh_note()

    def _refresh_note(self):
        on = _b(self.cfg.get("eq_enabled", False))
        pas = _b(self.cfg.get("passthrough", False))
        if pas:
            self.note.setText("直通开启时不经过均衡 —— 推子的设置会被保留，关掉直通后生效。")
        elif not on:
            self.note.setText("均衡未启用：推子只保存预设，不参与处理。")
        else:
            self.note.setText("均衡已启用：链路顺序为 去直流 → 均衡 → 测响度 → 自动电平 → 限幅。")

    def sync_from_config(self):
        self._sync_gains()
        self._sync_sched()

    def sync(self, st: dict):
        self._refresh_note()

    def refresh_theme(self):
        super().refresh_theme()
        self.curve.update()
        self.bank.refresh_theme()


# ---------------------------------------------------------------- 自动静音
class MutePage(Page):
    def __init__(self, host):
        super().__init__(host)
        self._sel = ""
        self._rows: list[ListRow] = []
        self._proc_rows: list[ProgRow] = []
        self._last_procs: list | None = None   # (name, active) 列表缓存，diff 用
        self._build()
        self.v.addStretch(1)
        self.sync_from_config()

    # ---------- 构建 ----------
    def _build(self):
        self.v.addWidget(self.head(
            "名单里的程序切到后台就压低音量，回到前台恢复。只认名单，不动其它程序。"))

        # 左：规则；右：音量
        left = QVBoxLayout()
        left.setSpacing(8)
        right = QVBoxLayout()
        right.setSpacing(8)

        self.tg_on = ToggleSwitch(_b(self.cfg.get("mute_enabled", True)))
        self.tg_on.toggled.connect(lambda v: self._set("mute_enabled", bool(v)))
        left.addWidget(SettingRow(
            "mute", "启用自动静音", "关掉后立刻恢复所有程序的原音量。", self.tg_on))

        self.tg_bg = ToggleSwitch(_b(self.cfg.get("mute_listed_in_background", True)))
        self.tg_bg.toggled.connect(
            lambda v: self._set("mute_listed_in_background", bool(v)))
        left.addWidget(SettingRow(
            "chevron_down", "挂机静音",
            "名单里的程序切到后台时只静音它自己，不影响其它程序。", self.tg_bg))

        self.tg_force = ToggleSwitch(_b(self.cfg.get("mute_force_fg", False)))
        self.tg_force.toggled.connect(lambda v: self._set("mute_force_fg", bool(v)))
        left.addWidget(SettingRow(
            "settings", "丢弃手动音量",
            "前台时强制用设定音量：忽略你在系统音量里手调的值。", self.tg_force))

        self.st_fg = FloatStepper(
            _f(self.cfg.get("mute_fg_volume"), 1.0) * 100, 0, 100, 5, "%", 104,
            scale=1, fmt=lambda v: "%.0f%%" % v)
        self.st_fg.fChanged.connect(
            lambda v: self._set("mute_fg_volume", round(float(v) / 100.0, 3)))
        right.addWidget(SettingRow(
            "volume", "默认前台音量",
            "没有单独设过的程序在前台时用这个音量，一般 100%。", self.st_fg))

        self.st_bgv = FloatStepper(
            _f(self.cfg.get("mute_bg_volume"), 0.0) * 100, 0, 100, 5, "%", 104,
            scale=1, fmt=lambda v: "%.0f%%" % v)
        self.st_bgv.fChanged.connect(
            lambda v: self._set("mute_bg_volume", round(float(v) / 100.0, 3)))
        right.addWidget(SettingRow(
            "chevron_down", "后台压到",
            "名单程序在后台时压到多少音量。0% 完全静音。", self.st_bgv))

        self.st_ease = FloatStepper(
            _f(self.cfg.get("mute_easing_ms"), 300), 100, 2000, 50, " ms", 104,
            scale=1, fmt=lambda v: "%.0f ms" % v)
        self.st_ease.fChanged.connect(
            lambda v: self._set("mute_easing_ms", int(round(float(v)))))
        right.addWidget(SettingRow(
            "timer", "渐变时长",
            "音量变化的过渡时间，太短会「啪」一下。", self.st_ease))

        cols = QWidget()
        hl = QHBoxLayout(cols)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(8)
        hl.addLayout(left, 1)
        hl.addLayout(right, 1)
        self.v.addWidget(cols)

        # ---------- 名单 ----------
        self.group("静音名单")
        card = Card(padding=14)

        # 左：正在运行的发声程序（点一下加入名单）；右：原名单表格
        cols = QWidget()
        cols_lay = QHBoxLayout(cols)
        cols_lay.setContentsMargins(0, 0, 0, 0)
        cols_lay.setSpacing(0)   # 间距由两列的左右 margin + 中间竖线提供

        # 左列头：标题 + 数量 + 用法提示
        lhead = QHBoxLayout()
        lhead.setSpacing(8)
        lhead.addWidget(_lbl("运行中的程序", 12, "text", bold=True), 0)
        self.procs_badge = Badge("0 个", "text_muted")
        lhead.addWidget(self.procs_badge, 0)
        lhead.addStretch(1)
        lhint = _elide_lbl("点亮=正在发声 · 点击加入", 10, "text_muted")
        lhint.setToolTip("绿色圆点=正在发声；点击任意行即可加入右侧名单")
        lhead.addWidget(lhint, 0)

        parea = QScrollArea()
        parea.setWidgetResizable(True)
        parea.setFrameShape(QFrame.NoFrame)
        parea.setFixedHeight(216)
        parea.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        pinner = QWidget()
        self.procs_lay = QVBoxLayout(pinner)
        self.procs_lay.setContentsMargins(0, 0, 0, 0)
        self.procs_lay.setSpacing(2)
        self.procs_lay.addStretch(1)
        parea.setWidget(pinner)
        pcol = QWidget()
        pv = QVBoxLayout(pcol)
        pv.setContentsMargins(0, 0, 16, 0)
        pv.setSpacing(6)
        pv.addLayout(lhead)
        pv.addWidget(parea)
        cols_lay.addWidget(pcol, 1)      # 等宽：两列视觉权重一致
        self.divider = VDivider()
        cols_lay.addWidget(self.divider, 0)
        self.cols_lay = cols_lay          # 供布局回归检查等宽与竖线

        # 右列头：原「名单里的程序」全套
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(_lbl("名单里的程序", 12, "text", bold=True), 0)
        self.sum_badge = Badge("0 个", "text_muted")
        head.addWidget(self.sum_badge, 0)
        head.addStretch(1)
        self.live_lbl = _elide_lbl("", 11, "text_muted")
        head.addWidget(self.live_lbl, 0)
        btn_reset = QPushButton("恢复默认名单")
        btn_reset.setObjectName("ghost")
        btn_reset.setCursor(Qt.PointingHandCursor)
        btn_reset.setFixedHeight(32)
        btn_reset.clicked.connect(self._reset_games)
        head.addWidget(btn_reset, 0)

        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.NoFrame)
        area.setFixedHeight(216)
        inner = QWidget()
        self.list_lay = QVBoxLayout(inner)
        self.list_lay.setContentsMargins(0, 0, 0, 0)
        self.list_lay.setSpacing(2)
        self.list_lay.addStretch(1)
        area.setWidget(inner)
        rcol = QWidget()
        rv = QVBoxLayout(rcol)
        rv.setContentsMargins(16, 0, 0, 0)
        rv.setSpacing(6)
        rv.addLayout(head)
        rv.addWidget(area)
        cols_lay.addWidget(rcol, 1)
        card.lay.addWidget(cols)

        # 单独设置（选中一行后才显示内容）
        self.pick_card = Card(padding=12)
        ph = QHBoxLayout()
        ph.setSpacing(10)
        self.pick_lbl = _elide_lbl("未选中任何程序", 11, "text_muted")
        ph.addWidget(self.pick_lbl, 1)
        self.st_pick = FloatStepper(100, 0, 100, 5, "%", 104, scale=1,
                                    fmt=lambda v: "%.0f%%" % v)
        self.st_pick.fChanged.connect(self._on_pick_vol)
        ph.addWidget(self.st_pick, 0)
        btn_def = QPushButton("用默认值")
        btn_def.setObjectName("ghost")
        btn_def.setCursor(Qt.PointingHandCursor)
        btn_def.setFixedHeight(32)
        btn_def.clicked.connect(self._reset_pick)
        ph.addWidget(btn_def, 0)
        self.pick_card.lay.addLayout(ph)

        nh = QHBoxLayout()
        nh.setSpacing(8)
        self.note_edit = QLineEdit()
        self.note_edit.setPlaceholderText("备注（可选）：记住这串进程名是谁")
        self.note_edit.setFixedHeight(32)
        self.note_edit.editingFinished.connect(self._save_note)
        nh.addWidget(self.note_edit, 1)
        self.pick_card.lay.addLayout(nh)
        self.pick_card.setVisible(False)
        card.lay.addWidget(self.pick_card)

        # 添加 / 删除
        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.new_edit = QLineEdit()
        self.new_edit.setPlaceholderText("进程名，或直接粘贴 exe 路径")
        self.new_edit.setFixedHeight(34)
        self.new_edit.returnPressed.connect(self._add_game)
        bottom.addWidget(self.new_edit, 1)
        btn_add = QPushButton("添加")
        btn_add.setFixedHeight(34)
        btn_add.setCursor(Qt.PointingHandCursor)
        btn_add.clicked.connect(self._add_game)
        bottom.addWidget(btn_add, 0)
        self.btn_del = QPushButton("删除选中")
        self.btn_del.setObjectName("ghost")
        self.btn_del.setFixedHeight(34)
        self.btn_del.setCursor(Qt.PointingHandCursor)
        self.btn_del.clicked.connect(self._del_game)
        self.btn_del.setEnabled(False)
        bottom.addWidget(self.btn_del, 0)
        card.lay.addLayout(bottom)
        self.v.addWidget(card)

    # ---------- 名单数据 ----------
    def _games(self) -> list[str]:
        return sorted([str(g) for g in (self.cfg.get("mute_games") or [])],
                      key=str.lower)

    def _rebuild_list(self):
        while self.list_lay.count() > 1:
            item = self.list_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._rows = []
        games = self._games()
        info = {}
        if games:
            try:
                info = procdesc.describe(games, cache_dir=os.path.dirname(self.cfg.path))
            except Exception:
                info = {}
        notes = self.cfg.get("mute_note_map") or {}
        fg_map = self.cfg.get("mute_fg_map") or {}
        default = _f(self.cfg.get("mute_fg_volume"), 1.0)
        for g in games:
            low = g.lower()
            desc = str(notes.get(low, "") or "").strip()
            if not desc:
                desc = (info.get(low) or {}).get("text", "")
            if desc == "未运行":
                desc = ""
            v = fg_map.get(low)
            pct = int(round((_f(v) if v is not None else default) * 100))
            row = ListRow(g, desc, pct, str(notes.get(low, "") or ""))
            row.clicked.connect(self._select)
            row.removed.connect(self._remove_game)
            row.set_selected(g == self._sel)
            self.list_lay.insertWidget(self.list_lay.count() - 1, row)
            self._rows.append(row)
        self.sum_badge.setText(f"{len(games)} 个")
        if not games:
            empty = _lbl("名单是空的：在下面填进程名后点「添加」。", 11, "text_muted")
            empty.setContentsMargins(12, 8, 12, 8)
            self.list_lay.insertWidget(0, empty)
        self._sync_pick()
        self._rebuild_procs()

    # ---------- 运行中的程序 ----------
    def _rebuild_procs(self):
        """重建左侧「运行中的程序」列表。sync() 按集合变化 diff 后才调用，
        名单增删后也会调一次（刷新行的「名单中」标记）。"""
        while self.procs_lay.count() > 1:
            item = self.procs_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._proc_rows = []
        procs = self._last_procs or []
        in_list = {g.lower() for g in self._games()}
        for n, active in procs:
            row = ProgRow(n, active, n.lower() in in_list)
            row.clicked.connect(self._add_proc)
            self.procs_lay.insertWidget(self.procs_lay.count() - 1, row)
            self._proc_rows.append(row)
        self.procs_badge.setText(f"{len(procs)} 个")
        if not procs:
            empty = _lbl("还没检测到持有音频会话的程序。", 11, "text_muted")
            empty.setContentsMargins(12, 8, 8, 8)
            self.procs_lay.insertWidget(0, empty)

    def _add_proc(self, name: str):
        """点左侧运行中的程序行 → 加入名单（已在名单里只提示不重复加）。"""
        games = self._games()
        if name.lower() in [g.lower() for g in games]:
            self.host.notify(f"「{name}」已经在名单里了", ok=False)
            return
        games.append(name)
        self.cfg.set("mute_games", sorted(games, key=str.lower))
        self._rebuild_list()
        self.host.notify(f"已添加 {name}")

    def _select(self, name: str):
        self._sel = name if self._sel != name else ""
        for r in self._rows:
            r.set_selected(r.name == self._sel)
        self._sync_pick()

    def _sync_pick(self):
        name = self._sel
        games = self._games()
        if name not in games:
            self._sel = ""
            name = ""
        self.pick_card.setVisible(bool(name))
        self.btn_del.setEnabled(bool(name))
        if not name:
            return
        low = name.lower()
        fg_map = self.cfg.get("mute_fg_map") or {}
        v = fg_map.get(low)
        self.pick_lbl.setText(f"选中：{name}")
        self._loading = True
        try:
            self.st_pick.setFValue(int(round((_f(v) if v is not None else
                                              _f(self.cfg.get("mute_fg_volume"), 1.0)) * 100)))
        finally:
            self._loading = False
        self.note_edit.setText(str((self.cfg.get("mute_note_map") or {}).get(low, "") or ""))

    # ---------- 名单操作 ----------
    def _add_game(self):
        name = (self.new_edit.text() or "").strip().strip('"')
        if not name:
            return
        if "\\" in name or "/" in name:
            name = os.path.basename(name.replace("\\", "/"))
        games = self._games()
        if name.lower() in [g.lower() for g in games]:
            self.host.notify(f"「{name}」已经在名单里了", ok=False)
            return
        games.append(name)
        self.cfg.set("mute_games", sorted(games, key=str.lower))
        self.new_edit.clear()
        self._rebuild_list()
        self.host.notify(f"已添加 {name}")

    def _remove_game(self, name: str):
        games = [g for g in self._games() if g.lower() != name.lower()]
        self.cfg.set("mute_games", games)
        low = name.lower()
        for key in ("mute_fg_map", "mute_note_map"):
            cur = dict(self.cfg.get(key) or {})
            if low in cur:
                cur.pop(low, None)
                self.cfg.set(key, cur)
        if self._sel.lower() == low:
            self._sel = ""
        self._rebuild_list()

    def _del_game(self):
        if self._sel:
            self._remove_game(self._sel)

    def _reset_games(self):
        defaults = sorted(DEFAULTS["mute_games"], key=str.lower)
        self.cfg.set("mute_games", defaults)
        lows = {g.lower() for g in defaults}
        for key in ("mute_fg_map", "mute_note_map"):
            cur = dict(self.cfg.get(key) or {})
            drop = [k for k in cur if k not in lows]
            if drop:
                for k in drop:
                    cur.pop(k, None)
                self.cfg.set(key, cur)
        self._sel = ""
        self._rebuild_list()
        self.host.notify("已恢复默认名单")

    def _on_pick_vol(self, v: float):
        if self._loading or not self._sel:
            return
        low = self._sel.lower()
        cur = dict(self.cfg.get("mute_fg_map") or {})
        cur[low] = round(float(v) / 100.0, 3)
        self.cfg.set("mute_fg_map", cur)
        for r in self._rows:
            if r.name == self._sel:
                r.pct_lbl.setText(f"{int(round(v))}%")

    def _reset_pick(self):
        if not self._sel:
            return
        low = self._sel.lower()
        cur = dict(self.cfg.get("mute_fg_map") or {})
        if low in cur:
            cur.pop(low, None)
            self.cfg.set("mute_fg_map", cur)
        self._rebuild_list()

    def _save_note(self):
        if not self._sel:
            return
        low = self._sel.lower()
        cur = dict(self.cfg.get("mute_note_map") or {})
        text = (self.note_edit.text() or "").strip()
        if text:
            cur[low] = text
        else:
            cur.pop(low, None)
        self.cfg.set("mute_note_map", cur)
        for r in self._rows:
            if r.name == self._sel:
                r.desc_lbl.setText(text[:40])
                r.desc_lbl.setToolTip(text)

    def flush_edits(self):
        """关窗口前收尾：备注框只在 editingFinished 存盘，打完字直接点关闭会丢。"""
        if self._sel and not self._loading:
            self._save_note()

    # ---------- 同步 ----------
    def sync_from_config(self):
        self._loading = True
        try:
            self.tg_on.setChecked(_b(self.cfg.get("mute_enabled", True)))
            self.tg_bg.setChecked(_b(self.cfg.get("mute_listed_in_background", True)))
            self.tg_force.setChecked(_b(self.cfg.get("mute_force_fg", False)))
            self.st_fg.setFValue(_f(self.cfg.get("mute_fg_volume"), 1.0) * 100)
            self.st_bgv.setFValue(_f(self.cfg.get("mute_bg_volume"), 0.0) * 100)
            self.st_ease.setFValue(_f(self.cfg.get("mute_easing_ms"), 300))
        finally:
            self._loading = False
        self._rebuild_list()

    def sync(self, st: dict):
        muted = _st_list(st, "muted")
        fg = _st_str(st, "foreground")
        on = _b(self.cfg.get("mute_enabled", True))
        if not on:
            self.live_lbl.setText("已关闭")
        elif muted:
            self.live_lbl.setText(f"已压低 {len(muted)} 个 · 前台 {os.path.basename(fg) if fg else '—'}")
        else:
            self.live_lbl.setText(f"当前未压低 · 前台 {os.path.basename(fg) if fg else '—'}")
        # 左侧「运行中的程序」：核心 0.2s 推一份，但只在集合/发声状态变化时重建
        procs = []
        for item in _st_list(st, "audio_procs"):
            try:
                procs.append((str(item[0]), bool(item[1])))
            except Exception:
                continue
        if procs != self._last_procs:
            self._last_procs = procs
            self._rebuild_procs()


# ---------------------------------------------------------------- 程序增强
class ProgramPage(Page):
    """单程序增强：额外提升音量（进程级回环）+ 前台自动套用音效预设。"""

    def __init__(self, host):
        super().__init__(host)
        self._sel = ""
        self._rows: list[EnhRow] = []
        self._build()
        self.v.addStretch(1)
        self.sync_from_config()

    # ---------- 数据 ----------
    def _boost_map(self) -> dict:
        m = self.cfg.get("program_boost_map")
        return dict(m) if isinstance(m, dict) else {}

    def _effect_map(self) -> dict:
        m = self.cfg.get("program_effect_map")
        return dict(m) if isinstance(m, dict) else {}

    def _custom_preset_names(self) -> list:
        raw = self.cfg.get("eq_custom_presets")
        return list(raw.keys()) if isinstance(raw, dict) else []

    def _effect_choices(self) -> tuple:
        """程序音效下拉：内置音效档 + 「我的预设」里的自定义预设（v1.14.16）。"""
        return effect_choices(self._custom_preset_names())

    def _names(self) -> list:
        keys = set()
        keys.update(str(k).lower() for k in self._boost_map())
        keys.update(str(k).lower() for k in self._effect_map())
        return sorted(keys, key=str.lower)

    @staticmethod
    def _display(key: str) -> str:
        return _ORIG_CASE.get(key, key)

    def _desc_of(self, low: str, info: dict) -> str:
        notes = self.cfg.get("mute_note_map")
        notes = notes if isinstance(notes, dict) else {}
        desc = str(notes.get(low, "") or "").strip()
        if not desc:
            desc = str((info.get(low) or {}).get("text", "") or "")
        if desc == "未运行" or desc == low:
            desc = ""
        return desc[:40]

    # ---------- 构建 ----------
    def _build(self):
        self.v.addWidget(self.head(
            "给单个程序单独加音量、换音色：只处理它自己的声音（进程级回环），"
            "其它程序不受影响。需要 Windows 10 2004+ / Win11。"))

        self.group("程序增强")
        card = Card(padding=14)

        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(_lbl("增强的程序", 12, "text", bold=True), 0)
        self.badge = Badge("0 个", "text_muted")
        head.addWidget(self.badge, 0)
        head.addStretch(1)
        self.live_lbl = _elide_lbl("", 11, "text_muted")
        head.addWidget(self.live_lbl, 0)
        btn_reset = QPushButton("恢复默认")
        btn_reset.setObjectName("ghost")
        btn_reset.setCursor(Qt.PointingHandCursor)
        btn_reset.setFixedHeight(32)
        btn_reset.clicked.connect(self._reset_defaults)
        head.addWidget(btn_reset, 0)
        card.lay.addLayout(head)

        hint = _lbl("点一行选中后，在下方设「提升音量」100~150% 与「音效」"
                    "（该程序在前台时自动套用的 EQ 预设，切走恢复你原本的 EQ）。",
                    11, "text_muted", wrap=True)
        card.lay.addWidget(hint)

        # 列标题：与每行相同的列宽，读起来不费劲
        cap = QWidget()
        ch = QHBoxLayout(cap)
        ch.setContentsMargins(12, 0, 8, 0)
        ch.setSpacing(10)
        ch.addWidget(_lbl("进程名", 10, "text_muted"), 4)
        ch.addWidget(_lbl("说明", 10, "text_muted"), 3)
        c3 = _lbl("提升", 10, "text_muted")
        c3.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        c3.setFixedWidth(72)
        ch.addWidget(c3, 0)
        c4 = _lbl("音效", 10, "text_muted")
        c4.setFixedWidth(84)
        ch.addWidget(c4, 0)
        c5 = QWidget()
        c5.setFixedWidth(52)
        ch.addWidget(c5, 0)
        card.lay.addWidget(cap)

        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.NoFrame)
        area.setFixedHeight(216)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        inner = QWidget()
        self.list_lay = QVBoxLayout(inner)
        self.list_lay.setContentsMargins(0, 0, 0, 0)
        self.list_lay.setSpacing(2)
        self.list_lay.addStretch(1)
        area.setWidget(inner)
        card.lay.addWidget(area)

        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.new_edit = QLineEdit()
        self.new_edit.setPlaceholderText("进程名，或直接粘贴 exe 路径（如 VALORANT-Win64-Shipping.exe）")
        self.new_edit.setFixedHeight(34)
        self.new_edit.returnPressed.connect(self._add_program)
        bottom.addWidget(self.new_edit, 1)
        btn_add = QPushButton("添加")
        btn_add.setFixedHeight(34)
        btn_add.setCursor(Qt.PointingHandCursor)
        btn_add.clicked.connect(self._add_program)
        bottom.addWidget(btn_add, 0)
        self.btn_del = QPushButton("删除选中")
        self.btn_del.setObjectName("ghost")
        self.btn_del.setFixedHeight(34)
        self.btn_del.setCursor(Qt.PointingHandCursor)
        self.btn_del.clicked.connect(self._del_selected)
        self.btn_del.setEnabled(False)
        bottom.addWidget(self.btn_del, 0)
        card.lay.addLayout(bottom)
        self.v.addWidget(card)

        # 选中后的详细设置
        self.pick_card = Card(padding=12)
        ph = QHBoxLayout()
        ph.setSpacing(10)
        self.pick_lbl = _elide_lbl("未选中任何程序", 11, "text_muted")
        ph.addWidget(self.pick_lbl, 1)
        ph.addWidget(_lbl("提升音量", 11, "text_muted"), 0)
        self.st_boost = FloatStepper(100, 100, 150, 5, "%", 104, scale=1,
                                     fmt=lambda v: "%.0f%%" % v)
        self.st_boost.fChanged.connect(self._on_boost)
        ph.addWidget(self.st_boost, 0)
        ph.addWidget(_lbl("音效", 11, "text_muted"), 0)
        items = [("", "无")] + [(n, n) for n in self._effect_choices()]
        self.cb_fx = ThemedCombo(items, "", width=126)
        self.cb_fx.changed.connect(self._on_fx)
        ph.addWidget(self.cb_fx, 0)
        self.pick_card.lay.addLayout(ph)
        self.pick_card.setVisible(False)
        self.v.addWidget(self.pick_card)

    # ---------- 名单 ----------
    def _rebuild_list(self):
        while self.list_lay.count() > 1:
            item = self.list_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._rows = []
        names = self._names()
        info = {}
        if names:
            try:
                info = procdesc.describe(names, cache_dir=os.path.dirname(self.cfg.path))
            except Exception:
                info = {}
        bm = self._boost_map()
        fm = self._effect_map()
        for low in names:
            try:
                pct = int(bm.get(low, 100))
            except Exception:
                pct = 100
            fx = str(fm.get(low, "") or "")
            row = EnhRow(low, self._display(low), self._desc_of(low, info),
                         f"{pct}%", fx or "—")
            row.clicked.connect(self._select)
            row.removed.connect(self._remove_program)
            row.set_selected(low == self._sel)
            self.list_lay.insertWidget(self.list_lay.count() - 1, row)
            self._rows.append(row)
        self.badge.setText(f"{len(names)} 个")
        if not names:
            empty = _lbl("还没有增强的程序：在下面填进程名点「添加」，"
                         "或点「恢复默认」放进无畏契约 150% + 枪战音效。",
                         11, "text_muted", wrap=True)
            empty.setContentsMargins(12, 8, 12, 8)
            self.list_lay.insertWidget(0, empty)
        self._sync_pick()

    def _select(self, key: str):
        low = str(key or "").lower()
        self._sel = low if self._sel != low else ""
        for r in self._rows:
            r.set_selected(r.key == self._sel)
        self._sync_pick()

    def _sync_pick(self):
        key = self._sel
        if key not in self._names():
            self._sel = ""
            key = ""
        self.pick_card.setVisible(bool(key))
        self.btn_del.setEnabled(bool(key))
        if not key:
            return
        picked = f"选中：{self._display(key)}"
        self.pick_lbl.setText(picked)
        self.pick_lbl.setToolTip(picked)
        self._loading = True
        try:
            try:
                pct = int(self._boost_map().get(key, 100))
            except Exception:
                pct = 100
            self.st_boost.setFValue(max(100, min(150, pct)))
            fx = str(self._effect_map().get(key, "") or "")
            self.cb_fx.set_value(fx if fx in self._effect_choices() else "")
        finally:
            self._loading = False

    # ---------- 操作 ----------
    def _on_boost(self, v: float):
        if self._loading or not self._sel:
            return
        key = self._sel
        pct = max(100, min(150, int(round(float(v)))))
        bm = self._boost_map()
        bm[key] = pct
        self.cfg.set("program_boost_map", bm)
        for r in self._rows:
            if r.key == key:
                r.set_boost(f"{pct}%")

    def _on_fx(self, name: str):
        if self._loading or not self._sel:
            return
        key = self._sel
        fm = self._effect_map()
        if name:
            fm[key] = name
        else:
            fm.pop(key, None)
        self.cfg.set("program_effect_map", fm)
        for r in self._rows:
            if r.key == key:
                r.set_fx(name or "—")

    def _add_program(self):
        name = (self.new_edit.text() or "").strip().strip('"')
        if not name:
            return
        if "\\" in name or "/" in name:
            name = os.path.basename(name.replace("\\", "/"))
        low = name.lower()
        if low in self._names():
            self.host.notify(f"「{name}」已经在增强名单里了", ok=False)
            return
        bm = self._boost_map()
        bm[low] = 150
        self.cfg.set("program_boost_map", bm)
        self.new_edit.clear()
        self._sel = low
        self._rebuild_list()
        self._sync_pick()
        self.host.notify(f"已添加 {name}（默认提升 150%，可调）")

    def _remove_program(self, key: str):
        low = str(key or "").lower()
        bm = self._boost_map()
        fm = self._effect_map()
        changed = False
        if low in bm:
            bm.pop(low, None)
            changed = True
        if low in fm:
            fm.pop(low, None)
            changed = True
        if changed:
            self.cfg.set("program_boost_map", bm)
            self.cfg.set("program_effect_map", fm)
        if self._sel == low:
            self._sel = ""
        self._rebuild_list()

    def _del_selected(self):
        if self._sel:
            self._remove_program(self._sel)

    def _reset_defaults(self):
        self.cfg.set("program_boost_map", dict(DEFAULTS.get("program_boost_map") or {}))
        self.cfg.set("program_effect_map", dict(DEFAULTS.get("program_effect_map") or {}))
        self._sel = ""
        self._rebuild_list()
        self.host.notify("已恢复默认：无畏契约 150% + 枪战音效")

    # ---------- 同步 ----------
    def sync_from_config(self):
        self._loading = True
        try:
            pass
        finally:
            self._loading = False
        # 自定义预设可能刚在「频率均衡」页增删，重建音效下拉后再刷新名单选中态
        self.cb_fx.set_items([("", "无")] + [(n, n) for n in self._effect_choices()])
        self._rebuild_list()

    def sync(self, st: dict):
        names = self._names()
        live = [x for x in _st_list(st, "boosting") if isinstance(x, str) and x]
        # 进程回环出错（受保护进程激活失败 / 系统不支持 / 启动超时）时，
        # 用户看到的是「加了程序却没有正在增强」，必须把原因直接亮出来
        err = _st_str(st, "boost_error")
        if err:
            self.live_lbl.setText("增强失败：" + err)
            return
        if live:
            self.live_lbl.setText(
                "正在增强：" + "、".join(self._display(n.lower()) for n in live))
        elif names:
            self.live_lbl.setText("未检测到正在增强的程序")
        else:
            self.live_lbl.setText("")


# ---------------------------------------------------------------- 音频设备
class DevicePage(Page):
    def __init__(self, host):
        super().__init__(host)
        self._ins: list[str] = []
        self._outs: list[str] = []
        self._build()
        self.v.addStretch(1)
        self.sync_from_config()

    def _build(self):
        act = QWidget()
        ah = QHBoxLayout(act)
        ah.setContentsMargins(0, 0, 0, 0)
        ah.setSpacing(6)
        b_scan = QPushButton("重新扫描")
        b_scan.setObjectName("ghost")
        b_scan.setFixedHeight(32)
        b_scan.clicked.connect(self._rescan)
        ah.addWidget(b_scan, 0)
        b_apply = QPushButton("应用并重连")
        b_apply.setFixedHeight(32)
        b_apply.clicked.connect(self._apply)
        ah.addWidget(b_apply, 0)
        self.v.addWidget(self.head(
            "声音从 CABLE 虚拟声卡进来，处理后送到耳机。改完立即重连，约 0.2 秒静音。",
            right=act))

        self.group("设备")
        self.cb_in = ThemedCombo([("", "自动（跟随系统）")],
                                 str(self.cfg.get("input_device", "") or ""), width=380)
        self.row_in = self.row(
            "funnel", "监听输入",
            "从哪里采集声音。一般选 CABLE：系统默认输出指向它，所有程序都会经过它。",
            self.cb_in)
        self.cb_out = ThemedCombo([("", "自动（跟随系统）")],
                                  str(self.cfg.get("output_device", "") or ""), width=380)
        self.row_out = self.row(
            "restore", "输出设备",
            "处理完送到哪个设备，通常是耳机 / 音箱。", self.cb_out)

        self.st_block = FloatStepper(
            _f(self.cfg.get("block_ms"), 15), 10, 100, 1, " ms", 132, scale=1,
            fmt=lambda v: "%.0f ms" % v)
        self.st_block.fChanged.connect(self._on_block)
        self.row_block = self.row(
            "timer", "缓冲",
            "每块处理的时长：越小延迟越低，但越依赖设备缓冲。11–15 ms 兼顾跟手与稳定。",
            self.st_block)
        self.lat_lbl = _lbl("", 11, "text_muted")
        self.actual_lbl = _lbl("", 11, "text_muted")
        lat = QWidget()
        lh = QHBoxLayout(lat)
        lh.setContentsMargins(2, 0, 2, 0)
        lh.addWidget(self.lat_lbl, 1)
        lh.addWidget(self.actual_lbl, 0)
        self.v.addWidget(lat)

        # 自动接管
        self.group("接管")
        self.tg_follow = ToggleSwitch(_b(self.cfg.get("auto_follow_default", True)))
        self.tg_follow.toggled.connect(lambda v: self._set("auto_follow_default", bool(v)))
        self.row("settings", "自动接管系统默认输出",
                 "系统里把默认输出点成耳机时，自动把它设为输出设备，再把系统默认改回虚拟声卡。",
                 self.tg_follow)

        self.tg_rdp = SegmentedControl(
            [("local_primary", "本机优先"),
             ("independent", "独立运行")],
            current=self.cfg.get("session_policy", "local_primary"))
        self.tg_rdp.changed.connect(self._on_session_policy)
        self.default_lbl = _lbl("系统默认输出：—", 11, "text_muted")
        # 附在接管卡内部：说明「现在系统默认指到哪」，和这组策略是一件事。
        # 原来单独一行悬在两张卡之间，看着像没归属的碎片。
        self.row("cloud", "远程桌面会话策略",
                 "本机优先：远程桌面里启动程序会退出，界面与声音只归本机（默认）；"
                 "独立运行：本机与远程桌面各跑一套、互不干扰。"
                 "切换策略需重启或下次启动接管生效。",
                 self.tg_rdp, content=self.default_lbl)

        # 系统音量
        self.group("系统音量")
        self.tg_winvol = ToggleSwitch(_b(self.cfg.get("use_windows_volume", True)))
        self.tg_winvol.toggled.connect(self._on_winvol)
        self.row("volume", "用 Windows 音量滑块控制声音大小",
                 "引擎只读 CABLE In 16ch 的滑块当输出增益，不会改你的滑块；关掉则按内部增益输出。", self.tg_winvol)

        self.tg_align = ToggleSwitch(_b(self.cfg.get("align_output_volume", True)))
        self.tg_align.toggled.connect(lambda v: self._set("align_output_volume", bool(v)))
        self.row("volume", "自动对齐输出设备音量",
                 "开启后，启动与切换/重连输出设备时会把它的系统音量设为下方「输出设备音量」的设定值"
                 "（静音会一并解除）；关闭则引擎不改输出设备音量，仍可手动拖下方滑块调整。",
                 self.tg_align)

        self.sl_outvol = PercentSlider(
            _f(self.cfg.get("output_volume"), 0.30) * 100, 2, 100, 1, 250)
        self.sl_outvol.fChanged.connect(self._on_outvol)
        self.btn_demo = QPushButton("▶ 示范")
        self.btn_demo.setObjectName("soft")
        self.btn_demo.setFixedHeight(30)
        self.btn_demo.setCursor(Qt.PointingHandCursor)
        self.btn_demo.setToolTip(
            "播放一段内置的轻柔旋律，试听响度均衡 / 频率均衡 / 输出设备音量的效果；再点一次停止")
        self.btn_demo.clicked.connect(self._on_demo_click)
        self._demo_timer = QTimer(self)
        self._demo_timer.setSingleShot(True)
        self._demo_timer.timeout.connect(self._demo_finished)
        self._demo_playing = False
        ov_box = QWidget()
        ov_h = QHBoxLayout(ov_box)
        ov_h.setContentsMargins(0, 0, 0, 0)
        ov_h.setSpacing(8)
        ov_h.addWidget(self.sl_outvol)
        ov_h.addWidget(self.btn_demo)
        self.row("audio", "输出设备音量",
                 "当前输出设备（耳机/音箱）在 Windows 里的系统音量：拖动立即生效并持久保存，"
                 "重启、切设备后也按此值对齐。点「示范」播放一段内置旋律试听处理效果；"
                 "与上面 CABLE 滑块的「正常音量位置 / 最大增益」互不影响。",
                 ov_box)

        self.st_ref = FloatStepper(
            _f(self.cfg.get("winvol_ref"), 0.20) * 100, 5, 60, 1, "%", 132, scale=1,
            fmt=lambda v: "%.0f%%" % v)
        self.st_ref.fChanged.connect(
            lambda v: self._set("winvol_ref", round(float(v) / 100.0, 4)))
        row_ref = self.row("chevron_down", "正常音量位置",
                           "滑块停在这个位置时输出 0 dB（标准音量）。习惯把音量拉得很低的话，把它调小。",
                           self.st_ref)
        self.st_max = FloatStepper(
            _f(self.cfg.get("winvol_max_db"), 10.0), 0, 20, 0.5, " dB", 132,
            fmt=lambda v: "+%.1f dB" % v)
        self.st_max.fChanged.connect(
            lambda v: self._set("winvol_max_db", round(float(v), 2)))
        row_max = self.row("chevron_up", "最大增益",
                           "滑块拉到 100% 时额外增加多少 dB。加太多会让软限幅一直在工作，听感发毛。",
                           self.st_max)
        self.add(_two(row_ref, row_max))

    # ---------- 回调 ----------
    def _on_session_policy(self, key: str):
        # 切换会话策略：落盘并让核心进程立刻感知（核心监视配置热重载）
        if key not in ("local_primary", "independent"):
            return
        self._set("session_policy", key)
        try:
            import session
            if key == "local_primary" and session.in_remote_like():
                self.host.notify(
                    "已切换为本机优先：本会话（远程桌面）将在程序重启后不再显示界面",
                    ok=False)
        except Exception:
            pass

    def _on_block(self, v: float):
        self._set("block_ms", int(round(float(v))))
        self._update_latency()

    def _on_winvol(self, on: bool):
        self._set("use_windows_volume", bool(on))
        self.st_ref.setEnabled(bool(on))
        self.st_max.setEnabled(bool(on))

    def _on_outvol(self, v: float):
        """「输出设备音量」滑块：写配置并立即落盘，通知核心改输出端点系统音量（不重连）。"""
        try:
            val = round(max(0.02, min(1.0, float(v) / 100.0)), 4)
        except (TypeError, ValueError):
            return
        self.cfg.set("output_volume", val, force=True)
        ok = self.cfg.save_now()
        try:
            ipc.set_event(ipc.EV_OUT_VOL)
        except Exception:
            pass
        if not ok:
            self.host.notify("输出设备音量没能保存：%s" % (self.cfg.save_error or "未知错误"),
                             ok=False)

    # ---------- 示范音频（v1.14.9）----------
    def _demo_set_ui(self, playing: bool) -> None:
        self._demo_playing = bool(playing)
        self.btn_demo.setText("■ 停止" if playing else "▶ 示范")

    def _stop_demo(self, stop_sound: bool = True) -> None:
        if stop_sound:
            try:
                import winsound
                winsound.PlaySound(None, 0)
            except Exception:
                pass
        self._demo_timer.stop()
        self._demo_set_ui(False)

    def _demo_finished(self) -> None:
        # 按音频时长估的定时器到点：只恢复按钮（不再 PlaySound(None)，以免打断刚点的下一轮）
        self._demo_set_ui(False)

    def _on_demo_click(self):
        """试听示范音频：播放/停止切换；走系统默认输出 → CABLE → 引擎整条链。"""
        if self._demo_playing:
            self._stop_demo()
            return
        try:
            import demo_audio
            path = demo_audio.ensure_demo_wav()
            dur_ms = demo_audio.duration_ms()
        except Exception as exc:
            self.host.notify("示范音频准备失败：%s" % exc, ok=False)
            return
        try:
            import winsound
            winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC
                               | winsound.SND_NODEFAULT)
        except Exception as exc:
            self.host.notify("播放示范音频失败：%s" % exc, ok=False)
            return
        self._demo_set_ui(True)
        self._demo_timer.start(int(dur_ms) + 300)

    def hideEvent(self, e):
        # 切走设备页时停掉正在播的示范音频，避免声音突然从别的页面冒出来
        if getattr(self, "_demo_playing", False):
            self._stop_demo()
        super().hideEvent(e)

    def _rescan(self):
        try:
            ipc.set_event(ipc.EV_RESCAN)
        except Exception:
            pass
        self.host.notify("正在重新扫描设备…")

    def _apply(self):
        new_in = (self.cb_in.value() or "").strip()
        new_out = (self.cb_out.value() or "").strip()
        old_in = str(self.cfg.get("input_device", "") or "").strip()
        old_out = str(self.cfg.get("output_device", "") or "").strip()
        if new_in == old_in and new_out == old_out:
            self.host.notify("设备没有变化", ok=False)
            return
        patch = {"input_device": new_in, "output_device": new_out}
        # 换设备就清端点 ID：ID 只由核心进程在「真的选中」之后写回。
        # 留着旧 ID 的话，新名字万一枚举不到，引擎会顺着旧 ID 退回上一台设备。
        if new_in != old_in:
            patch["input_device_id"] = ""
        if new_out != old_out:
            patch["output_device_id"] = ""
        self.cfg.update(patch, force=True)
        ok = self.cfg.save_now()
        try:
            ipc.set_event(ipc.EV_RELOAD)
        except Exception:
            pass
        self.host.notify("已应用设备设置，正在重连…" if ok else
                         f"设备设置没能保存：{self.cfg.save_error or '未知错误'}",
                         ok=ok)
        self._update_actual()

    # ---------- 显示 ----------
    def _update_latency(self):
        blk = _f(self.cfg.get("block_ms"), 15)
        lat = blk * 2 + max(24.0, blk * 2 + 6) + 2.0
        self.lat_lbl.setText("当前端到端延迟约 %.0f ms（采集 / 队列 2 块 + 设备缓冲）" % lat)

    def _update_actual(self):
        st = getattr(self.host, "status", {}) or {}
        out = _st_str(st, "output")
        mode = st.get("out_mode")
        if out and out != "-":
            self.actual_lbl.setText("实际输出：%s%s" % (
                out, "（已绕过音效）" if mode == "raw" else "（经系统音效）"))
        else:
            self.actual_lbl.setText("实际输出：—")
        # 系统默认输出在嵌套的 guard 状态里（主进程把设备守护的状态原样放进来），
        # Tk 版也是这么读的。这里不能用顶层 default_name —— 那是个不存在的键，
        # 永远显示「—」。
        g = st.get("guard")
        if not isinstance(g, dict):
            g = {}
        d = _st_str(g, "default")
        tail = ""
        if _st_str(g, "error"):
            tail = "　⚠ %s" % _st_str(g, "error")
        elif _st_str(g, "rdp"):
            tail = "　· 远程桌面：不接管"
        elif _st_str(g, "virtual"):
            tail = "　（虚拟声卡 · 正常）"
        self.default_lbl.setText("系统默认输出：%s%s" % (d or "—", tail))
        if _st_str(g, "error"):
            self.default_lbl.setStyleSheet(
                "color: %s;" % rgba(THEME.p.danger, 1.0))
        else:
            self.default_lbl.setStyleSheet("")

    def _set_devices(self, ins, outs):
        cur_in = self.cb_in.value() or ""
        cur_out = self.cb_out.value() or ""
        items_in = [("", "自动（跟随系统）")] + [(n, n) for n in ins]
        items_out = [("", "自动（跟随系统）")] + [(n, n) for n in outs]
        if ins != self._ins:
            self._ins = list(ins)
            self.cb_in.set_items(items_in)
            self.cb_in.set_value(cur_in or str(self.cfg.get("input_device", "") or ""))
        if outs != self._outs:
            self._outs = list(outs)
            self.cb_out.set_items(items_out)
            self.cb_out.set_value(cur_out or str(self.cfg.get("output_device", "") or ""))

    # ---------- 同步 ----------
    def sync_from_config(self):
        self._loading = True
        try:
            self.cb_in.set_value(str(self.cfg.get("input_device", "") or ""))
            self.cb_out.set_value(str(self.cfg.get("output_device", "") or ""))
            self.st_block.setFValue(_f(self.cfg.get("block_ms"), 15))
            self.tg_follow.setChecked(_b(self.cfg.get("auto_follow_default", True)))
            self.tg_rdp.set_value(self.cfg.get("session_policy", "local_primary"))
            self.tg_winvol.setChecked(_b(self.cfg.get("use_windows_volume", True)))
            self.tg_align.setChecked(_b(self.cfg.get("align_output_volume", True)))
            self.sl_outvol.setFValue(_f(self.cfg.get("output_volume"), 0.30) * 100)
            self.st_ref.setFValue(_f(self.cfg.get("winvol_ref"), 0.20) * 100)
            self.st_max.setFValue(_f(self.cfg.get("winvol_max_db"), 10.0))
        finally:
            self._loading = False
        self.st_ref.setEnabled(_b(self.cfg.get("use_windows_volume", True)))
        self.st_max.setEnabled(_b(self.cfg.get("use_windows_volume", True)))
        self._update_latency()

    def sync(self, st: dict):
        self.host.status = st
        ins = _st_list(st, "inputs")
        outs = _st_list(st, "outputs")
        self._set_devices(ins, outs)
        self._update_actual()


# ---------------------------------------------------------------- 关于
class AboutPage(Page):
    def __init__(self, host):
        super().__init__(host)
        self._build()
        self.v.addStretch(1)
        self.sync_from_config()

    def _build(self):
        self.v.addWidget(self.head(
            "一个常驻的系统级响度处理器：把任意声音拉到目标响度，"
            "附带十段均衡、自动静音与设备接管。"))

        info = Card(padding=18)
        name = _lbl("音频均衡器", 18, "text", bold=True)
        info.lay.addWidget(name)
        info.lay.addWidget(_lbl("版本 v%s · 双进程（核心 + 界面）· 独立运行" % VERSION,
                                11, "text_muted"))
        info.lay.addWidget(_lbl(
            "核心进程负责音频引擎、自动静音、设备守护与托盘；界面按需启动，"
            "关掉界面不影响处理，开机自启只跑核心。", 11, "text_muted", wrap=True))
        self.v.addWidget(info)

        self.group("启动")
        self.tg_auto = ToggleSwitch(self._autostart_on())
        self.tg_auto.toggled.connect(self._on_autostart)
        self.row("rocket", "开机自动启动",
                 "写入当前用户的启动项（不需要管理员权限），开机后只跑核心、不弹窗口。",
                 self.tg_auto)

        self.group("外观")
        mode = str(self.cfg.get("ui_theme", "auto") or "auto")
        self.seg_mode = SegmentedControl(
            [("auto", "跟随系统"), ("light", "浅色"), ("dark", "深色")],
            mode if mode in ("auto", "light", "dark") else "auto")
        self.seg_mode.changed.connect(self._on_mode)
        self.row("bright", "明暗模式", "跟随系统会在系统切换深浅色时自动跟着变。",
                 self.seg_mode)

        preset = str(self.cfg.get("ui_preset", "acrylic") or "acrylic")
        self.seg_preset = SegmentedControl(
            [("acrylic", "亚克力"), ("monet", "莫奈"), ("miuix", "澎湃")],
            preset if preset in ("acrylic", "monet", "miuix") else "acrylic")
        self.seg_preset.changed.connect(self._on_preset)
        self.row("moon", "配色皮肤",
                 "亚克力：跟随壁纸的玻璃质感；莫奈：Material You；澎湃：Miuix。", self.seg_preset)

        self.group("配置文件")
        self.path_lbl = _lbl(self.cfg.path, 11, "text_muted", wrap=True)
        self.v.addWidget(self.path_lbl)
        btns = QWidget()
        bh = QHBoxLayout(btns)
        bh.setContentsMargins(2, 0, 2, 0)
        bh.setSpacing(8)
        b_open = QPushButton("打开所在文件夹")
        b_open.setObjectName("ghost")
        b_open.setFixedHeight(32)
        b_open.clicked.connect(self._open_folder)
        bh.addWidget(b_open, 0)
        b_export = QPushButton("导出配置…")
        b_export.setObjectName("ghost")
        b_export.setFixedHeight(32)
        b_export.clicked.connect(self._export_config)
        bh.addWidget(b_export, 0)
        b_import = QPushButton("导入配置…")
        b_import.setObjectName("ghost")
        b_import.setFixedHeight(32)
        b_import.clicked.connect(self._import_config)
        bh.addWidget(b_import, 0)
        self.b_restore = QPushButton("恢复最近备份")
        self.b_restore.setObjectName("ghost")
        self.b_restore.setFixedHeight(32)
        self.b_restore.setToolTip("把配置恢复成上一次自动轮换备份（.bak1）的内容")
        self.b_restore.clicked.connect(self._restore_backup)
        bh.addWidget(self.b_restore, 0)
        bh.addStretch(1)
        self.v.addWidget(btns)
        self.v.addWidget(_lbl(
            "「导出配置…」会把「我的预设」、均衡设置与程序音效/程序增强存成一个文件；"
            "「导入配置…」把文件合并进当前配置（同名预设以文件为准），"
            "设备、响度、主题等本机设置不受影响。"
            "每次保存前旧配置自动轮换备份 3 份（.bak1 最新），配置写坏时可用「恢复最近备份」回退。",
            11, "text_muted", wrap=True))

        # 日志与诊断（v1.14.18）：统一日志位置 + 一键导出脱敏诊断包
        self.group("日志与诊断")
        self.log_path_lbl = _lbl(diag.log_dir(), 11, "text_muted", wrap=True)
        self.v.addWidget(self.log_path_lbl)
        logbtns = QWidget()
        lh = QHBoxLayout(logbtns)
        lh.setContentsMargins(2, 0, 2, 0)
        lh.setSpacing(8)
        b_logdir = QPushButton("打开日志目录")
        b_logdir.setObjectName("ghost")
        b_logdir.setFixedHeight(32)
        b_logdir.clicked.connect(self._open_log_dir)
        lh.addWidget(b_logdir, 0)
        b_diag = QPushButton("导出诊断包…")
        b_diag.setObjectName("ghost")
        b_diag.setFixedHeight(32)
        b_diag.setToolTip("把最近 7 天的日志与脱敏后的配置摘要打成 zip，便于反馈问题")
        b_diag.clicked.connect(self._export_diag)
        lh.addWidget(b_diag, 0)
        lh.addStretch(1)
        self.v.addWidget(logbtns)
        self.v.addWidget(_lbl(
            "核心与界面进程的日志、未捕获异常（crash.log）都写在这个目录；"
            "「导出诊断包…」只收最近 7 天的日志与脱敏后的配置摘要"
            "（token / webhook / 密码等自动替换为 ***）。",
            11, "text_muted", wrap=True))

        # 全局快捷键（v1.14.18）
        self.group("全局快捷键")
        self.hk_edits = {}
        for key, title, desc in (
            ("hotkey_toggle", "切换响度均衡",
             "全局按下时开 / 关「响度均衡」，如 Ctrl+Alt+M；留空不注册。"),
            ("hotkey_mute", "切换自动静音",
             "全局按下时开 / 关「自动静音」；留空不注册。"),
            ("hotkey_next_preset", "切换到下一个 EQ 预设",
             "在内置档位与「我的预设」间循环切换（并自动开启频率均衡）；留空不注册。"),
        ):
            le = QLineEdit(str(self.cfg.get(key, "") or ""))
            le.setFixedWidth(170)
            le.setPlaceholderText("如 Ctrl+Alt+M")
            le.editingFinished.connect(
                lambda k=key, e=le: self._on_hotkey_edit(k, e))
            self.hk_edits[key] = le
            self.row("eq", title, desc, le)
        self.v.addWidget(_lbl(
            "格式：修饰键 Ctrl / Alt / Shift / Win + 主键（字母、数字、F1-F12、常用符号）。"
            "热键冲突或系统保留的组合会被 Windows 拒绝，窗口日志里会有提示。",
            11, "text_muted", wrap=True))

        self.v.addWidget(_lbl(
            "提示：处理链路有约 30–50 ms 延迟，看电影、听歌、玩游戏都无感；"
            "只在需要「边说边听」的实时监听场景才需要考虑调小缓冲。",
            11, "text_muted", wrap=True))

    def _autostart_on(self) -> bool:
        try:
            return bool(autostart.is_enabled())
        except Exception:
            return False

    def _on_autostart(self, on: bool):
        ok = autostart.set_enabled(bool(on))
        if not ok:
            self.host.notify("开机自启设置失败（注册表不可写）", ok=False)
            self._loading = True
            try:
                self.tg_auto.setChecked(self._autostart_on())
            finally:
                self._loading = False
            return
        self.host.notify("已开启开机自启" if on else "已关闭开机自启")

    def _on_mode(self, mode: str):
        self.cfg.set("ui_theme", mode)
        THEME.set_mode(mode)
        self.host.apply_theme()

    def _on_preset(self, name: str):
        self.cfg.set("ui_preset", name)
        THEME.set_preset(name)
        self.host.apply_theme()

    def _open_folder(self):
        try:
            os.startfile(os.path.dirname(self.cfg.path))
        except Exception:
            self.host.notify("打不开文件夹", ok=False)

    def _open_log_dir(self):
        if not diag.open_log_dir():
            self.host.notify("打不开日志目录", ok=False)

    def _export_diag(self):
        """导出脱敏诊断包（v1.14.18）：最近 7 天日志 + 配置摘要，不含明文凭据。"""
        path, _ = QFileDialog.getSaveFileName(
            self, "导出诊断包", diag.default_export_path(), "ZIP 压缩包 (*.zip)")
        if not path:
            return
        if not path.lower().endswith(".zip"):
            path += ".zip"
        try:
            out = diag.collect(path)
        except Exception as e:
            QMessageBox.warning(self, "导出失败", "没能生成诊断包：%s" % e)
            return
        self.host.notify("已导出诊断包：%s" % out)

    def _export_config(self):
        default_name = "音频均衡器配置-%s.json" % time.strftime("%Y%m%d")
        path, _ = QFileDialog.getSaveFileName(
            self, "导出配置", default_name, "配置文件 (*.json)")
        if not path:
            return
        if not path.lower().endswith(".json"):
            path += ".json"
        try:
            obj = export_transfer(self.cfg)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=2)
        except Exception as e:
            QMessageBox.warning(self, "导出失败", "没能写入配置文件：%s" % e)
            return
        n = len((obj.get("data") or {}).get("eq_custom_presets") or {})
        self.host.notify("已导出配置（含 %d 个自定义预设）" % n)

    def _on_hotkey_edit(self, key: str, le: QLineEdit):
        """快捷键输入完成：规范化 / 校验并保存（v1.14.18）。"""
        from hotkeys import normalize_hotkey, parse_hotkey
        raw = le.text().strip()
        if not raw:
            if str(self.cfg.get(key, "") or ""):
                self._set(key, "")
            le.setText("")
            return
        if parse_hotkey(raw) is None:
            self.host.notify("快捷键格式不对：应为 修饰键+主键，如 Ctrl+Alt+M", ok=False)
            le.setText(str(self.cfg.get(key, "") or ""))
            return
        norm = normalize_hotkey(raw)
        le.setText(norm)
        if str(self.cfg.get(key, "") or "") != norm:
            self._set(key, norm)
            self.host.notify("快捷键已更新")

    def _restore_backup(self):
        """把配置恢复成最近自动备份（.bak1）的内容（v1.14.18）。"""
        from config import backup_paths, restore_backup
        baks = backup_paths(self.cfg.path)
        if not baks:
            QMessageBox.information(
                self, "恢复备份", "还没有自动备份（保存过至少一次配置后才会生成）。")
            return
        ret = QMessageBox.question(
            self, "恢复最近备份",
            "用最近的自动备份（%s）覆盖当前配置？\n"
            "当前配置会先保留一份 .corrupt 副本，恢复后界面立即刷新。"
            % os.path.basename(baks[0]))
        if ret != QMessageBox.Yes:
            return
        try:
            import shutil
            shutil.copy2(self.cfg.path, self.cfg.path + ".before-restore.bak")
        except Exception:
            pass
        if restore_backup(self.cfg.path, 1):
            try:
                self.cfg.load()
            except Exception:
                pass
            self.host.notify("已恢复最近备份的配置，页面已刷新")
            try:
                self.sync_from_config()
            except Exception:
                pass
        else:
            self.host.notify("恢复失败：备份文件读不动", ok=False)

    def _import_config(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "导入配置", "", "配置文件 (*.json);;所有文件 (*.*)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                obj = json.load(f)
        except Exception as e:
            QMessageBox.warning(self, "导入失败", "文件无法读取或不是有效的 JSON：%s" % e)
            return
        # 先预览差异再确认（v1.14.17）：让用户看到会改哪些项，防止覆盖调好的参数
        try:
            rows, _notes = preview_transfer(self.cfg, obj)
        except ValueError as e:
            QMessageBox.warning(self, "导入失败", str(e))
            return
        except Exception as e:
            QMessageBox.warning(self, "导入失败", "无法解析这份配置：%s" % e)
            return
        shown = rows[:12]
        body = "导入将进行以下修改：\n\n" + "\n".join("· %s" % r for r in shown)
        if len(rows) > 12:
            body += "\n……共 %d 项变更" % len(rows)
        body += ("\n\n自定义预设与程序设置会合并，同名的以文件为准；"
                 "设备、响度、主题等本机设置不受影响。")
        ret = QMessageBox.question(self, "导入配置", body)
        if ret != QMessageBox.Yes:
            return
        try:
            notes = apply_transfer(self.cfg, obj)
        except ValueError as e:
            QMessageBox.warning(self, "导入失败", str(e))
            return
        except Exception as e:
            QMessageBox.warning(self, "导入失败", "导入时出错：%s" % e)
            return
        for p in getattr(self.host, "pages", []) or []:
            try:
                p.sync_from_config()
            except Exception:
                pass
        parts = []
        if "presets" in notes:
            parts.append("自定义预设 %d 个" % notes["presets"])
        if "effects" in notes:
            parts.append("程序音效 %d 条" % notes["effects"])
        if "boosts" in notes:
            parts.append("程序增强 %d 条" % notes["boosts"])
        if notes.get("gains"):
            parts.append("均衡增益")
        self.host.notify("已导入：" + ("、".join(parts) if parts else "配置"))

    def sync_from_config(self):
        self._loading = True
        try:
            self.tg_auto.setChecked(self._autostart_on())
            mode = str(self.cfg.get("ui_theme", "auto") or "auto")
            self.seg_mode.set_value(mode if mode in ("auto", "light", "dark") else "auto")
            preset = str(self.cfg.get("ui_preset", "acrylic") or "acrylic")
            self.seg_preset.set_value(preset if preset in ("acrylic", "monet", "miuix")
                                      else "acrylic")
            self.path_lbl.setText(self.cfg.path)
        finally:
            self._loading = False

    def refresh_theme(self):
        super().refresh_theme()
        self.seg_mode.restyle()
        self.seg_preset.restyle()
