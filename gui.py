"""主界面：左侧导航 + 四页，全自绘，亚克力背景，跟随系统深色。

界面不依赖 ttk 主题（只有下拉框用 ttk）：卡片、开关、滑块、按钮都由
ui_kit 用 PIL 形状 + Canvas 文本画出来，所以圆角抗锯齿、hover 会变色、
深浅色切换只要换一套调色板。

刷新策略：页面内容只在切页 / 改窗口大小 / 改动后重建；实时数值（响度、
增益、状态、保存状态）只改文字和坐标，不重建 —— 否则拖滑块会被打断。
"""
import math
import os
import time
import tkinter as tk
import traceback
from tkinter import ttk

from PIL import Image, ImageEnhance, ImageFilter, ImageGrab, ImageTk

import autostart
import chrome
import ipc
import procdesc
import theme
import ui_kit
from config import window_size_ok
from dsp import EQ_BANDS, EQ_GAIN_LIMIT, eq_band_label
from theme import FONT

# 版本号与预设表放在 presets.py：Qt 界面（ui_qt/）也读同一份，
# 避免两套界面的预设/版本号各写一份、改一处漏一处。
from presets import (APP_TITLE, EQ_PRESETS, LOUD_PRESETS, PRESET_KEYS,
                     VERSION)

SIDE_W = 192

NAV = [("loudness", "响度均衡"), ("eq", "频率均衡"), ("mute", "自动静音"),
       ("device", "音频设备"), ("about", "关于")]

# 侧栏图标名（ui_kit.icon 里的形状）。NAV 保持二元组：_audit_buttons.py 等
# 自检脚本按 (key, label) 解包，别再往里塞第三个元素。
NAV_ICON = {"loudness": "loudness", "eq": "eq", "mute": "mute",
            "device": "device", "about": "about"}

METER_LO, METER_HI = -45.0, -5.0

# 参与「预设是否还成立」判定的键。enabled 不算：它是总开关，
# 关掉均衡不该让预设高亮跳到「自定义」；其余五个就是预设真正定义的东西。
def _eq_gain_text(v):
    """推子下面的小数字：0 不显示（平直时整行干净），其余带符号。"""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(v) or abs(v) < 0.5:
        return ""
    return "%+d" % int(round(v))


def _as_float(v, default=0.0):
    """状态文件里的数值可能缺失 / 是 None / 是字符串 / 是 NaN，统一收口。

    失败或非有限值都返回 default（可以是 None），调用方不用再各写一遍 try。
    """
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    return x if math.isfinite(x) else default


def _fmt_db(v):
    """增益显示。非有限值（NaN/inf）一律显示「—」：曾经会把 "nan" 直接画到界面上。"""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(v):
        return "—"
    return "关闭" if v <= -39.5 else "%+.1f dB" % v


def _latency_ms(block_ms):
    """端到端延迟估算，与引擎口径一致：

    采集/队列 2 块 + 设备缓冲（两块+6ms，下限 24）+ 限幅器前瞻 2ms。
    """
    block_ms = float(block_ms)
    return block_ms * 2 + max(24.0, block_ms * 2 + 6) + 2.0


def _fmt_lufs(v):
    """响度显示。NaN / ±inf / 非数字都不能漏到界面上（只显示「—」）。"""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(v):
        return "—"
    return "静音" if v < -60 else "%.1f" % v


class _WinBtn:
    """自绘标题栏按钮的悬停态：只切一张底图的显隐 + 描边色，不重绘整页。"""

    def __init__(self, cv, bg, glyphs, kind, pal):
        self.cv, self.bg, self.glyphs = cv, bg, list(glyphs)
        self.kind, self.pal = kind, pal

    def hover(self, on):
        try:
            self.cv.itemconfigure(self.bg, state="normal" if on else "hidden")
        except Exception:
            return
        if self.kind == "close":
            fill = "#ffffff" if on else self.pal["sub"]
            for g in self.glyphs:
                try:
                    self.cv.itemconfigure(g, fill=fill)
                except Exception:
                    pass


