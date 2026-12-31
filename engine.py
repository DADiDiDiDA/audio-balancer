"""音频引擎：CABLE 回环 -> 响度均衡 -> 真实输出设备。

链路：
    播放器 -> CABLE Input（系统默认输出）
    -> 本引擎从 CABLE 的渲染端回环采集
    -> 去直流 + ITU-R BS.1770 测响度 + 只压不升的增益 + 软限幅
    -> 送到耳机/扬声器

为什么不会变调：
  * 采集与播放都用 48kHz / 480 帧（10ms，与 WASAPI 设备周期对齐）；
  * 采集线程与播放线程之间用有界队列解耦，时钟漂移由队列吸收
    （满则丢最旧、空则补静音），不会出现"同一块播两次"的电音；
  * 测量发生在增益之前，所以增益不会反过来影响测量，控制天然收敛。

为什么不碰系统音量：
  音量只在本引擎内部乘增益，绝不修改端点主音量或会话音量。
  自动静音是另一模块，只动被判定为"后台"的会话。
"""
import queue
import threading
import time
import traceback
from collections import deque

import ctypes

import numpy as np

# comtypes(pycaw) 必须先于 soundcard 初始化，否则两个库的 COM 单元模式会打架
from comtypes import CLSCTX_ALL
from pycaw.api.audiopolicy import IAudioSessionControl2, IAudioSessionManager2
from pycaw.pycaw import AudioSession, AudioUtilities  # noqa: F401
import soundcard as sc

import session
import procloop
from dsp import (ClickGuard, DcBlocker, GraphicEQ, TruePeakLimiter,
                 downmix_to_stereo)
from loudness import KWeighting, SlidingLUFS
from presets import eq_spec_for
from wasapi_raw import RawPlayer

SR = 48000
# 采集/播放块长。原来固定 480 帧（10ms）= 设备周期 100%，零余量 —— GUI、
# 静音枚举等线程只要占住 GIL 几十毫秒，播放线程就来不及填缓冲，设备插静音，
# 听感就是断续/电音；后来改成 4800（100ms）倒是稳，但端到端延迟 300ms+，
# 看视频/打游戏口型对不上。
# 折中：默认 33ms（1600 帧），再把 WASAPI 播放缓冲压到 ~50ms，
# 端到端约 120-150ms；觉得偶尔有咔哒声可以在「音频设备」里把缓冲调回 60-100ms。
BLOCK = 1600
CHANNELS = 2


def ensure_com():
    """每个用 soundcard 的线程都必须自己初始化 COM（单元是线程级的）。"""
    hr = ctypes.windll.ole32.CoInitializeEx(None, 0)   # MTA
    return (hr + 2 ** 32) not in (0, 0x80010106)


def boost_current_thread():
    """把当前音频线程提到最高优先级。

    WASAPI 的块周期只有 10~20ms，线程被普通优先级调度拖一下（几 ms）就会
    在采集端丢样本、在输出端欠载——这正是「块长调小就咔哒」的主要来源。
    提到 TIME_CRITICAL 后，同样的小块长就稳得多了。
    """
    try:
        k = ctypes.windll.kernel32
        h = k.GetCurrentThread()
        k.SetThreadPriority.argtypes = [ctypes.c_void_p, ctypes.c_int]
        k.SetThreadPriority(h, 15)          # THREAD_PRIORITY_TIME_CRITICAL
    except Exception:
        pass


def set_timer_resolution():
    """timeBeginPeriod(1)：让 sleep/等待的精度从 15.6ms 提到 1ms。"""
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass


def restore_timer_resolution():
    try:
        ctypes.windll.winmm.timeEndPeriod(1)
    except Exception:
        pass


# WASAPI：端点正被别的程序独占（AUDCLNT_E_DEVICE_IN_USE）。
# 注意它和 AUDCLNT_E_DEVICE_INVALIDATED（0x88890004，设备失效/拔出）不是一回事：
# 前者持有者一释放就恢复（典型：游戏在耳机上开了独占模式），后者才需要换设备。
# v1.14.11 之前误把它当永久失效，连错 30 次会临时忽略当前输出并切到别的设备。
DEVICE_IN_USE_HRESULT = 0x8889000A


class DeviceBusyError(RuntimeError):
    """音频端点被其它程序独占（0x8889000A）。

    slot: "in"（回环采集端）或 "out"（真实输出端）；device: 端点友好名。
    """

    def __init__(self, message, slot="", device=""):
        super().__init__(message)
        self.slot = slot
        self.device = device


def is_device_busy(exc) -> bool:
    """异常或错误文本是否表示「端点被其它程序独占」。"""
    if exc is None:
        return False
    if isinstance(exc, DeviceBusyError):
        return True
    hr = getattr(exc, "hresult", None)
    if isinstance(hr, int) and (hr & 0xFFFFFFFF) == DEVICE_IN_USE_HRESULT:
        return True
    if not isinstance(exc, str):
        for a in getattr(exc, "args", ()) or ():
            if isinstance(a, int) and (a & 0xFFFFFFFF) == DEVICE_IN_USE_HRESULT:
                return True
    txt = str(exc).lower()
    return ("0x8889000a" in txt or "audclnt_e_device_in_use" in txt
            or "被其它程序独占" in txt)


def open_recorder(mic, samplerate, channels, blocksize):
    """打开 soundcard 回环采集，并给采集器打两个补丁，专治「静音时白烧 CPU」。

    soundcard 的 `_record_chunk` 在设备暂时没有数据时会：
        while 可用帧数 == 0:
            deviceperiod()          # 每次都查 WASAPI（COM 调用，贵）
            sleep(最小周期/4 ≈ 2.5ms)
    静音/无播放时这段就是每 2.5ms 两次 COM 轮询，实测一个线程吃掉 11% CPU。
    补丁：
      1) 缓存 deviceperiod（省掉一半 COM 调用）；
      2) 空闲越久 sleep 间隔越大（最多 8 倍），一旦有数据立刻恢复原节奏。
    最坏情况只是「静音→有声」多等约 20ms，听不出来。
    """
    # 优先按更多声道打开（5.1/7.1 配置的 CABLE 才有意义），失败逐级降级，
    # 最后一定回落到 2 声道——立体声用户的行为与以前完全一致。
    rec = None
    last_err = None
    tried = []
    for ch in (channels, 8, 6, 2):
        if ch in tried:
            continue
        tried.append(ch)
        try:
            rec = mic.recorder(samplerate=samplerate, channels=ch,
                               blocksize=blocksize).__enter__()
            rec._actual_channels = ch
            break
        except Exception as exc:
            last_err = exc
            rec = None
    if rec is None:
        if is_device_busy(last_err):
            nm = getattr(mic, "name", "?") or "?"
            raise DeviceBusyError(
                "监听输入「%s」被其它程序独占（0x8889000A）" % nm,
                slot="in", device=nm)
        raise last_err if last_err else RuntimeError("无法打开采集设备")
    try:
        import soundcard.mediafoundation as _mf
        import numpy as _np

        class _IdleFriendlyRecorder(_mf._Recorder):
            _dp_cache = None
            _idle_spin = 0

            @property
            def deviceperiod(self):
                dp = self.__dict__.get("_dp_cache")
                if dp is None:
                    dp = _mf._Recorder.deviceperiod.fget(self)
                    self.__dict__["_dp_cache"] = dp
                return dp

            def _record_chunk(self):
                spin = 0
                while self._capture_available_frames() == 0:
                    if self._idle_start_time is None:
                        self._idle_start_time = time.perf_counter_ns()
                    dflt, minbl = self.deviceperiod
                    if spin == 0:
                        # 刚读完一块，下一包还在路上。按设备周期睡一次就够了：
                        # 原来每 2.5ms 醒一次，一块要醒 4~7 次，而每次 sleep 本身
                        # 就要 40µs 左右 CPU（线程切换），实测这一项占了空闲/播放
                        # 时 CPU 的 2~3%。这里只在「确实没数据」时才睡，睡够了再问，
                        # 有积压的包第一次轮询就直接拿到，不会累积延迟。
                        time.sleep(min(max(dflt * 0.95, 0.001), 0.05))
                    else:
                        # 还没到：短睡重试，1→8 倍退避，久等才逐步降频
                        scale = min(8, 1 + spin // 2)
                        time.sleep(min(minbl / 4.0 * scale, 0.05))
                    spin += 1
                    elapsed = time.perf_counter_ns() - self._idle_start_time
                    if elapsed / 1e9 > dflt * 4:
                        nf = int(self.samplerate * elapsed / 1e9)
                        nch = len(set(self.channelmap))
                        self._idle_start_time += elapsed
                        return _np.zeros([nf * nch], dtype="float32")
                self._idle_start_time = None
                data_ptr, nframes, flags = self._capture_buffer()
                if data_ptr != _mf._ffi.NULL:
                    chunk = _np.frombuffer(
                        _mf._ffi.buffer(data_ptr,
                                        nframes * 4 * len(set(self.channelmap))),
                        dtype="float32").copy()
                else:
                    raise RuntimeError("Could not create capture buffer")
                if flags & _mf._ole32.AUDCLNT_BUFFERFLAGS_SILENT:
                    chunk[:] = 0
                if nframes > 0:
                    self._capture_release(nframes)
                return chunk

        rec.__class__ = _IdleFriendlyRecorder
    except Exception:
        pass          # soundcard 改版也不影响功能，只是 CPU 高一点
    return rec

VIRTUAL_HINTS = ("cable", "vb-audio", "voice", "虚拟", "stereo mix")


def is_virtual(name):
    low = (name or "").lower()
    return any(k in low for k in VIRTUAL_HINTS)


def find_loopback(device):
    """找到这个渲染端点对应的回环麦克风。

    soundcard 给的循环录音名字理论上和扬声器完全一致，但驱动更新/本地化后
    可能多一个空格或大小写差异 —— 早先这里是 `==`，对不上就报「不支持回环
    采集」，表现是程序在跑、开关都生效、就是一点声音都没有。
    """
    want = (device.name or "").strip().lower()
    cands = []
    for m in sc.all_microphones(include_loopback=True):
        if not getattr(m, "isloopback", False):
            continue
        nm = (m.name or "").strip().lower()
        if nm == want:
            return m
        if want and (want in nm or nm in want):
            cands.append(m)
    return cands[0] if cands else None


def endpoint_has_active_session(pycaw_dev):
    """该渲染端点上有没有正在发声的音频会话。

    背景（大坑）：soundcard 的回环采集如果**在端点空闲时**打开，之后永远只
    采到静音 —— 实测：先开采集后播音=静音；播放中打开=正常；播放中打开后
    经历停顿=仍正常。所以必须等端点开始发声后再打开采集。

    检测不到会话（枚举失败 / 设备找不到）时返回 True 兑底：宁可多开，
    绝不能因为门控本身故障而不出声。
    """
    if pycaw_dev is None:
        return True
    try:
        mgr = pycaw_dev._dev.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None)
        mgr = mgr.QueryInterface(IAudioSessionManager2)
        enum = mgr.GetSessionEnumerator()
        for i in range(enum.GetCount()):
            try:
                s = AudioSession(enum.GetSession(i).QueryInterface(IAudioSessionControl2))
                if s.ProcessId and int(getattr(s.State, "value", s.State)) == 1:
                    return True
            except Exception:
                continue
        return False
    except Exception:
        return True


