# -*- coding: utf-8 -*-
"""全局快捷键（v1.14.18）：Win32 RegisterHotKey + Qt 原生事件过滤。

只在界面进程注册（核心进程不需要）。热键文本格式如 ``"Ctrl+Alt+M"``：
修饰键 Ctrl / Alt / Shift / Win，主键 A-Z、0-9、F1-F12 与若干常用符号键。
"""
import ctypes
import sys
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter, QCoreApplication, QObject, Signal

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

_MODS = {"ctrl": MOD_CONTROL, "control": MOD_CONTROL,
         "alt": MOD_ALT, "shift": MOD_SHIFT,
         "win": MOD_WIN, "meta": MOD_WIN}

_VK_EXTRA = {"space": 0x20, "enter": 0x0D, "return": 0x0D,
             "esc": 0x1B, "escape": 0x1B, "tab": 0x09,
             "backspace": 0x08, "del": 0x2E, "delete": 0x2E,
             "insert": 0x2D, "home": 0x24, "end": 0x23,
             "pageup": 0x21, "pagedown": 0x22,
             "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
             "`": 0xC0, "-": 0xBD, "=": 0xBB, "[": 0xDB, "]": 0xDD,
             "\\": 0xDC, ";": 0xBA, "'": 0xDE, ",": 0xBC, ".": 0xBE, "/": 0xBF}

HOTKEY_NAMES = ("hotkey_toggle", "hotkey_mute", "hotkey_next_preset")


def parse_hotkey(text):
    """把 "Ctrl+Alt+M" 解析成 (mods, vk)；非法返回 None。"""
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None
    parts = [p.strip().lower() for p in raw.replace("＋", "+").split("+")]
    if not parts or not parts[-1]:
        return None
    key = parts[-1]
    mods = 0
    for p in parts[:-1]:
        m = _MODS.get(p)
        if not m:
            return None
        mods |= m
    if not mods:
        return None          # 至少一个修饰键：否则单键会抢占普通打字
    if len(key) == 1 and key.isalnum():
        vk = ord(key.upper())
    elif len(key) >= 2 and key[0] == "f" and key[1:].isdigit() and 1 <= int(key[1:]) <= 12:
        vk = 0x70 + int(key[1:]) - 1
    else:
        vk = _VK_EXTRA.get(key)
    if not vk:
        return None
    return mods | MOD_NOREPEAT, vk


def normalize_hotkey(text):
    """规范成 "Ctrl+Alt+M" 显示；非法返回 ""。"""
    parsed = parse_hotkey(text)
    if not parsed:
        return ""
    mods, vk = parsed
    names = []
    if mods & MOD_CONTROL:
        names.append("Ctrl")
    if mods & MOD_ALT:
        names.append("Alt")
    if mods & MOD_SHIFT:
        names.append("Shift")
    if mods & MOD_WIN:
        names.append("Win")
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        key = chr(vk)
    elif 0x70 <= vk <= 0x7B:
        key = "F%d" % (vk - 0x70 + 1)
    else:
        key = next((k for k, v in _VK_EXTRA.items() if v == vk), "")
    return "+".join(names + [key]) if key else ""


class _MSG(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("message", wintypes.UINT),
                ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
                ("time", wintypes.DWORD), ("pt", wintypes.POINT),
                ("lPrivate", wintypes.DWORD)]


class _NativeFilter(QAbstractNativeEventFilter):
    def __init__(self, owner):
        super().__init__()
        self._owner = owner

    def nativeEventFilter(self, event_type, message):
        try:
            if event_type == b"windows_generic_MSG":
                msg = ctypes.cast(int(message), ctypes.POINTER(_MSG)).contents
                if msg.message == WM_HOTKEY:
                    self._owner.handle_wparam(msg.wParam)
        except Exception:
            pass
        return False, 0


class HotkeyManager(QObject):
    """注册 / 注销全局热键；按下时发 triggered(名称)。"""

    triggered = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._registered = {}       # 热键 id → 名称
        self._filter = _NativeFilter(self)
        self._app = None
        self._next_id = 0x5A10

    def apply(self, mapping):
        """mapping: {名称: 热键字符串}。先全部注销再按新的注册。"""
        self.unregister_all()
        if not sys.platform.startswith("win"):
            return
        app = QCoreApplication.instance()
        if app is not None and self._app is not app:
            app.installNativeEventFilter(self._filter)
            self._app = app
        for name, text in (mapping or {}).items():
            parsed = parse_hotkey(text)
            if not parsed:
                continue
            mods, vk = parsed
            hid = self._next_id
            self._next_id += 1
            if ctypes.windll.user32.RegisterHotKey(None, hid, mods, vk):
                self._registered[hid] = name

    def unregister_all(self):
        if sys.platform.startswith("win"):
            for hid in list(self._registered):
                try:
                    ctypes.windll.user32.UnregisterHotKey(None, hid)
                except Exception:
                    pass
        self._registered.clear()

    def handle_wparam(self, wparam):
        name = self._registered.get(int(wparam))
        if name:
            self.triggered.emit(name)
            return True
        return False

    def registered_names(self):
        return list(self._registered.values())
