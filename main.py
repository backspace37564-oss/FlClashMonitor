import ctypes
from ctypes import wintypes
import json
import os
import math
import queue
import subprocess
import tempfile
import webbrowser
import winreg
from collections import deque
from datetime import datetime
from functools import lru_cache
import sys
import time
import threading
from dataclasses import asdict, replace
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from tkinter import font as tkfont

import pystray
import requests
from PIL import Image, ImageDraw, ImageTk
from flclash_setup import (
    ROUTES, SCRIPT_NAME, SetupError, change_override, check_current_profile, find_executable, find_root,
    offline_lock, verify_live, wait_verify,
)
from monitor import (APP_VERSION, MODES, active_mode, candidate_regions, Controller, Settings,
                     SwitchInfo, validated, load_settings, discover_controller,
                     check_github_update, download_update, check, members, region)


ROOT = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
CONFIG = ROOT / "config.json"
def override_script_text():
    return (Path(__file__).resolve().parent / "installer" / SCRIPT_NAME).read_text(encoding="utf-8-sig")


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "FlClashMonitor"


def startup_command():
    exe = Path(sys.executable).resolve(strict=True)
    if getattr(sys, "frozen", False):
        return subprocess.list2cmdline([str(exe)])
    script = Path(__file__).resolve(strict=True)
    pythonw = exe.with_name("pythonw.exe")
    return subprocess.list2cmdline([str(pythonw if pythonw.is_file() else exe), str(script)])


def startup_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return winreg.QueryValueEx(key, RUN_NAME)[0] == startup_command()
    except FileNotFoundError:
        return False


def enable_dpi():
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(1) == 0:
            return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


@lru_cache(maxsize=12)
def icon_image(color):
    image = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(image)
    draw.ellipse((4, 4, 60, 60), fill=color, outline="white", width=3)
    draw.line([(14, 34), (24, 34), (30, 20), (37, 44), (42, 31), (51, 31)],
              fill="white", width=4)
    return image


BG, CARD, ACCENT, TEXT, MUTED = "#f3f5f9", "#ffffff", "#3b6fe0", "#1f2937", "#6b7280"
INKS = {"gray": MUTED, "#219b67": "#166534", "#deab22": "#92400e", "#db4444": "#b91c1c"}
FONT = ("Microsoft YaHei UI", 10)


def _make_dot_check(size, *, checked=False, hover=False, disabled=False):
    scale = 4
    px = max(14, size) * scale
    img = Image.new("RGBA", (px, px), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = scale
    border = "#d1d5db" if disabled else (ACCENT if hover else "#6b7280")
    fill = "#f3f4f6" if disabled else CARD
    draw.ellipse((pad, pad, px - pad - 1, px - pad - 1), fill=fill, outline=border, width=max(3, scale + 1))
    if checked:
        inset = int(px * 0.28)
        dot = "#9ca3af" if disabled else TEXT
        draw.ellipse((inset, inset, px - inset - 1, px - inset - 1), fill=dot)
    return img.resize((max(14, size), max(14, size)), Image.Resampling.LANCZOS)


def apply_style(root):
    root.configure(bg=BG)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", background=BG, foreground=TEXT, font=FONT)
    style.configure("TFrame", background=BG)
    style.configure("TLabel", background=BG, foreground=TEXT)
    style.configure("Title.TLabel", font=("Microsoft YaHei UI", 16, "bold"), foreground=ACCENT)
    style.configure("Sub.TLabel", foreground=MUTED)
    style.configure("Section.TLabel", font=("Microsoft YaHei UI", 10, "bold"))
    style.configure("Status.TLabel", background=CARD, foreground=TEXT, padding=(10, 8))
    style.configure("TEntry", fieldbackground=CARD, bordercolor="#d1d5db", padding=4)
    style.configure("TCombobox", fieldbackground=CARD, bordercolor="#d1d5db", padding=4)
    dpi_scale = root.winfo_fpixels("1i") / 96
    ind_size = max(14, round(15 * dpi_scale))
    imgs = {
        "off": ImageTk.PhotoImage(_make_dot_check(ind_size, checked=False), master=root),
        "on": ImageTk.PhotoImage(_make_dot_check(ind_size, checked=True), master=root),
        "off_hover": ImageTk.PhotoImage(_make_dot_check(ind_size, checked=False, hover=True), master=root),
        "on_hover": ImageTk.PhotoImage(_make_dot_check(ind_size, checked=True, hover=True), master=root),
        "off_dis": ImageTk.PhotoImage(_make_dot_check(ind_size, checked=False, disabled=True), master=root),
        "on_dis": ImageTk.PhotoImage(_make_dot_check(ind_size, checked=True, disabled=True), master=root),
    }
    root._check_images = imgs
    if "DotCheck.indicator" not in style.element_names():
        style.element_create(
            "DotCheck.indicator", "image", imgs["off"],
            ("disabled", "selected", imgs["on_dis"]),
            ("disabled", imgs["off_dis"]),
            ("active", "selected", imgs["on_hover"]),
            ("active", imgs["off_hover"]),
            ("selected", imgs["on"]),
            sticky="w", width=ind_size + 5,
        )
    style.layout("TCheckbutton", [
        ("Checkbutton.padding", {"sticky": "nswe", "children": [
            ("DotCheck.indicator", {"side": "left", "sticky": ""}),
            ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
                ("Checkbutton.label", {"sticky": "nswe"}),
            ]}),
        ]}),
    ])
    style.layout("TRadiobutton", [
        ("Radiobutton.padding", {"sticky": "nswe", "children": [
            ("DotCheck.indicator", {"side": "left", "sticky": ""}),
            ("Radiobutton.focus", {"side": "left", "sticky": "w", "children": [
                ("Radiobutton.label", {"sticky": "nswe"}),
            ]}),
        ]}),
    ])
    style.configure("TCheckbutton", background=BG)
    style.configure("TRadiobutton", background=BG)
    style.map("TCheckbutton", background=[("active", BG)])
    style.map("TRadiobutton", background=[("active", BG)])
    style.configure("TButton", padding=(12, 5), background="#e5e9f2", bordercolor="#d1d5db", focuscolor=BG)
    style.map("TButton", background=[("active", "#d6dcea"), ("disabled", "#eceff4")])
    style.configure("Accent.TButton", background=ACCENT, foreground="white", bordercolor=ACCENT)
    style.map("Accent.TButton", background=[("active", "#2f5ac0"), ("disabled", "#a9bdf0")],
              foreground=[("disabled", "white")])
    style.configure("Treeview", background=CARD, fieldbackground=CARD, rowheight=tkfont.Font(root=root, font=FONT).metrics("linespace") + 9,
                    bordercolor="#e5e7eb", borderwidth=1)
    style.map("Treeview", background=[("selected", "#dbe6fd")], foreground=[("selected", TEXT)])
    style.configure("Treeview.Heading", background="#e5e9f2", foreground=TEXT, padding=6,
                    font=("Microsoft YaHei UI", 10, "bold"), relief="flat")
    style.map("Treeview.Heading", background=[("active", "#d6dcea")])
    style.configure("Vertical.TScrollbar", background="#d1d5db", troughcolor=BG, bordercolor=BG, arrowcolor=MUTED)


