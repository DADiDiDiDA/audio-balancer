"""验证「远程桌面会话策略（本机优先 / 独立运行）」：不碰真实音频设备，只跑逻辑。

覆盖：
0) session 探测：session.should_yield / in_remote_like 语义
1) 本机优先（local_primary，默认）：
   - 远程会话里启动 → should_yield() 为 True（程序应退出）
   - 本机（非远程、非断开）→ False，正常接管
2) 独立运行（independent）：
   - 任何会话 should_yield() 都 False（各自独立）
3) Engine / DeviceGuard 的 paused=rdp 随策略变化
4) Config：DEFAULTS 有 session_policy、默认 local_primary；老配置
   rdp_takeover=True 升级后等价 independent（load 时自动转换）
5) ipc 锁作用域：_resolve_name 在 local=True 时把 Global\\ 换成 Local\\
"""
import json
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import session
import ipc
import config as config_mod
import engine as engine_mod
from config import Config, DEFAULTS
from engine import Engine
from device_guard import DeviceGuard

FAIL = []


def check(name, cond, extra=""):
    print(("  [OK] " if cond else "  [FAIL] ") + name + (("  " + str(extra)) if extra else ""))
    if not cond:
        FAIL.append(name)


print("== 0. session 语义 ==")
check("session.console_detached() 返回 bool", isinstance(session.console_detached(), bool))
check("should_yield(False) 恒为 False", session.should_yield(False) is False)
check("in_remote_like() 返回 bool", isinstance(session.in_remote_like(), bool))
print("   describe:", session.describe(), "| connect_state=", session.connect_state())

print("== 1. config ==")
check("DEFAULTS 有 session_policy", "session_policy" in DEFAULTS)
check("默认 local_primary", DEFAULTS.get("session_policy") == "local_primary")
tmp = tempfile.mkdtemp()
old = os.path.join(tmp, "old.json")
with open(old, "w", encoding="utf-8") as f:
    json.dump({"enabled": True}, f)          # 老配置：没有这个键
c = Config(path=old)
check("老配置读出来是 local_primary", c.get("session_policy") == "local_primary",
      c.get("session_policy"))
# 老配置里打开过「在远程桌面中接管」→ 升级后等价 independent
old2 = os.path.join(tmp, "old2.json")
with open(old2, "w", encoding="utf-8") as f:
    json.dump({"rdp_takeover": True}, f)
c2 = Config(path=old2)
check("老 rdp_takeover=True 升级为 independent",
      c2.get("session_policy") == "independent", c2.get("session_policy"))
# 非法值回默认
bad = os.path.join(tmp, "bad.json")
with open(bad, "w", encoding="utf-8") as f:
    json.dump({"session_policy": "totally-invalid"}, f)
c3 = Config(path=bad)
check("非法 session_policy 回默认", c3.get("session_policy") == "local_primary",
      c3.get("session_policy"))

print("== 2. ipc 作用域 ==")
check("local=True 换成 Local\\", ipc._resolve_name(ipc.MUTEX_CORE, True) == "Local\\AudioBalancer_v2")
check("local=False 保持 Global\\", ipc._resolve_name(ipc.MUTEX_CORE, False) == ipc.MUTEX_CORE)

print("== 3. engine 暂停随策略 ==")
cfg = Config(path=os.path.join(tmp, "e.json"))
calls = {"open": 0}
orig_blocked = session.blocked
session.blocked = lambda takeover=False: (not takeover)   # 假装在远程桌面


def boom(*a, **k):
    calls["open"] += 1
    raise RuntimeError("不该打开设备")


eng = Engine(cfg)
eng._pick_input = boom
eng._pick_output = boom
eng.start()
t0 = time.time()
while time.time() - t0 < 2.0 and not eng.status.get("paused"):
    time.sleep(0.05)
# local_primary + 远程桌面 → paused=rdp
check("本机优先+远程 → paused=rdp", eng.status.get("paused") == "rdp", eng.status.get("paused"))
check("running=False", eng.status.get("running") is False)
check("没有打开任何设备", calls["open"] == 0, calls)
eng.stop()

