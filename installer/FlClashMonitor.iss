; FlClash 节点监控 - 一键安装包脚本 (Inno Setup 6)
; 无管理员权限要求，默认安装到当前用户可写目录，避免 config.json 权限问题，且不包含任何个人配置。

#define MyAppName "FlClash 节点监控"
#define MyAppExeName "FlClashMonitor.exe"
#ifndef MyAppVersion
#define MyAppVersion "4.3.0"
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
CloseApplicationsFilter={#MyAppExeName}
RestartApplications=no

[Languages]
Name: "chinesesimp"; MessagesFile: "ChineseSimplified.isl,ChineseSupplement.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "autostart"; Description: "{cm:AutoStartTask}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
; 仅打包干净的程序本体、通用覆写脚本与使用说明，绝不包含本地 config.json
Source: "{#MyAppSourceDir}\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
Source: "FlClash双出站覆写脚本.js"; DestDir: "{app}"; Flags: ignoreversion
Source: "使用说明.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autoprograms}\{#MyAppName}\FlClash 六路分流覆写脚本"; Filename: "{app}\FlClash双出站覆写脚本.js"
Name: "{autoprograms}\{#MyAppName}\使用说明"; Filename: "{app}\使用说明.md"
Name: "{autoprograms}\{#MyAppName}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent runascurrentuser; Check: PrepareMonitorLaunch
Filename: "{app}\{#MyAppExeName}"; Flags: nowait skipifnotsilent runascurrentuser; Check: PrepareSilentMonitorLaunch
Filename: "{app}\使用说明.md"; Description: "{cm:ViewGuide}"; Flags: postinstall shellexec skipifsilent unchecked

[Code]
const
  RunKey = 'Software\Microsoft\Windows\CurrentVersion\Run';
  RunName = 'FlClashMonitor';

#include "UpgradeWait.iss"

function SetProcessEnvironmentVariable(Name, Value: string): Integer;
  external 'SetEnvironmentVariableW@kernel32.dll stdcall';

function PrepareMonitorLaunch(): Boolean;
begin
  { An upgrade from an older one-file executable can carry its unpack directory. }
  Result := SetProcessEnvironmentVariable('PYINSTALLER_RESET_ENVIRONMENT', '1') <> 0;
  if not Result then
    Log('Could not reset the PyInstaller environment before launching FlClashMonitor.');
end;

function PrepareSilentMonitorLaunch(): Boolean;
var
  Generation: String;
begin
  Result := False;
  if ExpandConstant('{param:AUTORUN|0}') <> '1' then Exit;
  Result := PrepareMonitorLaunch();
  Generation := ExpandConstant('{param:RWGEN|}');
  if Result and (Length(Generation) = 32) then
    if SetProcessEnvironmentVariable('FLCLASHMONITOR_UPGRADE', Generation) = 0 then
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
  if CurStep = ssPostInstall then
  begin
    { Silent upgrades keep the current startup preference. }
    if (not WizardSilent) and WizardIsTaskSelected('autostart') then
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

    ConfigPath := ExpandConstant('{app}\config.json');
    if FileExists(ConfigPath) then
    begin
      if (not UninstallSilent) and
         (MsgBox(ExpandConstant('{cm:DeleteConfigConfirm}'), mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES) then
        DeleteFile(ConfigPath);
    end;

    CentralDir := ExpandConstant('{userappdata}\FlClashMonitor');
    CentralConfig := CentralDir + '\config.json';
    if FileExists(CentralConfig) then
    begin
      if (not UninstallSilent) and
         (MsgBox('是否同时删除中央配置与质量历史？' + #13#10 +
                 CentralDir + #13#10 +
                 '默认保留；删除后不可恢复。', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES) then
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
