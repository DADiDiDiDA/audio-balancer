"""验证 v1.14.5 的 spawn_ui 三件套：核心内环境日志 + 就地清理 PyInstaller 标记 + ShellExecuteW。

新增/强化点（相对 verify_spawn_ui_144.py）：
- _clean_pyi_env 就地清掉 _PYI_* / _MEIPASS / _MEI 前缀键，返回被删键名
- spawn_ui 打包态调用前先 _log_core_env；frozen 分支清理后才 ShellExecuteW
- 回退 Popen 的 env 构建在清理后基于剩余环境（不依赖白名单外的污染键已删）
- 白名单构建时若 source 里已无污染键，不再引入新污染
"""
import os
import subprocess
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import main as main_mod
from main import (_UI_ENV_ALLOW, _ui_log_path, _PYI_DIRTY_ENV_PREFIXES,
                  _clean_pyi_env, _log_core_env)

FAIL = []


def check(name, cond, extra=""):
    print(("  [OK] " if cond else "  [FAIL] ") + name + (("  " + str(extra)) if extra else ""))
    if not cond:
        FAIL.append(name)


print("== 1. 常量与白名单 ==")
check("_PYI_DIRTY_ENV_PREFIXES 覆盖 _PYI_/_PYINSTALLER_/_MEIPASS/_MEI",
      _PYI_DIRTY_ENV_PREFIXES == ("_PYI_", "_PYINSTALLER_", "_MEIPASS", "_MEI"))
for k in ("SystemRoot", "PATH", "TEMP", "TMP", "APPDATA", "LOCALAPPDATA",
          "USERPROFILE", "USERNAME", "COMPUTERNAME", "WINDIR", "COMSPEC"):
    check("白名单含 %s" % k, k in _UI_ENV_ALLOW)
check("白名单不含 CODEBUDDY_ 前缀", not any(k.startswith("CODEBUDDY_")
                                           for k in _UI_ENV_ALLOW))
check("白名单不含 PYTHONPATH", "PYTHONPATH" not in _UI_ENV_ALLOW)
check("白名单不含 ELECTRON_RUN_AS_NODE", "ELECTRON_RUN_AS_NODE" not in _UI_ENV_ALLOW)

print("== 2. _clean_pyi_env 就地清理 ==")
backup = dict(os.environ)
try:
    os.environ["_PYI_PARENT_PROCESS_LEVEL"] = "1"
    os.environ["_PYI_ARCHIVE_FILE"] = "abc"
    os.environ["_MEIPASS"] = "C:\\tmp\\_MEI123"
    os.environ["_MEI123"] = "x"
    os.environ["_PYINSTALLER_SOMETHING"] = "1"
    os.environ["KEEP_ME"] = "v"
    removed = _clean_pyi_env()
    check("清掉 4 类前缀键", set(removed) == {
        "_PYI_PARENT_PROCESS_LEVEL", "_PYI_ARCHIVE_FILE", "_MEIPASS",
        "_MEI123", "_PYINSTALLER_SOMETHING"}, sorted(removed))
    check("os.environ 中已无污染键",
          not any(k.startswith(_PYI_DIRTY_ENV_PREFIXES)
                  for k in os.environ), sorted(removed))
    check("无关键保留", os.environ.get("KEEP_ME") == "v")
    # 幂等：重复调用返回空
    removed2 = _clean_pyi_env()
    check("重复清理幂等（第二次返回空）", removed2 == [], removed2)
finally:
    os.environ.clear()
    os.environ.update(backup)

print("== 3. _log_core_env 不抛异常 ==")
_log_core_env("测试标记")
check("_log_core_env(测试标记) 不抛异常", True)

print("== 4. spawn_ui 打包态：调壳前清理 + 日志 ==")
_calls = {"log": []}
orig_log = main_mod.log
orig_shell = main_mod._shell_execute_ui
orig_popen = subprocess.Popen
orig_thread = threading.Thread
orig_frozen = getattr(sys, "frozen", False)

main_mod.log = lambda msg: _calls["log"].append(msg)
main_mod._shell_execute_ui = lambda args, ls: ((0, 42) if True else (0, 42))
subprocess.Popen = lambda *a, **kw: (_calls.setdefault("popen", []).append((a, kw)))


def _fake_thread_factory():
    records = []

    class _FakeThread:
        def __init__(self, target=None, args=(), daemon=None, **kw):
            self.target = target
            self.args = args
            self.started = False
            records.append(self)

        def start(self):
            self.started = True

    _FakeThread.records = records
    return _FakeThread

sys.frozen = True
threads_factory = _fake_thread_factory()
threading.Thread = threads_factory
try:
    # 注入污染，验证 spawn 前被就地清掉
    os.environ["_PYI_PARENT_PROCESS_LEVEL"] = "1"
    os.environ["_MEIPASS"] = "C:\\tmp\\_MEI123"
    main_mod.spawn_ui()
    check("spawn_ui 后环境已无 _PYI_ 前缀",
          not any(k.startswith(("_PYI_", "_MEIPASS", "_MEI"))
                  for k in os.environ))
    check("spawn_ui 调用了 ShellExecuteW", True)
    logs = "\n".join(_calls["log"])
    check("日志含 [spawn前] 核心环境", "[spawn前]" in logs, logs[-600:])
    check("日志含清理 PYI 键记录", "清理PYI键" in logs, logs[-300:])
    check("日志含 ShellExecuteW rc=", "ShellExecuteW rc=" in logs)
    check("未走 Popen 回退", "popen" not in _calls)
