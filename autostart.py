"""开机自启管理。

v1.14.22 起程序必须管理员运行（exe 清单要求提权），普通 HKCU\\Run 键在登录时
会被 UAC 拦截，因此自启改为「登录时以最高权限运行」的 Windows 计划任务
（`schtasks /Create /XML`，任务名 `音频均衡器`，InteractiveToken +
HighestAvailable，登录即静默以管理员身份拉起，不弹 UAC）；开机时以
`--minimized` 启动：只跑核心进程、不开界面，不打扰用户。

旧的 HKCU\\Run 键（值名 `音频均衡器`）保留读取与清理兼容：检测到旧值开着会在
启动自愈时迁移成计划任务并删掉旧值；任务创建失败（非 Windows / 无权限源码
调试）时回退写旧的 Run 键。自启的真实状态以计划任务 / 注册表为准，不另存到
config.json。
"""
import getpass
import os
import shlex
import subprocess
import sys
import tempfile

APP_NAME = "音频均衡器"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
TASK_NAME = APP_NAME          # v1.14.22：管理员自启计划任务名（根目录 \音频均衡器）

_TASK_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>音频均衡器开机自启（管理员权限）</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>%(user)s</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>%(user)s</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>%(cmd)s</Command>
      <Arguments>%(args)s</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def _current_user() -> str:
    dom = os.environ.get("USERDOMAIN") or ""
    usr = os.environ.get("USERNAME") or ""
    if not usr:
        try:
            usr = getpass.getuser()
        except Exception:
            usr = ""
    return ("%s\\%s" % (dom, usr)) if (dom and usr) else usr


def _xml_escape(text: str) -> str:
    return (str(text or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def task_xml(exe: str, args: str, user: str = "") -> str:
    """生成「登录时以最高权限运行」的计划任务定义 XML（纯函数，便于测试）。"""
    return _TASK_XML % {"user": _xml_escape(user or _current_user()),
                        "cmd": _xml_escape(exe), "args": _xml_escape(args)}


def _run_schtasks(args) -> tuple:
    """执行 schtasks，返回 (退出码, 输出文本)。测试可替换本函数。"""
    try:
        proc = subprocess.run(["schtasks"] + [str(a) for a in args],
                              capture_output=True, timeout=20)
    except Exception as e:
        return -1, str(e)
    raw = (proc.stdout or b"") + b"\n" + (proc.stderr or b"")
    text = ""
    if raw:
        for enc in ("mbcs", "gbk", "utf-8"):
            try:
                text = raw.decode(enc)
                break
            except Exception:
                continue
        if not text:
            text = raw.decode("utf-8", "replace")
    return int(proc.returncode), text


def _task_exists() -> bool:
    if os.name != "nt":
        return False
    rc, _out = _run_schtasks(["/Query", "/TN", TASK_NAME])
    return rc == 0


def _task_text() -> str:
    """现有计划任务的定义文本（XML）；不存在 / 失败返回空串。"""
    if os.name != "nt":
        return ""
    rc, out = _run_schtasks(["/Query", "/TN", TASK_NAME, "/XML"])
    return out if rc == 0 else ""


def _create_task() -> bool:
    """创建 / 覆盖「登录时以管理员权限启动」的计划任务。"""
    if os.name != "nt":
        return False
    exe, args = _launch_parts()
    xml = task_xml(exe, args)
    tmp = ""
    try:
        fd, tmp = tempfile.mkstemp(prefix="ab_autostart_", suffix=".xml")
        with os.fdopen(fd, "w", encoding="utf-16") as f:
            f.write(xml)
        rc, _out = _run_schtasks(
            ["/Create", "/TN", TASK_NAME, "/XML", tmp, "/F"])
        return rc == 0
    except Exception:
        return False
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _delete_task() -> bool:
    if os.name != "nt":
        return True
    if not _task_exists():
        return True
    rc, _out = _run_schtasks(["/Delete", "/TN", TASK_NAME, "/F"])
    return rc == 0


def _launch_parts():
    """自启要执行的 (程序, 参数行)：打包版 exe --minimized；源码版 pythonw main.py --minimized。"""
    flag = "--minimized"
    if getattr(sys, "frozen", False):
        return os.path.abspath(sys.executable), flag
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    runner = pyw if os.path.exists(pyw) else sys.executable
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py")
    return runner, ('"%s" %s' % (script, flag)).strip()


def exe_command():
    """自启启动命令行（打包版 `"exe" --minimized`，源码版 pythonw main.py --minimized）。"""
    exe, args = _launch_parts()
    return ('"%s" %s' % (exe, args)).strip()


def _command_target(value):
    """从 Run 键值里取出被启动的程序路径；解析不出来返回空串。"""
    s = str(value or "").strip()
    if not s:
        return ""
    try:
        parts = shlex.split(s, posix=False)
    except ValueError:
        parts = s.split()
    if not parts:
        return ""
    return str(parts[0]).strip('"').strip("'")


def _get_run_value():
    """读取旧 HKCU Run 键里的原始命令；不存在 / 失败返回空串。"""
    try:
        import winreg
    except Exception:
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            value, _ = winreg.QueryValueEx(k, APP_NAME)
        return str(value or "")
    except Exception:
        return ""


def _current_run_value():
    """旧 Run 键里的有效命令；绝对路径 + 文件已不存在按「关」处理。"""
    raw = _get_run_value()
    if not raw:
        return ""
    target = _command_target(raw)
    if target and os.path.isabs(target) and not os.path.exists(target):
        return ""
    return raw


def _delete_run_value() -> bool:
    try:
        import winreg
    except Exception:
        return True
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, APP_NAME)
        return True
    except FileNotFoundError:
        return True
    except Exception:
        return False


def _set_run_value() -> bool:
    try:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, exe_command())
        return True
    except Exception:
        return False


