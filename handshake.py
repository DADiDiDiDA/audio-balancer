# 版本握手与实例接管（v1.13.0，修复 H1「升级共存」缺陷）。
#
# 背景：升级/重装时新实例要启动，但旧版核心可能还活着（最典型：旧核心在
# 远程桌面会话里持有 Global 互斥量）。旧版核心听不懂新事件、状态文件里也
# 可能没有版本字段 —— 唯一跨版本可靠的识别手段是：
#   1) 按进程名枚举同目录外的同名进程（音频均衡器.exe）；
#   2) 读对方 exe 的文件版本资源（VS_FIXEDFILEINFO，不需要对方配合）；
#   3) 读对方命令行区分核心与界面（--ui，PEB 直读，不依赖 wmic）。
# 决策规则（详见 decide()）：
#   independent + 跨会话        → 不管（独立模式本就允许多实例）
#   对方版本更新（降级场景）    → 唤醒对方界面后自己退出，绝不杀更新版
#   对方同版本                  → 不杀（快速双击只会唤醒界面）
#   对方更旧/无版本字段         → 接管：优雅退出请求 → 超时 → 强杀
#   跨会话 + 本机优先(local_primary) → 接管（会话策略语义：本机必须独占）
# 杀掉旧核心后统一置 EV_UI_QUIT，把各处遗留的旧界面也请出去 —— 否则又出现
# 「界面开在远程桌面、本机什么都看不到」。
#
# 优雅退出：本版本核心启动时创建 Global\\AudioBalancer_Exit_v3_<pid> 事件，
# 监听线程收到后走正常退出路径（muter/boost 还原、状态落盘）。旧版本没有
# 这个事件 —— 对「无事件」的目标直接走强杀，强杀后的会话静音由账本
# （mute_state.json / boost_mute_state.json）在新核心启动时还原。
import ctypes
import ctypes.wintypes as wt
import os
import time

from ipc import NS, EV_UI_QUIT

PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
SYNCHRONIZE = 0x00200000
WAIT_TIMEOUT = 0x00000102
ERROR_ACCESS_DENIED = 5

GRACEFUL_WAIT_S = 6.0     # 等优雅退出的最长时间（本版本核心 0.3s 内就会响应）
FORCE_KILL_WAIT_S = 3.0   # 强杀后等进程真正消失的时间
NO_LISTENER_WAIT_S = 1.0  # 旧版本没有退出事件，象征性等一下再强杀

k32 = ctypes.windll.kernel32
ntdll = ctypes.windll.ntdll
ver_dll = ctypes.windll.version

# 64 位下 HANDLE 是指针：默认 restype=c_int 会截断/符号扩展句柄，
# 导致 OpenProcess 拿到的句柄间歇性失效（WaitForSingleObject 立刻
# WAIT_FAILED → 优雅等待被当成「没等到」直接强杀）。全部显式声明。
k32.OpenProcess.restype = ctypes.c_void_p
k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
k32.WaitForSingleObject.restype = wt.DWORD
k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wt.DWORD]
k32.CloseHandle.argtypes = [ctypes.c_void_p]
k32.TerminateProcess.argtypes = [ctypes.c_void_p, wt.DWORD]
k32.OpenEventW.restype = ctypes.c_void_p
k32.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
k32.CreateEventW.restype = ctypes.c_void_p
k32.CreateEventW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR]
k32.SetEvent.argtypes = [ctypes.c_void_p]


# ---------------------------------------------------------------- 版本资源
def file_version(path):
    """读 exe 的 VS_FIXEDFILEINFO 版本（主.次.修.建）。没有版本资源返回 None。"""
    try:
        size = ver_dll.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return None
        data = ctypes.create_string_buffer(size)
        if not ver_dll.GetFileVersionInfoW(str(path), 0, size, data):
            return None
        ptr = ctypes.c_void_p()
        val_len = wt.UINT()
        if not ver_dll.VerQueryValueW(data, "\\", ctypes.byref(ptr),
                                      ctypes.byref(val_len)) or not ptr.value:
            return None
        # VS_FIXEDFILEINFO：dwSignature(4) dwStrucVersion(4) dwFileVersionMS(4)
        #                  dwFileVersionLS(4) ...（我们只需要前 16 字节里的 MS/LS）
        raw = ctypes.string_at(ptr.value, 16)
        ms = int.from_bytes(raw[8:12], "little")
        ls = int.from_bytes(raw[12:16], "little")
        return (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)
    except Exception:
        return None


