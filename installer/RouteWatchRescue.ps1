#Requires -Version 5.1
# Installed beside the monitor. No Python, application imports or controller calls.
$ErrorActionPreference = 'Stop'
$rescueSource = @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net.NetworkInformation;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;

namespace RouteWatchRescue {
    // Values mirror standalone.proxy.WinInet, including absent values.
    internal sealed class Proxy {
        public string Server, Bypass, Pac;
        public int? Enabled;

        public Proxy Copy() { return (Proxy)MemberwiseClone(); }

        public bool Same(Proxy other) {
            return other != null && Server == other.Server && Bypass == other.Bypass
                && Enabled == other.Enabled && Pac == other.Pac;
        }
    }

    internal sealed class Backup {
        public bool Classic;
        public byte[] Generation;
        public Proxy Original, Target;
        public int Port;

        static object Value(Dictionary<string,object> record, string key, bool number = false) {
            if (record[key] == null) return null;
            var pair = record[key] as object[];
            if (pair == null || pair.Length != 2 || !(pair[1] is int)
                || (int)pair[1] != (number ? 4 : 1)
                || (number ? !(pair[0] is int) : !(pair[0] is string))
                || (!number && ((string)pair[0]).Contains("\0"))) throw new InvalidDataException();
            return pair[0];
        }

        static Proxy Parse(object data, bool original) {
            var record = data as Dictionary<string,object>;
            if (record == null || record.Count != (original ? 4 : 3)) throw new InvalidDataException();
            return new Proxy {
                Server = (string)Value(record, "ProxyServer"),
                Bypass = (string)Value(record, "ProxyOverride"),
                Enabled = (int?)Value(record, "ProxyEnable", true),
                Pac = original ? (string)Value(record, "AutoConfigURL") : null
            };
        }

        public static Backup Read(ILocal local) {
            byte[] independent = local.Lease(false), classic = local.Lease(true);
            if (independent != null && classic != null) throw new InvalidDataException();
            byte[] bytes = independent ?? classic;
            if (bytes == null) return null;
            string json = new UTF8Encoding(false, true).GetString(local.Unseal(bytes));
            var raw = new JavaScriptSerializer { RecursionLimit = 8 }.DeserializeObject(json) as object[];
            if (raw == null || raw.Length != 2) throw new InvalidDataException();
            Proxy old = Parse(raw[0], true), target = Parse(raw[1], false);
            var match = Regex.Match(target.Server ?? "", @"\A127\.0\.0\.1:([1-9][0-9]{0,4})\z");
            if (!match.Success || target.Enabled != 1 || target.Bypass != "localhost;127.*;[::1];<local>"
                || old.Enabled.GetValueOrDefault() != 0 || !String.IsNullOrEmpty(old.Pac))
                throw new InvalidDataException();
            int port = Int32.Parse(match.Groups[1].Value, CultureInfo.InvariantCulture);
            if (port > 65535) throw new InvalidDataException();
            target.Pac = old.Pac; // The monitor never writes this value.
            return new Backup { Classic = classic != null, Generation = bytes, Original = old,
                                Target = target, Port = port };
        }
    }

    internal enum PortState { Free, Listening, Connected }
    internal interface ILocal {
        bool HandoffPending();
        byte[] Lease(bool classic);
        byte[] Unseal(byte[] bytes);
        bool Active();
        Dictionary<int,PortState> Ports();
        Proxy Read();
        IDisposable Lock(bool classic);
        void Write(string key, object value);
        void Notify();
        void Retire(bool classic);
    }

    internal sealed class WindowsLocal : ILocal {
        const string Key = @"Software\Microsoft\Windows\CurrentVersion\Internet Settings";
        static string PathFor(bool classic, string file) {
            // Match standalone.mode.data_dir(), including isolated local profiles.
            string root = Environment.GetEnvironmentVariable("LOCALAPPDATA");
            if (String.IsNullOrEmpty(root) || !Regex.IsMatch(root, @"\A[A-Za-z]:\\")) throw new IOException();
            string dir = Path.Combine(root, "RouteWatch");
            CheckPath(dir);
            if (classic) {
                dir = Path.Combine(dir, "classic");
                CheckPath(dir);
            }
            string path = Path.Combine(dir, file);
            CheckPath(path);
            return path;
        }

        static void CheckPath(string path) {
            if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0) throw new IOException();
        }

