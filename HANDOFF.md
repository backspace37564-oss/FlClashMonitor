# Windows v4.5.0 · 2026-12-26 发布记录

- 基于 `v4.4.1`（`a37efc3`）合并 12 月 23–26 日全量改进：分层策略组 59 节点展开与地区筛选、同机 SSH 备用、`quality_feedback.py` 运行日志、`HIT-WLAN` DNS 基线、3 份 12-25 兼容补丁（显示身份/迁移锁重试/备份偏好恢复）、Wave-4 独立模式 27 模块深度加固（`test_430_wave4_standalone_deep.py` 80 项）及 Android 全 14 Java + `bridge/relay.c` 并发安全加固（Claude Opus 5.5 终审 `APPROVE`）。
- 本次 GitHub Release 签发 Windows x64 安装版（`FlClashMonitor-Setup-v4.5.0.exe`）、便携版（`FlClashMonitor-Portable-v4.5.0.exe`）与 `FlClashMonitor-v4.5.0-SHA256SUMS.txt`（未做 Authenticode 签名）；Android 端仅合入源码并完成 JVM/D8/并发压测，尚未真机签名发布。保留既有 `installer/app.ico` 与 `installer/local430.ps1` 不纳入提交。

## 分层策略组地区栏补修（已合入 v4.5.0）

- 桌面便携版实测为 v4.4.1，三个父组各含 5 个选择器，直接成员为 0。实测拓扑脱敏回放中每组有 59 个直接归属到子组的真实节点。修复后顶层显示「线路地区」，仅筛选。点击「查看 … 个节点」进入本组节点，按所选地区展示。普通组仍使用原候选地区。
- 虚拟机真实客户端回放和手动点击验证通过，地区切换、定位、恢复、返回普通组和实测优先均已核对。全量 1,343 项通过。下文 build18 及安装器验收早于此补修，发布时须重新构建。未覆盖安装或更改用户的 FlClash。

## 2026-12-24 自建线路与独立模式

- 主工作区为 `D:\AI-Workspace\RW-release-430`，分支 `codex/subscription-repair-431`，基线 `a37efc3`。当前改动包含 12 月 23 日成果。没有安装到主机、变更线上 VPS 或推送 GitHub。保留既有 `installer/app.ico`、`installer/local430.ps1`，不要混入本轮提交。
- 监控模式支持分层策略组，跟随子组真实选点，手动只改上层。独立模式增加按组启用的同机 SSH 备用、上次选点优先验证、启动取消和故障后的同组修复入口。热切换前后核对配置、订阅、选点和内核，旧任务不能按过时授权写入。保留已确认的自建 WireGuard 归组。
- 重点跟踪新增的 `quality_feedback.py`、`standalone/pair_policy.py`、`standalone/pair_tools.py`、`standalone/session_pairs.py`、`standalone/startup_health.py` 及对应回归测试。不提交临时脚本、打包产物及工作目录。
- [使用方法](installer/使用说明.md)与[分项证据](WINDOWS_RELIABILITY.md)已整理。虚拟机回环环境用于可控的 SSH 故障，授权订阅副本用于实际外网测试。仍未验证管理员 TUN、原校园网故障与真实双地域 VPS 故障切换，未改安卓端。
- 虚拟机 build18 全量 1,341、verify.py 826、打包契约 3、安装与升级专项 16 通过，套件重叠。EXE 核验 68 个产品模块，两个自检和 Inno 编译通过。期间发现旧控制器保护拦截地区识别，已把临时内核的选择限定到自身通道，两种控制器环境都保留回归测试。
- field17 实际订阅出现 504、批量漏报、再测 504，按测通候选恢复并成功识别实际地区。stress20 在可控回环环境分别验证原节点短时失败和持续失败。记录位于 work/vps-reliability/验收记录.md。地区实测不代表账号地区或模型可用性。

## 2026-12-23 双模式维护

- 详见 [目标、回归入口与验收边界](WINDOWS_RELIABILITY.md)。已接入独立首页连续布局、暂停和冷却状态下的多订阅选点保护、按实际来源与目标隔离测速参考、换网清理、低可达率只读复查、TUN 延迟回读归属复核。未发布，未更新主机。
- 虚拟机真实客户端两次均重连保留 5/5，WinINet 使用系统设置得到 Google 204，代理设置按原值还原。客户端实际绑定的 Google 与 Codex 测试目标不同。经典客户端连接独立测试内核，Google 19/50，其他流量仅借用 19 条，另三组没有借用。
- unittest discover 1171 项、verify.py 826 项、打包校验专项 3 项通过，套件重叠。临时 EXE 核对 64 个模块，两个命令行自检均通过。尚未实测管理员 TUN，也没有复现原校园网故障，不能由两次不同网络的测试推断根因。
- 发布前保持既有 installer/app.ico 和 installer/local430.ps1 与本轮修改分开。新模块 quality_feedback.py 需要随源码一起纳入版本控制。

