# CMB 高速并行数据获取原型

用于验证 CMB 探测器数据采集链路的实验性原型。核心链路支持单模块运行、19 模块 localhost 软件模型，以及“3 块 Zynq PS 端板子 + 16 路数据模拟软件”共 19 路的分主机进程启动，用于逐步验证模块身份、帧号连续性、并发传输、分路落盘和逐比特误码统计。

已确定的目标部署拓扑为：

```text
下位机（浪潮 NP5570M5）── 4 张四口万兆光网卡 × 16 路 ──┐
3 块 T510 Zynq PS 板 ── 电转光模块 ──────────────────────┤ 万兆光纤交换机 ── 上位机（HP Z440）receiver
```

**当前部署状态（2026-12-15）**：已完成 19 路 10 分钟正式测试（120000 帧/路），0 丢帧，0 误码，结论通过。

- 上位机 HP Z440，192.168.1.10，Intel 82599ES 光网卡（`ens4f0`）
- 下位机 浪潮 NP5570M5，4 张四口万兆卡共 16 个光口（`enp27`/`enp95`/`enp134`/`enp175`），IP .203~.218
- 3 块 T510 Zynq UltraScale+ MPSoC，IP 192.168.1.102/103/104，PS 端通过电转光模块 + 多模光纤接交换机
- 万兆光纤交换机，所有设备同一二层（192.168.1.0/24），无 VLAN 隔离

> **定位**：验证原型，不是量产系统。sender 目前生成模拟数据；真实探测器数据源、PTP/硬件时间戳、故障恢复和长期运行策略尚未完成。

## 当前实现

### 数据面与协议

- C++20 `sender` 和 `receiver` 可执行程序，另有 `frame_gen`/`frame_compare` 收发校验工具。
- TCP 长连接承载应用层 frame；TCP 本身只提供字节流。
- 协议版本为 v3，所有线上整数均按 little-endian 编码。
- 每帧包含 1704 个通道的采样，每通道一个 32 bit `int32`（与任务书“每探测器 32 bits”一致），即 6816 bytes payload。
- sender 默认以 200 Hz（5 ms）周期发送，`--rate-hz` 可改为其他帧速率（如 240 Hz 拉偏测试），每路 `frame_id` 从 0 递增。
- receiver 检查 magic、版本、长度、采样格式、header CRC、payload CRC 和 frame 合法性。

## 数据格式

### TCP 线上帧

每个 TCP 应用层帧固定为 **6868 bytes**：

```text
┌────────────────────┬─────────────────┬───────────────────────┬─────────────────────┐
│ header_len (4 B)   │ header (44 B)   │ payload (6816 B)      │ payload_crc (4 B)   │
└────────────────────┴─────────────────┴───────────────────────┴─────────────────────┘
wire offset: 0        4                 48                      6864                6868
```

TCP 不保留消息边界。receiver 必须按帧长收齐字节再解析；不能假定一次 `recv()` 对应一帧。

#### 帧头字段

`header_len` 当前固定为 44。“帧内偏移”从 `header_len` 的第一个字节开始计算：

| 帧内偏移 | header 内偏移 | 长度 | 类型 | 字段 | v3 含义/固定值 |
|---:|---:|---:|---|---|---|
| 0 | — | 4 | `uint32_le` | `header_len` | `44` |
| 4 | 0 | 4 | `uint32_le` | `magic` | `0x434D4231`（CMB1） |
| 8 | 4 | 2 | `uint16_le` | `version` | `3` |
| 10 | 6 | 2 | `uint16_le` | `header_size` | `44` |
| 12 | 8 | 2 | `uint16_le` | `module_id` | 模块编号，范围 `0..65535` |
| 14 | 10 | 2 | `uint16_le` | `flags` | 当前固定为 `0`，预留 |
| 16 | 12 | 8 | `uint64_le` | `frame_id` | 每个 sender 从 `0` 连续递增 |
| 24 | 20 | 8 | `uint64_le` | `timestamp_ns` | sender 的单调时钟时间戳，单位 ns |
| 32 | 28 | 2 | `uint16_le` | `channel_count` | `1704` |
| 34 | 30 | 2 | `uint16_le` | `sample_rate_hz` | 帧速率，默认 `200`；receiver 按 `--rate-hz` 校验 |
| 36 | 32 | 2 | `uint16_le` | `sample_format` | `2` = 每通道一个 `int32`（`1` 为 v2 的复数格式，已废弃） |
| 38 | 34 | 2 | `uint16_le` | `reserved` | `0` |
| 40 | 36 | 4 | `uint32_le` | `payload_len` | `6816` |
| 44 | 40 | 4 | `uint32_le` | `header_crc` | header CRC-32 |
| 48 | — | 6816 | `1704 × int32_le` | `payload` | 通道 0～1703 的采样 |
| 6864 | — | 4 | `uint32_le` | `payload_crc` | payload CRC-32 |

