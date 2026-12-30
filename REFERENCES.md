# 参考项目与来源记录

## 2026-12-30 · Windows v5.2.0 星轨交互与动效

- 同系列项目 `FlClash-Showcase/FlClash-Demo.html` 及 `output/Desktop.png` 用于比对地球视角、六组服务、流量曲线、抽屉层级和选中标记的运动。沿用 v5.1 的地球和服务图标资源。离线样例的节点和测速数据没有进入客户端。
- Manrope 拉丁字形来自设计样例，随字体保留 [SIL OFL 1.1](https://github.com/googlefonts/manrope) 文本，见 `assets/dashboard/manrope.txt`。
- 首页宿主参考 Microsoft 的 [WebView2 线程模型](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/threading-model)、[本地内容](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/working-with-local-content)和[安全建议](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/security)。本项目使用专用 UI 线程、受限本地资源与明确的消息类型，原生业务层复核每次选点。
- 构建依赖 [WebView2 SDK 1.0.2957.106](https://www.nuget.org/packages/Microsoft.Web.WebView2/1.0.2957.106)，见 `installer/orbit_build.py` 中的固定版本、校验值和许可文件。客户端优先使用机器已有的[运行时](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/distribution)，缺失时直接退回原生界面。
- 原生短动画参考 Windows [timeBeginPeriod](https://learn.microsoft.com/en-us/windows/win32/api/timeapi-timebeginperiod) 的作用范围和配对释放要求。计时精度只在需要时申请，帧间位移按实际经过时间计算。

## 2026-12-30 · Windows v5.1.2 切页中间画面

- 对照本仓库 v5.1.1（b9bbadeb3763）。首版排查只看点击总耗时和最终画面，容易遗漏旧卡片隐藏后露出的底色。本次在相同 Windows 客机上，对两版的窗口内容区做同位置、同主题、同顺序的切换采样。方法与边界见本工作树 `work/orbit/防闪烁验收.md`。
- 参考 [Tk frame](https://www.tcl-lang.org/man/tcl8.6/TkCmd/frame.htm) 的空背景与 [Tcl update](https://www.tcl-lang.org/man/tcl8.6/TclCmd/update.htm) 的空闲任务处理。产品只复用现有 Tk 控件，不截屏、不保存输入框画面，不引入新的依赖。
- 比较过 Windows [扩展窗口样式](https://learn.microsoft.com/en-us/windows/win32/winmsg/extended-window-styles) 中的 `WS_EX_COMPOSITED` 和 [WM_SETREDRAW](https://learn.microsoft.com/en-us/windows/win32/gdi/wm-setredraw)。前者在隔离试验中卡住，后者可能影响可见性判断，成品均未使用。回归用例在 `test_render_budget.py`。

## 2026-12-30 · Windows v5.1.1 切页重绘

- 对照本仓库 v5.1.0（da5b70957202）的 `ui_kit.py`、`main.py`、`route_insights.py`、`surface_art.py`。复现时把控件点击回调、空闲布局、事件派发分开计时，再分别替换九宫格底图和窗口事件绑定，确认耗时来自哪一段。
- 复测使用程序集成测试的临时配置和隔离显示。步骤、各页对比、压力样本和边界留在本工作树 `work/orbit/切换性能验收.md`。可随代码运行的渲染与导航回归在 `test_render_budget.py`、`test_desktop_views.py` 和 `test_regressions.py`。未新增外部依赖或拷贝第三方素材。

## 2026-12-30 · Windows v5.1 星轨

- 以本仓库 v5.0.1 的 Windows 桌面实现为基础，保留抗锯齿控件、原策略与双模式操作链路。
- 用户提供的同系列项目 FlClash-Showcase 提供桌面布局和交互动效参考。取用该项目 tools/earth.py 制作的亚洲、太平洋两幅地球底图，来源见 assets/orbit/NOTICE.txt。示意图离线合成，不读取设备定位。服务状态、节点和流量均由本软件的数据层提供。
- 参考桌面展示稿的六组预览、用量环、流量趋势与侧边选点。产品只显示实际可用的采样时间范围，保留预览和提交的边界、手动选点校验、经典首页与减弱动效。

## 2026-12-28 · Windows v4.6.2 监控模式切换附加订阅

本轮以 FlClash v0.9.3 为对照。核对退出、启动和状态读取的实际行为，未引入第三方二进制调试工具。

- [窗口关闭与资源清理](https://github.com/concord-net/FlClash/blob/v0.9.3/lib/providers/actions/system.dart#L32-L121) 和 [初始化及自动运行](https://github.com/concord-net/FlClash/blob/v0.9.3/lib/providers/actions/setup.dart#L146-L159)。关闭窗口可以只隐藏客户端，重新打开也可能只载入配置。分别核实进程退出、本机端口释放、代理启动和策略组就绪。
- [托盘菜单结构与操作](https://github.com/concord-net/FlClash/blob/v0.9.3/lib/common/tray.dart#L136-L216) 和 [Windows 托盘插件](https://github.com/concord-net/FlClash/blob/v0.9.3/plugins/tray/windows/tray_plugin.cpp#L300-L340)。先核对窗口、进程、菜单所有者和本地化文本。启动和暂停共用一个操作，收到不确定的回执后只查询状态。客户端显示原生菜单时可能短暂出现在鼠标旁。
- Windows 的 [GetMenuBarInfo](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-getmenubarinfo)、[菜单项辅助功能](https://learn.microsoft.com/en-us/windows/win32/winauto/menu-item)、[AccessibleObjectFromWindow](https://learn.microsoft.com/en-us/windows/win32/api/oleacc/nf-oleacc-accessibleobjectfromwindow) 和 [accDoDefaultAction](https://learn.microsoft.com/en-us/windows/win32/api/oleacc/nf-oleacc-iaccessible-accdodefaultaction)。只调用核对过的菜单项，保留失败时的手动退出提示。无按坐标点击、全局按键或强制结束进程。
- [GetExtendedTcpTable](https://learn.microsoft.com/en-us/windows/win32/api/iphlpapi/nf-iphlpapi-getextendedtcptable) 及 [IPv6 监听表的 PID 字段](https://learn.microsoft.com/en-us/windows/win32/api/tcpmib/ns-tcpmib-mib_tcp6row_owner_pid)。重连观察可识别双栈和通配绑定。独立模式与出口检查继续使用原有的严格回环地址核验。

复现时先比对主配置、附加来源的实际文件和控制器节点标识，同名节点不代表上次的测速仍然有效。回归入口见 test_subscription_recovery.py 与 test_flclash_restart.py。真实托盘菜单、服务模式和提权边界仍须在隔离 Windows 客户端核验。

## 2026-12-27 · Windows v4.6.1 常驻订阅

- 使用上游 [FlClash 0.9.6](https://github.com/concord-net/FlClash/releases/tag/v0.9.6) 和 [FlClash 0.9.7](https://github.com/concord-net/FlClash/releases/tag/v0.9.7) 的 Windows 客户端做隔离验证。分别覆盖运行 YAML 中控制器字段同时为空、切换到只保存新式运行记录的情形。客户端与订阅均不进入安装包。
- 对照 [Concord 的 accepted.rs](https://github.com/concord-net/concord/blob/75f4014f32e149732979cf167485820199263400/crates/engine/src/accepted.rs) 检查元数据、正文分段、摘要和热更新的混合端口。新记录存在时，以通过核对的运行记录为准，避免误读残留 YAML。读取和版本兼容逻辑集中在 `flclash_runtime.py`。
- 再次排查“勾选了却没有节点”时，先比较订阅缓存、托管快照、控制器实际加载数和组成员，再看切换主配置后来源归属。相关入口为 `test_accepted_provider.py`、`test_classic_provider_recovery.py`、`test_runtime_discovery.py`、`test_managed_regions.py` 和 `test_resident_transaction.py`。
- 独立模式仍使用项目已锁定的 Mihomo 版本。复查组合和排除项时，从 `standalone/test_resident_boundary.py`、`standalone/test_hot_primary.py` 和 `standalone/test_resident_ui.py` 开始。双模式的操作步骤和实测边界见 [Windows 双模式验收](WINDOWS_RELIABILITY.md)。

## 2026-12-27 · 多订阅补载与全出站地区选择

- 继续使用已锁定的 Mihomo v1.19.34 和已有 FlClash 本地文件提供器兼容接口，没有新增外部服务或依赖。Windows 文件占用、硬链接以及本地控制器仅在隔离测试中使用回环地址和虚构订阅。
- 主要回归入口：`test_classic_multisub.py`、`test_classic_multiregion_and_groups.py`、`test_classic_provider_inventory.py`、`standalone/test_windows_tun_service_handoff.py` 和 `android/tests/Wave6AndroidParityAndFuzzChecks.java`。真实管理员 TUN 与 Android 设备尚待验证；未运行攻击性订阅模糊测试。

## 2026-12-24 · 分层策略组、多来源和 SSH 会话

- 对照用户现有的两种本地线路结构。一种让多个用途共享同一个地区子组，另一种给两个地区各建三个独立用途，每个用途有两条会话。只保留结构和测试方法。没有复制服务器脚本、地址、订阅、密钥或账号。
- 复用项目锁定的 Mihomo v1.19.34，在隔离的 Windows 客户机里读取实际控制器响应。重点检查子组选择、来源筛选、单节点健康检查、订阅热切换和重连。详见 [Windows 双模式验收](WINDOWS_RELIABILITY.md)。
- 临时故障测试使用 Paramiko 5.1.0 在回环地址模拟 SSH 服务，只允许测试用 HTTP 请求，没有向外转发。它不进入应用依赖、安装包或更新包。
- 后续定位请先看 `test_vps_routes.py`、`test_nested_rescue.py`、`standalone/test_vps_review.py` 和 `standalone/test_live.py`。订阅更新需同时检查 `standalone/test_ssh_review.py`、`standalone/test_provider_filter.py`，避免把轮换标记当成凭据变更，或遗漏真实的节点变更。

## 2026-12-23 · Windows 双模式维护

- 参考既有独立离线首页和本项目已固定的 Mihomo 内核，未新增外部依赖。实验范围和结果见 [双模式验收记录](WINDOWS_RELIABILITY.md)。
- 对照时须给每个目标组显式设置测试地址，再逐条检查实际请求所属目标。裸 Settings() 会让未指定用途策略的两组沿用相同通用地址。实际新建独立客户端也应核对初始化后的分组地址。
- 虚拟机的 Node.js 需加入测试进程 PATH。遗漏时 verify.py 会跳过 13 个覆写测试。

## 2026-12-21 · Windows v4.4.1

- 虚拟机临时使用 [Inno Setup 6.7.4 官方发布附件](https://github.com/jrsoftware/issrc/releases/expanded_assets/is-6_7_4)，SHA256 `a549929319f9120716677c685535ca4671e4b937b5fdc87e2585f32d8eb30e8c`。按[安装命令行文档](https://jrsoftware.org/inno-setup/documentation/topic_setupcmdline.htm)在隔离目录做实际覆盖测试，禁用自动关闭应用，核对产品自己的退出与等待逻辑。测试后卸载该编译器。
- 回归入口为 `installer/test_upgrade_wait.py`、`installer/test_setup_flow.py`、`test_tun_resume.py`、`test_wake_watch.py`、`test_rescue_geometry.py`、`test_quality_batches.py` 和 `standalone/test_live.py`。实际观察和验收范围见 HANDOFF.md。

## 2026-12-21 · Windows v4.4.0

- 并行实测使用 [FlClash v0.9.5 发布页](https://github.com/concord-net/FlClash/releases/tag/v0.9.5) 的 Windows amd64 便携包。用发布附件列出的 SHA256 核对下载文件，值为 `22a8ea30a54240dd16722f2e3b02015e5758a0c5e200eb53632c468db88ab93c`。作为虚拟机内的实际交接对象，未打入本软件。
- 独立版继续使用项目已固定的 [Mihomo v1.19.34](https://github.com/MetaCubeX/mihomo/releases/tag/v1.19.34)。`installer/verify_bundle.py` 核对打包内核与本机已校验副本、服务图标、覆写、急救脚本及 63 个程序模块。
- 回归入口见 `standalone/test_local_sources.py`、`standalone/test_probe_copies.py`、`standalone/test_source_groups.py`、`test_capture_center.py`、`test_network_rescue.py` 和 `installer/test_network_rescue.py`。前者通过真实内核核对三份订阅与两份副本，使用回环地址和测试参数。真实订阅测试记录单列在 HANDOFF，不保存链接、地址、节点密钥或个人日志。

## 2026-12-20 · Windows v4.3.3 双模式验证

- 依据[讯飞开放平台的星火 HTTP 接口文档](https://www.xfyun.cn/doc/spark/HTTP%E8%B0%83%E7%94%A8%E6%96%87%E6%A1%A3.html)选择接口测速地址。虚拟机对裸域名发起 HTTPS 请求时 TLS 失败，官方 API 入口可完成握手并返回 403。该检查只表示网络可达，不验证鉴权或生成。

- 对照 [FlClash v0.9.5](https://github.com/concord-net/FlClash/releases/tag/v0.9.5) 的便携版和 `lib/models/generated/clash_config.g.dart`，核对外部控制器选项。虚拟机经典模式使用回环 9090，测试后还原原配置。
- 用同一授权订阅对比内核的整组延迟和逐节点健康检查。整组响应可能缺少失败节点的键，缺少键不能直接判定超时。见 `test_quality_batches.py`。
- 回归入口包括 `test_recovery_identity.py`、`test_exit_regions.py`、`standalone/test_local_sources.py`、`test_capture_switch.py`、`test_report_lifecycle.py` 和 `test_resize_render.py`。测试数据不得包含真实订阅、控制器凭据或出口地址。

## 2026-12-20 · 独立模式的控制器、TUN 和测速

- 参照 [Mihomo TUN 配置](https://wiki.metacubex.one/en/config/inbound/tun/) 和 [Windows 应用启动接口](https://learn.microsoft.com/en-us/windows/win32/api/shellapi/nf-shellapi-shellexecutew)，核对虚拟网卡、协议栈与用户确认流程。虚拟机内复现普通用户创建虚拟网卡被拒绝，验证权限提示、取消后保留原连接与延迟回读。
- 对照 [Mihomo DNS 配置](https://wiki.metacubex.one/en/config/dns/) 比较默认 DNS、系统解析和单独配置加密节点域名解析的结果。实测未稳定改善失败数量，保留原 DNS 默认值。
- 同一控制器的原始规则数与独立模式视图不同。自查显式传入 LocalController，复核规则、节点、策略组和自查依据的一致性。回归入口见 test_independent_runtime.py。

## 2026-12-20 · Windows 出口识别与来源核对

- 参考 [Cloudflare 的 /cdn-cgi/ 端点说明](https://developers.cloudflare.com/fundamentals/reference/cdn-cgi-endpoint/) 与 [Mihomo 入站监听配置](https://wiki.metacubex.one/en/config/inbound/listeners/)。对临时 HTTP 监听指定独立选择组，核对本机进程和当前节点，禁用环境代理与跳转，仅取 HTTPS 响应里的 loc 字段。出口地区无法证明物理机位置或账号可用性。
- 以 FlClash 自有 profiles 表、currentProfileId、活动配置和实际文件缓存交叉核验。配置列表只作浏览，运行来源取自控制器。补齐前后校验缓存标识。回归入口见 test_classic_inventory.py、test_exit_regions.py 和 standalone/test_import.py。

## 2026-12-19 · 桌面与安卓界面、双模式验收

- 参考 [FlClash 界面源文件](https://github.com/concord-net/FlClash/tree/75e06dad8d33cb9967868e1c9e45e313b7fc7b99/lib/views) 和 [FlClash 0.9.6](https://github.com/concord-net/FlClash/releases/tag/v0.9.6)。保留侧栏、订阅、节点与连接状态的操作习惯。用本项目的 Tk 与 Android 组件实现，策略组、勾选范围、收藏和预选分别处理。
- 桌面用本机控制器和回环测试节点检查策略组切换、重新读取、测速共享、到期和代理状态。独立模式另用授权订阅的隔离副本检查已保存选点和 HTTPS。测试延迟、节点名称与网络环境无关，不能作为线路推荐。
- 安卓测试使用 [Android-x86 9.0-r2](https://www.android-x86.org/releases/releasenote-9-0-r2.html) 和隔离 QEMU 网络。体验包检查系统文件选择器、实际 VPN 授权、前台通知和热选点。Lab 构建通过系统另一个 UID 发起请求，验证回环 HTTP 与域名路由。尚需单独检查 ARM 真机和厂商后台策略。
- Windows 安装程序构建参考 [Inno Setup 6.7.4](https://github.com/jrsoftware/issrc/releases/tag/is-6_7_4) 和 [官方便携模式](https://github.com/jrsoftware/issrc/blob/is-6_7_4/setup.iss)。编译器只在客体测试目录临时使用。验证安装程序的版本、哈希和发布者后再运行，禁止把签名私钥、测试 APK、订阅或构建缓存提交到仓库。

## Windows 多订阅与本地提供器

- 在隔离 Windows 虚拟机上使用已有的 Mihomo v1.19.34 核心复核。含文件来源的选择组在 `GET /proxies` 中有成员名，但可能没有对应详情。仅按缺失的成员查询 `GET /providers/proxies`，逐节点通过对应来源的 `healthcheck` 测速。
- 同一内核丢失本地 File 来源时，直接 `PUT /providers/proxies/{name}` 返回 503。用临时硬链接接入后返回 204。移除入口再测，原选择不变，补回的节点仍可测速。
- 多订阅使用各自的原始文件、独立前缀和加密索引，不把订阅中的路由、监听或脚本并入本地策略。测试包括同名节点、旧连接保持、勾选过滤、次要订阅更新与恢复。
- Windows 手动代理复用项目现有的 WinINet 租约和崩溃守护。已在虚拟机回读启用和还原后的真实注册表状态。没有修改主机代理。

本文件记录 FlClashMonitor 优化过程中查阅过的参考项目、版本标识、许可与采纳状态。后续批次应先查阅本文件，避免重复调研。只借鉴公开设计思路，不复制不兼容许可的代码；不接入账号池、风控规避或地区伪装。

| 来源 | 标识/SHA | 许可 | 查阅日期 | 可借鉴点 | 采纳状态 |
| --- | --- | --- | --- | --- | --- |
| [concord-net/FlClash](https://github.com/concord-net/FlClash)（原 chen08209/FlClash） | README blob `79c9ce824b9baeb39872cfeab0600fd5061ad7d7` | GPL-3.0 | 2026-12-12 | 本地/WebDAV 备份恢复、连接/DNS/日志实时视图、覆写脚本、托盘/全局热键、Material You 自适应交互 | 已采纳本地备份恢复；连接/流量视图待核端点；WebDAV/全局热键暂缓 |
| concord-net/FlClash 架构文档 | `.agents/architecture.md` blob `1e13b88a94c9d3fb210e285001306e69b0798993`，搜索提交 `3a209900f81149df978c3daa5052bc05b38975d1` | GPL-3.0 | 2026-12-12 | 控制器必须 loopback+secret；清除 unix/pipe/tls  alternate controller；safe mode 清理额外 inbound/iptables；本地信任边界 | 已采纳 allow-lan:false 与 alternate/非回环告警；自动清除/额外 inbound 清理暂缓 |
| [mihomo-party-org/clash-party](https://github.com/mihomo-party-org/clash-party)（原 mihomo-party） | README blob `36cc479512913707944e73857e2342e97c227f46` | 待核 | 2026-12-12 | Smart Core 自动选路、WebDAV 备份、强覆写、Sub-Store 订阅管理 | 待讨论：只借鉴可解释选路/备份，不引入不透明 AI 选路 |
| [clash-verge-rev/clash-verge-rev](https://github.com/clash-verge-rev/clash-verge-rev) | README blob `2ed18e3c27a94fc3c40196d77844f3b686c35e11` | 待核 | 2026-12-12 | 系统代理守卫、TUN、可视化节点/规则编辑、WebDAV 备份、主题自定义 | 待讨论：代理守卫/规则可视化/备份 |
| [MetaCubeX/mihomo](https://github.com/MetaCubeX/mihomo) | repo id `369178935`，本轮按 `Meta` 分支读取接口源码 | GPL-3.0 | 2026-12-12 | RESTful 控制器、group delay、providers、connections/traffic/logs、规则/代理提供器 | 已核对运行配置、规则和延迟接口，见下表。未引入订阅写入或连接管理 |
| [bahayonghang/clash-verge-ai-residential](https://github.com/bahayonghang/clash-verge-ai-residential) | `docs/dns-and-leak-model.md` blob `dd8ac0caa0e5c9d1b070e455e624b0d79c3b7948`；`docs/client-validation.md` blob `9b226396ea22c3dd4c3652112d79e3be1f0f79ff` | 待核 | 2026-12-12 | DNS/业务路径分叉、fake-ip/SOCKS 域名转发、TUN dns-hijack/strict-route/ipv6 告警、脚本能/不能保证、四层验收证据、认证与共享依赖出口分裂 | 采纳泄漏模型与只读告警/验收分层；不采纳住宅/家宽出口、账号或风控规避 |
| [soheilsoufiani/OpenNetRoute](https://github.com/soheilsoufiani/OpenNetRoute) | `docs/DNS.md` blob `ec7e2e843490cbd28ecfa0e74c017fdb8a39d3ca` | 待核 | 2026-12-12 | 明文 DNS fail-closed、IPv4/IPv6 双栈、TCP/53 回退、DoH 被动识别、进程归属仅诊断 | 采纳泄漏诊断思路；不引入 WinDivert/系统级拦截 |
| [SagerNet/sing-box](https://github.com/SagerNet/sing-box) | repo id `509091576`，default branch `testing` | 待核 | 2026-12-12 | route/DNS/TUN/sniff 参考 | 待核：仅作语义参考 |
| [daeuniverse/dae](https://github.com/daeuniverse/dae) | repo id `592283952`，default branch `main` | 待核 | 2026-12-12 | eBPF 透明代理/分流参考 | 待核：仅作语义参考 |

## 3.2.2 运行稳定性与离线验收

2026-12-13 复用下节已记录的 FlClash 与 Mihomo 行为依据。本轮没有引入新的外部项目、运行依赖或第三方服务。仅用临时数据库、合成订阅和回环控制器复现选点问题。

- 托盘边界依据本地依赖 pystray 0.19.5 的 _util/win32.py、_win32.py 和 _base.py。按 UTF-16 单元限制标题和通知长度，避免重复设置相同图标。
- 启动选点继续用数据库版本 23 与 26 的临时样本。检查同名节点、延迟加载、旧备份、历史评分及未授权组。监控器执行切换时以控制器回读为准。
- 本机临时目录连续保存时，在主配置与备份的 os.replace 上均复现过 WinError 5。file_ops.py 只对 Windows 5、32、33 错误做有界重试。验证覆盖外部编辑、持续占用、恢复前留档、模拟短时占用与真实 Windows 文件锁。
- 使用本地 Inno Setup 6 编译。PowerShell 重定向日志可能在 EndUpdateResource 中间换行，按压缩空白后的错误与代码 110 识别。每次编译限定到本次已校验的暂存文件。
- 复验入口为 verify.py 和 test_regressions.py。打包后先用 installer/verify_bundle.py 比对十一个模块与覆写脚本，再用 --offline-check 在隔离目录验证便携程序。完整命令见 README。

## 3.2.1 启动选点与 TUN 自查

2026-12-13 核对 FlClash 的发布标签及其实际绑定的核心提交，仅参考配置和状态恢复语义。未使用用户订阅作为测试夹具。

| 来源 | 版本或 Git 标识 | 许可 | 结论与采用范围 |
| --- | --- | --- | --- |
| [FlClash 配置组装](https://github.com/concord-net/FlClash/blob/v0.9.5/lib/common/task.dart#L334) · [加载选点](https://github.com/concord-net/FlClash/blob/v0.9.5/core/config.go#L166) · [恢复策略组](https://github.com/concord-net/FlClash/blob/v0.9.5/core/proxy.go#L205-L214) | v0.9.3、v0.9.4、v0.9.5。proxy.go blob d4bef2518c8e628ceae73fa608e05920c13dd390 | GPL-3.0 | FlClash 关闭核心选点持久化，并在载入时应用当前订阅的选点映射。不能只调整脚本节点顺序。 |
| [FlClash 订阅字段](https://github.com/concord-net/FlClash/blob/v0.9.5/lib/database/profiles.dart#L40) · [字符串映射转换](https://github.com/concord-net/FlClash/blob/v0.9.5/lib/database/converter.dart#L3-L18) | v0.9.3–v0.9.5。转换器 blob 14a1715dabc5b52ee7cf5086d6be100c65eada8f | GPL-3.0 | 仅支持已识别的 selected_map 字符串映射。确认应用后在离线事务中保留专用组已确认的池内选点，其他组不参与。 |
| [Selector 取当前代理](https://github.com/chen08209/Clash.Meta/blob/fea29264f541cba170bb8b7dda84697aa1dbcc3b/adapter/outboundgroup/selector.go#L103-L111) | FlClash v0.9.3、v0.9.4、v0.9.5 的 core/Clash.Meta 分别指向 024245dc72bc、5b453f80dbce、fea29264f541。三版 selector.go blob 均为 0e0e318a3516686e5f6689ba5c2ec12bcfd688b5 | GPL-3.0 | 找不到已选名称时回退至第一项。按此构造组首在池外的重载与还原测试。 |
| [TUN DNS 解析](https://github.com/chen08209/Clash.Meta/blob/fea29264f541cba170bb8b7dda84697aa1dbcc3b/listener/sing_tun/server.go#L283-L295) · [TCP 与 UDP 共用匹配](https://github.com/chen08209/Clash.Meta/blob/fea29264f541cba170bb8b7dda84697aa1dbcc3b/listener/sing_tun/dns.go#L21-L41) · [TUN 配置导出](https://github.com/chen08209/Clash.Meta/blob/fea29264f541cba170bb8b7dda84697aa1dbcc3b/listener/config/tun.go#L33) | 上述三个提交的 server.go、dns.go、tun.go blob 前缀均为 3373a464、3ae3981d、3cfa17a5 | GPL-3.0 | 自带核心去除协议前缀并共用目标地址匹配，未单列 TCP 时保留语法说明。strict-route 可在序列化时省略，区分状态未知和显式关闭。 |
| [Mihomo TUN 配置](https://wiki.metacubex.one/config/inbound/tun/) | 2026-12-13 在线文档 | 仅参考公开配置说明 | 文档示例区分协议，严格路由依赖自动路由。实现以对应客户端版本为准。配置自查不能证明实际 DNS 路径，不自动修改宿主设置。 |

## 3.2.0 接口与构建依据

下列资料于 2026-12-12 核对。表中源码使用 Git blob 标识，文档使用查阅时的版本或在线版。此次仅参考公开接口行为，没有复制上游实现。

| 来源 | 标识或版本 | 许可 | 核对内容与采用结果 |
| --- | --- | --- | --- |
| [Mihomo 代理接口](https://github.com/MetaCubeX/mihomo/blob/Meta/hub/route/proxies.go) | `e8623b52bbc024305ad891d6e90b5933ffbfca38` | GPL-3.0 | 已采用返回体的 `delay`。控制器错误和上游响应分开，HTTP 往返耗时不计入节点评分。 |
| [运行配置](https://github.com/MetaCubeX/mihomo/blob/Meta/hub/route/configs.go) 和 [运行规则](https://github.com/MetaCubeX/mihomo/blob/Meta/hub/route/rules.go) | `75c275630c2b0204caa6190a150278216c80d9fe`、`04ba15c296539c079f1f3f2e8a0abded3a72b446` | GPL-3.0 | 已按可读字段判断状态，跳过禁用规则。缺失字段保留未知状态。 |
| [控制器路由](https://github.com/MetaCubeX/mihomo/blob/Meta/hub/route/server.go) 和 [API 文档](https://wiki.metacubex.one/api/) | `6d37d4802bfe4e5caef8fc224479a1225c38ab8e`、在线版 | 源码 GPL-3.0，文档许可待核 | 已区分控制器认证、运行模式、规则与节点回读。 |
| [Mihomo 监听器](https://wiki.metacubex.one/config/inbound/listeners/) 和 [路由规则](https://wiki.metacubex.one/config/rules/) | 在线版 | 文档许可待核 | 已核对专用监听器、子规则、匹配优先级和 MATCH。没有将本地 YAML 当作服务实际流量证明。 |
| [GetExtendedTcpTable](https://learn.microsoft.com/en-us/windows/win32/api/iphlpapi/nf-iphlpapi-getextendedtcptable)、[MIB_TCPROW_OWNER_PID](https://learn.microsoft.com/en-us/windows/win32/api/tcpmib/ns-tcpmib-mib_tcprow_owner_pid)、[TCP_TABLE_CLASS](https://learn.microsoft.com/en-us/windows/win32/api/iprtrmib/ne-iprtrmib-tcp_table_class) | Windows SDK 在线版 | Microsoft Learn 文档，许可待核 | 已使用本机 IPv4 监听地址、网络字节序和 PID 做同一进程核对。无法确认时跳过外部检查。 |
| [Tk 线程模型](https://docs.python.org/3/library/tkinter.html#threading-model) 和 [IPv4 地址性质](https://docs.python.org/3/library/ipaddress.html#ipaddress.IPv4Address.is_global) | Python 3 在线版 | PSF | 已用于界面线程回收测试与出口返回值检查。 |
| [GitHub Release 资产](https://docs.github.com/en/rest/releases/assets?apiVersion=2022-11-28) 和 [Requests 代理](https://requests.readthedocs.io/en/latest/user/advanced/#proxies) | REST 2022-11-28、Requests 2.34.2 在线文档 | 文档许可待核 | 已采用摘要与尺寸校验，按下载 URL 选择通用代理，不借用 AI 专用端口。 |
| [Inno Setup 关闭应用](https://jrsoftware.org/ishelp/topic_setup_closeapplications.htm)、[过滤范围](https://jrsoftware.org/ishelp/topic_setup_closeapplicationsfilter.htm)、[沿用任务](https://jrsoftware.org/ishelp/topic_setup_useprevioustasks.htm) | Inno Setup 6 在线版 | 文档许可待核 | 已限制安装器关闭目标为监控器程序。静默更新保留现有启动偏好。 |
| [PyInstaller 本地安装版本](https://github.com/pyinstaller/pyinstaller) | 6.22.3，本机 `PyInstaller.archive.readers` | GPL-2.0-or-later，附引导程序例外 | 已用本机版本核验自产归档的代码对象和覆写文件。读取器接口随构建工具版本复核，不加载来历不明的归档。 |

| [Inno Setup 多语言文件](https://jrsoftware.org/ishelp/topic_languagessection.htm) 与 [消息覆盖](https://jrsoftware.org/ishelp/topic_messagessection.htm) | 6.5.0+ 本地 Default.isl 与在线文档 | Inno Setup License | 使用多个语言文件合并本地翻译，原中文语言包保持不变。新增项按本机键名、替换参数和快捷键核验。 |

## 使用边界

- FlClashMonitor 是监控与路由托管工具，不替代 FlClash 完整客户端。
- 不复制 GPL 代码到本项目；仅记录公开功能思路与 API 语义。
- 不采纳 README 中的机场推广、账号池、token 托管或风控规避内容。
- 新增参考必须追加行：来源、SHA/版本、许可、日期、借鉴点、采纳/驳回原因。

## 2026-12-13 · v3.3.0 首页与出口观察

| 参考资料 | 版本或定位 | 本项目的取舍 |
| --- | --- | --- |
| [ClaudeYes 首页](https://claudeyes.com/) 与 [演示样式](https://claudeyes.com/_astro/background-service.D-QiqtD_.css) | CSS SHA-256 `1402c9ee8a7a5c9df7a7a8e3f13d7960972f3675485af581c7f6a5386cfa4a24`，检索 `.cy-hero`、`.cy-switch`、`.cy-strip`、`.cy-cards`、`.cy-env` | 对照公开页面的状态层级、浅灰底色、三栏布局及收起展开。用 Tk 自绘，按钮改为全局暂停自动切换，服务入口显示六路分流。未引入第三方 HTML、CSS、脚本、图标或商标 |
| [官方演示视频](https://static.claudeyes.com/video/claudeyes-intro-20261116-1080.mp4) | SHA-256 `03e299f523f3230205c81cab180ab035869603746b0a043c94c7a5356d716b06`。重点画面在 43、52、62 秒 | 参考首页、线路和故障提示。上游为演示，不能据此验证真实业务连通或账号状态。原短视频未能读取，用户提供的截图出现 NOBAN，品牌更名未证实 |
| [Windows 下载](https://claudeyes.com/download) · [安装说明](https://claudeyes.com/docs/install-windows) | 1.0.2.91，Spelve Technology Limited，Authenticode 验签通过。安装包 SHA-256 `1e803ed6ea1e1326d9dc12c0682fd862bddb06552d83845ed1876b58ee0a50aa` | 经本地文件清单及资源名核对，Windows 客户端为编译产物，未找到公开的原生客户端源码和复用许可。未安装运行客户端，项目及发布包均不包含安装包、专有代码或媒体 |
| [FlClash v0.9.5 profiles 表](https://github.com/concord-net/FlClash/blob/v0.9.5/lib/database/profiles.dart) 和 [字段模型](https://github.com/concord-net/FlClash/blob/v0.9.5/lib/models/profile.dart) | GPL-3.0。文件 blob 分别为 `448a0f621639cc115233b7aa5d447728cd5616b3`、`d8fe988c240156f8d05c3c74e701ea8b21f2a929` | 核对当前订阅 `subscription_info` 的字节计数与到期秒数。只查询该列，未知或不匹配时不推断用量与周期，未移植 Dart 实现 |

Windows 动画偏好读取按 [Microsoft SystemParametersInfoW](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-systemparametersinfow) 的 SPI_GETCLIENTAREAANIMATION 定义使用 Win32 BOOL 接收结果。无须调用命令行探测系统版本。

后续调整先查本表。官网演示可检索 `data-cy` 定位状态变化，网站更新后资源路径和摘要可能变化。参考展示仅用于交互设计，不提供账号承诺，不修改地区、时区或浏览器设置。

## 2026-12-13 · v3.3.0 在线更新

- [GitHub REST API 限额](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api) 说明匿名请求按出口 IP 计数。读取响应中的剩余额度和恢复时间。启动检查只取公开版本号，手动检查在限额期间直接读取官方发布页。
- [GitHub Release 资产元数据](https://docs.github.com/en/rest/releases/assets) 和 [本项目 v3.2.2 发布页](https://github.com/backspace37564-oss/FlClashMonitor/releases/tag/v3.2.2) 用于核对文件、版本与摘要。发布页的列表结构可能变化，缺少对应 SHA-256 时终止自动安装。界面提供单独的打开发布页按钮。客户端不读取浏览器登录态、Git 凭证或用户令牌。

## 2026-12-13 · v3.3.1 可选 GitHub CLI 授权

- [gh api](https://cli.github.com/manual/gh_api)、[环境变量](https://cli.github.com/manual/gh_help_environment) 与 [gh auth login](https://cli.github.com/manual/gh_auth_login) 用于核实固定主机的只读查询、禁用交互提示和手动浏览器授权。程序只调用本机已安装的 CLI 查询账号额度及发布信息，不随安装包分发 CLI。
- [GitHub REST 额度查询](https://docs.github.com/en/rest/rate-limit/rate-limit) 与[请求限额](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api) 用于核实核心请求计数、响应头与重置时间。下载阶段独立校验仓库、标签、安装方式和文件摘要，不向下载地址附带登录凭据。

## 2026-12-13 · v3.3.2 旧双出站兼容与连接核对

- 复核项目历史脚本 `d6f21d8`、`add5fe6`、`72161b6`、`2def61f`、`43071c2`、`454e3ed`、`df0dd02` 和早期双端口模板。只按规范换行后的完整内容摘要识别，保留原脚本用于回退。用匿名节点重建两端口、无子规则的失败场景，验证迁移与重复应用。
- [Mihomo 自定义入站](https://wiki.metacubex.one/config/inbound/listeners/)与 [v1.19.33 官方发行版](https://github.com/MetaCubeX/mihomo/releases/tag/v1.19.33)用于独立配置解析与回环请求测试。测试覆盖混合端口、四个入口、国内直连与国际组兜底。未将核心打入监控器。
- [Mihomo 连接接口](https://github.com/MetaCubeX/mihomo/blob/v1.19.33/hub/route/connections.go)与[连接结构](https://github.com/MetaCubeX/mihomo/blob/v1.19.33/tunnel/statistic/tracker.go)用于核对本机单次快照的域名、路径字段。仅统计可识别的路径，未接入持续监听或关闭连接的操作。
- [FlClash v0.9.3 配置合并](https://github.com/concord-net/FlClash/blob/v0.9.3/lib/common/task.dart)用于核对客户端对进程模式和监听器的处理。以运行配置为准，不改动 TUN、系统代理或安全模式。

## 2026-12-13 · v3.4.0 界面与交互

- 核对 v3.3.2 本地基线与本项目的 `overview.py`、`ui_kit.py`、`route_insights.py`。以用户提出的苹果式留白与柔和配色为设计方向，沿用项目本身的导航与六路语义。图标、背景、圆角与趋势线由 `surface_art.py` 程序生成，复用已有 Pillow 依赖。没有引入第三方 UI 源码、字体或图片。
- `verify.py` 的 WindowLayoutTest 覆盖轮廓采样、文字对比、趋势断点和拉伸刷新。`test_regressions.py` 覆盖过渡中反向操作、局部刷新、窗口隐藏和主题变更、旧结果隔离及配置恢复中断。后续变更先复跑这些用例。
- 沿用上一节的 Mihomo 版本与隔离回环场景验证 HTTP、CONNECT 和实际路径计数。回环验证不涉及外部服务账号。

## 2026-12-13 · v3.4.1 订阅与图标

- 多订阅读取仅依赖本机 FlClash 当前配置标识和 profiles 表的只读快照。使用同一事务分别读取各行的用量与到期时间，按 id 关联。旧库缺少标签和排序字段时仍按 id 区分。测试使用合成记录，不在项目中保存用户订阅地址或账号。
- [OpenAI / ChatGPT](https://lobehub.com/icons/openai) 与 [Muse](https://lobehub.com/icons/muse) 来自 [Lobe Icons](https://github.com/lobehub/lobe-icons/tree/141ca93e765a089fe445164614751e507d9b27b2)，使用 [@lobehub/icons-static-png 2.13.0](https://www.npmjs.com/package/@lobehub/icons-static-png/v/2.13.0)。已核对 npm 发布包的 SHA-512 完整性。MIT 许可和版权声明随程序分发，见 [许可文本](assets/brands/LICENSE-lobe-icons.txt)。各品牌标识仍归原权利人所有。
- 按用户选择，Codex 使用包内 `light/openai.png` 的透明轮廓，前景色跟随主题文字。Muse 使用 `light/muse-color.png`，与 [Muse 官网](https://muse.ai/) 的公开产品标志核对。图标仅作线路标识，不改变规则和检测地址。使用相同的本地资源绘制首页、线路卡与趋势页，安装包核对文件内容，离线自检实际解码两个图标。

## 2026-12-13 · v3.4.1 · TUN 严格路由

- [FlClash v0.9.3 的核心依赖](https://github.com/concord-net/FlClash/blob/v0.9.3/core/go.mod#L5-L11) 将 Mihomo 指向项目内的 Clash.Meta。监控器读取 FlClash 已提供的本机控制接口，无需下载或另起一个核心。[配置合并](https://github.com/concord-net/FlClash/blob/v0.9.3/lib/common/task.dart#L209-L220) 和 [桌面端 TUN 配置](https://github.com/concord-net/FlClash/blob/v0.9.3/lib/models/clash_config.dart#L1192-L1198) 说明保存值与当前生效值可能不同。自查以运行接口为准。
- [Windows 严格路由说明](https://wiki.metacubex.one/config/inbound/tun/#strict-route)、[sing-tun v0.4.28 DNS 模式默认值](https://github.com/MetaCubeX/sing-tun/blob/v0.4.28/tun.go#L141-L148) 和 [Windows 实现](https://github.com/MetaCubeX/sing-tun/blob/v0.4.28/tun_windows.go#L362-L397) 描述自动路由下对其他网卡普通 DNS 查询的限制。虚拟机可能受影响。配置开关不能证明 Windows 过滤规则已安装或实际 DNS、浏览器加密 DNS、IPv6 和应用出口均符合预期。
- 本机只读核对 FlClash 0.9.3，`GET /version` 返回 `meta=true`、`v1.19.33`。`GET /configs` 返回 TUN 与自动路由开启，DNS 模式为空，含 53 端口通配规则，未返回严格路由字段。[对应的读回结构](https://github.com/chen08209/Clash.Meta/blob/024245dc72bc/listener/config/tun.go#L12-L33) 将 `strict-route` 定义为 `bool` 且标记 `omitempty`。只在已核对版本、结构符合且前提成立时，缺字段才推断为关。显式空值、字符串或错误类型不能作为关闭证据。
- [更新请求结构](https://github.com/chen08209/Clash.Meta/blob/024245dc72bc/hub/route/configs.go#L62-L83)、[更新逻辑](https://github.com/chen08209/Clash.Meta/blob/024245dc72bc/hub/route/configs.go#L146-L205) 和 [重建 TUN](https://github.com/chen08209/Clash.Meta/blob/024245dc72bc/listener/listener.go#L498-L532) 解释为何更改严格路由要重读当前 TUN 配置。更新体内的 `enable` 是非指针布尔量，遗漏会导致误关 TUN。仅在用户确认且重新核实 TUN 仍启用时，保留 `enable=true` 并发送选定的 `strict-route` 值。未做真实网络写入。
- 回归入口包括 `verify.FailoverTest` 的严格路由读写、`test_regressions.StrictRouteTest` 的字段边界和 `PanelIntegrationTest` 的确认、取消、读回失败与状态恢复。网络写入由隔离模拟控制器和桩接收。升级其他核心前应重新核对结构、DNS 模式和更新逻辑。

## 2026-12-13 · v3.4.1 · 国产模型直连与分区修复

- [MiniMax 国内接入指南](https://platform.minimax.cn/docs/guides/quickstart) 列出 `api.minimax.cn` 的 OpenAI 与 Anthropic 兼容路径。推荐规则只加入该 API 主机，保留用户原有的域名、自选测速项和排除项。
- [MiniMax CLI 中文文档](https://github.com/MiniMax-AI/cli/blob/main/README_CN.md) 与 [旧版对话接口](https://platform.minimaxi.com/document/%E5%AF%B9%E8%AF%9D?key=36954880539f4e2ab8b13067) 用于核对 `api.minimaxi.com`、`api.minimax.chat` 的历史接入方式。国际站 `api.minimax.io` 没有加入国产直连。上述来源只用于核实主机名，未假定旧新主机支持相同的业务功能。
- 本机只读复测中，控制器对 `https://minimax.chat/` 的延迟请求返回 HTTP 503。三个 API 主机的 `/v1/models` 路径均获得正延迟。此路径用作无密钥的连通性探针，允许 HTTP 200–499；不读取模型列表，不证明接口授权或推理可用。通过 DIRECT 指定出口的测速与运行规则核对分开显示。
- 回归入口为 `test_recovery.DomesticApiTest`、`test_recovery.RecoveryDecisionTest` 和 `test_regressions.PanelIntegrationTest` 的 `test_recovery_*`。用本地替身验证取消、等待上限、规则变化、候选过期、订阅归属与复查，不对运行中的 FlClash 执行写入。

## 2026-12-14 v3.4.2 启动地区核对

- 依据用户对「只勾选美国，启动显示英国」的反馈和确认，区分启动时回到已选地区、日常自动换点与锁定具体节点。沿用本项目既有控制器接口、规则校验和候选计算，不新增外部服务。
- 对照 v3.4.1 的普通启动和已有覆写选点保留逻辑。原有覆写处理不覆盖普通启动，关闭本组日常换点时，原有巡检也不会纠正晚到的选点。普通启动不直接写入订阅文件或数据库。
- 回归入口为 test_startup_regions.py 和 test_regressions.PanelIntegrationTest 中的启动用例。覆盖延迟加载、跨组、手动优先、限流、回读、订阅变化和已有开关的保留。未使用真实用户订阅或公网位置作为测试依据。

## 2026-12-14 v3.4.3 启动顺序与选点归属

- 复用已归档的 [FlClash v0.9.5](https://github.com/concord-net/FlClash/tree/deba70d80d2af509171f9c6465de9d14719f0399) 源码，仅核对执行顺序和结构，未复制实现。许可按该版本仓库的 GPL-3.0 记录。
- `core/config.go` 的配置应用先于 `patchSelectGroup`，`core/proxy.go` 可以再次选择已保存的节点。因此首次读取正确或调整节点列表顺序，都不足以证明最终选点。回归同步覆盖先美国后英国、分组延迟、读写中断和覆写后的新会话。
- `lib/providers/actions/proxies.dart` 与 `lib/database/profiles.dart` 展示原生客户端保存和读取选点映射的方式。启动阶段只读控制器匹配的当前订阅身份、文件版本和本组相关记录，实际节点仍以控制器回读为准。正常启动不维护第二份节点清单，不改在线数据库。
- 复查入口为 `test_startup_regions.py` 与 `test_regressions.PanelIntegrationTest`。启动时对单组授权，提交前复核，任务中断只能归还尚未发出的选点。完整覆写与仅补齐单项规则分开测试。

## 2026-12-14 v3.4.3 Google 线路图标

- [Google 官方渐变 G 原图](https://www.gstatic.com/images/branding/productlogos/googleg_gradient/v1/web-96dp/logo_googleg_gradient_color_2x_web_96dp.png) 为 192 × 192 透明 PNG。原样存入 `assets/brands/google.png`，SHA-256 为 `7b6054b2e8919bf44722eec59413da74a8fc7d16fcb827da165d0b8c8217f8e9`。仅在绘制时等比缩放，深浅色共用原色。
- 图标归 Google 所有，参见 [Google 品牌指引](https://about.google/brand-resource-center/guidance/)。仅标识 Google / Antigravity 线路，与本项目或 Lobe Icons 的开源许可分开，不表示 Google 提供或背书本软件。应用本身的图标保持不变。

## 2026-12-14 v3.5.0 应用分流

- 核对 FlClash [0.9.3](https://github.com/concord-net/FlClash/blob/be84736605527034689c95bf27828ff27d912c5e/lib/common/task.dart)、[0.9.4](https://github.com/concord-net/FlClash/blob/89791d7c11978bf9b580ba71bffcb00506a17659/lib/common/task.dart) 和 [0.9.5](https://github.com/concord-net/FlClash/blob/deba70d80d2af509171f9c6465de9d14719f0399/lib/common/task.dart) 的 `confineProviders`、`getProvidersFilePathInner` 及 `realPatchConfig.findProcessMode`。无 URL 的本地规则文件按订阅隔离，键为 `rule-providers/名称` 的 [UTF-8 MD5](https://github.com/concord-net/FlClash/blob/deba70d80d2af509171f9c6465de9d14719f0399/lib/common/string.dart)。散列用于兼容文件命名，内容完整性另用 SHA-256。
- 参考 [Mihomo 规则](https://wiki.metacubex.one/config/rules/)、[规则集](https://wiki.metacubex.one/config/rule-providers/)和 [API](https://wiki.metacubex.one/api/)。FlClash 所带内核的 [provider 接口](https://github.com/chen08209/Clash.Meta/blob/024245dc72bc92f48237f865119afe0cd53ac9e6/hub/route/provider.go)、[文件更新](https://github.com/chen08209/Clash.Meta/blob/024245dc72bc92f48237f865119afe0cd53ac9e6/component/resource/fetcher.go)与[进程匹配](https://github.com/chen08209/Clash.Meta/blob/024245dc72bc92f48237f865119afe0cd53ac9e6/rules/common/process.go)用于核对刷新确认、时间和大小写语义。每个通道在两个优先级各有一组本地规则，普通改动只刷新发生变化的组。未引入新服务或运行时依赖。
- [连接跟踪字段](https://github.com/chen08209/Clash.Meta/blob/fea29264f541cba170bb8b7dda84697aa1dbcc3b/tunnel/statistic/tracker.go)和[按编号关闭连接](https://github.com/chen08209/Clash.Meta/blob/fea29264f541cba170bb8b7dda84697aa1dbcc3b/hub/route/connections.go)用于区分单条操作和全局操作。仅允许逐条关闭已确认的本机连接。Windows 应用列表参考 [Microsoft PROCESSENTRY32W](https://learn.microsoft.com/en-us/windows/win32/api/tlhelp32/ns-tlhelp32-processentry32w) 与 [CreateToolhelp32Snapshot](https://learn.microsoft.com/en-us/windows/win32/api/tlhelp32/nf-tlhelp32-createtoolhelp32snapshot)。
- 以上两个开源项目以 GPL-3.0 发布，使用公开行为与协议作为兼容性参考，未随监控器打包内核。回归用例见 `test_app_routes.py`、`verify.py`、`test_regressions.py`。本地验证记录位于 `work/apps350/`。回环测试使用独立 Mihomo v1.19.33、合成订阅和本地 HTTP 服务。源码核对不代表逐版本运行过 FlClash 客户端。

## 2026-12-14 · v3.6.0 · 严格路由、可逆接管与分流复查

- 本轮核对了 [FlClash 0.9.3](https://github.com/concord-net/FlClash/blob/v0.9.3/build_config.yaml)、[0.9.4](https://github.com/concord-net/FlClash/blob/v0.9.4/build_config.yaml)、[0.9.5](https://github.com/concord-net/FlClash/blob/v0.9.5/build_config.yaml) 的构建版本及[链接参数](https://github.com/concord-net/FlClash/blob/v0.9.5/plugins/setup/setup_hooks/lib/src/go_builder.dart#L82-L90)。前者为 v1.19.33，后二者均为 v1.19.34。构建配置的 Git blob 前缀分别为 2d6f5ec2 和 4ee3796b。没有按相邻版本号扩展写入权限。
- 三版 [Clash.Meta 子模块](https://github.com/chen08209/Clash.Meta) 对应 024245dc72bc、5b453f80dbce、fea29264f541。对照 [TUN 结构](https://github.com/chen08209/Clash.Meta/blob/fea29264f541/listener/config/tun.go)、[协议栈序列化](https://github.com/chen08209/Clash.Meta/blob/fea29264f541/constant/tun.go)、[局部更新](https://github.com/chen08209/Clash.Meta/blob/fea29264f541/hub/route/configs.go#L146-L205)、[监听器](https://github.com/chen08209/Clash.Meta/blob/fea29264f541/listener/listener.go#L498-L532) 三份对应文件逐字节一致。SHA-256 前缀依次为 4428cefc2、c77493fdfb、3883b84b7、2677c8916。实际协议栈名含 Mips、Mixed、System、gVisor。仅更改已确认的字段，始终显式提交网卡启用状态。[启动处理](https://github.com/chen08209/Clash.Meta/blob/fea29264f541/listener/sing_tun/server.go#L145-L155) 把默认 GSO 最大值从零规范为 65536，比较未改字段时考虑这一行为。
- [Mihomo TUN 文档](https://wiki.metacubex.one/config/inbound/tun/#strict-route)、[接口说明](https://wiki.metacubex.one/api/)、[sing-tun v0.4.29](https://github.com/MetaCubeX/sing-tun/blob/v0.4.29/tun_windows.go#L362-L397) 解释自动路由、拦截模式及 Windows 普通 DNS 限制。v0.4.28、v0.4.29 的 tun.go 和 tun_windows.go 两两相同。严格路由是可选的系统级行为，状态核对只说明配置。FlClash、Clash.Meta 与 Mihomo 按各自仓库的 GPL-3.0 许可作兼容性参考，外部内核没有捆绑。
- 回环验证使用 [Mihomo v1.19.33](https://github.com/MetaCubeX/mihomo/releases/tag/v1.19.33) 和 [v1.19.34](https://github.com/MetaCubeX/mihomo/releases/tag/v1.19.34) 官方 Windows amd64 compatible 压缩包。SHA-256 分别为 7aaf636a4f2172dcd8ec34ac4f52797b059195e5afd6409508c963e545f8864d 和 cd6738d4648cc1a5f48049a1343b697ab510889d648f045c5c780fc1ab443a79。每次向独立内核提交配置前核对回环监听 PID 与自建进程一致，TUN 全程关闭。两个版本各 6 个配置、48 次局部写入和回读。真实网卡开启路径只用模拟控制器测试。复用入口为 test_network_care.py，本机实验记录在 work/care360/。

## 2026-12-14 · v3.7.0 · 按应用核验已建立的连接

- 参考 [Mihomo 本机接口说明](https://wiki.metacubex.one/api/) 和 FlClash 0.9.5 对应核心的 [connections 路由](https://github.com/chen08209/Clash.Meta/blob/fea29264f541cba170bb8b7dda84697aa1dbcc3b/hub/route/connections.go)。核验短时读取连接快照。只有用户另行确认时，才会对仍符合条件的旧连接逐条请求断开。未使用全局清理接口。
- 核对 [进程字段](https://github.com/chen08209/Clash.Meta/blob/fea29264f541cba170bb8b7dda84697aa1dbcc3b/constant/metadata.go#L191-L204)、[策略链](https://github.com/chen08209/Clash.Meta/blob/fea29264f541cba170bb8b7dda84697aa1dbcc3b/constant/adapters.go#L75-L93) 以及 [连接记录](https://github.com/chen08209/Clash.Meta/blob/fea29264f541cba170bb8b7dda84697aa1dbcc3b/tunnel/statistic/tracker.go)。按可核实的进程名、实际规则、入口、外层通道和连接时间综合判断。进程字段缺失或链路归属不明确时保留未知状态。多个应用可共享同一规则集，不能凭规则集名称认定一条连接属于某个进程。
- 对照 [快照实现](https://github.com/chen08209/Clash.Meta/blob/fea29264f541cba170bb8b7dda84697aa1dbcc3b/tunnel/statistic/manager.go#L95-L106)，用上一节两版独立核心验证了空闲时带流量及内存计数的 \`connections: null\`。缺字段、无效列表、重复标识仍按异常处理。以上参考用于核对接口行为，没有引入第三方核心或复制其实现，源码许可见 [Clash.Meta LICENSE](https://github.com/chen08209/Clash.Meta/blob/fea29264f541cba170bb8b7dda84697aa1dbcc3b/LICENSE)。
- 在独立临时目录关闭 TUN，仅通过回环和合成域名测试。每版核对 248 次 HTTP 路由及旧连接保留、仅断开指定连接、变更中断回滚。另对按需和总是识别各测 11 种情况。按需识别时提前命中的专用规则可能不返回进程信息。测试没有查询用户真实连接、外部服务状态、账号或真实公网出口。

## 2026-12-15 · 独立版 4.0 预览 · Windows 与 Android

- 桌面端采用 [Mihomo v1.19.34 官方 Windows 兼容版](https://github.com/MetaCubeX/mihomo/releases/tag/v1.19.34)，根据发布资产的摘要校验。安卓通用二进制实际在 Android 15 遇到读取系统应用清单的权限错误。核查 [Android 分支](https://github.com/MetaCubeX/mihomo/blob/v1.19.34/listener/sing_tun/server_android.go)、[客户端构建分支](https://github.com/MetaCubeX/mihomo/blob/v1.19.34/listener/sing_tun/server_notandroid.go) 和 [嵌入模式限制](https://github.com/MetaCubeX/mihomo/blob/v1.19.34/hub/route/patch_android.go)，改用同版本源码的 cmfa 和 with_gvisor 构建标签。
- [Android VPN 开发文档](https://developer.android.com/develop/connectivity/vpn) 与 [VpnService.Builder](https://developer.android.com/reference/android/net/VpnService.Builder) 用于确认授权、VPN 接口、应用排除和撤销。通过只传递一个描述符的本地套接字连接独立进程。应用自身从 VPN 中排除以免流量回环。未申请读取其他应用清单的权限。
- 参考 [前台服务类型](https://developer.android.com/develop/background-work/services/fgs/service-types)、[16 KB 页面适配](https://developer.android.com/guide/practices/page-sizes) 和 [NDK r28c 存档](https://github.com/android/ndk/wiki/Unsupported-Downloads)。三种架构的两个 ELF 装载段均校验了 16 KB 对齐。仅在 x86_64 模拟器上执行了实际运行测试。
- 按 [文件代理集合](https://wiki.metacubex.one/config/proxy-providers/) 使用 file 类型读取订阅节点，应用维护控制器、监听端口和分流。Windows 与 Android 都校验候选订阅后再切换索引。构建与测试入口见 [独立版说明](standalone/README.md)。

### 预发布复查

- 按 [Android VpnService.Builder.allowFamily 官方说明](https://developer.android.com/reference/android/net/VpnService.Builder#allowFamily(int)) 核查未配置地址族的行为。应用未配置 IPv6 地址、路由或 DNS，也未调用 allowFamily 放行 IPv6。Android 15 隔离模拟器报告 VPN 路由 `::/0 unreachable`。此记录只覆盖该模拟器被 VPN 接管的应用，不代表所有设备都已实测。手机客户端和内核自身按设计排除在 VPN 外。
- 安卓仪器测试增加授权被拒、工作线程阻塞时断连、订阅使用中禁止切换或删除、许可资源可读、断线原因显示优先级。Windows 回归增加守护进程就绪握手、旧会话失效、进程退出、异常残留及第三方代理接管。在回环测试中使用临时进程和模拟注册表，保留本机网络状态。

## 2026-12-18 · v4.1 Android 独立端与正式入口

- 复用上节已核对的 [Mihomo v1.19.34](https://github.com/MetaCubeX/mihomo/releases/tag/v1.19.34)、`cmfa,with_gvisor` Android 构建和 [Android VpnService](https://developer.android.com/develop/connectivity/vpn) 边界；本轮没有新增第三方依赖、内核二进制或外部服务。
- 本机实核 Mihomo v1.19.34 文件 `proxy-providers` 会把节点列在策略组 `all`/`now` 和 `/providers/proxies`，但不出现在 `/proxies` 顶层。独立模式通过 `standalone.engine.LocalController` 补全快照，并过滤 `DIRECT/REJECT/COMPATIBLE/PASS` 等非节点项；经典模式仍使用原 `Controller`。
- 独立模式无自带 DNS 配置时，采用 FlClash v0.9.5 `baselineDns` 的同类基线：`enhanced-mode: fake-ip`，`nameserver` 为 `doh.pub` / `dns.alidns.com` 两个 DoH，并明确配置本地引导 DNS 与微软 fake-IP 豁免。首次导入订阅的自动选点只在首次连接执行，沿用现有地区与节点锁定语义，不改变已保存选点。
- 继续使用应用自带的 `assets/routes.json` 六路分流，不导入服务商脚本、规则集、控制器或 TUN 参数。Android 新增分享文本链接入口、剪贴板读取、单份/全部订阅更新、可选失联自动换点和本机自查；Windows 仅调整独立入口文案与验证，不改变数据目录或原有模式隔离。
- 验证使用 Windows 全量回归、Android 15 x86_64 隔离模拟器（VPN、DNS、切换、断连、重启与拒绝授权）和回环测试代理。未使用真实用户订阅或账号，未在 ARM 真机验证。

## 4.2 热切换验证记录

- 基线为 [FlClashMonitor 4.1.1](https://github.com/backspace37564-oss/FlClashMonitor/tree/618cbf68e7db10c451a47d0692c169434e797b4a)。Windows 与安卓共用同一设计，各自实现候选节点提供器、回读、失败回退和订阅索引提交。
- [Mihomo v1.19.34](https://github.com/MetaCubeX/mihomo/tree/v1.19.34) 沿用项目固定版本。使用文件提供器的前缀区分同名节点，验证 `/providers/proxies`、`/providers/rules`、`/group` 和 `/proxies`。切换流程不依赖重载整个配置。验证入口为 `standalone/test_live.py`。
- 安卓预览构建复用原发布包中三个 ABI 的 Mihomo 与 relay，逐文件比对。参考 [Android 构建与测试说明](standalone/README.md)，正式版本仍须使用原签名。JVM 侧联调只验证控制器协议，手机 VPN 授权、实际转发和后台保活需单独验收。
