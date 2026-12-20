# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all

datas = [('icon.ico', '.')]
binaries = []
hiddenimports = ['psutil', 'pystray', 'pystray._win32', 'ui_main', 'ipc',
                 'gui', 'theme', 'ui_kit', 'autostart', 'presets', 'procdesc',
                 'procloop',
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

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='音频均衡器',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['icon.ico'],
)
