# -*- mode: python ; coding: utf-8 -*-


import sys
sys.path.insert(0, str(SPECPATH))
from standalone.build import core
from installer.verify_bundle import application_resource
from installer.orbit_build import build as orbit_payload

engine = core('windows-amd64-compatible')
a = Analysis(
    ['routewatch.py'],
    pathex=[],
    binaries=[],
    datas=[
        *orbit_payload(),
        ('installer/FlClash双出站覆写脚本.js', 'installer'),
        ('installer/RouteWatchRescue.ps1', 'installer'),
        (str(engine), 'standalone/bin'),
        ('standalone/assets/routes.json', 'standalone/assets'),
        ('standalone/assets/NOTICE.txt', 'standalone/assets'),
        ('standalone/assets/Mihomo-LICENSE.txt', 'standalone/assets'),
        ('assets/brands/google.png', 'assets/brands'),
        ('assets/brands/openai.png', 'assets/brands'),
        ('assets/brands/muse.png', 'assets/brands'),
        ('assets/brands/LICENSE-lobe-icons.txt', 'assets/brands'),
        ('assets/orbit/asia.webp', 'assets/orbit'),
        ('assets/orbit/pacific.webp', 'assets/orbit'),
        ('assets/orbit/NOTICE.txt', 'assets/orbit'),
    ],
    hiddenimports=['pystray._win32', 'PIL.WebPImagePlugin'],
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
    name='FlClashMonitor',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    icon='installer/app.ico',
    version=application_resource() if sys.platform == 'win32' else None,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
