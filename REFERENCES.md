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
