# 串口接口约定

状态：F5 接口 v1（2026-12-22）：批次 A–D 完成，在模拟模式下验证（模拟端口 `SIM-UART0`、pyserial 的 `loop://`、替身端口）；实机验证见[实机待验证](#实机待验证)。字段含义有变化时，先改本文和样例。功能范围和完成标准见 [开发计划](development-plan.md) 的 F5 行；同属 F5 的自动验证见 [自动验证接口](flow-api.md)。

样例：[examples/serial-api.json](../examples/serial-api.json)。worker 的 JSON 行协议仍是 `protocol=1`，本期新增命令、事件和一条独立的处理通道（见[调度](#调度)）。时间与 RTT 相同：`received_at`、`time` 为 UTC ISO 8601 毫秒，`monotonic` 只用于同一进程内排序。

## 分工

| 功能 | worker 命令 / 事件 | 模块 | 需要连接目标 |
| --- | --- | --- | --- |
| 端口列表 | `serial_ports` | `serialport/ports.py` | 否 |
| 打开、关闭、修改设置 | `serial_open`、`serial_close`、`serial_set` | `serialport/session.py`、`serialport/manager.py`、`serialport/config.py` | 否 |
| 发送 | `serial_send` | 同上 | 否 |
| 状态 | `serial_status`；事件 `serial_state` | 同上 | 否 |
| 数据 | 事件 `serial_data`、`serial_gap`、`serial_warning` | 同上 | 否 |
| 记录 | `serial_record`；事件 `serial_record` | 复用 `rtt/recording.py`、`rtt/textlog.py`（可指定前缀和数据来源）；串口的文件头和状态行在 `serialport/textlog.py` | 否 |
| 模拟端口 | `SIM-UART0`（只在 `--demo` 下出现，见[端口列表](#端口列表-serial_ports)） | `backends/demo_uart.py`，输出跟随模拟目标 | 否 |

包名用 `serialport`，不用 `serial`，避免与 pyserial 的顶层包同名。

串口由 worker 进程持有，但与目标调试会话无关：不打开探针，不进入目标操作队列，烧录、备份等长任务进行时照常收发。放在 worker 而不是界面进程，是因为自动验证要在同一条时间线上对照烧录、复位、RTT 和串口；命令行可以不经界面复用；记录与 RTT 共用同一套代码。

依赖：pyserial 3.5（新增运行依赖，纯 Python）。缺少或加载失败时，`serial_ports` 的 `driver.state` 为 `missing_dependency` 或 `load_failed`，其它串口命令返回 `SERIAL_DRIVER_UNAVAILABLE`，不影响其它功能。

## 调度

- worker 的请求读取线程见到 `serial_` 开头的命令时，交给串口命令线程处理，不放入目标操作队列。结果和错误仍是带 `id` 的 `result` / `error` 事件，`command` 为原命令。
- 串口命令都在有限时间内结束：打开最多约 2 秒，发送受 `write_timeout_ms` 限制。`cancel` 对串口命令无效。
- 每个打开的端口有自己的读取线程。数据事件与 RTT 数据事件一样进入有上限的输出队列（见[数据](#数据-serial_data)）。
- 界面侧：`WorkerClient` 新增 `serial_request(command, params) -> str | None`（返回请求 ID，worker 未就绪时为 None）和 `serial_event: Signal(dict)`。所有 `serial_*` 事件，以及 `command` 以 `serial_` 开头的 `result` / `error`，都由 `serial_event` 发出。串口请求不计入 `busy`，前台任务进行中也可以提交。
- worker 退出时关闭全部端口并结束记录（与 RTT 相同，未保留的记录按规则清理）。界面重启 worker 后不自动重新打开，显示“工作进程已重启，端口已关闭”。

## 端口列表 serial_ports

请求无参数。结果：

```json
{
  "driver": {"state": "available", "version": "3.5", "code": null, "message": ""},
  "ports": [
    {
      "port": "COM25",
      "description": "USB 串行设备",
      "manufacturer": "Microsoft",
      "kind": "usb",
      "vid": 3368,
      "pid": 516,
      "serial_number": "LCKFB-V1.0.2-139738014532225438713979620560",
      "location": "1-4:x.1",
      "probe": {"probe_type": "cmsisdap", "probe_id": "LCKFB-V1.0.2-139738014532225438713979620560"},
      "open": false
    }
  ]
}
```

- `kind`：`usb`（有 USB VID/PID）、`simulated`（模拟模式的端口）或 `other`（主板串口、虚拟串口对等）。
- `probe`：端口的 USB 序列号与 worker 最近一次 `discover` 找到的某个探针的完整序列号相同（DAPLink 的虚拟串口与探针是同一个 USB 设备）时，给出该探针的 `probe_type` 和 `probe_id`；否则为 null。只比较完整序列号，不按前缀或描述猜测。
- `open`：本 worker 已打开该端口。
- 端口按名称中的数字排序（COM3 在 COM25 之前）。列出端口不打开端口。
- 模拟模式（`--demo`）只列出一个模拟端口 `SIM-UART0`，不访问真实串口。它的 USB 序列号与模拟 CMSIS-DAP 探针相同，输出跟随模拟目标：复位后开始运行时打印启动行，收到的每一行按样例 `simulated_port` 的规则回应一行。

## 打开 serial_open

| 配置 | 默认值 | 约束与含义 |
| --- | --- | --- |
| `port` | 必填 | 端口名，如 `COM25`；只按名称打开，不按描述匹配 |
| `baudrate` | `115200` | 50–12000000 的整数；驱动不接受时返回 `SERIAL_CONFIG_REJECTED` |
| `bytesize` | `8` | 5、6、7、8 |
| `parity` | `"none"` | `none`、`even`、`odd`、`mark`、`space` |
| `stopbits` | `1` | 1、1.5、2 |
| `flow_control` | `"none"` | `none`、`rtscts`、`xonxoff` |
| `dtr` / `rts` | `true` / `true` | 打开后的输出线状态；`flow_control` 为 `rtscts` 时 RTS 由硬件控制，忽略 `rts` |
| `encoding` | `"utf-8"` | Python 编码名，如 `gbk`；增量解码，坏字符替换，原始字节始终保留 |
| `newline` | `"lf"` | 文本按什么分行：`lf` 与 RTT 相同，只有 LF 结束一行，CR 去掉；`any` 时 CR、LF、CRLF 都结束一行（CRLF 只算一次） |
| `auto_reopen` | `true` | 端口消失或读写出错后每秒检查一次，同名端口重新出现时（USB 端口还要求序列号相同）用相同设置重新打开 |
| `write_timeout_ms` | `1000` | 100–10000；每块写入的超时 |
| `record_dir` 等 | 与 RTT 相同 | `record_dir`、`record_keep`、`record_text`、`record_raw`、`record_max_bytes`、`record_max_files`、`record_min_free_bytes`，默认值和约束见 [RTT 后端](rtt-backend.md#命令契约)；`record_dir` 为空时不写文件 |

结果为状态快照（见下）。未知配置项、布尔冒充整数都拒绝。

- 同一端口已由本 worker 打开：`SERIAL_ALREADY_OPEN`。修改设置用 `serial_set`。
- 同时最多打开 4 个端口，超过时 `SERIAL_LIMIT`。界面本期只显示一个端口；其余供自动验证和以后的多端口视图使用。
- 端口不存在：`SERIAL_PORT_NOT_FOUND`；被其它程序占用或拒绝访问：`SERIAL_PORT_BUSY`。
- 打开成功后从这一刻开始接收；打开前驱动缓冲中已有的数据先丢弃（`reset_input_buffer`），避免把上一次会话的残留当作新输出。

## 状态快照与 serial_state

`serial_status` 带 `port` 时返回该端口的快照；不带时返回 `{"ports": [...]}`，包含所有打开过、仍保留记录信息的端口。`serial_state` 事件在打开、关闭、断开、重新打开、出错和修改设置时发出，内容是完整快照。

| 字段 | 含义 |
| --- | --- |
| `port` | 端口名 |
| `state` | `closed`、`open`、`disconnected`（等待重新打开）、`error`（不再重试） |
| `reason` | 最近一次变化的原因：`user`、`unplugged`、`io_error`、`reopened`、`settings`、`worker_exit` |
| `error` | 出错时的说明，否则为空字符串 |
| `stream_id` | 每次 `serial_open` 新生成；重新打开不变 |
| `generation` | 从 1 开始，每次自动重新打开加 1 |
| `sequence` | 本次打开中最后一个数据事件的序号 |
| `config` | 规范化后的设置 |
| `device` | 打开时端口的 `description`、`kind`、`vid`、`pid`、`serial_number`、`location` |
| `rx_bytes` / `tx_bytes` | 本次打开累计收、发字节 |
| `signals` | 输入线 `cts`、`dsr`、`ri`、`cd`（读不到为 null）和当前的 `dtr`、`rts` |
| `opened_at` | 本次打开的时间 |
| 记录字段 | `recording`、`record_path`、`record_keep`、`record_text`、`record_raw`、`record_bytes`、`record_files`、`record_error`，含义与 RTT 相同 |
| `time` | 快照时间 |

`serial_close` 之后快照保留到同一端口下次打开或 worker 退出，便于关闭后“保存日志”。

## 数据 serial_data

```json
{"event":"serial_data","port":"COM25","stream_id":"7f3c…","generation":1,"sequence":42,"direction":"rx","received_at":"2026-12-22T02:15:03.120+00:00","monotonic":1834.217,"data_b64":"W0lORl0gYm9vdA0K","text":"[INF] boot\r\n"}
```

- 读取线程每次最多读 4096 字节；数据持续到达时约每 20 ms 发一个事件。`received_at` 是这块数据读到的主机时间。
- `text` 是按 `encoding` 增量解码的结果，可能为空（多字节字符跨块）；停止或修改编码时可能有原始字节为空、`decoder_flush:true` 的尾部事件。`text` 保留 CR 和控制字符，分行和清理由显示与记录按 `newline` 处理。
- `sequence` 在同一 `stream_id` 内递增，可发现显示缺口。
- 发出的数据不作为事件返回给界面（界面自己回显，与 RTT 相同），只写入记录；自动验证发出的数据由 `flow_step` 事件告知界面。
- 输出队列中串口与 RTT 的数据事件各自最多暂存 256 个；串口满时丢弃新的显示事件，汇总为 `serial_gap`：`port`、`stream_id`、`reason:"consumer_slow"`、`dropped_events`、`dropped_bytes`。记录先于事件发送，显示丢包不影响本地记录。
- `serial_warning`：`port`、`stream_id`、`code`、`message`，用于记录文件失败等不影响接收的问题。

## 发送 serial_send

请求：`port`，以及 `text` 或 `data_b64` 二选一（严格 Base64）。`text` 按端口的 `encoding` 编码，不自动加换行；需要 CR/LF 时由调用方加上。一次最多 65536 字节，要求状态为 `open`，否则 `SERIAL_NOT_OPEN`。

按每块最多 1024 字节写入，每块受 `write_timeout_ms` 限制。结果：

```json
{"port":"COM25","written":1024,"requested":3000,"complete":false,"remaining_b64":"…","uncertain_bytes":1024}
```

只有流控停住（对方拉低 CTS 或发来 XOFF）时才会写不完。超时那一块可能已经发出一部分，驱动不报告具体数量，所以 `written` 只计已确认的块，`uncertain_bytes` 是超时那一块的长度。调用方决定是否补发 `remaining_b64`；直接重发可能造成重复。写入出错（端口消失）返回 `SERIAL_IO_ERROR`，端口进入 `disconnected`。

## 修改设置 serial_set

请求：`port`，加上要改的任意几项：`baudrate`、`bytesize`、`parity`、`stopbits`、`flow_control`、`dtr`、`rts`、`encoding`、`newline`、`auto_reopen`、`write_timeout_ms`。立即生效，端口不关闭；结果为快照，并发送 `reason:"settings"` 的 `serial_state`。改编码或分行方式前先输出未完成的行和解码器尾部。记录相关的设置不能在打开后修改，保留与否用 `serial_record`。

## 关闭 serial_close

请求：`port`。关闭端口和记录文件，快照进入 `closed`。重复关闭不报错。端口正被自动验证使用时返回 `SERIAL_IN_USE`，等流程结束或取消后再关。

## 断开与重新打开

- 端口消失（拔出 USB、DAPLink 重新枚举）或读写出错时进入 `disconnected`，读取线程停止，记录写入一条说明。
- `auto_reopen` 为 true 时每秒检查一次；端口回来后用原设置重新打开，`generation` 加 1，`stream_id` 和记录文件不变，状态回到 `open`、`reason:"reopened"`。
- 为 false 或重新打开被拒绝（如已被其它程序占用）时，`disconnected` 保持并在 `error` 中说明原因；用户可关闭后重新打开。
- DAPLink 的虚拟串口与探针同属一个 USB 设备，探针断线时串口通常一起消失。串口的断开与重新打开不影响目标连接，目标的连接、断开、烧录和 RTT 重连也不改变串口状态。

## 记录

记录规则与 RTT 相同（见 [RTT 后端](rtt-backend.md#文件保留与文本格式)）：`record_dir` 非空时在打开时创建文件，`record_keep=false` 时带 `.part`，`serial_record {"port":…, "keep":…}` 在打开期间和关闭后都可以切换，下次打开同一端口或 worker 正常退出时清理未保留的文件，锁文件保护正在使用的记录。

- 文件名：`serial-<端口>-YYYYMMDD-HHMMSS-<id8>.log` / `.jsonl`，端口名中文件名不允许的字符换成 `_`；后续卷加 `-002` 等。界面默认目录 `<工具目录>\serial`（`paths.default_serial_dir()`，新增），后端只用调用方给出的目录。
- `.jsonl` 每卷第一行是 `serial_record_header`：`version:1`、`port`、`stream_id`、`volume`、`started_at`、`tool_version`、`config`、`device`。之后依次是收到的 `serial_data`、实际写出的发送数据（`direction:"tx"`，没有 `sequence`，二进制片段带 `binary:true`），以及写文件期间的 `serial_state`、`serial_warning`、`serial_record`。`serial_gap` 不写入。
- `.log` 为 UTF-8 无 BOM、LF 行尾，每卷有 `#` 说明行（端口、设置、开始时间与时区、卷号）。数据行与 RTT 相同：`日期 时间`、两空格、五字符的列、内容。串口没有通道号：接收列为五个空格，发送为 `   › `，提示为 ` ·   `。分行、ANSI 和控制字符的清理、4000 字符拆行、空闲 1 秒写出未完成的行都与 RTT 相同，分行按端口的 `newline`。

```text
2026-12-22 10:15:03.120       [INF] boot
2026-12-22 10:15:05.002     › status
2026-12-22 10:15:05.010       OK
2026-12-22 10:15:06.500   ·   端口已断开：COM25，等待重新打开
```

## 错误码

沿用 [多探针接口](probe-api.md#错误和信号) 中 error 事件的 `code` 和 `details`。F5 串口新增：

| code | 场景 | details |
| --- | --- | --- |
| `SERIAL_DRIVER_UNAVAILABLE` | pyserial 缺失或加载失败 | `message` |
| `SERIAL_PORT_NOT_FOUND` | 打开时端口不存在 | `port` |
| `SERIAL_PORT_BUSY` | 被其它程序占用或拒绝访问 | `port` |
| `SERIAL_CONFIG_REJECTED` | 驱动不接受的设置（如波特率） | `port`、`field` |
| `SERIAL_ALREADY_OPEN` | 重复打开 | `port` |
| `SERIAL_LIMIT` | 超过同时打开的上限 | `limit` |
| `SERIAL_NOT_OPEN` | 发送或修改设置时端口未打开 | `port`、`state` |
| `SERIAL_IO_ERROR` | 发送时端口出错；打开时驱动报告的其它错误（端口列表中有该端口，但不属于占用或设置被拒） | `port` |
| `SERIAL_IN_USE` | 关闭自动验证正在使用的端口 | `port` |

参数范围、类型错误与现有命令一样，不带 code。

## 界面

- 导航第 7 项由“RTT”改为“终端”（Ctrl+7 不变），标题行用分段切换“RTT / 串口”。两者各自保留显示内容、设置、发送历史和记录状态，切换不影响后台接收。导航栏放不下第十项。
- 串口视图复用 RTT 终端的显示、过滤、HEX 视图、时间戳、发送栏（换行符、文本/HEX）、完整日志导出和独立窗口。
- 端口列表显示端口名、描述和匹配的探针，当前探针的虚拟串口标为“当前探针”，没有记住的端口时默认选它。打开后标题显示 `COM25 · 115200 8N1`；断开时显示等待重新打开。
- 实际布局见 [桌面界面设计](ui-design.md#串口终端)。

## 默认选择

| 项目 | 默认 | 理由 |
| --- | --- | --- |
| 端口由谁持有 | worker 进程中的独立线程 | 自动验证在同一时间线上对照串口与 RTT、烧录、复位；命令行可复用；不进入目标操作队列，烧录时照常收发 |
| 串口库 | pyserial 3.5 | worker 不导入 Qt；纯 Python；`loop://` 便于无硬件测试 |
| 默认端口 | 当前探针的虚拟串口（USB 序列号相同） | 最常见的接法；没有时不自动选其它端口 |
| 线路设置 | 115200 8N1，无流控 | 多数固件的默认 |
| DTR / RTS | 打开时置位 | 与常见终端一致；部分 USB CDC 固件要 DTR 才输出；可随时修改 |
| 编码与分行 | UTF-8，只按 LF 分行 | 与 RTT 一致；可选 GBK 和 `any` |
| 断开后 | 自动重新打开，沿用同一记录 | USB 重新枚举（拔插、固件更新）后继续，不丢上下文 |
| 记录 | 打开即写，保留规则与 RTT 相同；目录 `<工具目录>\serial` | 和 RTT 日志的行为、格式一致 |
| 同时打开 | 最多 4 个 | 覆盖常见的多 UART；限制线程和事件量 |

## 本期不做

- break 信号（部分 DAPLink 固件收到 break 会复位目标）、RS-485 方向控制、9 位数据、非标准波特率除数。
- 按协议解析帧（SLIP、COBS、Modbus 等）和数值曲线（数值观察用变量页）。
- 网络串口（RFC 2217、TCP）。
- 界面同时显示多个端口；发送文件、定时发送和发送宏。

## 测试与验收

后端（不需要硬件）：

- 用 pyserial 的 `loop://` 端口：打开、发送后收到回显、跨块的 UTF-8 与 GBK 解码、`newline` 两种分行、ANSI 序列；修改波特率和编码后继续收发。
- 端口列表：用构造的端口信息核对 `kind`、排序和与探针的完整序列号匹配（前缀相同、大小写不同都不算）。
- 断开与重新打开：替身端口在读写时抛出异常，状态进入 `disconnected`；端口重新出现后 `generation` 加 1，记录文件不变；`auto_reopen` 为 false 时不重试。
- 记录：文件名、说明行、JSONL 头、`.part`、关闭后保留切换、分卷和清理，与 RTT 记录测试相同的场景。
- 调度：前台长任务（替身的慢速命令）进行中，串口命令照常返回、数据照常发送。
- 输出队列：串口数据事件超过上限时汇总为 `serial_gap`，RTT 和命令结果不受影响。
- 发送：分块、流控停住时的部分写入（替身端口模拟超时）、`SERIAL_NOT_OPEN`、`SERIAL_IO_ERROR`。
- 模拟端口：模拟目标复位后输出启动行，回显发送的文字。
- 虚拟串口对（如 com0com 的 COM7 / COM8）互相收发：本期没有自动测试，列入[实机待验证](#实机待验证)。

界面（模拟 worker，离屏渲染）：终端页切换、选择端口并打开、收发与回显、HEX 视图、记录与保存日志、断开与重新打开的状态、worker 重启后端口关闭、项目配置与界面设置的往返；深浅主题截图。

## 批次

| 批次 | 内容 | 状态 |
| --- | --- | --- |
| A 契约（本文） | 接口和样例 | 完成（2026-12-22） |
| B 实现 | 后端：`serialport/`、worker 的串口通道、输出队列、记录前缀与来源、模拟端口。界面：终端页的串口视图、`WorkerClient` 的串口请求与事件 | 完成（2026-12-22） |
| C 接通 | 模拟模式端到端：模拟端口与模拟目标联动、记录与导出；本机虚拟串口对 | 完成（2026-12-22）；虚拟串口对没有做自动测试，列入实机待验证 |
| D 验证 | 完整回归；更新 README、architecture、ui-design、development-plan；截图；记录实机待验证项 | 完成（2026-12-22，实机部分见下） |

## 实机待验证

- DAPLink 虚拟串口（本机为 COM25，VID 0x0D28 / PID 0x0204）：115200 到 1 Mbps 的完整性；烧录、RTT 采集、变量采样同时进行时串口不丢数据；探针拔插和固件更新后的自动重新打开；DTR / RTS 对这款 DAPLink 是否有作用。
- USB 转串口（本机 COM3 为 CH343）：2–3 Mbps 下的读取延迟和丢包；DTR / RTS 是否接到目标的复位脚。
- 端口被其它程序占用时，中文 Windows 上的错误文字能否归为 `SERIAL_PORT_BUSY`。
- 长时间（数小时）记录的分卷、磁盘空间下限和事件量。
- 虚拟串口对（com0com 等）两端互相收发，作为不接设备时的真实驱动测试。
