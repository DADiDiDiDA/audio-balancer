"""核心进程与 UI 进程之间的轻量 IPC。

约定：
  * 状态：核心进程每 ~0.2s 原子写一份 JSON，UI 进程只读；
  * 配置：两边都指向同一个 config.json，核心进程监视 mtime 自动重载；
  * 事件：Windows 命名事件，用来「唤出 UI」「通知 UI 退出」。
  不用网络端口，不用管理员权限。
"""
import ctypes
import json
import os
import tempfile

import config as _config
from config import config_dir

# 状态文件必须和配置放同一个目录：配置在便携目录时它就在 exe 旁边，
# 配置回落到 %APPDATA% 时它也跟着过去。
# 早先这里用的是 app_dir()（exe 所在目录）：程序放进 Program Files 或任何
# 只读位置时，两个进程都写不进状态文件 —— 界面读不到状态 → 12 秒宽限期
# 一到就按「核心已退出」自己关掉，用户看到的是「界面一打开就没了」。
STATUS_NAME = ".audiobalancer_status.json"
# 兼容旧引用（固定路径）；实际读写一律走 status_path()：
# independent 模式下非本机会话用它自己的 .sessionN 文件（v1.12.0 会话隔离）。
STATUS_PATH = os.path.join(config_dir(), STATUS_NAME)
_DEFAULT_STATUS_PATH = STATUS_PATH


def status_path():
    """当前会话应读写的状态文件路径（会话隔离见 config.scoped_artifact_path）。

    STATUS_PATH 被外部显式改写过（测试 / 特殊场景）时优先用它，保持旧用法兼容。
    """
    if STATUS_PATH != _DEFAULT_STATUS_PATH:
        return STATUS_PATH
    try:
        return _config.scoped_artifact_path(STATUS_NAME)
    except Exception:
        return STATUS_PATH

# 用 Global\ 而非 Local\：Local 内核对象按会话隔离，远程桌面会另开一个会话，
# 导致每个会话各起一个核心进程、抢同一个 CABLE 设备（表现：报「找不到 CABLE」
# 但声音又正常，日志里出现两套心跳）。Global 让整机只有一个实例。
# 例外：independent 模式下故意用会话级锁（Local\）——本机与远程桌面各自独立
# 跑一套，互相看不到、也不抢设备（这是用户显式选择的「两边独立」语义）。
NS = "Global\\"

# 互斥量/事件名到作用域的映射：默认整机一把（local_primary 需要它来保证
# 「远程桌面抢不到锁」）；independent 模式把它们换成会话级。
MUTEX_CORE = NS + "AudioBalancer_v2"
MUTEX_UI = NS + "AudioBalancer_UI_v2"
EV_SHOW_UI = NS + "AudioBalancer_ShowUI_v2"
EV_UI_SHOW = NS + "AudioBalancer_UIShow_v2"
EV_UI_QUIT = NS + "AudioBalancer_UIQuit_v2"
# 界面点「重新扫描」→ 让核心立刻重新枚举一次音频设备（否则最多要等 4 秒）
EV_RESCAN = NS + "AudioBalancer_Rescan_v2"
# 界面换了输入/输出设备（或缓冲）→ 让核心立刻重建音频链路。
# 为什么不只靠 mtime：核心可能正好在自己写配置（脏键期间 load() 会跳过该键），
# 或两次写的 mtime 落在同一时间片里 —— 那种情况下用户等半天声音还在旧设备上。
EV_RELOAD = NS + "AudioBalancer_Reload_v2"
# 界面改了「输出设备音量」（设置页滑块）→ 让核心立刻把当前输出端点的系统
# 音量设为新的 output_volume，不重建音频链路（不打断正在播放的声音）。
EV_OUT_VOL = NS + "AudioBalancer_OutVol_v2"

ERROR_ALREADY_EXISTS = 183
ERROR_ACCESS_DENIED = 5
EVENT_MODIFY_STATE = 0x0002

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
# 64 位下 HWND/HANDLE 是指针，默认 c_int 会截断导致句柄失效
kernel32.CreateMutexW.restype = ctypes.c_void_p
kernel32.CreateEventW.restype = ctypes.c_void_p
kernel32.OpenEventW.restype = ctypes.c_void_p


def _resolve_name(name, local=False):
    """按需把 Global\\ 对象解析成会话级（Local\\）。

    local=False（默认，整机一把）：原样返回；
    local=True（independent 模式）：凡是已知的全局对象名一律换成 Local\\，
    这样本机与远程桌面各自独立，互不干扰。未知名字（其它模块自定义的事件）
    也按同样规则换，保证「同一份名字在两种模式下语义一致」。
    """
    if local and name.startswith(NS):
        return "Local\\" + name[len(NS):]
    return name


def acquire_mutex(name, local=False):
    """返回是否第一个实例。默认 Global（整机唯一）；local=True 时按会话隔离。

    ALREADY_EXISTS 时必须 CloseHandle 掉刚拿到的句柄：留着会把「别人手里的
    命名对象」引用在本进程上 —— 旧实例被强杀后内核清理 dying process 的句柄
    表有毫秒~秒级延迟，若我们泄漏一个句柄，对象会一直存活到本进程退出，
    重试抢锁永远失败（v1.13.0 握手实测踩过）。"""
    name = _resolve_name(name, local)
    ctypes.set_last_error(0)
    h = kernel32.CreateMutexW(None, False, name)
    err = ctypes.get_last_error()
    if err == ERROR_ALREADY_EXISTS:
        if h:
            kernel32.CloseHandle(h)
        return False
    if err == ERROR_ACCESS_DENIED and name.startswith(NS):
        ctypes.set_last_error(0)
        h = kernel32.CreateMutexW(None, False, "Local\\" + name[len(NS):])
        err = ctypes.get_last_error()
        if err == ERROR_ALREADY_EXISTS:
            if h:
                kernel32.CloseHandle(h)
            return False
    return h is not None and err != ERROR_ACCESS_DENIED


def create_event(name, local=False):
    name = _resolve_name(name, local)
    h = kernel32.CreateEventW(None, False, False, name)
    if not h and name.startswith(NS):
        # Global 事件无权限时回退 Local（同会话内仍可用）
        h = kernel32.CreateEventW(None, False, False, "Local\\" + name[len(NS):])
    return h


def set_event(name, local=False):
    name = _resolve_name(name, local)
    h = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, name)
    if not h and name.startswith(NS):
        h = kernel32.OpenEventW(EVENT_MODIFY_STATE, False,
                                "Local\\" + name[len(NS):])
    if h:
        kernel32.SetEvent.argtypes = [ctypes.c_void_p]
        kernel32.SetEvent(h)
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle(h)
        return True
    return False


def write_status(data):
    tmp = None
    try:
        path = status_path()
        folder = os.path.dirname(path) or "."
        fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
        tmp = None
        return True
    except Exception:
        return False
    finally:
        # os.replace 偶发失败（目标文件正被读）会留下 .tmp，跑久了堆一地
        if tmp:
            try:
                os.unlink(tmp)
            except Exception:
                pass


def read_status(path=None):
    try:
        with open(path or status_path(), "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return {}


def status_age(path=None):
    try:
        return abs(__import__("time").time() - os.path.getmtime(path or status_path()))
    except Exception:
        return 1e9
