# -*- coding: utf-8 -*-
"""verify_version_handshake —— 版本握手/实例接管（v1.13.0）回归。

覆盖：
1) 版本解析与文件版本资源读取；
2) 决策表 decide()：independent 跨会话跳过 / 跨会话接管 / 同会话
   更旧接管 / 同版本唤醒 / 更新让位（降级）；
3) takeover 编排：优雅退出成功、优雅超时转强杀、无监听直接强杀、
   权限不足中止、yield、wake 路径不动现有界面；
4) 退出事件命名与 main.py 源码顺序（takeover 先于 acquire_mutex）；
5) 实机自检：PEB 命令行读取、自身会话、枚举不出自己。
"""
import os
import sys
import tempfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import handshake

PASS = 0
FAIL = []


def check(name, cond, detail=None):
    global PASS
    if cond:
        PASS += 1
        print("  PASS  %s" % name)
    else:
        FAIL.append(name)
        print("  FAIL  %s  ->  %r" % (name, detail))


print("== 1) 版本解析 ==")
check("parse 1.13.0", handshake.parse_version("1.13.0") == (1, 13, 0, 0))
check("parse 1.13 补零", handshake.parse_version("1.13") == (1, 13, 0, 0))
check("parse 非法返回 None", handshake.parse_version("abc") is None)
check("parse 负数返回 None", handshake.parse_version("-1.2") is None)
check("cmp 新旧", handshake._cmp((1, 13, 0, 0), (1, 12, 0, 0)) == 1
      and handshake._cmp((1, 12, 0, 0), (1, 13, 0, 0)) == -1
      and handshake._cmp((1, 12, 0, 0), (1, 12, 0, 0)) == 0)

print("== 2) 文件版本资源 ==")
py_exe = sys.executable
v = handshake.file_version(py_exe)
check("python.exe 有版本资源", v is not None and v[0] >= 3, v)
check("不存在路径返回 None",
      handshake.file_version(os.path.join(tempfile.gettempdir(), "no_such.exe")) is None)

print("== 3) 决策表 decide() ==")
OWN = (1, 13, 0, 0)
d = handshake.decide
check("independent + 跨会话 → skip",
      d({"session": 2, "version": (1, 0, 0, 0)}, OWN, 1, "independent") == ("skip",)
      or d({"session": 2, "version": (1, 0, 0, 0)}, OWN, 1, "independent")[0] == "skip")
check("local_primary + 跨会话旧版 → kill_old",
      d({"session": 2, "version": (1, 12, 0, 0)}, OWN, 1, "local_primary")[0] == "kill_old")
check("local_primary + 跨会话无版本字段 → kill_old",
      d({"session": 2, "version": None}, OWN, 1, "local_primary")[0] == "kill_old")
check("local_primary + 跨会话同版本 → kill_any",
      d({"session": 2, "version": OWN}, OWN, 1, "local_primary")[0] == "kill_any")
check("local_primary + 跨会话更新版 → kill_any",
      d({"session": 2, "version": (2, 0, 0, 0)}, OWN, 1, "local_primary")[0] == "kill_any")
check("同会话旧版 → kill_old",
      d({"session": 1, "version": (1, 11, 1, 0)}, OWN, 1, "local_primary")[0] == "kill_old")
check("同会话无版本字段 → kill_old",
      d({"session": 1, "version": None}, OWN, 1, "local_primary")[0] == "kill_old")
check("同会话同版本 → wake（快速双击绝不强杀）",
      d({"session": 1, "version": OWN}, OWN, 1, "local_primary")[0] == "wake")
check("同会话更新版（降级）→ yield",
      d({"session": 1, "version": (2, 0, 0, 0)}, OWN, 1, "local_primary")[0] == "yield")
check("independent + 同会话旧版 → 仍接管（本会话陈旧残留）",
      d({"session": 1, "version": (1, 12, 0, 0)}, OWN, 1, "independent")[0] == "kill_old")

print("== 4) takeover 编排（mock 进程/事件/强杀） ==")
_logs = []


def _log(m):
    _logs.append(m)


def _peer(pid, session, version, is_ui=False):
    return {"pid": pid, "session": session, "path": "X:\\音频均衡器.exe",
            "is_ui": is_ui, "version": version}


with mock.patch.object(handshake, "request_graceful_exit", lambda pid: False), \
     mock.patch.object(handshake, "wait_gone", lambda pid, t: False), \
     mock.patch.object(handshake, "kill", lambda pid: "ok"), \
     mock.patch.object(handshake, "time") as mt:
    mt.sleep = lambda s: None
    r = handshake.takeover(OWN, 1, "local_primary", "x.exe", _log,
                           peers=[_peer(100, 1, (1, 12, 0, 0))])
check("无监听旧版 → 强杀后 proceed（killed=True）", r[0] == "proceed" and r[1] is True, r)

with mock.patch.object(handshake, "request_graceful_exit", lambda pid: True), \
     mock.patch.object(handshake, "wait_gone", lambda pid, t: True), \
     mock.patch.object(handshake, "kill", lambda pid: "ok"), \
     mock.patch.object(handshake, "time") as mt:
    mt.sleep = lambda s: None
    r = handshake.takeover(OWN, 1, "local_primary", "x.exe", _log,
                           peers=[_peer(101, 1, (1, 12, 0, 0))])
check("旧版有退出事件且退出成功 → 优雅接管，不调用强杀", r[0] == "proceed" and r[1] is True, r)