`timestamp_ns` 来自 `std::chrono::steady_clock`，只适合计算同一运行环境内的时间间隔；它不是 UTC/Unix 时间，也不能直接用于跨主机时钟对齐。

#### Payload 通道顺序与模拟值

payload 中第 `i` 个 4-byte 采样对应通道 `i`（`0 <= i < 1704`），为二进制补码 `int32_le`，无 padding。当前模拟 sender 生成：

```text
i 为偶数: int32(uint32(frame_id + i))
i 为奇数: int32(~uint32(frame_id + i))
```

例如 `frame_id = 42` 时，通道 0 为 `42`，通道 1 为 `-44`，通道 2 为 `44`。奇数通道取反是为了同时覆盖正负数和补码路径。接入真实探测器后，定点比例、通道数和采样格式如有变化，通过 `sample_format`、`channel_count` 和协议版本明确表达。

#### CRC-32

header 和 payload 都使用 reflected CRC-32：多项式 `0xEDB88320`、初值 `0xFFFFFFFF`、结果按位取反。

- `header_crc`：先将 header 中的 `header_crc` 字段置 0，再对完整 44-byte header 计算。
- `payload_crc`：对线上 6816-byte payload 计算。

#### 带宽

单路 200 Hz 时：

- payload：`6816 × 200 = 1,363,200 bytes/s`（约 10.9 Mbit/s，即任务书“1 个探测模块约 11 Mbps”）。
- 完整线上帧：`6868 × 200 = 1,373,600 bytes/s`（约 11.0 Mbit/s），不含 TCP/IP/以太网开销。
- 19 个模块完整帧合计约 `26,098,400 bytes/s`（约 209 Mbit/s，任务书口径约 207 Mbps），不含协议栈开销。

### Receiver 落盘格式

receiver 校验通过后，把完整的 6868-byte 线上帧原样写入 `.bin`，不生成 CSV。默认每 10000 帧一个分段：

```text
captures/raw/segment-000000.bin
captures/raw/segment-000001.bin
```

```text
[frame 0: 6868 B][frame 1: 6868 B]...[frame N: 6868 B]
```

第 `k` 帧位于文件偏移 `k × 6868`，`frame_id` 在帧内偏移 16。每帧自带 header 和两个 CRC，`.bin` 可独立解析和校验，不需要额外索引文件。

### 收发一致性校验

`frame_gen` 生成源 `.bin`，`sender --input` 原样发送，`sender --save-sent` 另存实际发出的字节，`frame_compare` 按 `frame_id` 逐字节比对源文件/发送端与 receiver 落盘文件。单路、19 路和光口 runner 都会自动比对。详见 [tools/frame_check/README.md](tools/frame_check/README.md)。

### 诊断与落盘

- sender/receiver 输出 runtime log 和聚合 metrics CSV（诊断用，不是采集数据）。
- sender 记录周期、调度迟到、deadline miss、编码和 socket 发送耗时。
- receiver 记录接收间隔、deadline miss、解析耗时、队列水位、队列溢出和写盘耗时。
- receiver 检测 frame_id 缺帧、重复和乱序；指定 `--module-id` 后还会校验模块身份。
- receiver 使用有界 capture queue 和分段 `.bin` 落盘。
- `--timing-log` 可选开启逐帧 timing CSV；默认只写聚合 metrics，避免诊断 I/O 影响周期。

### 测试能力

- CTest：frame、统计、解析、存储、`frame_compare` 和跨平台进程 smoke 测试。
- Python 单路 smoke：检查进程、frame 数、capture 大小、frame_id 连续性、metrics 和收发一致性。
- Linux 光口 loopback runner：可创建 network namespace，记录 NIC counters，并输出 `summary.json`。
- 19 路运行器 `run_multi_host.py`：读取 19 路 module/端口映射（本机模拟 + Zynq 板 SSH），启动 19 组独立 sender/receiver，按模块保存日志、metrics、capture，并逐比特比对出测试记录；`--role run` 可在一台机器上一条命令完成演练。
- 19 路 localhost smoke：`run_multi_local_smoke.py` 一次启动 N 组本机 sender/receiver（默认 19 组）。