class AppWindow:
    def __init__(self, root, config, engine, muter, cmd_queue, guard=None,
                 start_hidden=False):
        self.root = root
        self.config = config
        self.engine = engine
        self.muter = muter
        self.cmds = cmd_queue
        self.guard = guard

        self.dark = self._resolve_dark()
        self.pal = theme.palette(self.dark)
        self.page = "loudness"
        self._hits = []
        self._side_hits = []
        self._active = None
        self._hover = None
        self._cursor = None
        self._painter = None
        self._last_change = 0.0
        self._resize_job = None
        self._last_size = (0, 0)
        self._btn_save = None
        self._tip_text = None      # 当前悬停的说明文字
        self._tip_ids = []         # 气泡的 canvas item（重建页面时清掉）
        self._foot_hold = None     # 状态栏临时提示 (文字, 颜色, 截止时间)
        self._live = {}            # 实时数值的「上次显示值」，没变就不重绘
        self._devices_dirty = False  # 设备列表变了但正在拖控件，松手后再整页重画
        self._refresh_pending = False  # 外部改了配置但正在拖控件，松手后补一次重画
        self.meter = None
        self.m_band = None
        self.m_preset_seg = None   # 预设分段控件（改数值时要即时把高亮挪到「自定义」）
        self.m_preset_desc = None
        self.m_lat = None          # 设备页「当前端到端延迟」
        self.m_lufs = self.m_gain = self.m_mode = self.m_mark = None
        self._glass_raw = None
        self._img_body = None
        self._img_side = None
        self._bg_id = None
        # 毛玻璃底：记「上次抓屏时窗口在哪」，移动/缩放停下来之后重新抓一次。
        # 不重抓的话，拖到别的窗口上面时背景还是原位的那张图（一块无关内容的残影）。
        self._glass_pos = None
        self._glass_job = None
        self._glass_busy = False
        # 用户在下拉框里选好、还没成功写盘的值：不能让 220ms 的配置轮询改回去
        self._cfg_out_seen = config.get("output_device", "") or ""
        self._cfg_in_seen = config.get("input_device", "") or ""
        self._poll_err_at = 0.0
        # 频率均衡页的控件引用（切页后旧对象作废，render 里会重置）
        self.eq_seg = None
        self.eq_toggle = None
        self.eq_sliders = []
        self.eq_val_labels = []
        self.eq_desc = None
        # 侧栏导航：命中区与悬停底（render 时重建）
        self._nav_boxes = []
        self._nav_hover = None

        root.title(APP_TITLE)
        # 自绘标题栏的按钮矩形（chrome.install 依赖它做命中排除，见下面 _install_chrome）
        self._winbtn_rects = []
        self._frame_custom = False
        # window_size 是纯文本配置，被改坏时（"abc" / "940" / ""）直接交给 Tk
        # 会抛 TclError，界面根本起不来。校验不过就用默认尺寸。
        geom = config.get("window_size", "940x790")
        if not window_size_ok(geom):
            geom = "940x790"
        root.geometry(geom)
        # 记下想要的客户区尺寸：自绘标题栏装好后要重设一次（见 _install_chrome）
        self._want_size = tuple(int(v) for v in geom.lower().split("x"))
        root.minsize(900, 760)
        root.configure(bg=self.pal["bg"])
        theme.apply_acrylic(root, self.dark, alpha=1.0)
        self._style_ttk()

        # 先藏起来：亚克力底要抓「窗口背后的桌面」，窗口自己在屏幕上就抓到自己了
        root.withdraw()
        self.side = tk.Canvas(root, bg=self.pal["sidebar"], bd=0,
                              highlightthickness=0, width=SIDE_W)
        self.side.pack(side="left", fill="y")
        self.body = tk.Canvas(root, bg=self.pal["bg"], bd=0, highlightthickness=0)
        self.body.pack(side="left", fill="both", expand=True)

        self.var_input = tk.StringVar(value=config.get("input_device", "") or "")
        self.var_output = tk.StringVar(value=config.get("output_device", "") or "")
        self.var_newgame = tk.StringVar()
        self._inputs, self._outputs = [], []
        self._rescan(silent=True)

        self._bind()
        root.protocol("WM_DELETE_WINDOW", self.hide)
        self.root.after(50, self.render)
        self._poll()
        self.root.update_idletasks()
        self._install_chrome()
        self._capture_glass()
        if not start_hidden:
            root.deiconify()
        # 标题栏深浅色必须在窗口真正映射之后设，否则 DwmSetWindowAttribute 无效
        self.root.after(80, self._apply_frame)
        # 尺寸校正必须在窗口真正映射之后（deiconify 是异步的，映射时 Tk 会把缓存的
        # geometry 再套一遍，早于它做校正等于白做）——绑 <Map> 最稳。
        self.root.bind("<Map>", lambda _e: self.root.after_idle(self._measure_delta),
                       add="+")

    def _install_chrome(self):
        """装上自绘标题栏（去掉系统标题栏，保留系统的拖动/吸附/缩放）。

        chrome.install 内部会先 update_idletasks 把 toplevel 建出来；拿不到父
        窗口就返回 False，这里保持 _frame_custom=False，程序退回系统标题栏 ——
        宁可不好看，也不能让窗口不能拖。
        """
        if str(self.config.get("ui_frame", "custom") or "custom") == "native":
            return
        res = chrome.install(
            self.root, title_h=56, border=6,
            exclude=lambda: list(getattr(self, "_winbtn_rects", [])))
        if not res:
            return
        self._frame_custom = True
        self._frame_delta = res
        # 尺寸补偿：抹掉标题栏后 Tk 仍会按它以为的边框再加一圈，客户区比请求值大。
        # 这里不去跟 Tk 的账本较劲 —— 记下「实际客户区 - 请求值」的差，
        # 存盘时把它减掉，于是「启动 → 保存」始终稳定在同一个视觉尺寸。
        self._size_delta = (0, 0)
        dx, dy = res
        try:
            self.root.minsize(max(1, 900 - dx), max(1, 760 - dy))
        except Exception:
            pass

    # ---------------------------------------------------------------- 外观
    def _style_ttk(self):
        pal = self.pal
        st = ttk.Style()
        try:
            st.theme_use("clam")
        except tk.TclError:
            pass
        st.configure("Acrylic.TCombobox", fieldbackground=pal["card2"],
                     background=pal["card2"], foreground=pal["text"],
                     arrowcolor=pal["sub"], bordercolor=pal["line"],
                     lightcolor=pal["card2"], darkcolor=pal["card2"],
                     selectbackground=pal["card2"], selectforeground=pal["text"],
                     padding=6, relief="flat")
        st.map("Acrylic.TCombobox",
               fieldbackground=[("readonly", pal["card2"])],
               foreground=[("readonly", pal["text"])],
               bordercolor=[("focus", pal["accent"]), ("!focus", pal["line"])])
        self.root.option_add("*TCombobox*Listbox.background", pal["card2"])
        self.root.option_add("*TCombobox*Listbox.foreground", pal["text"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", pal["accent"])
        self.root.option_add("*TCombobox*Listbox.selectForeground", pal["on_accent"])
        self.root.option_add("*TCombobox*Listbox.font", (FONT, 10))

    def _apply_frame(self):
        try:
            theme.apply_acrylic(self.root, self.dark, alpha=1.0)
        except Exception:
            pass
        self._measure_delta()

    def _save_size(self):
        """要写进配置的尺寸：客户区减去自绘标题栏带来的固定偏差。

        不这么减的话，每次「关窗存尺寸 → 下次启动」窗口都会大一圈
        （实测每轮 +18/+47），几次之后就会超出屏幕。
        """
        try:
            cw, ch = chrome.client_size(self.root) if self._frame_custom else (
                self.root.winfo_width(), self.root.winfo_height())
            dx, dy = getattr(self, "_size_delta", (0, 0))
            if not cw or not ch:
                return 0, 0
            return cw - dx, ch - dy
        except Exception:
            return 0, 0

    def _measure_delta(self):
        """量一次「实际客户区 - 请求值」的差（只量，不改尺寸）。

        自绘标题栏之后 Tk 的边框账本是错的：`wm geometry(940x790)` 实际得到
        958x837。差值是常量，存盘时减掉它、"启动时再原样加回来"，视觉尺寸就
        稳定了 —— 不用和 Tk 的几何算法较劲（试过 SetWindowPos 直接定死，
        映射时会被 Tk 用缓存的 geometry 覆盖回去）。
        """
        if not getattr(self, "_frame_custom", False):
            return
        try:
            w, h = getattr(self, "_want_size", (940, 790))
            cw, ch = chrome.client_size(self.root)
            if cw and ch:
                self._size_delta = (cw - w, ch - h)
        except Exception:
            pass

    def _resolve_dark(self):
        """当前该用深色还是浅色：手动指定优先，否则跟随系统。

        「支持暗色模式」不能只跟系统走：很多人系统是浅色、但这个常驻小工具
        想让它一直深色（或反过来）。ui_theme = auto / light / dark。
        """
        try:
            mode = str(self.config.get("ui_theme", "auto") or "auto").lower()
        except Exception:
            mode = "auto"
        if mode == "dark":
            return True
        if mode == "light":
            return False
        return theme.system_dark()

    def apply_theme(self):
        """外观变了（系统开关 / 手动选择）：换调色板 + 重建整页。"""
        self.dark = self._resolve_dark()
        self.pal = theme.palette(self.dark)
        self.root.configure(bg=self.pal["bg"])
        self.side.configure(bg=self.pal["sidebar"])
        self.body.configure(bg=self.pal["bg"])
        self._style_ttk()
        self._apply_frame()
        # 不重抓背景：抓到的桌面没变，变的只是着色层（render 里按调色板重铺）；
        # 此时窗口是可见的，硬抓只会抓到自己的画布。
        self.render()

    def _on_ui_theme(self, i):
        mode = ("auto", "light", "dark")[max(0, min(2, int(i or 0)))]
        self.config.set("ui_theme", mode)
        self._mark_change()
        if self._resolve_dark() != self.dark:
            self.apply_theme()
        else:
            self.render()

    # ---------------------------------------------------------------- 事件
    def _bind(self):
        c = self.body
        c.bind("<Button-1>", self._press)
        c.bind("<B1-Motion>", self._drag)
        c.bind("<ButtonRelease-1>", self._release)
        c.bind("<Motion>", self._motion)
        c.bind("<Leave>", lambda e: self._hide_tip())
        c.bind("<Configure>", self._on_resize)
        s = self.side
        s.bind("<Button-1>", self._side_press)
        s.bind("<Motion>", self._side_motion)
        s.bind("<Leave>", lambda e: self._set_nav_hover(None))
        # 顶层窗口自己的位置/尺寸变化：用来重抓毛玻璃底（绑定加在最后，别覆盖别家）
        self.root.bind("<Configure>", self._on_root_configure, add="+")
        # 窗口失焦（Alt-Tab / 拖到别的窗口上松手）：丢掉"正在拖"的状态。
        # 否则 Windows 下那次 ButtonRelease 可能根本没送到画布，_active 一直留着，
        # 回到窗口后鼠标一动就继续改值（不用按键）—— 十根推子并排时特别容易误碰。
        self.root.bind("<FocusOut>", lambda e: self._drop_drag(), add="+")

    def _drop_drag(self):
        self._active = None

    @staticmethod
    def _hit_at(hits, x, y):
        for h in reversed(hits):
            x1, y1, x2, y2 = h["box"]
            if x1 <= x <= x2 and y1 <= y <= y2:
                return h
        return None

    def _press(self, ev):
        hit = self._hit_at(self._hits, ev.x, ev.y)
        self._active = hit
        if hit and hit.get("press"):
            hit["press"](ev.x, ev.y)

    def _drag(self, ev):
        hit = self._active
        if hit and hit.get("drag"):
            hit["drag"](ev.x, ev.y)

    def _release(self, ev):
        hit = self._active
        self._active = None
        # 松手时再落盘一次：拖动期间 0.4 秒才合并写一次，核心要等 mtime 才读到，
        # 直接 save_now() 能把「松手到听见效果」的延迟从 ~0.7s 压到 ~0.3s。
        if hit and hit.get("release"):
            try:
                hit["release"]()
            except Exception:
                pass

    def _motion(self, ev):
        hit = self._hit_at(self._hits, ev.x, ev.y)
        widget = hit.get("widget") if hit else None
        if widget is not self._hover:
            if self._hover is not None and hasattr(self._hover, "hover"):
                self._hover.hover(False)
            self._hover = widget
            if widget is not None and hasattr(widget, "hover"):
                widget.hover(True)
        cur = (hit or {}).get("cursor") or ""
        if cur != self._cursor:
            self._cursor = cur
            try:
                self.body.configure(cursor=cur)
            except Exception:
                pass
        tip = (hit or {}).get("tip")
        if tip != self._tip_text:
            if tip:
                self._show_tip(tip, hit.get("box"))
            else:
                self._hide_tip()

    # ---------------------------------------------------------------- 说明气泡
    def _show_tip(self, text, box=None):
        """在图标下方画说明气泡（纯 canvas 图元，画在最上层，不参与点击）。"""
        self._hide_tip()
        cv = self.body
        # 先用一条屏外文本量出自动换行后的真实尺寸
        tmp = cv.create_text(-4000, -4000, text=text, font=(FONT, 9),
                             width=250, anchor="nw", fill=self.pal["text"])
        bb = cv.bbox(tmp)
        cv.delete(tmp)
        if not bb:
            return
        tw, th = max(60, bb[2] - bb[0]), max(16, bb[3] - bb[1])
        bw, bh = tw + 24, th + 14
        W = max(cv.winfo_width(), 640)
        H = max(cv.winfo_height(), 520)
        if box:
            ax = (box[0] + box[2]) / 2.0 - bw / 2.0
            ay = box[3] + 9
        else:
            ax, ay = 40.0, 40.0
        ax = min(max(8.0, ax), W - bw - 8.0)
        if ay + bh > H - 10:                    # 下面放不下就翻到图标上方
            ay = (box[1] - bh - 9) if box else max(8.0, ay - bh - 20)
        ay = max(8.0, ay)
        bg = ui_kit.shape(cv, ax, ay, bw, bh, 8,
                          fill=self.pal["card2"], outline=self.pal["line"])
        tx = cv.create_text(ax + 12, ay + 7, text=text, font=(FONT, 9),
                            width=250, anchor="nw", fill=self.pal["text"])
        self._tip_ids = [i for i in (bg, tx) if i is not None]
        self._tip_text = text

    def _hide_tip(self):
        for i in self._tip_ids:
            try:
                self.body.delete(i)
            except Exception:
                pass
        self._tip_ids = []
        self._tip_text = None

    def _side_press(self, ev):
        hit = self._hit_at(self._side_hits, ev.x, ev.y)
        if hit and hit.get("press"):
            hit["press"](ev.x, ev.y)

    def _side_motion(self, ev):
        hit = self._hit_at(self._side_hits, ev.x, ev.y)
        try:
            self.side.configure(cursor="hand2" if hit else "")
        except Exception:
            pass
        # 悬停高亮只对导航项生效：底部状态 / 主题按钮不铺底色
        target = None
        if 14 <= ev.x <= SIDE_W - 14:
            for key, top in getattr(self, "_nav_boxes", []):
                if top <= ev.y < top + 42 and key != self.page:
                    target = top
                    break
        self._set_nav_hover(target)

    def _on_resize(self, ev):
        size = (ev.width, ev.height)
        if size == self._last_size:
            return
        self._last_size = size
        if self._resize_job:
            try:
                self.root.after_cancel(self._resize_job)
            except Exception:
                pass
        self._resize_job = self.root.after(90, self._do_resize)

    def _do_resize(self):
        self._resize_job = None
        self.render()

    # ---------------------------------------------------------------- 保存状态
    def _mark_change(self):
        self._last_change = time.time()
        self._refresh_save()

    def _refresh_save(self):
        btn = self._btn_save
        if btn is None:
            return
        if self.config.save_error:
            btn.set_kind("primary")
            btn.set_text("保存失败", self.pal["err"])
        elif self.config.is_dirty() or (time.time() - self._last_change) < (self.config.save_delay + 0.25):
            btn.set_kind("primary")
            btn.set_text("保存中…", self.pal["on_accent"])
        else:
            btn.set_kind("ghost")
            btn.set_text("已保存", self.pal["sub"])

    def _save_now(self):
        self.config.save_now()
        self._last_change = 0.0
        self._refresh_save()

    # ---------------------------------------------------------------- 亚克力底
    def _capture_glass(self):
        """抓窗口背后的桌面，缩到 1/12 做高斯模糊 —— 这就是"毛玻璃"的来源。

        Tk 的窗口拿不到 DWM 的背景模糊（实测条纹背景一条不糊），所以只能用
        抓屏 + 模糊 + 加色调，再把结果铺成窗口底色；好处是文字仍然 100% 不透明，
        不会像直接调 -alpha 那样整屏发灰。

        all_screens=True 是必须的：Pillow 默认只抓主屏，窗口在副屏（或横跨两屏、
        坐标为负）时会抓到黑块，毛玻璃就变成一块纯色。
        """
        try:
            self.root.update_idletasks()
            w, h = self.root.winfo_width(), self.root.winfo_height()
            if w < 100 or h < 100:
                return
            x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
            img = ImageGrab.grab(bbox=(x, y, x + w, y + h),
                                 all_screens=True).convert("RGB")
            self._glass_pos = (x, y, w, h)
            small = img.resize((max(1, w // 12), max(1, h // 12)), Image.BILINEAR)
            # 降一点饱和度：既更像系统亚克力的磨砂质感，也顺带淡化「背景里
            # 其实是另一个窗口的界面」这件事（抓屏必然会把别人糊进来）。
            small = ImageEnhance.Color(small).enhance(0.75)
            self._glass_raw = small.filter(ImageFilter.GaussianBlur(2.4))
        except Exception:
            self._glass_raw = None

    def _on_root_configure(self, ev):
        """窗口被移动/缩放：停手 380ms 后重抓一次背景（拖动时不要抓）。"""
        if ev.widget is not self.root:
            return                      # 子控件的 Configure 也会冒泡到这里
        try:
            pos = (self.root.winfo_rootx(), self.root.winfo_rooty(),
                   self.root.winfo_width(), self.root.winfo_height())
        except Exception:
            return
        if self._glass_pos is not None and pos == self._glass_pos:
            return                      # 尺寸/位置都没变（只是重绘）
        if self._glass_job:
            try:
                self.root.after_cancel(self._glass_job)
            except Exception:
                pass
        self._glass_job = self.root.after(380, self._refresh_glass)

    def _refresh_glass(self):
        """把窗口临时变透明再抓屏 —— 否则抓到的全是自己那层不透明的画布。"""
        self._glass_job = None
        if self._glass_busy:
            return
        try:
            if not self.root.winfo_viewable() or self.root.state() != "normal":
                return
        except Exception:
            return
        self._glass_busy = True
        try:
            # 0.01 而不是 0：个别驱动在 alpha=0 时会丢窗口状态（任务栏闪一下）
            self.root.attributes("-alpha", 0.01)
            self.root.update_idletasks()
            self._capture_glass()
        except Exception:
            pass
        finally:
            try:
                self.root.attributes("-alpha", 1.0)
            except Exception:
                pass
            self._glass_busy = False
        # 只换背景那一层，不重建页面：重建会把用户正在拖的滑块/打开的下拉拆掉
        try:
            W = max(self.body.winfo_width(), 640)
            H = max(self.body.winfo_height(), 520)
            self._draw_glass(W, H)
            self._render_sidebar(H)
        except Exception:
            self.render()

    def _glass_full(self, W, H):
        if self._glass_raw is None:
            return None
        try:
            total = SIDE_W + W
            full = self._glass_raw.resize((total, H), Image.BICUBIC)
            tint = (16, 18, 23, 156) if self.dark else (246, 248, 252, 186)
            ov = Image.new("RGBA", full.size, tint)
            return Image.alpha_composite(full.convert("RGBA"), ov).convert("RGB")
        except Exception:
            return None

    def _draw_glass(self, W, H):
        full = self._glass_full(W, H)
        if full is None:
            self._img_body = self._img_side = None
            return
        self._img_body = ImageTk.PhotoImage(full.crop((SIDE_W, 0, SIDE_W + W, H)))
        self._img_side = ImageTk.PhotoImage(full.crop((0, 0, SIDE_W, H)))
        # 复用同一个背景图元：移动窗口后只需换图，不再往画布上叠一张新图
        # （新图在最上层，会把整页内容盖住）
        if getattr(self, "_bg_id", None) is None:
            self._bg_id = self.body.create_image(0, 0, image=self._img_body,
                                                 anchor="nw")
        else:
            try:
                self.body.itemconfigure(self._bg_id, image=self._img_body)
                self.body.tag_lower(self._bg_id)
            except Exception:
                self._bg_id = self.body.create_image(0, 0, image=self._img_body,
                                                     anchor="nw")

    # ---------------------------------------------------------------- 渲染
    def render(self):
        pal = self.pal
        # 先销毁上一轮的内嵌控件（下拉框 / 输入框 / 列表框）：
        # canvas.delete("all") 只清画布图元，这些 Tk 控件会一直挂在 canvas 上
        for w in list(getattr(self.body, "_embedded", []) or []):
            try:
                w.destroy()
            except Exception:
                pass
        try:
            self.body._embedded = []
        except Exception:
            pass
        self.body.delete("all")
        self._bg_id = None          # 上面的 delete("all") 已经把背景图元删掉了
        ui_kit.reset_cache()
        self._hits = []
        self._hover = None
        self._active = None
        self._btn_save = None
        self._tip_ids = []          # delete("all") 已经连带删掉气泡
        self._tip_text = None
        # 页面级动态文本的 item id：画布已经清空，旧 id 必须作废，
        # 否则切页后会把文字写到一个不相干的图元上
        self.m_default = None
        self.m_actual = None
        self.m_lat = None
        self.eq_seg = None
        self.eq_toggle = None
        self.eq_sliders = []
        self.eq_val_labels = []
        self.eq_desc = None
        self._live = {}             # 画布重建了，缓存的「上次显示值」全部作废

        W = max(self.body.winfo_width(), 640)
        H = max(self.body.winfo_height(), 520)
        pad = 26
        x, w = pad, W - pad * 2

        self._draw_glass(W, H)
        self._render_sidebar(H)

        p = ui_kit.Painter(self.body, pal)
        self._painter = p
        self._render_footer(p, x, w, H)
        getattr(self, "_page_" + self.page)(p, x, 24, w, H - 56)
        self._render_window_buttons(p, W)

        self._hits = p.hits
        self._update_live()

    def _render_sidebar(self, H):
        cv = self.side
        cv.delete("all")
        self._side_hits = []
        self._nav_boxes = []
        self._nav_hover = None
        pal = self.pal
        if self._img_side is not None:
            cv.create_image(0, 0, image=self._img_side, anchor="nw")
        else:
            cv.configure(bg=pal["sidebar"])

        # 品牌区：与 icon.ico 同款（蓝色圆角方 + 三根白柱，比例照搬，保证
        # 标题栏 / 侧栏 / 任务栏三处图标一致）
        # 没有系统标题栏了，品牌块整体上移，落在「标题区」里（这块区域系统按
        # HTCAPTION 处理，按住就能拖窗口，和更新器一致）
        ui_kit.shape(cv, 22, 14, 36, 36, 10, fill=pal["accent"])
        for bx, top, bot in ((29, 32, 44), (36, 24, 44), (43, 28, 44)):
            ui_kit.shape(cv, bx, top, 5, bot - top, 2, fill=pal["on_accent"])
        cv.create_text(70, 25, text=APP_TITLE, font=(FONT, 12, "bold"),
                       fill=pal["text"], anchor="w")
        cv.create_text(70, 44, text="v" + VERSION, font=(FONT, 9),
                       fill=pal["dim"], anchor="w")
        cv.create_line(22, 64, SIDE_W - 22, 64, fill=pal["line"])

        # 悬停底：一条隐藏的圆角图，_side_motion 时挪到鼠标所在项
        self._nav_hover = ui_kit.shape(cv, 14, 0, SIDE_W - 28, 42, 11,
                                       fill=pal["nav_hover"])
        cv.itemconfigure(self._nav_hover, state="hidden")

        y = 78
        for key, label in NAV:
            active = (key == self.page)
            if active:
                ui_kit.shape(cv, 14, y, SIDE_W - 28, 42, 11, fill=pal["nav_active"])
                # 左侧短竖条：比整块底色更明确地指出「现在在这一页」
                ui_kit.shape(cv, 20, y + 13, 3, 16, 1.5, fill=pal["accent"])
            ui_kit.icon(cv, 34, y + 12, NAV_ICON.get(key, ""),
                        pal["accent"] if active else pal["sub"], 18, 1.6)
            cv.create_text(62, y + 21, text=label, anchor="w",
                           font=(FONT, 11, "bold" if active else "normal"),
                           fill=pal["text"] if active else pal["sub"])
            # 事件分发会传 (x, y)，回调必须能吞掉这两个参数
            self._side_hits.append({"box": (14, y, SIDE_W - 14, y + 42),
                                    "press": (lambda _x, _y, k=key: self._goto(k))})
            self._nav_boxes.append((key, y))
            y += 48

        # 底部：运行状态 + 主题切换（和更新器一样，主题快捷入口放侧栏底部）
        st = self.engine.status
        running = bool(st.get("running"))
        err = st.get("error")
        paused = st.get("paused")
        if err:
            color, label = pal["err"], "链路中断"
        elif paused == "rdp":
            color, label = pal["warn"], "远程桌面 · 已暂停"
        elif not running:
            color, label = pal["err"], "未运行"
        else:
            color, label = pal["ok"], "运行中"
        dy = H - 84
        ui_kit.shape(cv, 26, dy - 5, 9, 9, 4.5, fill=color)
        cv.create_text(44, dy, text=label,
                       anchor="w", font=(FONT, 10), fill=pal["sub"])

        mode = str(self.config.get("ui_theme", "auto") or "auto")
        theme_txt = {"auto": "跟随系统", "light": "浅色", "dark": "深色"}.get(mode, "跟随系统")
        ty = H - 58
        ui_kit.shape(cv, 14, ty, SIDE_W - 28, 32, 10,
                     fill=pal["card2"], outline=pal["line"])
        ui_kit.icon(cv, 26, ty + 8, "theme", pal["sub"], 16, 1.5)
        cv.create_text(50, ty + 16, text="主题：" + theme_txt, anchor="w",
                       font=(FONT, 9), fill=pal["sub"])
        self._side_hits.append({"box": (14, ty, SIDE_W - 14, ty + 32),
                                "press": lambda _x, _y: self._cycle_theme()})

    def _set_nav_hover(self, top):
        """悬停高亮：只挪一张隐藏的图，不重画整栏（重画会打断正在拖的东西）。

        这张图是**先于**导航项创建的，天然压在它们下面；千万不要 tag_raise ——
        一 raise 就盖住图标和文字，鼠标移上去整行字就"消失"了。
        """
        item = getattr(self, "_nav_hover", None)
        if item is None:
            return
        try:
            if top is None:
                self.side.itemconfigure(item, state="hidden")
            else:
                self.side.coords(item, 14, top)
                self.side.itemconfigure(item, state="normal")
        except Exception:
            pass

    def _cycle_theme(self):
        """侧栏底部的主题按钮：跟随系统 → 浅色 → 深色 → 跟随系统。"""
        cur = str(self.config.get("ui_theme", "auto") or "auto")
        nxt = {"auto": "light", "light": "dark", "dark": "auto"}.get(cur, "auto")
        idx = ("auto", "light", "dark").index(nxt)
        self._on_ui_theme(idx)

    def _render_footer(self, p, x, w, H):
        pal = self.pal
        y = H - 54
        line = p.cv.create_line(x, y - 12, x + w, y - 12, fill=pal["line"])
        self._foot = p.cv.create_text(x, y + 13, text="", anchor="w",
                                      font=(FONT, 9), fill=pal["sub"], tags="foot")
        # 保存状态做成小胶囊：比整条大按钮轻，和卡片里的控件不抢注意力
        self._btn_save = p.button(x + w - 92, y, 92, 28, "已保存",
                                  self._save_now, kind="primary", size=9)
        # 分隔线和保存按钮打上 chrome 标记：内容区做越界检查时要排除它们
        try:
            p.cv.itemconfigure(line, tags="chrome")
            p.cv.itemconfigure(self._btn_save.img, tags="chrome")
            p.cv.itemconfigure(self._btn_save.label, tags="chrome")
        except Exception:
            pass
        self._refresh_save()

    # ---------------------------------------------------------------- 窗口按钮
    def _is_max(self):
        try:
            return self.root.state() == "zoomed"
        except Exception:
            return False

    def _win_click(self, kind):
        """自定义标题栏上的三个按钮。最小化交给系统（窗口本身不是 overrideredirect，
        iconify 正常）；关闭沿用「收进托盘」的老行为。"""
        try:
            if kind == "min":
                self.root.iconify()
            elif kind == "max":
                self.root.state("normal" if self._is_max() else "zoomed")
            else:
                self.hide()
        except Exception:
            pass

    def _render_window_buttons(self, p, W):
        """右上角的最小化 / 最大化 / 关闭。

        这三个矩形必须登记进 `_winbtn_rects`：chrome.py 的命中测试会把它们从
        「标题栏」里排除，否则点上去只会拖窗口、按不到按钮。
        """
        self._winbtn_rects = []
        if not getattr(self, "_frame_custom", False):
            return
        pal = self.pal
        bw, bh, top = 34, 26, 9
        x0 = W - 10 - bw * 3
        for i, kind in enumerate(("min", "max", "close")):
            bx = x0 + i * bw
            # 注意：按钮画在 body 画布上（坐标从侧栏右边算起），而 chrome 的命中
            # 测试用的是窗口客户区坐标 —— 登记时要把侧栏宽度加回来，否则会把
            # 内容区同一水平位置误判成按钮，那块地方就拖不动窗口了。
            rect = (bx, top, bx + bw, top + bh)
            self._winbtn_rects.append((bx + SIDE_W, top, bx + bw + SIDE_W, top + bh))
            bg_fill = "#e81123" if kind == "close" else pal["card2"]
            bg = ui_kit.shape(p.cv, bx, top, bw, bh, 8, fill=bg_fill)
            p.cv.itemconfigure(bg, state="hidden")
            cx, cy = bx + bw / 2.0, top + bh / 2.0
            glyphs = []
            if kind == "min":
                glyphs.append(p.cv.create_line(cx - 6, cy + 1, cx + 6, cy + 1,
                                               fill=pal["sub"], width=1.4,
                                               capstyle="round"))
            elif kind == "max":
                glyphs.append(p.cv.create_rectangle(
                    cx - 5.5, cy - 5.5, cx + 5.5, cy + 5.5,
                    outline=pal["sub"], width=1.4))
            else:
                glyphs.append(p.cv.create_line(cx - 5, cy - 5, cx + 5, cy + 5,
                                               fill=pal["sub"], width=1.4,
                                               capstyle="round"))
                glyphs.append(p.cv.create_line(cx + 5, cy - 5, cx - 5, cy + 5,
                                               fill=pal["sub"], width=1.4,
                                               capstyle="round"))
            p.hits.append({"box": rect, "cursor": "hand2",
                           "widget": _WinBtn(p.cv, bg, glyphs, kind, pal),
                           "press": (lambda _x, _y, k=kind: self._win_click(k))})

    def _goto(self, key):
        if key == self.page:
            return
        self.page = key
        self.render()

    # ---------------------------------------------------------------- 页面
    def _page_loudness(self, p, x, y, w, H):
        pal = self.pal
        cfg = self.config
        auto = str(cfg.get("level_mode", "auto")).lower() != "limit"

        p.text(x, y + 4, "响度均衡", 20, bold=True)
        p.text(x, y + 34, "把声音拉进目标范围：偏小的提上来，偏大的压下去", 10, pal["sub"])

        # --- 当前响度 ---
        cy = y + 58
        p.card(x, cy, w, 96)
        p.text(x + 22, cy + 20, "当前响度", 10, pal["sub"])
        self.m_lufs = p.text(x + 22, cy + 54, "—", 22, bold=True)
        p.text(x + 22 + 118, cy + 58, "LUFS", 9, pal["dim"])
        self.m_gain = p.text(x + w - 24, cy + 20, "增益 —", 10, pal["sub"], anchor="e")
        self.m_mode = p.text(x + w - 24, cy + 41, "—", 9, pal["dim"], anchor="e")

        mx0, mx1, my = x + 196, x + w - 24, cy + 54
        self.meter = (mx0, mx1, my)
        ui_kit.shape(p.cv, mx0, my - 3, mx1 - mx0, 6, 3, fill=pal["track"])
        self.m_band = None
        self.m_band_txt = p.text((mx0 + mx1) / 2, my + 22, "", 8, pal["sub"], anchor="center")
        self._draw_band()
        self.m_mark = ui_kit.shape(
            p.cv, self._mmap(_as_float(self.engine.status.get("lufs"), -70.0)) - 2,
            my - 10, 5, 20, 2.5, fill=pal["accent"])
        p.text(mx0, my + 22, "−45", 8, pal["dim"])
        p.text(mx1, my + 22, "−5", 8, pal["dim"], anchor="e")

        # --- 音量均衡预设 ---
        # 标题→分段→说明按「24 / +22 / +40」排，和下面几张卡一致；
        # 以前分段紧贴标题（只隔 12px），中文标题带「!」时看着像压在分段上。
        py = cy + 108
        p.card(x, py, w, 104)
        p.section(x + 22, py + 24, "音量均衡预设",
                  tip="一次设好目标响度、范围、上限和跟随快慢；"
                      "选好之后手动微调任何一项，会自动切到「自定义」。")
        idx = self._preset_index()
        self.m_preset_seg = p.segment(x + 22, py + 46, w - 44, 32,
                                      [n for n, _s, _d in LOUD_PRESETS], idx,
                                      self._on_preset)
        self.m_preset_desc = p.text(x + 22, py + 88, LOUD_PRESETS[idx][2], 9,
                                    pal["sub"], width=w - 44)

        # --- 处理方式 ---
        by = py + 114
        p.card(x, by, w, 200)
        p.section(x + 22, by + 24, "处理方式",
                  tip="自动电平：低于目标就提、高于目标就压，让声音一直待在目标附近；"
                      "仅限制：只压过响的部分，安静内容原样通过（不放大底噪）。")
        p.segment(x + 22, by + 46, 236, 34, ["仅限制", "自动电平"],
                  1 if auto else 0, self._on_mode)
        p.text(x + w - 96, by + 50, "启用均衡", 10, pal["sub"], anchor="e")
        p.help(x + w - 84, by + 50,
               "关掉后不做任何电平调整，只按音量/直通处理；自动静音不受影响。")
        p.toggle(x + w - 24 - 46, by + 46, lambda: bool(cfg.get("enabled", True)),
                 self._on_enabled)
        desc = ("自动电平：低于范围就提上来、高于范围就压下去，落在目标附近就不再调增益，"
                "让声音一直待在目标附近（最多提升 +%.0fdB）。"
                % float(cfg.get("max_boost_db", 12))
                if auto else
                "仅限制：只把超过目标的部分压下来，安静的内容原样通过（不会放大底噪）。")
        p.text(x + 22, by + 88, desc, 9, pal["sub"], width=w - 44, anchor="nw")

        col = (w - 44 - 26) / 2.0
        p.field(x + 22, by + 142, col, "目标响度", float(cfg.get("target_lufs", -18)),
                -30, -8, 0.5, self._on_target, fmt=lambda v: "%.1f LUFS" % v,
                tip="希望听到的平均响度。−18 LUFS ≈ 常见视频的正常音量；数字越小越响。")
        p.field(x + 22 + col + 26, by + 142, col, "目标范围 ±",
                float(cfg.get("target_range_db", 3)), 0, 8, 0.5, self._on_range,
                fmt=lambda v: "±%.1f dB" % v, disabled=not auto,
                note="" if auto else "仅自动电平",
                tip="允许的偏差带。落在目标附近这个范围内就不动手，避免一直微调导致的「呼吸感」。")

        # --- 限制与余量 ---
        ly = by + 208
        p.card(x, ly, w, 178)
        p.section(x + 22, ly + 24, "限制与余量",
                  tip="这几项是安全边界：决定最多能提升/衰减多少，以及输出峰值的天花板。")
        p.field(x + 22, ly + 46, col, "最大衰减",
                float(cfg.get("max_attenuation_db", 20)), 0, 36, 1,
                self._on_maxatt, fmt=lambda v: "−%.0f dB" % v,
                tip="最多把响的部分压下去多少 dB。小一点更保动态，大一点更平。")
        p.field(x + 22 + col + 26, ly + 46, col, "最大提升",
                float(cfg.get("max_boost_db", 12)), 0, 24, 1,
                self._on_maxboost, fmt=lambda v: "+%.0f dB" % v,
                disabled=not auto, note="" if auto else "仅自动电平",
                tip="最多把安静的部分提上来多少 dB。提得越多底噪也一起被放大；"
                    "比目标低 34 dB 以上的片段不会再提升（护底噪拐点）。")
        p.field(x + 22, ly + 98, col, "限幅上限",
                float(cfg.get("limiter_ceiling_db", -1)), -6, 0, 0.5,
                self._on_ceiling, fmt=lambda v: "%.1f dBTP" % v,
                tip="输出的绝对上限，按真峰值（dBTP）算：会检查采样点之间的峰值，"
                    "不是只看采样点。留 −1 dB 是给 AAC/MP3 重编码的余量。")
        p.field(x + 22 + col + 26, ly + 98, col, "处理前降低",
                float(cfg.get("pre_gain_db", 0)), -24, 0, 1,
                self._on_pre, fmt=lambda v: "%+.0f dB" % v,
                tip="整体先降这么多再处理：等于把音量基准放低，同时给限幅器留更多余量。")
        p.text(x + 22, ly + 150,
               "直通：跳过响度均衡、原样送出（处理前降低与系统音量仍生效）",
               9, pal["sub"])
        p.toggle(x + w - 24 - 46, ly + 142,
                 lambda: bool(cfg.get("passthrough", False)), self._on_passthrough)

    # ---------------------------------------------------------------- 频率均衡
    def _eq_gains(self):
        """配置里的十段增益，规整成长度固定、数值合法的一份拷贝。"""
        raw = self.config.get("eq_gains", None)
        out = [0.0] * 10
        if isinstance(raw, (list, tuple)):
            for i in range(min(10, len(raw))):
                v = _as_float(raw[i], 0.0)
                out[i] = max(-EQ_GAIN_LIMIT, min(EQ_GAIN_LIMIT, v))
        return out

    def _eq_matches(self, spec, gains):
        if spec is None:
            return False
        return all(abs(float(spec[i]) - float(gains[i])) < 0.05 for i in range(10))

    def _eq_preset_index(self):
        """当前该高亮哪一档：配置里的 eq_preset 说了算，缺省才按数值反推。"""
        sel = str(self.config.get("eq_preset", "") or "")
        gains = self._eq_gains()
        if sel == "custom":
            return 0
        for i, (name, spec, _desc) in enumerate(EQ_PRESETS):
            if name == sel:
                return i if self._eq_matches(spec, gains) else 0
        if sel:                       # 预设列表改过 / 名字不认识
            return 0
        for i, (_name, spec, _desc) in enumerate(EQ_PRESETS):
            if self._eq_matches(spec, gains):
                return i
        return 0

    def _page_eq(self, p, x, y, w, H):
        pal = self.pal
        cfg = self.config
        gains = self._eq_gains()
        self.eq_seg = None
        self.eq_toggle = None
        self.eq_sliders = []
        self.eq_val_labels = []
        self.eq_desc = None

        p.text(x, y + 4, "频率均衡", 20, bold=True)
        p.text(x, y + 34,
               "十段图形均衡（Hz）：只改音色，不改总音量；拖任意一段会自动启用",
               10, pal["sub"])

        # ---- 卡片一：十根推子 + 网格 ----
        cy = y + 58
        p.card(x, cy, w, 404)
        p.section(x + 22, cy + 22, "频率响应",
                  tip="每段覆盖约一个倍频程。改动有 80ms 平滑，拖动时不会爆音；"
                      "提升带来的峰值由后面的限幅器兜住。")
        p.text(x + w - 90, cy + 28, "启用频率均衡", 10, pal["sub"], anchor="e")
        self.eq_toggle = p.toggle(x + w - 24 - 46, cy + 24,
                                  lambda: bool(cfg.get("eq_enabled", False)),
                                  self._on_eq_enabled)

        top = cy + 76
        bh = 268
        sx0, sx1 = x + 80, x + w - 34
        step = (sx1 - sx0) / 10.0
        # 网格：±上限 / ±一半 / 0，0 dB 用深一点的线，方便一眼看出「平直」在哪
        for db in (EQ_GAIN_LIMIT, EQ_GAIN_LIMIT / 2.0, 0.0,
                   -EQ_GAIN_LIMIT / 2.0, -EQ_GAIN_LIMIT):
            gy = top + bh * (1.0 - (db + EQ_GAIN_LIMIT) / (2.0 * EQ_GAIN_LIMIT))
            p.cv.create_line(sx0 - 10, gy, sx1 + 10, gy,
                             fill=pal["dim"] if db == 0 else pal["line"])
            p.text(x + 26, gy, ("+%d" % db) if db > 0 else ("%d" % db),
                   8, pal["dim"], anchor="w")
        p.text(x + 26, top - 18, "dB", 8, pal["dim"], anchor="w")

        for i, hz in enumerate(EQ_BANDS):
            cx = sx0 + step * (i + 0.5)
            sl = p.vslider(cx, top, bh, -EQ_GAIN_LIMIT, EQ_GAIN_LIMIT, 1, gains[i],
                           (lambda v, idx=i: self._on_eq_gain(idx, v)),
                           on_release=self._flush_eq)
            self.eq_sliders.append(sl)
            p.text(cx, top + bh + 22, eq_band_label(hz), 8, pal["dim"], anchor="center")
            # 数值放最下面一行、只在与 0 不同时才显示：平直状态下一片干净
            self.eq_val_labels.append(
                p.text(cx, top + bh + 38, _eq_gain_text(gains[i]), 8,
                       pal["sub"], anchor="center"))

        # ---- 卡片二：预设 ----
        cy2 = cy + 420
        p.card(x, cy2, w, 132)
        p.section(x + 22, cy2 + 22, "预设",
                  tip="点一下整套套用；手动拖过任何一段就变成「自定义」。")
        idx = self._eq_preset_index()
        self.eq_seg = p.segment(x + 22, cy2 + 52, 440, 34,
                                [name for name, _s, _d in EQ_PRESETS],
                                idx, self._on_eq_preset)
        p.button(x + w - 24 - 104, cy2 + 52, 104, 34, "全部归零",
                 self._on_eq_flat, kind="ghost")
        self.eq_desc = p.text(x + 22, cy2 + 100, EQ_PRESETS[idx][2], 9, pal["dim"],
                              width=w - 48, anchor="nw")

    def _on_eq_enabled(self, v):
        self._set("eq_enabled", bool(v))

    def _on_eq_gain(self, i, v):
        """拖推子：写配置 + 自动启用 + 预设高亮跳到「自定义」。"""
        gains = self._eq_gains()
        try:
            gains[int(i)] = max(-EQ_GAIN_LIMIT, min(EQ_GAIN_LIMIT, float(v)))
        except (TypeError, ValueError, IndexError):
            return
        self.config.update({"eq_gains": gains})
        # 拖了就说明想听效果：开关顺手打开，否则"拖了半天没反应"
        if not bool(self.config.get("eq_enabled", False)):
            self.config.set("eq_enabled", True)
            if self.eq_toggle is not None:
                try:
                    self.eq_toggle.set_on(True)
                except Exception:
                    pass
        if str(self.config.get("eq_preset", "") or "") != "custom":
            self.config.set("eq_preset", "custom")
            if self.eq_seg is not None:
                try:
                    self.eq_seg.index = 0
                    self.eq_seg._place()
                except Exception:
                    pass
        # 只改这一根下面的数字，不整页重绘（重绘会把正在拖的控件拆掉）
        lab = self.eq_val_labels[i] if i < len(self.eq_val_labels) else None
        if lab is not None and self._painter is not None:
            try:
                self._painter.cv.itemconfigure(lab, text=_eq_gain_text(gains[i]))
            except Exception:
                pass
        self._mark_change()

    def _on_eq_preset(self, i):
        name, spec, _desc = EQ_PRESETS[i]
        if spec is None:
            self.config.set("eq_preset", "custom")
        else:
            self.config.update({"eq_gains": list(spec), "eq_preset": name,
                                "eq_enabled": True})
        self._mark_change()
        # 就地更新推子/高亮/说明，不整页重绘：整页重绘会销毁正在处理的 Segment，
        # 而且一旦用户在这几毫秒里切了页，延迟重绘会画到「新页面」上、把新页面的
        # 下拉框重置回配置里的旧值（这曾在设备页造成过偶发的「选了设备没生效」）。
        if self.page == "eq":
            self._sync_eq_widgets()
        else:
            self._after_render("eq")

    def _after_render(self, page, delay=10):
        """延后重绘：避开"在回调里销毁正在处理的控件"，且切页后不再重画别的页。"""
        self.root.after(int(delay), lambda: self._render_same_page(page))

    def _render_same_page(self, page):
        """延迟重绘只在「还停在同一页」时执行。

        预设回调里延迟 render 是为了不在回调中销毁正在处理的控件；但用户可能
        立刻切页，这时重绘的就是别的页面 —— 会把输入框/下拉框重置成配置值。
        """
        if self.page == page:
            self.render()

    def _sync_eq_widgets(self):
        """按配置刷新 EQ 页的推子位置、数值、预设高亮、开关和说明（不重绘）。"""
        if self._painter is None:
            return
        gains = self._eq_gains()
        cv = self._painter.cv
        for i, sl in enumerate(self.eq_sliders):
            try:
                sl.set_value(gains[i])
            except Exception:
                pass
            if i < len(self.eq_val_labels):
                try:
                    cv.itemconfigure(self.eq_val_labels[i],
                                     text=_eq_gain_text(gains[i]))
                except Exception:
                    pass
        idx = self._eq_preset_index()
        if self.eq_seg is not None:
            try:
                self.eq_seg.index = idx
                self.eq_seg._place()
            except Exception:
                pass
        if self.eq_toggle is not None and bool(self.config.get("eq_enabled", False)):
            try:
                self.eq_toggle.set_on(True)
            except Exception:
                pass
        if self.eq_desc is not None:
            try:
                cv.itemconfigure(self.eq_desc, text=EQ_PRESETS[idx][2])
            except Exception:
                pass

    def _on_eq_flat(self):
        self._on_eq_preset(1)

    def _flush_eq(self):
        """松开推子：立刻落盘，核心下一轮 mtime 检查（0.3s）就能读到。

        不重建链路（EQ 是热参数，重连会断一下声音），所以只 save_now。
        """
        try:
            self.config.save_now()
        except Exception:
            pass
        self._refresh_save()

    def _page_mute(self, p, x, y, w, H):
        pal = self.pal
        cfg = self.config
        p.text(x, y + 4, "自动静音", 20, bold=True)
        p.text(x, y + 34, "名单里的程序切到后台就静音，回到前台按设定音量恢复", 10, pal["sub"])

        cy = y + 64
        gap = 16
        cw = (w - gap) / 2.0
        # 三行开关 + 说明：125% DPI 下 10pt 标题的行高是 23px，原来 46px 的行距会让
        # 说明文字紧贴标题下沿。现在行距 50、说明下移 3px，卡片相应加高。
        ch = 196

        # ---- 左：规则（只有「后台静音」这一条，外加两个开关）----
        p.card(x, cy, cw, ch)
        p.section(x + 20, cy + 24, "规则", "只认名单里的程序", right=x + cw - 20)

        def row(ry, title, note, get, cb, tip):
            p.text(x + 20, ry, title, 10)
            p.help(x + 20 + ui_kit.text_width(title, 10) + 10, ry, tip)
            p.toggle(x + cw - 20 - 46, ry - 7, get, cb)
            p.text(x + 20, ry + 22, note, 9, pal["sub"])

        row(cy + 54, "启用自动静音", "关掉后立刻恢复所有程序的原音量",
            lambda: bool(cfg.get("mute_enabled", True)), self._on_mute, "总开关")
        row(cy + 104, "挂机静音", "名单程序在后台时只静音它自己",
            lambda: bool(cfg.get("mute_listed_in_background", True)),
            self._on_mute_bg, "唯一规则，不影响其它程序")
        row(cy + 154, "丢弃手动音量", "前台时强制用设定音量",
            lambda: bool(cfg.get("mute_force_fg", False)), self._on_force_fg,
            "忽略你在系统音量里手调的值，直接写成固定音量")

        # ---- 右：音量 ----
        bx = x + cw + gap
        p.card(bx, cy, cw, ch)
        p.section(bx + 20, cy + 24, "音量", "默认值 / 后台 / 过渡", right=bx + cw - 20)
        col = cw - 40
        p.field(bx + 20, cy + 48, col, "默认前台音量",
                float(cfg.get("mute_fg_volume", 1.0)), 0, 1, 0.05, self._on_fg,
                fmt=lambda v: "%.0f%%" % (v * 100),
                tip="没有单独设过的程序在前台时用这个音量，一般 100%。")
        p.field(bx + 20, cy + 98, col, "后台压到",
                float(cfg.get("mute_bg_volume", 0.0)), 0, 1, 0.05, self._on_bg,
                fmt=lambda v: "%.0f%%" % (v * 100),
                tip="名单程序在后台时压到多少音量。0% 完全静音。")
        p.field(bx + 20, cy + 148, col, "渐变时长",
                float(cfg.get("mute_easing_ms", 300)), 100, 2000, 50,
                self._on_easing, fmt=lambda v: "%.0f ms" % v,
                tip="音量变化的过渡时间，太短会「啪」一下。")

        # ---- 名单 ----
        gy = cy + ch + 12
        # foot 区要装下「备注行 + 添加/删除/恢复按钮」：8 + 94 + 32 = 134，
        # 取 136 留 2px 余量，否则按钮底边会压出卡片 2px（审计会抓到）
        head, foot_h = 52, 136
        row_px, base_px = self._list_metrics()
        avail = int(H - gy - 8 - head - foot_h)
        rows = max(3, (avail - base_px) // max(1, row_px))
        list_h = base_px + rows * row_px          # 正好整行，不留半行
        gh = head + list_h + foot_h
        p.card(x, gy, w, gh)
        p.section(x + 22, gy + 26, "名单", None,
                  tip="只认这里的程序（不区分大小写）。选中一行，下面能单独改它在前台时的音量，"
                      "也能写一句备注，方便记住这串进程名到底是谁。")
        self.m_sum = p.text(x + w - 22, gy + 26, "", 9, pal["dim"], anchor="e")
        # 右侧留 6px 给细滚动条：名单通常一屏放不下，没有指示条看不出还能往下翻
        self._list_width = w - 48 - 12
        lb = p.listbox(x + 24, gy + head, w - 60, list_h)
        lb.configure(activestyle="none", yscrollcommand=self._on_list_scroll)
        self._rail_geo = (x + w - 30, gy + head, list_h)
        self._rail_ids = None
        self._list_rail()
        self.m_list = lb
        lb.bind("<<ListboxSelect>>", lambda e: self._sync_pick())
        lb.bind("<Motion>", self._on_list_motion)
        lb.bind("<Leave>", lambda e: self._hover_row(-1))
        self.m_note_var = tk.StringVar(master=self.root, value="")
        # 编辑控件还没画出来：先清空引用，免得 _fill_list 摸到上一轮已删除的图元
        self.m_pick_lbl = None
        self.m_pick_fg = None
        self._hover_idx = None
        self._fill_list()

        # ---- 选中项的单独设置：整块淡色面板，和列表分开 ----
        ey = gy + head + list_h + 8
        ui_kit.shape(p.cv, x + 12, ey - 6, w - 24, 92, 14,
                     fill=theme.alpha_on(pal["accent"], pal["card2"], 0.07))
        self.m_pick_lbl = p.text(x + 30, ey + 10, "未选中", 10)
        p.button(x + w - 30 - 84, ey + 2, 84, 26, "用默认值",
                 self._reset_pick_fg, kind="ghost")
        self.m_pick_fg = p.field(x + 30, ey + 32, 206, "前台音量",
                                 self._fg_of(self._pick_game()), 0, 1, 0.05,
                                 self._on_pick_fg,
                                 fmt=lambda v: "%.0f%%" % (v * 100),
                                 tip="只对这个程序生效，默认跟随上面的「默认前台音量」")
        p.text(x + 258, ey + 54, "备注", 10, pal["sub"])
        p.entry(x + 294, ey + 42, 250, 30, self.m_note_var, self._save_note,
                placeholder="备注（可选）")
        p.button(x + 552, ey + 42, 78, 30, "保存备注", self._save_note,
                 kind="soft")

        ry = ey + 94
        p.entry(x + 22, ry, 300, 32, self.var_newgame, self._add_game,
                placeholder="进程名，或粘贴 exe 路径")
        p.button(x + 332, ry, 62, 32, "添加", self._add_game)
        p.button(x + 404, ry, 88, 32, "删除选中", self._del_game, kind="ghost")
        # 「恢复默认名单」放到行尾：和添加/删除这类常用操作分开，减少误点
        p.button(x + w - 140, ry, 118, 32, "恢复默认名单", self._reset_games,
                 kind="ghost")
        self._sync_pick()

    def _list_metrics(self):
        """Listbox 每一行的实际像素高度，以及固定的边框补偿。

        Tk 的 Listbox 只保证「整数行」，不会自己避开半行；直接按剩余空间
        给像素高度，最后一行会被切掉一半。这里先探一次真实行高，
        再按整行数算高度。
        """
        try:
            scaling = float(self.root.tk.call("tk", "scaling"))
        except Exception:
            scaling = 1.0
        try:
            # 运行中改系统缩放 / 换显示器时 tk scaling 未必变（它只在启动时定），
            # 但实际每英寸像素数变了 —— 只按 scaling 缓存会让名单最后一行半行截断
            dpi = round(float(self.root.winfo_fpixels("1i")), 1)
        except Exception:
            dpi = 0.0
        cache_key = (scaling, dpi)
        cached = getattr(AppWindow, "_row_metrics", None)
        if cached and cached[0] == cache_key:
            return cached[1], cached[2]
        try:
            one = tk.Listbox(self.root, font=(FONT, 10), height=1)
            h1 = one.winfo_reqheight()
            one.destroy()
            two = tk.Listbox(self.root, font=(FONT, 10), height=2)
            h2 = two.winfo_reqheight()
            two.destroy()
            row = max(10, h2 - h1)
            AppWindow._row_metrics = (cache_key, row, max(0, h1 - row))
            return row, max(0, h1 - row)
        except Exception:
            return 24, 4

    def _list_rail(self):
        """名单右侧的细滚动条（内容一屏放得下时自动隐藏）。

        Tk 的 Listbox 没有滚动条就完全看不出「下面还有」；装一条 4px 的
        指示条比塞一个原生滚动条干净，也不会破坏卡片圆角。
        """
        cv = self._painter.cv
        x, y, h = self._rail_geo
        base = self.pal["card2"]
        track = cv.create_rectangle(
            x, y, x + 4, y + h, outline="",
            fill=theme.alpha_on(self.pal["text"], base, 0.05), state="hidden")
        thumb = cv.create_rectangle(
            x, y, x + 4, y + h, outline="",
            fill=theme.alpha_on(self.pal["text"], base, 0.26), state="hidden")
        self._rail_ids = (track, thumb)

    def _on_list_scroll(self, first, last):
        """Listbox 的 yscrollcommand：把可见区间画成滚动条滑块。"""
        ids = getattr(self, "_rail_ids", None)
        if not ids:
            return
        try:
            first, last = float(first), float(last)
            track, thumb = ids
            x, y, h = self._rail_geo
            cv = self._painter.cv
            span = max(0.0, min(1.0, last - first))
            if span >= 0.999:
                cv.itemconfigure(track, state="hidden")
                cv.itemconfigure(thumb, state="hidden")
                return
            th = max(22.0, h * span)
            ty = y + (h - th) * (first / max(1e-6, 1.0 - span))
            cv.itemconfigure(track, state="normal")
            cv.itemconfigure(thumb, state="normal")
            cv.coords(thumb, x, ty, x + 4, ty + th)
        except Exception:
            pass

    def _page_device(self, p, x, y, w, H):
        pal = self.pal
        cfg = self.config
        p.text(x, y + 4, "音频设备", 20, bold=True)
        p.text(x, y + 34, "声音从 CABLE 虚拟声卡进来，处理后送到耳机", 10, pal["sub"])

        cy = y + 58
        p.card(x, cy, w, 212)
        p.section(x + 22, cy + 22, "设备", "改完立即重连（约 0.2 秒静音）", right=x + w - 22)

        p.text(x + 22, cy + 62, "监听输入", 10, pal["sub"])
        p.help(x + 22 + ui_kit.text_width("监听输入", 10) + 12, cy + 62,
               "从哪里采集声音。一般是 CABLE：系统默认输出指向它，所有程序的声音都会经过它。")
        cb1 = ttk.Combobox(p.cv, textvariable=self.var_input,
                           values=[""] + self._inputs, state="readonly",
                           style="Acrylic.TCombobox", font=(FONT, 10))
        cb1.bind("<<ComboboxSelected>>", lambda e: self._apply_device())
        p.cv.create_window(x + 132, cy + 56, window=cb1, anchor="nw",
                           width=w - 176, height=30)
        p._track(cb1)

        p.text(x + 22, cy + 106, "输出设备", 10, pal["sub"])
        p.help(x + 22 + ui_kit.text_width("输出设备", 10) + 12, cy + 106,
               "处理完送到哪个设备，通常是你的耳机/音箱。")
        cb2 = ttk.Combobox(p.cv, textvariable=self.var_output,
                           values=[""] + self._outputs, state="readonly",
                           style="Acrylic.TCombobox", font=(FONT, 10))
        cb2.bind("<<ComboboxSelected>>", lambda e: self._apply_device())
        p.cv.create_window(x + 132, cy + 100, window=cb2, anchor="nw",
                           width=w - 176, height=30)
        p._track(cb2)

        blk = float(cfg.get("block_ms", 15))
        p.field(x + 22, cy + 142, w - 44, "缓冲（越小延迟越低；10ms 已很稳）",
                blk, 10, 100, 1, self._on_block, fmt=lambda v: "%.0f ms" % v,
                tip="每块处理的时长：越小延迟越低，但越依赖设备缓冲去挡线程抖动。11–15 ms 兼顾跟手和稳定。")
        self.m_lat = p.text(x + 22, cy + 192,
                            "当前端到端延迟约 %.0f ms（采集/队列 2 块 + 设备缓冲）"
                            % _latency_ms(blk),
                            8, pal["dim"])
        # 右下角显示「引擎实际在用的输出」：配置里写的和真正打开的设备可能不同
        # （设备被拔掉、蓝牙没连上时会回退），不写出来用户只能靠听。
        self.m_actual = p.text(x + w - 22, cy + 192, "", 8, pal["dim"], anchor="e")

        ty = cy + 222
        p.card(x, ty, w, 158)
        p.text(x + 22, ty + 22, "自动接管系统默认输出", 11, bold=True)
        p.help(x + 22 + ui_kit.text_width("自动接管系统默认输出", 11, True) + 12, ty + 22,
               "你在系统里把默认输出点到耳机时，本程序自动把耳机设为输出设备，"
               "再把系统默认改回虚拟声卡——声音不断，下次换耳机再点一下就行。")
        p.toggle(x + w - 24 - 46, ty + 16, lambda: bool(cfg.get("auto_follow_default", True)),
                 self._on_follow)
        p.text(x + 22, ty + 46,
               "系统里把默认输出点成耳机时，自动把它设为输出设备，再把系统默认改回虚拟声卡。",
               9, pal["sub"], width=w - 48, anchor="nw")
        p.divider(x + 22, ty + 70, w - 44)
        p.text(x + 22, ty + 88, "远程桌面：本机优先", 11, bold=True)
        p.help(x + 22 + ui_kit.text_width("远程桌面：本机优先", 11, True) + 12, ty + 88,
               "本机优先（默认）：远程桌面里启动程序会退出，界面与声音只归本机；"
               "独立运行：本机与远程桌面各跑一套、互不干扰。")
        p.toggle(x + w - 24 - 46, ty + 82,
                 lambda: cfg.get("session_policy", "local_primary") == "independent",
                 self._on_rdp)
        p.text(x + 22, ty + 110,
               "本机优先时远程桌面不处理声音、也不改系统默认输出；切换策略需重启或下次启动接管生效。",
               9, pal["sub"], width=w - 48, anchor="nw")
        self.m_default = p.text(x + 22, ty + 140, "系统默认输出：—", 9, pal["dim"])

        vc = ty + 170
        p.card(x, vc, w, 214)
        p.text(x + 22, vc + 22, "用 Windows 音量滑块控制声音大小", 11, bold=True)
        p.help(x + 22 + ui_kit.text_width("用 Windows 音量滑块控制声音大小", 11, True) + 12,
               vc + 22,
               "引擎只读系统音量滑块的值当输出增益，绝不修改你的滑块。关掉则完全按内部增益输出。")
        p.text(x + 22, vc + 46,
               "系统音量里「CABLE In 16ch」的滑块即为最终音量，引擎主动读它当输出增益。",
               9, pal["sub"], width=w - 60)
        p.toggle(x + w - 24 - 46, vc + 16,
                 lambda: bool(cfg.get("use_windows_volume", True)), self._on_winvol)

        col = (w - 44 - 26) / 2.0
        p.field(x + 22, vc + 68, col, "正常音量位置",
                float(cfg.get("winvol_ref", 0.20)) * 100, 5, 60, 1,
                self._on_winvol_ref, fmt=lambda v: "%.0f%%" % v,
                note="此处=标准音量",
                tip="滑块停在这个位置时输出 0 dB（标准音量）。习惯把音量拉得很低的话，把它调小。")
        p.field(x + 22 + col + 26, vc + 68, col, "最大增益",
                float(cfg.get("winvol_max_db", 10.0)), 0, 20, 0.5,
                self._on_winvol_max, fmt=lambda v: "+%.1f dB" % v,
                note="100% 时",
                tip="滑块拉到 100% 时额外增加多少 dB。加太多会让软限幅一直在工作，听感发毛。")
        p.text(x + 22, vc + 132,
               "默认 20% = 正常音量，100% = +10dB；觉得整体偏大/偏小就调上面两项。",
               9, pal["dim"], width=w - 44 - 70)
        p.toggle(x + w - 24 - 46, vc + 126,
                 lambda: bool(cfg.get("align_output_volume", True)), self._on_align_vol)
        p.help(x + w - 24 - 46 - 24, vc + 132,
               "开启后，启动/切设备时把输出设备系统音量设为下方「输出设备音量」的设定值；"
               "关闭则引擎不改它。开关在说明文字右侧。")
        p.field(x + 22, vc + 162, w - 44, "输出设备音量（耳机/音箱的系统音量，自动对齐按此值应用）",
                float(cfg.get("output_volume", 0.30)) * 100, 2, 100, 1,
                self._on_output_volume, fmt=lambda v: "%.0f%%" % v,
                tip="拖动立即改当前输出设备的系统音量并保存；重启、切设备后也按此值对齐。")

        by = vc + 224
        p.button(x + 22, by, 96, 34, "重新扫描", self._rescan_click, kind="ghost")
        p.button(x + 126, by, 116, 34, "应用并重连", self._apply_device)
        # 提示放按钮同一行右侧，不额外占高度，避免和底部状态栏重叠
        p.text(x + 256, by + 6,
               "系统默认输出设为 CABLE 虚拟声卡，本程序从它采集声音。",
               9, pal["dim"], anchor="nw", width=w - 280)

    def _page_about(self, p, x, y, w, H):
        pal = self.pal
        p.text(x, y + 4, "关于", 20, bold=True)
        p.text(x, y + 34, "%s v%s" % (APP_TITLE, VERSION), 10, pal["sub"])

        cy = y + 62
        p.card(x, cy, w, 296)
        p.text(x + 24, cy + 26, "一个程序做四件事", 11, bold=True)
        p.text(x + 24, cy + 54, "响度均衡", 10, pal["accent"], bold=True)
        p.text(x + 24, cy + 72,
               "把节目响度拉进目标范围：偏小的提上来、偏大的压下去，再经软限幅送到耳机。",
               9, pal["sub"], width=w - 48, anchor="nw")
        p.text(x + 24, cy + 102, "频率均衡", 10, pal["accent"], bold=True)
        p.text(x + 24, cy + 120,
               "十段图形 EQ（31.5Hz–16kHz，±12dB）：只改音色、不改总音量，按需开启。",
               9, pal["sub"], width=w - 48, anchor="nw")
        p.text(x + 24, cy + 150, "自动静音", 10, pal["accent"], bold=True)
        p.text(x + 24, cy + 168,
               "名单里的程序切到后台就静音，回到前台按设定音量恢复。",
               9, pal["sub"], width=w - 48, anchor="nw")
        p.text(x + 24, cy + 198, "程序增强", 10, pal["accent"], bold=True)
        p.text(x + 24, cy + 216,
               "单独把某个程序提到 100%~150%（进程级回环采集后混回主链路），"
               "并可在它到前台时自动套一档 EQ 音效。设置项在 Qt 界面（默认界面）的"
               "「程序增强」页；此回退界面只读其配置，不会改动。",
               9, pal["sub"], width=w - 48, anchor="nw")
        # 上面这段说明会折成 2 行（约 cy+216 ~ cy+244），分隔线必须让开
        p.divider(x + 24, cy + 254, w - 48)
        p.text(x + 24, cy + 270,
               "只读系统音量滑块、绝不修改它；也不改各程序音量（自动静音例外：退出时按原值恢复）。",
               9, pal["dim"], width=w - 48, anchor="nw")

        p.card(x, cy + 308, w, 188)
        p.text(x + 24, cy + 330, "开机自启", 11, bold=True)
        p.help(x + 24 + ui_kit.text_width("开机自启", 11, True) + 12, cy + 330,
               "登录 Windows 时静默启动核心：托盘常驻、不弹界面，声音处理立刻可用。")
        p.text(x + 24, cy + 354,
               "开机时静默启动核心（托盘常驻、不弹界面），声音处理立即就绪。",
               9, pal["sub"], width=w - 96, anchor="nw")
        p.toggle(x + w - 24 - 46, cy + 328, autostart.is_enabled, self._on_autostart)

        p.divider(x + 24, cy + 388, w - 48)
        p.text(x + 24, cy + 404, "配置文件", 9, pal["dim"])
        p.text(x + 24, cy + 424, (self.config.path or ""), 9, pal["sub"],
               width=w - 48, anchor="nw")
        p.text(x + 24, cy + 460,
               "端到端延迟默认约 %d ms，可在「音频设备」里用缓冲滑块调节"
               % int(_latency_ms(self.config.get("block_ms", 15))),
               9, pal["dim"])

        ay = cy + 508
        p.card(x, ay, w, 96)
        p.text(x + 24, ay + 20, "外观", 11, bold=True)
        p.help(x + 24 + ui_kit.text_width("外观", 11, True) + 12, ay + 20,
               "「跟随系统」读的是 Windows 设置 → 个性化 → 颜色里的「应用模式」；"
               "手动固定后就不再跟随。")
        mode = str(self.config.get("ui_theme", "auto") or "auto").lower()
        idx = {"auto": 0, "light": 1, "dark": 2}.get(mode, 0)
        p.segment(x + 24, ay + 50, 258, 30, ["跟随系统", "浅色", "深色"], idx,
                  self._on_ui_theme)

    # ---------------------------------------------------------------- 实时刷新
    def _mmap(self, v):
        mx0, mx1, _ = self.meter
        v = min(max(v, METER_LO), METER_HI)
        return mx0 + (v - METER_LO) / (METER_HI - METER_LO) * (mx1 - mx0)

    def _draw_band(self):
        """目标范围高亮：拖动滑块时只重画这一块，不重建整页。"""
        if not self.meter:
            return
        pal = self.pal
        cfg = self.config
        auto = str(cfg.get("level_mode", "auto")).lower() != "limit"
        target = float(cfg.get("target_lufs", -18))
        rng = float(cfg.get("target_range_db", 3)) if auto else 0.0
        cv = self._painter.cv
        _, _, my = self.meter
        if self.m_band is not None:
            try:
                cv.delete(self.m_band)
            except Exception:
                pass
            self.m_band = None
        b0, b1 = self._mmap(target - rng), self._mmap(target + rng)
        if b1 - b0 >= 3:
            img = ui_kit.shape(cv, b0, my - 3, b1 - b0, 6, 3, fill=pal["accent_dim"])
            if img is not None:
                try:
                    cv.tag_lower(img, self.m_mark)
                except Exception:
                    pass
                self.m_band = img
        txt = ("目标 %.1f ± %.1f" % (target, rng)) if auto else ("超过 %.1f 才压" % target)
        try:
            cv.itemconfigure(self.m_band_txt, text=txt)
        except Exception:
            pass

    def _update_live(self):
        st = self.engine.status
        pal = self.pal
        # 状态文件来自另一个进程：字段缺失、None、字符串、NaN 都可能出现，
        # 这里统一收口，宁可显示「—」也不能让格式化抛异常（抛了就不刷新了）
        lufs = _as_float(st.get("lufs"), -70.0)
        gain = _as_float(st.get("gain_db"), 0.0)
        err = st.get("error")
        waiting = bool(st.get("waiting"))
        paused = st.get("paused")
        if paused == "rdp" and not bool(st.get("running")):
            self._set_foot("远程桌面会话中：按设置不接管声音（可在「音频设备」页开启）",
                           pal["warn"])
        elif self.page == "loudness" and self._painter is not None:
            self._set_live_text("lufs", self.m_lufs, _fmt_lufs(lufs))
            self._set_live_text("gain", self.m_gain, "增益 " + _fmt_db(gain))
            self._set_live_text("mode", self.m_mode,
                                "已绕过音效" if st.get("out_mode") == "raw" else "经系统音效")
            self._set_mark(lufs)
            parts = ["响度 %s LUFS" % _fmt_lufs(lufs), "增益 " + _fmt_db(gain)]
            tp = _as_float(st.get("out_tp_db"), None)
            if tp is not None and tp > -90 and math.isfinite(tp):
                parts.append("峰值 %.1f dBTP" % tp)
            parts.append("Win音量 %.0f%%"
                         % (_as_float(st.get("win_vol"), 1.0) * 100))
            self._set_foot(" · ".join(parts), pal["sub"])
        elif err:
            self._set_foot(str(err), pal["err"])
        elif self.page == "eq":
            # 直通时 EQ 是被跳过的（engine 里 passthrough 优先），但页面上的
            # 开关还亮着 —— 不说一句用户会以为「EQ 坏了」。
            if bool(self.config.get("passthrough", False)):
                self._set_foot("「直通」开着：频率均衡当前不生效（去「响度均衡」页关掉直通）",
                               pal["warn"])
            elif not bool(self.config.get("eq_enabled", False)):
                self._set_foot("频率均衡未启用：拖任意一根推子会自动开启", pal["dim"])
            else:
                self._set_foot("频率均衡已启用 · 改动立刻生效并自动保存", pal["sub"])
        elif waiting:
            self._set_foot("等待声音进入 CABLE：在 Windows 里播放任意声音即可开始", pal["warn"])
        elif self._core_ver_mismatch(st):
            # 升级覆盖 exe 后旧核心常常还在托盘里跑：它的状态缺新字段，
            # 界面上就是「新功能点了没反应」。这里明说是版本没对上。
            self._set_foot("核心仍在运行旧版本 v%s，请从托盘退出后重新打开"
                           % st.get("core_version"), pal["warn"])
        else:
            self._set_foot("设置修改后立即生效并自动保存", pal["dim"])
        # 临时提示优先显示几秒（否则上面这行会立刻把它盖掉）
        hold = getattr(self, "_foot_hold", None)
        if hold is not None:
            if time.time() < hold[2]:
                self._set_foot(hold[0], hold[1])
            else:
                self._foot_hold = None
        self._refresh_save()
        if self.page == "device":
            self._update_default_label()
            self._update_actual_label()

    def _core_ver_mismatch(self, st):
        """核心版本和界面版本不一致（升级后旧核心还活着）。"""
        ver = st.get("core_version")
        if not isinstance(ver, str) or not ver:
            return False
        return ver != VERSION

    def _set_live_text(self, key, item, text):
        """实时数值只在真的变化时写回。

        Tk 的 itemconfigure 即使值没变也会标记重绘；界面 4~5 次/秒的空更新
        会让一个「什么都不做」的窗口也吃掉几个点 CPU。
        """
        if item is None:
            return
        cache = self._live
        if cache.get(key) == text:
            return
        cache[key] = text
        cv = self._painter.cv if self._painter else None
        if cv is None:
            return
        try:
            cv.itemconfigure(item, text=text)
        except Exception:
            pass

    def _set_mark(self, lufs):
        if not self.meter or self.m_mark is None:
            return
        x = round(self._mmap(lufs) - 2, 1)
        if self._live.get("mark") == x:
            return
        self._live["mark"] = x
        try:
            self._painter.cv.coords(self.m_mark, x, self.meter[2] - 10)
        except Exception:
            pass

    def _set_foot(self, text, color, hold=0.0):
        if hold:
            # 临时提示（"已应用…"）：状态栏每 220ms 会被实时数值改写，
            # 不留一会儿的话用户根本看不到。
            self._foot_hold = (text, color, time.time() + float(hold))
        if self._live.get("foot") == (text, color):
            return
        self._live["foot"] = (text, color)
        cv = self.body
        try:
            items = cv.find_withtag("foot")
            if items:
                cv.itemconfigure(items[0], text=text, fill=color)
        except Exception:
            pass

    def _update_actual_label(self):
        """设备页右下角：「实际输出：X（RAW / 共享模式）」。"""
        if not getattr(self, "m_actual", None) or self._painter is None:
            return
        st = self.engine.status or {}
        out = (st.get("output") or "").strip()
        line = "实际输出：%s" % (out if out and out != "-" else "—")
        mode = st.get("out_mode")
        if mode == "raw":
            line += "（RAW）"
        elif mode == "shared-fallback":
            line += "（共享模式）"
        if self._live.get("actual") == line:
            return
        self._live["actual"] = line
        try:
            self._painter.cv.itemconfigure(self.m_actual, text=line,
                                           fill=self.pal["dim"])
        except Exception:
            pass

    def _update_default_label(self):
        if not getattr(self, "m_default", None) or self.guard is None:
            return
        g = self.guard.status() or {}
        line = "系统默认输出：%s" % (g.get("default") or "—")
        if g.get("error"):
            line += "　⚠ %s" % g["error"]
        elif g.get("rdp"):
            line += "　· 远程桌面：不接管"
        elif g.get("virtual"):
            line += "　（虚拟声卡 · 正常）"
        if self._live.get("default") == line:
            return
        self._live["default"] = line
        try:
            self._painter.cv.itemconfigure(
                self.m_default, text=line,
                fill=self.pal["err"] if g.get("error") else self.pal["dim"])
        except Exception:
            pass

    def _poll(self):
        """220ms 一次的刷新链：单次异常绝不能打断 after()，否则界面就永久冻住。"""
        try:
            self._poll_once()
        except Exception:
            # 以前是 except: pass —— 界面数值突然不刷新时，日志里一条线索都没有。
            # 限频 30 秒，避免稳定异常把日志刷爆。
            now = time.time()
            if now - self._poll_err_at > 30.0:
                self._poll_err_at = now
                self._log("界面刷新异常：\n" + traceback.format_exc())
        try:
            self.root.after(220, self._poll)
        except Exception:
            pass

    def _log(self, msg):
        """界面进程也写同一份运行日志（带 [界面] 前缀），排查时两边时间线对得上。"""
        try:
            path = os.path.join(os.path.dirname(self.config.path),
                                "音频均衡器.log")
            with open(path, "a", encoding="utf-8") as f:
                f.write("%s  [界面] %s\n"
                        % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
        except Exception:
            pass

    def _poll_once(self):
        try:
            while True:
                cmd = self.cmds.get_nowait()
                if cmd == "show":
                    self.show()
                elif cmd == "quit":
                    self.quit()
                    return
                elif cmd == "refresh":
                    # 外部（托盘 / 设备守护）改了配置：整页重画一次把开关、数值同步过来。
                    # 正在拖控件时先记下来，等松手后的下一轮再画，免得把控件拆掉。
                    if self._active is None:
                        self.render()
                    else:
                        self._refresh_pending = True
        except Exception:
            pass
        # 主题检查降频：读注册表每 220ms 一次没必要，2 秒足够跟手
        now = time.time()
        if now - getattr(self, "_last_theme_check", 0.0) > 2.0:
            self._last_theme_check = now
            try:
                # 手动固定深/浅时不去看系统（否则用户的选择会被系统设置覆盖）
                mode = str(self.config.get("ui_theme", "auto") or "auto").lower()
                if mode in ("auto", "") and theme.system_dark() != self.dark:
                    self.apply_theme()
            except Exception:
                pass
        self._follow_devices()
        self._follow_config()
        # 核心报「所选输出设备找不到」时直接弹一条脚注：不然用户只会觉得
        # 「换了设备还是旧的声音」，而界面上什么提示都没有。
        warn = (self.engine.status or {}).get("device_warning")
        if warn and warn != getattr(self, "_warn_seen", None):
            self._warn_seen = warn
            self._set_foot(warn, self.pal["err"], hold=8.0)
        elif not warn:
            self._warn_seen = None
        # 配置文件读坏了：默认值会顶上来，用户必须知道（否则"我的设置怎么没了"）
        if (self.config.load_error and self._painter is not None
                and not getattr(self, "_cfg_err_shown", False)):
            self._cfg_err_shown = True
            self._set_foot("配置文件有错误，已改用默认值：%s（原文件已备份）"
                           % self.config.load_error, self.pal["err"], hold=8.0)
        # 设备列表变了：正在拖控件就先挂着，松手（_active 变 None）后再重绘，
        # 否则滑块会被从手底下拆掉、弹回旧值
        if self._devices_dirty and self._active is None:
            self._devices_dirty = False
            if self.page == "device":
                self.render()
        # 拖控件期间被跳过的那次「外部改了配置」重画：松手后补上，
        # 否则托盘改了开关、用户却没拖动，界面会一直停在旧样子直到切页。
        if getattr(self, "_refresh_pending", False) and self._active is None:
            self._refresh_pending = False
            self.render()
        self._update_live()

    def _follow_devices(self):
        """核心进程异步提供设备列表；UI 启动时状态文件可能还没写好。

        下拉框是按 self._inputs / _outputs 建的，列表变化时必须重画当前页，
        否则「音频设备」页永远是空的两个下拉框（必现 bug）。
        """
        try:
            ins = list(self.engine.status.get("inputs") or [])
            outs = list(self.engine.status.get("outputs") or [])
        except Exception:
            return
        if ins == self._inputs and outs == self._outputs:
            return
        self._inputs, self._outputs = ins, outs
        self._devices_dirty = True      # 由 _poll_once 在合适时机重绘

    def _follow_config(self):
        """托盘 / 设备守护改了配置时，界面跟着变（不反向写配置）。

        只在「配置里的值真的变了」时才同步控件：以前是拿控件当前值和配置比对，
        用户在下拉框里选好新设备、写盘还没完成（或者写失败）时，220ms 后就被
        无声地改回旧值 —— 用户看到的就是「选了新设备，实际还在用旧的」。
        """
        try:
            out_cfg = self.config.get("output_device", "") or ""
            if out_cfg != self._cfg_out_seen:
                self._cfg_out_seen = out_cfg
                self.var_output.set(out_cfg)
            in_cfg = self.config.get("input_device", "") or ""
            if in_cfg != self._cfg_in_seen:
                self._cfg_in_seen = in_cfg
                self.var_input.set(in_cfg)
        except Exception:
            pass

    # ---------------------------------------------------------------- 回调
    def _set(self, key, value):
        old = self.config.get(key, None)
        self.config.set(key, value)
        # 手动改了预设定义里的任何一项 → 这一档不再"成立"，立刻切到「自定义」。
        # 只挪高亮和说明文字，不整页重绘：拖滑块时重建页面会把正在拖的控件拆掉。
        if key in PRESET_KEYS and old != value:
            self._mark_preset_custom()
        self._mark_change()

    # ---- 音量均衡预设 ----
    def _preset_values_match(self, spec):
        """配置里的值与某组预设是否一致（忽略总开关 enabled）。"""
        if not spec:
            return False
        cfg = self.config
        for k in PRESET_KEYS:
            if k not in spec:
                continue
            want, cur = spec[k], cfg.get(k, None)
            if isinstance(want, str):
                if str(cur) != want:
                    return False
            else:
                try:
                    if abs(float(cur) - float(want)) > 1e-6:
                        return False
                except (TypeError, ValueError):
                    return False
        return True

    def _preset_index(self):
        """当前该高亮哪一档。

        以配置里的 loud_preset 为准（预设名 / "custom"）；早先的配置没有这个键，
        退化成按数值反推，保证升级上来的用户看到的还是原来那一档。
        """
        cfg = self.config
        sel = str(cfg.get("loud_preset", "") or "")
        if sel == "custom":
            return 0
        for i, (name, spec, _desc) in enumerate(LOUD_PRESETS):
            if name == sel:
                return i if self._preset_values_match(spec) else 0
        if sel:                      # 预设列表改过 / 名字不认识
            return 0
        for i, (_name, spec, _desc) in enumerate(LOUD_PRESETS):
            if self._preset_values_match(spec):
                return i
        return 0

    def _mark_preset_custom(self):
        """手动微调后把状态切到「自定义」（值本身不动）。"""
        if str(self.config.get("loud_preset", "") or "") == "custom":
            return
        self.config.set("loud_preset", "custom")
        seg = self.m_preset_seg
        if seg is not None:
            try:
                seg.index = 0
                seg._place()
            except Exception:
                pass
        if self.m_preset_desc is not None and self._painter is not None:
            try:
                self._painter.cv.itemconfigure(self.m_preset_desc,
                                               text=LOUD_PRESETS[0][2])
            except Exception:
                pass

    def _on_preset(self, i):
        name, spec, _desc = LOUD_PRESETS[i]
        if spec:
            for k, v in spec.items():
                self.config.set(k, v)
            self.config.set("loud_preset", name)
        else:
            # 「自定义」= 显式的"我不跟预设"，不写任何参数，但要记住这个选择
            self.config.set("loud_preset", "custom")
        self._mark_change()
        # 重画一次把各字段的数值/禁用态刷新到新预设（延后到本事件处理完再重建）。
        # 只在还停在本页时才重画：用户可能立刻切页，那时重画的是别的页面，
        # 会把那个页面的下拉框/输入框重置成配置里的值。
        self._after_render("loudness")

    def _on_enabled(self, v):
        self._set("enabled", bool(v))

    def _on_passthrough(self, v):
        self._set("passthrough", bool(v))

    def _on_mode(self, i):
        self._set("level_mode", "auto" if i == 1 else "limit")
        self._after_render("loudness")

    def _on_target(self, v):
        self._set("target_lufs", float(v))
        self._draw_band()

    def _on_range(self, v):
        self._set("target_range_db", float(v))
        self._draw_band()

    def _on_maxatt(self, v):
        self._set("max_attenuation_db", float(v))

    def _on_maxboost(self, v):
        self._set("max_boost_db", float(v))

    def _on_ceiling(self, v):
        self._set("limiter_ceiling_db", float(v))

    def _on_pre(self, v):
        self._set("pre_gain_db", float(v))

    def _on_mute(self, v):
        self._set("mute_enabled", bool(v))

    def _on_mute_bg(self, v):
        self._set("mute_listed_in_background", bool(v))

    def _on_force_fg(self, v):
        self._set("mute_force_fg", bool(v))
        self._set_foot("前台时忽略你手动调的音量" if v else
                       "前台音量会乘在你手动调的音量上",
                       self.pal["sub"], hold=3.0)

    def _on_fg(self, v):
        self._set("mute_fg_volume", float(v))

    def _on_bg(self, v):
        self._set("mute_bg_volume", float(v))

    def _on_easing(self, v):
        self._set("mute_easing_ms", float(v))

    def _on_follow(self, v):
        self._set("auto_follow_default", bool(v))

    def _on_rdp(self, v):
        # v1.11 起：开关 = 「独立运行」与否（双向切换本机优先 / 独立运行）
        self._set("session_policy",
                  "independent" if bool(v) else "local_primary")
        self._set_foot("远程桌面独立运行（各会话一套）" if v else
                       "本机优先（远程桌面里程序退出，声音归本机）",
                       self.pal["sub"], hold=3.0)

    def _on_winvol(self, v):
        self._set("use_windows_volume", bool(v))
        self._reload_engine()

    def _on_align_vol(self, v):
        self._set("align_output_volume", bool(v))
        self._reload_engine()

    def _on_output_volume(self, v):
        """输出设备音量滑块（Tk 回退版）：写配置并立即落盘，通知核心改端点系统音量。"""
        try:
            val = round(max(0.02, min(1.0, float(v) / 100.0)), 4)
        except (TypeError, ValueError):
            return
        self.config.set("output_volume", val, force=True)
        try:
            self.config.save_now()
        except Exception:
            pass
        try:
            ipc.set_event(ipc.EV_OUT_VOL)
        except Exception:
            pass

    def _on_winvol_ref(self, v):
        self._set("winvol_ref", float(v) / 100.0)

    def _on_winvol_max(self, v):
        self._set("winvol_max_db", float(v))

    def _on_autostart(self, on):
        ok = autostart.set_enabled(bool(on))
        self._set_foot("开机自启已开启" if ok and on else
                       ("开机自启已关闭" if ok else "开机自启设置失败"),
                       self.pal["sub"] if ok else self.pal["err"], hold=4.0)
        if not ok:
            # 写注册表失败时开关已经翻过去了，不重画会一直显示错误的状态
            self._after_render("about")

    def _on_block(self, v):
        """缓冲改动要重建会话才生效；拖动时别每格都重连，停手 0.6 秒再应用。"""
        self._set("block_ms", float(v))
        # 延迟估算就写在滑块下面，拖的时候不跟着变会让人以为没生效
        if self.m_lat is not None and self._painter is not None:
            try:
                self._painter.cv.itemconfigure(
                    self.m_lat,
                    text="当前端到端延迟约 %.0f ms（采集/队列 2 块 + 设备缓冲）"
                         % _latency_ms(float(v)))
            except Exception:
                pass
        job = getattr(self, "_block_job", None)
        if job:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        self._block_job = self.root.after(600, self._apply_block)

    def _apply_block(self):
        self._block_job = None
        self._reload_engine()
        self._set_foot("已应用缓冲设置，正在重连…", self.pal["warn"], hold=4.0)

    # ---- 名单 ----
    def _fill_list(self):
        lb = getattr(self, "m_list", None)
        old = getattr(self, "_rows", []) or []
        self._rows = []
        if lb is None:
            return
        try:
            keep = {old[i] for i in lb.curselection() if i < len(old)}
        except Exception:
            keep = set()
        try:
            top = float(lb.yview()[0])
        except Exception:
            top = 0.0
        try:
            lb.delete(0, "end")
            games = sorted(self.config.get("mute_games", []) or [], key=str.lower)
            try:
                info = procdesc.describe(
                    games, cache_dir=os.path.dirname(self.config.path))
            except Exception:
                # 认不出是什么程序不该把整张名单弄空：没说明就只显示进程名
                info = {}
            notes = self.config.get("mute_note_map") or {}
            fg_map = self.config.get("mute_fg_map") or {}
            try:
                default = float(self.config.get("mute_fg_volume", 1.0))
            except (TypeError, ValueError):
                default = 1.0
            self._rows = list(games)
            if not games:
                lb.insert("end", "  名单是空的：在下面填进程名后点「添加」")
                self._fill_summary(0, 0)
                try:
                    self._on_list_scroll(*lb.yview())
                except Exception:
                    pass
                self._sync_pick()
                return
            for i, g in enumerate(games):
                low = g.lower()
                desc = str(notes.get(low, "") or "").strip()
                if not desc:
                    desc = (info.get(low) or {}).get("text", "")
                if desc == "未运行":      # 没识别出来就留空，比刷 20 行「未运行」干净
                    desc = ""
                v = fg_map.get(low)
                try:
                    pct = int(round((float(v) if v is not None else default) * 100))
                except (TypeError, ValueError):
                    pct = 100
                lb.insert("end", self._row_text(g, desc[:26], pct))
                lb.itemconfig(i, background=self._row_bg(i))
                if g in keep:
                    lb.selection_set(i)
            self._fill_summary(
                len(games), sum(1 for g in games if g.lower() in fg_map))
            # 重建列表会把视图弹回顶部：拖「前台音量」或存备注后，
            # 用户正看着第 15 行，一刷新就跳回第 1 行，很烦。恢复到原位。
            try:
                if top > 0.001:
                    lb.yview_moveto(top)
                self._on_list_scroll(*lb.yview())
            except Exception:
                pass
        except Exception:
            pass
        self._sync_pick()

    def _row_text(self, name, desc, pct):
        """一行：进程名 · 是什么程序 ……… 100%。

        百分比要右对齐成一列。中英文混排宽度差很多，按字符数补空格会歪，
        这里按实际像素宽度算要补几个空格。
        """
        left = name + (("  ·  " + desc) if desc else "")
        pct_s = "%d%%" % pct
        width = max(260, getattr(self, "_list_width", 640) - 16)
        try:
            space = max(3, ui_kit.text_width(" ", 10))
            gap = (width - ui_kit.text_width(pct_s, 10)
                   - ui_kit.text_width(left, 10)) // space
        except Exception:
            gap = 2
        return left + " " * max(2, int(gap)) + pct_s

    def _row_bg(self, i, hover=False):
        """斑马纹 + 悬停底色：列表不至于糊成一片。"""
        pal = self.pal
        if hover:
            return theme.mix(pal["card2"], pal["accent"], 0.12)
        return theme.alpha_on(pal["text"], pal["card2"], 0.05) if i % 2 else pal["card2"]

    def _fill_summary(self, n, k):
        txt = ("%d 个程序" % n) + (("  ·  %d 个单独设置" % k) if k else "")
        try:
            if self.m_sum is not None:
                self._painter.cv.itemconfigure(self.m_sum, text=txt or "")
        except Exception:
            pass

    def _on_list_motion(self, ev):
        try:
            idx = ev.widget.nearest(ev.y)
        except Exception:
            return
        self._hover_row(idx)

    def _hover_row(self, idx):
        lb = getattr(self, "m_list", None)
        if lb is None:
            return
        prev = getattr(self, "_hover_idx", None)
        if prev == idx:
            return
        self._hover_idx = idx
        try:
            sel = set(lb.curselection())
        except Exception:
            sel = set()
        for i in {x for x in (prev, idx) if x is not None and x >= 0}:
            try:
                lb.itemconfig(i, background=self._row_bg(i, hover=(i == idx and i not in sel)))
            except Exception:
                pass

    def _pick_game(self):
        """当前选中的进程名；没选中返回空串。"""
        lb = getattr(self, "m_list", None)
        rows = getattr(self, "_rows", [])
        if lb is None:
            return ""
        try:
            sel = lb.curselection()
        except Exception:
            return ""
        if not sel:
            return ""
        return rows[sel[0]] if sel[0] < len(rows) else ""

    def _fg_of(self, name):
        fg_map = self.config.get("mute_fg_map") or {}
        v = fg_map.get((name or "").lower())
        if v is None:
            try:
                return float(self.config.get("mute_fg_volume", 1.0))
            except (TypeError, ValueError):
                return 1.0
        try:
            return max(0.0, min(1.0, float(v)))
        except (TypeError, ValueError):
            return 1.0

    def _sync_pick(self):
        """把选中项的音量 / 备注同步到下面的编辑控件。"""
        name = self._pick_game()
        try:
            if self.m_pick_lbl is not None:
                self._painter.cv.itemconfigure(
                    self.m_pick_lbl,
                    text=("选中：%s" % name) if name else
                    "未选中（先在上面点一行）")
        except Exception:
            pass
        v = self._fg_of(name)
        try:
            if self.m_pick_fg is not None:
                self.m_pick_fg.set_value(v, notify=False)
                if getattr(self.m_pick_fg, "show", None):
                    self.m_pick_fg.show(v)
        except Exception:
            pass
        try:
            notes = self.config.get("mute_note_map") or {}
            self.m_note_var.set(str(notes.get(name.lower(), "") or ""))
        except Exception:
            pass

    def _on_pick_fg(self, v):
        name = self._pick_game()
        if not name:
            # 滑块在没选中时也能拖，但那样改了不落盘。直接弹回真实值，
            # 免得看着「设好了」其实没生效。
            self._set_foot("先在名单里选一个程序", self.pal["warn"], hold=2.5)
            self.root.after(30, self._sync_pick)
            return
        fg_map = dict(self.config.get("mute_fg_map") or {})
        fg_map[name.lower()] = round(float(v), 3)
        self._set("mute_fg_map", fg_map)
        # 拖滑块时别每格都重建列表框（会打断拖动），停手再刷
        job = getattr(self, "_pick_job", None)
        if job:
            try:
                self.root.after_cancel(job)
            except Exception:
                pass
        self._pick_job = self.root.after(200, self._after_pick_fg)

    def _after_pick_fg(self):
        self._pick_job = None
        self._fill_list()

    def _reset_pick_fg(self):
        name = self._pick_game()
        if not name:
            return
        fg_map = dict(self.config.get("mute_fg_map") or {})
        if fg_map.pop(name.lower(), None) is not None:
            self._set("mute_fg_map", fg_map)
        self._fill_list()
        self._set_foot("「%s」改回默认前台音量" % name, self.pal["sub"], hold=2.5)

    def _save_note(self):
        name = self._pick_game()
        if not name:
            return
        text = (self.m_note_var.get() or "").strip()[:40]
        notes = dict(self.config.get("mute_note_map") or {})
        if text:
            notes[name.lower()] = text
        else:
            notes.pop(name.lower(), None)
        self._set("mute_note_map", notes)
        self._fill_list()
        self._set_foot("备注已保存" if text else "备注已清除",
                       self.pal["sub"], hold=2.0)

    def _add_game(self):
        name = (self.var_newgame.get() or "").strip().strip('"')
        if not name:
            return
        # 允许直接粘 exe 路径：路径转成进程名，省得用户自己截
        if "\\" in name or "/" in name:
            name = os.path.basename(name.replace("\\", "/"))
        games = list(self.config.get("mute_games", []) or [])
        if name.lower() in [g.lower() for g in games]:
            self._set_foot("「%s」已经在名单里了" % name, self.pal["sub"], hold=2.5)
            return
        games.append(name)
        self._set("mute_games", sorted(games, key=str.lower))
        self.var_newgame.set("")
        self._fill_list()
        # 名字写错（比如写成窗口标题）时这里能看出来：识别到说明的行中间有「·」
        try:
            text = self.m_list.get(self._rows.index(name))
            ok = "  ·  " in text
        except Exception:
            ok = True
        self._set_foot(
            ("已加入「%s」" if ok else
             "已加入「%s」；现在没检测到这个进程，启动后会自动识别") % name,
            self.pal["sub"] if ok else self.pal["warn"], hold=3.0)

    def _del_game(self):
        lb = getattr(self, "m_list", None)
        if lb is None:
            return
        sel = list(lb.curselection())
        if not sel:
            return
        # 列表里显示的是「名称 · 说明 · 100%」，删的时候要用原始进程名
        rows = getattr(self, "_rows", [])
        picked = {rows[i] for i in sel if i < len(rows)}
        if not picked:
            return
        games = [g for g in (self.config.get("mute_games", []) or [])
                 if g not in picked]
        self._set("mute_games", sorted(games, key=str.lower))
        # 名单里没有的程序不该再留单独设置 / 备注，否则配置会越攒越脏
        lows = {g.lower() for g in picked}
        for key in ("mute_fg_map", "mute_note_map"):
            cur = dict(self.config.get(key) or {})
            drop = [k for k in cur if k in lows]
            if drop:
                for k in drop:
                    cur.pop(k, None)
                self._set(key, cur)
        # 核心进程每 0.3 秒按新名单 tick 一次，被删掉的程序会自动还原音量
        self._fill_list()

    def _reset_games(self):
        from config import DEFAULTS
        defaults = sorted(DEFAULTS["mute_games"], key=str.lower)
        self._set("mute_games", defaults)
        # 名单恢复默认后，自定义程序被移出名单：它们单独的音量/备注也要一起清掉，
        # 否则配置里会一直躺着不再生效的键（删除单个时是这么做的，这里要对齐）
        lows = {g.lower() for g in defaults}
        for key in ("mute_fg_map", "mute_note_map"):
            cur = dict(self.config.get(key) or {})
            drop = [k for k in cur if k not in lows]
            if drop:
                for k in drop:
                    cur.pop(k, None)
                self._set(key, cur)
        self._fill_list()

    # ---- 设备 ----
    def _rescan(self, silent=False):
        try:
            self._inputs = self.engine.list_inputs()
            self._outputs = self.engine.list_outputs()
        except Exception:
            self._inputs, self._outputs = [], []

    def _rescan_click(self):
        # 真正让核心重新枚举一次设备（状态文件里的列表平时 15 秒才更新一次），
        # 界面这边只是等它刷新后把下拉框重建出来
        try:
            ipc.set_event(ipc.EV_RESCAN)
        except Exception:
            pass
        self._rescan()
        self.render()
        self.root.after(450, self._rescan_again)

    def _rescan_again(self):
        before = (list(self._inputs), list(self._outputs))
        self._rescan()
        if (list(self._inputs), list(self._outputs)) != before:
            self.render()

    def _apply_device(self):
        new_in = (self.var_input.get() or "").strip()
        new_out = (self.var_output.get() or "").strip()
        old_in = (self.config.get("input_device", "") or "").strip()
        old_out = (self.config.get("output_device", "") or "").strip()
        if new_in == old_in and new_out == old_out:
            # 选的是同一个设备：没必要白白断一次声音
            self._set_foot("设备没有变化", self.pal["sub"], hold=2.0)
            return
        patch = {"input_device": new_in, "output_device": new_out}
        # 用户换了设备就把端点 ID 清空：ID 只由核心进程在「真的选中」之后
        # 写回。留着旧 ID 的话，新名字万一枚举不到（刚插上还没枚举出来），
        # 引擎会顺着旧 ID 退回上一台设备 —— 又变成「换了却还在旧设备」。
        if new_in != old_in:
            patch["input_device_id"] = ""
        if new_out != old_out:
            patch["output_device_id"] = ""
        self.config.update(patch, force=True)
        ok = self._reload_engine()
        self._cfg_in_seen, self._cfg_out_seen = new_in, new_out
        self._mark_change()
        if not ok:
            self._set_foot("设备设置没能保存：%s"
                           % (self.config.save_error or "未知错误"),
                           self.pal["err"], hold=6.0)
            return
        self._set_foot("已应用设备设置，正在重连…", self.pal["warn"], hold=4.0)

    def _reload_engine(self):
        """请核心立刻重建音频链路（换设备 / 改缓冲 / 是否用系统音量）。

        UI 进程手里的 engine 是只读代理，`request_reload()` 是空实现 ——
        以前这几处调用其实什么都没做，全靠核心 0.3 秒一次轮询 config.json
        的 mtime 兜底（中间还隔着 0.4 秒的自动保存）。现在直接发事件 + 立即落盘。
        """
        ok = True
        try:
            ok = self.config.save_now()
        except Exception:
            ok = False
        try:
            ipc.set_event(ipc.EV_RELOAD)
        except Exception:
            pass
        return ok

    # ---------------------------------------------------------------- 窗口
    def show(self):
        try:
            if self.root.state() != "normal":
                # 藏起来的时候才能抓到「背后的桌面」，顺便重画一次
                self._capture_glass()
                self.render()
        except Exception:
            pass
        self.root.deiconify()
        self.root.lift()
        self._apply_frame()
        try:
            self.root.focus_force()
        except Exception:
            pass

    def hide(self):
        w, h = self._save_size()
        if w and h:
            self.config.set("window_size", "%sx%s" % (w, h))
        self.config.save_now()
        self.root.withdraw()

    def quit(self):
        try:
            w, h = self._save_size()
            if w and h:
                self.config.set("window_size", "%sx%s" % (w, h))
            self.muter.restore()
        except Exception:
            pass
        try:
            self.config.save_now()
        except Exception:
            pass
        if self.guard is not None:
            try:
                self.guard.stop()
            except Exception:
                pass
        self.engine.stop()
        self.root.destroy()


def show_error(title, message):
    from tkinter import messagebox
    messagebox.showerror(title, message)