## 2026-12-21 至本轮开始前的记录

- 便携升级自清理补齐 8.3 短路径规范化与重解析点校验（`update_guard.py`）：在带空格用户名（如 `HUANGK~1` 与完整长路径混用）下先校非重解析点再比对规范化路径，避免跳过旧 `flclash_upgrade_*.ps1` 与 `flclash-update-*.exe` 清理；宿主机 `test_upgrade_handoff` 7/7、核心 7 组 449/449、`verify.py` 826/826 全绿。
- 独立模式内核参数与 DNS 基线已对齐 FlClash（`standalone/engine.py`）：移除在校园网 `HIT-WLAN` 实测 TCP:443/UDP:53 超时的 `223.5.5.5`，补充 `proxy-server-nameserver`（保持零 geodata 依赖，不引入 `fallback-filter`），并启用 `ipv6: False`、`tcp-concurrent: True`、`unified-delay: True` 与 `experimental.quic-go-disable-ecn: True`。在 `HIT-WLAN` 下绕开 FlClash TUN 绑定物理 `WLAN` 接口（不接管系统代理/TUN）实测：(1) 12 个主力可用节点 A/B 对照由 11/12（1 项 6500ms 超时、566–3312ms）改善至 12/12（78–437ms）；(2) 直接调用修后 `Core.configure(probe=False)` 生成的 `config.yaml` 实测已保存 52 节点，由旧配置 `17.2s、18/52（5 超时）` 提升至 `15.4s、22/52（仅 1 超时，TUIC 15/28、VLESS 7/22，前 10 可用 79–131ms）`。注意：启用 `unified-delay` 后延迟口径为二次 RTT，与旧版含冷握手数值不可直接横向比较；纯 DoH 无 `fallback-filter` 在全部 DoH 被阻断时会导致运行内核域名测速整体判失败；开启系统代理/独立 TUN 后的主机实机接管仍待实测。见 `standalone/test_independent.py`、`standalone/test_live.py` 与 `work/independent-20261221/排查记录.md`。
- 独立模式可在「运行日志」回看最近 64 条脱敏摘要。quality_feedback.py 只持久化固定事件、时间、开关状态与计数，不保存原始日志。按目标分批汇总，只有同批同成员同结果才合并展示。完整评估全失败时显示可达数，并通过原有网络急救队列尝试只读复查。见 test_quality_feedback.py。
- 多订阅时的极低可达率已补充 12-20/12-21 `HIT-WLAN` 跨日排查与零侵入 A/B 实测，内核参数与 DNS 引导短板已在工作区修复；仍需在 `HIT-WLAN` 下实测真实开启系统代理/独立 TUN 接管以排除接管阶段残留问题。

- 独立模式切换接管遇到回执丢失时先读同一内核。仅在转入 TUN 且系统代理还原中断时，允许撤回本次已确认的写入。须核对加密备份、当前注册表、外部 TUN、交接记录和内核归属。退出或断开不重新启用代理。见 test_capture_switch.py。
- 手动复测区分当前节点和候选，跨目标对照继续仅用于诊断。standalone/test_live.py 通过本地代理验证失败、成功、再失败三个请求的实际路径，test_quality_batches.py 检查复测标签与缓存替换。
- GitHub 手动检查走备用发布页时，按分钟更新请求地址，启动检查和限流等待保持原样。便携版将旧文件恢复后启动失败单独记录为 rollback-launch-failed。
- 2026-12-21 隔离 Windows 虚拟机通过 unittest discover 1116 项、verify.py 826 项、安装专项 19 项，套件有重叠。临时注册表项验证三处写入中断，原 TCP 连接均可继续传输。临时构建的两个命令行自检均返回 0。管理员 TUN、严格路由和跨网唤醒仍需独立验收。GitHub 正式包未改动。

## Windows v4.4.1 · 2026-12-21

本次 Windows 正式版合并自 v4.3.2 以来的选点恢复、订阅管理、网络急救和升级改动。两种模式沿用原设置，安卓仍为 4.2 预览版。项目操作说明见 installer/使用说明.md，外部资料见 REFERENCES.md。