## 当前状态

截至 **2026-12-14**，系统已完成 19 路真实硬件联合测试（3 块 Zynq 板 + 16 路模拟），0 丢帧，0 误码，结论通过。

已记录的测试结果：

- 单路真实双光口 200 Hz / 10 分钟验收（v1 协议，6864-byte 标量帧）：120000 帧完整，连续性、CRC、解析、TCP/NIC 错误正常。
- 单路 Zynq PS 板通过光纤链路 200 Hz 验收（v3 协议，6868-byte 标量帧）：60000 帧，0 丢帧，0 误码。
- 19 路联合测试（3 块 Zynq 板 + 16 路模拟），每路 1000 帧，200 Hz：0 丢帧，0 误码，误码率 0，全部路符合。
- 19 路 10 分钟正式测试（3 块 Zynq 板 + 16 路模拟），每路 120000 帧，200 Hz：0 丢帧，0 误码，误码率 0，全部路符合。

以下内容仍未正式验收：

- 24/72 小时长时间运行验收（12 小时命令：`--frames 8640000`）。
- PTP、硬件时间戳和正式端到端延迟阈值。
- 真实探测器前端数据源（现在使用模拟数据）。
- 重启后网络配置持久化验证（配置已写入 NetworkManager 和 sysctl，但尚未重启验证）。

## 快速开始

### 构建与测试

需要 CMake 3.20+、C++20 编译器、Python 3；Linux 光口测试另外需要 `iproute2`、`ethtool` 和 root 权限。使用 Ninja 时：

```bash
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build build -j2
ctest --test-dir build --output-on-failure
```

不使用 Ninja 时可省略 `-G Ninja`。CMake targets：

```text
sender  receiver  frame_gen  frame_compare
frame_tests  stats_tests  parser_tests  storage_tests
local_smoke_tests  local_process_smoke  multi_host_tests  frame_check_tests
```

### 单路 localhost smoke

Linux：

```bash
./tools/run-local-smoke.sh 9000 1000 90
```

Windows/MSYS2 cmd：

```bat
tools/run_local_smoke.cmd 9000 1000 90
```

PowerShell：

```powershell
powershell -ExecutionPolicy Bypass -File tools/run-local-smoke.ps1 -Port 9000 -Frames 1000 -Timeout 90
```

10 分钟模型测试为 120000 帧：

```bash
./tools/run-local-smoke.sh 9000 120000 900
```

runner 会清理并重建 `logs/`、`captures/raw/`、`captures/sent/`，启动 receiver/sender，并校验输出、frame 数、CRC/解析错误、capture 大小、frame_id 连续性，最后用 `frame_compare` 比对收发帧（结果在 `logs/frame-compare.txt`）。

### 19 路 localhost smoke

```bash
./tools/run-multi-local-smoke.sh --frames 1000
```

等价命令：

```bash
python3 tools/run_multi_local_smoke.py \
  --config configs/modules-19.localhost.conf \
  --frames 1000 \
  --output /tmp/cmb-multi-local
```

参数：

```text
--config <path>       配置文件（8 字段），默认 configs/modules-19.localhost.conf（19 路，module_id 0..18）
--frames <n>          每路发送帧数，默认 1000
--build-dir <path>   sender/receiver 所在 build 目录
--output <path>      输出目录，默认 /tmp/cmb-multi-local
```

路数由配置文件行数决定，不再限定为 10 路。该脚本只使用配置里的 `module_id` 和 `port`，sender 用 `--save-sent` 存下发出的字节，再和 receiver 落盘逐字节比对。summary 会列出每路 exit code、发送/接收 frame 数、原始字节数、分段数量、`frame_compare` 结果和错误项。该测试验证 19 个独立 TCP 会话的软件并发，不等价于真实光纤验收。

输出示例：

```text
/tmp/cmb-multi-local/
├── logs/                         # 每路 stdout/stderr
├── captures/
│   └── module-0000/
│       ├── logs/                 # 该路 runtime/metrics/timing
│       └── captures/             # raw/（接收）与 sent/（发送）
└── summary.json
```

### 19 路联合测试（3 块 Zynq 板 + 16 路模拟）

