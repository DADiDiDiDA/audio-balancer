# -*- coding: utf-8 -*-
"""v1.14.22 专项回归：必须管理员运行 + 自启改管理员计划任务 + 错误处理完善。

运行：python verify_admin_v11422.py
"""
import atexit
import ctypes
import inspect
import os
import shutil
import sys
import tempfile
import threading
import types

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

TMP = tempfile.mkdtemp(prefix="ab_v11422_")
atexit.register(lambda: shutil.rmtree(TMP, ignore_errors=True))

import config as ab_config
ab_config.config_dir = lambda: TMP

import autostart
import diag
import main as main_mod

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL: %s %s" % (name, detail))


print("== 一、必须管理员运行 ==")
spec_src = open(os.path.join(HERE, "音频均衡器.spec"), encoding="utf-8").read()
check("spec 启用 uac_admin=True", "uac_admin=True" in spec_src)
check("diag.is_admin 当前为管理员", diag.is_admin() is True)

orig_argv, orig_exe = list(sys.argv), sys.executable
has_frozen = hasattr(sys, "frozen")
orig_frozen = getattr(sys, "frozen", None)
try:
    sys.argv = ["main.py", "--minimized"]
    exe, params = diag.elevation_command()
    check("源码提权命令：python + main.py + 原参数",
          os.path.normcase(exe) == os.path.normcase(os.path.abspath(orig_exe))
          and "main.py" in params and "--minimized" in params, (exe, params))
    exe2, params2 = diag.elevation_command(["--ui", "a b"])
    check("参数带空格正确加引号", '"a b"' in params2 and "--ui" in params2, params2)
    sys.frozen = True
    sys.executable = r"C:\fake\音频均衡器.exe"
    exe3, params3 = diag.elevation_command(["--ui"])
    check("打包版提权命令：exe + 原参数",
          exe3 == r"C:\fake\音频均衡器.exe" and params3 == "--ui", (exe3, params3))
finally:
    sys.argv, sys.executable = orig_argv, orig_exe
    if has_frozen:
        sys.frozen = orig_frozen
    elif hasattr(sys, "frozen"):
        del sys.frozen

shell32 = ctypes.windll.shell32
orig_sew = shell32.ShellExecuteW
try:
    shell32.ShellExecuteW = lambda *a: 5
    ok, err = diag.relaunch_as_admin([])
    check("ShellExecuteW 返回 5 → 用户取消 UAC", ok is False and "取消" in err, (ok, err))
    shell32.ShellExecuteW = lambda *a: 42
    ok, err = diag.relaunch_as_admin([])
    check("ShellExecuteW 返回 >32 → 提权成功", ok is True and err == "", (ok, err))
finally:
    shell32.ShellExecuteW = orig_sew

orig_admin, orig_relaunch, orig_box = diag.is_admin, diag.relaunch_as_admin, main_mod._show_error_box
boxes, relaunches = [], []
try:
    main_mod._show_error_box = lambda text, title="": boxes.append(str(text))
    sys.argv = ["main.py", "--minimized"]
    check("已是管理员 → _ensure_admin 返回 None", main_mod._ensure_admin() is None)

    diag.is_admin = lambda: False
    diag.relaunch_as_admin = lambda args=None: (relaunches.append(list(args or [])),
                                                (True, ""))[1]
    rc = main_mod._ensure_admin()
    check("未提权 → 拉起管理员实例并退出（0）", rc == 0
          and relaunches and relaunches[-1] == ["--minimized", main_mod.ELEVATE_RETRY_ARG],
          (rc, relaunches))

    sys.argv = ["main.py", "--ui", main_mod.ELEVATE_RETRY_ARG]
    relaunches.clear()
    rc = main_mod._ensure_admin()
    check("二次仍未提权 → 退出码 5 且不再重启",
          rc == 5 and not relaunches and boxes and "管理员" in boxes[-1], (rc, boxes))
    check("防循环标记已从 argv 移除", main_mod.ELEVATE_RETRY_ARG not in sys.argv, sys.argv)

    sys.argv = ["main.py"]
    diag.relaunch_as_admin = lambda args=None: (False, "用户取消了 UAC 提权")
    rc = main_mod._ensure_admin()
    check("提权失败 → 退出码 5、弹窗含原因",
          rc == 5 and boxes and "自动请求管理员权限失败" in boxes[-1]
          and "用户取消了 UAC 提权" in boxes[-1], (rc, boxes[-1:]))