def apply_gain_ramp(x, total, state):
    """输出增益按样本线性过渡，避免「块间增益台阶」造成的拉链噪声。

    原来每个块用一个新算出的常量增益：块长 15ms 时，增益每块一跳就等于
    波形上出现一个阶跃，每秒 66 次 —— 听感是很轻但持续的「刺啦」。
    这里让增益在块内从上一块的值线性走到本块的值，块与块就接上了。
    """
    prev = state.get("g_total")
    if prev is None:
        prev = total
    state["g_total"] = total
    if abs(total - prev) <= 1e-6 or x.shape[0] < 2:
        return x * total
    ramp = np.linspace(prev, total, x.shape[0], dtype=np.float64)[:, None]
    return x * ramp


def volume_curve(v, ref=0.20, max_db=10.0):
    """Windows 音量滑块 0..1 → 输出增益。

    线性映射（直接 y *= v）在低段变化太陡、高段又到顶就没声了：
    20% 只有 0.2 倍（-14dB），几乎听不见。改用对数刻度：
        v = 0      → 0（静音）
        v = ref    → 1.0（正常音量，默认 20%）
        v = 1.0    → 10^(max_db/20)（默认 +10dB ≈ 3.16 倍）
    这样 20% 是舒服的正常音量，往上到 100% 还能一路增大。
    """
    v = float(v)
    if not np.isfinite(v):
        # 驱动/虚拟声卡偶尔会返回 NaN（IAudioEndpointVolume 读到坏值）。
        # 放过去的话增益变 NaN，整条链路输出全变静音，用户只看到"突然没声音"。
        # 这里当满音量处理：宁可大声也别无声，用户可以自己往下调。
        v = 1.0
    v = float(min(max(v, 0.0), 1.0))
    if v <= 0.0:
        return 0.0
    if v >= 1.0:
        return float(10.0 ** (max_db / 20.0))
    ref = float(min(max(ref, 0.02), 0.8))
    if v <= ref:
        # 0..ref：从静音平滑爬到 1.0（平方曲线，低段更细腻）
        return (v / ref) ** 2
    # ref..1：1.0 起按 dB 线性升到 max_db
    frac = (v - ref) / (1.0 - ref)
    return float(10.0 ** (frac * max_db / 20.0))


def desired_gain(mode, target, rng, lufs, max_att, max_boost,
                 low_knee=None, knee_width=10.0,
                 peak_lufs=None, guard_db=None):
    """输入响度 → 需要的增益（dB）。

    auto（自动电平）：目标是**区间** target ± rng。
        落在区间里 → 往区间中部拉，但只拉一半（温和不抽吸）；
        偏低 → 提到中部（target）；偏高 → 压到中部；上限 max_boost。
    limit（仅限制）：只把超过 target 的部分压下来，永不放大。

    低电平拐点（v1.8.0）：
        只要 lufs 低于 low_knee，就**不给任何提升**；从 low_knee 到
        low_knee + knee_width 线性恢复。原因：无差别放大弱信号会把底噪、
        呼吸声、环境噪声一起抬起来，听感"脏"。用拐点而不是噪声门：
        噪声门有检测延迟和开合过渡，反而更容易被听出来。

    近期峰值护栏（v1.14.12）：
        peak_lufs 是最近若干秒内（只记有声块）的最高短期响度，guard_db 是
        允许的落差。当前 lufs 比峰值低超过 guard_db 时，说明这是同一段节目
        里突然安静下来的片段（BGM 垫底、对白间隙、剧情过场），不是「整段内容
        本身偏小声」——此时正向增益压到 0（衰减照常）。整段都偏小声时峰值
        同样偏低、落差很小，提升不受影响。guard_db 为 None/0 时关闭护栏。
    """
    if mode == "auto":
        err = target - lufs
        if abs(err) <= rng:
            # 区间内也往中部走，但力度减半：小声片段会被托起来，又不至于一直在动
            gain = float(np.clip(err * 0.5, -max_att, max_boost))
        else:
            gain = float(np.clip(err, -max_att, max_boost))
    else:
        gain = float(np.clip(target - lufs, -max_att, 0.0))
    if gain > 0.0 and low_knee is not None:
        k = (float(lufs) - float(low_knee)) / max(float(knee_width), 1e-6)
        k = 0.0 if k <= 0.0 else (1.0 if k >= 1.0 else k)
        gain *= k
    if gain > 0.0 and guard_db is not None and peak_lufs is not None:
        try:
            gdb = float(guard_db)
            headroom = float(peak_lufs) - float(lufs)
        except (TypeError, ValueError):
            gdb, headroom = 0.0, 0.0
        if gdb > 0.0 and headroom > gdb:
            gain = min(gain, 0.0)
    return gain


def peak_track(hist, now_t, lufs, window_s, gate_lufs=-70.0):
    """维护「最近 window_s 秒内的最高短期响度」历史，返回窗口内峰值（没有则 None）。

    hist: deque，元素为 (时间, 响度)。只把有声块（lufs >= gate_lufs）计入：
    静音既不该成为峰值，也不该顶掉之前的峰值——让旧峰值按时间自然过期即可。
    给 desired_gain 的「近期峰值提升护栏」提供输入（v1.14.12）。
    """
    try:
        lv = float(lufs)
    except (TypeError, ValueError):
        lv = float("nan")
    if lv == lv and abs(lv) != float("inf") and lv >= float(gate_lufs):
        hist.append((float(now_t), lv))
    cutoff = float(now_t) - max(float(window_s), 0.0)
    while hist and hist[0][0] < cutoff:
        hist.popleft()
    best = None
    for _t, v in hist:
        if best is None or v > best:
            best = v
    return best


def agc_step(state, desired, warm, dt, attack, release, auto,
             boost_debounce=0.0, boost_ramp=0.0, ramp_scale=0.3):
    """把「目标增益」平滑成当前增益，返回新增益（state 里存 gain / fresh）。

    为什么要有 fresh（v1.8.8）：
      以前启动和「静音后恢复」都把 gain 归零，并且升温期前 0.4 秒强制不处理
      （desired = 0）。遇到正常响度以上的内容（多数音乐/游戏都在 -12 LUFS 上下），
      输出会先按 0 dB 原样放 0.4 秒，再花 120ms 压到 -6 ~ -8 dB —— 听感就是
      「刚打开程序 / 刚有声音时音量偏大一下，然后才正常」。

      现在：启动与恢复时把 gain 保留成「上次的衰减值」（绝不为正），并置 fresh；
      第一段真正有声的音频如果算出来要衰减，就直接落位（块内线性过渡，没有台阶），
      不再先响 0.4 秒；要提升时仍然走慢释放，不会突然变响。

    提升侧保护（v1.14.12，只影响 auto 模式下的正向提升，衰减与从衰减恢复不受影响）：
      boost_debounce：要开始把增益提到 0 dB 以上之前，先连续观察这么久（秒）；
          中途不再需要提升就清零。短暂的安静间隙（换气、对白间停顿）来不及
          把 BGM / 环境声拉起来。
      boost_ramp / ramp_scale：确认提升后的前 boost_ramp 秒只走 ramp_scale 比例
          的提升量，之后才给满，避免一进入安静段增益就被顶上去。
    """
    gain = float(state.get("gain", 0.0))
    if state.get("fresh"):
        if desired < gain - 1e-9:
            state["gain"] = float(desired)
            state["fresh"] = False
            return float(desired)
        if warm >= 0.4:
            # 升温结束都没轮到衰减 → 以后按正常节奏平滑，别一直保留「直落」特权
            state["fresh"] = False
    rising = desired > gain + 1e-9
    boosting = bool(auto) and rising and desired > 0.0
    if boosting:
        waited = float(state.get("boost_wait", 0.0)) + dt
        state["boost_wait"] = waited
        if boost_debounce > 0.0 and waited < boost_debounce:
            # 还在观察期：先不动（不是把当前增益拉回去），等确认是持续偏小声再说
            state["boost_elapsed"] = 0.0
            state["gain"] = gain
            return gain
    else:
        state["boost_wait"] = 0.0
    if boosting and boost_ramp > 0.0:
        elapsed = float(state.get("boost_elapsed", 0.0))
        if elapsed < boost_ramp:
            k = min(max(float(ramp_scale), 0.0), 1.0)
            desired = gain + (desired - gain) * k
        state["boost_elapsed"] = elapsed + dt
    elif not boosting:
        state["boost_elapsed"] = 0.0
    tau = attack if desired < gain else release
    if auto and desired >= gain:
        tau = max(tau, 1.2)               # 提上来要慢，避免抽吸感
    coeff = 1.0 - float(np.exp(-dt / max(tau, 1e-3)))
    gain = gain + (desired - gain) * coeff
    state["gain"] = gain
    return gain