def metric(value):
    return f"{value} ms" if value is not None else "—"


def latency_color(values, name, threshold):
    if name not in values:
        return "gray"
    delay = values[name]
    if delay is None or delay > threshold:
        return "#db4444"
    return "#deab22" if delay > threshold * 0.7 else "#219b67"


class App:
    def __init__(self, root):
        self.root = root
        self.s = Settings()
        warning = ""
        if CONFIG.exists():
            try:
                cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
                self.s = load_settings(cfg)
            except (ValueError, TypeError, OSError) as exc:
                warning = f"配置读取失败：{exc}"
        self.data = {}
        self.values = {}
        self.current = ""
        self.generation = 0
        self.cancel = threading.Event()
        self.logs = deque(maxlen=200)
        self.sort_key = "name"
        self.descending = False
        self.dirty = False
        self.events = queue.Queue()
        self.busy = False
        self.pending = None
        self.next_run = 0
        self.fields = {}
        self.boxes = {}
        self.region_keys = []
        self.region_widget_mode = None
        self.single_region = tk.StringVar()
        self.form_timer = None
        self.bind_source = ""
        self.override_cancel = None
        self.updating = False
        apply_style(root)
        root.title(f"FlClash 节点监控 v{APP_VERSION}")
        scale = root.winfo_fpixels("1i") / 96
        root.geometry(f"{min(int(900*scale),root.winfo_screenwidth()-36)}x{min(int(710*scale),root.winfo_screenheight()-100)}")
        root.minsize(650, 480)
        root.protocol("WM_DELETE_WINDOW", self.hide)
        self.window_icon = ImageTk.PhotoImage(icon_image(ACCENT), master=root)
        root.iconphoto(True, self.window_icon)
        shell = ttk.Frame(root, padding=12)
        shell.pack(fill="both", expand=True)
        head = ttk.Frame(shell)
        head.pack(fill="x", pady=(0, 6))
        self.lamp = ttk.Label(head, text="●", foreground=MUTED)
        self.lamp.pack(side="left")
        self.summary = tk.StringVar(value="等待巡检")
        ttk.Label(head, textvariable=self.summary, wraplength=int(390*scale)).pack(side="left", fill="x", expand=True)
        self.countdown = tk.StringVar()
        ttk.Label(head, textvariable=self.countdown).pack(side="left", padx=5)
        ttk.Button(head, text="立即测速", command=lambda: self.launch("full")).pack(side="left")
        self.pause_button = ttk.Button(head, command=self.toggle_pause)
        self.pause_button.pack(side="left", padx=3)
        self.update_pause_label()
        self.tabs = ttk.Notebook(shell)
        self.tabs.pack(fill="both", expand=True)
        panel, journal, settings = [ttk.Frame(self.tabs, padding=12) for _ in range(3)]
        for tab, title in [(panel, "监控面板"), (journal, "切换日志"), (settings, "连接与设置")]:
            self.tabs.add(tab, text=title)
        self.build_settings(settings)
        self.build_log(journal)
        panel.columnconfigure(1, weight=1)
        ttk.Label(panel,text="监控策略组").grid(row=0,column=0,sticky="w",padx=(0,14))
        self.group = ttk.Combobox(panel, state="readonly")
        self.group.set(self.s.group)
        self.group.grid(row=0,column=1,sticky="ew",pady=5)
        self.group.bind("<<ComboboxSelected>>", self.select_group)
        agent_bar = ttk.Frame(panel)
        ttk.Label(panel, text="监控对象").grid(row=1, column=0, sticky="w")
        agent_bar.grid(row=1, column=1, sticky="w")
        self.agent = tk.StringVar(value=self.s.group)
        for name in ("Antigravity", "Codex"):
            target = name + " 出站"
            ttk.Radiobutton(agent_bar, text=name, value=target, variable=self.agent,
                            command=lambda g=target: self.activate_group(g)).pack(side="left", padx=4)
        self.mode = tk.StringVar(value=active_mode(self.s))
        ttk.Label(panel, text="切换模式").grid(row=2, column=0, sticky="w")
        modes = ttk.Frame(panel)
        modes.grid(row=2, column=1, sticky="w", pady=3)
        for name in MODES:
            ttk.Radiobutton(modes, text=name, value=name, variable=self.mode,
                            command=self.select_mode).pack(side="left", padx=4)
        bar = ttk.Frame(panel)
        bar.grid(row=3,columnspan=2,sticky="ew",pady=(10,2))
        ttk.Label(bar,text="候选国家 / 地区",style="Section.TLabel").pack(side="left",padx=(0,8))
        self.bulk_buttons = []
        for label, value in [("全选",True),("清空",False)]:
            button = ttk.Button(bar,text=label,command=lambda v=value:self.select_all(v))
            button.pack(side="left", padx=3)
            self.bulk_buttons.append(button)

        self.grid = ttk.Frame(panel)
        self.grid.grid(row=4,columnspan=2,sticky="ew",pady=5)
        self.grid.bind("<Configure>", self.wrap_regions)
        tools = ttk.Frame(panel)
        tools.grid(row=5,columnspan=2,sticky="ew",pady=3)
        ttk.Label(tools,text="搜索节点").pack(side="left")
        self.search = tk.StringVar()
        ttk.Entry(tools,textvariable=self.search).pack(side="left",padx=5)
        self.stats = tk.StringVar()
        ttk.Label(tools,textvariable=self.stats).pack(side="right")
        self.search.trace_add("write",lambda *_: self.render())
        frame = ttk.Frame(panel)
        frame.grid(row=6,columnspan=2,sticky="nsew",pady=(4,0))
        panel.rowconfigure(6,weight=1)
        self.table = ttk.Treeview(frame, columns=("name","region","delay","active"), show="headings")
        for col,title,width in zip(self.table["columns"],("节点（双击切换）","地区","延迟","当前"),(300,80,90,70)):
            self.table.heading(col,text=title)
            if col != "active":
                self.table.heading(col, command=lambda key=col: self.sort(key))
            self.table.column(col,width=width,minwidth=40,anchor="w" if col=="name" else "center")
        scroll = ttk.Scrollbar(frame,orient="vertical",command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right",fill="y")
        self.table.pack(fill="both",expand=True)
        for tag, color in INKS.items():
            self.table.tag_configure(tag, foreground=color)
        self.table.tag_configure("active", background="#e3f6ec")
        self.table.bind("<Double-1>",self.manual)
        self.status = tk.StringVar(value=warning or "等待连接")
        self.status_label = ttk.Label(shell,textvariable=self.status,wraplength=720,style="Status.TLabel")
        self.status_label.pack(fill="x",pady=(6,0))
        menu = pystray.Menu
        item = pystray.MenuItem
        def action(key):
            def callback(icon, menu_item):
                self.events.put(("action", key))
            return callback
        self.tray = pystray.Icon("FlClashMonitor",icon_image("gray"),"FlClash 节点监控",
            menu(item("打开设置与监控面板",action("show"),default=True),
                 item("立即测速并检查",action("check")),
                 item(lambda _: "恢复自动切换" if self.s.paused else "暂停自动切换",action("pause")),
                 item("检查更新",action("update")),
                 item("退出",action("exit"))))
        self.tray.run_detached()
        if CONFIG.exists() and self.s.group and not warning:
            root.withdraw()
        elif not warning:
            self.next_run = float("inf")
            self.tabs.select(2)
            self.status.set("首次使用：需要双出站请点击「一键配置双出站」，只监控现有节点可直接绑定 FlClash。")
        if self.s.auto_check_update and self.s.update_repo:
            root.after(4500, lambda: self.check_updates(manual=False))
        root.after(100,self.tick)

    def build_settings(self, panel):
        panel.columnconfigure(1, weight=1)
        labels = [("api", "控制器地址"), ("secret", "Secret"), ("url", "测速 URL"),
                  ("interval", "巡检间隔（秒）"), ("threshold", "超时阈值（毫秒）"),
                  ("speed_delta", "速度优先防抖差值（毫秒）")]
        for row, (key, label) in enumerate(labels):
            ttk.Label(panel, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8))
            var = tk.StringVar(value=getattr(self.s, key))
            self.fields[key] = var
            entry = ttk.Entry(panel, textvariable=var, show="●" if key == "secret" else "")
            entry.grid(row=row, column=1, sticky="ew", pady=4)
            if key == "secret":
                self.reveal = tk.BooleanVar()
                ttk.Checkbutton(panel, text="显示", variable=self.reveal,
                                command=lambda e=entry: e.configure(show="" if self.reveal.get() else "●")
                                ).grid(row=row, column=2)
            var.trace_add("write", self.schedule_save)
        self.notify = tk.BooleanVar(value=self.s.notify)
        ttk.Checkbutton(panel, text="切换时通知", variable=self.notify,
                        command=lambda: self.save(notify=self.notify.get())).grid(row=6,column=1,sticky="w")
        try:
            enabled = startup_enabled()
        except OSError:
            enabled = False
        self.startup = tk.BooleanVar(value=enabled)
        ttk.Checkbutton(panel, text="Windows 登录时启动", variable=self.startup,
                        command=self.toggle_startup).grid(row=7,column=1,sticky="w",pady=5)
        actions = ttk.Frame(panel)
        actions.grid(row=8, column=1, columnspan=2, sticky="w", pady=(6, 8))
        ttk.Button(actions, text="一键绑定 FlClash 并刷新", command=self.bind_flclash,
                   style="Accent.TButton").pack(side="left", padx=(0, 8))
        ttk.Button(actions, text="测试连接并刷新节点", command=self.refresh).pack(side="left")

        ttk.Separator(panel, orient="horizontal").grid(row=9, column=0, columnspan=3, sticky="ew", pady=(10, 10))
        ttk.Label(panel, text="FlClash 覆写脚本", style="Section.TLabel").grid(row=10, column=0, sticky="nw", padx=(0, 8))
        script_box = ttk.Frame(panel)
        script_box.grid(row=10, column=1, columnspan=2, sticky="ew")
        ttk.Label(
            script_box,
            text="为当前订阅安装并核验 Antigravity（17890）与 Codex（17891）双出站。",
            style="Sub.TLabel", wraplength=520,
        ).pack(anchor="w")
        script_btns = ttk.Frame(script_box)
        script_btns.pack(anchor="w", pady=(6, 0))
        self.setup_button = ttk.Button(script_btns, text="一键配置双出站",
                                       command=self.configure_override, style="Accent.TButton")
        self.setup_button.pack(side="left", padx=(0, 8))
        self.restore_button = ttk.Button(script_btns, text="还原当前订阅覆写",
                                         command=lambda: self.configure_override(restore=True))
        self.restore_button.pack(side="left", padx=(0, 8))
        ttk.Button(script_btns, text="手动复制脚本", command=self.copy_override_script).pack(side="left")

        ttk.Separator(panel, orient="horizontal").grid(row=11, column=0, columnspan=3, sticky="ew", pady=(10, 10))
        ttk.Label(panel, text="软件更新（GitHub）", style="Section.TLabel").grid(row=12, column=0, sticky="nw", padx=(0, 8))
        upd_box = ttk.Frame(panel)
        upd_box.grid(row=12, column=1, columnspan=2, sticky="ew")
        upd_top = ttk.Frame(upd_box)
        upd_top.pack(fill="x")
        ttk.Label(upd_top, text=f"当前版本：v{APP_VERSION}", style="Sub.TLabel").pack(side="left", padx=(0, 12))
        ttk.Label(upd_top, text="仓库：").pack(side="left")
        repo_var = tk.StringVar(value=self.s.update_repo)
        self.fields["update_repo"] = repo_var
        ttk.Entry(upd_top, textvariable=repo_var, width=32).pack(side="left", fill="x", expand=True)
        repo_var.trace_add("write", self.schedule_save)
        upd_btns = ttk.Frame(upd_box)
        upd_btns.pack(anchor="w", pady=(6, 0))
        self.update_btn = ttk.Button(upd_btns, text="检查更新", command=lambda: self.check_updates(manual=True))
        self.update_btn.pack(side="left", padx=(0, 8))
        ttk.Button(upd_btns, text="打开 Releases", command=self.open_releases).pack(side="left", padx=(0, 10))
        self.auto_update = tk.BooleanVar(value=self.s.auto_check_update)
        ttk.Checkbutton(
            upd_btns, text="启动时自动检查更新", variable=self.auto_update,
            command=lambda: self.save(auto_check_update=self.auto_update.get()),
        ).pack(side="left")

    def open_releases(self):
        repo = (self.fields.get("update_repo").get() if "update_repo" in self.fields else self.s.update_repo).strip()
        if repo:
            webbrowser.open(f"https://github.com/{repo}/releases")

    def exit_app(self):
        if self.override_cancel is not None:
            self.override_cancel.set()
            self.display("正在结束双出站设置，请稍候再退出。", "gray")
            return
        self.invalidate()
        self.tray.stop()
        self.root.destroy()

    def check_updates(self, manual=True):
        if self.updating or self.override_cancel is not None:
            if manual:
                self.display("正在检查或下载更新，请稍候…", "gray")
            return
        if manual and not self.commit_form():
            return
        repo = (self.s.update_repo or "").strip()
        if not repo:
            if manual:
                messagebox.showinfo("提示", "请先填写 GitHub 仓库（格式：用户名/仓库名）", parent=self.root)
            return
        self.updating = True
        self.update_btn.configure(state="disabled")
        if manual:
            self.display(f"正在从 GitHub ({repo}) 检查更新…", "gray")

        def worker():
            try:
                info = check_github_update(repo, APP_VERSION)
                self.events.put(("update_checked", manual, info, ""))
            except Exception as exc:
                self.events.put(("update_checked", manual, None, str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def start_upgrade(self, info):
        if not info.download_url:
            webbrowser.open(info.html_url)
            return
        self.updating = True
        self.update_btn.configure(state="disabled")
        self.display(f"正在下载更新 {info.tag}…", "gray")

        def worker():
            try:
                dest = Path(tempfile.gettempdir()) / (info.asset_name or f"FlClashMonitor-{info.tag}.exe")
                last_pct = [-1]

                def on_progress(done, total):
                    pct = int(done * 100 / total) if total > 0 else -1
                    if pct != last_pct[0]:
                        last_pct[0] = pct
                        self.events.put(("update_progress", info.tag, done, total))

                download_update(info.download_url, dest, progress=on_progress)
                self.events.put(("update_downloaded", info, str(dest), ""))
            except Exception as exc:
                self.events.put(("update_downloaded", info, "", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def apply_upgrade(self, info, path_str):
        installer_path = Path(path_str)
        restart_env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
        try:
            if info.is_installer:
                subprocess.Popen([
                    str(installer_path),
                    "/SP-", "/SILENT", "/NORESTART",
                    "/CLOSEAPPLICATIONS", "/FORCECLOSEAPPLICATIONS",
                    "/AUTORUN=1", f"/DIR={ROOT}",
                ], env=restart_env)
                self.exit_app()
            elif getattr(sys, "frozen", False):
                target_exe = Path(sys.executable).resolve()
                script = Path(tempfile.gettempdir()) / f"flclash_upgrade_{os.getpid()}.ps1"
                script.write_text(
                    f"$pidToWait = {os.getpid()}\n"
                    "for ($i = 0; $i -lt 60; $i++) {\n"
                    "  if (-not (Get-Process -Id $pidToWait -ErrorAction SilentlyContinue)) { break }\n"
                    "  Start-Sleep -Milliseconds 250\n"
                    "}\n"
                    f"Copy-Item -LiteralPath '{installer_path}' -Destination '{target_exe}' -Force\n"
                    f"Start-Process -FilePath '{target_exe}' -WorkingDirectory '{target_exe.parent}'\n"
                    f"Remove-Item -LiteralPath '{installer_path}' -Force -ErrorAction SilentlyContinue\n"
                    "Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue\n",
                    encoding="utf-8-sig",
                )
                subprocess.Popen(
                    ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                    env=restart_env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                self.exit_app()
            else:
                messagebox.showinfo(
                    "更新已下载",
                    f"当前为源码运行模式，已将新版本下载到：\n{installer_path}",
                    parent=self.root,
                )
        except OSError as exc:
            messagebox.showerror("启动升级失败", str(exc), parent=self.root)

    def bind_flclash(self):
        if self.override_cancel is not None:
            return
        try:
            api, secret, source = discover_controller()
        except (FileNotFoundError, ValueError) as exc:
            self.display(str(exc), "gray")
            messagebox.showwarning("无法自动绑定", str(exc), parent=self.root)
            return
        self.fields["api"].set(api)
        self.fields["secret"].set(secret)
        if not self.commit_form():
            return
        self.bind_source = source
        self.display(f"已从 {source} 读取地址与 Secret，正在连接并初始化…", "gray")
        self.launch("bind")

    def configure_override(self, restore=False):
        if self.override_cancel is not None:
            self.override_cancel.set()
            return
        if self.updating:
            self.display("正在检查或下载更新，请稍候再配置双出站。", "gray")
            return
        if not self.commit_form():
            return
        cancel = self.override_cancel = threading.Event()
        self.invalidate()
        self.pending = None
        self.setup_button.configure(text="取消等待")
        self.restore_button.configure(state="disabled")
        self.display("正在检查当前 FlClash 订阅和双出站…", "gray")

        def progress(message):
            self.events.put(("override_progress", message))

        def worker():
            try:
                root = find_root()
                exe = find_executable()
                running = False
                deadline = time.monotonic() + 180
                while not cancel.is_set():
                    with_lock = False
                    try:
                        with offline_lock(root):
                            with_lock = True
                            change_override(root, "" if restore else override_script_text(), restore=restore)
                        break
                    except BlockingIOError:
                        if with_lock:
                            raise
                        if not running:
                            running = True
                            if not restore:
                                try:
                                    result = verify_live(root)
                                except (OSError, requests.RequestException, ValueError, KeyError, TypeError):
                                    pass
                                else:
                                    self.events.put(("override_done", result, ""))
                                    return
                            check_current_profile(root)
                            progress("请从 FlClash 托盘菜单选择「退出」。检测到退出后会自动继续。")
                        if time.monotonic() >= deadline:
                            raise SetupError("等待 FlClash 退出超时。请从托盘退出 FlClash 后重试。")
                        cancel.wait(0.5)
                else:
                    raise InterruptedError
                if exe:
                    try:
                        subprocess.Popen([str(exe)], cwd=exe.parent, close_fds=True)
                    except OSError:
                        exe = None
                if restore:
                    message = "已还原当前订阅覆写。" if exe else "已还原当前订阅覆写，请打开 FlClash。"
                    self.events.put(("override_done", None, message))
                    return
                progress("覆写已写入，正在核验双出站…" if exe else "覆写已写入，请打开 FlClash 以完成核验。")
                self.events.put(("override_done", wait_verify(root, cancel, progress), ""))
            except InterruptedError:
                self.events.put(("override_done", None, "已停止等待。若覆写已经写入，可重新核验或还原。"))
            except SetupError as exc:
                self.events.put(("override_error", str(exc)))
            except (OSError, ValueError, TypeError, KeyError):
                self.events.put(("override_error", "无法读取或更新 FlClash 数据。请确认 FlClash 已退出，或使用手动复制入口。"))
            except Exception:
                self.events.put(("override_error", "双出站设置未完成。请检查 FlClash 版本、订阅和本地数据权限。"))

        threading.Thread(target=worker, daemon=True).start()

    def copy_override_script(self):
        try:
            text = override_script_text()
        except OSError:
            messagebox.showerror("脚本读取失败", "请重新安装 FlClash 节点监控。", parent=self.root)
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update_idletasks()
        self.display("已复制脚本。请在 FlClash 新建脚本，并在当前订阅的覆写设置中选中它。", "#219b67")

    def toggle_startup(self):
        desired = self.startup.get()
        try:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                if desired:
                    winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, startup_command())
                else:
                    try:
                        winreg.DeleteValue(key, RUN_NAME)
                    except FileNotFoundError:
                        pass
        except OSError as exc:
            self.startup.set(not desired)
            messagebox.showerror("自启设置失败", str(exc), parent=self.root)

    def build_log(self, panel):
        bar = ttk.Frame(panel)
        bar.pack(fill="x", pady=(0,6))
        ttk.Button(bar, text="导出文本", command=self.export_log).pack(side="right")
        ttk.Button(bar, text="清空日志", command=self.clear_log).pack(side="right", padx=4)
        self.log_table = ttk.Treeview(panel, columns=("time","group","nodes","latency","reason"), show="headings")
        for col, title, width in zip(self.log_table["columns"], ("时间","策略组","原节点 → 新节点","延迟变化","原因"),
                                     (138,110,190,110,240)):
            self.log_table.heading(col, text=title)
            self.log_table.column(col, width=width, minwidth=65)
        scroll = ttk.Scrollbar(panel, command=self.log_table.yview)
        scroll.pack(side="right", fill="y")
        self.log_table.configure(yscrollcommand=scroll.set)
        self.log_table.pack(fill="both", expand=True)

    def record(self, group, reason, switch=None):
        nodes = delay = "—"
        if switch:
            nodes = f"{switch.old} → {switch.new}"
            delay = f"{metric(switch.old_delay)} → {metric(switch.new_delay)}"
        row = (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), group or "—", nodes, delay, reason)
        self.logs.append(row)
        self.log_table.insert("",0,values=row)
        children = self.log_table.get_children()
        if len(children) > self.logs.maxlen:
            self.log_table.delete(children[-1])

    def clear_log(self):
        self.logs.clear()
        self.log_table.delete(*self.log_table.get_children())

    def export_log(self):
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".txt",
                                            filetypes=[("文本日志","*.txt")], initialfile="节点切换日志.txt")
        if path:
            try:
                rows = [("时间","策略组","原节点 → 新节点","延迟变化","原因"), *self.logs]
                Path(path).write_text("\n".join("\t".join(row) for row in rows), encoding="utf-8-sig")
            except OSError as exc:
                messagebox.showerror("导出失败", str(exc), parent=self.root)

    def update_pause_label(self):
        self.pause_button.configure(text="恢复自动切换" if self.s.paused else "暂停自动切换")

    def toggle_pause(self):
        self.save(paused=not self.s.paused)

    def schedule_save(self,*_):
        self.dirty = True
        if self.form_timer:
            self.root.after_cancel(self.form_timer)
        self.form_timer = self.root.after(650,self.commit_form)

    def commit_form(self):
        if self.form_timer:
            self.root.after_cancel(self.form_timer)
            self.form_timer = None
        fields = {k:v.get().strip() for k,v in self.fields.items()}
        for key in ("interval","threshold","speed_delta"):
            try:
                fields[key] = int(fields[key])
            except ValueError:
                self.status.set("设置未保存：间隔、阈值和防抖差值需要填写整数")
                return False
        if self.save(**fields):
            self.dirty = False
            return True
        return False

    def invalidate(self):
        self.cancel.set()
        self.cancel = threading.Event()
        self.generation += 1
        self.next_run = 0

    def save(self, **updates):
        try:
            old = self.s
            s = validated(replace(old, **updates))
            if s != old or not CONFIG.exists():
                tmp = CONFIG.with_suffix(".tmp")
                tmp.write_text(json.dumps(asdict(s),ensure_ascii=False,indent=2),encoding="utf-8")
                os.replace(tmp,CONFIG)
                self.s = s
                affected = ("group","regions","api","url","secret","threshold","group_modes","paused")
                if any(getattr(old,k) != getattr(s,k) for k in affected):
                    self.invalidate()
                elif s.interval != old.interval:
                    self.next_run = time.monotonic() + s.interval
                if (old.api, old.secret) != (s.api, s.secret):
                    self.data, self.values, self.current = {}, {}, ""
                    self.group["values"] = ()
                    self.render()
                self.update_pause_label()
                self.tray.update_menu()
            return True
        except (TypeError,OSError,ValueError) as exc:
            self.status.set(f"设置未保存：{exc}")
            return False

    def hide(self):
        if (self.dirty or not CONFIG.exists()) and not self.commit_form():
            discard = messagebox.askyesno("设置未保存",
                      "是否放弃未保存修改并最小化到托盘？选择“否”返回修改。", parent=self.root)
            if not discard:
                self.tabs.select(2)
                return
            for key,var in self.fields.items():
                var.set(getattr(self.s,key))
            if self.form_timer:
                self.root.after_cancel(self.form_timer)
                self.form_timer = None
            self.dirty = False
        self.root.withdraw()

    def select_group(self,_):
        self.activate_group(self.group.get())

    def activate_group(self, target):
        if self.data.get(target, {}).get("type","").lower() != "selector":
            self.agent.set(self.s.group)
            self.group.set(self.s.group)
            self.status.set(f"未找到策略组「{target}」，请先在连接与设置页刷新节点")
            return
        saved = dict(self.s.group_regions)
        if self.s.group:
            saved[self.s.group] = list(self.s.regions)
        if self.save(group=target, regions=tuple(saved.get(target, ())), group_regions=saved):
            self.agent.set(target)
            self.group.set(target)
            self.mode.set(active_mode(self.s))
            self.values = {}
            self.current = ""
            self.render()
            self.summary.set(f"{target} · 等待测速")
            self.display(f"{target} | 正在刷新", "gray")
        else:
            self.agent.set(self.s.group)
            self.group.set(self.s.group)

    def select_mode(self):
        if not self.s.group:
            self.mode.set(active_mode(self.s))
            return
        new_mode = self.mode.get()
        updates = {"group_modes": {**self.s.group_modes, self.s.group: new_mode}}
        if new_mode == "稳住 IP":
            current_region = region(self.current) if self.current else "其他"
            if len(self.s.regions) == 1:
                chosen = self.s.regions
            elif current_region != "其他" and (not self.s.regions or current_region in self.s.regions):
                chosen = (current_region,)
            elif self.s.regions:
                chosen = (self.s.regions[0],)
            else:
                chosen = (current_region,) if current_region != "其他" else ()
            if chosen != tuple(self.s.regions):
                updates["regions"] = chosen
                updates["group_regions"] = {**self.s.group_regions, self.s.group: list(chosen)}
        if self.save(**updates):
            self.render()
        else:
            self.mode.set(active_mode(self.s))

    def select_all(self,value):
        if active_mode(self.s) == "稳住 IP":
            return
        for var in self.boxes.values():
            var.set(value)
        self.save(regions=tuple(self.boxes) if value else ())

    def pick_single_region(self, key):
        self.single_region.set(key)
        if self.save(regions=(key,)):
            self.render()

    def toggle_region(self,key):
        selected = set(self.s.regions)
        if self.boxes[key].get():
            selected.add(key)
        else:
            selected.discard(key)
        self.save(regions=tuple(sorted(selected)))

    def render(self):
        nodes = members(self.data,self.s.group)
        keys = sorted({region(n) for n in nodes})
        is_stable = active_mode(self.s) == "稳住 IP"
        widget_mode = "single" if is_stable else "multi"
        if keys != self.region_keys or widget_mode != self.region_widget_mode:
            for widget in self.grid.winfo_children():
                widget.destroy()
            self.boxes.clear()
            self.region_keys = keys
            self.region_widget_mode = widget_mode
            for i,key in enumerate(keys):
                if is_stable:
                    ttk.Radiobutton(self.grid,text=key,value=key,variable=self.single_region,
                                    command=lambda k=key:self.pick_single_region(k)).grid(row=i//7,column=i%7,sticky="w")
                else:
                    var = tk.BooleanVar()
                    self.boxes[key] = var
                    ttk.Checkbutton(self.grid,text=key,variable=var,
                                    command=lambda k=key:self.toggle_region(k)).grid(row=i//7,column=i%7,sticky="w")
        regions = candidate_regions(self.s, self.current)
        for button in self.bulk_buttons:
            if is_stable:
                button.pack_forget()
            elif not button.winfo_manager():
                button.pack(side="left", padx=3)
        if is_stable:
            self.single_region.set(regions[0] if regions else "")
        else:
            for key,var in self.boxes.items():
                var.set(key in regions)
        self.wrap_regions()
        pool = [n for n in nodes if region(n) in regions]
        query = self.search.get().casefold()
        shown = [n for n in pool if query in (n + " " + region(n)).casefold()]
        if self.current and self.current not in shown:
            shown.append(self.current)
        if self.sort_key == "delay":
            tested = [n for n in shown if self.values.get(n) is not None]
            pending = [n for n in shown if self.values.get(n) is None]
            shown = sorted(tested,key=self.values.get,reverse=self.descending) + pending
        else:
            key = region if self.sort_key == "region" else str.casefold
            shown.sort(key=key, reverse=self.descending)
        self.stats.set(f"组内 {len(nodes)} · 候选 {len(pool)} · 显示 {len(shown)}")
        self.table.delete(*self.table.get_children())
        for n in shown:
            delay = self.values.get(n)
            label = metric(delay) if delay else ("超时" if n in self.values else "待测")
            state = ""
            tags = [latency_color(self.values, n, self.s.threshold)]
            if n == self.current:
                state = "当前" if n in pool else "当前 · 池外"
                tags.append("active")
            self.table.insert("","end",iid=n,values=(n,region(n),label,state),tags=tags)

    def wrap_regions(self, event=None):
        widgets = self.grid.winfo_children()
        if not widgets:
            return
        width = event.width if event else self.grid.winfo_width()
        columns = max(1, width // max(w.winfo_reqwidth()+6 for w in widgets))
        for i, widget in enumerate(widgets):
            widget.grid(row=i//columns, column=i%columns, sticky="w", padx=(0,5))

    def sort(self, key):
        self.descending = not self.descending if self.sort_key == key else False
        self.sort_key = key
        self.render()

    def refresh(self):
        if self.commit_form():
            self.launch("refresh")

    def manual(self,event):
        node = self.table.identify_row(event.y)
        if node and node != self.current:
            self.launch("manual",node)

    def launch(self,mode="check",node=None):
        if self.override_cancel is not None:
            return
        if self.busy:
            if mode != "check" or self.pending is None:
                self.pending = (mode,node,self.generation)
            return
        self.busy = True
        previous_delays = self.values.copy() if mode == "manual" else {}
        s, generation = self.s, self.generation
        token = self.cancel
        full = mode == "full" or self.root.state() not in ("withdrawn", "iconic")
        def valid():
            return not token.is_set()

        def worker():
            def emit(kind,*args):
                self.events.put((kind,generation,*args))
            try:
                api = Controller(s)
                data = api.proxies()
                group = data.get(s.group,{})
                current = group.get("now","")
                values = {}
                note = ""
                switch = None
                if mode == "bind":
                    emit("bind_result", data)
                    return
                if group.get("type","").lower() != "selector":
                    note = f"策略组「{s.group}」不可用" if s.group else "请选择监控策略组"
                elif mode == "refresh":
                    note = "连接成功，节点已刷新"
                elif mode == "manual":
                    if node not in members(data,s.group):
                        raise ValueError("节点列表已变化")
                    if not valid() or current == node:
                        return
                    old_delay = previous_delays.get(current)
                    new_delay = previous_delays.get(node)
                    api.switch(node)
                    actual = api.proxies()[s.group]["now"]
                    if actual != node:
                        raise ValueError("手动切换后策略组回读与目标不符")
                    switch = SwitchInfo(current, node, old_delay, new_delay, "手动切换")
                    current = actual
                else:
                    current,values,switch = check(api,data,valid,lambda msg:emit("progress",msg),probe_all=full)
                if switch:
                    emit("audit",s.group,switch.reason,switch)
                elif s.group and not group:
                    emit("audit",s.group,note,None)
                elif current in values and values[current] is None:
                    emit("audit",s.group,"当前节点复测失败",None)
                emit("result",data,current,values,switch,note)
            except Exception as exc:
                error = str(exc)
                if s.secret:
                    error = error.replace(s.secret,"•••")
                emit("audit",s.group,error,None)
                emit("error",error)
            finally:
                emit("done")
        threading.Thread(target=worker,daemon=True).start()

    def display(self,text,color):
        self.status.set(text)
        self.lamp.configure(foreground=color)
        self.status_label.configure(foreground=INKS.get(color,"#991b1b"))
        self.tray.title = text[:120]
        self.tray.icon = icon_image(color)

    def accept(self,event):
        kind,generation,*args = event
        if kind == "audit":
            self.record(*args)
            return
        if kind == "done":
            self.busy = False
            self.next_run = time.monotonic()+self.s.interval if generation == self.generation else 0
            if self.pending:
                mode,node,old = self.pending
                self.pending = None
                if old == self.generation:
                    self.launch(mode,node)
            return
        if generation != self.generation:
            return
        if kind == "error":
            self.values.clear()
            self.summary.set(f"{self.s.group or '未选择策略组'} · {self.current or '未知节点'} · 延迟未知")
            self.render()
            self.display(f"控制器请求失败 | {args[0]}","gray")
        elif kind == "progress":
            self.display(args[0],"#db4444")
        elif kind == "bind_result":
            data = args[0]
            setup_dual = len(args) > 1 and args[1]
            self.data = data
            selectors = tuple(k for k, v in data.items() if v.get("type", "").lower() == "selector")
            self.group["values"] = selectors
            source = self.bind_source or "本地 FlClash"
            if not selectors:
                self.current = ""
                self.values.clear()
                self.render()
                self.display(f"已从 {source} 连接控制器，但未找到可用策略组，请先在 FlClash 加载订阅", "gray")
                return
            chosen = self.s.group
            dual_groups = tuple(group for _, group, _ in ROUTES)
            if setup_dual and chosen not in dual_groups:
                chosen = dual_groups[0]
            if chosen not in selectors:
                for preferred in ("Antigravity 出站", "Codex 出站"):
                    if preferred in selectors:
                        chosen = preferred
                        break
                else:
                    chosen = selectors[0]
            saved_regions = dict(self.s.group_regions)
            regions = tuple(self.s.regions) if chosen == self.s.group else tuple(saved_regions.get(chosen, ()))
            if not regions and chosen not in saved_regions:
                all_regions = tuple(sorted({region(n) for n in members(data, chosen)}))
                if self.s.group_modes.get(chosen) == "稳住 IP":
                    now_region = region(data.get(chosen, {}).get("now", ""))
                    regions = (now_region,) if now_region in all_regions else all_regions[:1]
                else:
                    regions = all_regions
            changed_cfg = chosen != self.s.group or regions != tuple(self.s.regions)
            if changed_cfg:
                saved_regions[chosen] = list(regions)
                self.save(group=chosen, regions=regions, group_regions=saved_regions)
            else:
                self.pending = ("full", None, self.generation)
            self.agent.set(chosen)
            self.group.set(chosen)
            self.mode.set(active_mode(self.s))
            self.current = data.get(chosen, {}).get("now", "")
            self.render()
            if setup_dual or all(group in selectors for group in dual_groups):
                self.tabs.select(0)
                self.display(f"已核验双出站，正在监控「{chosen}」…" if setup_dual else
                             f"已从 {source} 绑定「{chosen}」，正在测速…", "#219b67")
            else:
                self.display(
                    f"已从 {source} 绑定并选中「{chosen}」；如需双出站，可点击「一键配置双出站」",
                    "#219b67",
                )
        elif kind == "result":
            self.data,self.current,values,switch,note = args
            # 静默巡检只更新实际测到的节点；列表中的其余数值为最近一次测量。
            self.values = {n:v for n,v in self.values.items() if n in self.data}
            self.values.update(values)
            self.group["values"] = tuple(k for k,v in self.data.items() if v.get("type","").lower()=="selector")
            self.render()
            delay = metric(self.values.get(self.current))
            if self.current in self.values and self.values[self.current] is None:
                delay = "超时"
            summary = f"{self.s.group or '未选择策略组'} · {self.current or '未知节点'} · {delay}"
            self.summary.set(summary)
            color = latency_color(self.values,self.current,self.s.threshold)
            state = "暂停自动切换" if self.s.paused else "监控中"
            self.display(note or f"{summary} | {active_mode(self.s)} · {state}",color)
            if not note:
                areas = "、".join(candidate_regions(self.s,self.current)) or "未选择"
                self.tray.title = f"{self.tray.title} | 候选：{areas}"[:120]
            if switch and self.s.notify:
                self.tray.notify(self.current,"FlClash 已切换节点")

    def tick(self):
        while not self.events.empty():
            event = self.events.get()
            if event[0] == "override_progress":
                self.display(event[1], "gray")
            elif event[0] in ("override_done", "override_error"):
                self.override_cancel = None
                self.setup_button.configure(text="一键配置双出站")
                self.restore_button.configure(state="normal")
                if event[0] == "override_error":
                    self.display(event[1], "#db4444")
                    messagebox.showwarning("双出站设置未完成", event[1], parent=self.root)
                elif event[1] is None:
                    self.display(event[2], "gray")
                    messagebox.showinfo("FlClash 双出站", event[2], parent=self.root)
                else:
                    api, secret, data = event[1]
                    self.fields["api"].set(api)
                    self.fields["secret"].set(secret)
                    if self.commit_form():
                        self.accept(("bind_result", self.generation, data, True))
                        messagebox.showinfo(
                            "双出站配置完成",
                            "两个策略组和本地端口均已核验。\n\n"
                            "Antigravity：127.0.0.1:17890\nCodex：127.0.0.1:17891",
                            parent=self.root,
                        )
            elif event[0] == "update_checked":
                _, manual, info, err = event
                self.updating = False
                self.update_btn.configure(state="normal")
                if err:
                    if manual:
                        self.display(f"检查更新失败：{err}", "gray")
                        messagebox.showwarning("检查更新失败", err, parent=self.root)
                elif info is None:
                    if manual:
                        self.display(f"当前已是最新版本 v{APP_VERSION}", "#219b67")
                        messagebox.showinfo("检查更新", f"当前已是最新版本 v{APP_VERSION}。", parent=self.root)
                else:
                    notes = (info.notes[:400] + "…") if len(info.notes) > 400 else (info.notes or "暂无更新说明")
                    self.root.deiconify()
                    self.root.lift()
                    ok = messagebox.askyesno(
                        "发现新版本",
                        f"检测到新版本 {info.tag}（当前 v{APP_VERSION}）\n\n更新内容：\n{notes}\n\n"
                        "是否立即下载并自动覆盖升级？（将保留你的 config.json 配置）",
                        parent=self.root,
                    )
                    if ok:
                        self.start_upgrade(info)
            elif event[0] == "update_progress":
                _, tag, done, total = event
                if total > 0:
                    pct = int(done * 100 / total)
                    mb = done / (1024 * 1024)
                    total_mb = total / (1024 * 1024)
                    self.status.set(f"正在下载更新 {tag}：{pct}%（{mb:.1f} / {total_mb:.1f} MB）")
                else:
                    self.status.set(f"正在下载更新 {tag}：{done / (1024 * 1024):.1f} MB")
            elif event[0] == "update_downloaded":
                _, info, path_str, err = event
                self.updating = False
                self.update_btn.configure(state="normal")
                if err:
                    self.display(f"下载更新失败：{err}", "#db4444")
                    if messagebox.askyesno("下载失败", f"{err}\n\n是否改为在浏览器打开 GitHub Releases 页面手动下载？", parent=self.root):
                        webbrowser.open(info.html_url)
                else:
                    self.apply_upgrade(info, path_str)
                    return
            elif event[0] != "action":
                self.accept(event)
            elif event[1] == "show":
                self.root.deiconify()
                self.root.lift()
            elif event[1] == "exit":
                self.exit_app()
                return
            elif event[1] == "pause":
                self.toggle_pause()
            elif event[1] == "update":
                self.check_updates(manual=True)
            else:
                self.launch("full")
        if self.override_cancel is None and not self.busy and time.monotonic() >= self.next_run:
            self.launch()
        if self.override_cancel is not None:
            self.countdown.set("双出站设置中")
        elif self.busy:
            self.countdown.set("巡检中")
        elif not math.isfinite(self.next_run):
            self.countdown.set("待绑定")
        else:
            self.countdown.set(f"下次 {max(0, math.ceil(self.next_run-time.monotonic()))} 秒")
        self.root.after(180,self.tick)


def run_single():
    # 同一登录会话共用一个自动复位事件。已有实例通过事件唤起设置窗口。
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateEventW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.SetEvent.argtypes = (wintypes.HANDLE,)
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.CreateEventW(None, False, False, r"Local\FlClashMonitor.Show.3E438C16")
    already_running = ctypes.get_last_error() == 183
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if already_running:
            kernel.SetEvent(handle)
            return
        enable_dpi()
        root = tk.Tk()
        app = App(root)

        def receive_activation():
            if kernel.WaitForSingleObject(handle, 0) == 0:
                root.deiconify()
                root.lift()
                root.attributes("-topmost", True)
                root.after_idle(lambda: root.attributes("-topmost", False))
                root.focus_force()
            root.after(150, receive_activation)

        root.after(150, receive_activation)
        root.mainloop()
    finally:
        kernel.CloseHandle(handle)


if __name__ == "__main__":
    run_single()
