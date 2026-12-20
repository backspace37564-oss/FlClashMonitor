param(
    [string]$Version = ""
)
function Test-InnoResourceLock {
    param([string]$CompilerOutput)
    # Windows PowerShell may wrap native stderr inside the API name or error code.
    $CompactText = $CompilerOutput -replace '\s+', ''
    return $CompactText -match 'EndUpdateResourcefailed[^()]{0,200}\(110\)'
}

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Push-Location $Root
try {
    $Py = Join-Path $Root ".venv\Scripts\python.exe"
    if (-not (Test-Path $Py)) { throw "未找到 .venv Python：$Py" }
    $SourceVersion = (& $Py -c "import monitor; print(monitor.APP_VERSION)").Trim()
    if ($LASTEXITCODE -ne 0 -or $SourceVersion -notmatch '^\d+\.\d+\.\d+$') { throw "Could not read APP_VERSION." }
    if ($Version -and $Version -ne $SourceVersion) { throw "Version differs from monitor.APP_VERSION." }
    $Version = $SourceVersion

    $Ico = Join-Path $PSScriptRoot "app.ico"
    & $Py -c "import sys,ui_kit; ui_kit.save_app_ico(sys.argv[1])" $Ico
    if ($LASTEXITCODE -ne 0) { throw "Could not generate the application icon." }

    Write-Host "[1/3] 运行回归测试..."
    & $Py verify.py
    if ($LASTEXITCODE -ne 0) { throw "Regression tests failed." }
    & $Py standalone/build.py prepare-windows
    if ($LASTEXITCODE -ne 0) { throw "Preparing the pinned engine failed." }
    & $Py -m unittest test_independent_runtime test_exit_regions test_node_card test_classic_inventory standalone.test_independent standalone.test_layout standalone.test_live standalone.test_update standalone.test_import installer.test_upgrade_wait test_upgrade_handoff standalone.test_policy_scope standalone.test_preflight installer.test_bundle_contract
    if ($LASTEXITCODE -ne 0) { throw "Independent mode or upgrade tests failed." }

    Write-Host "[2/3] 打包干净的 FlClashMonitor.exe..."
    $BuildId = [guid]::NewGuid().ToString("N")
    $StageDist = Join-Path $Root "build\stage-$BuildId"
    $StageWork = Join-Path $Root "build\pyi-stage-$BuildId"
    & $Py -m PyInstaller --clean --noconfirm --distpath $StageDist --workpath $StageWork FlClashMonitor.spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed." }
    $Check = Join-Path $PSScriptRoot "verify_bundle.py"
    $StagedExe = Join-Path $StageDist "FlClashMonitor.exe"
    & $Py $Check $StagedExe
    if ($LASTEXITCODE -ne 0) { throw "Bundled modules or override script do not match the source." }
    $CanonicalStage = Join-Path $Root "build\stage"
    New-Item -ItemType Directory -Force -Path $CanonicalStage | Out-Null
    Copy-Item -LiteralPath $StagedExe -Destination (Join-Path $CanonicalStage "FlClashMonitor.exe") -Force

    Write-Host "[3/3] 编译一键安装包..."
    $IsccCandidates = @(
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        "C:\Program Files\Inno Setup 6\ISCC.exe"
    )
    $Iscc = $IsccCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $Iscc) { throw "未找到 Inno Setup 6 (ISCC.exe)" }

    $SetupName = "FlClashMonitor-Setup-v$Version.exe"
    # A transient Windows resource file lock may interrupt the icon update.
    # Retry that specific failure only, using a new staging path on every try.
    for ($Attempt = 1; $Attempt -le 3; $Attempt++) {
        $SetupStage = Join-Path $Root ("build\setup-" + [guid]::NewGuid().ToString("N"))
        New-Item -ItemType Directory -Path $SetupStage | Out-Null
        $CompileLog = Join-Path $SetupStage "iscc.log"
        $OldErrorAction = $ErrorActionPreference
        try {
            $ErrorActionPreference = "Continue"
            & $Iscc "/DMyAppVersion=$Version" "/DMyAppSourceDir=$StageDist" "/O$SetupStage" (Join-Path $PSScriptRoot "FlClashMonitor.iss") *> $CompileLog
            $CompileStatus = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $OldErrorAction
        }
        Get-Content -LiteralPath $CompileLog -Tail 6
        if ($CompileStatus -eq 0 -and (Test-Path -LiteralPath (Join-Path $SetupStage $SetupName))) { break }
        if ($Attempt -ge 3 -or -not (Test-InnoResourceLock -CompilerOutput (Get-Content -LiteralPath $CompileLog -Raw))) {
            throw "Inno Setup failed. See $CompileLog"
        }
        Write-Host "安装资源被暂时占用，正在更换独立编译目录重试。"
        Start-Sleep -Milliseconds (800 * $Attempt)
    }
    $ReleaseDir = Join-Path $Root "release"
    New-Item -ItemType Directory -Force -Path $ReleaseDir | Out-Null
    $PortableName = "FlClashMonitor-Portable-v$Version.exe"
    Copy-Item -LiteralPath (Join-Path $SetupStage $SetupName) -Destination (Join-Path $ReleaseDir $SetupName) -Force
    Copy-Item -LiteralPath $StagedExe -Destination (Join-Path $ReleaseDir $PortableName) -Force
    & $Py $Check $StagedExe --release-version $Version
    if ($LASTEXITCODE -ne 0) { throw "Release artifact verification failed." }
    Write-Host "打包完成，安装包、便携版和校验值位于 $ReleaseDir"
}
finally {
    Pop-Location
}
