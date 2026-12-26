# -*- coding: utf-8 -*-
"""v1.14.11 设备被独占（AUDCLNT_E_DEVICE_IN_USE = 0x8889000A）回归。

覆盖：
  1. is_device_busy 识别（COMError hresult / 字符串 / 中文消息，且不误判 0x88890004）
  2. 输出端 RAW+共享回退都被独占 → DeviceBusyError（带设备名与错误码）
     输入端打开失败为独占 → DeviceBusyError
  3. _supervise 对独占固定 2 秒重试、不临时忽略/不切设备、日志带处理指引
用法：python verify_device_busy.py
"""
import os
import sys
import tempfile
import threading
import time
import unittest.mock as mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config as config_mod  # noqa: E402
import engine as engine_mod  # noqa: E402
from engine import DeviceBusyError, Engine, is_device_busy  # noqa: E402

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


print("== 1) is_device_busy 识别 ==")


class _ComBusy(Exception):
    hresult = -2004287478          # 0x8889000A 有符号


class _ComInvalidated(Exception):
    hresult = -2004287484          # 0x88890004


check("COMError.hresult=0x8889000A 识别为独占", is_device_busy(_ComBusy("x")))
check("args 里带 0x8889000A 识别为独占", is_device_busy(Exception(-2004287478)))
check("RuntimeError('Error 0x8889000a') 识别", is_device_busy(RuntimeError("Error 0x8889000a")))
check("大写十六进制识别", is_device_busy("RuntimeError: Error 0x8889000A"))
check("AUDCLNT_E_DEVICE_IN_USE 识别", is_device_busy("AUDCLNT_E_DEVICE_IN_USE"))
check("中文占位消息识别", is_device_busy(RuntimeError("输出设备「X」被其它程序独占（0x8889000A）")))
check("DeviceBusyError 识别", is_device_busy(DeviceBusyError("busy")))
check("0x88890004（设备失效）不误判", not is_device_busy(_ComInvalidated("x")))
check("0x88890004 文本不误判", not is_device_busy("RuntimeError: Error 0x88890004"))
check("普通错误不误判", not is_device_busy(RuntimeError("boom")))
check("None / 空串不误判", not is_device_busy(None) and not is_device_busy(""))

print("== 2) _Out 独占报错与 open_recorder 独占报错 ==")


class _DevBusyOut:
    name = "耳机 (Test Device)"

    def player(self, **kw):
        raise RuntimeError("Error 0x8889000a")


class _DevBadOut:
    name = "耳机 (Bad Device)"

    def player(self, **kw):
        raise RuntimeError("format rejected")


with mock.patch.object(engine_mod, "RawPlayer", side_effect=_ComBusy("com busy")):
    out = engine_mod._Out(_DevBusyOut())
    raised = None
    try:
        with out:
            pass
    except Exception as exc:
        raised = exc

check("RAW 与回退都独占 → 抛 DeviceBusyError", isinstance(raised, DeviceBusyError), type(raised))
s_raised = str(raised or "")
check("消息含设备名", "耳机 (Test Device)" in s_raised, s_raised)
check("消息含 0x8889000A", "0x8889000A" in s_raised, s_raised)
check("slot/device 字段齐全",
      getattr(raised, "slot", "") == "out" and getattr(raised, "device", "") == "耳机 (Test Device)")

with mock.patch.object(engine_mod, "RawPlayer", side_effect=RuntimeError("raw format mismatch")):
    out2 = engine_mod._Out(_DevBadOut())
    raised2 = None
    try:
        with out2:
            pass
    except Exception as exc:
        raised2 = exc
check("非独占的 RAW 失败 + 非独占回退失败不误标 DeviceBusyError",
      isinstance(raised2, RuntimeError) and not isinstance(raised2, DeviceBusyError),
      type(raised2))


class _FakeCtx:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class _DevFallbackOk:
    name = "耳机 (Fallback)"

    def player(self, **kw):
        return _FakeCtx()


with mock.patch.object(engine_mod, "RawPlayer", side_effect=RuntimeError("raw unsupported")):
    with engine_mod._Out(_DevFallbackOk()) as out3:
        check("RAW 失败但回退成功 → shared-fallback", out3.mode == "shared-fallback", out3.mode)


class _MicBusy:
    name = "CABLE In 16ch (VB-Audio Virtual Cable)"

    def recorder(self, **kw):
        raise RuntimeError("Error 0x8889000a")


raised4 = None
try:
    engine_mod.open_recorder(_MicBusy(), 48000, 2, 480)
except Exception as exc:
    raised4 = exc
check("采集端被独占 → DeviceBusyError", isinstance(raised4, DeviceBusyError), type(raised4))
check("采集端消息含设备名与 in 槽位",
      "CABLE In 16ch" in str(raised4 or "") and getattr(raised4, "slot", "") == "in",
      str(raised4))

print("== 3) _supervise：独占不临时忽略、固定 2 秒重试、日志有指引 ==")
tmp = tempfile.mkdtemp(prefix="ab_busy_verify_")
c8 = config_mod.Config(path=os.path.join(tmp, "busy.json"))
c8.update({"input_device": "CABLE In 16ch", "output_device": "耳机 (USB DAC)"})
c8.save_now()

logs8 = []
calls8 = []
BUSY_MSG = "输出设备「耳机 (USB DAC)」被其它程序独占（0x8889000A）"


def boom8():
    calls8.append(1)
    raise RuntimeError(BUSY_MSG)


class _FW8:
    def wait(self, t):
        calls8.append(("wait", t))
        return True

    def clear(self):
        pass


eng8 = Engine(c8, log=logs8.append)
eng8._session = boom8
eng8._rdp_blocked = lambda cfg=None: False
eng8._wake = _FW8()
eng8._last_in = {"name": "CABLE In 16ch", "id": ""}
eng8._last_out = {"name": "耳机 (USB DAC)", "id": ""}
eng8._run = True
threading.Thread(target=eng8._supervise, daemon=True).start()
t0 = time.time()
while time.time() - t0 < 3.0 and len(calls8) < 80:
    time.sleep(0.002)
time.sleep(0.02)
eng8._run = False
time.sleep(0.02)

waits = [x[1] for x in calls8 if isinstance(x, tuple) and x and x[0] == "wait"]
check("持续独占不会触发「临时忽略设备」", eng8._avoid_active() is False,
      (eng8._avoid_in, eng8._avoid_out))
check("持续重试（未停摆）", len([x for x in calls8 if not isinstance(x, tuple)]) >= 30, len(calls8))
check("重试间隔固定 2 秒（不涨到 10 秒）", bool(waits) and all(w == 2.0 for w in waits),
      sorted(set(waits))[:5])
err8 = eng8.status.get("error") or ""
check("状态错误含「被其它程序独占」与「2 秒后重试」",
      "被其它程序独占" in err8 and "2 秒后重试" in err8, err8)
check("日志只记一次独占提示且含取消独占指引",
      sum(1 for s in logs8 if "被其它程序独占" in s) == 1
      and any("允许应用程序独占控制此设备" in s for s in logs8), logs8)
check("日志没有误记「临时忽略该设备」",
      not any("临时忽略该设备" in s for s in logs8), logs8)

print("\nSUMMARY pass=%d fail=%d" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
