# Windows v5.1.0 · 星轨首页本地候选 · 2026-12-30

基于 v5.0.1（a618a4cd0613），隔离工作树 `work/orbit-ui-510`，分支 `codex/orbit-ui-510`。本轮没有安装、推送或发布，没有修改主机代理、FlClash 或真实订阅。Android 未变。安装版和便携版及 SHA256SUMS 在本工作树的 `release/`。

- 两种模式保留原有的启动页和业务数据。Ctrl+1 进入首页，Ctrl+, 打开设置。「外观 → 首页样式」可单独切换经典和星轨，「使用星轨与卡片布局」需要确认，并同时修改启动页、布局、强调色和流量图。没有默认启用流量采样。
- `overview.py` 负责共享首页和刷新，`orbit_home.py` 负责星轨布局和交互，`orbit_art.py` 和 `orbit_chart.py` 负责本地图形，`orbit_picker.py` 只在确认时走原手动选点路径。选择变化、组锁、订阅来源变化会重新核对。独立导入沿用 `standalone/desktop.py` 的原入口。详见 `REFERENCES.md`。
- 复查时修正了开关动画反向后的图层引用、隐藏再显示卡片时的重绘、窗口重排后的导航指示条和首次导入卡片的显示条件。回归覆盖四档缩放、两种首页、暗亮主题、快速反向与减弱动效。
- 当次 Windows 无窗口测试通过 2,297 项，隔离 Tk 通过 361 项，两组逐个用例去重。剩余 75 项依赖 Windows 客户端或端口环境。打包核对 84 个产品模块、脚本、图标、地球底图、核心及两种成品版本，便携版 `--offline-check` 返回 0。详见同工作树的 `work/orbit/验收记录.md` 和 `work/orbit/星轨图览.md`，证据和成品不入库。
- 交接时 QuietDesk 客机未就绪。正式发布前应在客机测试现有安装升级、真实订阅导入、选点回读、监控恢复、独立连接、系统代理与 TUN 恢复，以及小窗口下的原生缩放和托盘恢复。不可把离屏演示或纯逻辑测试视作这些流程的通过记录。

# Windows v5.0.1 全站 5× 抗锯齿渲染、运行日志版式与高质感丝滑动效 · 2026-12-30

- **隔离开发与红线**：基于 `v5.0.0`（`1d860979c`）在独立工作树 `work/v5-overhaul`（分支 `feat/v5-overhaul`）完成全量设计、落盘、视觉复审与发布打包。受保护资产 `FlClashMonitor.spec`、`installer/ChineseSimplified.isl`、`requirements.txt` 保持零改动。
- **核心改进（MiniMax M4 审美共研 + GPT-6.3-Astra 工程审计/落地 + DeepSeek V4.1 1214 跨家族审查）**：
  - **5× 抗锯齿统一管线**：彻底删除生产代码中的 1-bit 锯齿 `_vector_panel` / `_rounded_path`（Tk `create_polygon`），将全站 14 处圆角与原生圆头绘制全面迁至 5× Lanczos `surface_art.round_rect`；建立 `_ImagePool` + 控件私有单槽 `_live_slots`（原地 `PhotoImage.paste()`）+ 非缓存动态角块路径，严守不透明预合成 hex 规则，保持 200 帧零逐帧 `PhotoImage` 构造与 1,000 帧零 `_ImagePool` 膨胀。
  - **运行日志页无缝贯通分割线与纤细隐身滚动条**：为全站纵向/横向滚动条同时设置 `arrowsize=8, width=8`（48 组样式实测请求宽度全为 8px），禁用态映射为与轨道同色彻底隐身且零列宽跳动，活跃/悬停/拖拽态全部 ≥ 3.0:1 对比度；为 `CardFrame` 增加 `table_inset` 圆角安全内缩并新增无框 `Card.Treeview` / `Tight.Card.Treeview`，重构运行日志页使 1px 分割线左右 `0px` 缺口贯通卡片内边框、右上与右下按钮 `0px` 右缘对齐，并同步推广到策略组节点表、全部节点、应用分流与自查详情页。
  - **高质感可感知交互动效与生命周期加固**：升级 `MotionClock` 为单调时钟绝对帧截止时间调度（真 60fps）；修复初始化期首次 `<Map>` 重入竞态、Toast 恢复丢进度条、`ToastManager._scale` 初始化（DeepSeek P1）、`NavRail.apply_theme` 指示条刷新（DeepSeek P2）、Windows `<Map>` `event.width == '??'` 与 `PillButton` 销毁期竞态；升级侧栏 5× AA 弹性胶囊、`PageGlint` 3px 360ms 切页流光、`SegmentedControl` 浅色凹槽与双插值弹性滑移、`PillButton` 1px 按压微沉与 245ms 5× AA 确认勾选“一笔画出”、`ToggleSwitch` 按压轴向弹性拉伸、`ActionToast` 圆角弹簧上浮与 60fps 悬停暂停倒计时、以及 280ms 圆角内 5× AA 节点确认光扫。
