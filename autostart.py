"""开机自启管理（HKCU\\Run，不需要管理员权限）。

开机时以 --minimized 启动：只跑核心进程、不开界面，不打扰用户。
自启的真实状态以注册表为准（可能被用户手动改过），不另存到 config.json。
"""
import os
import sys

APP_NAME = "音频均衡器"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def exe_command():
    """返回写进注册表的启动命令。"""
    if getattr(sys, "frozen", False):
        # 打包后：exe 路径 + --minimized
        return '"%s" --minimized' % os.path.abspath(sys.executable)
    # 源码模式：pythonw 无窗口启动 main.py
    pyw = sys.executable.replace("python.exe", "pythonw.exe")
    main = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")
    return '"%s" "%s" --minimized' % (pyw, main)


def is_enabled():
    """真实状态以注册表为准；指向不存在路径的旧条目按「关」处理（搬走自愈前）。"""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            value, _ = winreg.QueryValueEx(k, APP_NAME)
            raw = str(value or "")
            target = _command_target(raw)
            # 绝对路径 + 文件已不存在 = 程序被搬走/删除，条目已失效
            if target and os.path.isabs(target) and not os.path.exists(target):
                return False
            return bool(raw)
    except Exception:
        return False


def _command_target(value):
    """从 Run 键值里取出被启动的程序路径；解析不出来返回空串。"""
    s = str(value or "").strip()
    if not s:
        return ""
    try:
        import shlex
        parts = shlex.split(s, posix=False)
    except ValueError:
        parts = s.split()
    if not parts:
        return ""
    return str(parts[0]).strip('"').strip("'")


def repair():
    """便携自愈：程序移动后把 Run 键里的旧路径改写为当前路径。

    核心进程启动时调用一次。返回 True 表示做了改写。
    """
    try:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
                value, _ = winreg.QueryValueEx(k, APP_NAME)
        except FileNotFoundError:
            return False                                  # 自启本来就没开
        raw = str(value or "")
        target = _command_target(raw)
        if not target:
            return False
        cur = os.path.abspath(sys.executable) if getattr(sys, "frozen", False) \
            else os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")
        # 路径没变才不写：命令里已含当前程序自身路径（exe/main.py）就不动。
        # 源码模式下第一个 token 是 pythonw.exe，和 main.py 永远不相等，
        # 用 token 相等判断会漏判，导致每次启动都重写一遍注册表。
        if os.path.normcase(cur) in os.path.normcase(raw):
            return False
        low = os.path.normcase(str(raw))
        if "音频均衡器" not in low and "main.py" not in low:
            return False
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, exe_command())
        return True
    except Exception:
        return False


def set_enabled(on):
    try:
        import winreg
        if not on:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                    winreg.KEY_SET_VALUE) as k:
                    winreg.DeleteValue(k, APP_NAME)
            except FileNotFoundError:
                pass
            return True
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, exe_command())
        return True
    except Exception:
        return False
