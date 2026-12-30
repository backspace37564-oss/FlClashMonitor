"""Build the private WebView2 surface. No SDK download is made by the installed app."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
SDK = '1.0.2957.106'
PACKAGE_SHA256 = '4c35a54835b63954159eac1d5b7a60ae617a41dbb5b73bfdb11c4870a891080a'
BASE = 'https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/'
CONTENTS = {
    'lib/net462/Microsoft.Web.WebView2.Core.dll': 'cb8c852fcc4ef55d630b64d171dc11538bb25258041ed22cf31735982a2e09e3',
    'runtimes/win-x64/native/WebView2Loader.dll': '271b57e3ec03c436a15d80cafeb9fd1618a43793233d8b05c9446f8de0a51be4',
    'LICENSE.txt': '0af8f1b807512aae39c2ac1aa4d0cae65cabecb6fd554b8439a5162a0d6eca55',
    'NOTICE.txt': '106423785c5b7eba0a8e61d1837f2132e9c828e20ad530f565d981c1df60dd90',
}
WEB_FILES = ('index.html', 'dashboard.css', 'motion.js', 'dashboard.js',
             'manrope.woff2', 'manrope.txt')
OUTPUT = 'OrbitView.exe'


def unpack_sdk(package, folder):
    """Only four exact files from a fixed, verified Microsoft package."""
    if hashlib.sha256(package.read_bytes()).hexdigest() != PACKAGE_SHA256:
        raise ValueError("Unexpected Microsoft.Web.WebView2 package digest")
    with ZipFile(package) as sdk:
        files = {key: sdk.read(key) for key in CONTENTS}
    if any(hashlib.sha256(data).hexdigest() != CONTENTS[name] for name, data in files.items()):
        raise ValueError("Unexpected WebView2 SDK content")
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for key, data in files.items():
        dest = folder / Path(key).name
        dest.write_bytes(data)
        paths.append(dest)
    return paths


def fetch_sdk(target):
    # Build time only. An offline build may set FLCLASHMONITOR_WEBVIEW2_SDK.
    import urllib.request
    from tempfile import NamedTemporaryFile
    target.parent.mkdir(parents=True, exist_ok=True)
    url = f'{BASE}{SDK}/microsoft.web.webview2.{SDK}.nupkg'
    with urllib.request.urlopen(url, timeout=60) as response:
        raw = response.read(32*1024*1024)
    if hashlib.sha256(raw).hexdigest() != PACKAGE_SHA256:
        raise ValueError("WebView2 package download failed verification")
    with NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        tmp.write(raw)
    Path(tmp.name).replace(target)


def build():
    if sys.platform != 'win32' or sys.maxsize < 2**32:
        raise RuntimeError('OrbitView requires the Windows x64 build machine')
    folder = ROOT / 'build' / 'orbit-host'
    provided = os.environ.get('FLCLASHMONITOR_WEBVIEW2_SDK')
    package = Path(provided) if provided else ROOT / 'work' / 'sdk' / f'webview2.{SDK}.nupkg'
    if not provided and not package.is_file():
        fetch_sdk(package)
    deps = unpack_sdk(package, folder)
    csc = Path(os.environ['SystemRoot']) / 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
    output = folder / OUTPUT
    subprocess.run([str(csc), '/nologo', '/target:winexe', '/optimize+', '/platform:x64',
                    '/warnaserror+', '/codepage:65001', '/out:' + str(output),
                    '/reference:System.Windows.Forms.dll', '/reference:System.Drawing.dll',
                    '/reference:' + str(deps[0]), str(ROOT / 'installer/OrbitView.cs')],
                   check=True, cwd=ROOT, creationflags=subprocess.CREATE_NO_WINDOW)
    return [(str(item), 'orbit-host') for item in deps + [output]] + [
        (str(ROOT / 'assets/dashboard' / name), 'assets/dashboard') for name in WEB_FILES]


if __name__ == '__main__':
    print(build())
