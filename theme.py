"""主题：亚克力窗口 + 跟随系统深色（也可手动固定深/浅）。

这里的「亚克力」由三层拼出来，缺一层就能看出区别：
  1) DWM 给窗口挂背板（Win11: DWMWA_SYSTEMBACKDROP_TYPE=3；
     Win10 退回 SetWindowCompositionAttribute 的 ACCENT_ENABLE_ACRYLICBLURBEHIND）；
  2) 标题栏切到深色 / 指定标题栏底色，否则浅色标题栏配深色界面特别割裂；
  3) 客户区不依赖 DWM 的模糊：Tk 会把 Canvas 涂成不透明，实测 DWM 的模糊
     一条也透不过来。所以真正的"毛玻璃"是 gui._capture_glass 抓屏 + 高斯模糊
     + 加色调铺成底色（窗口移动/缩放后会重新抓，见 _on_root_configure）。

也就是说：-alpha 必须保持 1.0。整窗半透明会让文字跟着发灰（Tk 没有
"半透明控件"），得不偿失；背景的模糊效果由第 3 层负责。
"""
import ctypes
import sys

FONT = "Microsoft YaHei UI"

DARK = {
    "bg": "#171a21",
    "card": "#212630",
    "card2": "#2a303b",
    "line": "#333a47",
    "text": "#eef1f7",
    "sub": "#adb7c6",
    "dim": "#9aa4b4",          # 深色下 8~9px 的小字（EQ 刻度、频段值）用它：
                               # 原来的 #8a93a1 在 #212630 卡片上只有 4.8:1，看着发灰发虚
    "accent": "#4d8dff",
    "accent_dim": "#3a5b96",
    "on_accent": "#0b1020",    # 深色主题的 accent 偏亮，白字只有 3.2:1；用深字 5.9:1
    "track": "#3a414e",
    "ok": "#3ecf8e",
    "warn": "#f5a524",
    "err": "#ff6b6b",
    "sidebar": "#1b1f26",
    # 侧栏导航：选中项是「低饱和的 accent 底 + 左侧短竖条」，和内容区的卡片
    # 不是同一种灰 —— 否则选中态和普通卡片糊在一起，看不出现在在哪一页。
    "nav_active": "#28303e",
    "nav_hover": "#232935",
}

LIGHT = {
    "bg": "#e9edf5",
    "card": "#fcfdff",         # 不用纯白：整页纯白在浅色下会发飘、边界也看不出来
    "card2": "#f1f4fa",
    "line": "#e2e8f2",
    "text": "#1a2230",
    "sub": "#575f6d",
    "dim": "#6b7382",          # 原来 #98a0ae 只有 2.3:1，浅色下几乎看不清
    "accent": "#2662ef",       # 原来的 #2f6bff 配白字只有 4.50:1，压线；这个 5.15:1
    "accent_dim": "#b9cdff",
    "on_accent": "#ffffff",
    "track": "#dfe4ed",
    "ok": "#0f9159",
    "warn": "#b45309",
    "err": "#d02f2f",
    "sidebar": "#e5e9f2",
    "nav_active": "#e3ebfd",
    "nav_hover": "#edf1f9",
}

_cache = {}
_last_dark = None          # 上一次成功读到的系统外观（读注册表失败时沿用）


def palette(dark=None):
    if dark is None:
        dark = system_dark()
    return DARK if dark else LIGHT


def system_dark():
    """系统「应用模式」是不是深色。

    读不到时沿用上一次成功读到的值（没有就按深色，本程序主打深色）：
    注册表偶发读取失败时界面会从浅色闪成深色再切回来，很难看。
    """
    global _last_dark
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
        v, _ = winreg.QueryValueEx(k, "AppsUseLightTheme")
        winreg.CloseKey(k)
        _last_dark = (int(v) == 0)
        return _last_dark
    except Exception:
        return True if _last_dark is None else _last_dark


# ---------- 亚克力 ----------
class _MARGINS(ctypes.Structure):
    _fields_ = [("l", ctypes.c_int), ("r", ctypes.c_int),
                ("t", ctypes.c_int), ("b", ctypes.c_int)]


class _ACCENT_POLICY(ctypes.Structure):
    _fields_ = [("AccentState", ctypes.c_int), ("AccentFlags", ctypes.c_int),
                ("GradientColor", ctypes.c_uint), ("AnimationId", ctypes.c_int)]


class _WCADATA(ctypes.Structure):
    _fields_ = [("Attribute", ctypes.c_int), ("Data", ctypes.c_void_p),
                ("SizeOfData", ctypes.c_size_t)]


def _hwnd(root):
    """Tk 的顶层 HWND：winfo_id() 拿到的是客户区子窗口，父窗口才带标题栏。

    必须显式声明 restype=c_void_p：64 位下 HWND 是 64 位，用默认 c_int
    接会被截断，DwmSetWindowAttribute 就静默失败（标题栏一直是浅色）。
    """
    user32 = ctypes.windll.user32
    user32.GetParent.restype = ctypes.c_void_p
    user32.GetParent.argtypes = [ctypes.c_void_p]
    h = user32.GetParent(ctypes.c_void_p(int(root.winfo_id())))
    return int(h) if h else int(root.winfo_id())


