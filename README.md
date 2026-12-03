# FlClash 节点监控

在另一台 Windows 电脑直接运行新版安装包即可覆盖升级。先在 FlClash 选好订阅，再在节点监控的「连接与设置」中点击「一键配置双出站」。如果界面提示 FlClash 正在运行，从 FlClash 托盘菜单选择「退出」，节点监控会自动继续并重新打开 FlClash。详见 [使用说明](installer/使用说明.md)。

如果只监控现有策略组，点击「一键绑定 FlClash 并刷新」，或填写控制器地址及 Secret 后点击「测试连接并刷新节点」。

设置自动写入程序同目录的 `config.json`，其中包含明文 Secret，请将程序放在自己的可写目录，分享程序时仅发送 EXE。关闭面板后继续在托盘运行，已有配置时下次启动直接进入托盘。右键图标可打开面板、立即检查、暂停或恢复自动切换，以及退出。暂停期间继续测速。双击候选行可手动切换。

每轮重新读取策略组，候选池跟随订阅更新。仅使用所选 Selector 可直接切换的真实节点，跳过嵌套组及直连、拒绝等特殊出口。地区由名称推断。绿色表示延迟在阈值的 70% 以内，黄色表示接近阈值，红色表示超过阈值、超时或切换中，灰色表示未连接或尚无测量。

当前节点首次超时会立即复测一次。池内节点健康时保持当前选择，连续失败或当前节点在池外时，选取当轮池内有效延迟最低的节点。候选均不可用或清空地区时保留当前选择。程序只向指定 Selector 发出切换请求。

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
