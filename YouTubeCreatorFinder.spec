# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_data_files
from PyInstaller.utils.hooks import collect_submodules
from PyInstaller.utils.hooks import collect_all

import flet_desktop  # Fail fast at build time if flet-desktop is missing

datas = [('assets', 'assets')]
binaries = []
hiddenimports = ['keyring.backends.Windows']
datas += collect_data_files('certifi')
datas += collect_data_files('httplib2')
datas += collect_data_files('googleapiclient')
hiddenimports += collect_submodules('keyring.backends')
for pkg_name in ('flet', 'flet_desktop'):
    tmp_ret = collect_all(pkg_name)
    datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['gui_app.py'],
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
    name='YouTubeCreatorFinder',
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
    icon=['assets/app_logo.ico'],
)