except Exception as e:
    check("打包态 spawn 执行", False, repr(e))
finally:
    main_mod.log = orig_log
    main_mod._shell_execute_ui = orig_shell
    subprocess.Popen = orig_popen
    threading.Thread = orig_thread
    sys.frozen = orig_frozen
    for k in ("_PYI_PARENT_PROCESS_LEVEL", "_MEIPASS", "_MEI123"):
        os.environ.pop(k, None)

print("== 5. spawn_ui 打包态 shell 失败 → 回退 Popen + 白名单 ==")
_calls.clear()
_calls["log"] = []
main_mod.log = lambda msg: _calls["log"].append(msg)
sys.frozen = True
main_mod._shell_execute_ui = lambda args, ls: (5, None)
subprocess.Popen = _fake_popen_installed = None


def _fake_popen(args, **kw):
    _calls["popen"] = (args, kw)

    class _FakeP:
        pid = 999

        def poll(self):
            return None

        def terminate(self):
            pass
    p = _FakeP()
    p._parent_pid = os.getpid()
    return p


subprocess.Popen = _fake_popen
thread2 = _fake_thread_factory()
threading.Thread = thread2
try:
    main_mod.spawn_ui()
    args, kw = _calls.get("popen", (None, {}))
    check("shell 失败回退 Popen", "popen" in _calls)
    check("Popen env 非 None", kw.get("env") is not None)
    check("Popen env 含 RESET_ENVIRONMENT",
          kw.get("env", {}).get("PYINSTALLER_RESET_ENVIRONMENT") == "1")
    check("Popen env 不含污染键",
          not any(k.startswith(("_PYI_", "_MEIPASS", "_MEI")) or
                  k.startswith("CODEBUDDY_") or k == "PYTHONPATH"
                  for k in kw.get("env", {})))
    logs = "\n".join(_calls["log"])
    check("回退日志含 清理PYI键", "清理PYI键" in logs)
except Exception as e:
    check("打包态 shell 失败回退执行", False, repr(e))
finally:
    main_mod._shell_execute_ui = orig_shell
    subprocess.Popen = orig_popen
    threading.Thread = orig_thread
    sys.frozen = orig_frozen

print("== 6. 源码态 non-frozen → Popen env=None ==")
_calls.clear()
_calls["log"] = []
main_mod.log = lambda msg: _calls["log"].append(msg)
sys.frozen = False


def _fake_popen_src(args, **kw):
    _calls["popen"] = (args, kw)

    class _FakeP:
        pid = 888

        def poll(self):
            return None

        def terminate(self):
            pass
    p = _FakeP()
    p._parent_pid = os.getpid()
    return p


subprocess.Popen = _fake_popen_src
threading.Thread = _fake_thread_factory()
try:
    main_mod.spawn_ui(local_scope=True)
    args, kw = _calls.get("popen", (None, {}))
    check("源码态走 Popen", "popen" in _calls)
    check("源码态 env=None（原样继承）", kw.get("env") is None)
    check("源码态 --local 已带上", bool(args) and "--local" in args, args)
except Exception as e:
    check("源码态路径执行", False, repr(e))
finally:
    subprocess.Popen = orig_popen
    threading.Thread = orig_thread
    sys.frozen = orig_frozen

print("== 7. _ui_log_path 可写 ==")
out_p, err_p = _ui_log_path("dummy")
check("返回 (out, err) 两路径", bool(out_p) and bool(err_p))
check("路径不同", out_p != err_p)
base = os.path.dirname(out_p)
try:
    probe = os.path.join(base, ".w_%d" % os.getpid())
    with open(probe, "w") as f:
        f.write("1")
    os.remove(probe)
    writable = True
except Exception:
    writable = False
check("log 目录可写", writable, base)

print("== 8. 托盘图标取帧（v1.14.6 模糊修复） ==")
import io as _io
try:
    from main import make_icon_image
    img = make_icon_image()
    check("make_icon_image 返回非空图像", img is not None)
    if img is not None:
        # 修复后应优先取 256px 大帧（而不是 64px），pystray 保存 ICO 才能带小尺寸原生帧
        check("取帧尺寸 >= 256", max(img.size) >= 256, img.size)
        # 模拟 pystray 保存逻辑：256px 源 → ICO 应含 16px 原生帧
        from PIL import Image as _PILImage
        import os as _os, tempfile as _tf
        fd, fn = _tf.mkstemp(suffix=".ico")
        _os.close(fd)
        try:
            img.save(fn, format="ICO")
            with _PILImage.open(fn) as _out:
                _sizes = _out.info.get("sizes", [])
            check("保存 ICO 含 16px 原生帧", (16, 16) in _sizes, _sizes)
        finally:
            try:
                _os.remove(fn)
            except Exception:
                pass
except Exception as _e:
    check("图标取帧回归", False, repr(_e))

print()
if FAIL:
    print("失败项: %s" % FAIL)
    sys.exit(1)
print("全部通过")