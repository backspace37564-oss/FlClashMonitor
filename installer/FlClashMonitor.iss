; FlClash 节点监控 - 一键安装包脚本 (Inno Setup 6)
; 无管理员权限要求，默认安装到当前用户可写目录，避免 config.json 权限问题，且不包含任何个人配置。

#define MyAppName "FlClash 节点监控"
#define MyAppExeName "FlClashMonitor.exe"
#ifndef MyAppVersion
#define MyAppVersion "4.4.1"
#endif
#define MyAppPublisher "FlClashMonitor"
#ifndef MyAppSourceDir
#define MyAppSourceDir "..\build\stage"
#endif

[Setup]
AppId={{8D6B2A1E-9C4F-4E7A-B5D3-2F1E8A9C6B04}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
VersionInfoVersion={#MyAppVersion}.0
VersionInfoProductVersion={#MyAppVersion}.0
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\FlClashMonitor
UsePreviousAppDir=yes
DefaultGroupName={#MyAppName}
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DisableWelcomePage=yes
DisableProgramGroupPage=yes
DisableReadyPage=yes
DisableDirPage=no
OutputDir=..\release
OutputBaseFilename=FlClashMonitor-Setup-v{#MyAppVersion}
SetupIconFile=app.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=no
; Legacy updaters pass /CLOSEAPPLICATIONS /FORCECLOSEAPPLICATIONS.
; Do not register any payload with Restart Manager even under those switches.
CloseApplicationsFilter=*.rw-no-restart-manager
RestartApplications=no

[Languages]
Name: "chinesesimp"; MessagesFile: "ChineseSimplified.isl,ChineseSupplement.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "autostart"; Description: "{cm:AutoStartTask}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked; Check: OfferNewStartup

[Files]
; 仅打包干净的程序本体、通用覆写脚本与使用说明，绝不包含本地 config.json
Source: "{#MyAppSourceDir}\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
Source: "FlClash双出站覆写脚本.js"; DestDir: "{app}"; Flags: ignoreversion
Source: "使用说明.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "RouteWatchRescue.ps1"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autoprograms}\{#MyAppName}\网络急救工具"; Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoLogo -NoProfile -NonInteractive -STA -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File ""{app}\RouteWatchRescue.ps1"""; WorkingDir: "{app}"; Flags: runminimized
Name: "{autoprograms}\{#MyAppName}\FlClash 六路分流覆写脚本"; Filename: "{app}\FlClash双出站覆写脚本.js"
Name: "{autoprograms}\{#MyAppName}\使用说明"; Filename: "{app}\使用说明.md"
Name: "{autoprograms}\{#MyAppName}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent runascurrentuser; Check: PrepareMonitorLaunch
Filename: "{app}\{#MyAppExeName}"; Flags: nowait skipifnotsilent runascurrentuser; Check: PrepareSilentMonitorLaunch
Filename: "{app}\使用说明.md"; Description: "{cm:ViewGuide}"; Flags: postinstall shellexec skipifsilent unchecked

[Code]
#include "UpgradeWait.iss"

const
  RunKey = 'Software\Microsoft\Windows\CurrentVersion\Run';
  RunName = 'FlClashMonitor';

var
  EnableNewStartup: Boolean;

function OfferNewStartup(): Boolean;
begin
  { Inno remembers the previous task selection even after the user turns
    startup off in the monitor. Keep changes on upgrade in the app itself. }
  Result := not FileExists(ExpandConstant('{app}\{#MyAppExeName}')) and
    not RegValueExists(HKEY_CURRENT_USER, RunKey, RunName);
end;

function MonitorSessionActive(): Boolean;
var
  H: Integer;
begin
  { main.run_single shares this auto-reset event across all installation paths.
    Only test for existence. Never signal it or consume an activation. }
  H := OpenMonitorEvent($100000, False, 'Local\FlClashMonitor.Show.3E438C16');
  if (H = 0) and (DLLGetLastError = 2) then
    H := OpenMonitorEvent($100000, False, 'Local\RouteWatchDesktop.4.5ED8409');
  if H = 0 then
    Result := DLLGetLastError <> 2
  else
  begin
    MonitorCloseHandle(H);
    Result := True;
  end;
end;

function SetProcessEnvironmentVariable(Name, Value: string): Integer;
  external 'SetEnvironmentVariableW@kernel32.dll stdcall';

function PrepareMonitorLaunch(): Boolean;
begin
  Result := False;
  { A silent in-app update may coexist with the opposite mode in another
    directory. The launched monitor checks only its own mode's event. }
  if (not WizardSilent) and MonitorSessionActive() then
  begin
    Log('Skipped launch to avoid activating another monitor in this session.');
    Exit;
  end;
  { An upgrade from an older one-file executable can carry its unpack directory. }
  Result := SetProcessEnvironmentVariable('PYINSTALLER_RESET_ENVIRONMENT', '1') <> 0;
  if not Result then
    Log('Could not reset the PyInstaller environment before launching FlClashMonitor.');
end;

function PrepareSilentMonitorLaunch(): Boolean;
var
  Generation: String;
  I: Integer;
begin
  Result := False;
  if (not WizardSilent) or (ExpandConstant('{param:AUTORUN|0}') <> '1') then Exit;
  Generation := ExpandConstant('{param:RWGEN|}');
  if Generation <> '' then
  begin
    if Length(Generation) <> 32 then Exit;
    for I := 1 to Length(Generation) do
      if Pos(Copy(Generation, I, 1), '0123456789abcdef') = 0 then Exit;
  end;
  if not PrepareMonitorLaunch() then Exit;
  if SetProcessEnvironmentVariable('FLCLASHMONITOR_SILENT_RESTART', '1') = 0 then Exit;
  { Legacy /AUTORUN has no generation. Do not inherit a previous handoff. }
  Result := True;
  if (Generation <> '') or (GetEnv('FLCLASHMONITOR_UPGRADE') <> '') then
    Result := SetProcessEnvironmentVariable('FLCLASHMONITOR_UPGRADE', Generation) <> 0;
  if not Result then
    Log('Could not pass the upgrade generation to the monitor.');
end;

function BuildStartupCommand(ExePath: string): string;
begin
  if Pos(' ', ExePath) > 0 then
    Result := '"' + ExePath + '"'
  else
    Result := ExePath;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ExePath: string;
begin
  if CurStep = ssInstall then
    EnableNewStartup := (not WizardSilent) and OfferNewStartup() and
      WizardIsTaskSelected('autostart');
  if (CurStep = ssPostInstall) and EnableNewStartup then
  begin
    { Recheck ownership in case another install claimed the shared Run value. }
    if not RegValueExists(HKEY_CURRENT_USER, RunKey, RunName) then
    begin
      ExePath := ExpandConstant('{app}\{#MyAppExeName}');
      RegWriteStringValue(HKEY_CURRENT_USER, RunKey, RunName, BuildStartupCommand(ExePath));
    end;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  ConfigPath, CentralDir, CentralConfig, ExePath, ExistingCmd: string;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    ExePath := ExpandConstant('{app}\{#MyAppExeName}');
    if RegQueryStringValue(HKEY_CURRENT_USER, RunKey, RunName, ExistingCmd) then
    begin
      if (CompareText(ExistingCmd, BuildStartupCommand(ExePath)) = 0) or
         (CompareText(ExistingCmd, ExePath) = 0) or
         (CompareText(ExistingCmd, '"' + ExePath + '"') = 0) then
        RegDeleteValue(HKEY_CURRENT_USER, RunKey, RunName);
    end;

    { The central profile is shared with portable and parallel installations. }
    if UninstallSilent or MonitorSessionActive() then Exit;
    ConfigPath := ExpandConstant('{app}\config.json');
    if FileExists(ConfigPath) then
    begin
      if MsgBox(ExpandConstant('{cm:DeleteConfigConfirm}'), mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DeleteFile(ConfigPath);
    end;

    CentralDir := ExpandConstant('{userappdata}\FlClashMonitor');
    CentralConfig := CentralDir + '\config.json';
    if FileExists(CentralConfig) then
    begin
      if MsgBox('是否同时删除中央配置与质量历史？' + #13#10 +
                 CentralDir + #13#10 +
                 '其他安装目录和便携版也可能使用这些数据。默认保留，删除后不可恢复。',
                 mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
      begin
        DeleteFile(CentralConfig);
        DeleteFile(CentralDir + '\config.backup.json');
        DeleteFile(CentralDir + '\quality_history.json');
        RemoveDir(CentralDir);
      end;
    end;

    RemoveDir(ExpandConstant('{app}'));
  end;
end;