finally:
    diag.is_admin, diag.relaunch_as_admin = orig_admin, orig_relaunch
    main_mod._show_error_box = orig_box
    sys.argv = orig_argv

msrc = inspect.getsource(main_mod.main)
check("main() 最前强制管理员提权",
      "_ensure_admin()" in msrc
      and msrc.find("_ensure_admin()") < msrc.find("theme.set_dpi_aware()"), msrc[:200])
check("main() 安装线程 crash 钩子", 'diag.install_thread_hooks("core")' in msrc)
tail_src = open(os.path.join(HERE, "main.py"), encoding="utf-8").read()
tail = tail_src[tail_src.rfind('if __name__ == "__main__":'):]
check("顶层入口写 crash.log 并弹窗兜底",
      "write_crash_text" in tail and "_show_error_box" in tail and "sys.exit(1)" in tail,
      tail[:200])

print("== 二、自启改管理员计划任务 ==")
check("任务名与旧 Run 值名一致（音频均衡器）",
      autostart.TASK_NAME == "音频均衡器" and autostart.APP_NAME == "音频均衡器")
xml = autostart.task_xml(r"C:\AB\音频均衡器.exe", "--minimized", user="PC\\u")
check("任务 XML：最高权限 + 登录触发 + 交互令牌",
      "<RunLevel>HighestAvailable</RunLevel>" in xml
      and "<LogonTrigger>" in xml and "<LogonType>InteractiveToken</LogonType>" in xml
      and "<UserId>PC\\u</UserId>" in xml, xml[:400])
check("任务 XML：命令与参数 --minimized",
      "<Command>C:\\AB\\音频均衡器.exe</Command>" in xml
      and "<Arguments>--minimized</Arguments>" in xml)
check("任务 XML：特殊字符转义",
      "C:\\a&amp;b&lt;c&gt;.exe" in autostart.task_xml("C:\\a&b<c>.exe", "", "u"))
check("任务执行时限不限", "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>" in xml)

saved_exe = sys.executable
try:
    sys.frozen = True
    sys.executable = r"C:\AB\音频均衡器.exe"
    cmd_f = autostart.exe_command()
finally:
    if hasattr(sys, "frozen"):
        del sys.frozen
    sys.executable = saved_exe
check("打包版自启命令格式不变（--minimized）",
      cmd_f == r'"C:\AB\音频均衡器.exe" --minimized', cmd_f)
check("源码版自启命令含 main.py 与 --minimized",
      "main.py" in autostart.exe_command() and autostart.exe_command().endswith("--minimized"),
      autostart.exe_command())

st = {"task": None, "run": "", "set_run": 0, "fail_create": False}
orig_sch, orig_gv = autostart._run_schtasks, autostart._get_run_value
orig_dr, orig_sr, orig_lp = (autostart._delete_run_value, autostart._set_run_value,
                             autostart._launch_parts)