class _Out:
    """输出设备包装：优先 RAW 模式（绕过 Nahimic/Voice Clarity 等 APO），
    不支持时回退到 soundcard 的普通共享模式。"""

    def __init__(self, out_dev, buffer_ms=60):
        self.out_dev = out_dev
        self.buffer_ms = int(buffer_ms)
        self.raw = None
        self.sc = None
        self.mode = "unknown"

    def __enter__(self):
        raw_err = None
        try:
            self.raw = RawPlayer(self.out_dev.name, SR, CHANNELS,
                                 buffer_ms=self.buffer_ms).open()
            self.mode = "raw" if self.raw.used_raw else "shared"
            return self
        except Exception as exc:
            raw_err = exc
            self.raw = None
        try:
            self.sc = self.out_dev.player(samplerate=SR, channels=CHANNELS, blocksize=BLOCK)
            self.sc.__enter__()
        except Exception as exc:
            self.sc = None
            # RAW 与共享回退都打不开，且原因指向「被独占」：给出可读、可区分的
            # 异常（原来是 soundcard 的 RuntimeError: Error 0x8889000a，看不出
            # 是哪个设备、什么原因，日志里还会被误当成设备永久失效）。
            if is_device_busy(raw_err) or is_device_busy(exc):
                name = getattr(self.out_dev, "name", "?") or "?"
                raise DeviceBusyError(
                    "输出设备「%s」被其它程序独占（0x8889000A）" % name,
                    slot="out", device=name) from exc
            raise
        self.mode = "shared-fallback"
        return self

    def play(self, data):
        if self.raw is not None:
            self.raw.play(data)
        else:
            self.sc.play(data)

    @property
    def starves(self):
        """输出缓冲被写空的累计次数（RAW 模式才有；回退模式给 0）。"""
        return self.raw.starves if self.raw is not None else 0

    @property
    def min_pad_ms(self):
        """观察到的最小剩余缓冲（ms）。贴着 0 跑就说明没有余量。"""
        return self.raw.min_pad_ms if self.raw is not None else 1e9

    def __exit__(self, *exc):
        try:
            if self.raw is not None:
                self.raw.close()
        except Exception:
            pass
        try:
            if self.sc is not None:
                self.sc.__exit__(None, None, None)
        except Exception:
            pass
        return False


def match_device(devices, name, dev_id="", allow_partial=True):
    """在设备列表里找「用户选的那个」，返回 (设备, 命中方式)；找不到给 (None, "")。

    匹配顺序有意义：
      1. 名字完全一致 —— 用户在界面上选的就是名字，名字是当下的意图；
      2. 端点 ID —— 蓝牙重连/系统改名后名字会变成「XXX (2)」，只有 ID 还认得出；
      3. 名字子串 —— 兼容旧配置里存了半截名字的情况。

    为什么不能只按名字：同名端点（两块一样的 USB 声卡、同一个驱动的两个输出）
    会命中列表里的第一个，用户选的是「第二个」却听到第一个的声音。
    为什么不能只按 ID：界面只拿得到名字（设备列表来自状态文件），
    用户在界面换设备时 ID 还是旧的，只按 ID 匹配会一直用回旧设备。
    """
    want = (name or "").strip()
    wid = (dev_id or "").strip()
    if want:
        low = want.lower()
        for d in devices:
            if (getattr(d, "name", "") or "").strip().lower() == low:
                return d, "name"
    if wid:
        for d in devices:
            if (getattr(d, "id", "") or "").strip() == wid:
                return d, "id"
    if want and allow_partial:
        low = want.lower()
        for d in devices:
            if low in (getattr(d, "name", "") or "").lower():
                return d, "part"
    return None, ""


def find_render_endpoint(name, dev_id=""):
    """按名字/端点 ID 找一个活动的渲染端点（pycaw 设备对象）；找不到返回 None。

    与引擎里 _find 的匹配顺序一致：先「名字 + ID 同时一致」，再按名字。
    只认状态为活动（state==1）的端点，未插/禁用的端点本来也改不了音量。
    """
    want = (name or "").strip()
    wid = (dev_id or "").strip()
    if not want and not wid:
        return None
    try:
        for d in AudioUtilities.GetAllDevices():
            try:
                if int(getattr(d.state, "value", d.state)) != 1:
                    continue
            except Exception:
                continue
            nm = d.FriendlyName or ""
            did = getattr(d, "id", "") or ""
            if wid and nm == want and did == wid:
                return d
            if want and nm == want:
                return d
            if wid and not want and did == wid:
                return d
    except Exception:
        return None
    return None


def set_output_endpoint_volume(name, dev_id, scalar):
    """把输出端点（耳机/音箱）的 Windows 系统音量设为 scalar（0..1）并取消静音。

    v1.14.9：核心进程的两个入口共用这一步——建会话/切设备时的自动对齐
    （_align_output_volume），以及界面拖动「输出设备音量」滑块后的即时应用
    （EV_OUT_VOL 事件）。UI 进程不初始化音频 COM，一律由这里在核心侧改端点。

    返回 (ok, 原音量, 原是否静音, 说明)：
      * ok False 时原音量 -1、说明为原因（找不到端点 / 读写失败）；
      * 目标值夹在 0.02..1.0（0 会静音，用户会误以为处理没生效）；
      * 已经等于目标且未静音时不重复 Set（幂等，避免无谓的音频栈抖动）。
    """
    try:
        target = float(scalar)
    except (TypeError, ValueError):
        target = 0.30
    if target != target or target in (float("inf"), float("-inf")):
        target = 0.30
    target = max(0.02, min(1.0, target))

    dev = find_render_endpoint(name, dev_id)
    if dev is None:
        return False, -1.0, False, "没找到活动的输出端点「%s」" % (name or "?")
    try:
        ev = dev.EndpointVolume
    except Exception as exc:
        return False, -1.0, False, "拿不到端点音量接口：%s" % exc
    try:
        prev = float(ev.GetMasterVolumeLevelScalar())
        was_muted = bool(ev.GetMute())
    except Exception as exc:
        return False, -1.0, False, "读取端点音量失败：%s" % exc
    try:
        if abs(prev - target) >= 1e-3:
            ev.SetMasterVolumeLevelScalar(float(target), None)
        if was_muted:
            ev.SetMute(0, None)
    except Exception as exc:
        return False, prev, was_muted, "设置端点音量失败：%s" % exc
    return True, prev, was_muted, ""