- **全量自动化与正式成品验证**：
  - 真实 Windows 本机预览试跑获用户确认；离屏 3× 放大像素特写与 5 帧动效连拍人工目检通过。
  - 18 套 UI/动效/桌面/独立模式专项套件 323/323 通过，`verify.py` 840/840 通过，`agent-harness.cmd verify` 返回 `overall: PASS`，4 套安装器与急救契约测试（含真实 Inno Setup 6 `ISCC.exe`）22/22 全部通过。
  - 正式打包产物验证：PyInstaller 6.22.3 + Inno Setup 6 构建 `FlClashMonitor-Setup-v5.0.1.exe`（59,194,599 B，SHA-256 `4c3ffd96e9c8fdf13423ba71a15da701304eea2dc51abe0db8f75025ce594be1`）与 `FlClashMonitor-Portable-v5.0.1.exe`（57,477,442 B，SHA-256 `df6d5cd1df03928ed9010f6ab1db5ba72f567114f75dc219037e48e4089f6cb4`），经 `installer/verify_bundle.py --release-version 5.0.1` 核验 79 个编译模块、PE 版本号 `5.0.1.0` 与 `SHA256SUMS` 一致，便携版隔离运行 `--offline-check` 与 `--independent-check` 均返回 `0`。

# Windows v5.0.0 深度架构加固、Motion 2.0 动效与操作流重构 · 2026-12-29

- **隔离开发与红线**：基于 v4.6.2（`f0c477cc4`）在独立工作树 `work/v5-overhaul`（分支 `feat/v5-overhaul`）完成全量设计与分阶段落地。未触碰根目录运行态 `dist/`、本机运行中进程、真实 `%APPDATA%\FlClashMonitor` / `%LOCALAPPDATA%\RouteWatch`、Windows 系统代理/TUN 或 GitHub 远端。受保护资产 `FlClashMonitor.spec`、`installer/ChineseSimplified.isl`、`requirements.txt` 保持零改动。
- **逻辑架构与并发状态机加固（Phases 1 / 2A / 2B + 5A）**：
  - 经典模式与核心：统一配置锁与短冲突退避，闭合大订阅快照异常回滚、缺失来源证据/跨 File 版本样本误触发换点、首次摘要确认同配置误触发 `_session_revision` 刷新、跨线程误触 Tk 反馈存储等问题。
  - 独立模式与诊断：加固 WinINet 租约与接管状态机、修正失去内核归属时 TUN `PATCH` 结构化错误顺序、`FileDispositionInfo` 1 字节规范安全清理、`PrivateCore` 检验绑定下的出口地区识别通路、订阅目录删除回退经 `self.read()` 统一校验、`SelectionOperation` 增量保留与首次初始化分界、网络急救 180s 龄期撤权与环境版本隔离、更新护栏单调批次 CAS 与退役批次防重放。
  - 明确暂缓项：高风险的 TUN 提权双进程 Commit 协议重写（B10）与热切换清空预留槽位重载重写（B18）保持既有稳定协议，留待具备隔离 Windows 管理员客机实测条件时再评估。
- **Motion 2.0 动效引擎、双主题审美与操作逻辑（Phases 3 / 4A / 4B + 5A）**：
  - 引入统一 60fps `MotionClock` 与三层零缓存膨胀渲染，覆盖侧栏弹簧滑块、按钮回执、五态控制器回读确认光环（`SwitchFeedbackStore`）、非阻断堆叠 Toast、状态微脉冲；100% 尊重减少动态效果，`<Unmap>` 隐藏窗口时实现视觉定时器零空转。
  - 完成浅色/深色双主题 × 4 强调色全 96 组配色对比度离屏审计（最低对比度 6.09:1，高于 4.67:1 门槛），并结合离屏高分预览板复审优化深色模式开关关闭态对比度。
  - 统一 `ActionState` 资格校验，落地订阅与全部节点底栏固定确认条、差异草稿预览、紧凑持久化编号（`#后缀` 冲突展开）、双模式 `Esc` 分层收起栈与 `1024×720@125%` 短窗口布局适配。