19 个探测模块的 module_id 分配：**0..2 是真实 Zynq PS 端板子**（每块板子通过电转光模块和光纤连回控制主机），**3..18 是下位机上的 16 路数据模拟软件**。两者共用同一组 receiver，端口统一编号 19000..19018。`tools/run_multi_host.py` 用同一套命令管理全部 19 路，`tools/run_19.sh` 是一键测试脚本。

配置文件按行区分两种模块，可用多个 `--config` 合并，`module_id` 和 `port` 跨文件必须唯一，`--expect-modules 19` 可校验总数：

| 文件 | 模块 | 每行字段 |
|---|---|---|
| `configs/sim-16.conf` | 模拟 3..18，下位机 16 个光口 | `module_id tx_iface rx_iface tx_ip rx_ip port tx_namespace rx_namespace`（8 个） |
| `configs/ps-boards.conf` | Zynq 板 0..2，SSH 远程 | `module_id ssh_host ssh_user board_ip rx_ip port remote_sender_path`（7 个） |
| `configs/modules-19.localhost.conf` | 19 路全部本机模拟，用于演练 | 同模拟行，地址为 127.0.0.1 |

不带 `--config` 时默认合并前两个配置文件（19 路）。

| 角色 | 在哪台机器运行 | 作用 |
|---|---|---|
| `check` | 任意 | 检查本机可执行文件，并对每块板子检查 ping、ssh 和板上 sender 是否就位 |
| `deploy` | 能 ssh 到板子的机器 | 把交叉编译的 aarch64 `sender` scp 到每块板子 |
| `prepare` | 控制主机 | 每路用 frame_gen 生成源数据文件（伪随机图样，种子 = module_id + 1），供 `report` 比对 |
| `receiver` | 控制主机 | 每路启动 receiver，全部监听后输出 `ready:` |
| `sender` | 发送主机 / 能 ssh 到板子的机器 | 本机模拟路直接起进程，板子路通过 ssh 远程起 sender |
| `report` | 控制主机 | 每路用 frame_compare 比对源数据与接收数据，生成 `report.md`、`report.csv`（含帧速率、丢帧率、误码比特数、误码率和是否符合） |
| `run` | 单机 | `prepare` + `receiver` + `sender` + `report` 一条命令跑完，用于台架联调和演练 |

`--only sim|boards` 让任一角色只处理一类模块，用于三台机器分工；此时 `report` 写 `report-sim.*` 或 `report-boards.*`，分别对应测试大纲里“数据模拟软件”和“电子学”两张表。

`--generate` 让 sender 在线生成与 frame_gen 完全相同的数据流（`sender --gen-pattern random --seed <module_id+1>`，时间戳取 `frame_id / rate`），发送主机和板子都不需要源文件。这对板子尤其重要：12 小时单路源文件约 59 GB，板子装不下。不带 `--generate` 时，模拟路回放 `--source-dir` 下的源文件，板子路仍然在线生成。

演练和联调命令：

```bash
# 一台机器演练 19 路全流程（无需任何硬件）
./tools/run-multi-host.sh --role run --config configs/modules-19.localhost.conf --expect-modules 19 \
    --frames 1000 --generate --source-dir /tmp/cmb-src --output /tmp/cmb-run

# 台架测试（1000 帧冒烟，约 15 秒）
./tools/run_19.sh --frames 1000

# 只测三块 Zynq 板
./tools/run_19.sh --frames 1000 --only boards

# 完整验收（12 小时，8640000 帧）
./tools/run_19.sh --frames 8640000
```

如需分步控制，也可以手动按角色运行：

