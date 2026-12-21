"""无边框窗口：去掉系统标题栏，客户区铺满整窗，但拖动 / 吸附 / 缩放仍走系统。

为什么不用 `overrideredirect(True)`：那样窗口会变成「没人管」的 —— 不能拖、不能
缩放、不进任务栏、Win+方向键贴边失效、双击标题栏不最大化。Tk 又没有 Qt 的
`startSystemMove/startSystemResize`，所以走第三条路：**子类化窗口过程**，只做三件事：

  · WM_NCCALCSIZE 返回 0 —— 告诉系统「非客户区高度为 0」，标题栏与边框不再绘制；
  · WM_NCHITTEST —— 顶部 `title_h` 像素报 HTCAPTION（系统按标题栏处理：拖动、
    双击最大化、拖到屏幕边缘吸附），四周 `border` 像素报对应 HT* 边框（系统按
    边框处理：原生缩放，连光标形状都是对的），其余交回默认处理（HTCLIENT）；
  · WM_NCDESTROY —— 把原来的窗口过程装回去，避免退出时悬空指针。

这样所有窗口行为都是系统原生的，程序只需要画自己的标题栏。副作用是 NCCALCSIZE
之后系统不再画圆角和阴影，得额外给 DWM 打两个属性（见 `_round_corners`）。
"""
import ctypes
import sys
from ctypes import wintypes

WM_NCCALCSIZE = 0x0083
WM_NCHITTEST = 0x0084
WM_NCDESTROY = 0x0082

HTCLIENT = 1
HTCAPTION = 2
HTLEFT, HTRIGHT, HTTOP, HTTOPLEFT, HTTOPRIGHT = 10, 11, 12, 13, 14
HTBOTTOM, HTBOTTOMLEFT, HTBOTTOMRIGHT = 15, 16, 17

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_FRAMECHANGED = 0x0020

DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWC_ROUND = 2

_user32 = ctypes.windll.user32
if hasattr(_user32, "SetWindowLongPtrW"):
    _set_wndproc = _user32.SetWindowLongPtrW
    _get_wndproc = _user32.GetWindowLongPtrW
else:                                     # 32 位 Python
    _set_wndproc = _user32.SetWindowLongW
    _get_wndproc = _user32.GetWindowLongW

_LRESULT = ctypes.c_ssize_t
_WPARAM = ctypes.c_size_t
_LPARAM = ctypes.c_ssize_t
_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wintypes.HWND, wintypes.UINT,
                              _WPARAM, _LPARAM)

_set_wndproc.restype = ctypes.c_void_p
_set_wndproc.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
_get_wndproc.restype = ctypes.c_void_p
_get_wndproc.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.DefWindowProcW.restype = _LRESULT
_user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM]
# CallWindowProcW 的第一个参数是「窗口过程地址」：不声明成 c_void_p 会当成 c_int，
# 64 位地址一传就 OverflowError，而回调里的异常会被 ctypes 吞掉 —— 表现是窗口
# 收到消息后什么都没发生（标题栏抹不掉、按钮也没反应）。
_user32.CallWindowProcW.restype = _LRESULT
_user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND,
                                    wintypes.UINT, _WPARAM, _LPARAM]
_user32.ScreenToClient.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
_user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.IsZoomed.argtypes = [wintypes.HWND]
_user32.IsZoomed.restype = wintypes.BOOL
_user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
_user32.MonitorFromWindow.restype = wintypes.HMONITOR

MONITOR_DEFAULTTONEAREST = 0x00000002


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD),
                ("rcMonitor", _RECT),
                ("rcWork", _RECT),
                ("dwFlags", wintypes.DWORD)]


def _work_area(hwnd):
    """窗口所在显示器的工作区（不含任务栏）。拿不到返回 None。"""
    try:
        mon = _user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        if not mon:
            return None
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if not _user32.GetMonitorInfoW(mon, ctypes.byref(mi)):
            return None
        return mi.rcWork
    except Exception:
        return None


class _NCCALCSIZEPARAMS(ctypes.Structure):
    _fields_ = [("rgrc", _RECT * 3),
                ("lppos", ctypes.POINTER(_RECT))]


