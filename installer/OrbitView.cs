// WebView2 stays in its own STA. Only the parent process can change a route.
// stdio carries local JSON, never code, a controller address or a server port.
using System;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;

sealed class OrbitView : NativeWindow, IDisposable
{
    const string Site = "orbit.example";
    const string Document = "https://orbit.example/dashboard/index.html";

    [DllImport("user32")] static extern uint GetWindowThreadProcessId(IntPtr window, out uint pid);
    [DllImport("user32")] static extern bool GetClientRect(IntPtr window, out Rectangle rect);
    [DllImport("user32")] static extern bool SetWindowPos(IntPtr hwnd, IntPtr after, int x, int y,
        int w, int h, uint flags);
    [DllImport("user32")] static extern bool SetProcessDPIAware();

    readonly IntPtr parent;
    readonly uint owner;
    readonly Control dispatcher = new Control();
    readonly Timer watch = new Timer();
    readonly StreamWriter output = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false));
    CoreWebView2Controller controller;
    CoreWebView2 browser;
    Size size;
    bool finished;
    bool dark;
    bool visible = true;
    bool navigated;

    bool Alive()
    {
        uint pid;
        return !finished && parent != IntPtr.Zero && GetWindowThreadProcessId(parent, out pid) != 0 &&
            pid == owner;
    }

    OrbitView(IntPtr parentWindow, uint pid, bool darkMode)
    {
        parent = parentWindow;
        owner = pid;
        dark = darkMode;
        output.AutoFlush = true;
        if (!Alive() || owner == 0) throw new InvalidOperationException();
        // All calls into the view, including close, are queued on this UI thread.
        dispatcher.CreateControl();
        CreateHandle(new CreateParams {
            Parent = parent,
            Style = 0x40000000 | 0x10000000 | 0x04000000 | 0x02000000, // child, visible, clip siblings and children
            Width = 1, Height = 1, X = 0, Y = 0
        });
        watch.Interval = 500;
        watch.Tick += delegate { if (!Alive()) Stop(); else Fit(); };
        watch.Start();
        dispatcher.BeginInvoke(new Action(Initialize));
    }

    void Emit(string line)
    {
        if (finished) return;
        try { output.WriteLine(line); }
        catch (IOException) { ScheduleStop(); }
    }

    void Fit()
    {
        Rectangle box;
        if (!Alive() || !GetClientRect(parent, out box) || box.Width < 1 || box.Height < 1) return;
        if (size != box.Size)
        {
            if (!SetWindowPos(Handle, IntPtr.Zero, 0, 0, box.Width, box.Height, 0x0014)) return;
            size = box.Size;
        }
        if (controller != null && controller.Bounds.Size != size)
            controller.Bounds = new Rectangle(Point.Empty, size);
    }

    void Background()
    {
        controller.DefaultBackgroundColor = dark ? Color.FromArgb(13, 14, 19) : Color.FromArgb(243, 244, 249);
    }

    async void Initialize()
    {
        var stage = "runtime";
        try
        {
            string here = AppDomain.CurrentDomain.BaseDirectory;
            string assets = Path.GetFullPath(Path.Combine(here, "..", "assets"));
            if (!File.Exists(Path.Combine(assets, "dashboard", "index.html"))) throw new FileNotFoundException();
            string local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
            if (String.IsNullOrEmpty(local) || !Path.IsPathRooted(local)) throw new InvalidOperationException();
            string folder = Path.Combine(local, "RouteWatch", "OrbitView");
            CoreWebView2Environment.SetLoaderDllFolderPath(here);
            var options = new CoreWebView2EnvironmentOptions();
            options.AreBrowserExtensionsEnabled = false;
            options.AllowSingleSignOnUsingOSPrimaryAccount = false;
            var env = await CoreWebView2Environment.CreateAsync(null, folder, options);
            if (!Alive()) { Stop(); return; }
            stage = "view";
            var opts = env.CreateCoreWebView2ControllerOptions();
            opts.IsInPrivateModeEnabled = true;
            controller = await env.CreateCoreWebView2ControllerAsync(Handle, opts);
            if (!Alive()) { Stop(); return; }
            controller.AllowExternalDrop = false;
            Background();
            Fit();
            browser = controller.CoreWebView2;
            stage = "settings";
            var settings = browser.Settings;
            settings.AreHostObjectsAllowed = false;
            settings.IsWebMessageEnabled = true;
            settings.AreDefaultContextMenusEnabled = false;
            settings.AreDefaultScriptDialogsEnabled = false;
            settings.AreDevToolsEnabled = false;
            settings.IsZoomControlEnabled = false;
            settings.IsPinchZoomEnabled = false;
            settings.IsStatusBarEnabled = false;
            settings.AreBrowserAcceleratorKeysEnabled = false;
            settings.IsPasswordAutosaveEnabled = false;
            settings.IsGeneralAutofillEnabled = false;
            browser.NewWindowRequested += (s, e) => { e.Handled = true; };
            browser.PermissionRequested += (s, e) => { e.State = CoreWebView2PermissionState.Deny; };
            browser.DownloadStarting += (s, e) => { e.Cancel = true; };
            browser.NavigationStarting += (s, e) => {
                if (navigated || e.Uri != Document || e.IsRedirected) e.Cancel = true;
                else navigated = true;
            };
            browser.FrameNavigationStarting += (s, e) => { e.Cancel = true; };
            browser.NavigationCompleted += (s, e) => {
                if (!e.IsSuccess || browser.Source != Document) ScheduleStop();
            };
            browser.ProcessFailed += (s, e) => { ScheduleStop(); };
            browser.WebMessageReceived += (s, e) => {
                if (!Alive() || e.Source != Document || browser.Source != Document) return;
                string json = e.WebMessageAsJson;
                if (json.Length > 0 && json.Length < 2048 && json[0] == '{' &&
                    json.IndexOf('\n') < 0 && json.IndexOf('\r') < 0) Emit(json);
            };
            controller.MoveFocusRequested += (s, e) => {
                e.Handled = true;
                Emit(e.Reason == CoreWebView2MoveFocusReason.Previous ? "@previous" : "@next");
            };
            stage = "page";
            browser.SetVirtualHostNameToFolderMapping(Site, assets, CoreWebView2HostResourceAccessKind.Deny);
            browser.Navigate(Document);
            ReadLoop();
        }
        catch (Exception) { Emit("@error " + stage); Stop(); }
    }

    async void ReadLoop()
    {
        try
        {
            using (var reader = new StreamReader(Console.OpenStandardInput(), Encoding.UTF8))
            {
                while (Alive())
                {
                    string line = await reader.ReadLineAsync();
                    if (line == null || line == "@close" || !Alive()) break;
                    if (line == "@size") { Fit(); controller.NotifyParentWindowPositionChanged(); }
                    else if (line == "@hide") { visible = false; controller.IsVisible = false; }
                    else if (line == "@show") { Fit(); visible = true; controller.IsVisible = true; }
                    else if (line == "@dark" || line == "@light") { dark = line == "@dark"; Background(); }
                    else if (line == "@focus" && visible) controller.MoveFocus(CoreWebView2MoveFocusReason.Programmatic);
                    else if (line.Length > 1 && line[0] == '{' && browser.Source == Document)
                        browser.PostWebMessageAsJson(line);
                }
            }
        }
        catch (Exception) { Emit("@error channel"); }
        Stop();
    }

    void ScheduleStop()
    {
        if (!finished) dispatcher.BeginInvoke(new Action(Stop));
    }

    void Stop()
    {
        if (finished) return;
        finished = true;
        watch.Stop();
        try { if (controller != null) controller.Close(); }
        catch (Exception) { }
        Application.ExitThread();
    }

    public void Dispose()
    {
        Stop();
        watch.Dispose();
        dispatcher.Dispose();
        if (Handle != IntPtr.Zero) DestroyHandle();
        output.Dispose();
    }

    [STAThread]
    static int Main(string[] args)
    {
        long hwnd;
        uint owner;
        if (args.Length != 3 || !Int64.TryParse(args[0], NumberStyles.None, CultureInfo.InvariantCulture, out hwnd) ||
            !UInt32.TryParse(args[1], out owner) || hwnd == 0 || owner == 0 ||
            !(args[2] == "dark" || args[2] == "light")) return 1;
        SetProcessDPIAware();
        Application.SetUnhandledExceptionMode(UnhandledExceptionMode.ThrowException);
        try
        {
            using (var view = new OrbitView(new IntPtr(hwnd), owner, args[2] == "dark"))
            {
                Application.Run();
            }
            return 0;
        }
        catch (Exception) { return 2; }
    }
}
