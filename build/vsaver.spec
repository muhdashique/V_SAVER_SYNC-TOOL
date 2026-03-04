# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['D:\\IMC SYNC _TOOLS\\V_SAVER\\V_SAVER_synctool\\sync_app.py'],
    pathex=[],
    binaries=[],
    datas=[('D:\\IMC SYNC _TOOLS\\V_SAVER\\V_SAVER_synctool\\config.json', '.'), ('D:\\IMC SYNC _TOOLS\\V_SAVER\\V_SAVER_synctool\\vcare_icon.png', '.'), ('D:\\IMC SYNC _TOOLS\\V_SAVER\\V_SAVER_synctool\\vcare_icon_clean.png', '.'), ('D:\\IMC SYNC _TOOLS\\V_SAVER\\V_SAVER_synctool\\imc_logo_white.png', '.')],
    hiddenimports=['pyodbc', 'requests', 'pystray', 'PIL', 'PIL.Image', 'PIL.ImageDraw', 'PIL.ImageTk', 'tkinter', 'tkinter.ttk'],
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
    name='vsaver',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['D:\\IMC SYNC _TOOLS\\V_SAVER\\V_SAVER_synctool\\vcare.ico'],
)