- **逐阶段独立检验与全量自动化证据**：
  - 全部 4 路审计/蓝图、6 轮代码落地阶段（Phase 1/2A/2B/3/4A/4B）与 Phase 5A 回归补强均经过跨家族独立对抗式审查（DeepSeek / Doubao）并闭合全部确认 P0/P1。
  - 全仓 122 个测试模块逐模块隔离实跑 100% 通过（根目录 89 模块 1,990 项 + `standalone/` 32 模块 500 项 + `installer.test_bundle_contract` 6 项 = 共 2,496 项，含 8 套新增 v5.0 专项回归）；独立隔离 `verify.py` 840/840 通过；4 套安装器与急救契约测试（`test_network_rescue`、`test_upgrade_wait`、`test_bundle_contract`、`test_setup_flow`，含真实 Inno Setup 6 `ISCC.exe` 占用等待测试）22/22 全部通过。
  - 正式打包产物验证：PyInstaller 6.22.3 + Inno Setup 6 构建 `FlClashMonitor-Setup-v5.0.0.exe`（SHA-256 `10adcc06d15c3d3aadc19d268b49b1d11ee3ae4f00cd29d05eba50aae7e8ab39`）与 `FlClashMonitor-Portable-v5.0.0.exe`（SHA-256 `e1acde1a1d6f982200ec8b9feb84d2adfc0448e70668a8723f450abda98d78f3`），经 `installer/verify_bundle.py --release-version 5.0.0` 核验全部 79 个编译产品模块、脚本、服务图标、固定版本 Mihomo 内核、PE 版本号与 `SHA256SUMS` 一致且无用户数据文件；便携版 EXE 在隔离临时目录运行 `--offline-check` 与 `--independent-check` 均返回退出码 `0`。
- **未覆盖边界与实机复核清单**：
  - 安装版与便携版为未做 Authenticode 签名的 Windows x64 成品；真实桌面 60fps 视觉主观观感、FlClash 托盘退出/重启闭环及真实 UAC 管理员 TUN 交接仍建议在隔离 Windows 环境实测复核，具体核验步骤见 `WINDOWS_RELIABILITY.md`。

# Windows v4.6.2 本地候选版 · 2026-12-28 UTC

- 从 v4.6.1 正式版本 9d27116 派生 codex/hot-switch-462。用户确认复现位置是监控模式的附加订阅，要求应用或还原分流、更新附加来源后自动退出 FlClash、重新启动代理和恢复监控。保留原主工程、主机正在使用的客户端和个人数据，未发布此候选版。
- 订阅标识以外再核对附加来源、实际节点和选点。来源更新时隔离旧进度、延迟、错误、排队选点和恢复建议。正常刷新、真实限流和暂停状态各自保留。测速中断先读最新列表，只读复测受影响的组。自动和手动写入前重新核验已经取得的文件信息。
- 应用附加订阅后留在原页。应用、还原和「重启并重连」共用退出和启动检查。正常退出前核实程序、PID、窗口和托盘菜单，等待释放端口和锁。配置变更只在拿到锁后写入。取消或保存失败时尝试恢复已退出的客户端。原配置还原后按普通代理核验，附加订阅按各自 ID、载入数量和实际可见节点核验。
- Windows 回归去重后 2,531 项，2,154 项通过，377 项因环境限制跳过。71 项专项测试全部通过，包括临时 SQLite、Windows 文件锁、真实回环 HTTP 和监听进程核对。临时库更换附加订阅时模拟首次超时，确认只触发一次退出和启动，随后读到 10 个测试节点。真实进程退出、托盘点击与代理恢复仍待虚拟机验证。QuietDesk 的客机连接返回 power_unconfirmed，没有切换到主机测试。
- 安装版和便携版均为本地未签名候选包。打包校验核对了 79 个模块、内核、规则、服务图标、版本和校验和。详细结果保存在本地 work/hot-qa/验收记录.md，隔离客户端下一轮核验方法见 WINDOWS_RELIABILITY.md。发布前先在虚拟机实际验证 v0.9.3 关闭到托盘、自动运行关闭、TUN 服务和还原原规则流程。

# Windows v4.6.1 交互复核 · 2026-12-28