        public bool HandoffPending() {
            // Match standalone.takeover.handoff_pending. Only the main program
            // may open the record and verify the original FlClash instance.
            try {
                PathFor(false, "capture-handoff.bin");
                return true;
            } catch (FileNotFoundException) { return false; }
              catch (DirectoryNotFoundException) { return false; }
        }

        public byte[] Lease(bool classic) {
            try {
                using (var file = File.Open(PathFor(classic, "proxy-lease.bin"), FileMode.Open,
                                             FileAccess.Read, FileShare.Read)) {
                    if (file.Length < 1 || file.Length > 512 * 1024) throw new InvalidDataException();
                    return new BinaryReader(file).ReadBytes((int)file.Length);
                }
            } catch (FileNotFoundException) { return null; }
              catch (DirectoryNotFoundException) { return null; }
        }

        public byte[] Unseal(byte[] bytes) {
            return ProtectedData.Unprotect(bytes, null, DataProtectionScope.CurrentUser);
        }

        public IDisposable Lock(bool classic) {
            // Same byte as Lease._exclusive / msvcrt.locking. Do not wait on a live guard.
            var file = File.Open(PathFor(classic, "proxy-lease.lock"), FileMode.Open,
                                 FileAccess.ReadWrite, FileShare.ReadWrite);
            try {
                file.Lock(0, 1);
                return file;
            } catch { file.Dispose(); throw; }
        }

        public void Retire(bool classic) {
            File.Delete(PathFor(classic, "proxy-lease.bin"));
        }

        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        static extern IntPtr OpenEvent(uint access, bool inherit, string name);
        [DllImport("kernel32.dll")]
        static extern bool CloseHandle(IntPtr handle);

        public bool Active() {
            foreach (string name in new[] { @"Local\FlClashMonitor.Show.3E438C16",
                                            @"Local\RouteWatchDesktop.4.5ED8409" }) {
                // Never wait on or signal the monitor's auto-reset event.
                IntPtr handle = OpenEvent(0x100000, false, name);
                if (handle != IntPtr.Zero) { CloseHandle(handle); return true; }
                if (Marshal.GetLastWin32Error() != 2) throw new IOException();
            }
            // Includes packaged guards and monitors in another login session.
            var processes = Process.GetProcessesByName("FlClashMonitor");
            foreach (var p in processes) p.Dispose();
            return processes.Length != 0;
        }

        public Dictionary<int,PortState> Ports() {
            // Read local TCP tables only. Any listener, including wildcard or IPv6,
            // blocks a restore on that port, regardless of the process name.
            var ip = IPGlobalProperties.GetIPGlobalProperties();
            var ports = new Dictionary<int,PortState>();
            foreach (var c in ip.GetActiveTcpConnections()) {
                if (c.State != TcpState.Closed && c.State != TcpState.TimeWait)
                    ports[c.LocalEndPoint.Port] = PortState.Connected;
            }
            foreach (var ep in ip.GetActiveTcpListeners()) ports[ep.Port] = PortState.Listening;
            return ports;
        }

        static object ReadValue(RegistryKey key, string name, RegistryValueKind type) {
            object value = key.GetValue(name, null, RegistryValueOptions.DoNotExpandEnvironmentNames);
            if (value == null || key.GetValueKind(name) != type) throw new InvalidDataException();
            return value;
        }

        public Proxy Read() {
            using (var key = Registry.CurrentUser.OpenSubKey(Key, false)) {
                var names = new HashSet<string>(key.GetValueNames(), StringComparer.OrdinalIgnoreCase);
                return new Proxy {
                    Server = names.Contains("ProxyServer") ? (string)ReadValue(key, "ProxyServer", RegistryValueKind.String) : null,
                    Bypass = names.Contains("ProxyOverride") ? (string)ReadValue(key, "ProxyOverride", RegistryValueKind.String) : null,
                    Pac = names.Contains("AutoConfigURL") ? (string)ReadValue(key, "AutoConfigURL", RegistryValueKind.String) : null,
                    Enabled = names.Contains("ProxyEnable") ? (int?)ReadValue(key, "ProxyEnable", RegistryValueKind.DWord) : null
                };
            }
        }

        public void Write(string name, object value) {
            using (var key = Registry.CurrentUser.OpenSubKey(Key, true)) {
                if (value == null) key.DeleteValue(name);
                else key.SetValue(name, value, name == "ProxyEnable" ? RegistryValueKind.DWord : RegistryValueKind.String);
            }
        }