class _Frame:
    """一个窗口的自绘标题栏状态。"""

    def __init__(self, hwnd, title_h, border, exclude):
        self.hwnd = hwnd
        self.title_h = int(title_h)
        self.border = int(border)
        # exclude() -> [(x1, y1, x2, y2), ...] 客户区坐标：这些区域不当作标题栏
        # （窗口按钮、右上角的状态胶囊等），否则点不到。
        self.exclude = exclude


_frames = {}          # hwnd -> _Frame
_procs = {}           # hwnd -> (_WNDPROC, old_proc)


def _client_point(hwnd, lparam):
    """lParam 里的屏幕坐标 → 客户区坐标（物理像素，和 canvas 坐标一致）。"""
    pt = wintypes.POINT(ctypes.c_short(lparam & 0xFFFF).value,
                        ctypes.c_short((lparam >> 16) & 0xFFFF).value)
    _user32.ScreenToClient(hwnd, ctypes.byref(pt))
    return pt.x, pt.y


def _hit_test(frame, hwnd, lparam):
    x, y = _client_point(hwnd, lparam)
    r = wintypes.RECT()
    if not _user32.GetClientRect(hwnd, ctypes.byref(r)):
        return None
    w, h = r.right, r.bottom
    b = frame.border
    # 右下两个角要给「关闭」按钮让路，但边框命中优先（和系统一致）
    left = x < b
    right = x >= w - b
    top = y < b
    bottom = y >= h - b
    if top and left:
        return HTTOPLEFT
    if top and right:
        return HTTOPRIGHT
    if bottom and left:
        return HTBOTTOMLEFT
    if bottom and right:
        return HTBOTTOMRIGHT
    if left:
        return HTLEFT
    if right:
        return HTRIGHT
    if top:
        return HTTOP
    if bottom:
        return HTBOTTOM
    if y < frame.title_h:
        try:
            for box in frame.exclude() or ():
                if box[0] <= x <= box[2] and box[1] <= y <= box[3]:
                    return HTCLIENT
        except Exception:
            pass
        return HTCAPTION
    return HTCLIENT


def _round_corners(hwnd):
    """Win11：NCCALCSIZE 抹掉边框后圆角也会没，显式要回来。"""
    if getattr(sys.getwindowsversion(), "build", 0) < 22000:
        return
    try:
        dwm = ctypes.windll.dwmapi
        v = ctypes.c_int(DWMWC_ROUND)
        dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd),
                                  DWMWA_WINDOW_CORNER_PREFERENCE,
                                  ctypes.byref(v), 4)
    except Exception:
        pass


def toplevel_hwnd(root):
    """Tk 顶层窗口的真实 HWND（winfo_id() 是客户区子窗口）。"""
    try:
        h = int(_user32.GetParent(ctypes.c_void_p(int(root.winfo_id()))) or 0)
        return h or int(root.winfo_id())
    except Exception:
        return 0


def window_size(root):
    """窗口外框尺寸（物理像素）。自绘标题栏后它 == 客户区尺寸。"""
    try:
        hwnd = toplevel_hwnd(root)
        r = wintypes.RECT()
        _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        if hwnd and _user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return r.right - r.left, r.bottom - r.top
    except Exception:
        pass
    return 0, 0


def client_size(root):
    """当前客户区尺寸（物理像素）。比 winfo_width() 可靠：后者要等 Tk 处理完
    WM_SIZE 才更新，紧接着改尺寸时读到的还是旧值。"""
    try:
        hwnd = toplevel_hwnd(root)
        r = wintypes.RECT()
        _user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        if hwnd and _user32.GetClientRect(hwnd, ctypes.byref(r)):
            return r.right, r.bottom
    except Exception:
        pass
    return 0, 0


