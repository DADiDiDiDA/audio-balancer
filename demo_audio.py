# -*- coding: utf-8 -*-
"""示范音频：内置合成的一段轻柔旋律，供用户在设置页试听各项改动。

- 内容：约 9.6 秒的 C 大调柔和琶音旋律（钢琴风主音 + 弦乐感铺底），
  纯 numpy 合成、不用任何外部素材（无版权问题）；
- 格式：48 kHz / 16-bit / 立体声 WAV，峰值约 -9 dBFS（偏柔和：响度均衡压/提、
  EQ、输出设备音量等改动在听感上都能分辨）；
- 生成后缓存到 config_dir()/demo_audio_v1.wav（只读目录等写不进去时回落
  系统临时目录），文件名带算法版本号——以后改旋律换 v2 即可，不用清缓存；
- UI 侧用 winsound.PlaySound 异步播放：走系统默认输出（一般已设为 CABLE），
  也就是经过均衡器的完整处理链。
"""
from __future__ import annotations

import math
import os
import tempfile
import wave

import numpy as np

SR = 48000
CHANNELS = 2
FILE_NAME = "demo_audio_v1.wav"
DURATION_S = 9.6
DURATION_MS = int(round(DURATION_S * 1000))
PEAK = 0.32                     # 归一化峰值（约 -9.9 dBFS）

_NOTE = {
    "C4": 261.63, "D4": 293.66, "E4": 329.63, "F4": 349.23, "G4": 392.00,
    "A4": 440.00, "B4": 493.88, "C5": 523.25, "D5": 587.33, "E5": 659.25,
    "G3": 196.00, "A3": 220.00, "B3": 246.94,
    "C3": 130.81, "D3": 146.83, "E3": 164.81, "F3": 174.61, "G2": 98.00,
    "A2": 110.00, "F2": 87.31,
}
BEAT = 0.45                     # 一拍时长（秒）

# 主旋律（音名, 拍数）：5 小节共 20 拍 = 9.0s，尾音延音到 9.6s
_MELODY = [
    ("C4", 1), ("E4", 1), ("G4", 1), ("C5", 1), ("B4", 1), ("G4", 1),
    ("E4", 1), ("G4", 1), ("A4", 1), ("C5", 1), ("E5", 1), ("D5", 1),
    ("C5", 1), ("A4", 1), ("F4", 1), ("A4", 1), ("G4", 1), ("B4", 1),
    ("D5", 1), ("C5", 2),
]
# 和声铺底（起点拍, 音名）：C - Am - F - G - C
_CHORDS = [
    (0, ("C3", "G3", "E4")),
    (4, ("A2", "E3", "A3")),
    (8, ("F2", "C3", "A3")),
    (12, ("G2", "D3", "G3")),
    (16, ("C3", "G3", "E4")),
]


def _piano_note(freq: float, dur: float, vel: float = 1.0, sr: int = SR) -> np.ndarray:
    """钢琴风单音：6 个泛音按指数衰减 + 极短起音，带 0.7s 自然尾音。"""
    tail = 0.7
    n = int(sr * (dur + tail))
    t = np.arange(n, dtype=np.float64) / sr
    sig = np.zeros(n, dtype=np.float64)
    for k, amp, dec in ((1, 1.00, 2.6), (2, 0.42, 3.4), (3, 0.22, 4.6),
                        (4, 0.12, 5.8), (5, 0.07, 7.0), (6, 0.04, 8.2)):
        if freq * k > sr * 0.45:
            break
        sig += amp * np.sin(2.0 * math.pi * freq * k * t) * np.exp(-dec * t)
    att = np.clip(t / 0.005, 0.0, 1.0)
    gate = np.where(t <= dur, 1.0, np.exp(-(t - dur) * 8.0))
    return sig * att * gate * 0.5 * vel


def _pad(freqs, dur: float, sr: int = SR, detune: float = 0.0015) -> np.ndarray:
    """弦乐感铺底：每个音双份轻微失谐 + 慢起慢落。"""
    n = int(sr * dur)
    t = np.arange(n, dtype=np.float64) / sr
    out = np.zeros(n, dtype=np.float64)
    for i, f in enumerate(freqs):
        for det in (1.0 - detune, 1.0 + detune):
            ph = 2.0 * math.pi * f * det * t + 0.7 * i
            out += np.sin(ph) * 0.22 + 0.06 * np.sin(2.0 * ph)
    env = np.clip(t / 0.35, 0.0, 1.0) * np.clip((dur - t) / 0.4, 0.0, 1.0)
    return out * env * (0.35 / max(1, len(freqs)))


