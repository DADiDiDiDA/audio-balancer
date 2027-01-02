# -*- coding: utf-8 -*-
"""统一诊断：日志目录、崩溃日志与一键导出诊断包（v1.14.18）。

- ``log_dir()``：本程序日志目录（与核心 / 界面写日志的目录一致）
- ``install_crash_hook()``：未捕获异常追加进 <log_dir>/crash.log
- ``collect()``：最近若干天日志 + 脱敏后的配置摘要打成 zip
- ``open_log_dir()``：资源管理器打开日志目录

命令行：``py diag.py [输出.zip]`` 直接生成诊断包并打印路径。
"""
from __future__ import annotations

import fnmatch
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
import traceback
import zipfile

APP_NAME = "音频均衡器"
MAX_LOG_BYTES = 2 * 1024 * 1024        # 单个日志最多收 2MB（取末尾）
MAX_TOTAL_BYTES = 20 * 1024 * 1024     # 整个诊断包上限
CRASH_MAX_BYTES = 1024 * 1024          # crash.log 超过 1MB 轮转为 .1

_SECRET_KEY_RE = re.compile(
    r"(token|secret|password|passwd|webhook|ding|cookie|api[_-]?key|authorization)", re.I)
_SECRET_TEXT_RES = (
    (re.compile(r"((?:access_token|token|secret|webhook|password|passwd|api[_-]?key)=)"
                r"[^&\s\"'<>]+", re.I), r"\1***"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.I), r"\1***"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "***"),
)


def app_version() -> str:
    from presets import VERSION
    return VERSION


def log_dir() -> str:
    from config import config_dir
    return config_dir()


# ==================== 管理员运行（v1.14.22） ====================

ENTRY_SCRIPT = "main.py"      # 源码方式提权重启时的入口脚本（与 diag.py 同目录）


def is_admin() -> bool:
    """当前进程是否管理员（非 Windows 视为满足，不做提权）。"""
    if os.name != "nt":
        return True
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def elevation_command(extra_args=None) -> tuple:
    """以管理员身份重启本程序所需的 (exe, 参数行)。打包版：exe + 原参数；
    源码版：当前 Python 解释器 + 入口脚本 + 原参数。"""
    args = [str(a) for a in (sys.argv[1:] if extra_args is None else extra_args)]
    if getattr(sys, "frozen", False):
        return os.path.abspath(sys.executable), subprocess.list2cmdline(args)
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), ENTRY_SCRIPT)
    return os.path.abspath(sys.executable), subprocess.list2cmdline([script] + args)


def relaunch_as_admin(extra_args=None) -> tuple:
    """ShellExecuteW("runas") 以管理员身份重新启动本程序：返回 (ok, 说明)。"""
    if os.name != "nt":
        return True, ""
    exe, params = elevation_command(extra_args)
    try:
        import ctypes
        shell32 = ctypes.windll.shell32
        try:
            shell32.ShellExecuteW.restype = ctypes.c_void_p
            shell32.ShellExecuteW.argtypes = [
                ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int]
        except Exception:
            pass
        rc = shell32.ShellExecuteW(None, "runas", exe, params, os.getcwd(), 1)
        val = int(rc or 0)
        if val > 32:
            return True, ""
        if val == 5:
            return False, "用户取消了 UAC 提权（ShellExecuteW 返回 5）"
        return False, "ShellExecuteW 返回 %d（启动失败）" % val
    except Exception as e:
        return False, str(e)


def write_crash_text(label: str, text: str, component: str = "") -> None:
    """写一条异常到 crash.log（1MB 轮转；label 写进标题）。"""
    try:
        path = os.path.join(log_dir(), "crash.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            if os.path.getsize(path) > CRASH_MAX_BYTES:
                os.replace(path, path + ".1")
        except OSError:
            pass
        tag = (" · " + component) if component else ""
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n===== %s · v%s%s · %s =====\n%s" % (
                time.strftime("%Y-%m-%d %H:%M:%S"), app_version(), tag, label,
                redact(text)))
    except Exception:
        pass


