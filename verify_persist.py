# -*- coding: utf-8 -*-
"""v1.8.3 回归：配置不再被另一进程旧快照覆盖 + 静音恢复的所有路径。

用法：python verify_persist.py
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import muter as M  # noqa: E402
from config import Config  # noqa: E402

PASS, FAIL = 0, 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {extra}")


def disk(p):
    return json.load(open(p, encoding="utf-8"))


print("== 1) 核心退出不覆盖界面刚改的设置 ==")
d = tempfile.mkdtemp(prefix="ab_persist_")
p = os.path.join(d, "config.json")
core = Config(p)
ui = Config(p)
ui.set("target_lufs", -23.0)
ui.set("pre_gain_db", -6.0)
ui.set("low_knee_db", 40.0)
ui.save_now()
core.save_now()                     # 核心退出：内存里还是启动时的旧值
v = disk(p)
check("目标响度保住", v["target_lufs"] == -23.0, v["target_lufs"])
check("处理前降低保住", v["pre_gain_db"] == -6.0, v["pre_gain_db"])
check("低电平拐点保住", v["low_knee_db"] == 40.0, v["low_knee_db"])

print("== 2) 界面退出不覆盖核心改的设备 ==")
ui2 = Config(p)
core2 = Config(p)
core2.set("output_device", "扬声器 (QCY H3S)")
core2.save_now()
ui2.save_now()                      # 界面的旧快照里还是耳机
v = disk(p)
check("输出设备以核心为准", v["output_device"] == "扬声器 (QCY H3S)", v["output_device"])
check("界面没碰过的响度还在", v["target_lufs"] == -23.0, v["target_lufs"])

print("== 3) 只合并自己改过的键 ==")
a = Config(p)
b = Config(p)
a.set("mute_enabled", False)
b.set("mute_bg_volume", 0.15)
b.save_now()
a.save_now()
v = disk(p)
check("a 的改动在", v["mute_enabled"] is False)
check("b 的改动也在", abs(v["mute_bg_volume"] - 0.15) < 1e-9, v["mute_bg_volume"])

print("== 4) 重启后读回的就是最后写入的值 ==")
fresh = Config(p)
check("重启后目标响度一致", fresh.get("target_lufs") == -23.0, fresh.get("target_lufs"))
check("重启后设备一致", fresh.get("output_device") == "扬声器 (QCY H3S)")
check("重启后静音开关一致", fresh.get("mute_enabled") is False)


# ---------------- 静音恢复 ----------------
class FakeVol:
    def __init__(self, v): self.v = v
    def GetMasterVolume(self): return self.v
    def SetMasterVolume(self, v, ctx=None): self.v = v


class FakeSession:
    def __init__(self, name, pid, vol, ident=None):
        self.ProcessId = pid
        self.DisplayName = name
        self.InstanceIdentifier = ident or ("id-" + name)
        self.SimpleAudioVolume = FakeVol(vol)

        class _P:
            def name(self_): return name
        self.Process = _P()


class FakeCfg:
    def __init__(self, d, path=""):
        self.d = d
        self.path = path
    def snapshot(self): return dict(self.d)
    def get(self, k, default=None): return self.d.get(k, default)


def make_muter(games, cfg_path=""):
    cfg = {"mute_enabled": True, "mute_games": list(games), "mute_ignore": [],
           "mute_listed_in_background": True, "mute_others_in_game": False,
           "mute_fg_volume": 1.0, "mute_bg_volume": 0.0, "mute_easing_ms": 200}
    m = M.Muter(FakeCfg(cfg, cfg_path))
    m._self_pid = 999999
    return m, cfg


def pump(m, s, n=10, base=0.0, step=1.0):
    for i in range(n):
        m._last_enum = base + i * step
        m._sessions = [s] if s else []
        m.tick(base + i * step)


live_pid = os.getpid()
M.foreground_info = lambda: ("other.exe", 424242)

print("== 5) 删除名单后恢复音量 ==")
m, cfg = make_muter(["foo.exe"])
s = FakeSession("foo.exe", live_pid, 1.0)
pump(m, s, base=0)
check("前台不在时先被静音", s.SimpleAudioVolume.v < 0.01, s.SimpleAudioVolume.v)
cfg["mute_games"] = []
pump(m, s, base=100)
check("删除后恢复到原音量", abs(s.SimpleAudioVolume.v - 1.0) < 0.01, s.SimpleAudioVolume.v)

print("== 6) 会话标识变化（程序重开）后仍能恢复 ==")
m, cfg = make_muter(["foo.exe"])
s = FakeSession("foo.exe", live_pid, 1.0, "old")
pump(m, s, base=0)
s2 = FakeSession("foo.exe", live_pid, 0.0, "new")
cfg["mute_games"] = []
pump(m, s2, base=100)
check("新会话按 pid+名字认出并恢复", abs(s2.SimpleAudioVolume.v - 1.0) < 0.01,
      s2.SimpleAudioVolume.v)

print("== 7) 会话暂时消失再回来仍能恢复 ==")
m, cfg = make_muter(["foo.exe"])
s = FakeSession("foo.exe", live_pid, 1.0)
pump(m, s, base=0)
cfg["mute_games"] = []
pump(m, None, base=100)          # 枚举空档
pump(m, s, base=200)
check("空档后恢复", abs(s.SimpleAudioVolume.v - 1.0) < 0.01, s.SimpleAudioVolume.v)

print("== 8) 用户手动调过音量时以用户为准 ==")
m, cfg = make_muter(["foo.exe"])
s = FakeSession("foo.exe", live_pid, 1.0)
pump(m, s, base=0)
s.SimpleAudioVolume.v = 0.35      # 用户自己拖到 35%
pump(m, s, base=100)
cfg["mute_games"] = []
pump(m, s, base=200)
check("删除后保留用户的 35%", abs(s.SimpleAudioVolume.v - 0.35) < 0.01,
      s.SimpleAudioVolume.v)

print("== 9) 关闭总开关立即恢复 ==")
m, cfg = make_muter(["foo.exe"])
s = FakeSession("foo.exe", live_pid, 1.0)
pump(m, s, base=0)
cfg["mute_enabled"] = False
pump(m, s, base=100)
check("关开关后恢复", abs(s.SimpleAudioVolume.v - 1.0) < 0.01, s.SimpleAudioVolume.v)

print("== 10) 渐变时长按真实时间生效 ==")
m, cfg = make_muter(["foo.exe"])
cfg["mute_easing_ms"] = 1000
s = FakeSession("foo.exe", live_pid, 1.0)
m._last_enum = 0
m._sessions = [s]
m.tick(0.0)                       # 第一拍只记时间，不改变音量
check("第一拍不动音量", abs(s.SimpleAudioVolume.v - 1.0) < 1e-9, s.SimpleAudioVolume.v)
m.tick(0.1)                       # 100ms 后应只走约 10%
check("1s 渐变在 100ms 时只走一小段", 0.85 < s.SimpleAudioVolume.v < 0.95,
      s.SimpleAudioVolume.v)
for i in range(2, 60):           # 约 5.8 秒，5 个时间常数后应基本到位
    t = round(i * 0.1, 2)
    m._last_enum = t             # 别让假会话被 3 秒一次的重新枚举清掉
    m._sessions = [s]
    m.tick(t)
check("渐变大约 5 个时间常数后收敛到位", s.SimpleAudioVolume.v < 0.02,
      s.SimpleAudioVolume.v)

print("== 11) 前台时不覆盖用户自己调的音量 ==")
m, cfg = make_muter(["game.exe"])
M.foreground_info = lambda: ("game.exe", live_pid)
s = FakeSession("game.exe", live_pid, 0.30)
pump(m, s, base=0)
check("前台 100% 时保持用户的 30%", abs(s.SimpleAudioVolume.v - 0.30) < 0.01,
      s.SimpleAudioVolume.v)

m, cfg = make_muter(["game.exe"])
cfg["mute_fg_volume"] = 0.5
s = FakeSession("game.exe", live_pid, 0.30)
pump(m, s, base=0, n=30)
check("前台配 50% 时按用户的 30% 缩放", abs(s.SimpleAudioVolume.v - 0.15) < 0.02,
      s.SimpleAudioVolume.v)

m, cfg = make_muter(["game.exe"])
M.foreground_info = lambda: ("other.exe", 424242)
s = FakeSession("game.exe", live_pid, 0.30)
pump(m, s, base=0)
check("后台先压到 0", s.SimpleAudioVolume.v < 0.01, s.SimpleAudioVolume.v)
M.foreground_info = lambda: ("game.exe", live_pid)
pump(m, s, base=100, n=30)
check("回前台恢复成 30% 而不是 100%", abs(s.SimpleAudioVolume.v - 0.30) < 0.01,
      s.SimpleAudioVolume.v)

print("== 12) 热重载不覆盖本进程未落盘的改动 ==")
d2 = tempfile.mkdtemp(prefix="ab_dirty_")
p2 = os.path.join(d2, "config.json")
a = Config(p2)
a.save_now()                 # 先让磁盘上有一份完整配置
a.set("output_device", "新耳机")   # 本进程改了但还没落盘
# 模拟界面进程此刻写入了另一份配置（不含新耳机）
a2 = Config(p2)
a2.set("target_lufs", -21.0)
a2.save_now()
a.load()
check("未落盘的设备改动没被热重载覆盖",
      a.get("output_device") == "新耳机", a.get("output_device"))
check("别的键仍跟着磁盘更新", a.get("target_lufs") == -21.0, a.get("target_lufs"))

M.foreground_info = lambda: ("other.exe", 424242)

print("== 13) 残留的 0 不算用户音量（前台必须能出声）==")
M.foreground_info = lambda: ("mumunxdevice.exe", live_pid)
m, cfg = make_muter(["mumunxdevice.exe"])
s = FakeSession("mumunxdevice.exe", live_pid, 0.0)   # Windows 记住了上次被压的 0
pump(m, s, base=0)
check("前台残留 0 会恢复到可听音量", s.SimpleAudioVolume.v > 0.9,
      s.SimpleAudioVolume.v)

m, cfg = make_muter(["mumunxdevice.exe"])
s = FakeSession("mumunxdevice.exe", live_pid, 0.0)
M.foreground_info = lambda: ("other.exe", 424242)
pump(m, s, base=0)
M.foreground_info = lambda: ("mumunxdevice.exe", live_pid)
pump(m, s, base=100)
check("后台静音后回前台一定有声", s.SimpleAudioVolume.v > 0.9,
      s.SimpleAudioVolume.v)

print("== 14) 重启均衡器后仍能认出「那个 0 是我们压的」==")
d3 = tempfile.mkdtemp(prefix="ab_state_")
state = os.path.join(d3, "mute_state.json")
with open(state, "w", encoding="utf-8") as f:
    json.dump({"volumes": {"mumunxdevice.exe": 0.7}}, f)
m, cfg = make_muter(["mumunxdevice.exe"], os.path.join(d3, "config.json"))
s = FakeSession("mumunxdevice.exe", live_pid, 0.0)
M.foreground_info = lambda: ("mumunxdevice.exe", live_pid)
pump(m, s, base=0)
check("按状态文件恢复成用户原来的 0.7", abs(s.SimpleAudioVolume.v - 0.7) < 0.02,
      s.SimpleAudioVolume.v)

# 状态文件本身：压过就写、恢复后不会被清空
m, cfg = make_muter(["foo.exe"], os.path.join(d3, "config.json"))
M.foreground_info = lambda: ("other.exe", 424242)
s = FakeSession("foo.exe", live_pid, 0.45)
m._last_save = 0.0
pump(m, s, base=1000, n=6)
saved = json.load(open(state, encoding="utf-8"))["volumes"]
check("被压过的程序原音量写进状态文件", abs(saved.get("foo.exe", 0) - 0.45) < 0.01,
      saved)
cfg["mute_games"] = []
pump(m, s, base=2000, n=6)
saved2 = json.load(open(state, encoding="utf-8"))["volumes"]
check("恢复后状态文件里的记录不丢", "foo.exe" in saved2, saved2)
check("恢复成 0.45", abs(s.SimpleAudioVolume.v - 0.45) < 0.02, s.SimpleAudioVolume.v)

print("== 15) 原音量永远不记成 0 ==")
m, cfg = make_muter(["foo.exe"])
M.foreground_info = lambda: ("other.exe", 424242)
s = FakeSession("foo.exe", live_pid, 0.0)      # 已经是 0
pump(m, s, base=0)
recs = list(m._orig.values())
check("会话是 0 时不把 0 当原值", all(r[0] > 0.9 for r in recs) or not recs, recs)
M.foreground_info = lambda: ("foo.exe", live_pid)
pump(m, s, base=100)
check("切前台后有声音", s.SimpleAudioVolume.v > 0.9, s.SimpleAudioVolume.v)

M.foreground_info = lambda: ("other.exe", 424242)

print("== 16) 单程序前台音量 ==")
m, cfg = make_muter(["game.exe"])
cfg["mute_fg_map"] = {"game.exe": 0.5}
M.foreground_info = lambda: ("game.exe", live_pid)
s = FakeSession("game.exe", live_pid, 1.0)
pump(m, s, base=0, n=30)
check("前台按单程序音量 50% 生效", abs(s.SimpleAudioVolume.v - 0.5) < 0.03,
      s.SimpleAudioVolume.v)
cfg["mute_fg_map"] = {}
cfg["mute_fg_volume"] = 0.8
pump(m, s, base=100, n=30)
check("删掉单程序音量后回到默认值 80%", abs(s.SimpleAudioVolume.v - 0.8) < 0.03,
      s.SimpleAudioVolume.v)
cfg["mute_fg_map"] = {"game.exe": 0}
pump(m, s, base=200, n=30)
check("单程序音量 0% 时前台也不出声", s.SimpleAudioVolume.v < 0.02,
      s.SimpleAudioVolume.v)

print("== 17) 丢弃手动音量：前台强制固定值 ==")
m, cfg = make_muter(["game.exe"])
cfg["mute_fg_map"] = {"game.exe": 1.0}
cfg["mute_force_fg"] = False
M.foreground_info = lambda: ("game.exe", live_pid)
s = FakeSession("game.exe", live_pid, 0.30)
pump(m, s, base=0, n=30)
check("关着时保留你自己调到 30%", abs(s.SimpleAudioVolume.v - 0.30) < 0.02,
      s.SimpleAudioVolume.v)

m, cfg = make_muter(["game.exe"])
cfg["mute_fg_map"] = {"game.exe": 1.0}
cfg["mute_force_fg"] = True
s = FakeSession("game.exe", live_pid, 0.30)
pump(m, s, base=0, n=30)
check("打开后前台被强制成 100%", s.SimpleAudioVolume.v > 0.97,
      s.SimpleAudioVolume.v)

m, cfg = make_muter(["game.exe"])
cfg["mute_fg_map"] = {"game.exe": 0.4}
cfg["mute_force_fg"] = True
s = FakeSession("game.exe", live_pid, 0.90)
pump(m, s, base=0, n=30)
check("打开后前台被强制成 40%（不是乘 0.9）", abs(s.SimpleAudioVolume.v - 0.4) < 0.03,
      s.SimpleAudioVolume.v)
pump(m, s, base=100, n=1)
M.foreground_info = lambda: ("other.exe", 424242)
pump(m, s, base=200, n=8)
check("强制模式下切后台仍然静音", s.SimpleAudioVolume.v < 0.02, s.SimpleAudioVolume.v)

print("== 18) 只剩「名单程序后台静音」一条规则 ==")
m, cfg = make_muter(["game.exe"])
cfg["mute_others_in_game"] = True      # 旧配置里还留着这个键
M.foreground_info = lambda: ("game.exe", live_pid)
other = FakeSession("music.exe", live_pid + 1, 1.0)
game = FakeSession("game.exe", live_pid, 1.0)
for i in range(10):
    m._last_enum = i
    m._sessions = [game, other]
    m.tick(i * 0.3)
check("名单程序在前台时，其它程序不再被压", abs(other.SimpleAudioVolume.v - 1.0) < 0.01,
      other.SimpleAudioVolume.v)
check("名单程序自己在前台保持正常", game.SimpleAudioVolume.v > 0.95,
      game.SimpleAudioVolume.v)
M.foreground_info = lambda: ("other.exe", 424242)
for i in range(10):
    m._last_enum = 100 + i
    m._sessions = [game, other]
    m.tick(100 + i * 0.3)
check("名单程序在后台时仍然只静音它自己", game.SimpleAudioVolume.v < 0.02,
      game.SimpleAudioVolume.v)
check("别的程序依然不受影响", abs(other.SimpleAudioVolume.v - 1.0) < 0.01,
      other.SimpleAudioVolume.v)

print("== 19) 核心的「自动写回」不盖掉界面刚选的设备 ==")
p = os.path.join(tempfile.mkdtemp(prefix="ab_conflict_"), "config.json")
core = Config(p)
ui = Config(p)
# 核心在 t=0 把自动选中的 A 写回内存（0.4 秒后才落盘）
core.update({"output_device": "A", "output_device_id": "idA"})
# 用户在 t=0.2 选了 B 并已经落盘
ui.update({"output_device": "B", "output_device_id": ""}, force=True)
ui.save_now()
check("界面先写盘：磁盘是 B", disk(p)["output_device"] == "B", disk(p)["output_device"])
core.save_now()
check("核心落盘后磁盘仍是 B", disk(p)["output_device"] == "B", disk(p)["output_device"])
check("核心内存也认了磁盘上的 B", core.get("output_device") == "B",
      core.get("output_device"))
check("核心没把 id 写回去覆盖界面的清空", disk(p)["output_device_id"] == "",
      disk(p)["output_device_id"])

print("== 20) 用户当面改的（force）一定压过磁盘上的自动值 ==")
p2 = os.path.join(tempfile.mkdtemp(prefix="ab_force_"), "config.json")
stale = Config(p2)
auto = Config(p2)
# 核心刚把输出设备自动改成 C 并落盘，界面内存里还是 A
auto.set("output_device", "C")
auto.save_now()
check("磁盘先被核心改成 C", disk(p2)["output_device"] == "C", disk(p2)["output_device"])
stale.set("output_device", "B", force=True)      # 用户在界面上选了 B
stale.save_now()
check("用户的 B 没被 C 覆盖", disk(p2)["output_device"] == "B", disk(p2)["output_device"])
nt = Config(p2)
nt.load()
check("新进程重读也是 B", nt.get("output_device") == "B", nt.get("output_device"))

print("== 21) window_size 被写坏时不许拖垮界面 ==")
from config import window_size_ok  # noqa: E402
p3 = os.path.join(tempfile.mkdtemp(prefix="ab_geom_"), "config.json")
with open(p3, "w", encoding="utf-8") as f:
    json.dump({"window_size": "abc"}, f)
c3 = Config(path=p3)
check("非法尺寸退回默认", c3.get("window_size") == "940x790", c3.get("window_size"))
check("并且记下了提示", bool(c3.load_error), c3.load_error)
with open(p3, "w", encoding="utf-8") as f:
    json.dump({"window_size": "1200x900"}, f)
c4 = Config(path=p3)
check("合法尺寸保留", c4.get("window_size") == "1200x900", c4.get("window_size"))
for bad in ("", "940", "x790", "940x", "10x10", "940x790x2", None):
    check("window_size_ok(%r) = False" % (bad,), not window_size_ok(bad))
for good in ("940x790", "900x760", "1600X1000", " 1280 x 800 "):
    check("window_size_ok(%r) = True" % (good,), window_size_ok(good))

print("== 21.5) 顶层不是对象的配置必须报错并留备份（不能静默全重置） ==")
import glob as _glob  # noqa: E402
from config import DEFAULTS as _DEFAULTS  # noqa: E402
for _payload, _tag in (([1, 2, 3], "list"), ("hello", "str"), (None, "null"), (42, "int")):
    _d = tempfile.mkdtemp(prefix="ab_top_")
    _p = os.path.join(_d, "config.json")
    with open(_p, "w", encoding="utf-8") as _f:
        json.dump(_payload, _f)
    _c = Config(path=_p)
    check("顶层 %s：报错而不是静默" % _tag, bool(_c.load_error), _c.load_error)
    check("顶层 %s：原文件已另存 .corrupt 备份" % _tag,
          len(_glob.glob(_p + ".corrupt-*")) == 1)
    check("顶层 %s：仍能用默认值正常工作" % _tag,
          _c.get("block_ms") == _DEFAULTS["block_ms"] and _c.get("eq_gains") is not None)

M.foreground_info = lambda: ("other.exe", 424242)

print("== 22) 未定义的配置键会被记下来（拼写错误不会静默丢失） ==")
p5 = os.path.join(tempfile.mkdtemp(prefix="ab_unknown_"), "config.json")
c5 = Config(p5)
c5.set("loudness_preset", "movie")          # 正确键是 loud_preset
check("拼错的键记进 unknown_keys",
      "loudness_preset" in (getattr(c5, "unknown_keys", set()) or set()),
      c5.unknown_keys)
c5.set("target_lufs", -20.0)
check("正常键不进 unknown_keys",
      "target_lufs" not in (getattr(c5, "unknown_keys", set()) or set()))
c5.update({"eq_gains": [0] * 10, "no_such_key": 1})
check("update 也会记", "no_such_key" in c5.unknown_keys, c5.unknown_keys)

print("== 23) Tk 回退 _watch_status 读畸形状态不崩（v1.10.15） ==")
import ui_main as UI  # noqa: E402
for bad in (None, 123, "abc", {"a": 1}, 1.5):
    check("_st_list(%r) = []" % (bad,), UI._st_list(bad) == [])
check("_st_list 保留合法列表", UI._st_list([1, 2]) == [1, 2])
for bad in (None, 123, [1], {"a": 1}):
    check("_st_str(%r) = ''" % (bad,), UI._st_str(bad) == "")
check("_st_str 保留合法字符串", UI._st_str("ok") == "ok")
for bad in (None, "abc", [1], {}, float("nan")):
    check("_st_int(%r) = 0" % (bad,), UI._st_int(bad) == 0)
check("_st_int 保留合法整数", UI._st_int("42") == 42)
# 整条状态喂进去：daemon 线程不能因一个坏字段崩掉、冻结整个界面
import queue as _q  # noqa: E402
import ipc as _ipc  # noqa: E402
import unittest.mock as _m  # noqa: E402
_bad_status = {"controlled": "abc", "muted": 123, "inputs": "oops",
               "outputs": None, "guard": "bad", "foreground": 999, "ts": 1}
_se, _mu, _gd = UI.StatusEngine(), type("M", (), {})(), type("G", (), {})()
_calls = {"n": 0}


def _fake_read():
    _calls["n"] += 1
    if _calls["n"] == 1:
        return _bad_status
    raise SystemExit  # 让 while True 循环退出，避免测试挂住


with _m.patch.object(_ipc, "read_status", side_effect=_fake_read), \
        _m.patch.object(_ipc, "status_age", return_value=0.0), \
        _m.patch.object(os.path, "getmtime", return_value=0.0):
    try:
        UI._watch_status(_se, _mu, _gd, {}, _q.Queue())
    except SystemExit:
        pass
check("畸形状态：inputs 兜底空列表", _se.status["inputs"] == [])
check("畸形状态：controlled 兜底 0", _mu.controlled == 0)
check("畸形状态：muted 兜底空列表", _mu.muted == [])
check("畸形状态：foreground 兜底空串", _mu.foreground == "")
check("畸形状态：guard 兜底空字典", _gd._s == {})

print("== 24) 程序增强配置（v1.10.16）：默认 / 归一化 / 中文备注 ==")
import config as CFG  # noqa: E402
check("默认无畏契约 150%",
      CFG.DEFAULTS["program_boost_map"].get("valorant-win64-shipping.exe") == 150)
check("默认无畏契约 枪战音效",
      CFG.DEFAULTS["program_effect_map"].get("valorant-win64-shipping.exe") == "枪战音效")
check("默认备注有中文（原神）",
      CFG.DEFAULTS["mute_note_map"].get("yuanshen.exe") == "原神")
check("三个未知进程名留空",
      not any(k in CFG.DEFAULTS["mute_note_map"]
              for k in ("dragon.exe", "dragonsoul.exe", "lss.exe")))
bad_bm = CFG._norm_boost_map({"A.exe": 200, "b.exe": "120", "c.exe": 99,
                               "d.exe": "xx", "e.exe": None, "f.exe": True})
check("提升音量夹到 100..150",
      bad_bm.get("a.exe") == 150 and bad_bm.get("b.exe") == 120
      and bad_bm.get("c.exe") == 100, bad_bm)
check("坏数值丢弃", "d.exe" not in bad_bm and "e.exe" not in bad_bm
      and "f.exe" not in bad_bm, bad_bm)
fm6 = CFG._norm_effect_map({"A.exe": "枪战音效", "b.exe": "不存在",
                             "c.exe": 3, "d.exe": "自定义"})
check("音效只认预设表名字", fm6 == {"a.exe": "枪战音效"}, fm6)
p6 = os.path.join(tempfile.mkdtemp(prefix="ab_boostcfg_"), "config.json")
with open(p6, "w", encoding="utf-8") as _f:
    json.dump({"program_boost_map": {"X.exe": 999, "y.exe": "abc"},
               "program_effect_map": {"X.exe": "枪战音效", "z.exe": "乱写"},
               "mute_note_map": "not-a-dict"}, _f)
c6 = Config(p6)
check("读盘后越界夹回 150",
      (c6.get("program_boost_map") or {}).get("x.exe") == 150,
      c6.get("program_boost_map"))
check("坏值被丢掉", "y.exe" not in (c6.get("program_boost_map") or {}))
check("乱写的音效被丢掉",
      (c6.get("program_effect_map") or {}) == {"x.exe": "枪战音效"},
      c6.get("program_effect_map"))
check("mute_note_map 类型坏保留默认", isinstance(c6.get("mute_note_map"), dict))

# 老用户磁盘上已有 mute_note_map（v1.8.5 起），新增的中文备注必须能补进来，
# 同时用户自己写过的（含显式清空）优先。
p7 = os.path.join(tempfile.mkdtemp(prefix="ab_notemerge_"), "config.json")
with open(p7, "w", encoding="utf-8") as _f:
    json.dump({"mute_note_map": {"yuanshen.exe": "我自己的备注",
                                 "starrail.exe": ""}}, _f)
c7 = Config(p7)
notes7 = c7.get("mute_note_map") or {}
check("老配置用户备注不被覆盖", notes7.get("yuanshen.exe") == "我自己的备注")
check("用户显式清空也算已有（不被默认值盖回）", notes7.get("starrail.exe") == "")
check("新增中文备注补进老配置", notes7.get("bh3.exe") == "崩坏3"
      and notes7.get("zenlesszonezero.exe") == "绝区零", notes7)

# 竞态：save() 写盘期间本进程又 set()（界面选设备/参数），内存里是更新的
# 用户意图，不能被这次写出的磁盘快照覆盖回去，否则改动被静默吞掉。
import config as _CFG
p8 = os.path.join(tempfile.mkdtemp(prefix="ab_saverace_"), "config.json")
with open(p8, "w", encoding="utf-8") as _f:
    json.dump({"output_device": "A"}, _f)
c8 = Config(p8)
with open(p8, "w", encoding="utf-8") as _f:   # 模拟别的进程改成 B
    json.dump({"output_device": "B"}, _f)
c8.set("output_device", "A")
_orig_replace = _CFG.os.replace
def _hook_replace(a, b):
    c8.set("output_device", "C", force=True)   # 写盘瞬间用户又改了
    return _orig_replace(a, b)
_CFG.os.replace = _hook_replace
try:
    c8.save()
finally:
    _CFG.os.replace = _orig_replace
check("save 写盘期间的新改动不被磁盘快照覆盖", c8.get("output_device") == "C",
      c8.get("output_device"))
c8.save()
_disk8 = json.load(open(p8, encoding="utf-8"))
check("竞态新改动下一轮正确落盘", _disk8.get("output_device") == "C", _disk8)

print("== 26) 升级场景：未知键保留 / 废弃键清理 / 配置目录探测不撞车 ==")
# (A) 双进程升级期间必然出现「旧核心 + 新界面」共存。旧进程落盘时如果
#     把所有不认识的键都删掉，新版刚写进去的配置就被削平了。
p9 = os.path.join(tempfile.mkdtemp(prefix="ab_fwd_"), "config.json")
with open(p9, "w", encoding="utf-8") as _f:
    json.dump({"target_lufs": -20.0, "brand_new_key": 42,
               "nested_new": {"x": 1}, "mute_others_in_game": True}, _f)
c9 = Config(p9)
c9.set("target_lufs", -21.0)
c9.save_now()
_d9 = json.load(open(p9, encoding="utf-8"))
check("旧进程落盘保留新版写的新键", _d9.get("brand_new_key") == 42
      and isinstance(_d9.get("nested_new"), dict), sorted(_d9))
check("旧进程落盘仍清理历史废弃键", "mute_others_in_game" not in _d9, sorted(_d9))
check("自己认识的键正常落盘", _d9.get("target_lufs") == -21.0, _d9.get("target_lufs"))
check("废弃键清单是显式白名单",
      CFG._OBSOLETE_KEYS == frozenset({"mute_others_in_game", "rdp_takeover"}),
      CFG._OBSOLETE_KEYS)

# (B) 配置目录探测：核心与界面几乎同时启动，共用一个 ".write_test" 时
#     后到者会删掉前者刚建的文件，前者被判成「不可写」而回落到 APPDATA ——
#     两个进程从此指着两份 config.json，界面改什么都没反应。
import config as _C2
_w9 = tempfile.mkdtemp(prefix="ab_dirprobe_")
_C2.app_dir = lambda: _w9
_C2._CONFIG_DIR = ""
_probe_re = None
_orig_open9 = open


class _Racer:
    """模拟另一进程在同一瞬间完成「建 .write_test 再删掉」。"""

    def __init__(self, path):
        self.path = path

    def __call__(self, path, *a, **k):
        f = _orig_open9(path, *a, **k)
        base = os.path.basename(str(path))
        if base.startswith(".write_test"):
            try:
                os.remove(path)      # 另一进程的 os.remove 抢先执行了
            except OSError:
                pass
        return f


import builtins as _bi
_bi.open = _Racer(_w9)
try:
    _d9dir = _C2.config_dir()
finally:
    _bi.open = _orig_open9
check("另一进程删探测文件也不误判为不可写", _d9dir == _w9, _d9dir)
check("探测文件用进程独立名字（无 .write_test 残留）",
      not any(x.startswith(".write_test") for x in os.listdir(_w9)),
      os.listdir(_w9))

# (C) 状态文件与日志必须跟着配置目录走。装进 Program Files 时 exe 目录只读，
#     若还写在那里：界面读不到状态 → 12 秒宽限期后自己关掉；日志静默丢失。
#     注意这两个路径是模块导入时按 config_dir() 定下的常量，本测试前面把
#     app_dir 改成了临时目录 —— 所以这里校验「定义方式」而不是「当前值」：
#     源码里必须用 config_dir()，不能用 app_dir()。
import ipc as _ipc2  # noqa: E402
import inspect as _insp
import main as _M2  # noqa: E402
_src_ipc = _insp.getsource(_ipc2)
_src_main = _insp.getsource(_M2)
check("状态文件按 config_dir() 定义（不写 exe 目录）",
      "STATUS_PATH = os.path.join(config_dir()" in _src_ipc
      and "app_dir()" not in _src_ipc.split("STATUS_PATH =")[1].split("\n")[0],
      _ipc2.STATUS_PATH)
check("日志文件按 config_dir() 定义（不写 exe 目录）",
      "LOG_PATH = os.path.join(config_dir()" in _src_main, _src_main[:0])
_custom = tempfile.mkdtemp(prefix="ab_status_")
_orig_sp = _ipc2.STATUS_PATH
_ipc2.STATUS_PATH = os.path.join(_custom, "s.json")
try:
    check("状态可写并可读回", _ipc2.write_status({"v": 1})
          and _ipc2.read_status().get("v") == 1)
finally:
    _ipc2.STATUS_PATH = _orig_sp

print("== 27) 配置文件里的 NaN/Infinity 字面量必须被清掉（v1.10.20） ==")
# json.load 按 Python 扩展接受 NaN / Infinity / -Infinity（非标准 JSON）。
# 它们能通过 isinstance 数值检查却没有任何有效含义，放进配置后保存时
# json.dump 会把 NaN 原样写回磁盘 → 配置文件变成别的工具读不了的非法 JSON。
# 现在 _coerce 对非有限值回退默认值，并在 load() 里标脏标 forced，
# 下次任何一次保存都会把磁盘上的坏值清掉。
import math as _math  # noqa: E402
pA = os.path.join(tempfile.mkdtemp(prefix="ab_nan_"), "config.json")
with open(pA, "w", encoding="utf-8") as _f:
    json.dump({"target_lufs": float("nan"), "max_boost_db": float("inf"),
               "block_ms": float("-inf"), "loud_preset": None,
               "enabled": "yes", "eq_gains": [float("nan"), 99.0, "x", 3.0]},
              _f)
cA = Config(pA)
check("NaN 目标响度回退默认", cA.get("target_lufs") == _DEFAULTS["target_lufs"],
      cA.get("target_lufs"))
check("Infinity 提升上限回退默认", cA.get("max_boost_db") == _DEFAULTS["max_boost_db"],
      cA.get("max_boost_db"))
check("-Infinity 块长回退默认", cA.get("block_ms") == _DEFAULTS["block_ms"],
      cA.get("block_ms"))
check("null 预设回退默认", cA.get("loud_preset") == _DEFAULTS["loud_preset"],
      repr(cA.get("loud_preset")))
check("类型错的布尔回退默认", cA.get("enabled") is True)
eg = cA.get("eq_gains")
check("eq_gains 坏段被规整（NaN→0、99→12、'x'→0）",
      eg == [0.0, 12.0, 0.0, 3.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0], eg)
check("坏值记了 load_error", bool(cA.load_error), cA.load_error)
check("load 标脏但不主动写盘", not cA.is_dirty()
      and "target_lufs" in cA._dirty_keys, (cA.is_dirty(), sorted(cA._dirty_keys)))
# 触发一次保存：磁盘上的坏值应被清掉，且严格 JSON 可序列化
cA.set("mute_enabled", False)
cA.save_now()
dA = json.load(open(pA, encoding="utf-8"))
check("保存后磁盘坏值被清掉",
      all(isinstance(dA.get(k), (int, float))
          and _math.isfinite(dA[k]) for k in ("target_lufs", "max_boost_db",
                                              "block_ms")), dA)
try:
    json.dumps(dA, allow_nan=False)
    _strict_ok = True
except ValueError:
    _strict_ok = False
check("保存后文件是严格 JSON（allow_nan=False 能序列化）", _strict_ok, dA)

print("== 28) 坏值清理不吞用户随后对同一键的修改（v1.10.20） ==")
pB = os.path.join(tempfile.mkdtemp(prefix="ab_nanuser_"), "config.json")
with open(pB, "w", encoding="utf-8") as _f:
    json.dump({"target_lufs": float("nan")}, _f)
cB = Config(pB)
cB.set("target_lufs", -23.0)          # 用户随后真的改成了 -23
cB.save_now()
dB = json.load(open(pB, encoding="utf-8"))
check("用户随后改的值不被清理机制吞掉", dB.get("target_lufs") == -23.0, dB)
try:
    json.dumps(dB, allow_nan=False)
    _strict_ok2 = True
except ValueError:
    _strict_ok2 = False
check("清理后仍是严格 JSON", _strict_ok2, dB)

print("== 29) 会话策略 session_policy（v1.11.0） ==")
# 默认值
check("DEFAULTS 默认 local_primary", _DEFAULTS.get("session_policy") == "local_primary")
# 老配置 rdp_takeover=True → 升级为 independent 并落盘
pS = os.path.join(tempfile.mkdtemp(prefix="ab_pol_"), "config.json")
with open(pS, "w", encoding="utf-8") as _f:
    json.dump({"rdp_takeover": True}, _f)
cS = Config(pS)
check("老 rdp_takeover=True 升级 independent",
      cS.get("session_policy") == "independent", cS.get("session_policy"))
cS.save_now()
dS = json.load(open(pS, encoding="utf-8"))
check("升级后落盘为 independent", dS.get("session_policy") == "independent", dS)
check("旧 rdp_takeover 键被废弃清理", "rdp_takeover" not in dS, dS.keys())
# 非法值回默认
pS2 = os.path.join(tempfile.mkdtemp(prefix="ab_pol2_"), "config.json")
with open(pS2, "w", encoding="utf-8") as _f:
    json.dump({"session_policy": "bogus"}, _f)
cS2 = Config(pS2)
check("非法 session_policy 回默认",
      cS2.get("session_policy") == "local_primary", cS2.get("session_policy"))
cS2.save_now()
dS2 = json.load(open(pS2, encoding="utf-8"))
check("回默认后落盘为 local_primary", dS2.get("session_policy") == "local_primary", dS2)

print("== 30) H7：用户手动 0 是最终意图，不被 _saved 弹回（v1.14.0）==")
dH = tempfile.mkdtemp(prefix="ab_h7_")
stateH = os.path.join(dH, "mute_state.json")
cfgH = os.path.join(dH, "config.json")
# 30.1 force_fg=false：后台压低 → 前台恢复 → 用户手动 0 → 后台 → 回前台仍 0
m, cfg = make_muter(["game.exe"], cfgH)
cfg["mute_force_fg"] = False
M.foreground_info = lambda: ("other.exe", 424242)
s = FakeSession("game.exe", live_pid, 1.0)
pump(m, s, base=0, n=15)
check("H7 后台先压到 0", s.SimpleAudioVolume.v < 0.01, s.SimpleAudioVolume.v)
M.foreground_info = lambda: ("game.exe", live_pid)
pump(m, s, base=100, n=20)
check("H7 前台恢复原值 1.0", abs(s.SimpleAudioVolume.v - 1.0) < 0.02, s.SimpleAudioVolume.v)
s.SimpleAudioVolume.v = 0.0                    # 用户手动静音
pump(m, s, base=200, n=15)
check("H7 前台手动 0 不回弹", s.SimpleAudioVolume.v < 0.01, s.SimpleAudioVolume.v)
st = disk(stateH)
check("H7 手动 0 立即写入 _saved 基线", abs(st["volumes"].get("game.exe", 1) - 0.0) < 1e-6, st)
check("H7 手动 0 不标记为被我们压低", "game.exe" not in st.get("pressed", []), st)
M.foreground_info = lambda: ("other.exe", 424242)
pump(m, s, base=300, n=15)
check("H7 再切后台仍为 0", s.SimpleAudioVolume.v < 0.01, s.SimpleAudioVolume.v)
M.foreground_info = lambda: ("game.exe", live_pid)
pump(m, s, base=400, n=20)
check("H7 再回前台不被 _saved 弹回 1.0", s.SimpleAudioVolume.v < 0.01,
      s.SimpleAudioVolume.v)
# 30.2 重启核心后仍保持用户手动 0
m2, cfg2 = make_muter(["game.exe"], cfgH)
cfg2["mute_force_fg"] = False
pump(m2, s, base=500, n=20)
check("H7 重启核心后手动 0 仍保持", s.SimpleAudioVolume.v < 0.01,
      s.SimpleAudioVolume.v)
m2.restore()
check("H7 restore 也不把手动 0 拉成 1.0", s.SimpleAudioVolume.v < 0.01,
      s.SimpleAudioVolume.v)

# 30.3 前台无 _orig 时用户手动 0（状态文件有正的基线且未被压低）
dH2 = tempfile.mkdtemp(prefix="ab_h7b_")
stateH2 = os.path.join(dH2, "mute_state.json")
with open(stateH2, "w", encoding="utf-8") as f:
    json.dump({"volumes": {"game.exe": 1.0}, "pressed": []}, f)
m3, cfg3 = make_muter(["game.exe"], os.path.join(dH2, "config.json"))
cfg3["mute_force_fg"] = False
M.foreground_info = lambda: ("game.exe", live_pid)
s3 = FakeSession("game.exe", live_pid, 0.0)
pump(m3, s3, base=0, n=10)
check("H7 无接管记录时手动 0 不弹回", s3.SimpleAudioVolume.v < 0.01,
      s3.SimpleAudioVolume.v)
check("H7 无接管记录时基线改成 0",
      abs(disk(stateH2)["volumes"].get("game.exe", 1) - 0.0) < 1e-6, disk(stateH2))

# 30.4 CRH-01（新状态格式）：后台压低态崩溃重启 → 前台仍按 _saved 还原
dH3 = tempfile.mkdtemp(prefix="ab_h7c_")
cfgH3 = os.path.join(dH3, "config.json")
m4, cfg4 = make_muter(["game.exe"], cfgH3)
cfg4["mute_force_fg"] = False
M.foreground_info = lambda: ("other.exe", 424242)
s4 = FakeSession("game.exe", live_pid, 0.8)
pump(m4, s4, base=0, n=15)
check("H7/CRH 后台压低", s4.SimpleAudioVolume.v < 0.01, s4.SimpleAudioVolume.v)
st4 = disk(os.path.join(dH3, "mute_state.json"))
check("H7/CRH 压低时落盘 pressed 标记", st4.get("pressed") == ["game.exe"], st4)
check("H7/CRH 压低时基线仍是用户原值 0.8",
      abs(st4["volumes"].get("game.exe", 0) - 0.8) < 0.02, st4)
s4.SimpleAudioVolume.v = 0.0                    # 核心已死、Windows 记住压低的 0
m5, cfg5 = make_muter(["game.exe"], cfgH3)
cfg5["mute_force_fg"] = False
M.foreground_info = lambda: ("game.exe", live_pid)
pump(m5, s4, base=100, n=20)
check("H7/CRH 崩溃重启后前台还原到 0.8", abs(s4.SimpleAudioVolume.v - 0.8) < 0.02,
      s4.SimpleAudioVolume.v)
check("H7/CRH 还原后解除 pressed 标记",
      disk(os.path.join(dH3, "mute_state.json")).get("pressed") == [],
      disk(os.path.join(dH3, "mute_state.json")))

# 30.5 force_fg=true：显式选项语义——前台强制满音量、丢弃手动值
dH4 = tempfile.mkdtemp(prefix="ab_h7d_")
m6, cfg6 = make_muter(["game.exe"], os.path.join(dH4, "config.json"))
cfg6["mute_force_fg"] = True
M.foreground_info = lambda: ("game.exe", live_pid)
s6 = FakeSession("game.exe", live_pid, 1.0)
pump(m6, s6, base=0, n=10)
s6.SimpleAudioVolume.v = 0.0
pump(m6, s6, base=100, n=15)
check("H7 force_fg=true 前台强制回 1.0（显式选项语义）",
      abs(s6.SimpleAudioVolume.v - 1.0) < 0.02, s6.SimpleAudioVolume.v)
M.foreground_info = lambda: ("other.exe", 424242)
pump(m6, s6, base=200, n=15)
check("H7 force_fg=true 后台仍压到 0", s6.SimpleAudioVolume.v < 0.01,
      s6.SimpleAudioVolume.v)

M.foreground_info = lambda: ("other.exe", 424242)

print()
print(f"通过 {PASS} · 失败 {FAIL}")
sys.exit(1 if FAIL else 0)
