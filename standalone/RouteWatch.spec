# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
root = Path(SPECPATH).parent
data = [(str(root / 'installer' / 'FlClash双出站覆写脚本.js'), 'installer'),
        (str(root / 'assets' / 'brands'), 'assets/brands'),
        (str(root / 'standalone' / 'assets'), 'standalone/assets'),
        (str(root / 'work/standalone/upstream/mihomo.exe'), 'standalone/bin')]
a = Analysis([str(root/'routewatch.py')], pathex=[str(root)], binaries=[], datas=data,
             hiddenimports=['pystray._win32'], excludes=[], noarchive=False, optimize=0)
pyz = PYZ(a.pure)
exe = EXE(pyz,a.scripts,a.binaries,a.datas,[],name='RouteWatch-4.0.0-preview.1-x64',
          debug=False,bootloader_ignore_signals=False,strip=False,upx=False,console=False,
          icon=str(root/'installer/app.ico'),disable_windowed_traceback=True)
