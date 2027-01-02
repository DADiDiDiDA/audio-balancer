# -*- mode: python ; coding: utf-8 -*-
import io
import re

from PyInstaller.utils.hooks import collect_all
from PyInstaller.utils.win32.versioninfo import (VSVersionInfo, FixedFileInfo,
                                                 StringFileInfo, StringTable,
                                                 StringStruct, VarFileInfo,
                                                 VarStruct)

# 版本握手（v1.13.0）靠 exe 的文件版本资源识别新旧实例 —— 旧版 exe 没有这个
# 资源（file_version 返回 None，按「无版本字段」处理）。这里从 presets.py
# 读 VERSION 打进资源，保证资源号与状态文件里的 core_version 一致。
_m = re.search(r'VERSION\s*=\s*"([\d.]+)"',
               io.open('presets.py', encoding='utf-8').read())
_v = _m.group(1) if _m else '0.0.0'
_vp = [int(x) for x in _v.split('.')]
while len(_vp) < 4:
    _vp.append(0)
_vt = tuple(_vp[:4])

_version_info = VSVersionInfo(
    ffi=FixedFileInfo(
        filevers=_vt, prodvers=_vt,
        mask=0x3F, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0,
        date=(0, 0)),
    kids=[
        StringFileInfo([
            StringTable('080404B0', [
                StringStruct('CompanyName', ''),
                StringStruct('FileDescription', '音频均衡器'),
                StringStruct('FileVersion', _v),
                StringStruct('InternalName', 'AudioBalancer'),
                StringStruct('LegalCopyright', ''),
                StringStruct('OriginalFilename', '音频均衡器.exe'),
                StringStruct('ProductName', '音频均衡器'),
                StringStruct('ProductVersion', _v)])]),
        VarFileInfo([VarStruct('Translation', [2052, 1200])]),
    ])

datas = [('icon.ico', '.')]
binaries = []
hiddenimports = ['psutil', 'pystray', 'pystray._win32', 'ui_main', 'ipc',
                 'gui', 'theme', 'ui_kit', 'autostart', 'presets', 'procdesc',
                 'procloop', 'demo_audio', 'diag', 'hotkeys',
                 # Qt 界面（默认）：ui_main 在函数内 import，这里显式列出，
                 # 避免某天打包漏掉某个子模块导致「界面起不来只剩托盘」
                 'ui_qt', 'ui_qt.qt_win', 'ui_qt.qt_pages', 'ui_qt.qt_widgets',
                 'ui_qt.qt_theme', 'ui_qt.qt_extra', 'ui_qt.qt_backdrop']
tmp_ret = collect_all('soundcard')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('comtypes')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('pycaw')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

# --- onedir（v1.14.8 起）：exe 只含引导器与 PYZ，依赖 / 资源输出到 _internal\ ---
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='音频均衡器',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    version=_version_info,
    # v1.14.22：程序必须管理员运行——exe 清单要求提权（启动即弹 UAC），
    # 音频引擎 / 设备会话 / 进程守护等操作全部以管理员身份执行
    uac_admin=True,
    icon=['icon.ico'],
    contents_directory='_internal',
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='音频均衡器',
)
