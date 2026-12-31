"""UI 进程入口：只跑界面，不碰音频引擎/静音/设备守护。

启动方式：音频均衡器.exe --ui
由核心进程按需拉起；直接双击（无参数）时核心进程也会拉起它。
"""
import os
import queue
import sys
import threading
import time

import ipc
import theme


def _bring_existing_ui(local=False):
    """已有 UI 实例时把它叫到前台（通过命名事件让它自己 lift）。

    local：independent 模式下 UI 事件是会话级的，只会唤醒本会话的界面
    （否则本机双击会唤醒远程桌面的界面 —— 「本机点开却跑到远程」的出口之一）。
    """
    ipc.set_event(ipc.EV_UI_SHOW, local=local)


def _get_local_flag():
    """UI 的事件/锁作用域：independent 模式下按会话隔离。

    判定顺序：--local 参数（核心拉起的、明确指定会话级）优先；否则看配置
    ——独立模式下即使没带 --local（比如用户直接手动跑 --ui），也必须用
    会话级事件，否则还是会跨会话唤醒界面（「本机点开却跑到远程」的出口）。
    """
    if "--local" in sys.argv:
        return True
    try:
        from config import Config
        return Config().get("session_policy", "local_primary") == "independent"
    except Exception:
        return False


class StatusEngine:
    """引擎状态的只读代理。核心进程才是真正干活的那一个。"""

    def __init__(self):
        self.status = {}

    def list_inputs(self):
        return list(self.status.get("inputs") or [])

    def list_outputs(self):
        return list(self.status.get("outputs") or [])

    def request_reload(self):
        # 配置文件的变化由核心进程自己监视（见 core.control_loop）
        pass

    def start(self):
        pass

    def stop(self):
        pass


class StatusMuter:
    def __init__(self):
        self.in_game = False
        self.foreground = ""
        self.controlled = 0
        self.muted = []

    def restore(self):
        # 关 UI 不影响核心进程的自动静音
        pass


class StatusGuard:
    def __init__(self):
        self._s = {}

    def status(self):
        return self._s

    def stop(self):
        pass


def _st_list(v):
    """跨进程状态里的列表字段兜底：坏类型（标量/字符串/dict）一律退回空列表。

    状态文件是核心进程写的，正常不会坏；但手改、半截写、旧版本残留都可能
    让字段变成非列表。这个线程是 daemon 且无 try/except 包裹，一次 int()/list()
    抛异常就会让整条状态刷新链永久停掉（界面数值冻结且无日志）。
    """
    return v if isinstance(v, list) else []


def _st_str(v):
    return v if isinstance(v, str) else ""


def _st_int(v):
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return 0


def _watch_status(status_engine, muter, guard, config, cmds):
    """后台轮询：状态文件 + 配置变化 + 退出事件。"""
    last_mtime = 0.0
    # 刚启动时核心可能还没写出状态文件（双击 exe 时两边几乎同时起），
    # 直接按 status_age 判「核心已退出」会让界面 accidentally 自杀。
    grace_until = time.time() + 12.0
    while True:
        st = ipc.read_status()
        if st:
            s = dict(st)
            s.pop("inputs", None)
            s.pop("outputs", None)
            s.pop("guard", None)
            s.pop("muted", None)
            s.pop("ts", None)
            status_engine.status = s
            status_engine.status["inputs"] = _st_list(st.get("inputs"))
            status_engine.status["outputs"] = _st_list(st.get("outputs"))
            muter.in_game = bool(st.get("mute_in_game"))
            muter.foreground = _st_str(st.get("foreground"))
            muter.controlled = _st_int(st.get("controlled"))
            muter.muted = _st_list(st.get("muted"))
            guard._s = st.get("guard") if isinstance(st.get("guard"), dict) else {}
        # 核心进程结束 → UI 跟着退（启动宽限期内不看年龄）。
        # 15 秒（原来 6 秒）：核心偶尔会有一次很长的设备枚举 / 会话枚举
        # （换默认输出时实测能到 2-3 秒），6 秒的阈值会把「正忙」误判成「已退出」，
        # 界面在用户眼前自己关掉。
        if time.time() >= grace_until and ipc.status_age() > 15:
            cmds.put("quit")
            return
        try:
            mtime = os.path.getmtime(config.path)
            if mtime != last_mtime:
                # 自己还有没落盘的改动时先别重载：否则用户刚拖的滑块会被
                # 核心进程写出的旧值盖掉（等它保存完下一轮再同步）。
                if last_mtime and not config.is_dirty():
                    # 托盘/设备守护改了配置（比如勾掉响度均衡）→ 让界面重画一次，
                    # 否则开关状态会一直停着旧样子，直到下次切页。
                    if config.load():
                        cmds.put("refresh")
                    last_mtime = mtime
                elif not last_mtime:
                    last_mtime = mtime
        except Exception:
            pass
        time.sleep(0.25)


