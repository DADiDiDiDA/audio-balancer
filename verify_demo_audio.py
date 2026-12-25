# -*- coding: utf-8 -*-
"""示范音频回归（v1.14.9）：波形质量 / 主音音高 / WAV 往返 / 缓存复用。

用法：python verify_demo_audio.py
不依赖音频设备，不播放声音（只生成 + 检查文件）。
"""
import os
import sys
import tempfile
import unittest.mock as mock
import wave

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import demo_audio as D  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS  " + name)
    else:
        FAIL += 1
        print("  FAIL  " + name + (("  " + str(extra)) if extra else ""))


def main():
    s = D.build_demo_samples()
    n_expected = int(round(D.DURATION_S * D.SR))
    check("形状 (n, 2)，长度=时长×采样率", s.ndim == 2 and s.shape[1] == 2
          and s.shape[0] == n_expected, s.shape)
    check("float32 且全部有限", s.dtype == np.float32 and bool(np.isfinite(s).all()))
    peak = float(np.max(np.abs(s)))
    check("峰值约 0.32（-10 dBFS 级，偏柔和）", 0.28 <= peak <= 0.36, peak)
    rms = float(np.sqrt(np.mean(s ** 2)))
    check("RMS 非静音（>0.02）", rms > 0.02, round(rms, 4))
    diff = float(np.mean(np.abs(s[:, 0] - s[:, 1])))
    check("左右声道不同（有立体声宽度）", diff > 1e-3, diff)
    check("首 4ms 淡入（幅度 <0.05）",
          float(np.max(np.abs(s[:int(0.004 * D.SR)]))) < 0.05)
    check("尾 4ms 淡出（幅度 <0.05）",
          float(np.max(np.abs(s[-int(0.004 * D.SR):]))) < 0.05)

    # 第一个音应是 C4（261.6 Hz 附近，容差 ±8 Hz）
    seg = s[:int(0.40 * D.SR), 0].astype(np.float64)
    spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
    freqs = np.fft.rfftfreq(len(seg), 1.0 / D.SR)
    peak_f = float(freqs[int(np.argmax(spec))])
    check("第 1 音主频 ≈ C4 (261.6 Hz)", abs(peak_f - 261.63) <= 8, round(peak_f, 1))

    # 中段（约 4.5s 处 E5 659 Hz 附近）与后段能量应不同：旋律不是一段单音持续
    seg_a = s[int(0.15 * D.SR):int(0.35 * D.SR)]
    seg_b = s[int(4.50 * D.SR):int(4.70 * D.SR)]
    ca = float(np.sqrt(np.mean(seg_a ** 2)))
    cb = float(np.sqrt(np.mean(seg_b ** 2)))
    check("不同时段能量不同（旋律起伏/衰减）", abs(ca - cb) > 0.004, (round(ca, 4), round(cb, 4)))

    # WAV 写入 + 读回一致
    tmp = tempfile.mkdtemp(prefix="ab_demo_")
    p = os.path.join(tmp, "demo.wav")
    D.ensure_demo_wav(p)
    with wave.open(p, "rb") as w:
        params = (w.getframerate(), w.getnchannels(), w.getsampwidth())
        nfr = w.getnframes()
        raw = w.readframes(nfr)
    check("wav 头：48000 / 2ch / 16bit", params == (D.SR, 2, 2), params)
    check("wav 帧数一致", nfr == s.shape[0], nfr)
    pcm = np.frombuffer(raw, dtype="<i2").reshape(-1, 2) / 32767.0
    check("wav 读回峰值 ≈ 0.32", 0.28 <= float(np.max(np.abs(pcm))) <= 0.36,
          float(np.max(np.abs(pcm))))
    check("wav 文件大小合理（约 1.8 MB）", 1_500_000 < os.path.getsize(p) < 2_200_000,
          os.path.getsize(p))
    check("duration_ms = 9600", D.duration_ms() == 9600, D.duration_ms())

    # 缓存语义：默认路径已存在 → 不重写（mtime 不变）
    cached = os.path.join(tmp, "cached_demo.wav")
    with mock.patch.object(D, "default_demo_wav_path", return_value=cached):
        p1 = D.ensure_demo_wav()
        m1 = os.path.getmtime(cached)
        sz1 = os.path.getsize(cached)
        p2 = D.ensure_demo_wav()
        check("首次生成写入缓存路径", p1 == cached and os.path.isfile(cached), p1)
        check("第二次命中缓存返回同一路径", p2 == p1, p2)
        check("缓存命中不重写（mtime/size 不变）",
              os.path.getmtime(cached) == m1 and os.path.getsize(cached) == sz1)

    # 写不进去时回落临时目录
    with mock.patch.object(D, "default_demo_wav_path",
                           return_value="/?bad/\x00/demo.wav"):
        p3 = D.ensure_demo_wav()
    check("首选路径不可写时回落临时目录",
          os.path.isfile(p3) and p3 != "/?bad/\x00/demo.wav", p3)

    print()
    print("通过 %d · 失败 %d" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