def install(root, title_h=44, border=6, exclude=None):
    """给 Tk 顶层窗口装上自绘标题栏。返回 True 表示成功。

    title_h / border 用客户区像素（Tk 在系统 DPI 感知下就是物理像素）。
    exclude：回调，返回「不当作标题栏」的矩形列表（窗口按钮等）。
    返回 (dx, dy)：系统边框的宽高。Tk 的 `wm geometry` 是「客户区尺寸」，但它会
    按窗口样式再加上一圈边框 —— 边框被我们抹掉后，这圈会变成「多出来的客户区」，
    不加补偿的话每次保存/下次启动窗口都会悄悄长大一点（宽 +18、高 +39）。
    调用方按 `geometry(w-dx, h-dy)` 请求即可得到精确的 w×h 客户区。
    失败返回 None，调用方应退回系统标题栏，功能不受影响。
    """
    if sys.platform != "win32":
        return None
    try:
        # Tk 的 toplevel 是「第一次映射」时才建出来的：在那之前 winfo_id() 是客户区
        # 子窗口，GetParent 返回 0。子类化到子窗口上什么也不会发生（还很难查），
        # 所以先强制建窗口；仍然拿不到父窗口就放弃，让调用方退回系统标题栏。
        root.update_idletasks()
        hwnd = int(_user32.GetParent(ctypes.c_void_p(int(root.winfo_id()))) or 0)
        if not hwnd:
            return None
        frame = _Frame(hwnd, title_h, border, exclude or (lambda: ()))
        # 先量一下「当前还被系统画着的」边框尺寸，用来补偿 Tk 的客户区算法
        wr, cr = wintypes.RECT(), wintypes.RECT()
        _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        _user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        dx = dy = 0
        if _user32.GetWindowRect(hwnd, ctypes.byref(wr)) and \
                _user32.GetClientRect(hwnd, ctypes.byref(cr)):
            dx = (wr.right - wr.left) - cr.right
            dy = (wr.bottom - wr.top) - cr.bottom

        def _proc(h, msg, wp, lp):
            try:
                f = _frames.get(int(h or 0))
                if f is not None:
                    if msg == WM_NCCALCSIZE and wp:
                        # wp=TRUE 时 lParam 是 NCCALCSIZE_PARAMS，rgrc[0] 是系统算好的
                        # （非最大化时）。**必须把窗口矩形抄进 rgrc[0]** 再返回 0：
                        # 直接 return 0 的意思是「沿用系统算的客户区」，也就是标题栏
                        # 照样留着 —— 只 return 0 是这一整套里最容易踩的坑。
                        params = ctypes.cast(
                            lp, ctypes.POINTER(_NCCALCSIZEPARAMS)).contents
                        if _user32.IsZoomed(h):
                            # 最大化时系统把窗口外框故意放大一圈（-9..屏幕+9），
                            # 让边框延伸到屏幕外，看起来「没有边框」。我们把非客户区
                            # 抹成 0 之后这圈就变成真的越界：任务栏那一侧被遮住、
                            # 内容被裁掉约 9px。这里直接贴回工作区。
                            wa = _work_area(h)
                            if wa is not None:
                                params.rgrc[0] = wa
                                return 0
                        params.rgrc[0] = params.rgrc[1]
                        return 0
                    if msg == WM_NCHITTEST:
                        base = _user32.DefWindowProcW(h, msg, wp, lp)
                        if base == HTCLIENT:
                            got = _hit_test(f, h, lp)
                            if got is not None:
                                return got
                        return base
                    if msg == WM_NCDESTROY:
                        pair = _procs.pop(int(h or 0), None)
                        _frames.pop(int(h or 0), None)
                        if pair and pair[1]:
                            _set_wndproc(h, -4, pair[1])
            except Exception:
                pass
            pair = _procs.get(int(h or 0))
            old = pair[1] if pair else 0
            if old:
                return _user32.CallWindowProcW(ctypes.c_void_p(old), h, msg, wp, lp)
            return _user32.DefWindowProcW(h, msg, wp, lp)

        cb = _WNDPROC(_proc)
        old = _set_wndproc(hwnd, -4, ctypes.cast(cb, ctypes.c_void_p))
        _frames[hwnd] = frame
        _procs[hwnd] = (cb, old)          # 保住回调对象，被 GC 会直接崩
        # 子类化只是「以后的消息」走我们的过程；已经算好的非客户区不会自己变。
        # SWP_FRAMECHANGED 强制系统重新解析一次 WM_NCCALCSIZE，标题栏这一下才真的没。
        _user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                         ctypes.c_int, ctypes.c_int,
                                         ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        _user32.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                             SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER)
        _round_corners(hwnd)
        return (dx, dy)
    except Exception:
        return None
