{ This runs before Inno's files-in-use check, including on a 3.x /AUTORUN=1 upgrade.
  Never terminate a process by name. Check the whole payload before asking for exit. }
const
  MonitorReady = 0;
  MonitorBusy = 1;
  MonitorBlocked = 2;
  MonitorWaitTicks = 240;

function OpenMonitorEvent(Access: Cardinal; Inherit: Boolean; Name: String): Integer;
  external 'OpenEventW@kernel32.dll stdcall';
function SignalMonitorEvent(Event: Integer): Boolean;
  external 'SetEvent@kernel32.dll stdcall';
function MonitorOpenFile(Name: String; Access, Share: Cardinal; Security: Integer;
  Disposition, Flags: Cardinal; Template: Integer): Integer;
  external 'CreateFileW@kernel32.dll stdcall';
function MonitorCloseHandle(Handle: Integer): Boolean;
  external 'CloseHandle@kernel32.dll stdcall';
function MonitorAttributes(Name: String): Integer;
  external 'GetFileAttributesW@kernel32.dll stdcall';

function ProbeMonitorFile(Path: String; var Reason: String): Integer;
var
  Attr, H, Code: Integer;
begin
  Result := MonitorBlocked;
  Attr := MonitorAttributes(Path);
  if Attr = -1 then
  begin
    Code := DLLGetLastError;
    { FileExists also returns False for directories and inaccessible files. }
    if (Code = 2) or (Code = 3) then
      Result := MonitorReady
    else
      Reason := '无法检查目标文件，Windows 错误 ' + IntToStr(Code) + '。';
    Exit;
  end;
  if (Attr and $10) <> 0 then
    Reason := '目标文件名已被目录使用，请检查安装路径。'
  else if (Attr and $400) <> 0 then
    Reason := '目标是链接或重解析点，请检查安装路径。'
  else if (Attr and 1) <> 0 then
    Reason := '目标文件为只读，请检查文件属性。'
  else
  begin
    { GENERIC_WRITE + DELETE, share read/write/delete, OPEN_EXISTING.
      A reader which permits replacement need not close. Never write or truncate. }
    H := MonitorOpenFile(Path, $40010000, 7, 0, 3, $80, 0);
    if H <> -1 then
    begin
      MonitorCloseHandle(H);
      Result := MonitorReady;
      Exit;
    end;
    Code := DLLGetLastError;
    if (Code = 2) or (Code = 3) then
      Result := MonitorReady
    else if (Code = 32) or (Code = 33) or (Code = 1224) then
    begin
      Result := MonitorBusy;
      Reason := '文件被占用，Windows 错误 ' + IntToStr(Code) + '。';
    end
    else if Code = 5 then
    begin
      { A mapped image can also return ACCESS_DENIED. }
      Result := MonitorBusy;
      Reason := 'Windows 拒绝访问，请检查文件占用和修改权限（错误 5）。';
    end
    else
      Reason := '无法替换目标文件，Windows 错误 ' + IntToStr(Code) + '。';
  end;
end;

function ProbeMonitorPayload(const Files: TArrayOfString;
  var Pending: Integer; var Detail: String): Integer;
var
  I, State: Integer;
  Reason: String;
begin
  Result := MonitorReady;
  for I := 0 to GetArrayLength(Files) - 1 do
  begin
    State := ProbeMonitorFile(Files[I], Reason);
    if State <> MonitorReady then
    begin
      { Prefer a blocked companion file over requesting an unnecessary exit. }
      Pending := I;
      Detail := Reason + #13#10 + Files[I];
      Result := State;
      if State = MonitorBlocked then Exit;
    end;
  end;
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
  Files: TArrayOfString;
  Detail, Hint, Previous: String;
  Progress: TOutputProgressWizardPage;
  Attempt, MaxAttempts, Pending, State: Integer;
  AutoRun, Requested: Boolean;
begin
  Result := '';
  SetArrayLength(Files, 4);
  Files[0] := ExpandConstant('{app}\{#MyAppExeName}');
  Files[1] := ExpandConstant('{app}\FlClash双出站覆写脚本.js');
  Files[2] := ExpandConstant('{app}\使用说明.md');
  Files[3] := ExpandConstant('{app}\RouteWatchRescue.ps1');
  State := ProbeMonitorPayload(Files, Pending, Detail);
  if State = MonitorReady then Exit;
  if State = MonitorBlocked then
  begin
    Log(Detail);
    Result := Detail;
    Exit;
  end;

  AutoRun := ExpandConstant('{param:AUTORUN|0}') = '1';
  Requested := False;
  Attempt := 0;
  MaxAttempts := MonitorWaitTicks;
  Previous := '';
  Log('Waiting for monitor installation files.');
  Progress := CreateOutputProgressPage('正在准备升级', '仅等待所选目录中的安装文件，无需退出 FlClash。');
  Progress.Show;
  try
    while (State = MonitorBusy) and (Attempt < MaxAttempts) do
    begin
      if Pending <> 0 then
        Hint := '请关闭占用此文件的应用，或检查文件权限。'
      else if AutoRun then
        Hint := '正在等待节点监控保存设置并退出。'
      else
      begin
        { The one-file bootloader locks the EXE before Python creates the event.
          Retry discovery, never resend after a refusal or during in-app shutdown. }
        if not Requested then
          if RequestMonitorExit(Files[0]) then
          begin
            Requested := True;
            MaxAttempts := Attempt + MonitorWaitTicks;
            Log('Requested monitor exit for the selected executable.');
          end;
        if Requested then
          Hint := '请切换到节点监控确认退出。如有独立代理连接，请先断开。'
        else
          Hint := '如旧版仍在运行，请右键托盘中的节点监控，选择「退出」。关闭窗口只会收起程序。';
      end;
      if Previous <> Hint + Detail then
      begin
        Log(Hint + ' ' + Detail);
        Progress.SetText(Hint, Detail);
        Previous := Hint + Detail;
      end;
      Attempt := Attempt + 1;
      Progress.SetProgress(Attempt, MaxAttempts);
      Sleep(250);
      State := ProbeMonitorPayload(Files, Pending, Detail);
    end;
  finally
    Progress.Hide;
  end;
  if State = MonitorReady then
    Log('Monitor installation files released.')
  else
  begin
    Result := Detail;
    if (State = MonitorBusy) and (Pending = 0) then
      Result := Result + #13#10 + '如该目录的节点监控仍在运行，请从托盘选择「退出」后重试。无需退出 FlClash。';
    Log('Monitor upgrade paused before file replacement. ' + Result);
  end;
end;
