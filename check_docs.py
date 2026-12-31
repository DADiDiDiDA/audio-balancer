# -*- coding: utf-8 -*-
"""文档一致性校验：源码版本号 ↔ README / update.md / PROJECT.md（v1.14.18）。

只校验「版本号的值」，不校验行号（行号会随代码变动漂移）。
用法：``py check_docs.py``；返回 0 表示一致，1 表示有不一致项。
"""
from __future__ import annotations

import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

_VER_RE = r"v?([0-9][0-9A-Za-z.\-]*)"


def _read(name: str) -> str:
    with open(os.path.join(HERE, name), encoding="utf-8") as f:
        return f.read()


def source_version() -> str:
    import presets
    return presets.VERSION


def collect_issues() -> list[str]:
    issues: list[str] = []
    ver = source_version()
    if not re.fullmatch(r"\d+\.\d+\.\d+", ver):
        issues.append("presets.VERSION 不是 x.y.z 格式：%r" % ver)
    try:
        import diag
        if diag.app_version() != ver:
            issues.append("diag.app_version()=%s ≠ presets.VERSION=%s"
                          % (diag.app_version(), ver))
    except Exception as e:
        issues.append("diag.py 无法导入或 app_version 异常：%s" % e)

    # README：| 当前版本 | **vX** |
    try:
        readme = _read("README.md")
        m = re.search(r"\|\s*当前版本\s*\|\s*\*\*v([0-9][0-9A-Za-z.\-]*)\*\*", readme)
        if not m:
            issues.append("README.md 找不到「| 当前版本 | **vX** |」行")
        elif m.group(1) != ver:
            issues.append("README.md 当前版本=%s ≠ %s" % (m.group(1), ver))
    except OSError as e:
        issues.append("读不到 README.md：%s" % e)

    # update.md：最新条目 + 顶部摘要
    try:
        upd = _read("update.md")
        m = re.search(r"^##\s+v([0-9][^\s（(]*)", upd, re.M)
        if not m:
            issues.append("update.md 找不到「## vX」条目")
        else:
            if m.group(1) != ver:
                issues.append("update.md 最新条目=v%s ≠ %s" % (m.group(1), ver))
            head = upd[:m.start()]
            if ("**v%s（" % ver) not in head and ("**v%s(" % ver) not in head:
                issues.append("update.md 顶部摘要缺少「**v%s（…）」说明行" % ver)
    except OSError as e:
        issues.append("读不到 update.md：%s" % e)

    # PROJECT.md：核对基线里的 VERSION = "x.y.z"
    try:
        proj = _read("PROJECT.md")
        m = re.search(r'`(?:VERSION|APP_VERSION)\s*=\s*"([^"]+)"`', proj)
        if m and m.group(1) != ver:
            issues.append("PROJECT.md 核对基线版本=%s ≠ %s" % (m.group(1), ver))
    except OSError:
        pass
    return issues


def main() -> int:
    issues = collect_issues()
    if issues:
        for x in issues:
            print("[FAIL] %s" % x)
        print("文档一致性：%d 项不一致" % len(issues))
        return 1
    print("文档一致性：OK（v%s）" % source_version())
    return 0


if __name__ == "__main__":
    sys.exit(main())
