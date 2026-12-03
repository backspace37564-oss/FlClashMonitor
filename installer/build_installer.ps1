param(
    [string]$Version = ""
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Push-Location $Root
try {
    $Py = Join-Path $Root ".venv\Scripts\python.exe"
    if (-not (Test-Path $Py)) { throw "未找到 .venv Python：$Py" }
    if (-not $Version) {
        $Version = (& $Py -c "import monitor; print(monitor.APP_VERSION)").Trim()
    }

    $Ico = Join-Path $PSScriptRoot "app.ico"
    if (-not (Test-Path $Ico)) {
        & $Py -c "from pathlib import Path; from PIL import Image, ImageDraw; img=Image.new('RGBA',(512,512),(0,0,0,0)); d=ImageDraw.Draw(img); d.ellipse((32,32,480,480),fill='#3b6fe0',outline='white',width=24); d.line([(112,272),(192,272),(240,160),(296,352),(336,248),(408,248)],fill='white',width=32,joint='curve'); img.save(Path(r'$Ico'),format='ICO',sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])"
    }

    Write-Host "[1/3] 运行回归测试..."
    & $Py verify.py

    Write-Host "[2/3] 打包干净的 FlClashMonitor.exe..."
    & $Py -m PyInstaller --clean --noconfirm --onefile --windowed --icon $Ico `
        --hidden-import pystray._win32 `
        --distpath build\stage --workpath build\pyi_stage --specpath build\pyi_stage `
        --name FlClashMonitor main.py

    Write-Host "[3/3] 编译一键安装包..."
    $IsccCandidates = @(
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        "C:\Program Files\Inno Setup 6\ISCC.exe"
    )
    $Iscc = $IsccCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $Iscc) { throw "未找到 Inno Setup 6 (ISCC.exe)" }

    & $Iscc "/DMyAppVersion=$Version" (Join-Path $PSScriptRoot "FlClashMonitor.iss")
    Write-Host "打包完成：release\FlClashMonitor-Setup-v$Version.exe"
}
finally {
    Pop-Location
}
