# -*- coding: utf-8 -*-
"""v1.14.12 回归：近期峰值提升护栏 + 提升去抖/软起 + 配置默认值。

覆盖：
  1) desired_gain：近期峰值护栏只拦正向提升（节目内安静片段不再被拉大），
     整段偏小声（峰值同步偏低）仍照常提升；衰减/仅限制/关闭护栏行为不变
  2) peak_track：只记有声块、按窗口过期、静音不顶掉峰值、NaN 安全
  3) agc_step：提升去抖（需连续观察）、软起（前段只走 30%）、
     衰减与从衰减中恢复不受影响、旧 fresh 语义不变
  4) 场景仿真：对白(-16) → BGM 垫底(-36) → 对白(-16) 时 BGM 段增益不转正；
     整段均匀偏小声(-36)仍会提升到目标附近；安静超过记忆时长后恢复提升
  5) 配置默认值存在且可关闭；版本号 ≥ 1.14.12
"""
import math
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from collections import deque

import engine as E
import config as C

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
    T, R, ATT, BOOST = -23.0, 3.0, 25.0, 10.0
    KNEE, KW = T - 34.0, 10.0

    print("== 1) desired_gain：近期峰值护栏 ==")
    base = E.desired_gain("auto", T, R, -36.0, ATT, BOOST, low_knee=KNEE, knee_width=KW)
    check("无护栏：-36 相对目标 -23 提升到上限 +10", abs(base - 10.0) < 1e-9, base)
    g = E.desired_gain("auto", T, R, -36.0, ATT, BOOST, low_knee=KNEE, knee_width=KW,
                       peak_lufs=-16.0, guard_db=8.0)
    check("峰值 -16（落差 20dB>8）：安静段落提升封顶 0", g == 0.0, g)
    g = E.desired_gain("auto", T, R, -36.0, ATT, BOOST, low_knee=KNEE, knee_width=KW,
                       peak_lufs=-36.0, guard_db=8.0)
    check("峰值 -36（落差 0）：整段偏小声照常提升 +10", abs(g - 10.0) < 1e-9, g)
    g = E.desired_gain("auto", T, R, -36.0, ATT, BOOST, low_knee=KNEE, knee_width=KW,
                       peak_lufs=-28.0, guard_db=8.0)
    check("落差恰等于护栏（8dB）：不算超限，仍允许提升", abs(g - 10.0) < 1e-9, g)
    g = E.desired_gain("auto", T, R, -36.0, ATT, BOOST, low_knee=KNEE, knee_width=KW,
                       peak_lufs=-27.9, guard_db=8.0)
    check("落差 8.1dB>8：提升封顶 0", g == 0.0, g)
    g = E.desired_gain("auto", T, R, -36.0, ATT, BOOST, low_knee=KNEE, knee_width=KW,
                       peak_lufs=-16.0, guard_db=0.0)
    check("guard_db=0 关闭护栏：仍 +10", abs(g - 10.0) < 1e-9, g)
    g = E.desired_gain("auto", T, R, -36.0, ATT, BOOST, low_knee=KNEE, knee_width=KW,
                       peak_lufs=None, guard_db=8.0)
    check("峰值历史为空（启动/长静音后）：不拦提升", abs(g - 10.0) < 1e-9, g)
    # 区间内的一半提升同样受护栏约束
    g = E.desired_gain("auto", T, R, -24.5, ATT, BOOST, peak_lufs=-10.0, guard_db=8.0)
    check("区间内 +0.75 的半量提升：落差大时也封顶 0", g == 0.0, g)
    g = E.desired_gain("auto", T, R, -24.5, ATT, BOOST, peak_lufs=-26.0, guard_db=8.0)
    check("区间内半量提升：落差小时保留（+0.75）", abs(g - 0.75) < 1e-9, g)
    # 衰减不受护栏影响
    g = E.desired_gain("auto", T, R, -16.0, ATT, BOOST, peak_lufs=-10.0, guard_db=8.0)
    check("过响内容衰减不受护栏影响（-7）", abs(g - (-7.0)) < 1e-9, g)
    g = E.desired_gain("limit", T, R, -36.0, ATT, BOOST,
                       peak_lufs=-16.0, guard_db=8.0)
    check("仅限制模式本来就不提升", g == 0.0, g)
    g = E.desired_gain("auto", T, R, -36.0, ATT, BOOST, low_knee=KNEE, knee_width=KW,
                       peak_lufs=float("nan"), guard_db=8.0)
    check("peak 为 NaN 不抛异常（按不拦处理）", abs(g - 10.0) < 1e-9, g)

    print("\n== 2) peak_track：只记有声块 / 窗口过期 ==")
    hist = deque()
    p = E.peak_track(hist, 0.0, -36.0, 30.0, gate_lufs=-60.0)
    check("首个有声块成为峰值", p == -36.0, p)
    p = E.peak_track(hist, 1.0, -16.0, 30.0, gate_lufs=-60.0)
    check("更高响度刷新峰值", p == -16.0, p)
    p = E.peak_track(hist, 5.0, -45.0, 30.0, gate_lufs=-60.0)
    check("安静块不顶掉之前的高峰值", p == -16.0, p)
    p = E.peak_track(hist, 6.0, -70.0, 30.0, gate_lufs=-60.0)
    check("低于门限的静音块不入账，峰值保持", p == -16.0, p)
    p = E.peak_track(hist, 31.5, -40.0, 30.0, gate_lufs=-60.0)
    check("峰值过期（1.0s 的 -16 距今 30.5s > 30s）：只剩近期 -40 与 -45 的最高值",
          p == -40.0, p)
    hist2 = deque()
    E.peak_track(hist2, 0.0, -16.0, 30.0, gate_lufs=-60.0)
    p = E.peak_track(hist2, 40.0, -70.0, 30.0, gate_lufs=-60.0)
    check("静音超过记忆时长：历史清空返回 None", p is None, p)
    p = E.peak_track(hist2, 41.0, float("nan"), 30.0, gate_lufs=-60.0)
    check("NaN 响度不入账、不抛异常", p is None, p)
    check("历史长度受窗口约束（≤ 窗口内块数）",
          len(hist2) == 0, len(hist2))

    print("\n== 3) agc_step：提升去抖与软起 ==")
    st = {"gain": 0.0, "fresh": False}
    for _ in range(49):
        g = E.agc_step(st, 6.0, 5.0, 0.01, 0.06, 0.5, True,
                       boost_debounce=0.5, boost_ramp=0.0)
    check("去抖期 0.49s 内不提升", g == 0.0 and st["gain"] == 0.0, g)
    g = E.agc_step(st, 6.0, 5.0, 0.01, 0.06, 0.5, True,
                   boost_debounce=0.5, boost_ramp=0.0)
    check("连续 0.50s 后开始提升", g > 0.0, g)
    # 中途不需要提升 → 计时清零
    st = {"gain": 0.0, "fresh": False}
    for _ in range(30):
        E.agc_step(st, 6.0, 5.0, 0.01, 0.06, 0.5, True, boost_debounce=0.5)
    E.agc_step(st, 0.0, 5.0, 0.01, 0.06, 0.5, True, boost_debounce=0.5)
    check("中断后计时清零", st["boost_wait"] == 0.0, st.get("boost_wait"))
    g = 0.0
    for _ in range(40):
        g = E.agc_step(st, 6.0, 5.0, 0.01, 0.06, 0.5, True, boost_debounce=0.5)
    check("断续的安静片段累计不够 0.5s 不提升", g == 0.0, g)
    # 衰减 & 从衰减恢复不受去抖影响
    st = {"gain": 0.0, "fresh": False}
    g = E.agc_step(st, -8.0, 5.0, 0.01, 0.06, 0.5, True,
                   boost_debounce=0.5, boost_ramp=0.5)
    check("衰减立即生效（去抖/软起不拦压）", g < 0.0, g)
    st = {"gain": -6.0, "fresh": False}
    g = E.agc_step(st, 0.0, 5.0, 0.01, 0.06, 0.5, True,
                   boost_debounce=0.5, boost_ramp=0.5)
    check("从衰减恢复到 0 不受去抖阻塞（立即回升）", g > -6.0 and g < 0.0, g)
    # 软起：确认提升后的前段只走 30%
    st1 = {"gain": 0.0, "fresh": False}
    g_plain = E.agc_step(st1, 6.0, 5.0, 0.01, 0.06, 0.5, True)
    st2 = {"gain": 0.0, "fresh": False}
    g_ramp = E.agc_step(st2, 6.0, 5.0, 0.01, 0.06, 0.5, True,
                        boost_debounce=0.0, boost_ramp=0.5, ramp_scale=0.3)
    check("软起首块只有无软起时的约 30%",
          abs(g_ramp - g_plain * 0.3) < 1e-9, (g_ramp, g_plain))
    st3 = {"gain": 0.0, "fresh": False}
    for _ in range(60):
        g = E.agc_step(st3, 6.0, 5.0, 0.01, 0.06, 0.5, True,
                       boost_debounce=0.0, boost_ramp=0.5, ramp_scale=0.3)
    plain = 0.0
    for _ in range(60):
        plain = plain + (6.0 - plain) * (1 - math.exp(-0.01 / 1.2))
    check("软起 0.5s 后按满额目标继续追（慢于无软起）",
          0.0 < g < plain, (g, plain))
    # fresh 语义保持
    st = {"gain": 0.0, "fresh": True}
    g = E.agc_step(st, -6.0, 0.0, 0.01, 0.06, 0.5, True,
                   boost_debounce=0.5, boost_ramp=0.5)
    check("fresh 首块衰减直落不受新参数影响", g == -6.0 and not st["fresh"], g)
    # auto=False 时新参数不参与
    st = {"gain": 0.0, "fresh": False}
    g = E.agc_step(st, 6.0, 5.0, 0.01, 0.06, 0.5, False,
                   boost_debounce=0.5, boost_ramp=0.5)
    check("auto=False 时不走去抖/软起（仅限制不会出现正提升）", g > 0.0, g)

    print("\n== 4) 场景仿真：对白 -16 → BGM -36 → 对白 -16 ==")

    def simulate(segs, guard_db=8.0, guard_win=30.0, debounce=0.5,
                 ramp=0.5, target=T, rng=R, max_boost=BOOST,
                 knee_db=34.0, knee_w=10.0, rel=0.5, att_ms=60):
        st = {"gain": 0.0, "fresh": False}
        hist = deque()
        t = 0.0
        dt = 0.01
        res = []
        for lufs, dur in segs:
            n = int(round(dur / dt))
            seg_out = []
            for _ in range(n):
                p = E.peak_track(hist, t, lufs, guard_win, gate_lufs=-60.0)
                if lufs < -60.0:
                    # 与引擎一致：低于静音门限直接 0 增益（不走 desired_gain）
                    d = 0.0
                else:
                    d = E.desired_gain(
                        "auto", target, rng, lufs, ATT, max_boost,
                        low_knee=(target - knee_db) if knee_db > 0 else None,
                        knee_width=knee_w, peak_lufs=p, guard_db=guard_db)
                g = E.agc_step(st, d, 5.0, dt, att_ms / 1000.0, rel, True,
                               boost_debounce=debounce, boost_ramp=ramp)
                seg_out.append((g, lufs + g))
                t += dt
            res.append(seg_out)
        return res

    out = simulate([(-16.0, 3.0), (-36.0, 3.0), (-16.0, 3.0)])
    g_dlg1 = out[0][-1][0]
    check("对白段被压到目标附近（增益约 -7）", abs(g_dlg1 - (-7.0)) < 0.5, g_dlg1)
    bgm_gains = [g for g, _y in out[1]]
    bgm_max = max(bgm_gains)
    check("BGM 垫底段增益全程不转正（不再 +10dB 拉大）", bgm_max <= 1e-6, bgm_max)
    bgm_out_end = out[1][-1][1]
    check("BGM 段输出仍在原响度附近（约 -36）",
          abs(bgm_out_end - (-36.0)) < 1.2, bgm_out_end)
    check("对白回来后重新压回目标（-23 附近）",
          abs(out[2][-1][1] - (-23.0)) < 3.0, out[2][-1][1])
    # 对照：关闭护栏时同场景 BGM 会被拉高（证明护栏就是差异来源）
    out_off = simulate([(-16.0, 3.0), (-36.0, 3.0)], guard_db=0.0)
    bgm_off_max = max(g for g, _y in out_off[1])
    check("对照（护栏关闭）：BGM 段增益仍会升到 +6 以上", bgm_off_max > 6.0,
          bgm_off_max)

    out_q = simulate([(-36.0, 10.0)])
    q_gain = out_q[0][-1][0]
    check("整段均匀偏小声：10s 后照常提升（约 +9）", q_gain > 6.0, q_gain)
    check("整段均匀偏小声：输出被拉到目标附近（±4 LU）",
          abs(out_q[0][-1][1] - T) < 4.0, out_q[0][-1][1])
    out_w = simulate([(-36.0, 1.0), (-70.0, 40.0), (-36.0, 8.0)])
    after_sil = out_w[2]
    check("静音超过记忆时长：旧峰值过期，新内容重新允许提升",
          max(g for g, _y in after_sil) > 1.0, max(g for g, _y in after_sil))

    print("\n== 5) 配置默认值 / 版本 ==")
    for k, v in (("boost_guard_db", 8.0), ("boost_guard_window_s", 30.0),
                 ("boost_debounce_ms", 500.0), ("boost_ramp_ms", 500.0)):
        check("DEFAULTS 含 %s=%s" % (k, v), C.DEFAULTS.get(k) == v, C.DEFAULTS.get(k))
    tmp = tempfile.mkdtemp(prefix="ab_guard_")
    cfg = C.Config(path=os.path.join(tmp, "t.json"))
    check("新配置读取护栏默认 8dB", float(cfg.get("boost_guard_db")) == 8.0)
    cfg.update({"boost_guard_db": 0.0, "boost_guard_window_s": 45.0})
    check("护栏可关闭（0）且窗口可调",
          cfg.get("boost_guard_db") == 0.0 and cfg.get("boost_guard_window_s") == 45.0)
    import presets
    check("版本号 ≥ 1.14.12", presets.VERSION >= "1.14.12", presets.VERSION)
    src = open(E.__file__, encoding="utf-8").read()
    check("引擎已接线 peak_track / desired_gain 护栏参数",
          "peak_track(hist" in src and "peak_lufs=peak_lufs, guard_db=guard_db" in src)
    check("引擎已接线 agc_step 去抖/软起",
          "boost_debounce=debounce, boost_ramp=bramp" in src)

    print()
    print(f"TOTAL {PASS + FAIL}  PASS {PASS}  FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
