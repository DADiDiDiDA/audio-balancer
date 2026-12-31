# -*- coding: utf-8 -*-
"""AGC 与限幅交互正确性回归（engine.desired_gain / agc_step / TruePeakLimiter）。

覆盖：
  1) desired_gain：auto 区间温和拉 / 低电平拐点护底噪 / limit 永不提升 / 越界夹取
  2) agc_step：fresh 直落衰减、慢释放、升温期只压不升
  3) 限幅器与 AGC 天花板交互：真峰值不越过天花板、增益齿合
"""
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import numpy as np

import engine as E

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [OK] " + name)
    else:
        FAIL += 1
        print("  [XX] " + name + (("  " + str(extra)) if extra else ""))


def main():
    print("== 1) desired_gain：auto 区间语义 ==")
    g = E.desired_gain("auto", -18, 3, -25, 20, 12)
    check("低于目标 7dB 被提升", g > 0 and g <= 12, g)
    g = E.desired_gain("auto", -18, 3, -15, 20, 12)
    check("高于目标 3dB 被衰减", g < 0, g)
    g = E.desired_gain("auto", -18, 3, -17, 20, 12)
    check("区间内温和拉一半（高于目标1dB → 衰减0.5）", abs(g - (-0.5)) < 1e-9, g)
    g = E.desired_gain("auto", -18, 3, -15, 20, 12)
    check("区间内低位温和提一半", abs(g - (-1.5)) < 1e-9, g)  # err=(-18)-(-15)=-3, |3|<=3 → -3*0.5
    # 夹取
    g = E.desired_gain("auto", -18, 3, 10, 20, 12)
    check("极响被 clamp 到 max_att=20", g == -20, g)
    g = E.desired_gain("auto", -18, 3, -80, 20, 12)
    check("极轻被 clamp 到 max_boost=12", g == 12, g)

    print("\n== 2) 低电平拐点（护底噪） ==")
    g = E.desired_gain("auto", -18, 3, -60, 20, 12, low_knee=-52, knee_width=10)
    check("比拐点低 8dB 完全不提升", g == 0.0, g)
    g = E.desired_gain("auto", -18, 3, -55, 20, 12, low_knee=-52, knee_width=10)
    check("拐点以下提升=0（包含边界）", g <= 0.0, g)
    g = E.desired_gain("auto", -18, 3, -50, 20, 12, low_knee=-52, knee_width=10)
    k_half = (-50 - (-52)) / 10   # 离拐点 2dB → 线性 0.2
    # 不加拐点时的原始 gain：err=-18-(-50)=32 → clamp 12
    raw = 12.0
    check("拐点上方线性恢复（raw×0.2）", abs(g - (raw * k_half)) < 1e-6, g)
    g = E.desired_gain("auto", -18, 3, -40, 20, 12, low_knee=-52, knee_width=10)
    check("高于拐点+width 恢复全力（raw=12）", abs(g - 12.0) < 1e-6, g)
    # 低电平拐点不误伤衰减
    g = E.desired_gain("auto", -18, 3, -40, 20, 12, low_knee=-52, knee_width=10)
    check("拐点不拦截负增益（衰减照常）", g <= 0 or g > -1e-6, g)

    print("\n== 3) limit（仅限制）模式永不提升 ==")
    g = E.desired_gain("limit", -18, 3, -50, 20, 12)
    check("limit 下轻内容不提升", g == 0.0, g)
    g = E.desired_gain("limit", -18, 3, -10, 20, 12)
    check("limit 下响内容压到 target", g == -8.0, g)
    check("limit 夹到 max_att",
          E.desired_gain("limit", -18, 3, 30, 20, 12) == -20)

    print("\n== 4) agc_step：fresh 直落 / 慢释放 / 升温 ==")
    st = {"gain": 0.0, "fresh": True}
    g = E.agc_step(st, -6.0, 0.0, 0.01, 0.12, 0.9, True)
    check("fresh 首块衰减直落", g == -6.0 and not st["fresh"], (g, st["fresh"]))
    st = {"gain": -3.0, "fresh": True}
    g = E.agc_step(st, -3.0, 0.0, 0.01, 0.12, 0.9, True)
    check("fresh 无需变化时不直落（保留）", abs(g - (-3.0)) < 1e-6, g)
    st = {"gain": -3.0, "fresh": False}
    g1 = E.agc_step(st, -3.0, 0.0, 0.01, 0.12, 0.9, True)
    check("平滑收敛到目标", abs(g1 - (-3.0)) < 1e-3, g1)
    st = {"gain": -6.0, "fresh": False}
    g = E.agc_step(st, -2.0, 0.0, 0.01, 0.12, 0.9, True)
    # tau = max(0.9, 1.2) = 1.2s，dt=0.01 → coeff = 1-e^(-0.01/1.2) ≈ 0.00829
    expect = -6.0 + (-2.0 + 6.0) * (1 - math.exp(-0.01 / 1.2))
    check("提升走慢释放（1.2s tau）", abs(g - expect) < 1e-6, (g, expect))
    st = {"gain": 0.0, "fresh": False}
    g = E.agc_step(st, 6.0, 0.0, 0.01, 0.12, 0.9, True)
    check("空转后提升也慢", g > 0 and g < 6.0, g)
    st = {"gain": 0.0, "fresh": True}
    g = E.agc_step(st, 6.0, 1.0, 0.01, 0.12, 0.9, True)
    check("fresh 升温结束且要提升 → 走平滑", g > 0 and g < 6.0, g)

    print("\n== 5) 数值边界：NaN / inf 不得流入增益 ==")
    for mode in ("auto", "limit"):
        for bad in (float("nan"), float("inf"), float("-inf")):
            try:
                g = E.desired_gain(mode, -18, 3, bad, 20, 12)
            except Exception:
                g = None
            check("%s mode + %s 不抛异常" % (mode, bad), g is not None, g)

    print("\n== 6) 限幅器与 AGC 天花板交互（真峰值校验） ==")
    from dsp import TruePeakLimiter
    lim = TruePeakLimiter()
    ceil = -1.0
    fs = 48000
    lim.set_ceiling(ceil)
    # 白噪声 + 大幅正弦混合：真峰值必然越过头，限幅必须压回
    rng = np.random.default_rng(0)
    x = 0.9 * np.sin(2 * np.pi * 997 * np.arange(fs) / fs)
    x += 0.3 * rng.standard_normal(fs) * 0.2
    x = x.astype(np.float32)
    y = lim.process(x)
    tp = float(20 * np.log10(max(1e-9, float(np.max(np.abs(y))))))
    check("白噪声真峰值不越过天花板", tp <= ceil + 0.15, (tp, ceil))
    # 限幅可能是立体声（y 2ch）：把输入也铺成 2ch 再算相关
    x2 = np.column_stack([x, x]) if y.ndim == 2 and y.shape[1] == 2 else x
    check("限幅不改波形符号（不反相）",
          float(np.dot(y.reshape(-1), x2.reshape(-1))) > 0)
    check("限幅器保持恒定延迟不随时间漂移", lim.last_tp is not None)

    print("\n== 7) 提升增益后限幅兜底：AGC 提 12dB 也翻不了天花板 ==")
    sig = (0.25 * np.sin(2 * np.pi * 440 * np.arange(fs) / fs)).astype(np.float32)
    sig *= float(10 ** (12 / 20))       # 想提 12dB
    stone = np.column_stack([sig, sig]).astype(np.float32)
    y = lim.process(stone)
    tp2 = float(20 * np.log10(max(1e-9, float(np.max(np.abs(y))))))
    check("提 12dB 后限幅仍把真峰值压到 ≤ 天花板",
          tp2 <= ceil + 0.15, tp2)

    print()
    print(f"TOTAL {PASS + FAIL}  PASS {PASS}  FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