cfg.set("session_policy", "independent")   # 独立模式 → 远程桌面也要建链
eng2 = Engine(cfg)
opened = {"n": 0}


def boom2(*a, **k):
    opened["n"] += 1
    raise RuntimeError("假设备")
eng2._pick_input = boom2
eng2._pick_output = boom2
eng2.start()
t0 = time.time()
while time.time() - t0 < 2.5 and opened["n"] == 0:
    time.sleep(0.05)
check("独立模式开始建链", opened["n"] > 0, opened["n"])
check("paused 已清掉", eng2.status.get("paused") is None, eng2.status.get("paused"))
eng2.stop()

print("== 4. 运行中被挤掉（本机优先） ==")
cfg3 = Config(path=os.path.join(tmp, "e3.json"))
cfg3.set("session_policy", "local_primary")
state = {"blocked": False}
session.blocked = lambda takeover=False: (not takeover) and state["blocked"]
eng3 = Engine(cfg3)
opened3 = {"n": 0}


def boom3(*a, **k):
    opened3["n"] += 1
    raise RuntimeError("假设备")
eng3._pick_input = boom3
eng3._pick_output = boom3
eng3.start()
time.sleep(0.5)
check("先行运行（blocked=False）会尝试建链", opened3["n"] > 0, opened3["n"])
state["blocked"] = True
time.sleep(1.2)
check("拔掉后进入 paused=rdp", eng3.status.get("paused") == "rdp", eng3.status.get("paused"))
eng3.stop()

session.blocked = orig_blocked

print("== 5. should_yield 语义（模拟远程） ==")
orig_remote, orig_detached = session.is_remote, session.console_detached
session.is_remote = lambda force=False: True
session.console_detached = lambda ttl=1.5: False
check("远程 + 本机优先 → should_yield=True", session.should_yield(True) is True)
check("远程 + 独立运行 → should_yield=False", session.should_yield(False) is False)
session.is_remote = lambda force=False: False
session.console_detached = lambda ttl=1.5: True
check("被挤掉 + 本机优先 → should_yield=True", session.should_yield(True) is True)
session.is_remote, session.console_detached = orig_remote, orig_detached

print("== 6. guard 交还目标（只读） ==")
g = DeviceGuard(cfg, None)
tgt = g._release_target()
if session.in_remote_like():
    # 在远程桌面会话里跑这个脚本时，本会话枚举不到本机的真实输出设备
    # （RDP 只看到虚拟/远程音频），这条断言不适用，跳过。
    print("  [SKIP] 当前为远程会话，本机真实设备不可见，跳过交还目标校验")
else:
    check("能挑出交还的真实设备", tgt is not None, tgt[1] if tgt else None)
    check("挑的不是虚拟声卡", tgt is None or "cable" not in tgt[1].lower(),
          tgt[1] if tgt else None)

print("== 7. 设备失效 30 次：临时忽略而不清配置偏好（v1.11.1 / v1.14.2） ==")
p7 = os.path.join(tmp, "dev15.json")
c7 = Config(path=p7)
c7.update({"input_device": "CABLE In 16ch", "output_device": "耳机 (USB DAC)",
           "input_device_id": "{in-id}", "output_device_id": "{out-id}"})
c7.save_now()


class _D7:
    def __init__(self, name, did):
        self.name = name
        self.id = did


spk7 = [_D7("CABLE In 16ch", "in-id"), _D7("耳机 (USB DAC)", "out-id"),
        _D7("扬声器 (Realtek)", "spk-id")]
_orig_all = engine_mod.sc.all_speakers
engine_mod.sc.all_speakers = lambda: list(spk7)

logs7 = []
calls7 = []


def boom7():
    calls7.append(1)
    # 永久性设备失效用 DEVICE_INVALIDATED（0x88890004）模拟；0x8889000A 是
    # DEVICE_IN_USE（被其它程序独占），v1.14.11 起走短重试分支、不再临时忽略。
    raise Exception("音频链路中断：Error 0x88890004")


