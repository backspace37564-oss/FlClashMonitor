# 参考项目与来源记录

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
