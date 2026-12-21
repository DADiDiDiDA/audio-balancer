# -*- coding: utf-8 -*-
"""看门狗卡死日志节流回归（核心进程 main.py 的 watchdog）。

修复前：控制线程卡住时 watchdog 每 5 秒写一条「卡在…已 N 秒」，一次长时间
卡死（会话枚举可卡几分钟）会把日志刷出几百行相同内容，1MB 轮转后真正的
诊断信息反而被挤掉。修复后：进入卡死记 1 条 → 每 60 秒补 1 条 → 恢复记收尾。
"""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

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


class _Guard:
    ticks = 42
    default_name = "CABLE Input"
    restored = 3
    error = ""


def _runner(mm, t0, mode, repeat=60.0):
    """模拟看门狗心跳序列。

    mode="ok"    —— 每次 tick 都刷新 PHASE.since（等价控制线程每次循环正常推进）
    mode="stuck" —— PHASE.since 停留在 t0（控制线程卡死），tick 累计到 70s
    mode="stuck300" —— 卡死 300s
    mode="recover"—— 先正常 20s，再卡死 60s，再恢复
    """
    mm._WD_STUCK_REPEAT = repeat
    mm.PHASE["since"] = t0            # 重置相位起点：模块导入时是真实系统时间
    logs = []
    orig_log = mm.log
    mm.log = lambda m: logs.append(m)
    try:
        g = _Guard()
        lg, lsl, lh = False, 0.0, t0
        now = t0
        for step in range(40):
            now += 5
            # 按 mode 刷新相位（等价控制线程 set_phase 推进）
            if mode == "ok":
                mm.PHASE["since"] = now
            elif mode == "stuck":
                if now - t0 > 70:
                    mm.PHASE["since"] = now        # 70 秒后恢复
            elif mode == "stuck300":
                if now - t0 > 300:
                    mm.PHASE["since"] = now
            elif mode == "recover":
                if now - t0 <= 20 or now - t0 > 80:
                    mm.PHASE["since"] = now        # 前20s 正常，60s 卡死，之后恢复
            got = mm.watchdog_tick(g, lg, lsl, lh, now)
            lg, lsl, lh, ls = got
            for m in ls:
                logs.append(m)
        return logs
    finally:
        mm.log = orig_log


def main():
    import main as mm
    t0 = 1000.0

    print("== 1) 正常心跳：每 30 秒一条 ==")
    logs = _runner(mm, t0, "ok")
    hb = [m for m in logs if m.startswith("心跳")]
    check("正常时每 30 秒一条心跳", len(hb) >= 1, len(hb))
    check("心跳含阶段 idle", any("阶段=idle" in h for h in hb), hb[:2])
    check("正常心跳不带卡死行", not any("卡" in m for m in logs), logs[:3])

    print("\n== 2) 卡死节流：只记 1 条进入 + 每 60 秒 1 条进度 ==")
    logs = _runner(mm, t0, "stuck")
    stuck = [m for m in logs if "卡死" in m or "卡在" in m]
    enters = [m for m in logs if m.startswith("控制线程卡在")]
    repeated = [m for m in logs if m.startswith("控制线程仍在")]
    recovered = [m for m in logs if "恢复" in m]
    check("卡死期间不刷屏：总卡死行数 <= 4", len(stuck) <= 4, len(stuck))
    check("进入卡死只记 1 条", len(enters) == 1, len(enters))
    check("进度行按 60 秒节流（70 秒最多 1 条补记）", len(repeated) <= 1, len(repeated))
    check("恢复后补 1 条收尾", len(recovered) == 1, len(recovered))

    print("\n== 3) 长卡死（300 秒）不把日志刷爆 ==")
    logs = _runner(mm, t0, "stuck300")
    stuck_n = sum(1 for m in logs if ("卡在" in m or "卡死" in m))
    # 300s / 60s 节流 ≈ 5 条进入+进度，绝不会 60 条
    check("300 秒卡死日志数远小于 秒数/5", stuck_n <= 8, stuck_n)

    print("\n== 4) 恢复场景：卡死后恢复只记收尾 ==")
    logs = _runner(mm, t0, "recover")
    enters = [m for m in logs if m.startswith("控制线程卡在")]
    recovered = [m for m in logs if "恢复" in m]
    check("进入卡死 1 条", len(enters) == 1, len(enters))
    check("恢复 1 条", len(recovered) == 1, len(recovered))
    check("恢复后再无卡死行", not any("卡死" in m for m in logs[logs.index(recovered[0]):]))

    print("\n== 4) 相位记录：engine.start 阶段存在 ==")
    src = open(mm.__file__, encoding="utf-8").read()
    check("engine.start 前有 set_phase", "set_phase(\"engine.start\")" in src)
    check("主循环等待期标 idle",
          "while not stop.is_set():\n            set_phase(\"idle\")" in src)

    print()
    print(f"TOTAL {PASS + FAIL}  PASS {PASS}  FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())