def _hex_to_bgr(color, alpha=0xCC):
    c = color.lstrip("#")
    r, g, b = int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    return (alpha << 24) | (b << 16) | (g << 8) | r


def apply_acrylic(root, dark, alpha=1.0):
    """给窗口挂亚克力背板 + 深色标题栏。失败就静默降级（不影响功能）。

    alpha 固定 1.0：整窗半透明会让 Tk 把文字一起变灰（没有"半透明控件"），
    而背景的模糊由 gui._capture_glass 负责，不需要靠窗口透明度透出来。
    """
    try:
        hwnd = _hwnd(root)
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        dwm.DwmSetWindowAttribute.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                              ctypes.c_void_p, ctypes.c_uint]
        build = getattr(sys.getwindowsversion(), "build", 0)
        # 深色标题栏（Win10 1809+ / Win11 都是 20）
        v = ctypes.c_int(1 if dark else 0)
        dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 20, ctypes.byref(v), 4)
        # 标题栏背景色匹配内容区：浅色模式下光靠 attribute 20 会给系统灰，
        # 和内容区的浅蓝白不搭；用 DWMWA_CAPTION_COLOR(35) 显式指定颜色。
        if build >= 22000:
            try:
                pal = palette(dark)
                hexc = pal["bg"].lstrip("#")
                r, g, b = int(hexc[0:2], 16), int(hexc[2:4], 16), int(hexc[4:6], 16)
                color = ctypes.c_uint((b << 16) | (g << 8) | r)   # DWM 用 COLORREF (BGR)
                dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 35,
                                          ctypes.byref(color), 4)
                # 标题栏文字：深色主题用浅字，浅色主题用深字（DWMWA_TEXT_COLOR=36）
                t = pal["text"].lstrip("#")
                tr, tg, tb = int(t[0:2], 16), int(t[2:4], 16), int(t[4:6], 16)
                tcol = ctypes.c_uint((tb << 16) | (tg << 8) | tr)
                dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 36,
                                          ctypes.byref(tcol), 4)
            except Exception:
                pass
        if build >= 22000:
            bd = ctypes.c_int(3)      # 3 = DWMSBT_TRANSIENTWINDOW（亚克力）
            dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 38, ctypes.byref(bd), 4)
        else:
            _win10_blur(hwnd, dark)
        root.attributes("-alpha", float(alpha))
    except Exception:
        try:
            root.attributes("-alpha", 1.0)
        except Exception:
            pass


def _win10_blur(hwnd, dark):
    try:
        user32 = ctypes.windll.user32
        # 和 _hwnd() 里一样：64 位下 HWND 必须走 c_void_p，
        # 用默认 c_int 会被截断，亚克力静默失效（现象和「没效果」一模一样）
        user32.SetWindowCompositionAttribute.restype = ctypes.c_int
        user32.SetWindowCompositionAttribute.argtypes = [ctypes.c_void_p,
                                                         ctypes.c_void_p]
        policy = _ACCENT_POLICY()
        policy.AccentState = 4                    # ACCENT_ENABLE_ACRYLICBLURBEHIND
        policy.AccentFlags = 2
        policy.GradientColor = _hex_to_bgr("#202020" if dark else "#f0f2f7", 0x99)
        data = _WCADATA()
        data.Attribute = 19                       # WCA_ACCENT_POLICY
        data.SizeOfData = ctypes.sizeof(policy)
        data.Data = ctypes.cast(ctypes.byref(policy), ctypes.c_void_p)
        user32.SetWindowCompositionAttribute(ctypes.c_void_p(int(hwnd)),
                                             ctypes.byref(data))
    except Exception:
        pass


def set_dpi_aware():
    """System DPI 感知（100%→200% 整档缩放清晰，界面不被系统拉糊）。

    为什么不用 Per-Monitor V2：Tk 8.6 不处理 WM_DPICHANGED，窗口拖到不同缩放的
    显示器上会整体错位（控件、画布、抓屏坐标全部对不上）。代价是混合 DPI 多屏时
    窗口在副屏会被 DWM 位图拉伸、略糊 —— 本程序窗口固定不大，可以接受。
    """
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


# ---------- 颜色工具 ----------
def _rgb(color):
    c = color.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def mix(c1, c2, t):
    """在两色之间插值（t=0 返回 c1）。用于 hover / 动画中间色。"""
    t = max(0.0, min(1.0, float(t)))
    r1, g1, b1 = _rgb(c1)
    r2, g2, b2 = _rgb(c2)
    return "#%02x%02x%02x" % (int(r1 + (r2 - r1) * t),
                              int(g1 + (g2 - g1) * t),
                              int(b1 + (b2 - b1) * t))


def alpha_on(color, bg, a):
    """把 color 以 a 的不透明度压到 bg 上（模拟半透明色块）。"""
    return mix(bg, color, a)