def duration_ms() -> int:
    return DURATION_MS


def build_demo_samples(sr: int = SR) -> np.ndarray:
    """生成示范旋律：返回 (n, 2) float32，峰值约 PEAK。"""
    total = int(round(DURATION_S * sr))
    buf = np.zeros((total, CHANNELS), dtype=np.float64)

    def _add(start_s: float, mono: np.ndarray, pan: float = 0.0) -> None:
        """pan -1..1（等功率声像）；把 mono 混入 buf，越界裁掉。"""
        s = int(round(start_s * sr))
        e = min(total, s + len(mono))
        if e <= s or s < 0:
            return
        gl = math.sqrt(0.5 * (1.0 - pan)) * 1.41421356
        gr = math.sqrt(0.5 * (1.0 + pan)) * 1.41421356
        seg = mono[:e - s]
        buf[s:e, 0] += seg * gl
        buf[s:e, 1] += seg * gr

    # 主旋律（居中；乐句中间略微加强）
    beat = 0.0
    n_m = len(_MELODY)
    for i, (name, beats) in enumerate(_MELODY):
        vel = 0.86 + 0.14 * math.sin(math.pi * i / max(1, n_m - 1))
        _add(beat * BEAT, _piano_note(_NOTE[name], beats * BEAT, vel, sr), pan=0.0)
        beat += beats

    # 和声铺底（左右声道放不同和弦音，略有宽度）
    for start_beat, names in _CHORDS:
        freqs = [_NOTE[nm] for nm in names]
        dur = 4 * BEAT + 0.28
        _add(start_beat * BEAT, _pad(freqs[:2], dur, sr), pan=-0.45)
        _add(start_beat * BEAT, _pad(freqs[1:], dur, sr), pan=0.45)

    # 首尾 10ms 淡入淡出，防爆音
    fade = max(1, int(0.01 * sr))
    ramp = np.linspace(0.0, 1.0, fade)
    buf[:fade] *= ramp[:, None]
    buf[-fade:] *= ramp[::-1][:, None]

    peak = float(np.max(np.abs(buf))) if total else 0.0
    if peak > 0:
        buf *= PEAK / peak
    return buf.astype(np.float32)


def _write_wav(path: str, sr: int = SR) -> None:
    samples = build_demo_samples(sr)
    pcm = np.clip(samples, -1.0, 1.0)
    pcm = (pcm * 32767.0).astype("<i2")
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    try:
        with wave.open(tmp, "wb") as w:
            w.setnchannels(CHANNELS)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(pcm.tobytes())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _cached_ok(path: str) -> bool:
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 4096
    except OSError:
        return False


def default_demo_wav_path() -> str:
    """首选的缓存位置：配置目录下；拿不到目录时给系统临时目录。"""
    try:
        from config import config_dir
        base = config_dir()
        if base:
            return os.path.join(base, FILE_NAME)
    except Exception:
        pass
    return os.path.join(tempfile.gettempdir(), "AudioBalancer_" + FILE_NAME)


def ensure_demo_wav(path: str | None = None) -> str:
    """确保示范音频 WAV 存在并返回路径。

    path=None：优先用 config_dir()/demo_audio_v1.wav（已存在直接复用），
    写失败（只读目录等）回落系统临时目录；指定 path 时总是重新生成。
    """
    if path is not None:
        _write_wav(path)
        return path
    cands = [default_demo_wav_path(),
             os.path.join(tempfile.gettempdir(), "AudioBalancer_" + FILE_NAME)]
    seen = set()
    last_exc: Exception | None = None
    for p in cands:
        if p in seen:
            continue
        seen.add(p)
        if _cached_ok(p):
            return p
        try:
            _write_wav(p)
            return p
        except Exception as exc:      # 只读 / 目录不可建 → 试下一个
            last_exc = exc
    raise RuntimeError("没法写入示范音频文件：%s" % (last_exc or "未知原因"))
