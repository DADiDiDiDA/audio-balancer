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
import os
import threading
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
    _ACT_KEEP.append((qi_cb, addref_cb, release_cb, done_cb, vtbl, obj, params, pv))
    op = ctypes.c_void_p()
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
    # 回调完成后释放异步操作对象（vtbl[2]=Release）
    try:
        if op.value:
            _RELEASE_T(_vfn(op.value, 2, _RELEASE_T))(op)
    except Exception:
        pass
    return int(box["ptr"])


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
            cap = cast(cap_ptr, c_void_p).value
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
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception:
                pass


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


def mute_sessions(pids) -> dict:
    """把 pids 的会话音量设为静音，返回 {pid: 原来的静音值}。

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
            saved[pid] = was
        except Exception:
            continue
    return saved


def restore_sessions(saved) -> None:
    """按 mute_sessions 的记录还原（只还原原来不是静音的那些）。"""
    if not saved:
        return
    for s in _iter_sessions():
        try:
            pid = _session_pid(s)
            if pid in saved and not saved[pid]:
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
    """「单程序额外提升音量」的生命周期管理。

    独立线程每 0.4s 看一次配置与进程表：
      · 新目标出现 → 起进程回环采集；就绪后才静音它的会话（防止「静音了没声音」）
      · 目标消失 / 配置删掉 → 停采集并把会话静音还回去
      · 进程换了 PID（重启）→ 自动重建
    音频线程只调 take(frames)（纯内存读取），不碰 COM。
    """

    POLL = 0.4

    def __init__(self, config, samplerate=48000, channels=2, log=None):
        self.config = config
        self.samplerate = int(samplerate)
        self.channels = int(channels)
        self._log = log or (lambda m: None)
        self._caps = {}       # pid -> {"pl": ProcessLoopback, "scale": float, "name": str, "tree": set}
        self._muted = {}      # pid -> 原来是不是静音（False = 我们静音的，要还原）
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
        self._thread = threading.Thread(target=self._run, name="BoostMgr", daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout=3.0) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout)
        self._thread = None
        # 兜底：线程没退 / 从没跑过，也要停采集并把静音还回去
        with self._lock:
            caps = list(self._caps.values())
            self._caps.clear()
        for ent in caps:
            try:
                ent["pl"].stop(1.0)
            except Exception:
                pass
        try:
            restore_sessions(self._muted)
        except Exception:
            pass
        self._muted.clear()

    def take(self, frames):
        """音频线程调：取 frames 帧，各目标乘自己的比例相加；没有增强时返回 None。"""
        with self._lock:
            ents = list(self._caps.values())
        if not ents:
            return None
        out = None
        for ent in ents:
            try:
                buf = ent["pl"].read(frames)
            except Exception:
                continue
            sc = np.float32(ent.get("scale") or 1.0)
            out = buf * sc if out is None else out + buf * sc
        if out is None or not out.any():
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
                if pid == os.getpid():        # 绝不采/静音自己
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
                ent["scale"] = scale
        self._ensure_muted()

    def _add(self, pid, name, scale):
        pl = ProcessLoopback(pid, self.samplerate, self.channels)
        ok = pl.start(2.0)
        if self._stop.is_set():           # stop() 期间起好了：立刻收掉
            pl.stop(0.5)
            return
        if not ok:
            self.error = pl.error or "进程回环启动失败"
            return
        tree = tree_pids(pid)
        saved = mute_sessions(tree)
        if self._stop.is_set():
            pl.stop(0.5)
            restore_sessions({p: w for p, w in saved.items() if not w})
            return
        for p, was in saved.items():
            self._muted.setdefault(p, was)
        with self._lock:
            self._caps[pid] = {"pl": pl, "scale": float(scale), "name": name, "tree": tree}
        if saved or tree:
            self.error = ""

    def _drop(self, pid):
        with self._lock:
            ent = self._caps.pop(pid, None)
            still = set()
            for e in self._caps.values():
                still |= set(e.get("tree") or ())
        if ent is not None:
            try:
                ent["pl"].stop(1.5)
            except Exception:
                pass
        # 不在任何现存目标树里的静音，还原
        restore = {p: w for p, w in list(self._muted.items()) if p not in still}
        if restore:
            restore_sessions(restore)
            for p in restore:
                self._muted.pop(p, None)

    def _ensure_muted(self):
        """新会话出现 / 静音被人改回去时补上；同时更新子进程树。"""
        with self._lock:
            entries = [(pid, dict(ent)) for pid, ent in self._caps.items()]
        for pid, ent in entries:
            tree = set(ent.get("tree") or ()) | tree_pids(pid)
            saved = mute_sessions(tree)
            for p, was in saved.items():
                self._muted.setdefault(p, was)
            with self._lock:
                if pid in self._caps:
                    self._caps[pid]["tree"] = tree

    def _teardown(self):
        with self._lock:
            caps = list(self._caps.items())
        for pid, ent in caps:
            try:
                ent["pl"].stop(1.0)
            except Exception:
                pass
        with self._lock:
            self._caps.clear()
        restore_sessions(self._muted)
        self._muted.clear()
