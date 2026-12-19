# 节点监控 4.2.0 预览交接

基于 v4.1.1（`618cbf68e7db`）。两种 Windows 模式仍共用一个可执行文件。Windows 与 Android 各自管理独立代理订阅，未改变原版的更新渠道。

## 实现位置

- Windows 的在线分流、候选节点、回退和界面分别见 `standalone/live.py`、`standalone/backend.py`、`standalone/desktop.py`。先核对五个策略组都已加载，再确认选点，最后提交订阅索引。切换期间不重载整份配置。
- 两种 Windows 模式的地区选点和共享测速见 `recovery.py`、`main.py`、`monitor.py`。已有测速只参与展示，自动切换仍须使用新鲜检测结果。新版更新节点列表后会淘汰旧样本。
- Android 的 `LiveNodes.java` 负责备用节点、各组确认和回退。订阅目录与 VPN 由 `Profiles.java`、`Tunnel.java` 管理。预览包使用独立包名，使用方法见 [独立代理与安卓](standalone/README.md)。

## 2026-12-19 验证记录

- Windows 隔离虚拟机中，`python -m unittest discover -v` 通过 612 项，`python verify.py -v` 通过 756 项。两套覆盖范围有重叠。打包程序的 `--offline-check` 和 `--independent-check` 均返回 0。
- 同一份真实订阅的隔离副本连续启动 15 次，核对五组成员及原有选择。通过本机端口切至另一份副本再切回，三次 HTTPS 均返回 204，切回后五组选择一致。另用两个本地代理验证同名节点切换、旧 TCP 连接保留、独立应用规则、并发改选及回退。没有改动真实系统代理或 TUN。
- Windows 窗口实际启动并检查了工作区和控件树，界面截图受 DPI 错误限制。Android 三个 ABI 的 APK 已构建并验证签名，Java 切换代码在 JVM 上连接真实内核，验证了双向切换与提交失败回退。
- 尚需在隔离 Android 设备上实际验证 VPN 授权、前台通知、转发、后台恢复和撤销。仪器测试会重建测试实例的订阅目录，只能在一次性测试环境内使用。正式升级需沿用原安卓签名。不要把预览包发布为正式更新。