- 经典模式按当前 FlClash 订阅及版本核对记忆。检查暂停手选、订阅更换和启动顺序可运行 test_recovery_identity.py 与 test_source_priority.py。
- 独立模式按来源和真实节点身份核对，只有完整参数一致、归属唯一的 WireGuard 副本才可共享测速与地区。参考 standalone/test_live.py、test_exit_regions.py 和 standalone/test_probe_copies.py。
- 网络问题可用 Ctrl+F8 核对。独立模式的接管与归还见 standalone/capture_center.py。普通权限已验证拒绝提权时保留原状态，仍需在管理员测试环境复查 TUN、严格路由和 DNS 的实际切换，并在物理设备验证跨网唤醒。
- 虚拟机使用一份授权订阅实测，验证原测速目标失败时的对照判断、五组锁定和退出后代理状态。已测试旧安装版与另一模式并行时的更新重启，保留暂停、主题和间隔。便携版验证明确失败时回退，未确认时保留备份。当前构建未签名。

## Windows v4.3.2 · 2026-12-20

独立模式使用 LocalController 做自查，避免与原始控制器视图混用。Windows TUN 检查、交互授权及退出交接见 standalone/windows_tun.py。测速增加等待预算和全失败抽查，保留原阈值和指定探测目标。虚拟机实测使用隔离测试目录，未在主机启停网络服务。

虚拟机已验证普通权限拒绝、取消授权、自查报告跨页保留、同名节点测速及授权订阅抽测。实际管理员同意后的整机 TUN 接管与主机原超时现场仍需复核。检查远端正式版和安装包时以 GitHub 最新标签与校验值为准。

## Windows v4.3.1 · 2026-12-20

以远端 v4.3.0 为基线。发布以 GitHub Releases 和对应标签为准。旧的虚拟机 4.2.0 桌面预览只作历史对照。此次没有更换用户主机快捷方式、重启 FlClash 或发布 Android 包。

- 经典与独立模式统一 Ctrl+4 入口。经典模式只控制当前配置。确认修复后重启监控器并进入独立模式，导入受支持的本机缓存，保留已有选择。虚拟机用三份配置和两个文件来源验证，实际已授权缓存另做隔离复制与文件一致性检查。
- 出口识别入口为 Ctrl+3 → 识别地区。主逻辑为 exit_regions.py、monitor.py 和 standalone/engine.py。结果仅绑定当前模式的来源版本和节点，24 小时后需重新确认。失败时不可把节点名称当成实测凭据。
- 后续修改先核对当前远端标签、程序路径和运行模式。安装包与便携包使用 installer/build_installer.ps1，勿提交真实订阅、日志、生成包或构建缓存。

## 旧版体验记录 · 2026-12-19

以 v4.2.0（17a184a7d5c7adfe1ab293e773ab0b12ea681fb7）为基线，包含前一轮多订阅改动。唯一开发现场是 QuietDesk-Windows 的 C:\Scratch\RouteWatch-618cbf68-hot\src。桌面保留 4.2.0 版本号，体验版未发布，未更新主机应用。下方各节为早期记录。

## 使用与回退

- 客体桌面 RouteWatch 下有 FlClashMonitor.exe 和 RouteWatch-4.2.0-design.apk。原桌面 EXE 副本为 C:\Scratch\RouteWatch-618cbf68-hot\multi-rollback.exe。若需回退，先断开并从托盘退出，备份现有数据后仅更换程序，切勿把原始订阅、用户目录、签名密钥或打包产物提交到 Git。
- Windows 独立模式允许多订阅勾选、预选、收藏和保存节点组合。经典模式以控制器实际加载的组与节点为准。Ctrl+3 打开全部节点，Ctrl+, 打开外观。改浏览组不换点，手测和跨组参考延迟用于显示，不参与自动选点。暂停、选点来源变化或回读不符会阻止错误提交。索引损坏提供明确恢复入口。
- Android 体验包名 io.routewatch.mobile.preview.design。一次启用一份订阅，可预选后热切换。节点页可排序、收藏、固定和改巡检间隔。自查页可改主题与启动页。用法和参考资料见 README.md、standalone/README.md 与 REFERENCES.md。

## 本轮核对