def _watch_events(cmds, local=False):
    import ctypes
    show = ipc.create_event(ipc.EV_UI_SHOW, local=local)
    quit_ev = ipc.create_event(ipc.EV_UI_QUIT, local=local)
    if not show and not quit_ev:
        # 句柄建不出来时 WaitForSingleObject(0) 每次都立刻失败 —— 这个循环会
        # 100% 占满一个核，而且托盘「打开主界面」完全没反应。退出还有
        # _watch_status 的「状态文件太旧」兜底，这里直接放弃监听即可。
        return
    k32 = ctypes.windll.kernel32
    # 64 位下句柄是指针：不声明 argtypes 会被截成 32 位，事件可能永远等不到
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    k32.WaitForSingleObject.restype = ctypes.c_uint
    while True:
        # 分别等两个事件：都复位后继续等（0.05s 轮询，不占 CPU）
        for h, cmd in ((show, "show"), (quit_ev, "quit")):
            if not h:
                continue
            if k32.WaitForSingleObject(h, 0) == 0:
                cmds.put(cmd)
        time.sleep(0.05)


def _run_qt():
    """Qt 界面（默认）。组件库与「自动化更新器」同源，见 ui_qt/。"""
    import sys as _sys

    from PySide6.QtCore import Qt
    from PySide6.QtGui import QFont, QGuiApplication, QIcon
    from PySide6.QtWidgets import QApplication

    from config import Config, app_dir
    from ui_qt.qt_win import MainWindow

    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication(_sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("音频均衡器")
    f = QFont("Microsoft YaHei UI")
    f.setPixelSize(12)
    app.setFont(f)

    bases = []
    if getattr(_sys, "frozen", False):
        bases.append(getattr(_sys, "_MEIPASS", ""))
    bases.append(app_dir())
    bases.append(os.path.dirname(os.path.abspath(__file__)))
    for base in bases:
        if not base:
            continue
        ico = os.path.join(base, "icon.ico")
        if os.path.exists(ico):
            app.setWindowIcon(QIcon(ico))
            break

    config = Config()
    win = MainWindow(config)
    win.show()
    win.raise_()
    win.activateWindow()
    code = app.exec()
    try:
        config.save_now()
    except Exception:
        pass
    return code


def run_ui():
    # 独立模式：UI 也按会话隔离；否则整机一把 UI 锁（默认）
    from config import Config
    cfg = Config()
    local_flag = _get_local_flag()
    # 本机优先策略下，远程桌面会话里点开的 UI 直接退出：界面永远只开在本机
    try:
        import session
        policy = cfg.get("session_policy", "local_primary")
        if (policy == "local_primary"
                and session.in_remote_like()
                and not local_flag):
            # 带 --local 强制允许：independent 模式下核心用 local 事件拉起的 UI
            # 走这里时 policy=independent，不会进来；这里是防御性的兜底。
            import sys as _s
            _s.stderr.write("音频均衡器：本机优先模式下远程桌面不显示界面\n")
            return
    except Exception:
        pass
    if not ipc.acquire_mutex(ipc.MUTEX_UI, local=local_flag):
        _bring_existing_ui(local=local_flag)
        return
    # 默认 Qt 界面；TK_UI=1 退回旧的 Tk 界面（出问题时的应急开关）
    if os.environ.get("TK_UI", "") != "1":
        try:
            return _run_qt()
        except Exception:
            import traceback
            try:
                with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       "ui_qt_error.log"), "a",
                          encoding="utf-8") as fh:
                    fh.write("\n===== Qt 界面启动失败 =====\n")
                    fh.write(traceback.format_exc())
            except Exception:
                pass
            # Qt 起不来时不能让用户没界面：继续往下走 Tk 版
    theme.set_dpi_aware()

    import tkinter as tk
    from config import Config, app_dir
    from gui import AppWindow

    config = Config()
    engine = StatusEngine()
    muter = StatusMuter()
    guard = StatusGuard()
    cmds = queue.Queue()

    root = tk.Tk()
    # 打包后 icon.ico 在 PyInstaller 的 _MEIPASS 临时目录，不在 exe 旁边
    bases = []
    if getattr(sys, "frozen", False):
        bases.append(getattr(sys, "_MEIPASS", ""))
    bases.append(app_dir())
    bases.append(os.path.dirname(os.path.abspath(__file__)))
    for base in bases:
        if not base:
            continue
        ico = os.path.join(base, "icon.ico")
        if os.path.exists(ico):
            try:
                root.iconbitmap(default=ico)
                break
            except Exception:
                pass
    app = AppWindow(root, config, engine, muter, cmds, guard=guard)
    # UI 是按需进程：关掉窗口就真的退出 UI，核心进程继续在托盘里跑；
    # 点托盘「打开主界面」再拉起一个新的 UI 进程。
    root.protocol("WM_DELETE_WINDOW", app.quit)

    threading.Thread(target=_watch_status,
                     args=(engine, muter, guard, config, cmds), daemon=True).start()
    threading.Thread(target=_watch_events, args=(cmds, local_flag), daemon=True).start()
    try:
        root.mainloop()
    finally:
        try:
            config.save_now()
        except Exception:
            pass


if __name__ == "__main__":
    import diag
    diag.install_crash_hook("ui")
    run_ui()
