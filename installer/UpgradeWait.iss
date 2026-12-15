{ This runs before Inno's files-in-use check, including on a 3.x /AUTORUN=1 upgrade.
  Never terminate a process by name. Probe only the EXE being replaced, without writing. }
function OpenMonitorEvent(Access: Cardinal; Inherit: Boolean; Name: String): Integer;
  external 'OpenEventW@kernel32.dll stdcall';
function SignalMonitorEvent(Event: Integer): Boolean;
  external 'SetEvent@kernel32.dll stdcall';
function MonitorOpenFile(Name: String; Access, Share: Cardinal; Security: Integer;
  Disposition, Flags: Cardinal; Template: Integer): Integer;
  external 'CreateFileW@kernel32.dll stdcall';
function MonitorCloseHandle(Handle: Integer): Boolean;
  external 'CloseHandle@kernel32.dll stdcall';

function MonitorFileReady(Exe: String): Boolean;
var
  H: Integer;
begin
  Result := True;
  if not FileExists(Exe) then Exit;
  { GENERIC_WRITE, exclusive, OPEN_EXISTING. A mapped image denies this open. }
  H := MonitorOpenFile(Exe, $40000000, 0, 0, 3, $80, 0);
  Result := H <> -1;
  if Result then MonitorCloseHandle(H);
end;

function RequestMonitorExit(Exe: String): Boolean;
var
  H: Integer;
  EventName: String;
begin
  Result := False;
  EventName := 'Local\FlClashMonitor.Upgrade.' +
    Lowercase(GetSHA256OfUnicodeString(Lowercase(Exe)));
  H := OpenMonitorEvent(2, False, EventName);
  if H = 0 then Exit;
  try
    Result := SignalMonitorEvent(H);
  finally
    MonitorCloseHandle(H);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Exe, Detail: String;
  Progress: TOutputProgressWizardPage;
  Attempt, MaxAttempts: Integer;
begin
  Result := '';
  Exe := ExpandConstant('{app}\{#MyAppExeName}');
  if MonitorFileReady(Exe) then Exit;
  MaxAttempts := 40;
  Detail := '请从右下角托盘右键节点监控，选择「退出」。关闭窗口只会收起程序。';
  if ExpandConstant('{param:AUTORUN|0}') = '1' then
  begin
    { In-app upgrades have already requested a clean shutdown. }
    MaxAttempts := 240;
    Detail := '正在等待监控器保存设置并退出，无需关闭 FlClash。';
  end
  else if RequestMonitorExit(Exe) then
  begin
    MaxAttempts := 240;
    Detail := '请在节点监控中确认退出。如已连接独立代理，请先断开。';
  end;
  Log('Waiting for the monitor executable to be released.');
  Progress := CreateOutputProgressPage('正在准备升级', '仅等待当前安装目录下的节点监控');
  Progress.SetText(Detail, '');
  Progress.Show;
  try
    for Attempt := 1 to MaxAttempts do
    begin
      Progress.SetProgress(Attempt, MaxAttempts);
      Sleep(250);
      if MonitorFileReady(Exe) then
      begin
        Log('Monitor executable released.');
        Exit;
      end;
    end;
    Result := '节点监控程序文件仍被占用，或安装目录没有写入权限。' + #13#10 +
      '请在托盘右键节点监控并选择「退出」，等待片刻后重试。无需退出 FlClash。' + #13#10 + Exe;
    Log('Monitor upgrade paused before file replacement.');
  finally
    Progress.Hide;
  end;
end;