def install_thread_hooks(component: str = "") -> None:
    """后台线程未捕获异常与 unraisable 异常也写入 crash.log（幂等，链住已有钩子）。"""
    if getattr(sys, "_diag_thread_hooks", False):
        return
    sys._diag_thread_hooks = True
    prev_thread = threading.excepthook

    def _thread_hook(args):
        if getattr(args, "exc_type", None) is not SystemExit:
            try:
                name = getattr(getattr(args, "thread", None), "name", "?") or "?"
                write_crash_text(
                    "后台线程 %s 未捕获异常" % name,
                    "".join(traceback.format_exception(
                        args.exc_type, args.exc_value, args.exc_traceback)), component)
            except Exception:
                pass
        try:
            if prev_thread:
                prev_thread(args)
        except Exception:
            pass

    threading.excepthook = _thread_hook
    prev_un = sys.unraisablehook

    def _unraisable(u):
        try:
            write_crash_text(
                "unraisable 异常（对象 %r）" % (getattr(u, "object", None),),
                "".join(traceback.format_exception(
                    u.exc_type, u.exc_value, u.exc_traceback)), component)
        except Exception:
            pass
        try:
            if prev_un:
                prev_un(u)
        except Exception:
            pass

    sys.unraisablehook = _unraisable


def _log_candidates():
    """返回 [(标签, 目录, 文件名模式...)]，按标签建 zip 子目录避免重名覆盖。"""
    from config import app_dir, config_dir
    names = ("音频均衡器.log*", "ui_qt_error.log*", "ui_stdout.log*",
             "ui_stderr.log*", "crash.log*")
    out = [("config", config_dir(), names), ("app", app_dir(), names)]
    temp = os.environ.get("TEMP")
    if temp:
        out.append(("temp", temp, ("ui_stdout.log*", "ui_stderr.log*")))
    return out


def _config_paths():
    from config import _base_config_path
    return [_base_config_path()]


def redact(text: str) -> str:
    for rx, rep in _SECRET_TEXT_RES:
        text = rx.sub(rep, text)
    return text