try:
    def _fake_sch(args):
        a = list(args)
        if a[:1] == ["/Query"] and "/XML" in a:
            return (0, st["task"]) if st["task"] else (1, "not found")
        if a[:1] == ["/Query"]:
            return (0, "ok") if st["task"] else (1, "not found")
        if a[:1] == ["/Create"]:
            if st["fail_create"]:
                return 1, "拒绝访问"
            p = a[a.index("/XML") + 1]
            with open(p, "r", encoding="utf-16") as f:
                st["task"] = f.read()
            return 0, "成功"
        if a[:1] == ["/Delete"]:
            if st["task"] is None:
                return 1, "not found"
            st["task"] = None
            return 0, "成功"
        return 1, "?"

    autostart._run_schtasks = _fake_sch
    autostart._get_run_value = lambda: st["run"]
    autostart._delete_run_value = lambda: (st.update({"run": ""}) or True)
    autostart._set_run_value = lambda: (st.update(
        {"run": autostart.exe_command(), "set_run": st["set_run"] + 1}) or True)
    autostart._launch_parts = lambda: (r"C:\AB\音频均衡器.exe", "--minimized")

    check("初始未开启", autostart.is_enabled() is False)
    ok = autostart.set_enabled(True)
    check("set_enabled(True) 建计划任务并删旧 Run 值",
          ok is True and st["task"] and "HighestAvailable" in st["task"]
          and r"<Command>C:\AB\音频均衡器.exe</Command>" in st["task"]
          and st["run"] == "" and st["set_run"] == 0, (ok, st["set_run"]))
    check("is_enabled 读到计划任务", autostart.is_enabled() is True)
    ok = autostart.set_enabled(False)
    check("set_enabled(False) 同时删任务与旧 Run 值",
          ok is True and st["task"] is None and autostart.is_enabled() is False)

    st["fail_create"] = True
    ok = autostart.set_enabled(True)
    check("建任务失败回退旧 HKCU Run 键",
          ok is True and st["task"] is None and st["set_run"] == 1
          and "音频均衡器.exe" in st["run"], (ok, st))
    st.update(fail_create=False, task=None, run="", set_run=0)

    st["run"] = r'"C:\old\音频均衡器.exe" --minimized'
    changed = autostart.repair()
    check("repair 把旧 Run 自启迁移为管理员计划任务",
          changed is True and st["task"] and st["run"] == ""
          and r"<Command>C:\AB\音频均衡器.exe</Command>" in st["task"],
          (changed, st["run"]))
    st["task"] = st["task"].replace(r"C:\AB\音频均衡器.exe", r"C:\moved\音频均衡器.exe")
    changed = autostart.repair()
    check("repair 任务指向旧路径 → 重建",
          changed is True and r"<Command>C:\AB\音频均衡器.exe</Command>" in st["task"])
    check("repair 路径正确时不改动", autostart.repair() is False)
    st.update(task=None, run="")
    check("repair 自启关闭时不创建任务",
          autostart.repair() is False and st["task"] is None)
finally:
    autostart._run_schtasks = orig_sch
    autostart._get_run_value = orig_gv
    autostart._delete_run_value = orig_dr
    autostart._set_run_value = orig_sr
    autostart._launch_parts = orig_lp

print("== 三、crash.log 与线程钩子 ==")
crash_p = os.path.join(TMP, "crash.log")


def crash_text():
    try:
        with open(crash_p, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


try:
    os.remove(crash_p)
except OSError:
    pass
diag.write_crash_text("AB-HELLO", "boom-text", "core")
check("write_crash_text 写 crash.log（含标签/组件）",
      "AB-HELLO" in crash_text() and "boom-text" in crash_text() and "core" in crash_text())

orig_te, orig_uh = threading.excepthook, sys.unraisablehook
try:
    if hasattr(sys, "_diag_thread_hooks"):
        del sys._diag_thread_hooks
    diag.install_thread_hooks("core")
    check("install_thread_hooks 挂线程与 unraisable 钩子",
          threading.excepthook is not orig_te and sys.unraisablehook is not orig_uh)
    before = len(crash_text())
    fake_args = types.SimpleNamespace(
        exc_type=ValueError, exc_value=ValueError("ab-thread-boom"), exc_traceback=None,
        thread=types.SimpleNamespace(name="AB-T1"))
    try:
        threading.excepthook(fake_args)
    except Exception:
        pass
    txt = crash_text()[before:]
    check("线程异常写 crash.log（含线程名）",
          "后台线程 AB-T1 未捕获异常" in txt and "ab-thread-boom" in txt, txt[-200:])

    before = len(crash_text())
    try:
        sys.unraisablehook(types.SimpleNamespace(
            exc_type=RuntimeError, exc_value=RuntimeError("ab-del-boom"),
            exc_traceback=None, object=object()))
    except Exception:
        pass
    txt = crash_text()[before:]
    check("unraisable 异常写 crash.log",
          "unraisable 异常" in txt and "ab-del-boom" in txt, txt[-200:])
finally:
    threading.excepthook, sys.unraisablehook = orig_te, orig_uh

print("结果：%d 通过 / %d 失败" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