- 在 `codex/usage-reliability-461` 的 `51a5446` 上继续开发，沿用尚未发布的 4.6.1。在虚拟机内运行产品和代理核心。未启动主机上的受测应用、重启 FlClash、切换主机代理或导入个人订阅。
- 监控模式会列出只保存在本机和无日期的订阅。从「全部节点」定位来源会将卡片滚动到可视区域。草稿按主订阅隔离，暂时不能读取的项目保留在本次会话。卡片和下拉框立即标明待加入、待移除和常驻变动，不把待应用的数量计入已载入。
- 独立模式调整了首页、订阅、设置及本地自查的主操作。仅本机端口按主动选择、监听、所有权及其他接管状态核验。暂停自动换点时，用户手动切主订阅或恢复组合遇到旧节点缺失，可只确认本次选点。新组合先校验，失败保持原连接与原勾选。总暂停、具体锁定、地区、来源和冷却仍然保留。
- 「策略与地区」「应用分流」「国产测速」在同一位置展开和收起。900 像素宽时六张通道卡片分两行，「其他流量」分行标注当前与待应用目标。两次同坐标开合实测保留原地区。六份订阅可翻页，按 Esc 回到主配置的预览，勾选保留。
- 长错误集中到「运行日志」，选中一条后保留详情，支持原文复制、跟随最新和 Esc。窄窗、浅深主题、滚动定位、减少动画、详情自适应和错误后反馈已复核。功能入口与用法详见 `WINDOWS_RELIABILITY.md` 顶部。
- 验收使用来宾临时目录、三份测试订阅、真实窗口与回环代理服务。主回归 2,236 项，来宾 2,232 项通过，另 4 项因来宾无法创建符号链接在独立临时目录补测通过。`verify.py` 832 项和安装与急救相关 15 项另过，结果有重叠。手动切换保留了旧 TCP 会话，切换后建立的新会话采用新来源。未模拟管理员授权，未用第三方账号或公网服务做可用性认证。
- 便携版和安装包内程序逐字节一致。来宾实测同一成品的监控窗口，53 → 85 → 53 是草稿与撤销。两种离线检查通过。独立模式的连接测试以源码运行。未覆盖现有安装，未发布。
- 本机复验材料在 `work/ux-461/验收记录.md` 和 `work/swarm/`。本节覆盖下方同版本的构建和测试摘要。初次集成时的真实 FlClash 切换数据保留在下节，未把本轮草稿预览当作真实加载结果。

# Windows v4.6.1 常驻订阅与补载 · 2026-12-28

- 工作分支 `codex/usage-reliability-461` 从 `574223a` 分出。保留监控与独立两种模式，未替换主机程序，未操作主机网络。
- 本轮处理已勾选的附加订阅加载为零，补上常驻订阅、主备来源显示、切主后的任务隔离和冷却期间的手动切主。自动选点继续尊重手动选择、锁定和暂停。
- 官方 FlClash 0.9.6 在隔离 Windows 来宾上完成 26 → 27 迁移。运行配置可同时留空控制器地址与密钥。用三份临时本地配置重现五组均只有 53 个节点，补载后各为 85。通过客户端配置页切换第二份、常驻本身、第一份，各为 32、10、85。真客户端、真控制器，节点为回环测试数据。
- 官方 FlClash 0.9.7 实测主配置切换为 85 → 32 → 10 → 85。常驻本身当主配置时四个专用端口和分流核验正常，切换和还原混合端口后仍能读取。取消常驻只保留原有单独勾选，三份来源分别为 75、22 和 10。来宾原目录和协议注册已还原。
- 独立模式在来宾里对一份已授权的订阅副本重连两次，核对五组已选节点和一条真实 HTTPS 地区探测，未接管系统代理。回环验收另用合成的本地订阅检查物理转发。第三方账号登录、管理员 TUN、校园网掉线不在本次验证范围。
- 交叉复查增加了还原目标核验、文件替换后失败的回滚、跨主订阅的地区和质量隔离、连续临时单用及附加来源只读自查。同步使用导入节点摘要，提交前仍核对原文件。Windows 文件属性和应用版本统一。
- 测试发现 2,201 项，来宾通过 2,197 项。来宾不能创建符号链接的 4 项在独立临时目录通过。来宾原始 15 个文件和 4 个协议注册值已核对。详见 `WINDOWS_RELIABILITY.md` 和本地 `work/swarm/验收记录.md`。
- `verify.py` 828 项通过，与前述有交集。安装和急救相关 15 项、单独的安装占用测试 6 项通过。真实安装版未覆盖主机，未开启管理员 TUN。便携版和安装包同一主程序在来宾运行 `--offline-check`、`--independent-check`，均返回 0。包内 77 个产品模块与源码核对一致。
- 本地 `release/` 有 Windows x64 安装包、便携版和 SHA256 清单。未推送、未打标签、未替换主机安装。下一步如需发布，应先核对远端版本、当前提交与本地清单。来宾临时测试目录已清除。主机本轮构建中间文件仍在忽略目录 `build/` 和 `work/`，本地删除未获自动审批。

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
