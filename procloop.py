# -*- coding: utf-8 -*-
"""进程级音频回环（Windows Application Loopback）：只采指定进程树的音频。

均衡器主链采的是 CABLE 整条混音，没法「只放大某一个程序」。这里用 Win10
2004+（build 20348+）的 Application Loopback 按进程树单独采集：
  ActivateAudioInterfaceAsync(VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK, ...)
  + AUDIOCLIENT_ACTIVATION_PARAMS{PROCESS_LOOPBACK, pid}
再把目标程序的会话静音（SetMute）——它从 CABLE 主混音里消失，避免重复出声——
并把采到的副本乘上提升比例混回主链路，就得到「只给它 +50%」。

实测要点（本机 Win11 26100）：
  · 回环采到的信号受会话音量（ISimpleAudioVolume 主音量）线性影响；
    所以「挂机静音」等调过的音量会被如实反映。
  · 不受会话静音标志影响：SetMute(True) 之后照样采得到 —— 静音它只为去重。
  · 激活要在已 CoInitializeEx 的线程里做；回调在 MTA 线程调用。
失败（旧系统 / 激活失败 / 出错）只记 error 并放弃增强，绝不「静音了却没声音」。
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import sys
import threading
import time
import uuid
from collections import deque

import numpy as np

# 与 engine 相同：pycaw(comtypes) 在模块导入时就建立 COM 线程状态；
# 采集线程里再 CoInitializeEx(MTA) 就只是设置本线程，不会触发 comtypes
# 「首次导入时自己 CoInitializeEx」造成的 RPC_E_CHANGED_MODE。
try:
    from pycaw.api.audioclient import IAudioClient, WAVEFORMATEX  # noqa: F401
    from comtypes import GUID as _CGUID  # noqa: F401
except Exception:      # 非 Windows / 缺依赖：available() 会拒绝使用
    IAudioClient = WAVEFORMATEX = _CGUID = None

MIN_BUILD = 20348
_LOOPBACK_DEVICE = "VAD\\Process_Loopback"
_CAPTURE_IID = "{C8ADBD64-E71E-48A0-A4DE-185C395CD317}"   # IAudioCaptureClient
_IID_IAUDIOCLIENT = None
_MMDEVAPI = None
_ACT_KEEP = []        # 激活期间必须保活的 ctypes 回调/参数对象（见 _activate）
_MAX_KEEP = 256       # 硬上限：超了才丢最老的，防止长期运行无界增长
_KEEP_TTL = 120.0     # 回调完成后还要再抱这么久才允许回收（见 _prune_act_keep）


def _prune_act_keep():
    """回收保活对象 —— 只回收「回调完成且已过了很久」的条目。

    为什么不能一置位 done 就回收：done 只表示 IActivateAudioInterfaceCompleted
    回调里已经拿到 GetResult，**不代表 Windows 已经放下我们伪造的那套 COM
    handler**。ActivateAudioInterfaceAsync 之后系统还持着 handler/params 指针，
    稍后销毁时才调 Release（那正是我们提供的 release 桩）。条目一被回收，这些
    ctypes 对象就被 GC，系统再回头调就是访问已释放内存 —— 表现为进程直接
    段错误退出（实测：连续 3 轮启停采集器必崩，且崩在下一轮激活里，现场
    完全没有 Python 异常可抓）。

    所以这里改成「done 已置位 且 距创建超过 _KEEP_TTL」才回收，另外保留一份
    硬上限兜底（真到上限时说明连续激活了几百次，最早那些早已稳定，丢最老的）。
    每个条目只有几个小对象，几百条也就几十 KB。
    """
    now = time.monotonic()
    keep = []
    for ent in _ACT_KEEP:
        if len(ent) > 9 and ent[8].is_set() and now - ent[9] > _KEEP_TTL:
            continue          # 安全回收
        keep.append(ent)
    if len(keep) > _MAX_KEEP:
        keep = keep[-_MAX_KEEP:]
    if len(keep) != len(_ACT_KEEP):
        _ACT_KEEP[:] = keep
# 激活/采集相关的 COM 结构（与 audioclientactivationparams.h / audioclient.h 对齐）
class _ComObj(ctypes.Structure):
    _fields_ = [("vtbl", ctypes.c_void_p)]


class _ActParams(ctypes.Structure):
    # AUDIOCLIENT_ACTIVATION_PARAMS：4 字节类型 + (pid 4 + mode 4) = 12 字节
    _fields_ = [("ActivationType", ctypes.c_int),
                ("TargetProcessId", wt.DWORD),
                ("ProcessLoopbackMode", ctypes.c_int)]


class _Blob(ctypes.Structure):
    _fields_ = [("cbSize", wt.ULONG), ("pBlobData", ctypes.c_void_p)]


class _PropVariant(ctypes.Structure):
    _fields_ = [("vt", wt.WORD), ("wReserved1", wt.WORD), ("wReserved2", wt.WORD),
                ("wReserved3", wt.WORD), ("blob", _Blob)]


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


def _guid(s: str) -> _GUID:
    u = uuid.UUID(s)
    g = _GUID()
    g.Data1, g.Data2, g.Data3 = u.fields[0], u.fields[1], u.fields[2]
    for i, b in enumerate(u.bytes[8:]):
        g.Data4[i] = b
    return g


# COM 回调 / 虚表函数原型
_QI_T = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p,
                           ctypes.POINTER(ctypes.c_void_p))
_ADDREF_T = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
_RELEASE_T = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
_COMPLETED_T = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)
_GETRESULT_T = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p,
                                  ctypes.POINTER(ctypes.c_long),
                                  ctypes.POINTER(ctypes.c_void_p))
_GETBUF_T = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p,
                               ctypes.POINTER(ctypes.c_void_p),
                               ctypes.POINTER(ctypes.c_uint32),
                               ctypes.POINTER(ctypes.c_uint32),
                               ctypes.POINTER(ctypes.c_uint64),
                               ctypes.POINTER(ctypes.c_uint64))
_RELBUF_T = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_uint32)
_NEXTPKT_T = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32))


def _mmdevapi():
    global _MMDEVAPI
    if _MMDEVAPI is None:
        lib = ctypes.WinDLL("mmdevapi")
        fn = lib.ActivateAudioInterfaceAsync
        fn.argtypes = [wt.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                       ctypes.POINTER(ctypes.c_void_p)]
        fn.restype = ctypes.c_long
        _MMDEVAPI = lib
    return _MMDEVAPI


def available() -> bool:
    """Windows 10 build 20348+ / Win11 才支持进程级回环。"""
    try:
        return int(getattr(__import__("sys").getwindowsversion(), "build", 0)) >= MIN_BUILD
    except Exception:
        return False


def _vfn(addr, idx, proto):
    vtbl = ctypes.cast(ctypes.c_void_p.from_address(addr).value,
                       ctypes.POINTER(ctypes.c_void_p))
    return proto(vtbl[idx])


def _activate(pid, timeout=2.0):
    """ActivateAudioInterfaceAsync（含目标进程树）→ 返回 IAudioClient 指针地址。"""
    global _IID_IAUDIOCLIENT
    if _IID_IAUDIOCLIENT is None:
        _IID_IAUDIOCLIENT = _guid("1cb9ad4c-dbfa-4c32-b178-c2f568a703b2")
    done = threading.Event()
    box = {"hr": None, "ptr": 0, "err": None}

    def qi(this, riid, ppv):
        ppv[0] = this
        return 0

    def addref(this):
        return 1

    def release(this):
        return 1

    def completed(this, op):
        try:
            fn = _GETRESULT_T(_vfn(op, 3, _GETRESULT_T))
            hr = ctypes.c_long()
            iface = ctypes.c_void_p()
            fn(op, ctypes.byref(hr), ctypes.byref(iface))
            box["hr"] = hr.value
            box["ptr"] = iface.value or 0
        except Exception as exc:      # 回调里绝不能把异常抛回 C
            box["err"] = repr(exc)
        finally:
            done.set()
        return 0

    qi_cb = _QI_T(qi)
    addref_cb = _ADDREF_T(addref)
    release_cb = _RELEASE_T(release)
    done_cb = _COMPLETED_T(completed)
    vtbl = (ctypes.c_void_p * 4)(
        ctypes.cast(qi_cb, ctypes.c_void_p).value,
        ctypes.cast(addref_cb, ctypes.c_void_p).value,
        ctypes.cast(release_cb, ctypes.c_void_p).value,
        ctypes.cast(done_cb, ctypes.c_void_p).value)
    obj = _ComObj(ctypes.cast(vtbl, ctypes.c_void_p).value)

    params = _ActParams(1, int(pid), 0)     # 1=PROCESS_LOOPBACK；0=INCLUDE_TARGET_PROCESS_TREE
    pv = _PropVariant()
    pv.vt = 65                               # VT_BLOB
    pv.blob.cbSize = ctypes.sizeof(_ActParams)
    pv.blob.pBlobData = ctypes.cast(ctypes.byref(params), ctypes.c_void_p)
    # Windows 还持有回调对象/参数指针期间，这些 ctypes 对象必须活着（别被 GC 回收，
    # 否则回调回来时调到已释放内存会直接崩）。每次激活留一份，量极小。
    # done 事件保留在条目末尾，供 _prune_act_keep 判定何时可以回收。
    keep = (qi_cb, addref_cb, release_cb, done_cb, vtbl, obj, params, pv,
            done, time.monotonic())
    _ACT_KEEP.append(keep)
    op = ctypes.c_void_p()
    try:
        hr = _mmdevapi().ActivateAudioInterfaceAsync(
            _LOOPBACK_DEVICE, ctypes.byref(_IID_IAUDIOCLIENT), ctypes.byref(pv),
            ctypes.cast(ctypes.byref(obj), ctypes.c_void_p), ctypes.byref(op))
        if hr != 0:
            raise RuntimeError("ActivateAudioInterfaceAsync 失败 0x%08X" % (hr & 0xFFFFFFFF))
        if not done.wait(timeout):
            raise RuntimeError("进程回环激活超时")
        if box["err"]:
            raise RuntimeError("进程回环回调异常：%s" % box["err"])
        if box["hr"] != 0:
            raise RuntimeError("进程回环激活失败 HRESULT=0x%08X" % (box["hr"] & 0xFFFFFFFF))
        if not box["ptr"]:
            raise RuntimeError("进程回环激活没有返回接口")
        return int(box["ptr"])
    finally:
        # 回调完成后释放异步操作对象（vtbl[2]=Release）；超时场景 Windows
        # 可能还持有对象，不在这里 Release，否则稍后回调会调已释放的接口。
        if done.is_set():
            try:
                if op.value:
                    _RELEASE_T(_vfn(op.value, 2, _RELEASE_T))(op)
            except Exception:
                pass
        _prune_act_keep()


class ProcessLoopback:
    """采集一个进程树（include tree）的渲染音频，缓冲成 float32 立体声。

    采样率 / 声道固定为引擎的 48kHz 立体声：通过 AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM
    让系统把进程原生格式转成 16-bit PCM 输出，再在 Python 里转 float32。
    所有 COM 操作都在采集线程里完成；read() 只碰内存，不会阻塞音频线程。
    """

    def __init__(self, pid, samplerate=48000, channels=2, max_buffer_sec=1.5):
        self.pid = int(pid)
        self.samplerate = int(samplerate)
        self.channels = int(channels)
        self._max_frames = max(2048, int(self.samplerate * max_buffer_sec))
        self._chunks = deque()
        self._frames = 0
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self.error = ""
        self._client = None
        self._hev = None

    # ---------- 对外 ----------
    def start(self, timeout=2.0) -> bool:
        if not available():
            self.error = "系统不支持进程级回环（需要 Windows 10 2004+ / build 20348+）"
            return False
        self._thread = threading.Thread(target=self._run, name="ProcLoop", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            self.error = self.error or "进程回环启动超时"
            self.stop(1.0)
            return False
        return not self.error and bool(self._client is not None)

    def stop(self, timeout=1.5) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout)
        self._thread = None

    def read(self, frames) -> np.ndarray:
        """取 frames 帧 float32（frames, channels）；不够的补零。"""
        frames = int(frames)
        out = np.zeros((frames, self.channels), dtype=np.float32)
        with self._lock:
            got = 0
            while got < frames and self._chunks:
                chunk = self._chunks[0]
                need = frames - got
                if len(chunk) <= need:
                    out[got:got + len(chunk)] = chunk
                    got += len(chunk)
                    self._chunks.popleft()
                else:
                    out[got:got + need] = chunk[:need]
                    self._chunks[0] = chunk[need:]
                    got += need
            self._frames -= got
        return out

    def _push(self, block: np.ndarray) -> None:
        with self._lock:
            self._chunks.append(block)
            self._frames += len(block)
            while self._frames > self._max_frames and self._chunks:
                old = self._chunks.popleft()
                self._frames -= len(old)

    # ---------- 采集线程 ----------
    def _run(self):
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0)
        except Exception:
            pass
        hev = None
        cap = 0
        cap_rel = None
        try:
            from ctypes import POINTER, cast, c_void_p, byref
            CGUID = _CGUID

            ptr = _activate(self.pid)
            client = cast(c_void_p(ptr), POINTER(IAudioClient))
            wf = WAVEFORMATEX()
            wf.wFormatTag = 1                     # WAVE_FORMAT_PCM
            wf.nChannels = self.channels
            wf.nSamplesPerSec = self.samplerate
            wf.wBitsPerSample = 16
            wf.nBlockAlign = self.channels * 2
            wf.nAvgBytesPerSec = self.samplerate * wf.nBlockAlign
            wf.cbSize = 0
            flags = (0x00020000 | 0x00040000 | 0x80000000 | 0x08000000)
            # LOOPBACK | EVENTCALLBACK | AUTOCONVERTPCM | SRC_DEFAULT_QUALITY
            rc = client.Initialize(0, flags, 2000000, 0, byref(wf), None)
            if rc != 0:
                raise RuntimeError("IAudioClient.Initialize 失败 0x%08X" % (rc & 0xFFFFFFFF))

            k32 = ctypes.windll.kernel32
            k32.CreateEventW.restype = wt.HANDLE
            k32.CreateEventW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR]
            hev = k32.CreateEventW(None, False, False, None)
            if not hev:
                raise RuntimeError("CreateEventW 失败")
            rc = client.SetEventHandle(hev)
            if rc != 0:
                raise RuntimeError("SetEventHandle 失败 0x%08X" % (rc & 0xFFFFFFFF))

            res = client.GetService(byref(CGUID(_CAPTURE_IID)))
            cap_ptr = res[0] if isinstance(res, tuple) else res
            # GetService 返回的是**独立的引用**。这里有个容易漏的点：comtypes 的
            # 返回值包装对象只活在这一行，它被回收时会还掉「GetService 给的那份」，
            # 而我们在 while 循环里一直用原始指针 cap 调 GetBuffer/ReleaseBuffer ——
            # 等于在用别人的引用。为此自己 AddRef 一次，并在 finally 里 Release，
            # 让这份引用的生命周期完全掌握在自己手里。
            cap = cast(cap_ptr, c_void_p).value
            cap_add = _RELEASE_T(_vfn(cap, 1, _RELEASE_T))
            cap_rel = _RELEASE_T(_vfn(cap, 2, _RELEASE_T))
            cap_add(cap)
            if not cap:
                raise RuntimeError("GetService(IAudioCaptureClient) 失败")

            rc = client.Start()
            if rc != 0:
                raise RuntimeError("IAudioClient.Start 失败 0x%08X" % (rc & 0xFFFFFFFF))

            self._client = client
            self._hev = hev
            self._ready.set()

            getbuf = _GETBUF_T(_vfn(cap, 3, _GETBUF_T))
            relbuf = _RELBUF_T(_vfn(cap, 4, _RELBUF_T))
            nextpkt = _NEXTPKT_T(_vfn(cap, 5, _NEXTPKT_T))
            wait = k32.WaitForSingleObject
            wait.argtypes = [wt.HANDLE, wt.DWORD]
            wait.restype = wt.DWORD

            while not self._stop.is_set():
                wait(hev, 40)
                if self._stop.is_set():
                    break
                while True:
                    n = ctypes.c_uint32()
                    if nextpkt(cap, ctypes.byref(n)) != 0 or n.value == 0:
                        break
                    data = ctypes.c_void_p()
                    nf = ctypes.c_uint32()
                    fl = ctypes.c_uint32()
                    dp = ctypes.c_uint64()
                    qp = ctypes.c_uint64()
                    if getbuf(cap, ctypes.byref(data), ctypes.byref(nf), ctypes.byref(fl),
                              ctypes.byref(dp), ctypes.byref(qp)) != 0:
                        break
                    frames = int(nf.value)
                    if frames > 0 and data.value and not (int(fl.value) & 0x2):
                        # 0x2 = AUDCLNT_BUFFERFLAGS_SILENT：数据未定义，直接当静音丢掉
                        raw = ctypes.string_at(data.value, frames * self.channels * 2)
                        arr = (np.frombuffer(raw, dtype=np.int16).astype(np.float32)
                               * np.float32(1.0 / 32768.0)).reshape(-1, self.channels)
                        self._push(arr.copy())
                    if frames > 0:
                        relbuf(cap, frames)
        except Exception as exc:
            self.error = "%s: %s" % (type(exc).__name__, exc)
            self._ready.set()
        finally:
            try:
                if self._client is not None:
                    self._client.Stop()
            except Exception:
                pass
            self._client = None
            if hev:
                try:
                    ctypes.windll.kernel32.CloseHandle(hev)
                except Exception:
                    pass
            self._hev = None
            # IAudioCaptureClient 那份引用必须还回去（GetService 给的，被 comtypes
            # 包装还掉后我们又 AddRef 过一次，这里正好抵消）。必须在 CoUninitialize
            # 之前做：跨 CoUninitialize 释放接口是未定义行为。
            if cap:
                try:
                    cap_rel(cap)
                except Exception:
                    pass
                cap = 0
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception:
                pass


# ---------------------------------------------------------------- 崩溃恢复
# 进程被 taskkill /F 或崩溃时 boost.stop() 来不及跑，会话会一直静音。
# 把「我们静音过谁」记到磁盘（与配置同目录），下次启动时先还原，避免
# 游戏被永久静音而用户完全不知道为什么。
_MUTE_STATE = "boost_mute_state.json"


def _mute_state_path(config):
    # 会话隔离（v1.12.0）：配置是 config.sessionN.json 时，静音记录也跟着用
    # boost_mute_state.sessionN.json（两个会话各记各的）
    try:
        cp = os.path.abspath(str(config.path))
        m = re.match(r"^config(\.session\d+)\.json$", os.path.basename(cp))
        name = "boost_mute_state%s.json" % (m.group(1) if m else "")
        return os.path.join(os.path.dirname(cp), name)
    except Exception:
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), _MUTE_STATE)


def _save_mute_state(config, muted):
    """把当前静音记录写盘；记录为空就删掉状态文件。"""
    try:
        path = _mute_state_path(config)
        if not muted:
            try:
                os.unlink(path)
            except OSError:
                pass
            return
        folder = os.path.dirname(path) or "."
        fd, tmp = None, None
        try:
            import tempfile
            fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                fd = None
                json.dump({str(k): [int(v[0]), bool(v[1])]
                           for k, v in muted.items()}, f)
            os.replace(tmp, path)
            tmp = None
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass
            if tmp:
                try:
                    os.unlink(tmp)
                except Exception:
                    pass
    except Exception:
        pass


def _load_mute_state(config):
    """读回上次遗留的静音记录（只关心「原来没静音」的那些）。"""
    try:
        with open(_mute_state_path(config), "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        out = {}
        for k, v in data.items():
            try:
                if isinstance(v, (list, tuple)) and len(v) == 2:
                    rec = (int(v[0]), bool(v[1]))
                    if not rec[1]:          # 原来就是静音的不用还原
                        out[str(k)] = rec
            except Exception:
                continue
        return out
    except Exception:
        return {}


def restore_leftover_mutes(config):
    """启动时还原上次崩溃遗留的静音；成功清空状态文件。"""
    saved = _load_mute_state(config)
    if not saved:
        return 0
    restore_sessions(saved)
    _save_mute_state(config, {})
    return len(saved)


# ---------------------------------------------------------------- 会话静音
def _iter_sessions():
    try:
        from pycaw.pycaw import AudioUtilities
        return list(AudioUtilities.GetAllSessions())
    except Exception:
        return []


def _session_pid(s) -> int:
    try:
        p = s.Process
        if p is not None and getattr(p, "pid", 0):
            return int(p.pid)
    except Exception:
        pass
    try:
        return int(s.ProcessId)
    except Exception:
        return 0


def _session_key(s):
    """会话标识：优先 InstanceIdentifier，与 muter._key 口径一致。"""
    try:
        v = s.InstanceIdentifier or ""
    except Exception:
        v = ""
    if v:
        return str(v)
    try:
        disp = s.DisplayName or ""
    except Exception:
        disp = ""
    return (int(_session_pid(s)), str(disp))


def mute_sessions(pids) -> dict:
    """把 pids 的会话静音，返回 {会话标识: (pid, 原来的静音值)}。

    必须按「会话」而不是按 pid 记：同一个游戏可能同时有主进程 + 启动器 +
    反作弊多个音频会话，它们原本的静音状态可能不同。按 pid 记会被最后一个
    会话覆盖，还原时把用户本来静音的会话解除、或把本来没静音的留成静音。
    找得到就静音；找不到（程序还没开会话）不算失败——下一轮 _sync 再静音。
    """
    want = {int(p) for p in pids if p}
    saved = {}
    if not want:
        return saved
    for s in _iter_sessions():
        try:
            pid = _session_pid(s)
            if pid not in want:
                continue
            vol = s.SimpleAudioVolume
            if vol is None:
                continue
            was = bool(vol.GetMute())
            if not was:
                vol.SetMute(1, None)
            saved[_session_key(s)] = (pid, was)
        except Exception:
            continue
    return saved


def restore_sessions(saved) -> None:
    """按 mute_sessions 的记录还原（只还原原来不是静音的那些）。

    会话标识变了（程序重开 / 音频引擎重建）时按 pid 兜底：只有该 pid
    记录里「全部原本都静音」才保持静音，否则一律还原，避免误留静音。
    """
    if not saved:
        return
    by_pid = {}
    for key, rec in saved.items():
        try:
            pid, was = int(rec[0]), bool(rec[1])
        except Exception:
            continue
        by_pid.setdefault(pid, []).append(was)
    for s in _iter_sessions():
        try:
            pid = _session_pid(s)
            rec = saved.get(_session_key(s))
            if rec is not None:
                was = bool(rec[1])
            elif pid in by_pid:
                was = all(by_pid[pid])
            else:
                continue
            if not was:
                s.SimpleAudioVolume.SetMute(0, None)
        except Exception:
            continue


# ---------------------------------------------------------------- 进程查找
def find_pids(name):
    """按进程名（不区分大小写、精确匹配 exe 名）找运行中的进程。"""
    low = str(name or "").strip().lower()
    if not low:
        return []
    out = []
    try:
        import psutil
        for p in psutil.process_iter(["pid", "name"]):
            try:
                if (p.info.get("name") or "").lower() == low:
                    out.append(int(p.info["pid"]))
            except Exception:
                continue
    except Exception:
        return []
    return out


def tree_pids(root_pid):
    """root_pid 及其全部子进程（Application Loopback 的 include tree 范围）。"""
    pids = {int(root_pid)}
    try:
        import psutil
        for c in psutil.Process(int(root_pid)).children(recursive=True):
            try:
                pids.add(int(c.pid))
            except Exception:
                continue
    except Exception:
        pass
    return pids


# ---------------------------------------------------------------- 管理器


class BoostManager:
    """「单程序额外提升音量」的生命周期管理（v1.12.0：叠加式增强，不再静音原会话）。

    为什么改（实测，Win11 26100）：
      · 会话被 SetMute 后约 0.3s，Application Loopback 采集只剩静音（解除静音即恢复）；
        会话主音量归 0 时采集同步归零（1.0→-23dB / 0.5→-29dB / 0→静音）。
        旧的「静音原会话 + 回环采副本」去重做法会让被增强程序**完全无声**（H11）。
    现方案：**不动原会话**。进程回环副本按 (scale−1) 叠加回主混音：
        该程序最终 = 原始 1.0 + 副本×(scale−1) = scale 倍。
      叠加发生在响度测量之后（engine 侧），AGC 不会把它拉回（H3）。
      同步逐块读取时副本与主路径实测**零延迟、极性相反**；这里用短时归一化
      互相关自动求「块偏移 + 极性」，置信不足时宁可不叠加（绝不错位叠出回声）。

    线程：独立线程每 0.4s 看一次配置与进程表；音频线程只调 take(x)（纯内存）。
    """

    POLL = 0.4
    HIST = 10          # 每个目标的副本历史块数（约 100ms）
    MAX_LAG = 6        # 对齐搜索的最大块偏移
    MIN_CONF = 0.28    # 相关系数绝对值下限（低于此值不叠加）

    def __init__(self, config, samplerate=48000, channels=2, log=None):
        self.config = config
        self.samplerate = int(samplerate)
        self.channels = int(channels)
        self._log = log or (lambda m: None)
        # pid -> {"pl": ProcessLoopback, "scale": float, "name": str,
        #         "hist": deque[ndarray], "lag": int, "sign": int, "score": float}
        self._caps = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self.error = ""

    def names(self):
        """正在增强的程序名（给状态/界面）。"""
        with self._lock:
            return sorted({str(v.get("name") or "") for v in self._caps.values() if v.get("name")})

    def start(self) -> bool:
        if not available():
            self.error = "系统不支持进程级回环"
            return False
        # 旧版本（≤v1.11.1）是「静音原会话」：升级/崩溃后可能留有静音账，先还原
        try:
            restore_leftover_mutes(self.config)
        except Exception:
            pass
        self._thread = threading.Thread(target=self._run, name="BoostMgr", daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout=3.0) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout)
        self._thread = None
        with self._lock:
            caps = list(self._caps.values())
            self._caps.clear()
        for ent in caps:
            try:
                ent["pl"].stop(1.0)
            except Exception:
                pass
        try:
            _save_mute_state(self.config, {})      # 清掉旧版遗留的静音账文件
        except Exception:
            pass

    def has_targets(self):
        with self._lock:
            return bool(self._caps)

    def reset_align(self):
        """清空对齐/极性状态（静音快路径进出时调用，恢复后重新锁定）。"""
        with self._lock:
            ents = list(self._caps.values())
        for ent in ents:
            try:
                ent["hist"].clear()
            except Exception:
                pass
            ent["lag"] = 0
            ent["sign"] = 0
            ent["score"] = 0.0

    def take(self, x):
        """音频线程每块调：x = 当前主混音块（原始、未处理）。

        返回与本块对齐、同极性的「增强副本之和 ×(scale−1)」（float64，形状同 x）；
        无目标 / 置信不足时返回 None。
        """
        with self._lock:
            ents = list(self._caps.values())
        if not ents:
            return None
        xa = np.asarray(x, dtype=np.float64)
        if xa.ndim == 1:
            xa = xa[:, None]
        xm = xa.mean(axis=1)
        frames = int(xm.shape[0])
        if frames <= 0:
            return None
        nx = float(np.linalg.norm(xm))
        out = None
        for ent in ents:
            pl = ent.get("pl")
            hist = ent.get("hist")
            if pl is None or hist is None:
                continue
            try:
                buf = pl.read(frames)
            except Exception:
                continue
            if buf is None or len(buf) == 0:
                continue
            b = np.asarray(buf, dtype=np.float64)
            if b.ndim == 1:
                b = b[:, None]
            hist.append(b.astype(np.float32))
            if nx < 1e-7:
                continue                      # 主混音静音：无从判对齐
            lag = int(ent.get("lag") or 0)
            sign = int(ent.get("sign") or 0)
            score = float(ent.get("score") or 0.0)
            best_k, best_c = lag, 0.0
            lim = min(len(hist) - 1, self.MAX_LAG)
            for k in range(0, lim + 1):
                rep = hist[-1 - k]
                rm = np.asarray(rep, dtype=np.float64).mean(axis=1)
                nr = float(np.linalg.norm(rm))
                if nr < 1e-7:
                    continue
                c = float(np.dot(xm, rm) / (nx * nr))
                if abs(c) > abs(best_c):
                    best_k, best_c = k, c
            if abs(best_c) >= self.MIN_CONF:
                cand_sign = 1 if best_c > 0 else -1
                if sign == 0:
                    lag, sign, score = best_k, cand_sign, abs(best_c)
                elif best_k != lag or cand_sign != sign:
                    # 换对齐/极性要更可信才切，避免弱相关时来回抖
                    if abs(best_c) >= max(self.MIN_CONF, score * 1.10):
                        lag, sign, score = best_k, cand_sign, abs(best_c)
                else:
                    score = 0.8 * score + 0.2 * abs(best_c)
            ent["lag"], ent["sign"], ent["score"] = lag, sign, score
            if sign == 0 or score < self.MIN_CONF:
                continue
            k = min(lag, len(hist) - 1)
            rep = hist[-1 - k]
            w = (float(ent.get("scale") or 1.0) - 1.0) * float(sign)
            out = rep * w if out is None else out + rep * w
        if out is None:
            return None
        return out.astype(np.float64, copy=False)

    # ---------- 线程 ----------
    def _run(self):
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0)
        except Exception:
            pass
        try:
            while not self._stop.is_set():
                try:
                    self._sync()
                except Exception as exc:
                    self.error = "%s: %s" % (type(exc).__name__, exc)
                self._stop.wait(self.POLL)
        finally:
            try:
                self._teardown()
            except Exception:
                pass
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception:
                pass

    def _desired(self):
        """配置 + 进程表 → {pid: (程序名小写, 倍率)}；只算 >100% 的条目。"""
        cfg = self.config.view()
        bm = cfg.get("program_boost_map")
        want = {}
        if not isinstance(bm, dict):
            return want
        for name, pct in bm.items():
            try:
                pct = int(pct)
            except Exception:
                continue
            if pct <= 100:
                continue
            scale = min(150, pct) / 100.0
            low = str(name).strip().lower()
            for pid in find_pids(low):
                # 绝不采/增强自己：PyInstaller 的 bootloader 父进程与真进程同名，
                # 两个都要跳过，否则「把自己加进名单」时父进程会被增强。
                if pid in (os.getpid(), os.getppid()):
                    continue
                want[pid] = (low, scale)
        return want

    def _sync(self):
        want = self._desired()
        with self._lock:
            have = list(self._caps.keys())
        for pid in have:
            if pid not in want:
                self._drop(pid)
        for pid, (name, scale) in want.items():
            with self._lock:
                ent = self._caps.get(pid)
            if ent is None:
                self._add(pid, name, scale)
            else:
                # 采集线程中途死亡（设备切换 / 格式变化 / COM 错误）时重建采集
                if self._capture_dead(ent.get("pl")):
                    self._drop(pid)
                    self._add(pid, name, scale)
                else:
                    ent["scale"] = scale

    @staticmethod
    def _capture_dead(pl) -> bool:
        """采集线程是否已退出（启动失败或运行中出错都算）。"""
        if pl is None:
            return True
        try:
            t = pl._thread
            return t is None or not t.is_alive()
        except Exception:
            return True

    def _add(self, pid, name, scale):
        pl = ProcessLoopback(pid, self.samplerate, self.channels)
        ok = pl.start(2.0)
        if self._stop.is_set():           # stop() 期间起好了：立刻收掉
            pl.stop(0.5)
            return
        if not ok:
            self.error = pl.error or "进程回环启动失败"
            return
        with self._lock:
            self._caps[pid] = {"pl": pl, "scale": float(scale), "name": name,
                               "hist": deque(maxlen=self.HIST),
                               "lag": 0, "sign": 0, "score": 0.0}
        self.error = ""

    def _drop(self, pid):
        with self._lock:
            ent = self._caps.pop(pid, None)
        if ent is not None:
            try:
                ent["pl"].stop(1.5)
            except Exception:
                pass

    def _teardown(self):
        with self._lock:
            caps = list(self._caps.values())
            self._caps.clear()
        for ent in caps:
            try:
                ent["pl"].stop(1.0)
            except Exception:
                pass
        try:
            _save_mute_state(self.config, {})
        except Exception:
            pass