def _mask_obj(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if (isinstance(k, str) and _SECRET_KEY_RE.search(k)
                    and not isinstance(v, (dict, list))):
                out[k] = "***" if v not in (None, "", False) else v
            else:
                out[k] = _mask_obj(v)
        return out
    if isinstance(obj, list):
        return [_mask_obj(x) for x in obj]
    return obj


def default_export_path() -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    ver = app_version()
    stem = "诊断包_%s%s_%s.zip" % (APP_NAME, ("_v" + ver) if ver else "", stamp)
    desktop = os.path.join(os.path.expanduser("~"), "Desktop")
    base = desktop if os.path.isdir(desktop) else os.path.expanduser("~")
    return os.path.join(base, stem)


def _collect_logs(cutoff: float):
    entries = []
    omitted = []
    seen = set()
    total = 0
    for tag, base, patterns in _log_candidates():
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            if not any(fnmatch.fnmatch(name, p) for p in patterns):
                continue
            path = os.path.join(base, name)
            if not os.path.isfile(path):
                continue
            real = os.path.normcase(os.path.realpath(path))
            if real in seen:
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_mtime < cutoff and "crash" not in name:
                continue
            seen.add(real)
            try:
                with open(path, "rb") as f:
                    if st.st_size > MAX_LOG_BYTES:
                        f.seek(st.st_size - MAX_LOG_BYTES)
                    data = f.read()
            except OSError as e:
                omitted.append("%s（读取失败：%s）" % (path, e))
                continue
            if total + len(data) > MAX_TOTAL_BYTES:
                omitted.append("%s（超出诊断包总大小上限）" % path)
                continue
            total += len(data)
            text = data.decode("utf-8", errors="replace")
            entries.append(("logs/%s/%s" % (tag, name), redact(text).encode("utf-8")))
    return entries, omitted


def _collect_configs():
    out = {}
    for path in _config_paths():
        try:
            with open(path, encoding="utf-8-sig") as f:
                obj = json.load(f)
            out[os.path.basename(path)] = _mask_obj(obj)
        except OSError:
            continue
        except ValueError as e:
            out[os.path.basename(path)] = {"_error": "配置不是有效 JSON：%s" % e}
    return out


def collect(out_path: str | None = None, days: int = 7) -> str:
    """把最近 ``days`` 天的日志与脱敏配置摘要打成 zip，返回 zip 路径。"""
    if not out_path:
        out_path = default_export_path()
    out_path = os.path.abspath(out_path)
    parent = os.path.dirname(out_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    cutoff = time.time() - max(0, days) * 86400
    entries, omitted = _collect_logs(cutoff)
    cfg = _collect_configs()
    lines = [
        "应用：%s v%s" % (APP_NAME, app_version()),
        "生成时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S"),
        "系统：%s" % platform.platform(),
        "Python：%s（frozen=%s）" % (platform.python_version(), getattr(sys, "frozen", False)),
        "可执行文件：%s" % sys.executable,
        "日志目录：%s" % log_dir(),
        "收集日志：%d 个文件" % len(entries),
    ]
    lines += ["  - %s" % arc for arc, _ in entries]
    if omitted:
        lines += ["未收集："] + ["  - %s" % x for x in omitted]
    lines.append("配置摘要已脱敏（token / webhook / password / secret 等字段替换为 ***）。")
    info = "\n".join(lines) + "\n"
    tmp = out_path + ".tmp"
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("info.txt", info)
            z.writestr("config_summary.json",
                       json.dumps(cfg, ensure_ascii=False, indent=2))
            for arc, data in entries:
                z.writestr(arc, data)
        os.replace(tmp, out_path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    return out_path


def install_crash_hook(component: str = "") -> None:
    """未捕获异常写进 <log_dir>/crash.log，再交回原钩子照常输出。"""
    if getattr(sys, "_diag_crash_hook", False):
        return
    sys._diag_crash_hook = True
    prev = sys.excepthook

    def _hook(exc_type, exc, tb):
        try:
            text = "".join(traceback.format_exception(exc_type, exc, tb))
            path = os.path.join(log_dir(), "crash.log")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            try:
                if os.path.getsize(path) > CRASH_MAX_BYTES:
                    os.replace(path, path + ".1")
            except OSError:
                pass
            tag = (" · " + component) if component else ""
            with open(path, "a", encoding="utf-8") as f:
                f.write("\n===== %s · v%s%s =====\n%s" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"), app_version(), tag,
                    redact(text)))
        except Exception:
            pass
        if prev is not None:
            try:
                prev(exc_type, exc, tb)
            except Exception:
                pass

    sys.excepthook = _hook


def open_log_dir() -> bool:
    d = log_dir()
    try:
        os.makedirs(d, exist_ok=True)
        os.startfile(d)
        return True
    except Exception:
        return False


def crash_recent(max_age_sec: float = 86400.0) -> str:
    """最近一段时间 crash.log 有新异常则返回提示摘要，否则返回空串（v1.14.23）。

    只读不写；供启动后延迟几秒做托盘提示——常驻程序崩溃只写日志等于没人
    发现。摘要带最后一条记录的标题行（===== 时间戳 =====）与文件位置。"""
    try:
        path = os.path.join(log_dir(), "crash.log")
        st = os.stat(path)
        if time.time() - st.st_mtime > max_age_sec or st.st_size <= 0:
            return ""
        tail = ""
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(max(0, st.st_size - 2048))
            tail = f.read()
        last = ""
        for ln in reversed(tail.splitlines()):
            ln = ln.strip()
            if ln:
                last = ln
                break
        if len(last) > 200:
            last = last[:200] + "…"
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))
        return "最后记录 %s：%s（详见 %s）" % (when, last or "未知异常", path)
    except OSError:
        return ""
    except Exception:
        return ""


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    out = args[0] if args else None
    print(collect(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
