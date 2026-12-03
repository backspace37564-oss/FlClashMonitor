# 修改日志

## 2026-12-03 v1.5.0 FlClash 风格前端外观、新图标与交互全面升级

### 新增

- **FlClash Material Design 3 组件库（`ui_kit.py`）**：
  - 实现深色（Dark，默认呼应 FlClash 深色风格）与浅色（Light）双主题配色体系（主色采用 FlClash 标志性鲜活蓝 `#007AFF` / `#3B93FF`），并同步适配 Windows 10/11 原生深/浅色标题栏（`DwmSetWindowAttribute`）。
  - 封装 `NavRailItem`（左侧胶囊导航栏）、`CardFrame`（圆角感描边卡片）、`PillButton`（多变体扁平胶囊按钮）、`SegmentedControl`（分段控制器）、`FilterChip`（带实心圆点高亮的地区筛选芯片）、`ToggleSwitch`（Material 3 滑动开关）、`ScrollArea`（全局安全滚轮容器）与 `NodeCardGrid`（FlClash 招牌多列节点卡片网格）。
  - 全新设计高清圆角渐变雷达脉冲图标（`render_app_icon` / `save_app_ico`），统一替换 EXE/安装包图标 `installer\app.ico`、窗口与侧边栏品牌徽标，以及全部 5 种状态托盘图标（品牌蓝 / 正常绿 / 预警琥珀 / 超时红 / 空闲灰）。
- **监控面板交互升级（`main.py`）**：
  - 采用 **左侧 NavigationRail 导航栏 + 右侧卡片内容区** 架构，导航栏底部内置实时状态胶囊与一键深/浅主题切换按钮。
  - 顶部新增 **Hero 状态仪表卡片**：集中展示当前节点大标题、大号彩色延迟徽章、策略组/模式/候选摘要及「立即测速 / 暂停自动切换」快捷按钮。
  - 策略与模式区升级为快捷对象胶囊按钮 + **切换模式分段控制器**（附模式行为说明）+ **地区 FilterChip 标签云**（在「稳住 IP」模式下自动保持单选并隐藏全选/清空）。
  - 节点区新增 **卡片网格 / 列表表格双视图一键切换**、**「隐藏超时」滑动开关**、**可重复点击反转方向的排序分段控件**、搜索框一键清空与右键菜单（立即切换 / 复制节点名称），并支持 `Ctrl+F` 快捷搜索、`F5` 立即测速、`Esc` 清空搜索。
- **切换日志与设置页重构（`main.py`）**：
  - 「切换日志」页新增 `全部 / 仅切换 / 仅异常` 分段筛选与语义着色（切换绿、异常红）。
  - 「连接与设置」页重构为可滚动的 4 张 Material 3 分组卡片（控制器与巡检参数、FlClash 双出站覆写、外观与常规行为、GitHub 软件更新），下载更新时内置可视化进度条。

### 配置变更

- `Settings` 新增向后兼容的可选外观字段：`theme`（默认 `"dark"`）、`view_mode`（默认 `"cards"`）、`hide_timeout`（默认 `False`），切换外观与视图不中断正在进行的测速。

### 保留修复

- 完整保留 `v1.4.1` 升级重启时重置 `PYINSTALLER_RESET_ENVIRONMENT` 的修复及 `v1.4.0` 双出站自动配置与跨电脑更新容错逻辑。

## 2026-12-03 v1.4.1 修复升级后的启动

- 安装包和便携版更新完成后，重新启动程序时使用新解包的 Python 运行环境。修复从旧版覆盖升级后可能弹出的 Python DLL 加载错误。

## 2026-12-03 v1.4.0 双出站自动配置和跨电脑更新

- 「一键配置双出站」为当前订阅关联脚本，按需启用本地控制器，并核验两个策略组、可切换节点和监听端口。支持 Windows FlClash 0.9.3–0.9.5。
- 原有覆写可通过「还原当前订阅覆写」恢复。其他版本可使用「手动复制脚本」。
- 检查更新遇到代理拒绝连接时，尝试本机代理端口和直连。GitHub API 无法访问时尝试 Releases 网页。新版安装包支持离线覆盖升级。

## 2026-12-03 v1.3.0 圆点勾选样式、GitHub 托管与自动覆盖升级

### 新增

- **圆点勾选样式（`main.py`）**：
  - 使用 Pillow 按系统 DPI 绘制高清圆圈黑点指示器（`DotCheck.indicator`），统一替换所有 `TCheckbutton`（原 `×` 选）与 `TRadiobutton` 样式，选中态统一显示清晰黑点。