def is_enabled():
    """开机自启是否开启：优先看管理员计划任务，兼容旧 HKCU Run 键。"""
    if _task_exists():
        return True
    return bool(_current_run_value())


def repair():
    """便携自愈 + 旧自启迁移（核心进程启动时调用一次）。

    - 管理员计划任务存在但指向旧路径（程序被搬走）→ 用当前路径重建任务；
      同时清掉可能残留的旧 Run 键（避免登录时重复启动 / UAC 弹窗）；
    - 只有旧 HKCU Run 键且开着 → 迁移成管理员计划任务并删旧值；建任务失败
      再按旧逻辑把 Run 键路径改写为当前路径；
    - 自启本来没开 → 返回 False，不做任何事。
    """
    if _task_exists():
        out = _task_text()
        exe, _args = _launch_parts()
        if out and os.path.normcase(os.path.abspath(exe)) not in os.path.normcase(out):
            changed = _create_task()
            if changed:
                _delete_run_value()
            return changed
        if _current_run_value():
            _delete_run_value()
        return False
    raw = _get_run_value()
    if not raw:
        return False                                  # 自启本来就没开
    # 旧自启开着：优先迁移成管理员计划任务（否则 exe 清单提权会在登录时被 UAC 拦）
    if _create_task():
        _delete_run_value()
        return True
    # 迁移失败（非 Windows / 无权限源码调试）→ 按旧逻辑修 Run 键路径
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
    try:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, exe_command())
        return True
    except Exception:
        return False


def set_enabled(on):
    """开启 / 关闭开机自启：开启时建管理员计划任务并删旧 Run 键（失败回退旧 Run 键）；
    关闭时删计划任务与旧 Run 键（任一不存在都算成功）。"""
    if not on:
        ok_task = _delete_task()
        ok_run = _delete_run_value()
        return bool(ok_task and ok_run)
    if _create_task():
        _delete_run_value()
        return True
    return _set_run_value()