        [DllImport("wininet.dll", EntryPoint="InternetSetOptionW", ExactSpelling=true)]
        static extern bool InternetSetOption(IntPtr handle, int option, IntPtr buffer, int length);
        public void Notify() {
            if (!(InternetSetOption(IntPtr.Zero, 39, IntPtr.Zero, 0)
                & InternetSetOption(IntPtr.Zero, 37, IntPtr.Zero, 0))) throw new IOException();
        }
    }

    internal sealed class Review {
        public string Message, Report;
        public Backup Permit;
    }

    internal static class Rescue {
        public static Review Inspect(ILocal local) {
            Backup backup = null;
            Proxy proxy = null;
            Dictionary<int,PortState> ports = null;
            bool? active = null;
            bool? handoff = null;
            bool invalid = false;
            try { handoff = local.HandoffPending(); } catch { }
            try { proxy = local.Read(); } catch { }
            try { backup = Backup.Read(local); } catch { invalid = true; }
            try { active = local.Active(); } catch { }
            try { ports = local.Ports(); } catch { }

            var result = new Review();
            if (handoff == true) result.Message = "发现 FlClash 交接待办，请到主程序「接管中心」核对。";
            else if (handoff == null) result.Message = "无法核对 FlClash 交接记录，已暂停代理恢复。";
            else if (proxy == null) result.Message = "无法完整读取当前用户的代理设置，已停止恢复。";
            else if (!String.IsNullOrEmpty(proxy.Pac)) result.Message = "检测到 PAC 自动配置，请在原应用中管理。";
            else if (invalid) result.Message = "备份冲突、损坏或无法验证，已保留现状。";
            else if (proxy.Enabled.GetValueOrDefault() == 0) result.Message = "手动代理已关闭，无需恢复。";
            else if (backup == null) result.Message = "没有本软件的代理备份，请在原应用中检查代理。";
            else if (!proxy.Same(backup.Target)) result.Message = "当前设置与备份不一致，已保留其他应用或用户的修改。";
            else if (active == true) result.Message = "监控器或保护进程仍在运行。请正常退出，稍后重新检查。";
            else if (active == null || ports == null) result.Message = "无法确认会话或端口状态，已停止恢复。";
            else if (ports.ContainsKey(backup.Port)) result.Message = "代理端口仍在使用，已保留当前会话。";
            else {
                result.Permit = backup;
                result.Message = "本软件接管的代理端口已无监听，可恢复接管前的设置。";
            }

            // Whitelist only. Never include a registry string, path, exception, PID or lease bytes.
            var text = new StringBuilder("节点监控 · 网络急救报告\r\n");
            text.AppendLine(DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture));
            text.AppendLine(result.Message).AppendLine();
            text.AppendLine("外部 TUN / 系统代理交接    " + (handoff == null ? "未知" : handoff.Value ? "待核对" : "未发现记录"));
            if (handoff != false) {
                text.AppendLine("急救工具仅检查交接记录是否存在，无法判断当前 TUN 状态。")
                    .AppendLine("请打开主程序独立模式，在「连接与订阅 → 接管中心」点「重新核对」。")
                    .AppendLine("如需还原，请在原 FlClash 内核仍运行时点「还给 FlClash」并确认。").AppendLine();
            }
            text.AppendLine("手动代理    " + (proxy == null ? "未知" : proxy.Enabled == 1 ? "开" :
                proxy.Enabled.GetValueOrDefault() == 0 ? "关" : "未知"));
            text.AppendLine("PAC         " + (proxy == null ? "未知" : String.IsNullOrEmpty(proxy.Pac) ? "未配置" : "已配置"));
            text.AppendLine("代理备份    " + (invalid ? "未通过核验" : backup == null ? "未找到" : backup.Classic ? "监控模式" : "独立模式"));
            text.AppendLine("监控会话    " + (active == null ? "未知" : active.Value ? "运行中" : "未发现"));
            text.AppendLine().AppendLine("本机 TCP 端口（仅检查占用，不测试外网）");
            var list = new SortedDictionary<int,string> {
                {7890, "常用代理端口"}, {9090, "默认控制器"}, {17890, "Google / Antigravity"},
                {17891, "Codex"}, {17892, "Claude"}, {17893, "Muse"}, {17899, "独立代理默认端口"}
            };
            // Display a custom loopback port as a number only. This never grants a permit.
            var localAddress = Regex.Match(proxy == null ? "" : proxy.Server ?? "",
                @"\A(?:127\.0\.0\.1|localhost|\[::1\]):([1-9][0-9]{0,4})\z", RegexOptions.IgnoreCase);
            int current = localAddress.Success ? Int32.Parse(localAddress.Groups[1].Value, CultureInfo.InvariantCulture) : 0;
            if (current > 0 && current <= 65535 && !list.ContainsKey(current)) list.Add(current, "本机端口");
            if (backup != null && !list.ContainsKey(backup.Port)) list.Add(backup.Port, "本机端口");
            foreach (int port in list.Keys) {
                string state = ports == null ? "未知" : !ports.ContainsKey(port) ? "未监听" :
                    ports[port] == PortState.Listening ? "有监听" : "有连接";
                string label = list[port];
                if (backup != null && port == backup.Port) label += " · 代理备份";
                if (port == current && proxy.Enabled == 1) label += " · 当前代理";
                text.AppendLine(String.Format("{0,5}    {1}    {2}", port, state, label));
            }
            result.Report = text.ToString();
            return result;
        }

        static void Verify(ILocal local, Backup permit, Proxy expected) {
            if (local.HandoffPending() || local.Active() || local.Ports().ContainsKey(permit.Port)
                || local.Lease(!permit.Classic) != null
                || !permit.Generation.SequenceEqual(local.Lease(permit.Classic))
                || !expected.Same(local.Read())) throw new InvalidOperationException();
        }

        public static string Restore(ILocal local, Review review, bool confirmed) {
            if (!confirmed || review == null || review.Permit == null) return "未执行恢复。";
            var permit = review.Permit;
            review.Permit = null;
            bool started = false;
            try {
                using (local.Lock(permit.Classic)) {
                    Proxy expected = permit.Target.Copy(), old = permit.Original;
                    Verify(local, permit, expected);
                    Thread.Sleep(650);
                    Verify(local, permit, expected);
                    // Disable the dead endpoint first. Each following write requires
                    // an exact match including PAC and all previously written fields.
                    try {
                        started = true;
                        local.Write("ProxyEnable", old.Enabled);
                        expected.Enabled = old.Enabled;
                        if (expected.Bypass != old.Bypass) {
                            Verify(local, permit, expected);
                            local.Write("ProxyOverride", old.Bypass);
                            expected.Bypass = old.Bypass;
                        }
                        if (expected.Server != old.Server) {
                            Verify(local, permit, expected);
                            local.Write("ProxyServer", old.Server);
                            expected.Server = old.Server;
                        }
                    } finally { local.Notify(); }
                    Verify(local, permit, old);
                    local.Retire(permit.Classic);
                    return "已恢复接管前的手动代理设置并核对结果。";
                }
            } catch {
                return started ? "恢复未能完整确认，已停止后续写入并保留备份。请重新检查。"
                               : "状态已变化、备份被占用或无法核实，未修改设置。请重新检查。";
            }
        }
    }

    public static class Tool {
        static Button ActionButton(string caption) {
            return new Button { Text = caption, AutoSize = true, Padding = new Padding(8,4,8,4),
                                Margin = new Padding(0,0,8,0), UseVisualStyleBackColor = true };
        }

        public static void Show() {
            Application.EnableVisualStyles();
            var local = new WindowsLocal();
            using (var form = new Form()) {
                form.Text = "网络急救工具 · 节点监控";
                form.Font = new Font("Microsoft YaHei UI", 10F);
                form.AutoScaleMode = AutoScaleMode.Dpi;
                form.AutoScaleDimensions = new SizeF(96F, 96F);
                form.StartPosition = FormStartPosition.CenterScreen;
                form.ClientSize = new Size(646, 624);
                form.MinimumSize = new Size(580, 500);
                form.Padding = new Padding(20);
                var layout = new TableLayoutPanel { Dock = DockStyle.Fill, RowCount = 4, ColumnCount = 1 };
                layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
                layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
                layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
                layout.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
                layout.RowStyles.Add(new RowStyle(SizeType.AutoSize));
                form.Controls.Add(layout);
                var heading = new Label { AutoSize = true, Dock = DockStyle.Fill, Padding = new Padding(0,0,0,6),
                                           Font = new Font(form.Font, FontStyle.Bold) };
                var help = new Label { AutoSize = true, Dock = DockStyle.Fill, Padding = new Padding(0,0,0,10),
                    Text = "只检查本机。恢复仅涉及当前账户的手动代理，保留 PAC、TUN、DNS 和订阅。" };
                var report = new TextBox { Multiline = true, ReadOnly = true, Dock = DockStyle.Fill,
                    BackColor = SystemColors.Window, ScrollBars = ScrollBars.Vertical, TabStop = true };
                var buttons = new FlowLayoutPanel { AutoSize = true, Dock = DockStyle.Fill, Padding = new Padding(0,12,0,0) };
                var scan = ActionButton("重新检查");
                var copy = ActionButton("复制脱敏报告");
                var save = ActionButton("另存报告");
                var restore = ActionButton("恢复代理设置…");
                buttons.Controls.AddRange(new Control[] { scan, copy, save, restore });
                layout.Controls.Add(heading, 0, 0);
                layout.Controls.Add(help, 0, 1);
                layout.Controls.Add(report, 0, 2);
                layout.Controls.Add(buttons, 0, 3);
                Review current = null;
                Action refresh = delegate {
                    current = Rescue.Inspect(local);
                    heading.Text = current.Message;
                    report.Text = current.Report;
                    restore.Enabled = current.Permit != null;
                    scan.Focus();
                };
                form.Shown += delegate { refresh(); };
                scan.Click += delegate { refresh(); };
                copy.Click += delegate {
                    try {
                        Clipboard.SetText(current.Report);
                        heading.Text = "已复制脱敏报告。分享前请核对内容。";
                    } catch { heading.Text = "剪贴板暂时不可用，请稍后重试。"; }
                };
                save.Click += delegate {
                    using (var dialog = new SaveFileDialog()) {
                        dialog.Filter = "文本报告 (*.txt)|*.txt";
                        dialog.FileName = "RouteWatch-Rescue-" + DateTime.Now.ToString("yyyyMMdd-HHmmss") + ".txt";
                        dialog.RestoreDirectory = true;
                        if (dialog.ShowDialog(form) != DialogResult.OK) return;
                        try {
                            using (var file = new FileStream(dialog.FileName, FileMode.CreateNew, FileAccess.Write))
                            using (var writer = new StreamWriter(file, new UTF8Encoding(true)))
                                writer.Write(current.Report);
                            heading.Text = "已保存脱敏报告。分享前请核对内容。";
                        } catch { heading.Text = "无法新建报告，请换一个未使用的文件名或目录。"; }
                    }
                };
                restore.Click += delegate {
                    if (current == null || current.Permit == null) return;
                    var prompt = String.Format("确认恢复{0}接管前的 Windows 手动代理设置？\n\n"
                        + "本机代理端口 {1} 已无监听。恢复会关闭该代理并还原原地址和绕过列表。"
                        + "部分应用可能改为直连。不会修改 PAC、TUN 或 DNS。\n\n确认后会再次核对备份和端口。",
                        current.Permit.Classic ? "监控模式" : "独立模式", current.Permit.Port);
                    bool yes = MessageBox.Show(form, prompt, "确认恢复代理设置", MessageBoxButtons.YesNo,
                        MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) == DialogResult.Yes;
                    if (!yes) return;
                    restore.Enabled = false;
                    form.UseWaitCursor = true;
                    string result = Rescue.Restore(local, current, yes);
                    form.UseWaitCursor = false;
                    refresh();
                    MessageBox.Show(form, result, "网络急救工具", MessageBoxButtons.OK, MessageBoxIcon.Information);
                };
                form.ShowDialog();
            }
        }
    }
}
'@

if ($MyInvocation.InvocationName -ne '.') {
    try {
        Add-Type -TypeDefinition $rescueSource -Language CSharp -ReferencedAssemblies @(
            'System.dll', 'System.Core.dll', 'System.Security.dll', 'System.Web.Extensions.dll',
            'System.Drawing.dll', 'System.Windows.Forms.dll'
        )
        [RouteWatchRescue.Tool]::Show()
    } catch {
        Add-Type -AssemblyName System.Windows.Forms
        [void][System.Windows.Forms.MessageBox]::Show(
            '工具未能正常运行，请使用 Windows PowerShell 5.1 检查组件和执行策略。请重新核对代理状态。',
            '网络急救工具')
    }
}