```bash
# 1. 确认硬件就绪
python3 tools/run_multi_host.py --role check --expect-modules 19

# 2. 上位机起 receiver（在上位机终端执行）
cd ~/cmb
python3 tools/run_multi_host.py --role receiver \
  --config configs/sim-16.conf --config configs/ps-boards.conf \
  --frames 1000 --output /tmp/cmb-test

# 3. 下位机发 sender（在下位机终端执行，等 receiver 打印 ready 后）
python3 tools/run_multi_host.py --role sender \
  --config configs/sim-16.conf --config configs/ps-boards.conf \
  --frames 1000 --generate --output /tmp/cmb-test

# 4. 上位机生成报告
python3 tools/run_multi_host.py --role prepare \
  --config configs/sim-16.conf --config configs/ps-boards.conf \
  --frames 1000 --source-dir /tmp/cmb-test/src
python3 tools/run_multi_host.py --role report \
  --config configs/sim-16.conf --config configs/ps-boards.conf \
  --frames 1000 --source-dir /tmp/cmb-test/src --output /tmp/cmb-test

启动前可加 `--dry-run` 只校验配置并打印命令。每个角色默认写入 `/tmp/cmb-multi-host/<role>/`，每个 module 使用独立工作目录、日志、metrics 和 capture；输出目录已有结果时拒绝覆盖，启动前检查磁盘空间。sender 通过 `--bind-host <tx_ip>` 绑定源地址，receiver 绑定 `<rx_ip>:<port>`；脚本不会配置物理接口、地址、VLAN、路由或交换机，也不会创建 namespace（配置里的 namespace 必须事先存在，不用时写 `-`）。`tx_iface`/`rx_iface` 只作现场端口映射记录。

多个模拟路共用一个汇聚网口时，可以使用相同的 `rx_iface` 和 `rx_ip`，但端口和 module_id 必须唯一。发送主机的多个接口若处于同一二层或重叠网段，仅绑定源 IP 不足以保证正确选路，网络负责人还需配置独立子网、VLAN、策略路由或 namespace。

### PS 端板子部署（module_id 0..2）

板子是 PetaLinux 最小镜像，没有编译器，`sender` 要在工作站上交叉编译后再部署：

```bash
# 需要先装好 aarch64-linux-gnu-g++-11；sysroot 的 glibc 比板子新，
# 工具链里已加静态链接避免版本不匹配，见 cmake/toolchain-aarch64-petalinux.cmake
cmake -S . -B build-aarch64 -DCMAKE_TOOLCHAIN_FILE=cmake/toolchain-aarch64-petalinux.cmake -DCMAKE_BUILD_TYPE=Release
cmake --build build-aarch64 --target sender -j"$(nproc)"

