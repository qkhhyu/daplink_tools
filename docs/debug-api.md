# 调试服务接口约定

状态：F6 接口 v1（2026-12-22）：批次 A–D 完成，在模拟模式下验证（模拟 GDB 服务、模拟 OpenOCD 进程）；pyOCD 的 GDB 服务已实机验证（见[实机验证](#实机验证)），其余见[实机待验证](#实机待验证)。字段含义有变化时，先改本文和样例。功能范围和完成标准见 [开发计划](development-plan.md) 的 F6 行。

样例：[examples/debug-api.json](../examples/debug-api.json)。worker 的 JSON 行协议仍是 `protocol=1`，本期新增命令、事件、一种后端（`openocd`）和探针描述中的两个字段。

F6 有三部分：目标所有权（谁可以访问目标）、GDB 服务（在工具已打开的会话上提供 GDB 远程端口）、OpenOCD 后端（由工具启动和回收 OpenOCD 进程，经 Tcl 通道实现现有后端接口）。开发计划的总规则不变：全部目标访问由 worker 串行执行，同一探针任一时刻只由一个后端持有，页面不创建会话，也不另起程序争用同一探针。

## 分工

| 功能 | worker 命令 / 事件 | 模块 | 需要连接目标 |
| --- | --- | --- | --- |
| 目标所有权 | 所有命令的前置检查 | `core/ownership.py`（新增），`core/service.py` | — |
| GDB 服务 | `gdb_start`、`gdb_stop`、`gdb_status`；事件 `gdb_state` | `debug/gdb.py`（新增）；pyOCD 用其自带的 GDBServer | 是（状态查询除外） |
| OpenOCD 后端 | 现有命令；事件 `openocd_state`、`openocd_output` | `backends/openocd_backend.py`、`backends/openocd_process.py`（新增） | — |
| OpenOCD 控制台 | `openocd_command` | 同上 | 是 |
| 后端选择 | `connect` 的 `backend`，`discover` 的驱动状态 | `backends/router.py`（新增），`core/probes.py` | — |
| 模拟 | 模拟 GDB 服务、模拟 OpenOCD 进程 | `backends/demo_gdb.py`、`backends/openocd_sim.py`（新增） | — |

## 目标所有权

worker 记录目标的当前所有者 `owner`：

| owner | 时间 | 允许的命令 |
| --- | --- | --- |
| `tool` | 默认 | 现有规则：前台命令一次一个，RTT 和变量采样在空闲时轮询，前台命令前后暂停和恢复它们 |
| `gdb` | `gdb_start` 成功起，到 `gdb_stop`、断开连接、探针断线或服务异常结束为止 | `gdb_status`、`gdb_stop`、`gdb_start`（返回 `GDB_ALREADY_RUNNING`）、`disconnect`、`discover`、`inspect`、`discard`、`rtt_status`、`rtt_stop`、`rtt_record`、`watch_status`、`watch_stop`、`serial_*`、`openocd_command`（只有 OpenOCD 后端可用，见[控制台](#控制台-openocd_command)） |

`owner` 为 `gdb` 时，其它命令（包括 `info`、`read`、`prepare`、`execute`、`control`、`core_snapshot`、`read_mmio`、`rtt_start`、`rtt_resume`、`watch_start`、`watch_resume`、`flow_run`、`connect`）返回 `TARGET_OWNED_BY_GDB`，`details.command` 为被拒绝的命令。worker 在执行前检查，不触碰目标。

理由：pyOCD 的 GDB 服务在自己的线程中直接访问目标，它的锁只在服务内部，worker 的线程无法与之交错使用同一会话。所以本期在 GDB 服务运行期间完全交给它，不做 RTT 与 GDB 的共用（开发计划列为“高级版本”）。OpenOCD 自己串行处理 GDB 和 Tcl 请求，但为了两种后端行为一致，也使用同一规则；控制台是用户明确的专家操作，所以例外。

## GDB 服务

### gdb_start

```json
{"port": 3333, "local_only": true}
```

| 参数 | 默认值 | 约束与含义 |
| --- | --- | --- |
| `port` | `3333` | 0 或 1024–65535；0 表示选择一个空闲端口，实际端口在结果中 |
| `local_only` | `true` | 只监听 127.0.0.1；false 时监听所有网卡（仅 pyOCD 后端，见下） |

前置条件：已连接；`info.capabilities` 含 `gdb`（否则 `GDB_UNSUPPORTED`）；`owner` 为 `tool`；RTT 采集和变量采样都已停止（`enabled` 为 false），否则 `TARGET_IN_USE`，`details` 带 `rtt` 和 `watch` 的当前状态，由界面确认后先停止它们；服务未在运行（`GDB_ALREADY_RUNNING`）；端口可用（`GDB_PORT_IN_USE`，`details.port`）。

结果为状态快照，同时发送 `gdb_state`。启动服务本身不暂停目标。

### gdb_stop 与 gdb_status

- `gdb_stop`：结束服务，断开所有客户端，`owner` 回到 `tool`；结果为快照，另带 `target_state`（停止后读取的目标状态，如 `HALTED`、`RUNNING`）。没有运行时直接返回快照。读取状态时发现探针已断线，与其它命令一样按断线处理。
- `gdb_status`：返回快照，不访问目标。
- pyOCD 停止请求等待 5 秒后线程仍在运行时，返回 `GDB_STOP_TIMEOUT`。快照为 `state=error`、`reason=stop_timeout`、`owner=gdb`。此时仍禁止烧录和目标控制，线程退出并完成清理后自动发布 `stopped`，再将 `owner` 交回 `tool`。
- `disconnect`、探针断线、worker 退出都会先结束 GDB 服务。

### 状态快照与 gdb_state

| 字段 | 含义 |
| --- | --- |
| `state` | `stopped`、`listening`（无客户端）、`attached`（至少一个客户端）、`error` |
| `backend` | `pyocd`、`openocd` |
| `port` / `address` | 实际端口；监听地址 `127.0.0.1` 或 `0.0.0.0` |
| `clients` | 当前客户端：`peer`（如 `127.0.0.1:53122`）、`since`；OpenOCD 后端不知道对方地址时 `peer` 为 null |
| `sessions` | 本次启动以来连接过的客户端数 |
| `started_at` | 启动时间 |
| `reason` | 最近一次变化的原因：`user`、`client_attached`、`client_detached`、`disconnect`、`transport_error`、`server_exit`、`process_exit`、`worker_exit`、`stop_timeout`、`stop_failed` |
| `error` | `error` 状态或异常结束时的说明 |
| `owner` | 当前 `owner` |
| `time` | 快照时间 |

本文所有时间都是带毫秒的 UTC ISO 8601，时区写作 `+00:00`（如 `2026-12-22T02:15:07.312+00:00`），Python 3.10 的 `fromisoformat` 可以直接读取。

`gdb_state` 在启动、客户端连接或断开、停止、异常结束时发送，内容是完整快照，没有任务 ID。`WorkerClient` 新增 `debug_event: Signal(dict)`，分发 `gdb_*` 和 `openocd_*` 事件。

### pyOCD 后端

- 使用 pyOCD 自带的 `GDBServer`，在 worker 已打开的会话上创建，不打开第二个会话。服务目标当前选中的 CPU 核（pyOCD 的 `primary_core`，单核目标为 0 号核），与 pyOCD 自己的 gdbserver 命令一样传入核号；不传时 pyOCD 把整个 SoC 当作核，nRF54L15 上一启动就失败（`'NRF54L15' object has no attribute 'ap'`）。核号不为 0 时 pyOCD 会把单个端口号加上核号，因此端口按核号以元组传入，监听的仍是请求的端口。会话选项：`gdbserver_port`、`serve_local_only`（来自 `local_only`）、`persist=True`（客户端断开后继续监听）、`enable_semihosting=False`；RTOS 感知用 pyOCD 默认。
- 启动前对当前会话执行与烧录相同的页缓冲兼容处理（`_prepare_flash`），GDB 的 `load` 也使用修正后的缓冲区。
- 显式设置 `stdio_mode="off"`，避免在 GDB 端口之外再启动默认的 Telnet 标准输入输出服务。
- pyOCD 在客户端连接时暂停目标，最后一个客户端断开后若目标暂停则恢复运行。这是 pyOCD 的行为，本工具不改变。
- `gdb_stop` 先关闭各客户端连接，等客户端线程和服务线程都退出后，才把目标交回工具。pyOCD 0.45 自己只等每个客户端线程 1 秒，而等待下一个包的客户端线程只有收到包才会退出，退出时还会恢复目标；不先关闭，这次目标访问可能发生在工具接管之后。因此有客户端时停止，GDB 立即看到连接断开，`target_state` 通常为运行或睡眠。客户端仍在执行耗时命令（如 `load`）时，按上面的 `GDB_STOP_TIMEOUT` 处理。
- 向量捕获：启动时记下目标原来的设置；服务期间按 pyOCD 默认在 HardFault 时暂停（`vector_catch=h`），便于调试；停止后恢复原值。工具断开时不复位、不恢复运行（`resume_on_disconnect=False`），pyOCD 这时也不清除 DEMCR；不恢复的话，用过一次 GDB 服务后，即使断开连接，目标以后发生 HardFault 也会停住，而不是执行固件自己的故障处理。
- worker 每 200 ms 检查一次服务的客户端列表，有变化时发送 `gdb_state`；服务线程意外结束时发送 `error`，`owner` 回到 `tool`。

### OpenOCD 后端

- OpenOCD 的 GDB 端口只能在初始化之前设置（`gdb port` 是配置命令，已用 OpenOCD 0.12.0 核对）。所以 `gdb_start` 以附加方式重启 OpenOCD 进程并带上端口，`gdb_stop` 再以附加方式重启、不带端口；重启不复位目标，期间 `openocd_state` 依次为 `stopping`、`starting`、`running`。带端口重启失败时，先不带端口把 OpenOCD 恢复，再返回错误，连接保持。
- 断开连接或 worker 退出时 GDB 服务随进程一起结束，不再为关闭端口单独重启一次。
- 客户端的连接和断开从 OpenOCD 输出中的 `accepting 'gdb' connection` / `dropped 'gdb' connection` 识别。
- OpenOCD 的 `bindto` 同时作用于 Tcl 端口，开放到网络等于开放全部控制，所以 `local_only:false` 返回 `GDB_UNSUPPORTED`。
- GDB 的 `load` 使用 OpenOCD 自己的 Flash 驱动；目标没有 flash bank 时会失败，与本工具的“烧录”能力一致（见[能力](#能力)）。

## OpenOCD 后端

### 身份与发现

- `core/probes.py` 的 `BACKENDS` 增加 `openocd`。本期只支持 `probe_type` 为 `cmsisdap`；`openocd` + `jlink` 返回 `PROBE_TYPE_UNSUPPORTED`（OpenOCD 在 Windows 上驱动 J-Link 需要替换 USB 驱动）。
- worker 的后端是 `backends/router.py`：`connect` 按 `backend` 交给 pyOCD 后端（模拟模式为模拟后端）或 OpenOCD 后端，先让另一个释放探针；其余命令交给最近一次连接的后端。pyOCD 后端和模拟后端只接受 `backend` 为 `pyocd` 的连接，单独使用时收到 `openocd` 返回 `BACKEND_UNSUPPORTED`。
- 探针仍由现有驱动枚举。描述新增 `backends`：可以连接它的后端列表，CMSIS-DAP 在 OpenOCD 可用时为 `["pyocd", "openocd"]`，否则和 J-Link 一样为 `["pyocd"]`。原 `backend` 字段保持为发现它的后端（`pyocd`），旧界面照常工作。连接时 `backend` 从 `backends` 中选，`probe_type`、`probe_id` 仍来自描述（[多探针接口](probe-api.md) 的规则在这一点上放宽）。
- `discover` 可带 `{"openocd": {"executable": "…"}}`。结果的 `drivers` 增加一项：`{"backend":"openocd","probe_type":"cmsisdap","state":…,"code":…,"message":…,"version":"0.12.0","executable":"…"}`。`state`：找不到程序为 `missing_dependency`；`--version` 失败或超过 3 秒为 `load_failed`；版本低于 0.12.0 为 `unsupported`。同一路径的版本结果在 worker 内缓存。
- OpenOCD 持有探针期间，发现结果中该探针带 `held_by:"openocd"`；Windows 上 CMSIS-DAP v2 只能由一个进程打开，枚举读不到它时仍按工具自己的记录列出，不显示为“已拔出”。
- worker 在启动 OpenOCD 前重新枚举探针，包括 GDB 启停引起的进程重启。发现多台 CMSIS-DAP 使用同一完整序列号时返回 `PROBE_ID_AMBIGUOUS`。若枚举不可见，仍由 OpenOCD 按指定序列号连接。

### 连接参数

`ConnectionConfig` 尾部追加 `openocd`（对象，缺省为空）。现有字段在 OpenOCD 后端中的含义：

| 字段 | OpenOCD 后端 |
| --- | --- |
| `probe_id` | `adapter serial`；含空白、引号、方括号、花括号、`$`、`;`、反斜杠或控制字符时返回 `OPENOCD_CONFIG_INVALID`（这些字符会改变 Tcl 命令的含义） |
| `frequency` | `adapter speed`，换算为 kHz 向下取整，至少 1 |
| `connect_mode` | `attach`（初始化后不暂停）或 `halt`（初始化后 `halt`）；`under-reset`、`pre-reset` 返回 `OPENOCD_CONFIG_INVALID` |
| `reset_type` | `default`、`system` 使用目标配置的复位方式；`hardware`、`core` 返回 `OPENOCD_CONFIG_INVALID` |
| `target` | 用于查找目标配置和内存图 |
| `pack` | 不使用；非空时返回 `OPENOCD_CONFIG_INVALID` |

`openocd` 对象：

| 字段 | 默认值 | 约束与含义 |
| --- | --- | --- |
| `executable` | `""` | 空时自动查找：程序旁的 `openocd` 文件夹、便携版自带的 OpenOCD、PATH 中的 `openocd`、`C:\Program Files\OpenOCD*\bin\openocd.exe`、xPack 的默认安装目录（见[便携版打包](packaging.md)） |
| `interface` | `"interface/cmsis-dap.cfg"` | 脚本目录下的相对路径（不含 `..`），或绝对路径 |
| `target_config` | `""` | 空时按目标查表：`nrf54l*` → `target/nordic/nrf54l.cfg`；查不到时必填 |
| `commands` | `[]` | `init` 之前执行的额外配置命令，最多 32 条，每条最多 512 字符 |
| `startup_timeout_ms` | `10000` | 2000–60000 |

本机安全：`executable`、绝对路径的配置文件和 `commands` 只来自本机设置（界面的设置），**不**写入项目配置。项目配置只保存 `interface`、`target_config` 的脚本相对路径，因此打开别人的项目配置不会启动任意程序或执行任意 Tcl。

### 启动命令

```text
openocd -s <脚本目录> -f interface/cmsis-dap.cfg -c "adapter serial <probe_id>" -c "adapter speed <kHz>"
        -f target/nordic/nrf54l.cfg [-c <额外命令> …]
        -c "bindto 127.0.0.1" -c "tcl port <空闲端口>" -c "telnet port disabled" -c "gdb port disabled|<端口>" -c "init"
```

- 脚本目录为程序目录的 `../share/openocd/scripts`（存在时）。不另外选择传输方式，由目标配置负责（nrf54l.cfg 选择 SWD）。DAPLink 必须用 CMSIS-DAP 接口配置；OpenOCD 自带的 nrf54l15-dk 板级配置用的是 J-Link，不能直接用。
- Tcl 端口每次启动时选一个本机空闲端口，只供 worker 使用；telnet 关闭。

### 进程生命周期

`openocd_state` 事件的 `state`：`starting` → `running` →（`stopping` → `stopped`）或 `exited`。

- 启动：`CREATE_NO_WINDOW`，标准输入为空，标准输出与错误合并后由读取线程逐行处理。在 Windows 上把进程放入设置了“关闭时结束”的作业对象，作业句柄由 worker 持有：worker 无论正常退出还是被结束，OpenOCD 都会随之结束。
- 就绪：Tcl 端口可以连接即为就绪；在此之前进程退出或超过 `startup_timeout_ms`，结束进程并返回 `OPENOCD_START_FAILED`，`details` 带 `exit_code` 和最后 40 行输出。能从输出确定原因时改用已有错误码：找不到指定序列号的探针为 `PROBE_NOT_FOUND`，探针被占用为 `PROBE_BUSY`，连接目标失败为 `TARGET_CONNECT_FAILED`，`details` 同样带输出。
- 就绪后读取 `version`、用 `info commands` 查出可用的内存和寄存器命令、`flash banks`、目标状态，据此确定能力。
- 断开：Tcl `shutdown` → 等 3 秒 → 结束进程 → 等 2 秒 → 强制结束；关闭 Tcl 连接和作业句柄，删除临时目录。可以重复调用。
- 运行中意外退出：发送 `openocd_state`（`exited`，带 `exit_code` 和最后 40 行输出），后端变为未连接；`WorkerClient` 收到后发出 `connection_changed(False)`。Tcl 连接出错按传输错误处理，worker 与 pyOCD 断线时一样断开（`backend.is_transport_error`，worker 不再只认 pyOCD 的异常类型）。
- 只结束本工具启动的进程；不按名称查找或结束其它 OpenOCD。
- `openocd_output`：`lines`（每项 `time`、`text`），每 100 ms 合并发送，每次最多 200 行；超出的行数记在 `dropped`。worker 另保留最后 1000 行供错误报告。

### Tcl 通道

- 请求和应答都以 `\x1a` 结束（已用 OpenOCD 0.12.0 核对）。一次只有一条命令在等待应答，由 worker 的目标线程发出；默认超时 10 秒，Flash 操作按大小放宽。
- 每条命令用 `catch` 包装，分别取回返回码和结果；返回码非 0 为 `OPENOCD_COMMAND_FAILED`，`details` 带 `command` 和输出。
- OpenOCD 会把每条 Tcl 命令的结果再写一遍到日志。工具的应答带 `#rpc#` 标记，从 `openocd_output` 中去掉，控制台只显示命令结果本身。
- 实现后端接口时按可用命令选择：读内存优先 `read_memory`，否则解析 `mdw` / `mdb` 的输出，大块读用 `dump_image` 到临时文件；写内存优先 `write_memory`，否则 `mww` / `mwb`，大块用 `load_image`；寄存器优先 `get_reg`，否则解析 `reg`；状态用 `[target current] curstate`；控制用 `halt`、`resume`、`reset run`、`reset halt`；烧录用 `flash write_image erase`，校验仍由工具逐字节读回。
- 内存图取自同名 pyOCD 目标的定义（只读取定义，不打开 pyOCD 会话）；Flash 区域只有被 `flash banks` 覆盖时才可烧录。没有对应定义时内存图为空。

### 控制台 openocd_command

请求 `{"command": "flash banks"}`，命令最多 4096 字符，超时 60 秒。结果 `{"command": …, "code": 0, "output": "…", "elapsed_ms": 3}`；Tcl 返回码非 0 时 `code` 为 1，仍是正常结果（控制台要显示错误内容），不是 `error` 事件。只有 OpenOCD 后端已连接时可用，否则 `OPENOCD_NOT_ACTIVE`。作为前台命令执行，前后与 `control` 一样暂停和恢复 RTT、变量采样；`owner` 为 `gdb` 时也允许。

输入 `shutdown` 会结束进程：OpenOCD 0.12.0 先回一个不完整的应答再退出（已核对），这条命令以传输错误结束（`error` 事件，`connected:false`），随后是 `openocd_state` 的 `exited`（`reason:process_exit`），与意外退出相同。

## 能力

`info.capabilities` 继续决定界面开放哪些功能。新增 `gdb`（可启动 GDB 服务）和 `console`（OpenOCD 控制台）。

| 能力 | pyOCD 后端 | OpenOCD 后端 |
| --- | --- | --- |
| `program`、`verify`、`erase_range`、`erase_all`、`restore`、`multi_image` | 有 | 只有 `flash banks` 覆盖目标的 Flash 区域时 |
| `read`、`write`、`backup`、`compare` | 有 | 有内存图且有读写命令时 |
| `control` | 有 | 有 |
| `rtt`、`watch` | 有 | 有内存图且有读写命令时 |
| `core_snapshot`、`read_mmio` | 有 | 同上，快照另需寄存器命令 |
| `gdb` | 有 | 有 |
| `console` | 无 | 有 |

开发机上 OpenOCD 0.12.0 的 `target/nordic/nrf54l.cfg` 没有为 RRAM 定义 flash bank，所以 nRF54L15 经 OpenOCD 连接时不能烧录和擦除，界面说明原因并建议使用 pyOCD 后端。以后的 OpenOCD 版本或用户的目标配置定义了 flash bank 时，能力随之开放。

`info` 在 OpenOCD 后端中：`backend` 为 `OpenOCD 0.12.0`，`backend_id` 为 `openocd`，另带 `openocd`：`executable`、`version`、`pid`、`tcl_port`、`gdb_port`、`interface`、`target_config`、`flash_banks`、`commands`（可用的内存与寄存器命令）。

## 模拟

- 模拟后端提供 `gdb` 能力：`gdb_start` 在指定端口启动一个只实现最少 GDB 远程协议报文的服务（读写寄存器和内存、暂停与继续、分离），数据来自模拟目标，用于验证状态、所有权和客户端识别。
- `backend:"openocd"` 在模拟模式下启动模拟 OpenOCD 进程（`python -m daplink_tools.backends.openocd_sim`，打包后为主程序的隐藏参数），它接受相同的命令行、按 OpenOCD 的格式输出日志、提供 Tcl 端口和 GDB 端口，内存与模拟后端一致；用场景参数模拟启动失败、探针被占用、运行中退出、没有 flash bank 等情况。真实 OpenOCD 不会被模拟进程替代。

## 错误码

沿用 [多探针接口](probe-api.md#错误和信号) 中 error 事件的 `code` 和 `details`。F6 新增：

| code | 场景 | details |
| --- | --- | --- |
| `TARGET_OWNED_BY_GDB` | GDB 服务持有目标时的目标命令 | `command` |
| `TARGET_IN_USE` | 启动 GDB 服务时 RTT 或变量采样仍在进行 | `rtt`、`watch` |
| `GDB_UNSUPPORTED` | 后端没有 `gdb` 能力，或参数不被该后端支持 | `backend`、`reason` |
| `GDB_ALREADY_RUNNING` | 服务已在运行 | `port` |
| `GDB_PORT_IN_USE` | 端口被占用 | `port` |
| `GDB_STOP_TIMEOUT` | pyOCD 调试线程尚未退出，目标仍由 GDB 持有 | 无 |
| `OPENOCD_START_FAILED` | 进程未能就绪 | `exit_code`、`output` |
| `OPENOCD_CONFIG_INVALID` | 配置文件不存在、路径越界、不支持的连接选项 | `field`、`value` |
| `OPENOCD_COMMAND_FAILED` | 后端内部的 Tcl 命令失败 | `command`、`output` |
| `OPENOCD_NOT_ACTIVE` | 当前不是 OpenOCD 后端或未连接 | 无 |

找不到 OpenOCD 程序时 `connect` 返回已有的 `PROBE_DRIVER_UNAVAILABLE`（`details.backend` 为 `openocd`），与驱动缺失的含义一致；`BACKEND_UNSUPPORTED`、`PROBE_NOT_FOUND`、`PROBE_BUSY`、`TARGET_CONNECT_FAILED` 含义不变。

## 界面

- 设备页增加“调试服务”：GDB 服务的启动和停止、端口、“只允许本机连接”、状态（监听中 / 已连接的客户端 / 已停止），以及可复制的连接方式：`target extended-remote localhost:3333`，和 VS Code Cortex-Debug 的 `launch.json` 片段（`servertype: external`）。
- 启动时 RTT 或变量采样在进行：确认后先停止它们再启动。GDB 服务运行时窗口显示横幅“GDB 服务正在使用目标”，其它页面需要目标的操作不可用并说明原因；文件比对、打开快照等离线功能不受影响。有客户端连接时断开连接或关闭窗口要确认。
- 连接设置增加“后端：pyOCD / OpenOCD”。选 OpenOCD 时，本机设置中填写程序位置、接口配置、目标配置和额外命令，显示检测到的版本。能力不足的功能按 `capabilities` 禁用并写明原因。
- OpenOCD 后端时设备页另有“控制台”：显示进程输出和命令结果，输入框带历史。
- 实际布局见 [桌面界面设计](ui-design.md#调试服务与-openocd)。本机设置（`settings.local.json` 的 `ui.openocd`）保存程序位置、接口配置、目标配置和额外命令（程序位置在工具根目录内时按相对路径保存，见[路径的保存方式](ui-design.md#路径的保存方式)；配置文件原样保存）；项目配置的 `connection.openocd` 只保存脚本目录内的相对路径，打开项目配置时其它内容一律忽略。`discover` 带上本机设置的程序位置（`{"openocd": {"executable": …}}`），修改程序位置后自动重新查找。

## 默认选择

| 项目 | 默认 | 理由 |
| --- | --- | --- |
| pyOCD 的 GDB 服务 | pyOCD 自带 GDBServer，运行在 worker 已有的会话上 | 不启动第二个程序打开同一探针；与烧录共用页缓冲修正 |
| 端口 | 3333，只监听本机 | 与 OpenOCD 和常见 IDE 配置一致；GDB 能读写全部内存，不对网络开放 |
| 所有权 | GDB 服务运行期间独占目标 | pyOCD 的 GDB 线程与 worker 线程不共用锁；RTT 与 GDB 共用列为高级版本 |
| 客户端断开后 | 继续监听 | 调试时经常重新连接 |
| semihosting | 关闭 | 打开后目标会在断点处等待主机；需要时以后开放 |
| OpenOCD 位置 | 自动查找，可在本机设置中指定 | 常见安装位置无需配置 |
| OpenOCD 配置 | CMSIS-DAP 接口 + `adapter serial` + 按目标查表 | DAPLink 必须显式选择 CMSIS-DAP；序列号保证用的是选中的探针 |
| OpenOCD 烧录 | 只在有 flash bank 时开放 | 当前 OpenOCD 的 nRF54L 配置没有为 RRAM 定义 flash bank；不自行拼凑写入算法 |
| 程序路径与额外命令 | 只存本机设置 | 打开项目配置不会启动程序或执行 Tcl |
| 进程回收 | 作业对象 + `shutdown` → 结束 → 强制结束 | worker 异常退出也不会留下占用探针的 OpenOCD |
| OpenOCD 的 GDB 端口 | 启停时以附加方式重启进程 | `gdb port` 只能在初始化前设置；附加方式不复位目标 |

## 本期不做

- GDB 与 RTT、变量采样同时使用（同一后端会话内的共用，开发计划中的高级版本）。
- 多核、每核一个 GDB 端口；semihosting、SWO / SWV；OpenOCD 的 RTT 服务器。
- OpenOCD 驱动 J-Link 等其它调试器；为 nRF54L 的 RRAM 自写烧录算法。
- 非本机 GDB 连接的认证；OpenOCD 监听网络。
- 启动外部 GDB 或 IDE、生成完整的 IDE 工程配置（只提供片段）。

## 测试与验收

worker（模拟，不需要硬件）：

- 所有权：`owner` 为 `gdb` 时逐类核对允许和拒绝的命令，拒绝时不访问目标；`gdb_start` 在 RTT、变量采样进行时返回 `TARGET_IN_USE`。
- GDB 服务：启动、端口被占用（测试先占用端口）、端口 0 自动选择、重复启动、停止可重复；用 TCP 客户端连接和断开，`gdb_state` 依次为 `listening`、`attached`、`listening`；有客户端时 `disconnect` 结束服务；worker 退出时结束服务。本机装有 arm-none-eabi-gdb 时，用它连接模拟服务读取寄存器和内存后分离；没有时跳过。
- OpenOCD（模拟进程）：启动命令行逐项核对；就绪、启动失败（退出码和输出）、超时、按输出归类的错误码；Tcl 应答被拆开或合并到达；命令失败；运行中退出时的 `openocd_state` 与连接状态；断开顺序（`shutdown` 无响应时结束和强制结束）；在 Windows 上结束 worker 后模拟进程也结束；按 `flash banks` 决定能力；内存读写的两种实现；`gdb_start` / `gdb_stop` 的重启与客户端识别；控制台。
- 真实 OpenOCD 程序（不接探针，`noinit`）：版本检测和 Tcl 收发；未安装时跳过。
- 发现：`backends`、OpenOCD 驱动状态、`held_by`；`openocd` + `jlink` 被拒绝。

界面（模拟 worker，离屏渲染）：调试服务的各状态、横幅与禁用说明、启动前停止采集的确认、后端选择与 OpenOCD 设置（只存本机）、能力不足时的说明、控制台；深浅主题截图。

## 批次

| 批次 | 内容 | 状态 |
| --- | --- | --- |
| A 契约（本文） | 接口和样例 | 完成（2026-12-22） |
| B 实现 | 后端：所有权检查、GDB 服务（pyOCD、模拟）、OpenOCD 进程与后端、模拟 OpenOCD、发现与路由。界面：设备页的调试服务与控制台、连接设置的后端选择、横幅与能力 | 完成（2026-12-22） |
| C 接通 | 模拟模式端到端：GDB 客户端连接与断开、所有权切换；OpenOCD 模拟进程的连接、读内存、RTT、GDB、断开与回收 | 完成（2026-12-22） |
| D 验证 | 完整回归；更新 README、architecture、ui-design、development-plan、probe-api；截图；记录实机待验证项 | 完成（2026-12-22，实机部分见下） |

## 实机验证

2026-12-24，CMSIS-DAP（LCKFB）+ nRF54L15，pyOCD 0.45.1，经真实 worker 以 `attach` 连接，不复位、不写入：

- 启动服务（端口 0 自动选择）；arm-none-eabi-gdb 14.3 连接、读寄存器和内存、单步、断开，断开后目标恢复运行（睡眠）。
- 原始 RSP 客户端：硬件断点命中，`continue` 与中断；`gdb_state` 依次为 `listening`、`attached`（带对端地址）、`listening`。
- 有客户端时停止服务：客户端连接立即关闭，目标恢复运行，`owner` 回到 `tool`；随后读内存、开始和停止 RTT 采集正常，同一端口可立即再次启动。
- 停止服务后、断开重连后，DEMCR 的 HardFault 向量捕获都回到启动前的值（关闭）。
- 打包后的 `DAPLinkTools.exe` 自带的 worker 同样通过上述 GDB 连接流程。
- 测试中曾有一次 GDB 连上时 CPU 停在 HardFault 入口（被向量捕获暂停）：前一个客户端断开、目标恢复约 1 秒后发生，之后固件自行恢复为睡眠。多次暂停正在运行无线协议的固件可能触发它自己的故障处理；与 GDB 服务无关的固件行为未作进一步分析。
- 修复前：启动即失败（`'NRF54L15' object has no attribute 'ap'`）；有客户端时停止，目标停在暂停，客户端线程要等 GDB 再发包或断开才退出并恢复目标；停止后乃至断开重连后，HardFault 向量捕获仍然开启。见 [pyOCD 后端](#pyocd-后端)。

## 实机待验证

- pyOCD GDB 服务：VS Code Cortex-Debug（external）连接。按 1.12.1 的实现核对：attach 先 `target-select extended-remote`，再 `monitor halt`（已用模拟目标测试，命令在服务的核上执行）；断开时暂停、删除断点后 `target-detach`；“重启”和“Reset device”发送 `monitor reset halt`。用法见 [README](../README.md#gdb-调试)。`load`（页缓冲修正生效）和 `monitor reset halt`（会改写固件、复位目标，验证时未执行）。
- OpenOCD 0.12.0（本机为 sysprogs 构建）+ DAPLink：`adapter serial` 能否选中指定探针、`attach` 是否不暂停目标、初始化后有哪些内存和寄存器命令（`read_memory`、`get_reg`）、寄存器名称、GDB 连接与断开的输出文字、重启进程开关 GDB 端口的用时与对目标的影响。
- OpenOCD 持有探针时 pyOCD 的枚举（Windows 上 CMSIS-DAP v2 的独占）和 `held_by` 的显示；从 OpenOCD 切回 pyOCD 时探针能否立即打开。
- 结束 worker（任务管理器）后 OpenOCD 进程是否随之结束、探针能否再次打开。
- 探针被占用、序列号不对、目标未供电时 OpenOCD 的输出能否归为正确的错误码。
- 经 OpenOCD 后端的 RTT、变量采样的速度与 pyOCD 对比。
- 真实 OpenOCD 的 `dump_image`、`load_image`（16 KiB 以上的读写用）在初始化之后是否可用；拔出探针时 OpenOCD 的表现（预计是命令失败而不是进程退出，会显示为 `OPENOCD_COMMAND_FAILED`）。
- 写入时保留擦除块内其它数据的前提是 OpenOCD 的 Flash 扇区与 pyOCD 定义的块大小一致；有 flash bank 的目标配置上需要核对。
- 模拟 OpenOCD 每次因 `gdb_start` / `gdb_stop` 重启时内存回到初值；真实目标的内存不受重启影响。