- **GitHub 自动更新与自动覆盖升级（`monitor.py`、`main.py`、`installer\FlClashMonitor.iss`）**：
  - `monitor.py` 新增 `APP_VERSION = "1.3.0"`、`DEFAULT_UPDATE_REPO = "backspace37564-oss/FlClashMonitor"`、`parse_version()`、`is_newer_version()`、`check_github_update()` 与 `download_update()`（支持系统代理并自动回退检测本机 FlClash 代理端口）。
  - 「连接与设置」页新增「软件更新（GitHub）」区（显示当前版本、仓库配置、「检查更新」、「打开 Releases」、「启动时自动检查更新」），托盘右键菜单同步新增「检查更新」。
  - 下载新版本安装包后自动调用静默覆盖升级参数（`/SILENT /CLOSEAPPLICATIONS /FORCECLOSEAPPLICATIONS /AUTORUN=1 /DIR=...`），自动关闭旧进程、覆盖更新程序并重启新版，完整保留 `config.json`；若直接下载单文件便携版 `.exe` 则通过后台脚本等待旧进程退出后原地替换并重启。
  - `installer\FlClashMonitor.iss` 启用 `UsePreviousAppDir=yes`、`CloseApplications=force` 与 `PrepareToInstall` 自动关闭旧实例逻辑，手动运行新版安装包也会自动识别旧目录覆盖升级且保留配置。
- **GitHub 仓库托管（`.gitignore`）**：
  - 新增 `.gitignore` 严格排除 `dist/`、`config.json`、`build/`、`release/`、`.venv/` 等本地与私密文件；初始化仓库并推送至 `https://github.com/backspace37564-oss/FlClashMonitor`，同步发布 `v1.3.0` Release（附带 `FlClashMonitor-Setup-v1.3.0.exe`）。

## 2026-12-03 v1.2.0 一键绑定 FlClash、双出站覆写脚本与一键安装包

### 新增

- **稳住 IP 单选国家/地区（`monitor.py`、`main.py`）**：
  - 取消「稳住 IP」模式对地区选项的锁定，改为使用单选按钮（`Radiobutton`），选中「稳住 IP」时仅可单选一个目标国家/地区（同时自动隐藏「全选 / 清空」按钮）。
  - 切换为新国家后，程序自动切到该国家可用节点并保持稳定；仅在连续两次测速失败或当前节点不在所选国家时才切换。
  - 从多选模式切入「稳住 IP」时自动收敛为单个地区（优先当前节点所在地区）。
- **一键绑定 FlClash（`monitor.py`、`main.py`）**：
  - `monitor.py` 新增 `normalize_controller_url()`、`parse_yaml_controller()` 与 `discover_controller()`，可自动识别本机 FlClash（`config.json` / `config.yaml` / `shared_preferences.json`）及 Clash Verge / Mihomo Party 的控制器地址与 Secret。
  - 「连接与设置」页新增 **「一键绑定 FlClash 并刷新」** 主按钮：自动填入地址和 Secret、保存配置并测试连接；首次绑定时自动优先选中 `Antigravity 出站` / `Codex 出站`（或首个可用策略组）并默认勾选可用地区，绑定成功且存在双出站组时自动切回监控面板并测速。
  - 首次启动无 `config.json` 时自动停留在「连接与设置」页并暂缓报错巡检，显示“待绑定”状态，引导用户一键绑定。
- **通用双出站覆写脚本与一键复制（`installer\FlClash双出站覆写脚本.js`、`main.py`）**：
  - 基于本机双出站覆写脚本整理并脱敏（移除旧脚本残留监听器，补充 `proxy-providers` 兼容），动态收集订阅全部节点创建 `Antigravity 出站`（`127.0.0.1:17890`）与 `Codex 出站`（`127.0.0.1:17891`），以及本地回环直连规则。
  - 「连接与设置」页新增 **「一键复制覆写脚本」** 与 **「打开脚本所在目录」** 按钮（程序内亦内置脚本兜底）。