./tools/run-multi-host.sh --role check  --only boards    # 每块板子能 ping、能 ssh、sender 已就位
./tools/run-multi-host.sh --role deploy --only boards    # scp 二进制到每块板子
```

板子侧的网络配置（固定 IP）要写在 `/etc/systemd/network/*.network`，不是 `/etc/network/interfaces`——这套 PetaLinux 镜像用 systemd-networkd 管理网络，`ifupdown` 风格的配置文件会被静默忽略。

### 单路双机运行

receiver 所在上位机：

```bash
./build/receiver 9000 1000 0.0.0.0 --module-id 0
```

sender 所在下位机：

```bash
./build/sender <上位机IP> 9000 1000 --module-id 0 --bind-host <本路下位机IP>
```

参数顺序为：

```text
receiver: <port> <expected_frames> <bind_host>
sender:   <host> <port> <frame_count>
```

可选参数：

```text
--module-id <0..65535>       sender 写入模块编号；receiver 开启身份校验
--bind-host <local-ip>       sender 连接前绑定本地源 IPv4 地址
--timing-log <path>          输出逐帧 timing CSV
--capture-queue-frames <n>   receiver capture queue 容量
--deadline-us <n>            sender deadline 阈值
--save-sent <dir>            sender 同时把发出的帧写入 <dir>/segment-*.bin
--input <file.bin|dir>       sender 按原样重放 frame_gen 生成的帧
--gen-pattern counter|random  sender 在线生成与 frame_gen 逐字节相同的数据流（不能与 --input 同用）
--seed <n>                   --gen-pattern random 的种子，须与 frame_gen --seed 一致（默认相同）
```

双机时把 `source.bin` 或 sender 的 `--save-sent` 目录拷到 receiver 主机，再运行 `frame_compare <expected> captures/raw`。`run-multi-host.sh --role sender --save-sent` 会为每路加上该参数。

两端的 `module_id` 必须一致；端口必须一致。默认输出路径相对于进程当前工作目录：

```text
logs/sender-runtime.log       logs/receiver-runtime.log
logs/sender-metrics.csv       logs/receiver-metrics.csv
captures/raw/segment-*.bin    captures/sent/segment-*.bin（sender 加 --save-sent 时）
```

## 验收指标

至少检查：

- sender 和 receiver frame 数相等且等于预期。
- `frame_id_begin` / `frame_id_end` 与连续性检查一致。
- `parse_fail_count = 0`、`crc_error_count = 0`、`tcp_disconnect_count = 0`。
- `capture_queue_overrun_count = 0`。
- `frame_compare` 输出 `result=IDENTICAL`。
- `send_period_avg_us` 和 `recv_gap_avg_us` 接近 5000。
- p999、max 和 deadline miss 指标有记录并可解释。
- 真实硬件测试前后记录 `uname -a`、`lscpu`、`lspci -nn`、`ip link`、`ethtool <iface>`、`ethtool -S <iface>` 和 `journalctl -b`。

## Linux 光口 loopback

该测试面向有两块独立网卡/光口的 Linux 主机，需要 root 权限和 `ip`、`ethtool` 等工具。确认接口归属后再运行：

```bash
sudo ./tools/run-optical-loopback.sh --preset 1000
```

常用参数：

```text
--frames <n>              指定帧数
--preset <1000|10min>     使用预设帧数
--tx-iface <iface>        sender 网卡
--rx-iface <iface>        receiver 网卡
--keep-namespaces         测试后保留 namespace 供排查
--skip-build              跳过自动构建
--allow-deadline-miss     调查模式，允许 deadline miss
--gen-pattern <counter|random>  先用 frame_gen 生成源文件再发送
--input <file.bin>        发送指定源文件
```

每次运行都会比对 `captures/sent` 与 `captures/raw`；使用 `--gen-pattern`/`--input` 时还比对源文件与 `captures/raw`，结果写入 `frame-compare*.txt` 和 `summary.json`。

默认严格模式要求 sender 和 receiver deadline miss 均为 0。脚本结束时会清理自己创建的 namespace；使用 `--keep-namespaces` 后需手工清理。

## 磁盘估算

按单路完整线上帧（6868 bytes/frame）计算，不含日志；sender 启用 `--save-sent` 时发送端占用相同空间：

| 时长 | 帧数 | 单路 `.bin` |
|---|---:|---:|
| 10 分钟 | 120000 | 约 0.82 GB |
| 1 小时 | 720000 | 约 4.9 GB |
| 24 小时 | 17280000 | 约 119 GB |
| 72 小时 | 51840000 | 约 356 GB |

19 路约为单路 19 倍（12 小时约 1.1 TB，其中控制主机上的源文件和 receiver 落盘各占一半），正式测试还需预留文件系统和故障重试空间；用 `--generate` 时发送主机和板子不需要存源文件。

## 生成物与清理

以下均为运行生成物，不应提交到 Git：

```text
build/ logs/ captures/ test-results/ .claude/ **/__pycache__/ *.pyc
```

清理命令：

```bash
rm -rf build logs captures test-results .claude tools/__pycache__
```

长时间 capture 可能占用数百 GB；测试前确认输出路径、磁盘剩余空间和保留策略。根目录参考资料不是运行生成物：

- `PREEMPT_RT实时化技术分析.md`：实时化与内核部署参考。
- `浪潮英信服务器 NP5570M4 用户手册 V1.0.pdf`：早期服务器硬件参考，不代表当前上位机配置。

## 目录结构

```text
common/       协议、CRC、.bin 分段写入、日志、metrics、统计
sender/       模拟数据生成、编码和 TCP 发送
receiver/     TCP 接收、解析、连续性和队列
tests/        CTest 单元与进程 smoke
tools/        单路、19 路和光口测试 runner；frame_check/ 收发校验工具
                setup-bench-network.sh   网络持久化配置（IP、策略路由、ARP）
                discover_ports.py        识别万兆光口，--assign 自动填 sim-16.conf
                provision_board.py       串口一键配置新 T510 板（IP/SSH 密钥/sender 部署）
                run_19.sh                一键 19 路联合测试（receiver 在上位机，sender 在下位机）
configs/      19 路配置：sim-16.conf（模拟 3..18）、ps-boards.conf（Zynq 板 0..2）、modules-19.localhost.conf（本机演练）
docs/         多模块验证说明、hardware-topology.svg/png 硬件拓扑图
```

## 后续工作

1. **重启验证**：重启下位机和上位机，确认网络配置（IP、策略路由、ARP 设置）自动恢复，三机全部在线后再跑一次 19 路冒烟测试。
2. **长时运行验收**：跑 12 小时（8640000 帧/路），检查磁盘空间、TCP 断连、丢帧和 deadline miss 情况。
3. **接入真实探测器数据源**：替换 sender 的模拟数据生成，接入 PL 端真实采样流，验证帧格式和通道映射。
4. **PTP / 硬件时间戳**：引入 PTP 对时，使 `timestamp_ns` 字段可用于跨模块时间对齐。
5. **24/72 小时最终验收**：在真实数据源和完整硬件环境下完成正式长期验收。