- 客体 python -m unittest discover -v 通过 791 项，python verify.py -v 整体验证通过（其中 823 项测试，范围重叠）。两个打包检查 --offline-check、--independent-check 返回 0。安装与覆盖升级均在客体真实进程验证，含旧预览升级、同版覆盖、退出交接和卸载，普通用户配置和启动项保持原值。
- FlClash 0.9.6 和独立模式分别抽测。使用两份测试来源验证同名、勾选、热切换和来源区分。实订阅隔离副本做 15 次冷启动，五组选择保留。通过仅开本机端口热切换订阅副本并切回，三次 HTTPS 204。打包 EXE 另经实际界面启动，仅开端口并请求 HTTPS 204，断开后确认内核和端口已释放。未启用 Windows 系统代理或 TUN 接管。不同缩放下的窗口测试使用应用内缩放参数。
- Android-x86 9.0-r2 隔离环境实测文件选择、导入、外观、VPN 授权、换点和断开。另用 Lab 包检查前台生命周期、延迟任务、恢复、HTTP 和 DNS 本地转发。已修正快速重启引发的前台服务超时。体验包签名已验，含 arm64-v8a、armeabi-v7a、x86_64。未在 ARM 手机、移动数据、安卓公网及厂商后台策略下验证。临时测试系统已清理。
- Windows 体验 EXE 未签名。SHA-256 为 ba97c129af9904ef556ac09a18ddae44d7dcfe8bd2199b465b6010647af94f35。体验 APK 的 SHA-256 为 b1f686e57e28edd102ad62e91be143f65c277cf7b13ea7ad0b6440ed34626f46。
- 下一步优先在 ARM 真机验证 VPN 切网、后台保活和真实订阅。若决定公开发布，先确定版本号、签名身份和升级渠道，重建并复验，避免把当前体验包覆盖到同版本正式发布。

# Windows 多订阅预览交接

基于公开版 v4.2.0（`17a184a7`）。本轮只改 Windows，未推送或改动发布通道。虚拟机工作副本为 `C:\Scratch\RouteWatch-618cbf68-hot\src`。主机旧工作树不是本轮基线。

- 经典模式补读组内提供器节点，处理服务探测、并发巡检和质量评估。私人文件保持独立，不读取私钥。 对 FlClash 重写路径导致的本地来源缺失，可在「全部节点」确认临时硬链接并刷新单一提供器。自动恢复只保存订阅、文件身份和控制器端口的摘要。
- 独立模式在加密目录保留多来源勾选与分组选择。首份仍勾选的订阅提供应用规则。连接时可热切换，短时间增加的订阅超出预留槽位时需断开后重新应用。已有连接沿用原线路。
- 两个模式增加「全部节点」与 Windows 手动代理入口。多选在独立模式进行。新页面位于原页面之后，不改变设置和连接页索引。
- 回归入口为 `verify.py -v`、`python -m unittest discover -v` 和便携版两个检查开关。虚拟机内完整运行测试后再打包，避免测试使用中的内核文件被覆盖。

# 节点监控 4.2.0 交接

基于 v4.1.1（`618cbf68e7db`）。两种 Windows 模式仍共用一个可执行文件。Windows 与 Android 各自管理独立代理订阅，未改变原版的更新渠道。

## 实现位置

- Windows 的在线分流、候选节点、回退和界面分别见 `standalone/live.py`、`standalone/backend.py`、`standalone/desktop.py`。先核对五个策略组都已加载，再确认选点，最后提交订阅索引。切换期间不重载整份配置。
- 两种 Windows 模式的地区选点和共享测速见 `recovery.py`、`main.py`、`monitor.py`。已有测速只参与展示，自动切换仍须使用新鲜检测结果。新版更新节点列表后会淘汰旧样本。
- Android 的 `LiveNodes.java` 负责备用节点、各组确认和回退。订阅目录与 VPN 由 `Profiles.java`、`Tunnel.java` 管理。预览包使用独立包名，使用方法见 [独立代理与安卓](standalone/README.md)。

## 2026-12-19 验证记录

- Windows 隔离虚拟机中，`python -m unittest discover -v` 通过 612 项，`python verify.py -v` 通过 756 项。两套覆盖范围有重叠。打包程序的 `--offline-check` 和 `--independent-check` 均返回 0。
- 同一份真实订阅的隔离副本连续启动 15 次，核对五组成员及原有选择。通过本机端口切至另一份副本再切回，三次 HTTPS 均返回 204，切回后五组选择一致。另用两个本地代理验证同名节点切换、旧 TCP 连接保留、独立应用规则、并发改选及回退。没有改动真实系统代理或 TUN。
- Windows 窗口实际启动并检查了工作区和控件树，界面截图受 DPI 错误限制。Android 三个 ABI 的 APK 已构建并验证签名，Java 切换代码在 JVM 上连接真实内核，验证了双向切换与提交失败回退。
- 尚需在隔离 Android 设备上实际验证 VPN 授权、前台通知、转发、后台恢复和撤销。仪器测试会重建测试实例的订阅目录，只能在一次性测试环境内使用。正式升级需沿用原安卓签名。安卓预览包不用于正式更新。