def parse_version(text):
    """'1.13.0' -> (1,13,0,0)。解析失败返回 None。"""
    try:
        parts = [int(x) for x in str(text).strip().split(".")]
    except Exception:
        return None
    if not parts or any(p < 0 for p in parts):
        return None
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts[:4])


def _cmp(a, b):
    """比较版本元组：-1 旧 / 0 同 / 1 新。"""
    return (a > b) - (a < b)


# ---------------------------------------------------------------- 进程枚举
class _PEB:
    pass


def _cmdline(pid):
    """读进程命令行（PEB → ProcessParameters → CommandLine）。
    失败（权限/时序）返回 None。调用方必须把 None 当「未知」处理。"""
    h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not h:
        return None
    try:
        class PBI(ctypes.Structure):
            _fields_ = [("Reserved1", ctypes.c_void_p),
                        ("PebBaseAddress", ctypes.c_void_p),
                        ("Reserved2", ctypes.c_void_p * 2),
                        ("UniqueProcessId", ctypes.c_void_p),
                        ("Reserved3", ctypes.c_void_p)]
        pbi = PBI()
        if ntdll.NtQueryInformationProcess(h, 0, ctypes.byref(pbi),
                                           ctypes.sizeof(pbi), None) != 0:
            return None
        if not pbi.PebBaseAddress:
            return None

        def read_remote(addr, size):
            buf = ctypes.create_string_buffer(size)
            got = ctypes.c_size_t()
            if not k32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, size,
                                         ctypes.byref(got)):
                return None
            return buf.raw[:got.value]

        # PEB x64：ProcessParameters 在偏移 0x20
        raw = read_remote(pbi.PebBaseAddress + 0x20, 8)
        if not raw or len(raw) < 8:
            return None
        params = int.from_bytes(raw, "little")
        if not params:
            return None
        # RTL_USER_PROCESS_PARAMETERS x64：CommandLine (UNICODE_STRING) 在 0x70
        us = read_remote(params + 0x70, 16)
        if not us or len(us) < 16:
            return None
        length = int.from_bytes(us[0:2], "little")
        buf_ptr = int.from_bytes(us[8:16], "little")
        if not length or length > 4096 or not buf_ptr:
            return None
        raw = read_remote(buf_ptr, length)
        if not raw:
            return None
        return raw.decode("utf-16-le", "ignore")
    except Exception:
        return None
    finally:
        k32.CloseHandle(h)


def exe_path_of(pid):
    """QueryFullProcessImageNameW：拿进程 exe 的完整路径。失败返回 None。"""
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        size = wt.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return None
        return buf.value
    except Exception:
        return None
    finally:
        k32.CloseHandle(h)


def session_id_of(pid):
    try:
        sid = wt.DWORD()
        if k32.ProcessIdToSessionId(pid, ctypes.byref(sid)):
            return sid.value
    except Exception:
        pass
    return None


def enumerate_peers(own_pid, exe_name):
    """列出除自己之外的所有同名 exe 进程。
    返回 [{pid, session, path, is_ui, version}]；version 为 None 表示无版本资源。"""
    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wt.DWORD),
                    ("cntUsage", wt.DWORD),
                    ("th32ProcessID", wt.DWORD),
                    ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                    ("th32ModuleID", wt.DWORD),
                    ("cntThreads", wt.DWORD),
                    ("th32ParentProcessID", wt.DWORD),
                    ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wt.DWORD),
                    ("szExeFile", wt.WCHAR * 260)]
    peers = []
    TH32CS_SNAPPROCESS = 0x2
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == 0xFFFFFFFFFFFFFFFF:
        return peers
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            try:
                if (pe.th32ProcessID != own_pid
                        and pe.szExeFile.lower() == exe_name.lower()):
                    path = exe_path_of(pe.th32ProcessID) or ""
                    cl = _cmdline(pe.th32ProcessID)
                    peers.append({
                        "pid": pe.th32ProcessID,
                        "session": session_id_of(pe.th32ProcessID),
                        "path": path,
                        # 命令行读不出来时保守地当界面处理（宁可漏杀也不误杀；
                        # 漙杀的核心下次启动还会再被接管）
                        "is_ui": bool(cl) and "--ui" in cl,
                        "version": file_version(path) if path else None,
                    })
            except Exception:
                pass
            ok = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        k32.CloseHandle(snap)
    return peers


