### 多模块验证与真实部署

已确定的目标链路为：下位机主板上的 PCIe SFP 光网卡提供 10 个接口，每路经光纤接入交换机；上位机是一台运行 receiver 的普通电脑，通过交换机汇聚接收。当前下位机安装了 Intel 82599ES 双口 SFP+ 网卡，`enp175s0f0`、`enp175s0f1` 在 2026-09-03 检查时均为 1 Gb/s 全双工且 carrier up。该状态只是当前双口快照；最终交换机、上位机网口、IP/VLAN/路由和速率以网络负责人配置为准。

19 个模块的分配是：module_id 0..2 为三块 Zynq PS 端板子（`configs/ps-boards.example.conf`，每行 `module_id ssh_host ssh_user board_ip rx_ip port remote_sender_path`），3..18 为 16 路数据模拟软件（`configs/sim-16.example.conf`，每行 `module_id tx_iface rx_iface tx_ip rx_ip port tx_namespace rx_namespace`），端口统一为 19000..19018。`run_multi_host.py` 可用多个 `--config` 合并这两类模块，`--expect-modules 19` 校验总数。

配置中的地址使用文档示例网段，真实运行前必须替换。`module_id` 和 `port` 在所有配置文件中必须唯一；普通电脑通过一个网口汇聚时，多行可以重复使用 `rx_iface` 和 `rx_ip`。不用 namespace 时填写 `-`。`tx_iface`/`rx_iface` 记录物理通道映射，程序实际按 IP 绑定。

#### 1. 19 路 localhost 软件验证

```bash
cmake --build build -j2
./tools/run-multi-local-smoke.sh --frames 1000
```

结果默认写入 `/tmp/cmb-multi-local/summary.json`，每路的 stdout、stderr、逐帧 timing 和 capture 文件分开保存。默认配置是 19 路（`configs/modules-19.localhost.conf`）。该测试验证 19 个独立 TCP 会话、模块身份校验和并行落盘，不等价于真实光纤链路验收。

要连同源数据生成、逐比特比对和测试记录一起演练，用一条命令：

```bash
./tools/run-multi-host.sh --role run --config configs/modules-19.localhost.conf --expect-modules 19 \
    --frames 1000 --generate --source-dir /tmp/cmb-src --output /tmp/cmb-run
```

结果在 `/tmp/cmb-run/report.md` 和 `report.csv`。

#### 2. 当前双口单机光回环

```bash
sudo ./tools/run-optical-loopback.sh --preset 1000
```

该脚本会创建临时 network namespace、配置指定的两张光口并记录 NIC counters，适合当前双口硬件回归。它会修改测试接口的网络配置，应只在确认接口可被测试占用时运行。

#### 3. 真实 19 路启动（Zynq 板 + 模拟软件）

先由网络负责人完成接口地址、交换机、VLAN、路由或 namespace 配置，再把现场值写入两个配置文件。板子的 `sender` 需要先交叉编译并部署（见 README“PS 端板子部署”）。用 `check` 确认三块板子和本机可执行文件都就绪：

```bash
./tools/run-multi-host.sh --role check --expect-modules 19
```

三台机器分工运行（`--generate` 让发送端在线生成数据，不需要源文件；把 `--frames` 改成 8640000 即 12 小时）：

```bash
C="--expect-modules 19 --frames 1000 --rate-hz 200 --generate"
./tools/run-multi-host.sh --role prepare  $C --source-dir <源数据目录>                     # 上位机
./tools/run-multi-host.sh --role receiver $C --output <输出目录>                           # 上位机，先启动
./tools/run-multi-host.sh --role sender   $C --only sim    --output <输出目录>             # 运行 16 路模拟的下位机
./tools/run-multi-host.sh --role sender   $C --only boards --output <输出目录>             # 能 ssh 到板子的机器
./tools/run-multi-host.sh --role report   $C --source-dir <源数据目录> --output <输出目录>  # 上位机
```

可先使用 `--dry-run` 只校验并打印 19 路命令。每个角色默认写入 `/tmp/cmb-multi-host/<role>/`。receiver 每路绑定配置中的 `rx_ip:port`；模拟路 sender 使用 `--bind-host <tx_ip>` 绑定对应源地址后连接 `rx_ip:port`，板子路通过 ssh 在板子上启动 sender。脚本不创建或修改接口、IP、VLAN、路由、namespace 或交换机配置。

`report` 逐路比对源数据与 receiver 落盘并给出帧速率、丢帧率、误码率；`--only sim` / `--only boards` 分别写 `report-sim.*` 和 `report-boards.*`，对应测试大纲中的两张表。

发送主机的接口如果处于同一二层或重叠网段，绑定源 IP 仍不足以消除路由和 ARP 歧义，需要网络负责人配置独立子网、VLAN、策略路由或预建 network namespace。两端 `module_id` 必须一致，receiver 会拒绝模块身份不匹配的帧。
