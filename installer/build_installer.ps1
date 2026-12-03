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
        if ($LASTEXITCODE -ne 0 -or -not $Version) { throw "Could not read APP_VERSION." }
    }

    $Ico = Join-Path $PSScriptRoot "app.ico"
    if (-not (Test-Path $Ico)) {
        & $Py -c "from pathlib import Path; from PIL import Image, ImageDraw; img=Image.new('RGBA',(512,512),(0,0,0,0)); d=ImageDraw.Draw(img); d.ellipse((32,32,480,480),fill='#3b6fe0',outline='white',width=24); d.line([(112,272),(192,272),(240,160),(296,352),(336,248),(408,248)],fill='white',width=32,joint='curve'); img.save(Path(r'$Ico'),format='ICO',sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])"
        if ($LASTEXITCODE -ne 0) { throw "Could not generate the application icon." }
    }

    Write-Host "[1/3] 运行回归测试..."
    & $Py verify.py
    if ($LASTEXITCODE -ne 0) { throw "Regression tests failed." }

    Write-Host "[2/3] 打包干净的 FlClashMonitor.exe..."
    & $Py -m PyInstaller --clean --noconfirm --distpath build\stage --workpath build\pyi_stage FlClashMonitor.spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed." }

    Write-Host "[3/3] 编译一键安装包..."
    $IsccCandidates = @(
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        "C:\Program Files\Inno Setup 6\ISCC.exe"
    )
    $Iscc = $IsccCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $Iscc) { throw "未找到 Inno Setup 6 (ISCC.exe)" }

    $SetupStage = Join-Path $Root ("build\setup-" + [guid]::NewGuid().ToString("N"))
    $SetupName = "FlClashMonitor-Setup-v$Version.exe"
    & $Iscc "/DMyAppVersion=$Version" "/O$SetupStage" (Join-Path $PSScriptRoot "FlClashMonitor.iss")
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed." }
    $ReleaseDir = Join-Path $Root "release"
    New-Item -ItemType Directory -Force -Path $ReleaseDir | Out-Null
    Move-Item -LiteralPath (Join-Path $SetupStage $SetupName) -Destination (Join-Path $ReleaseDir $SetupName) -Force
    Write-Host "打包完成：release\$SetupName"
}
finally {
    Pop-Location
}
