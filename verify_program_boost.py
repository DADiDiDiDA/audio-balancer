# -*- coding: utf-8 -*-
"""程序增强回归：枪战音效预设 / 前台自动切 EQ / 进程级回环（v1.10.16）。

用法：python verify_program_boost.py
不依赖真实播放：进程回环只验证激活与读接口（自身流=静音）。
"""
import os
import sys
import tempfile
import time
import unittest.mock as mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import numpy as np  # noqa: E402

import config as config_mod  # noqa: E402
import presets  # noqa: E402
import procloop  # noqa: E402
from engine import Engine  # noqa: E402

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


tmp = tempfile.mkdtemp(prefix="ab_boost_verify_")

print("== 1) 枪战音效预设 ==")
spec = presets.EQ_PRESET_MAP.get("枪战音效")
check("EQ 预设表里有「枪战音效」", spec is not None)
if spec:
    check("10 段增益", len(spec) == 10, len(spec))
    check("每段都在 ±12 dB 内", all(abs(v) <= 12.0 for v in spec), spec)
    check("抬中频（脚步声）且不抬高频刺耳段",
          spec[5] > 0 and spec[6] > 0 and spec[8] <= 0 and spec[9] < 0, spec)
check("说明里有「脚步」",
      any("脚步" in d for n, _s, d in presets.EQ_PRESETS if n == "枪战音效"))

print("== 2) 引擎：前台程序绑定音效时自动切 EQ ==")
cfg = config_mod.Config(path=os.path.join(tmp, "config.json"))
eng = Engine(cfg)
fg = {"name": ""}
eng.set_foreground_getter(lambda: fg["name"])
view = cfg.view()
g, en = eng._eq_targets(view)
check("无前台：用用户自己的 EQ",
      g == view.get("eq_gains") and en == bool(view.get("eq_enabled")))
fg["name"] = "valorant-win64-shipping.exe"
g, en = eng._eq_targets(view)
check("无畏契约在前台：套「枪战音效」且强制启用",
      g == spec and en is True, (g, en))
fg["name"] = "chrome.exe"
g, en = eng._eq_targets(view)
check("其它程序前台：恢复用户 EQ", g == view.get("eq_gains"))
v_off = dict(view)
v_off["eq_enabled"] = False
fg["name"] = "valorant-win64-shipping.exe"
_g, en = eng._eq_targets(v_off)
check("用户关了 EQ 也照样为前台的它开音效", en is True)
v_bad = dict(view)
v_bad["program_effect_map"] = {"valorant-win64-shipping.exe": "不存在"}
g, en = eng._eq_targets(v_bad)
check("配置写坏（未知音效名）回退用户 EQ", g == view.get("eq_gains"))
eng.set_foreground_getter(None)
g, en = eng._eq_targets(view)
check("未接前台来源时回退用户 EQ", g == view.get("eq_gains"))

print("== 3) 自动静音关掉时前台仍持续更新（程序音效依赖） ==")
import muter as M  # noqa: E402
_old = M.foreground_info
M.foreground_info = lambda: ("valorant-win64-shipping.exe", 999)
try:
    c3 = config_mod.Config(path=os.path.join(tmp, "c3.json"))
    c3.set("mute_enabled", False, force=True)
    mu = M.Muter(c3)
    mu.foreground = ""
    _now = time.time()
    mu._last_meter = _now
    mu._last_enum = _now
    mu.tick(_now)
    check("mute_enabled=False 也更新 foreground",
          mu.foreground == "valorant-win64-shipping.exe", mu.foreground)
finally:
    M.foreground_info = _old

print("== 4) 进程级回环（Application Loopback） ==")
check("本机支持进程回环", procloop.available())
pid = os.getpid()
check("find_pids 能找到自己",
      pid in procloop.find_pids(os.path.basename(sys.executable)))
check("tree_pids 含自己", pid in procloop.tree_pids(pid))
if procloop.available():
    pl = procloop.ProcessLoopback(pid)
    ok = pl.start(2.5)
    check("进程回环激活并启动（自身，静音流）", ok, pl.error)
    arr = pl.read(1600)
    check("read 返回 (frames,2) float32",
          arr.shape == (1600, 2) and arr.dtype == np.float32, (arr.shape, arr.dtype))
    pl.stop()
    check("stop() 不抛异常", True)

print("== 5) BoostManager 选择逻辑 ==")
c5 = config_mod.Config(path=os.path.join(tmp, "c5.json"))
c5.set("program_boost_map", {"foo.exe": 150, "bar.exe": 100, "baz.exe": "bad"}, force=True)
mgr = procloop.BoostManager(c5)
with mock.patch.object(procloop, "find_pids",
                       side_effect=lambda n: [111] if n == "foo.exe" else []):
    want = mgr._desired()
check("只算 >100% 的条目且倍率 1.5", want == {111: ("foo.exe", 1.5)}, want)
check("没有增强时 take 返回 None", mgr.take(1600) is None)

print()
print("通过 %d · 失败 %d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