class _FW7:
    def wait(self, t):
        return True

    def clear(self):
        pass


eng7 = Engine(c7, log=logs7.append)
eng7._session = boom7
eng7._rdp_blocked = lambda cfg=None: False
eng7._wake = _FW7()
eng7._last_in = {"name": "CABLE In 16ch", "id": "in-id"}
eng7._last_out = {"name": "耳机 (USB DAC)", "id": "out-id"}
eng7._run = True
threading.Thread(target=eng7._supervise, daemon=True).start()
t0 = time.time()
while time.time() - t0 < 6.0 and not eng7._avoid_active():
    time.sleep(0.005)
time.sleep(0.03)
eng7._run = False

check("30 次同错后进入「临时忽略」", eng7._avoid_active(), (eng7._avoid_in, eng7._avoid_out))
check("日志写明保留用户设备偏好", any("保留用户设备偏好" in s for s in logs7), logs7[:3])
check("输出设备偏好未被清空", (c7.get("output_device") or "") == "耳机 (USB DAC)",
      c7.get("output_device"))
check("输入设备与端点 ID 未被清空",
      (c7.get("input_device") or "") == "CABLE In 16ch"
      and (c7.get("output_device_id") or "") == "{out-id}",
      (c7.get("input_device"), c7.get("output_device_id")))
check("忽略期间挑输出跳过坏设备", eng7._pick_output(c7.view()).name == "扬声器 (Realtek)",
      eng7._pick_output(c7.view()).name)
check("忽略期间有提示且说明保留原选择",
      "保留" in (eng7.status.get("device_warning") or ""),
      eng7.status.get("device_warning"))
# 插拔/重连：设备清单变化 → 允许解除忽略，重新用回用户偏好
spk7.append(_D7("HDMI (NVIDIA)", "hdmi-id"))
check("设备清单变化能被识别（插拔/重连）", eng7._avoid_should_clear() is True)
eng7._clear_avoid()
pick2 = eng7._pick_output(c7.view())
check("解除忽略后恢复用户原选择", pick2.name == "耳机 (USB DAC)", pick2.name)

# v1.14.2：用户主动切回被忽略的设备 → 立即解除忽略，立刻生效
eng7._avoid_in = {"name": "CABLE In 16ch", "id": "in-id"}
eng7._avoid_out = {"name": "耳机 (USB DAC)", "id": "out-id"}
eng7._avoid_sig = eng7._devices_sig(engine_mod.sc.all_speakers())  # 清单「没变化」
eng7._avoid_at = time.time() - 5                 # 忽略才 5 秒（未超时）
check("切回前仍处于忽略状态",
      eng7._avoid_active() and eng7._avoid_should_clear() is False,
      (eng7._avoid_in, eng7._avoid_out))
eng7.retry_device({"name": "耳机 (USB DAC)", "id": "out-id"})
check("retry_device 解除输出设备忽略",
      eng7._avoid_out is None, eng7._avoid_out)
check("retry_device 不影响其它槽位",
      eng7._avoid_in is not None and eng7._avoid_in["name"] == "CABLE In 16ch",
      eng7._avoid_in)
# 忽略超过 10 分钟 → 自动解除
eng7._avoid_at = time.time() - 601
check("忽略超过 10 分钟自动解除",
      eng7._avoid_should_clear() is True,
      eng7._avoid_should_clear())
eng7._clear_avoid()
# 设备全空时（音频服务停了）必须直接报错而不是递归
engine_mod.sc.all_speakers = lambda: []
eng7._clear_avoid()
eng7._avoid_in = {"name": "CABLE In 16ch", "id": ""}
try:
    eng7._pick_input(c7.view())
    _raised = None
except RecursionError as exc:
    _raised = "RecursionError"
except Exception as exc:
    _raised = type(exc).__name__
check("无任何设备时 _pick_input 直接报错不递归", _raised == "RuntimeError", _raised)
engine_mod.sc.all_speakers = _orig_all

print()
if FAIL:
    print("失败 %d 项：%s" % (len(FAIL), FAIL))
    sys.exit(1)
print("全部通过")