- **一键安装包（`installer\`、`release\FlClashMonitor-Setup-v1.2.0.exe`）**：
  - 随包打包干净的 `FlClashMonitor.exe`（内嵌多尺寸 `app.ico`）、`FlClash双出站覆写脚本.js` 与三步上手版 `使用说明.md`，并在开始菜单提供对应快捷方式。
  - 无需管理员权限（默认安装到当前用户可写目录 `%LOCALAPPDATA%\FlClashMonitor`），支持桌面快捷方式、可选登录自启，卸载时自动清理对应自启项并询问是否移除 `config.json`。
  - 附带一键复现脚本 `installer\build_installer.ps1`。

### 脱敏与隔离说明

- 从独立目录 `build\stage` 构建程序本体，绝不包含本地 `dist\config.json`、控制器密钥、个人节点名或本机用户名路径。
- PE 版本属性与安装包元数据均使用中性名称 `FlClashMonitor`。
- 本机正在运行的 `dist\FlClashMonitor.exe` 与 `dist\config.json` 保持原样未受影响。

### 验证

- `verify.py`：13 项单元测试全部通过（含新增的控制器 URL 规范化、YAML 解析与多源自动发现测试）。
- 本机实测 `discover_controller()` 成功从 `FlClash YAML 配置` 自动识别控制器地址与 32 位 Secret；无配置首次启动 GUI 冒烟测试通过。
- Node 实测 `FlClash双出站覆写脚本.js` 对常规 `proxies` 与 `proxy-providers` 订阅均能正确生成两个策略组与 17890/17891 监听端口。
- 隐私扫描：`build\stage\FlClashMonitor.exe`（原始字节及内嵌 `PYZ/CArchive`）、`release\FlClashMonitor-Setup-v1.2.0.exe` 与 `installer\` 文件中均未检出本机用户名、本地 Secret 或旧节点名（命中均为 0）。
- 安装/卸载实测：静默安装到临时目录仅包含 `FlClashMonitor.exe`、`FlClash双出站覆写脚本.js`、`使用说明.md` 与卸载程序（无 `config.json`）；静默卸载退出码 0 且目录完整移除。

## 2026-11-28 按需测速、速度防抖与监控界面重组

### 新增

- 顶部概览显示策略组、当前节点、最近一次延迟和巡检倒计时，可立即测速或暂停、恢复自动切换。
- 「监控面板」支持自适应地区排列、节点搜索、统计和按名称、地区、数值延迟排序。池外当前节点仍可见，切换不存在的 Agent 策略组会提示。
- 「切换日志」记录本次运行最近 200 条切换和异常。自动切换记录本轮延迟和原因，手动切换使用最近测量值，缺失值显示为“—”。支持清空和导出带表头的 UTF-8 文本。
- 「连接与设置」增加 Secret 显隐、防抖差值和 Windows 登录自启。自启开关读写当前用户的 Run 注册表项。
- 新增美国城市、机场代码与 15 个国家的名称和别名，缓存地区解析结果。

### 修改

- 健康的池内节点在阈值和稳住 IP 模式下支持静默单节点巡检。首测异常会立即复测并检查候选池。面板可见、手动测速、速度优先时探测全池。
- 速度优先模式在当前节点健康时比较延迟差值；当前节点失效时直接选择可用候选。切换前复核组成员及当前选择，切换后回读确认。
- 并发请求使用线程本地 Session。后台任务使用取消事件，主线程按 generation 丢弃过期面板结果，已完成的切换仍按实际策略组记录。
- 请求系统 DPI 感知，表格行高按字体测量，缓存状态图标并设置窗口图标。状态灯和状态文字使用独立配色。
- 通知和防抖参数变更保留当前测速，更新的算法参数在下一轮生效。关闭面板遇到无效输入可返回编辑或放弃输入并收起。

### 配置变更

- 新增整数 `speed_delta`，默认 80 ms，可设 0–5000 ms。设为 0 时，当前健康节点遇到严格更快的候选即切换。
- 配置读取仅采用已知字段，缺失项使用默认值。搜索、排序、日志保存在本次会话；登录自启以 Windows 注册表为准。

### 验证

- 三个 Python 文件通过 `py_compile`。模拟 HTTP 测试共 12 项通过，包含原有 7 项；原速度优先用例显式设置零差值，另测默认 80 ms 边界。
- 已验证 Tk 界面创建与销毁、三个标签页在 125%、150%、200% 模拟缩放下的布局，以及静默与可见巡检、配置取消、池外显示、日志导出和非法输入关闭。自启读写使用独立测试注册表项验证。
- 按 README 重新打包。隔离启动成品验证了带未知字段的旧配置、模拟控制器鉴权与自动切换、重复启动唤起。构建前未检测到旧监控进程。

### 后续注意

- 静默巡检时未重新探测的节点显示最近一次测量值。要比较同一轮的候选延迟，可点「立即测速」。
- 切换日志仅保留本次运行的数据，需要留存时先导出。实际 Windows 显示缩放和跨屏效果可在对应显示器上核对。

## 2026-11-26 界面美化（仅改 `main.py`，未改动业务逻辑）

### 新增
- 常量 `BG / CARD / ACCENT / TEXT / MUTED / FONT`：统一配色与字体（微软雅黑 UI）。
- 函数 `apply_style(root)`：使用 `clam` 主题，集中定义所有 ttk 样式（按钮、输入框、表格、表头、滚动条、状态栏）。
  以后调整外观只需改这里。
- 样式名：`Title.TLabel`、`Sub.TLabel`、`Section.TLabel`、`Status.TLabel`、`Accent.TButton`。

### 修改
- 窗口默认 800×700，最小 660×560；背景浅灰蓝。
- 顶部新增标题区（标题 + 副标题）。**所有控件的 grid 行号整体后移 1 行**（标题占 row 0；表格为 row 12，状态栏为 row 13）。新增控件时请注意。
- “测试连接并刷新节点”按钮使用主色强调样式。
- 间距调整：标签列右侧留白，行间距加大。
- 节点表格：行高 28；节点名左对齐，其余列居中；隔行淡色；当前节点整行绿底绿字（tag `active`），隔行用 tag `odd`。
- 状态栏改为白底卡片风格，文字颜色随 `display()` 的状态色变化（灰色用 `MUTED`）。
- `render()` 增加 `shown` 计数用于隔行着色。

### 验证
- `verify.py`：7 项测试全部通过。
- `apply_style` 可正常初始化。

### 后续注意
- 2026-11-26 22:34 已用 README 中的 PyInstaller 命令重新打包，`dist\FlClashMonitor.exe` 已包含新界面（约 32 MB）。
- 暂未做：深色模式、托盘图标重绘。