# ---------------------------------------------------------------- 退出/强杀
def exit_event_name(pid):
    # Global\\：跨会话接管请求（旧版本没有该事件 → OpenEvent 失败 → 走强杀）
    return NS + "AudioBalancer_Exit_v3_%d" % pid


def open_own_exit_event():
    """核心进程启动时创建自己的退出事件，返回 (句柄, 名字)。
    句柄供监听线程 WaitForSingleObject；旧版本没有这个事件，接管方
    OpenEventW 找不到名字就会直接走强杀。"""
    name = exit_event_name(os.getpid())
    h = k32.CreateEventW(None, False, False, name)
    return h, name


def request_graceful_exit(pid):
    """向目标发优雅退出请求。返回 True=事件已置位（对方会自己退），
    False=对方没有这个事件（旧版本，只能强杀）。"""
    name = exit_event_name(pid)
    EVENT_MODIFY_STATE = 2
    h = k32.OpenEventW(EVENT_MODIFY_STATE, False, name)
    if not h:
        return False
    try:
        return bool(k32.SetEvent(h))
    finally:
        k32.CloseHandle(h)


def wait_gone(pid, timeout):
    """等进程消失。轮询快照实现 —— 本机实测 WaitForSingleObject 对
    SYNCHRONIZE-only 句柄返回 WAIT_FAILED（仅 ALL_ACCESS 可等，构建怪癖），
    不能依赖句柄等待。返回 True=已退出。"""
    deadline = time.time() + max(0.0, timeout)
    while True:
        if _pid_alive_snapshot(pid) is False:
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.15)


def _pid_alive_snapshot(pid):
    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
                    ("th32ProcessID", wt.DWORD),
                    ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                    ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                    ("th32ParentProcessID", wt.DWORD),
                    ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    if not snap or snap == 0xFFFFFFFFFFFFFFFF:
        return True      # 查不了就当还活着（保守）
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.th32ProcessID == pid:
                return True
            ok = k32.Process32NextW(snap, ctypes.byref(pe))
        return False
    finally:
        k32.CloseHandle(snap)


def kill(pid):
    """强杀并等进程真正消失（快照轮询）。返回 "ok" / "denied" / "timeout"。"""
    h = k32.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not h:
        err = k32.GetLastError()
        return "ok" if _pid_alive_snapshot(pid) is False else \
            ("denied" if err == ERROR_ACCESS_DENIED else "denied")
    try:
        if not k32.TerminateProcess(h, 1):
            err = k32.GetLastError()
            if _pid_alive_snapshot(pid) is False:
                return "ok"
            return "denied" if err == ERROR_ACCESS_DENIED else "denied"
        if wait_gone(pid, FORCE_KILL_WAIT_S):
            return "ok"
        return "timeout"
    finally:
        k32.CloseHandle(h)


