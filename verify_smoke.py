# -*- coding: utf-8 -*-
"""一键回归冒烟（v1.14.18）：ruff + 文档一致性 + 关键纯逻辑 / 诊断包断言。

用法：``py -3.15 verify_smoke.py [--no-lint] [--no-docs]``
不启动界面、不读写真实配置（诊断包导出到临时目录）。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

ERRORS: list[str] = []


def check(name, fn):
    try:
        fn()
    except Exception as e:
        msg = "%s: %s: %s" % (name, type(e).__name__, e)
        ERRORS.append(msg)
        print("[FAIL] %s — %s" % (name, e))
    else:
        print("[ok] %s" % name)


def run_lint():
    r = subprocess.run(
        [sys.executable, "-m", "ruff", "check", ".", "--select", "F,B,E9",
         "--output-format", "concise"],
        cwd=HERE, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if "No module named ruff" in (r.stderr or ""):
        print("[skip] ruff 未安装，跳过静态检查")
        return
    if r.returncode != 0:
        raise AssertionError((r.stdout or r.stderr).strip()[:2000])


def run_docs():
    import check_docs
    issues = check_docs.collect_issues()
    if issues:
        raise AssertionError("; ".join(issues))


def smoke_version():
    import presets
    if not re.fullmatch(r"\d+\.\d+\.\d+", presets.VERSION):
        raise AssertionError("VERSION 格式异常：%r" % presets.VERSION)


def smoke_presets():
    import presets
    if not presets.LOUD_PRESETS or presets.LOUD_PRESETS[0][0] != "自定义":
        raise AssertionError("LOUD_PRESETS 首项应为「自定义」")
    if len(presets.EQ_PRESETS) < 2:
        raise AssertionError("EQ_PRESETS 数量异常")
    for name, spec, _desc in presets.LOUD_PRESETS:
        if spec is not None and not isinstance(spec, dict):
            raise AssertionError("LOUD_PRESETS 项 %s 的 spec 不是 dict" % name)


def smoke_hotkeys():
    import hotkeys
    if hotkeys.parse_hotkey("Ctrl+Alt+M") is None:
        raise AssertionError("parse_hotkey('Ctrl+Alt+M') 应可解析")
    if hotkeys.parse_hotkey("Ctrl+Alt+M") != hotkeys.parse_hotkey("ctrl+alt+m"):
        raise AssertionError("热键解析应对大小写不敏感")
    if hotkeys.parse_hotkey("Ctrl+") is not None:
        raise AssertionError("parse_hotkey('Ctrl+') 应判非法")
    if hotkeys.normalize_hotkey("ctrl+alt+m") != "Ctrl+Alt+M":
        raise AssertionError("normalize_hotkey 结果异常：%r"
                             % hotkeys.normalize_hotkey("ctrl+alt+m"))
    if hotkeys.normalize_hotkey("bad!!") != "":
        raise AssertionError("非法热键规范化应返回空串")


def smoke_diag_redact():
    import diag
    if "abc123" in diag.redact(
            "https://oapi.dingtalk.com/robot/send?access_token=abc123"):
        raise AssertionError("redact 未遮蔽 access_token")
    if "ghp_" in diag.redact("token ghp_" + "A" * 30):
        raise AssertionError("redact 未遮蔽 GitHub token")
    masked = diag._mask_obj({"api_token": "x", "webhook": "https://x", "n": 1,
                             "nested": {"password": "p"}})
    if masked["api_token"] != "***" or masked["webhook"] != "***":
        raise AssertionError("_mask_obj 未遮蔽敏感字段")
    if masked["nested"]["password"] != "***" or masked["n"] != 1:
        raise AssertionError("_mask_obj 嵌套脱敏异常")
    if not diag.default_export_path().endswith(".zip"):
        raise AssertionError("default_export_path 应以 .zip 结尾")


def smoke_diag_collect():
    import diag
    tmp = tempfile.mkdtemp(prefix="audio_diag_")
    try:
        out = diag.collect(os.path.join(tmp, "diag.zip"))
        with zipfile.ZipFile(out) as z:
            names = z.namelist()
            if "info.txt" not in names or "config_summary.json" not in names:
                raise AssertionError("诊断包缺少 info.txt / config_summary.json")
            info = z.read("info.txt").decode("utf-8")
            if diag.APP_NAME not in info or diag.app_version() not in info:
                raise AssertionError("info.txt 缺少应用名或版本号")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    args = set(sys.argv[1:])
    print("== 音频均衡器 一键回归冒烟 ==")
    if "--no-docs" not in args:
        check("文档一致性", run_docs)
    if "--no-lint" not in args:
        check("ruff (F,B,E9)", run_lint)
    check("版本号格式", smoke_version)
    check("预设表结构", smoke_presets)
    check("全局热键解析", smoke_hotkeys)
    check("诊断脱敏", smoke_diag_redact)
    check("诊断包导出", smoke_diag_collect)
    if ERRORS:
        print("\n结果：%d 项失败" % len(ERRORS))
        return 1
    print("\n结果：全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