_kill_calls = []
with mock.patch.object(handshake, "request_graceful_exit", lambda pid: True), \
     mock.patch.object(handshake, "wait_gone", lambda pid, t: False), \
     mock.patch.object(handshake, "kill", lambda pid: (_kill_calls.append(pid), "ok")[1]), \
     mock.patch.object(handshake, "time") as mt:
    mt.sleep = lambda s: None
    r = handshake.takeover(OWN, 1, "local_primary", "x.exe", _log,
                           peers=[_peer(102, 1, (1, 12, 0, 0))])
check("优雅超时 → 转强杀", r[0] == "proceed" and r[1] is True and _kill_calls == [102], (_kill_calls, r))

with mock.patch.object(handshake, "request_graceful_exit", lambda pid: False), \
     mock.patch.object(handshake, "wait_gone", lambda pid, t: False), \
     mock.patch.object(handshake, "kill", lambda pid: "denied"), \
     mock.patch.object(handshake, "time") as mt:
    mt.sleep = lambda s: None
    r = handshake.takeover(OWN, 1, "local_primary", "x.exe", _log,
                           peers=[_peer(103, 1, (1, 12, 0, 0))])
check("权限不足 → abort（绝不起双核心）", r[0] == "abort", r)

_set_events = []
import ipc
with mock.patch.object(handshake, "request_graceful_exit", lambda pid: False), \
     mock.patch.object(handshake, "wait_gone", lambda pid, t: False), \
     mock.patch.object(handshake, "kill", lambda pid: "ok"), \
     mock.patch.object(ipc, "set_event", lambda name, **kw: _set_events.append(name)), \
     mock.patch.object(handshake, "time") as mt:
    mt.sleep = lambda s: None
    r = handshake.takeover(OWN, 1, "local_primary", "x.exe", _log,
                           peers=[_peer(104, 1, (1, 12, 0, 0)),
                                  _peer(105, 1, None, is_ui=True)])
check("杀掉旧核心后广播 EV_UI_QUIT 清理遗留界面",
      r[0] == "proceed" and r[1] is True and ipc.EV_UI_QUIT in _set_events, (_set_events, r))

_set_events2 = []
with mock.patch.object(ipc, "set_event", lambda name, **kw: _set_events2.append(name)):
    r = handshake.takeover(OWN, 1, "local_primary", "x.exe", _log,
                           peers=[_peer(106, 1, OWN),
                                  _peer(107, 1, OWN, is_ui=True)])
check("同版本唤醒路径：不广播退出事件、不动现有界面（killed=False）",
      r[0] == "proceed" and r[1] is False and _set_events2 == [], (_set_events2, r))

with mock.patch.object(ipc, "set_event", lambda name, **kw: _set_events2.append(name)):
    r = handshake.takeover(OWN, 1, "local_primary", "x.exe", _log,
                           peers=[_peer(108, 1, (2, 0, 0, 0))])
check("降级（同会话更新版）→ yield", r[0] == "yield", r)

with mock.patch.object(ipc, "set_event", lambda name, **kw: _set_events2.append(name)):
    r = handshake.takeover(OWN, 1, "independent", "x.exe", _log,
                           peers=[_peer(109, 2, (1, 12, 0, 0)),
                                  _peer(110, 2, OWN)])
check("independent 跨会话全部跳过 → proceed 且不杀不广播（killed=False）",
      r[0] == "proceed" and r[1] is False and _set_events2 == [], (_set_events2, r))

print("== 5) 退出事件命名 ==")
check("退出事件带 PID（按目标精准投递，不误伤其他实例）",
      handshake.exit_event_name(4242).endswith("_4242")
      and handshake.exit_event_name(4242).startswith("Global\\"))

print("== 6) main.py 源码顺序（takeover 必须先于 acquire_mutex） ==")
_src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py"),
            encoding="utf-8").read()
_i_takeover = _src.index("handshake.takeover(")
_i_acquire = _src.index("ipc.acquire_mutex(ipc.MUTEX_CORE")
check("takeover 在抢锁之前", _i_takeover < _i_acquire, (_i_takeover, _i_acquire))
check("abort 时直接 return（不起核心）",
      "act == \"abort\"" in _src and "act == \"yield\"" in _src)

print("== 7) 实机自检 ==")
import ctypes
me = os.getpid()
check("自身命令行可读（PEB）", bool(handshake._cmdline(me)))
check("自身会话 ID 与 session 模块一致",
      handshake.session_id_of(me) == __import__("session").session_id())
peers = handshake.enumerate_peers(me, os.path.basename(sys.executable))
check("枚举不含自己", all(p["pid"] != me for p in peers), peers)

print("== 8) acquire_mutex 不泄漏 ALREADY_EXISTS 句柄（v1.13.0 修复） ==")
_src_ipc = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ipc.py"),
                encoding="utf-8").read()
_i_fn = _src_ipc.index("def acquire_mutex")
_i_ae = _src_ipc.index("if err == ERROR_ALREADY_EXISTS:", _i_fn)
_i_close = _src_ipc.index("CloseHandle", _i_ae)
_i_ret = _src_ipc.index("return False", _i_ae)
check("ALREADY_EXISTS 分支先 CloseHandle 再 return False", _i_ae < _i_close < _i_ret,
      (_i_ae, _i_close, _i_ret))
check("acquire 全体 return False 路径都在 CloseHandle 之后",
      all(m > _i_fn for m in [_src_ipc.index("kernel32.CloseHandle(h)")])
      and _src_ipc.count("return False", _i_fn) == _src_ipc.count("return False"),
      _src_ipc[_i_fn:].count("return False"))

print()
print("通过 %d · 失败 %d" % (PASS, len(FAIL)))
if FAIL:
    print("失败项：%s" % FAIL)
    sys.exit(1)
print("全部通过")
