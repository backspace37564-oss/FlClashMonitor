# FlClash 节点监控

在另一台 Windows 电脑直接运行新版安装包即可覆盖升级。先在 FlClash 选择订阅，再打开节点监控并点击「一键绑定 FlClash 并刷新」。日常节点切换、规则/全局/直连模式和 TUN 开关都可以直接在节点监控内完成；需要三路分流时，点击「应用三路分流」，程序会自动关闭并重新启动 FlClash。详见 [使用说明](installer/使用说明.md)。

分流规则把网络使用场景分开管理：Google 与 Antigravity 共用一组代理，Codex 国际流量使用另一组代理，Codex 接入的 DeepSeek、Kimi、Moonshot、智谱等国产模型固定直连，其余访问由「其他流量」策略组处理。三个代理去向可分别绑定、监控、自动切换和锁定节点，不会互相替你改选节点。

如自动绑定未识别，可填写控制器地址及 Secret 后点击「测试连接并刷新节点」。运行控制中的出站模式与 TUN 使用 Mihomo 控制器直接修改并回读确认；Windows 系统代理只显示状态，避免与 FlClash 页面状态发生漂移。

设置自动写入程序同目录的 `config.json`，其中包含明文 Secret，请将程序放在自己的可写目录，分享程序时仅发送 EXE。关闭面板后继续在托盘运行，已有配置时下次启动直接进入托盘。右键图标可打开面板、立即检查、暂停或恢复自动切换，以及退出。暂停期间继续测速。双击候选行可手动切换。

每轮重新读取策略组，候选池跟随订阅更新。仅使用所选 Selector 可直接切换的真实节点，跳过嵌套组及直连、拒绝等特殊出口。地区由名称推断。绿色表示延迟在阈值的 70% 以内，黄色表示接近阈值，红色表示超过阈值、超时或切换中，灰色表示未连接或尚无测量。

当前节点首次超时会立即复测一次。池内节点健康时保持当前选择，连续失败或当前节点在池外时，选取当轮池内有效延迟最低的节点。候选均不可用或清空地区时保留当前选择。程序只向指定 Selector 发出切换请求。

## 运行态控制

「连接与设置」中的「FlClash 运行控制」可直接切换：

- FlClash 核心出站模式：规则、全局、直连
- TUN 虚拟网卡开关
- 当前核心模式、TUN、混合端口和 Windows 系统代理状态

这些操作均通过本地 Mihomo 控制器完成，并在提交后重新读取确认。TUN 切换可能短暂影响全部网络连接；系统代理本轮只读，实际开关仍由 FlClash 或 Windows 管理。

## 源码运行和打包

在 Windows 上安装包含 Tk 的 Python 3.10 或更新版本，在项目目录运行 PowerShell 命令：

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python verify.py
.\.venv\Scripts\python main.py
```

退出源码版后生成单文件无控制台程序：

```powershell
.\.venv\Scripts\python -m PyInstaller --clean --noconfirm FlClashMonitor.spec
```

单文件产物位于 `dist\FlClashMonitor.exe`。使用 Inno Setup 6 和 `installer\build_installer.ps1` 可生成安装包。回归测试使用本地模拟控制器和临时 FlClash 配置。

## 切换模式

每个策略组独立保存模式，已有配置沿用“阈值切换”。“稳住 IP”持续使用能连通的当前节点，两次测速失败才尝试同地区可用节点，地区根据节点名称识别。无法识别地区或同地区没有可用候选时保留原选择。“速度优先”每轮测速。当前节点健康时，仅在最快候选的延迟改善达到防抖差值时切换（默认 80 ms，设为 0 时只需严格更快）。这里的速度指标是测速 URL 的响应延迟。