# ---------------------------------------------------------------- 决策与编排
def decide(peer, own_version, own_session, policy):
    """单个同类进程的处置决策。
    返回 (action, why)：
      skip     独立模式跨会话，各管各的
      kill_old 更旧/无版本字段 → 接管（优雅请求→超时→强杀）
      kill_any 跨会话 + 本机优先 → 接管（会话策略语义，同版本也算异常残留）
      wake     同版本 → 唤醒界面，不杀
      yield    对方更新（本会话） → 让位
    """
    if peer["session"] is not None and peer["session"] != own_session:
        if policy == "independent":
            return ("skip", "独立模式：跨会话实例互不干预")
        # local_primary：本机必须独占 —— 跨会话残留核心无论什么版本都要让位，
        # 否则又会出现「旧 RDP 核心持锁 / 双核心抢 CABLE」
        v = peer["version"]
        if v is not None and _cmp(v, own_version) > 0:
            return ("kill_any", "跨会话的更新版本残留（本机优先要求本机独占）")
        if v is not None and _cmp(v, own_version) == 0:
            return ("kill_any", "跨会话的同版本残留核心（本机优先要求本机独占）")
        return ("kill_old", "跨会话的旧版本/无版本字段残留")
    # 同会话
    v = peer["version"]
    if v is not None and _cmp(v, own_version) > 0:
        return ("yield", "运行中的是更新版本（降级启动让位）")
    if v is not None and _cmp(v, own_version) == 0:
        return ("wake", "同版本实例：只唤醒界面，绝不强杀")
    return ("kill_old", "同会话的旧版本/无版本字段实例")


def takeover(own_version, own_session, policy, exe_name, log,
             peers=None, grace=GRACEFUL_WAIT_S):
    """启动前的实例接管。返回 (action, killed)：
      action: "proceed" / "yield" / "abort"
      killed: 本轮是否真的结束过旧实例 —— 调用方据此决定抢锁失败时要不要
              重试（强杀后内核清理 dying process 的句柄表有毫秒~秒级延迟，
              立刻抢锁会撞上 ERROR_ALREADY_EXISTS 的假象）。
    yield：调用方应唤醒对方界面并退出；abort：存在杀不掉的实例，不要启动。"""
    if peers is None:
        peers = enumerate_peers(os.getpid(), exe_name)
    cores = [p for p in peers if not p["is_ui"]]
    uis = [p for p in peers if p["is_ui"]]
    killed = False
    yield_to = None

    for p in cores:
        action, why = decide(p, own_version, own_session, policy)
        pid = p["pid"]
        if action == "skip":
            log("握手：PID %d（会话 %s）%s —— %s"
                % (pid, p["session"], "跳过", why))
            continue
        if action == "yield":
            yield_to = p
            log("握手：PID %d 是更新版本（%s），本实例让位 —— %s"
                % (pid, ".".join(map(str, p["version"])), why))
            continue
        if action == "wake":
            log("握手：PID %d 同版本在运行 —— %s" % (pid, why))
            continue
        # kill_old / kill_any
        log("握手：接管 PID %d（会话 %s，版本 %s）—— %s"
            % (pid, p["session"],
               ".".join(map(str, p["version"])) if p["version"] else "无版本字段",
               why))
        if request_graceful_exit(pid):
            log("握手：已请求 PID %d 优雅退出，最多等 %.0f 秒" % (pid, grace))
            if wait_gone(pid, grace):
                log("握手：PID %d 已优雅退出" % pid)
                killed = True
                continue
            log("握手：PID %d %.0f 秒内未退出，转为强杀" % (pid, grace))
        else:
            log("握手：PID %d 是旧版本（无退出事件），%.0f 秒后强杀"
                % (pid, NO_LISTENER_WAIT_S))
            time.sleep(NO_LISTENER_WAIT_S)
        r = kill(pid)
        if r == "ok":
            log("握手：PID %d 已结束" % pid)
            killed = True
        else:
            log("握手：无法结束 PID %d（%s）—— 权限不足，本次启动放弃，"
                "避免出现双核心" % (pid, r))
            return "abort", killed

    if yield_to is not None and not killed:
        return "yield", killed

    # 接管成功：清掉各处遗留的旧界面（旧核心被强杀时来不及发 EV_UI_QUIT）。
    # 只在真的杀过核心时才广播 —— 同版本唤醒路径绝不能动现有界面，
    # 否则快速双击会变成「关掉再重开」。
    if killed:
        import ipc
        ipc.set_event(ipc.EV_UI_QUIT)
        if uis:
            log("握手：已广播界面退出事件（清理 %d 个遗留界面进程的事件监听）"
                % len(uis))
    return "proceed", killed
