# 节点监控 · 独立模式与安卓预览版

Windows x64 独立模式和 Android 应用各自运行 Mihomo。手机可以在电脑关机时独立使用，两台设备分别保存订阅。旧监控器及 FlClash 的文件不参与迁移。

## 第一次使用

**Windows**　在旧版「设置 → 更新 → 检查更新」升级到 v4.0.1，或从 [Windows 正式版](https://github.com/backspace37564-oss/FlClashMonitor/releases/latest) 选择安装版或便携版。打开「设置 → 连接 → 切换到独立模式（预览）」。确认后监控器会重启。在「连接与订阅」粘贴 HTTPS 地址或选择文件。核对订阅和节点数后，点「连接并启用系统代理」并确认。只想让部分程序使用代理时，点「仅开本机端口」，将对应应用的 HTTP 或 SOCKS5 地址设为页面显示的本机端口。

- 如果下载失败，保留已填的链接，点「从 FlClash 导入」。程序会在本机查找匹配的副本，选择并核对下载时间后点「导入所选副本」。导入无需重启 FlClash。副本保留已知的流量和到期信息，有可用 HTTPS 地址的副本可在网络恢复后点「更新订阅」。本机副本不保证节点仍在线。
- 已有系统代理或 PAC 时只开端口，不覆盖原设置。若其他 VPN 或 TUN 仍在运行，它也可能影响流量。确认新订阅可用后再自行决定何时切换旧客户端。
- 点击「线路与节点」后可按组选择节点，保留原有的地区、巡检、自动切换、按应用分流和自查流程。修改自定义域名后需断开并重新连接。本机专用端口为 17890 至 17893，已被占用的端口会跳过。
- 关闭主窗口会最小化到托盘。用「断开」或托盘「退出」释放本机内核并还原本程序设置的系统代理。系统代理只在异常还原进程就绪后才会启用。其他软件中途接手时保留其设置，并在数据目录将原始快照另存为加密的 `proxy-before-*.bin`。
- TUN 默认关闭。需要整机接管时请在设置中查看 TUN 条件及系统权限提示。此轮未在真实电脑上开启 TUN 或修改系统代理。
- 独立版数据目录为 `%LOCALAPPDATA%\RouteWatch`。订阅链接和文件由当前 Windows 账户通过 DPAPI 加密保存。内核运行和校验期间会在该目录临时写入可读的节点文件及本机配置，退出或下次启动时清理。不要分享整个目录。

**安卓**　安装 `RouteWatch-4.0.0-preview.1.apk`，点「导入」，粘贴 HTTPS 链接或选文件。点「统一选点」让五条代理线路共用一个节点，或点每行分别选择。点「连接」后由本人确认系统 VPN 授权。手机无需电脑在线。

- 连接页可测当前节点，通过所选节点访问 `www.gstatic.com`。切换主要影响新连接，旧连接可在断开重连后刷新。
- 在「关于」可允许连接通知，随后可从通知栏断开。手机系统可能只允许一个 VPN 同时工作。授权前留意系统提示。若连接耗时过长，可点「取消」。切换或删除订阅前请先断开。
- APK 支持 Android 8 及以上，包含 arm64-v8a、armeabi-v7a、x86_64。当前手机端采用 IPv4 VPN，未配置 IPv6 透传。订阅保存在本应用私有目录，未启用系统备份。应用本身及其订阅下载不进入该 VPN。
- 手机端本次包含手动选点、分组、测速、更新订阅及 VPN 状态检查。桌面端按进程分流、定时阈值换点和完整自查暂未移植到手机。

## 订阅与分流

两端支持包含 `proxies` 的 Clash YAML、内核可识别的节点 URI 列表和 Base64 列表。推荐使用服务商提供的 Clash 订阅。单份内容上限 8 MiB。只含远程 `proxy-providers` 引用、脚本或规则的配置无法直接导入。在线订阅需使用 HTTPS。导入后显示的到期日和用量来自该订阅的响应头，服务商未提供时不猜测。

只从订阅读取节点。内置 Google/Antigravity、ChatGPT/Codex、Claude、Muse/Meta、国产模型直连、其他流量六类规则。默认其他去向包括局域网及 .cn 直连，剩余请求交给「其他流量」。域名范围详见 `assets/routes.json`。服务商自带的策略组、完整地区规则库、控制端口、TUN 设置和脚本不会照搬。

请先断开再切换或更新订阅。更新失败或移除了正在使用的节点时保留原订阅。可以将新的链接另存为一份订阅，确认选点后再删旧的。网络运营商编写的节点名称可能含有地区提示，名称不等于真实出口保证。

Windows 两种模式共用正式版更新。独立模式请先在「连接与订阅」断开，再去「设置 → 更新」安装新版。可从「设置 → 连接」切回 FlClash。早期 RouteWatch 预览程序没有内置更新，需单独退出后使用正式版并切到独立模式。安卓仍需手动安装 APK。Windows 文件未使用商业代码签名。安卓 APK 用本地独立预览密钥签名，后续覆盖安装需沿用同一密钥。

## 构建与校验

代码入口为仓库根目录下的 `routewatch.py`、`standalone/` 和 `android/`。完整 Windows 发布物位于 `release/`，安卓包及单独构建的便携程序位于 `release/independent/`。所有命令均从仓库根目录执行。

1. Windows 使用 Python 3.11、旧项目既有依赖与 PyInstaller。执行 `python standalone/build.py windows`。Windows 内核按 `standalone/hashes.json` 的 SHA-256 检查。
2. Android 使用 JDK 17、Android SDK 35、build-tools 35.0.0、Android NDK r28c 和 Go 1.26.12。设置 `ANDROID_HOME`、`ANDROID_NDK_HOME`、`GO_EXE`，把随附的 `mihomo-1.19.34-source.zip` 放入 `release/independent/`。该归档由 GitHub API 的 `repos/MetaCubeX/mihomo/zipball/v1.19.34` 取得，指纹见 `mobile_core.py`。
3. 执行 `python standalone/mobile_core.py`，随后运行 `python standalone/build.py android --test`。使用上游原始源码和 `cmfa,with_gvisor` 标签，独立启动器从 `android/bridge/relay.c` 构建。构建密钥首次生成于用户目录下的 `.routewatch-signing`，请单独备份并保护，不要提交。
4. 桌面回归可用 `python verify.py`、`python -m unittest standalone.test_independent standalone.test_layout`，可执行文件另有 `--offline-check` 模式。安卓仪器测试位于 `android/tests/`，只应在一次性模拟器内运行，会清空该测试实例的订阅。
5. 安卓测试中的 `probe` 模式只用合成数据校验导入，`route` 和 `dns` 在授权的隔离模拟器中读取 VPN 实际转发的连接。测试目标为 `192.0.2.52` 和 `fixture.routewatch.invalid`，每次都由模拟器内的回环代理接收。

Mihomo 许可及对应源码见本目录的 `assets/NOTICE.txt`、`assets/Mihomo-LICENSE.txt` 和随附源码包。GitHub 正式发布页和安卓预发布页分别附有对应源码、许可证及 SHA-256 校验文件。