class Engine:
    def __init__(self, config, on_status=None, log=None):
        self.config = config
        self.on_status = on_status
        # 日志回调：main 把核心进程的 log 接进来，引擎内部也能留下诊断线索
        self.log = log or (lambda msg: None)
        self._run = False
        # 本次会话是靠「名字 / 端点 ID / 名字子串」哪种方式认出来的（见 match_device）
        self._in_how = ""
        self._out_how = ""
        # 临时忽略的坏设备（只在本次运行内存里生效，绝不写回 config）：
        # 同一设备错误连错 15 次时把当前设备记为「坏」，挑选时跳过它；
        # 用户的设备偏好（config 里的名字/ID）原样保留，设备清单一有变化
        # （插拔 / 蓝牙重连 / 重新启用）就解除忽略，自动回到用户原来选的设备。
        self._avoid_in = None      # {"name": str, "id": str}
        self._avoid_out = None
        self._avoid_sig = None     # 记下忽略当时的设备清单签名，用来发现插拔
        self._avoid_at = None      # 临时忽略开始的时间戳：超时后自动解除（v1.14.2）
        # 上一次会话实际选中的设备（设备失效时按它来记「坏设备」）
        self._last_in = None
        self._last_out = None
        # _stop 是「当前会话」的停止信号，每次 _session() 都换一个新的。
        # 以前全生命周期共用一个 Event：重连时 _session 开头 clear() 一下，
        # 上一次会话里没能在 1.5 秒内退出的采集/播放线程立刻「复活」——
        # 它们手里还握着旧设备的 _Out，于是新设备在放，旧设备也在放
        # （用户听到的就是「换了输出设备却还是从旧设备出声」）。
        self._stop = threading.Event()
        # 监督循环自己的等待信号：stop() 要能立刻打断 0.5~10 秒的退避等待，
        # 又不能去碰会话的 _stop（那会让新会话刚起来就被停掉）。
        self._wake = threading.Event()
        self._thread = None
        # 正因「端点被其它程序独占」而等待恢复（只用于日志/状态去重）
        self._busy_waiting = False
        self._q = None
        # 诊断用：设置为 callable(x, y) 可拿到「采集到的输入」与「即将送出的输出」
        self.tap = None
        # 当前前台进程名（小写）的读取函数：main 把自动静音模块的 foreground 接进来，
        # 用来在前台程序绑定了音效时自动套用 EQ 预设。
        self._fg_getter = None
        self.status = {
            "running": False, "error": None, "paused": None,
            "lufs": -70.0, "gain_db": 0.0, "pre_db": 0.0,
            "input": "-", "output": "-", "out_mode": "-",
            "underrun": 0, "buffered": 0, "waiting": False, "win_vol": 1.0,
            "out_tp_db": None, "out_gr_db": 0.0, "boosting": [],
        }

    def set_foreground_getter(self, fn) -> None:
        """由 main 接上「当前前台进程名（小写）」（自动静音模块一直在更新它）。"""
        self._fg_getter = fn

    def _eq_targets(self, cfg):
        """这一块该用哪套 EQ：前台程序绑定了音效就套用它的预设，否则按用户配置。

        前台判断来自 muter.foreground（GetForegroundWindow 的进程名）。
        只在前台时切过去；切走就回到用户原本的 eq_gains / eq_enabled。
        """
        fx = cfg.get("program_effect_map")
        if isinstance(fx, dict) and self._fg_getter is not None:
            try:
                fg = str(self._fg_getter() or "").lower()
            except Exception:
                fg = ""
            name = fx.get(fg) if fg else None
            # 内置音效预设优先，其次「我的预设」里的自定义预设（v1.14.16）
            spec = (eq_spec_for(name, cfg.get("eq_custom_presets"))
                    if isinstance(name, str) else None)
            if spec is not None:
                return spec, True
        return cfg.get("eq_gains"), cfg.get("eq_enabled", False)

    # ---------- 设备 ----------
    def list_devices(self):
        """一次枚举同时得到「监听输入（虚拟声卡）」与「真实输出」。

        原来 list_inputs()/list_outputs() 各自调一次 sc.all_speakers()，
        等于把同一份 WASAPI 端点枚举跑两遍；这里合并成一次。
        """
        ins, outs = [], []
        try:
            for s in sc.all_speakers():
                (ins if is_virtual(s.name) else outs).append(s.name)
        except Exception:
            pass
        return ins, outs

    def list_outputs(self):
        return self.list_devices()[1]

    def list_inputs(self):
        return self.list_devices()[0]

    # ---------- 临时忽略坏设备（v1.11.1，替代清空用户设备偏好） ----------
    @staticmethod
    def _dev_key(dev):
        """把设备对象或 {"name","id"} 字典统一成 {name, id} 键。"""
        if isinstance(dev, dict):
            return {"name": (dev.get("name") or "").strip(),
                    "id": (dev.get("id") or "").strip()}
        return {"name": (getattr(dev, "name", "") or "").strip(),
                "id": (getattr(dev, "id", "") or "").strip()}

    @staticmethod
    def _devices_sig(speakers):
        try:
            return tuple(sorted(((s.name or "").strip(), (getattr(s, "id", "") or "").strip())
                                for s in speakers))
        except Exception:
            return None

    def _is_avoided(self, dev, slot):
        av = self._avoid_in if slot == "in" else self._avoid_out
        if not av:
            return False
        k = self._dev_key(dev)
        if av.get("id") and k.get("id") and av["id"] == k["id"]:
            return True
        return bool(av.get("name") and k.get("name") and av["name"] == k["name"])

    def _avoid_active(self):
        return bool(self._avoid_in or self._avoid_out)

    def _clear_avoid(self):
        self._avoid_in = None
        self._avoid_out = None
        self._avoid_sig = None
        self._avoid_at = None

    def retry_device(self, dev):
        """用户明确指名用某台设备（界面/系统默认切换）时，把它移出临时忽略。

        临时忽略的意义是「这台设备现在连不上，先不占用它」；但用户再次明确
        选择它（= 用户的当下意图）应当立刻生效，而不是被黑名单扣着选不了
        （H3S 休眠后用户切回去无效，见 v1.14.2）。
        """
        k = self._dev_key(dev)
        if not k.get("name") and not k.get("id"):
            return
        changed = False
        for slot, av in (("in", self._avoid_in), ("out", self._avoid_out)):
            if not av:
                continue
            match = (av.get("id") and k.get("id") and av["id"] == k["id"]) or (
                av.get("name") and k.get("name") and av["name"] == k["name"])
            if not match:
                continue
            if slot == "in":
                self._avoid_in = None
            else:
                self._avoid_out = None
            changed = True
        if changed:
            self._avoid_sig = None
            self._avoid_at = None
            self.log("用户重新选择了之前临时忽略的设备「%s」，已解除忽略" % (k.get("name") or k.get("id")))

    def _avoid_should_clear(self):
        """记下忽略之后设备清单是否变过（插拔 / 重连 / 重新启用）；
        超过 10 分钟也自动解除（设备可能只是休眠了一段时间，恢复后
        用户依然希望回到它上面）。"""
        # 时间戳不存在（旧代码只记了设备没记时间）→ 照常按签名判定
        if self._avoid_active():
            try:
                if (self._avoid_at is not None
                        and time.time() - self._avoid_at > 600.0):
                    return True
            except Exception:
                pass
        if not self._avoid_active() or self._avoid_sig is None:
            return False
        try:
            sig = self._devices_sig(sc.all_speakers())
        except Exception:
            return False
        return sig is not None and sig != self._avoid_sig

    def _ignore_failed_devices(self):
        """把上一次会话实际用的设备记为「临时忽略」（不写配置）。"""
        cfg = self.config.view()
        self._avoid_at = time.time()
        try:
            self._avoid_sig = self._devices_sig(sc.all_speakers())
        except Exception:
            self._avoid_sig = None
        for slot, last, key, key_id in (
                ("in", self._last_in, "input_device", "input_device_id"),
                ("out", self._last_out, "output_device", "output_device_id")):
            src = last or {"name": (cfg.get(key) or "").strip(),
                           "id": (cfg.get(key_id) or "").strip()}
            k = self._dev_key(src)
            if not k["name"] and not k["id"]:
                continue
            if slot == "in":
                self._avoid_in = k
            else:
                self._avoid_out = k

    def _pick_input(self, cfg):
        self._in_how = ""        # 每次重新判定：走到兜底分支时不能留着上次的命中方式
        want = (cfg.get("input_device") or "").strip()
        want_id = (cfg.get("input_device_id") or "").strip()
        speakers = sc.all_speakers()
        if not want:
            # 没配过（新装 / 清过配置）：优先用「系统当前默认输出」这个端点。
            # 名字里带 cable 的端点往往不止一个（CABLE Input / CABLE In 16ch /
            # VoiceMeeter 各一路），按名字猜很容易监听到另一个空端点上 ——
            # 现象就是「程序在跑、开关都生效、却完全没声音」。
            try:
                from device_guard import current_default
                _, dname = current_default()
            except Exception:
                dname = ""
            if dname and is_virtual(dname):
                low = dname.strip().lower()
                for s in speakers:
                    if (s.name or "").strip().lower() == low:
                        return s
        dev, how = match_device(speakers, want, want_id)
        if dev is not None and not self._is_avoided(dev, "in"):
            self._in_how = how
            return dev
        # 兜底候选里也跳过被临时忽略的设备（用户偏好仍留在配置里）
        cands = [s for s in speakers if not self._is_avoided(s, "in")]
        for pref in ("cable input", "cable in"):
            for s in cands:
                if pref in (s.name or "").lower():
                    return s
        for s in cands:
            if is_virtual(s.name):
                return s
        if not cands and speakers:
            # 所有设备都被避开了：解除忽略重来一次（总比直接报错没声音好）
            self._clear_avoid()
            return self._pick_input(cfg)
        if not speakers:
            # 一个音频设备都没有（服务停了 / 驱动未装）：直接报错，别递归
            raise RuntimeError("没有找到 CABLE 虚拟声卡。请确认 VB-CABLE 已安装，"
                               "或到「设备」页手动选择监听输入。")
        raise RuntimeError("没有找到 CABLE 虚拟声卡。请确认 VB-CABLE 已安装，"
                           "或到「设备」页手动选择监听输入。")

    def _healthy_names(self):
        """当前可用（未静音、音量不为 0）的**渲染**端点名，用于自动挑输出设备。

        必须按 data_flow=eRender 过滤：GetAllDevices 默认把麦克风等采集端点
        一起返回，同名的采集端点（例如某些虚拟声卡的 in/out 同名）会被当成
        「健康的输出」，于是自动挑输出时挑到一个根本不能播的端点上。
        """
        names = set()
        try:
            from pycaw.pycaw import AudioUtilities
            from pycaw.constants import EDataFlow
            for d in AudioUtilities.GetAllDevices(data_flow=EDataFlow.eRender.value):
                try:
                    if int(getattr(d.state, "value", d.state)) != 1:
                        continue
                    ev = d.EndpointVolume
                    if not ev.GetMute() and ev.GetMasterVolumeLevelScalar() > 0.01:
                        names.add(d.FriendlyName)
                except Exception:
                    continue
        except Exception:
            pass
        return names

    def _pick_output(self, cfg):
        self._out_how = ""       # 每次重新判定：走到兜底分支时不能留着上次的命中方式
        want = (cfg.get("output_device") or "").strip()
        want_id = (cfg.get("output_device_id") or "").strip()
        speakers = sc.all_speakers()
        if want:
            dev, how = match_device(speakers, want, want_id)
            if dev is not None and self._is_avoided(dev, "out"):
                # 用户选的设备被「临时忽略」（连续报同一设备错误）：走兜底挑别的，
                # 但配置里的偏好原样保留
                self.status["device_warning"] = (
                    "所选输出设备「%s」连续出错，已临时改用其它设备（你的选择已保留，恢复后自动切回）"
                    % want)
            elif dev is not None:
                self._out_how = how
                self.status.pop("device_warning", None)
                return dev
            else:
                # 配的设备现在枚举不到（拔掉了 / 改名了 / 被禁用）：绝不能默默换一个 ——
                # 用户看到的就是「选了新设备，声音还在旧的上面」，而日志里什么都没有。
                self.status["device_warning"] = (
                    "找不到所选输出设备「%s」，已临时改用其它设备" % want)
        else:
            self.status.pop("device_warning", None)
        healthy = self._healthy_names()
        real = [s for s in speakers if not is_virtual(s.name) and not self._is_avoided(s, "out")]
        for s in real:
            if s.name in healthy:
                return s
        # 兜底：优先耳机。未接线的后置「扬声器」常被静音/音量 0，
        # 选到它用户就完全听不到声音。
        prefer = ("耳机", "headphone", "headset", "earphone")
        real.sort(key=lambda s: (0 if any(k in s.name.lower() for k in prefer) else 1))
        if real:
            return real[0]
        if self._avoid_out is not None:
            # 避开的设备之外一个都不剩：解除忽略重挑，避免整条链路没输出
            self._clear_avoid()
            return self._pick_output(cfg)
        raise RuntimeError("没有找到可用的耳机/扬声器。")

    # ---------- 生命周期 ----------
    def start(self):
        if self.is_running():
            return
        self._wake.clear()
        self._run = True
        self._thread = threading.Thread(target=self._supervise, name="Engine", daemon=True)
        self._thread.start()

    def stop(self):
        self._run = False
        self._stop.set()
        self._wake.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None
        self._publish(running=False)

    def is_running(self):
        return bool(self._thread and self._thread.is_alive())

    def request_reload(self):
        # 会话停止信号之外还要唤醒监督线程：异常退避最长 10 秒、远程桌面
        # 暂停时 _supervise 正阻塞在 _wake.wait() 上，只 set _stop 的话这次
        # 重连请求要等到等待到期才生效 —— 表现为「换了设备半天没声音」。
        self._stop.set()
        self._wake.set()

    def _publish(self, **kw):
        # 链路停了/暂停/异常时，"正在增强"必须一起清零：boost 线程在会话
        # 收尾时已经 stop 并把会话静音还回去了，若还留着上一次的名字，
        # 界面会一直显示"正在增强：XXX"误导用户（实际那一刻根本没有增强）。
        if kw.get("running") is False and "boosting" not in kw:
            kw["boosting"] = []
        self.status.update(kw)
        if self.on_status:
            try:
                self.on_status(self.status.copy())
            except Exception:
                pass

    def _rdp_blocked(self, cfg=None):
        """远程桌面场景是否「不接管声音」。

        cfg 可以传配置快照，也可以不传（直接读当前配置，省一次拷贝）。
        v1.11 起由 session_policy 决定：
          * local_primary（默认）：在远程桌面里不碰声音 —— 不打开采集/播放
            设备、不处理、不改系统默认输出，声音原样走对面设备，留给本机接管；
          * independent：远程桌面里也像本机一样接管。
        """
        cfg = cfg if cfg is not None else self.config
        independent = cfg.get("session_policy", "local_primary") == "independent"
        return session.blocked(independent)

    def _set_pause(self, reason):
        """暂停状态只发布一次，避免每秒刷一遍状态文件。"""
        if reason:
            if self.status.get("paused") == reason and not self.status.get("running"):
                return
            self._publish(running=False, error=None, paused=reason, waiting=False)
        elif self.status.get("paused"):
            self._publish(paused=None)

    def _supervise(self):
        ensure_com()
        backoff = 1.0
        same_err_streak = 0       # 同一错误连续出现次数：避免永久卡在坏设备上重试
        last_err_key = None
        while self._run:
            if self._rdp_blocked():
                self._set_pause("rdp")
                # 0.5 秒看一次配置/会话状态：用户在界面上打开接管就立刻恢复
                self._wake.wait(0.5)
                self._wake.clear()
                continue
            self._set_pause(None)
            if self._avoid_active() and self._avoid_should_clear():
                # 被临时忽略的设备清单变了（插拔 / 重连 / 重新启用）：
                # 解除忽略，重连时先按用户配置里的偏好再试一次
                self._clear_avoid()
                self.log("临时忽略的设备已恢复（清单变化或超过 10 分钟），"
                         "回到用户配置里选择的设备")
            started = time.time()
            try:
                self._session()
                if not self._run:
                    break
                if time.time() - started > 30:
                    backoff = 1.0
                # 正常结束（reload）直接重连；如果刚连上就断，稍等一下再试，
                # 避免设备插拔时打成紧密重连循环
                if time.time() - started < 1.0:
                    self._wake.wait(0.5)
                    self._wake.clear()
                continue
            except Exception as exc:
                if not self._run:
                    break
                if is_device_busy(exc):
                    # v1.14.11：端点被其它程序独占（0x8889000A）是临时状态：
                    # 不累计坏设备次数、不临时忽略/切换设备，固定 2 秒重试，
                    # 持有者退出或释放独占后很快自动恢复。
                    same_err_streak = 0
                    last_err_key = None
                    err_txt = str(exc).splitlines()[0][:70]
                    self._publish(running=False,
                                  error="音频链路中断：%s（2 秒后重试）" % err_txt)
                    if not self._busy_waiting:
                        self._busy_waiting = True
                        self.log(
                            "设备被其它程序独占（0x8889000A）：%s；"
                            "请关闭占用该设备的程序，或在 Windows 声音设置 → 该设备属性 → 高级 "
                            "中取消「允许应用程序独占控制此设备」，等待其释放后会自动恢复"
                            % err_txt)
                    self._wake.wait(2.0)
                    self._wake.clear()
                    backoff = 2.0
                    continue
                self._busy_waiting = False
                err_key = str(exc).splitlines()[0][:40]
                if err_key == last_err_key:
                    same_err_streak += 1
                else:
                    same_err_streak = 1
                    last_err_key = err_key
                self._publish(running=False,
                              error="音频链路中断：%s（%.0f 秒后重连）"
                              % (str(exc).splitlines()[0][:70], backoff))
                # 设备失效（AUDCLNT_E_DEVICE_INVALIDATED = 0x88890004、拔插、
                # RDP 重置端点）是「当前设备再也不可用」的永久性错误：一直重试
                # 同一对设备只会无限失败。连错 30 次（约 10 秒档坚持 2 分钟）后
                # 把当前设备记为「临时忽略」（只在本进程内存里），让 _pick_*
                # 跳过它改挑健康设备；**绝不清空用户配置里的设备偏好**，设备恢复
                # （清单变化）后会自动回到用户原来选的设备（v1.11.1）。
                # 注意：0x8889000A 是 DEVICE_IN_USE（已被上面的短重试分支接住）。
                if same_err_streak >= 30 and backoff >= 10.0:
                    self._ignore_failed_devices()
                    self.log("同一设备错误反复出现 %d 次，临时忽略该设备并改挑可行设备"
                             "（保留用户设备偏好）" % same_err_streak)
                    # 清掉命中方式记录，让 _pick 重新走兜底挑健康设备
                    self._in_how = ""
                    self._out_how = ""
                    same_err_streak = 0
                    backoff = 2.0       # 换设备后尽快重试一次
                self._wake.wait(backoff)
                self._wake.clear()
                backoff = min(backoff * 2, 10.0)

    # ---------- 一次会话 ----------
    def _num(self, cfg, key, default, lo, hi):
        try:
            v = float(cfg.get(key, default))
        except (TypeError, ValueError):
            return float(default)
        if not np.isfinite(v):
            return float(default)
        return float(min(max(v, lo), hi))

    def _remember_devices(self, cfg, in_dev, out_dev):
        """把这次真正选中的设备（名字 + 端点 ID）写回配置。

        只在值真的变了时写：每次重连都写一遍会让配置一直处于脏状态，
        反而给「两个进程互相覆盖」制造机会。
        """
        patch = {}
        if not (cfg.get("input_device") or "").strip() and in_dev.name:
            patch["input_device"] = in_dev.name
        if not (cfg.get("output_device") or "").strip() and out_dev.name:
            patch["output_device"] = out_dev.name
        # 靠 ID 认出来的（设备被改名 / 蓝牙重连后多了个「(2)」）：顺手把名字也更新，
        # 否则界面上永远显示那个已经不存在的旧名字
        if (self._out_how == "id" and out_dev.name
                and (cfg.get("output_device") or "").strip() != out_dev.name):
            patch["output_device"] = out_dev.name
        if (self._in_how == "id" and in_dev.name
                and (cfg.get("input_device") or "").strip() != in_dev.name):
            patch["input_device"] = in_dev.name
        iid = (getattr(in_dev, "id", "") or "").strip()
        oid = (getattr(out_dev, "id", "") or "").strip()
        if iid and (cfg.get("input_device_id") or "").strip() != iid:
            patch["input_device_id"] = iid
        if oid and (cfg.get("output_device_id") or "").strip() != oid:
            patch["output_device_id"] = oid
        if not patch:
            return
        try:
            self.config.update(patch)
        except Exception:
            pass

    def _align_output_volume(self, out_dev, in_dev, cfg):
        """建会话/切换输出设备时，把输出端点的系统音量设为设定值「输出设备音量」。

        现象（v1.14.2 现场实测）：引擎输出到真实端点时，流仍受该端点的
        「系统音量」控制，切到一个音量只有 5% 的端点声音会小一大截。

        v1.14.9 起：对齐目标改为用户可手动设置并持久化的 output_volume
        （设置页「输出设备音量」滑块，默认 30%），不再参照 CABLE 输入音量：
          * 对齐开关打开：输出端点音量与设定值不一致或被静音 → 设为设定值；
          * 开关关闭：完全不改输出端点音量（仍可在设置里手动拖滑块改）。
        in_dev 参数保留（兼容旧调用签名），不再参与计算。
        """
        try:
            if not bool(cfg.get("align_output_volume", True)):
                return
            target = self._num(cfg, "output_volume", 0.30, 0.02, 1.0)
            ok, prev, was_muted, err = set_output_endpoint_volume(
                getattr(out_dev, "name", ""), getattr(out_dev, "id", ""), target)
            if not ok:
                if err:
                    self.log("输出设备音量对齐跳过：%s" % err)
                return
            if abs(prev - target) < 1e-3 and not was_muted:
                return
            self.log("输出设备「%s」系统音量 %d%%%s → 已按设定对齐到 %d%%"
                     % (getattr(out_dev, "name", "?"), round(prev * 100),
                        "（原为静音）" if was_muted else "", round(target * 100)))
        except Exception:
            pass

    def set_output_endpoint_volume(self, name, dev_id, scalar):
        """Engine 实例入口：转发到模块级 set_output_endpoint_volume。

        v1.14.10：main.control_loop 收到 EV_OUT_VOL 后调用本方法即时改端点系统音量。
        此前直接写在模块级函数，实例上不存在该属性，导致每次拖动滑块都抛
        AttributeError，端点音量停留在旧值（试听无变化）。保留模块级函数供
        _align_output_volume 与测试复用，这里只做薄委托。
        """
        return set_output_endpoint_volume(name, dev_id, scalar)

    def _session(self):
        # 每次会话都新建一个停止信号，并把它挂到 self._stop 上（request_reload
        # 停的是「当前这一场」）。上一场里还没退干净的线程持有的是旧对象，
        # 它们看到的信号永远是「已停止」，不会再复活去抢旧设备。
        ev = threading.Event()
        self._stop = ev
        cfg = self.config.snapshot()
        in_dev = self._pick_input(cfg)
        out_dev = self._pick_output(cfg)
        # 记下这次实际用的设备：设备连续失效时按它记「临时忽略」
        self._last_in = {"name": (in_dev.name or ""), "id": (getattr(in_dev, "id", "") or "")}
        self._last_out = {"name": (out_dev.name or ""), "id": (getattr(out_dev, "id", "") or "")}
        # 没配过设备时把这次真正选中的写回配置：否则界面上两个下拉框是空的，
        # 用户看不出到底在用哪个设备；而且每次重连都可能因为「哪些设备健康」
        # 的顺序变化而换到另一个 —— 听感上就是「声音自己换了个口」。
        # 顺便把端点 ID 也记上：名字会变（蓝牙重连后多一个「(2)」），ID 不会。
        self._remember_devices(cfg, in_dev, out_dev)
        # 输出端点的系统音量低于 CABLE 输入时自动对齐（v1.14.2）：否则切到
        # 一个音量只有 5% 的端点，声音会小一大截，看起来像「没生效」。
        self._align_output_volume(out_dev, in_dev, cfg)
        mic = find_loopback(in_dev)
        if mic is None:
            raise RuntimeError("监听输入「%s」不支持回环采集。" % in_dev.name)
        if out_dev.name == in_dev.name:
            raise RuntimeError("输入和输出不能是同一个设备，否则会自激。")

        kw = KWeighting(SR, CHANNELS)
        meter = SlidingLUFS(SR, window_ms=self._num(cfg, "lufs_window_ms", 1000, 200, 5000))
        dc = DcBlocker(SR, fc=self._num(cfg, "dc_blocker_hz", 10, 1, 120), channels=CHANNELS)
        # 十段图形均衡：放在「去直流之后、量响度之前」。
        # 顺序有讲究：响度均衡看到的就是用户听到的音色，否则把低频提上来以后
        # 测到的还是提升前的响度，AGC 会把整体再压下去，表现为「EQ 一开就变小」。
        eq = GraphicEQ(SR, CHANNELS)
        _eg, _ee = self._eq_targets(cfg)
        eq.set_targets(_eg, _ee, cfg.get("passthrough", False))
        eq.reset()
        # 程序增强副本的并行滤波链（v1.12.0）：副本与主链同参数、同重置时机，
        # 叠加后频响与相位仍与原始程序一致（否则 150% 叠加会变成梳状染色）
        dc2 = DcBlocker(SR, fc=self._num(cfg, "dc_blocker_hz", 10, 1, 120), channels=CHANNELS)
        eq2 = GraphicEQ(SR, CHANNELS)
        eq2.set_targets(_eg, _ee, cfg.get("passthrough", False))
        eq2.reset()

        state = {"gain": 0.0, "lufs": -70.0, "underrun": 0, "warm": 0.0,
                 # fresh：启动/静音恢复后的第一段音频，允许「要衰减就直接落位」
                 "fresh": True,
                 # v1.14.12 提升护栏：t 为引擎内累计时间（秒），peak_hist 记
                 # 最近若干秒内有声块的短期响度；boost_wait / boost_elapsed
                 # 是提升去抖与软起的计时（agc_step 维护）
                 "t": 0.0, "peak_hist": deque(),
                 "boost_wait": 0.0, "boost_elapsed": 0.0,
                 "win_vol": 1.0,
                 # Windows 音量：每块都去读端点音量是 200 次/秒 COM 调用，
                 # 改成每 100ms 读一次，人耳完全感觉不到延迟，CPU 省一大截
                 "vol_at": 0.0, "vol_scalar": 1.0, "vol_gain": 1.0}
        self._thread_error = None      # 工作线程的现场：不许再悄悄吞掉
        # 门控要按「监听输入这个端点」查会话；找不到就 None（函数里兑底为 True）
        try:
            sess_dev = [d for d in AudioUtilities.GetAllDevices()
                        if (d.FriendlyName or "") == in_dev.name][0]
        except Exception:
            sess_dev = None
        block_ms = self._num(cfg, "block_ms", 20, 10, 100)
        blk = int(round(SR * block_ms / 1000.0))
        # WASAPI 输出缓冲 = 两块 + 6ms 抖动余量。为什么不是「一块 + 8ms」：
        # 采集端按设备周期成块交付，块间会有几毫秒到十几毫秒的抖动；余量只有
        # 8~9ms 时缓冲会被写空，WASAPI 补静音 —— 听感就是持续的轻微「刺啦」。
        # 实测 11ms 块 + 20ms 缓冲：播放时每秒约 9 次写空；改成两块+6ms 后归零。
        # 想更跟手可以在高级设置里用 out_buffer_ms 手动压回去。
        auto_buf = max(24, int(block_ms) * 2 + 6)
        user_buf = int(self._num(cfg, "out_buffer_ms", 0, 0, 400))
        # 用户显式指定时才允许压小（低于两块就容易刺啦，这里仍留一点底线）
        deadband_ms = max(int(block_ms) + 4, user_buf) if user_buf > 0 else auto_buf
        self.status["block_ms"] = int(block_ms)
        self.status["buffer_ms"] = int(deadband_ms)
        # 队列只留一块：抖动的吸收交给设备缓冲（那里已经是两块），
        # 队列再堆两块等于白加 2×块长 的延迟。
        q = queue.Queue(maxsize=1)

        # 程序增强（单程序额外提升音量）：进程级回环采集 + 主混音静音去重。
        # 只在支持的 Windows（build>=20348）上启用；任何异常都退化为不增强，
        # 绝不出现「原声被静音却没声音」。
        boost = None
        try:
            if procloop.available():
                boost = procloop.BoostManager(self.config, SR, CHANNELS)
                if not boost.start():
                    boost = None
        except Exception:
            boost = None

        # Windows 音量滑块（CABLE Input 的端点音量）对回环采集不起作用，
        # 必须在引擎里主动读出来当输出增益用，用户才能用系统音量控大小。
        win_vol = None
        if sess_dev is not None and bool(cfg.get("use_windows_volume", True)):
            try:
                win_vol = sess_dev.EndpointVolume
                # 绝不修改用户的 Windows 音量滑块——只读它当输出增益。
                # 曲线用「滑块值 / 正常位置」计算，用户把滑块停在哪都行。
                if getattr(self, "_win_vol_init", False) is False:
                    self._win_vol_init = True
            except Exception:
                win_vol = None
        self._q = q
        self._publish(running=True, error=None, paused=None,
                      input=in_dev.name, output=out_dev.name,
                      boost_error=(boost.error or None) if boost is not None else None)
        if getattr(self, "_busy_waiting", False):
            self._busy_waiting = False
            self.log("设备独占已解除，音频链路已恢复")

        def capture():
            ensure_com()
            boost_current_thread()
            rec = None
            in_ch = CHANNELS
            silent_for = 0.0
            last_sess_check = 0.0
            sess_active = True
            try:
                while self._run and not ev.is_set():
                    if rec is None:
                        # 端点空闲时打开回环会永远采到静音（soundcard 的坑），
                        # 等有活动会话再开；每 0.5 秒查一次会话状态
                        now = time.time()
                        if now - last_sess_check > 0.5:
                            last_sess_check = now
                            sess_active = endpoint_has_active_session(sess_dev)
                        if not sess_active:
                            self._publish(waiting=True)
                            ev.wait(0.15)
                            continue
                        want_ch = 8 if cfg.get("downmix", True) else CHANNELS
                        rec = open_recorder(mic, SR, want_ch, blk)
                        in_ch = int(getattr(rec, "_actual_channels", CHANNELS))
                        self._publish(in_channels=in_ch)
                        silent_for = 0.0
                        self._publish(waiting=False)
                    d = rec.record(numframes=blk)
                    if d is None or d.size == 0:
                        continue
                    try:
                        peak = float(np.abs(d).max())     # 用原始声道算峰值更准
                    except Exception:
                        peak = 1.0
                    if in_ch > 2:
                        # 5.1/7.1 内容折成左右：中置（人声）和环绕不再丢失
                        d = downmix_to_stereo(d)
                    if peak < 1e-6:
                        # 纯静音：可能只是真的没声音；但如果端点上明明有会话，
                        # 说明采集已经断链（老会话里开出来的采集）——重开一次
                        silent_for += blk / float(SR)
                        if silent_for > 3.0:
                            now = time.time()
                            if now - last_sess_check > 0.5:
                                last_sess_check = now
                                sess_active = endpoint_has_active_session(sess_dev)
                            if sess_active:
                                try:
                                    rec.__exit__(None, None, None)
                                except Exception:
                                    pass
                                rec = None
                                silent_for = 0.0
                                continue
                    else:
                        silent_for = 0.0
                    # 长时间静音：把采集节流到 ~20 块/秒。soundcard 每次 record 都要
                    # 轮询 WASAPI，满速跑等于白烧一个核；有声音时 silent_for 立刻归零，
                    # 下一块就回到正常节奏（最多多等一次 20ms，听不出）。
                    # 阈值 2 秒：正常音乐/视频里的停顿不会误触发。
                    if silent_for > 2.0:
                        time.sleep(0.02)
                    # 队列只有一格：满了就等（正常节流），真的等超时才丢旧的换新的，
                    # 并给下一块打上 gap 标记 —— 播放端据此做 2ms 淡化，不会咔哒。
                    try:
                        q.put((d, False), timeout=0.2)
                    except queue.Full:
                        try:
                            q.get_nowait()
                            state["underrun"] += 1
                        except queue.Empty:
                            pass
                        try:
                            q.put((d, True), timeout=0.05)
                        except queue.Full:
                            pass
            except Exception:
                self._thread_error = traceback.format_exc()
                self._last_trace = self._thread_error
                ev.set()
            finally:
                if rec is not None:
                    try:
                        rec.__exit__(None, None, None)
                    except Exception:
                        pass

        # 块边界平滑：欠载/丢块/增益突变都不再产生阶跃咔哒，代价只是每块开头 2ms 交叉
        guard = ClickGuard(SR, fade_ms=2.0, channels=CHANNELS)
        # 前瞻式真峰值限幅：按"采样间峰值"限制，而不是对波形做软膝整形。
        # 前者只降增益、波形形状不变；后者会把峰顶压扁，长期工作时听感发毛。
        # 代价是 lookahead_ms（2ms）的额外延迟。
        limiter = TruePeakLimiter(
            SR, CHANNELS,
            ceiling_db=self._num(cfg, "limiter_ceiling_db", -1.0, -12, 0),
            lookahead_ms=2.0, release_ms=120.0)

        def playback():
            ensure_com()
            boost_current_thread()
            last = time.time()
            # ---- 静音快路径 ----
            # 连续静音超过 ~0.3 秒后，整条链路对零输入毫无意义（下混、去直流、
            # K 加权、测响度、限幅全是白算），直接把预置零块送给声卡。
            # 进来之前已经连续送了 0.3 秒的真零块，滤波器状态基本归零，
            # 所以离开时要 reset 一次，绝不能把静音期的陈旧状态带进下一段音乐。
            zeros = np.zeros((blk, CHANNELS), dtype=np.float32)
            fast = False
            quiet = 0
            quiet_need = max(8, int(300.0 / max(float(block_ms), 1.0)))
            # 配置快照按版本号缓存：每块 deepcopy 一份配置在 100 块/秒时纯属浪费
            # （第一次循环发现版本号变了就会装进来，所以这里先放空）
            hot = {"cfg": None, "ver": -1}
            try:
                with _Out(out_dev, buffer_ms=deadband_ms) as pl:
                    self._publish(out_mode=pl.mode)
                    avoid_chk = 0.0
                    while self._run and not ev.is_set():
                        # 临时忽略的设备清单变了（插拔 / 重连 / 重新启用）→ 结束本次
                        # 会话，让监督线程重连时用回用户配置里原来的设备（v1.11.1）
                        if self._avoid_active():
                            now_chk = time.time()
                            if now_chk - avoid_chk > 1.5:
                                avoid_chk = now_chk
                                if self._avoid_should_clear():
                                    self._clear_avoid()
                                    ev.set()
                                    break
                        # 配置变了（改「启用/直通/目标响度」等）立刻跟着变，
                        # 没变就复用上一份，避免每块 deepcopy
                        ver = self.config.version()
                        if ver != hot["ver"]:
                            hot["ver"] = ver
                            hot["cfg"] = self.config.view()
                        cfg = hot["cfg"]
                        try:
                            item = q.get(timeout=0.05)
                        except queue.Empty:
                            state["underrun"] += 1
                            # 程序增强：主混音暂时没数据，但被提升的程序还在响时，
                            # 不能把它的增强音频一起丢掉——用零块走正常链路，让
                            # 下方的 boost.take() 有机会把它混进来。没有增强目标
                            # 时仍走原来的 silence 淡出，避免欠载处的阶跃咔哒。
                            if boost is not None and boost.has_targets():
                                item = (zeros, False)
                            else:
                                pl.play(guard.silence(blk).astype(np.float32))
                                continue
                        # 采集端会显式标出「这块之前丢过块」→ 接缝必然不连续
                        if isinstance(item, tuple):
                            block, gap = item
                        else:
                            block, gap = item, False

                        x = np.asarray(block, dtype=np.float64)
                        if x.ndim == 1:
                            x = x[:, None]
                        if x.shape[1] != CHANNELS:
                            x = x[:, :CHANNELS] if x.shape[1] > CHANNELS else np.pad(
                                x, ((0, 0), (0, CHANNELS - x.shape[1])))
                        if x.shape[0] != blk:
                            pad = blk - x.shape[0]
                            x = np.pad(x, ((0, max(pad, 0)), (0, 0)))[:blk]
                        if not np.all(np.isfinite(x)):
                            x = np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0)

                        # 程序增强（v1.12.0）：不再静音原会话、也不再在测量前混入副本。
                        # 这里先记下原始主混音块，等响度测量之后再叠加增强副本——
                        # 加在测量前会被 AGC 当成「变响了」再压回去（实测输入 +3.01 dB
                        # → gain −3.01 dB → 输出 −0.00 dB）。
                        main_ref = x

                        # 数字静音（一块全是 0）才是快路径的目标；-0.000001 这种
                        # 底噪块不算，老老实实走完整链路，绝不会漏掉真实声音
                        silent_block = not x.any()
                        quiet = quiet + 1 if silent_block else 0
                        if fast and not silent_block:
                            # 有声音了：清掉静音期留下的滤波器状态，
                            # 否则第一个块会带着陈旧状态出现台阶（咔哒/泵一下）。
                            # 增益只保留「衰减」部分、绝不保留正增益：
                            # 归零的话恢复瞬间会先按 0 dB 放出半秒再压回来，
                            # 听起来就是「一有声音就偏大一下」。
                            fast = False
                            dc.reset()
                            kw.reset()
                            meter.reset()
                            limiter.reset()
                            # 静音期间用户可能改过 EQ：先用最新配置刷新目标，
                            # reset 才会落在「他想要的音色」上，而不是静音前的旧值
                            _eg, _ee = self._eq_targets(cfg)
                            eq.set_targets(_eg, _ee, cfg.get("passthrough", False))
                            eq.reset()
                            dc2.reset()
                            eq2.set_targets(_eg, _ee, cfg.get("passthrough", False))
                            eq2.reset()
                            # guard 也必须 reset：它记着静音前那一块的尾部电平，
                            # 恢复的第一块会被判成「不连续」，于是从那个早已不存在的
                            # 电平淡入 —— 听感就是恢复瞬间「噗」一下。
                            guard.reset()
                            state["warm"] = 0.0
                            state["gain"] = min(0.0, float(state["gain"]))
                            state["fresh"] = True
                            if boost is not None:
                                boost.reset_align()
                        if silent_block and (fast or quiet >= quiet_need):
                            if not fast:
                                fast = True
                                dc.reset()
                                kw.reset()
                                meter.reset()
                                # 清掉前瞻缓冲里的旧音频，别在恢复时吐出一段 2ms 的残响
                                limiter.reset()
                                _eg, _ee = self._eq_targets(cfg)
                                eq.set_targets(_eg, _ee, cfg.get("passthrough", False))
                                eq.reset()
                                dc2.reset()
                                eq2.set_targets(_eg, _ee, cfg.get("passthrough", False))
                                eq2.reset()
                                if boost is not None:
                                    boost.reset_align()
                                guard.reset()
                                state["warm"] = 0.0
                                state["gain"] = min(0.0, float(state["gain"]))
                                state["fresh"] = True
                                state["lufs"] = -70.0
                            pl.play(zeros)
                            now = time.time()
                            if now - last > 0.25:
                                last = now
                                self._publish(lufs=-70.0, gain_db=0.0,
                                              pre_db=state.get("pre_db", 0.0),
                                              win_vol=state.get("win_vol", 1.0),
                                              underrun=state["underrun"],
                                              buffered=q.qsize(),
                                              out_tp_db=None, out_gr_db=0.0,
                                              out_starves=pl.starves,
                                              out_pad_ms=round(pl.min_pad_ms, 1),
                                              boosting=(boost.names()
                                                        if boost is not None else []))
                            continue

                        x = np.clip(x, -4.0, 4.0)
                        x = dc.process(x)

                        # 频率均衡：在测响度之前改音色。目标值变了（拖滑块/开关）
                        # 会先做 80ms 平滑再换系数，所以这里每块调一次是安全的。
                        # 前台程序绑定了音效时，这里自动换成它的预设。
                        _eg, _ee = self._eq_targets(cfg)
                        eq.set_targets(_eg, _ee, cfg.get("passthrough", False))
                        eq2.set_targets(_eg, _ee, cfg.get("passthrough", False))
                        x = eq.process(x)

                        # 测量在增益之前：闭环天然稳定
                        state["lufs"] = float(meter.update(kw.process(x)))
                        state["warm"] += blk / float(SR)
                        state["t"] = float(state.get("t", 0.0)) + blk / float(SR)

                        # 程序增强副本：测量之后才叠加（AGC 看不到它，不会拉回），
                        # 与主链同参数的 dc2/eq2 处理后再与主信号相加，一起过 AGC
                        # 增益与限幅 → 被增强程序最终输出 ×scale（绝对更响）。
                        if boost is not None:
                            extra = boost.take(main_ref)
                            if extra is not None:
                                e = np.clip(extra, -4.0, 4.0)
                                e = dc2.process(e)
                                e = eq2.process(e)
                                x = x + e

                        # 处理前衰减：测量之后、增益/限幅之前把信号降下来。
                        # 效果 = 整体音量下降这么多，同时给限幅器留余量。
                        # 测量不看它，所以「目标响度」的含义不会被它带偏。
                        pre_db = self._num(cfg, "pre_gain_db", 0.0, -40.0, 0.0)
                        pre = float(10.0 ** (pre_db / 20.0)) if pre_db else 1.0
                        state["pre_db"] = pre_db

                        # Windows 音量滑块：先读出增益倍数，放进限幅之前一起处理，
                        # 这样 100%（+10dB）时被限幅器兜住，不会硬削波。
                        # 测量仍是增益前的 x，所以调音量不影响响度判定。
                        now = time.time()
                        if win_vol is not None and (now - state["vol_at"]) >= 0.1:
                            state["vol_at"] = now
                            try:
                                if win_vol.GetMute():
                                    state["vol_scalar"] = 0.0
                                    state["vol_gain"] = 0.0
                                else:
                                    scalar = float(win_vol.GetMasterVolumeLevelScalar())
                                    state["vol_scalar"] = scalar
                                    state["vol_gain"] = volume_curve(
                                        scalar,
                                        self._num(cfg, "winvol_ref", 0.20, 0.02, 0.8),
                                        self._num(cfg, "winvol_max_db", 10.0, 0, 20))
                            except Exception:
                                state["vol_scalar"], state["vol_gain"] = 1.0, 1.0
                        vol_scalar = state["vol_scalar"]
                        vol_gain = state["vol_gain"]
                        state["win_vol"] = vol_scalar

                        if bool(cfg.get("passthrough", False)):
                            # 直通：不做电平调整，原样搬运（排查 / 只要自动静音时用）。
                            # 但仍走同一个限幅器，只是把天花板抬到 0 dBTP：
                            #   · 低于满刻度的样本一个都不改（只拦硬削波）；
                            #   · 链路延迟保持恒定 2ms —— 以前直通走另一条
                            #     soft_limit 路径（没有前瞻），每次切换都会把
                            #     限幅器缓冲里的 2ms 音频吞掉，听起来是轻微跳一下。
                            state["gain"] = 0.0
                            y = apply_gain_ramp(x, pre * vol_gain, state)
                            if limiter.ceiling_db != 0.0:
                                limiter.set_ceiling(0.0)
                            y = limiter.process(y)
                        else:
                            gate = self._num(cfg, "silence_gate_lufs", -60, -90, -20)
                            enabled = bool(cfg.get("enabled", True))
                            auto = str(cfg.get("level_mode", "auto")).lower() != "limit"
                            target = self._num(cfg, "target_lufs", -18, -40, -8)
                            max_att = self._num(cfg, "max_attenuation_db", 20, 0, 40)
                            # 近期峰值护栏（v1.14.12）：每个非直通块都维护历史，
                            # 用最近 window 秒内出现过的最高短期响度判断当前是不是
                            # 「节目内的安静片段」；护栏只在自动电平的正向提升上生效
                            guard_db = self._num(cfg, "boost_guard_db", 8.0, 0.0, 24.0)
                            guard_win = self._num(cfg, "boost_guard_window_s",
                                                  30.0, 2.0, 120.0)
                            hist = state.get("peak_hist")
                            if hist is None:
                                hist = state["peak_hist"] = deque()
                            peak_lufs = peak_track(hist, state["t"], state["lufs"],
                                                   guard_win, gate_lufs=gate)
                            if not enabled or state["lufs"] < gate:
                                desired = 0.0
                            else:
                                # 低电平拐点：比目标低 34dB 以上（默认）完全不提升，
                                # 往上 10dB 内线性恢复——护住底噪，又不至于切掉弱对白
                                knee_db = self._num(cfg, "low_knee_db", 34.0, 0.0, 60.0)
                                knee = (target - knee_db) if knee_db > 0.0 else None
                                desired = desired_gain(
                                    "auto" if auto else "limit", target,
                                    self._num(cfg, "target_range_db", 3, 0, 10),
                                    state["lufs"], max_att,
                                    self._num(cfg, "max_boost_db", 12, 0, 30),
                                    low_knee=knee,
                                    knee_width=self._num(cfg, "low_knee_width_db",
                                                         10.0, 1.0, 40.0),
                                    peak_lufs=peak_lufs, guard_db=guard_db)
                                if state["warm"] < 0.4:
                                    # 升温期（测量窗口还没填满）只允许压、不允许提：
                                    # 以前这段整个按 0 dB 放，响的内容会先大 0.4 秒
                                    desired = min(0.0, desired)

                            attack = self._num(cfg, "gain_attack_ms", 120, 5, 3000) / 1000.0
                            release = self._num(cfg, "gain_release_ms", 900, 50, 8000) / 1000.0
                            debounce = self._num(cfg, "boost_debounce_ms",
                                                 500.0, 0.0, 3000.0) / 1000.0
                            bramp = self._num(cfg, "boost_ramp_ms",
                                              500.0, 0.0, 5000.0) / 1000.0
                            gain = agc_step(state, desired, state["warm"],
                                            blk / float(SR), attack, release, auto,
                                            boost_debounce=debounce, boost_ramp=bramp)

                            # 增益按样本线性过渡：块间没有台阶，就不会有拉链噪声
                            y = apply_gain_ramp(
                                x, pre * float(10.0 ** (gain / 20.0)) * vol_gain,
                                state)
                            # 真峰值限幅（只降增益，不改波形）：天花板按界面上设的
                            # dBTP 走，改了配置立刻生效，不需要重连
                            ceil_db = self._num(cfg, "limiter_ceiling_db", -1.0, -12, 0)
                            if abs(ceil_db - limiter.ceiling_db) > 1e-9:
                                limiter.set_ceiling(ceil_db)
                            y = limiter.process(y)

                        # 只在「真的不连续」时才在块首淡化；连续音频原样通过
                        y = guard.smooth(y, discontinuity=gap)
                        if self.tap is not None:
                            try:
                                self.tap(x, y)   # 抓的是真正送出的（已平滑）
                            except Exception:
                                pass
                        pl.play(np.ascontiguousarray(y, dtype=np.float32))

                        now = time.time()
                        if now - last > 0.25:
                            last = now
                            tp = limiter.last_tp
                            self._publish(lufs=state["lufs"], gain_db=state["gain"],
                                          pre_db=state.get("pre_db", 0.0),
                                          win_vol=state.get("win_vol", 1.0),
                                          out_tp_db=(round(20.0 * np.log10(tp), 1)
                                                     if tp > 1e-6 else None),
                                          out_gr_db=round(limiter.last_gr_db, 1),
                                          underrun=state["underrun"], buffered=q.qsize(),
                                          out_starves=pl.starves,
                                          out_pad_ms=round(pl.min_pad_ms, 1),
                                          boosting=(boost.names()
                                                    if boost is not None else []),
                                          boost_error=(boost.error or None)
                                          if boost is not None else None)
            except Exception:
                self._thread_error = traceback.format_exc()
                self._last_trace = self._thread_error
                ev.set()

        set_timer_resolution()     # 1ms 定时精度：小块长才稳
        t1 = threading.Thread(target=capture, name="Cap", daemon=True)
        t2 = threading.Thread(target=playback, name="Play", daemon=True)
        t1.start()
        t2.start()
        try:
            while self._run and not ev.is_set():
                if not (t1.is_alive() and t2.is_alive()):
                    break
                # 运行途中被远程桌面挤掉（或用户打开/关闭「接管远程桌面」）：
                # 立刻收工回到暂停态，别继续占着 CABLE 和默认输出
                if self._rdp_blocked():
                    ev.set()
                    break
                time.sleep(0.25)
        finally:
            ev.set()
            t1.join(timeout=1.5)
            t2.join(timeout=1.5)
            # 停进程回环采集并把被静音的会话还回去（必须在会话退出前做）
            if boost is not None:
                try:
                    boost.stop()
                except Exception:
                    pass
            restore_timer_resolution()
        self._q = None
        # 工作线程挂了必须把现场抛出去：否则界面永远显示 running=True、
        # 响度永远是初值，而日志里什么都没有（这次排查就是被这个坑的）
        if self._thread_error:
            err_line = self._thread_error.strip().splitlines()[-1][:200]
            for _prefix in ("engine.DeviceBusyError: ", "DeviceBusyError: ",
                            "RuntimeError: "):
                if err_line.startswith(_prefix):
                    err_line = err_line[len(_prefix):]
                    break
            self._publish(running=False, error="音频链路中断：%s" % err_line)
            raise RuntimeError(err_line)

    def diagnostics(self):
        return dict(self.status)
