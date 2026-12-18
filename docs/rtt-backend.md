# RTT 后端与协议

RTT 采集后端、命令行、模拟固件和桌面终端页已实现。本文说明后端协议；日志保留、记录设置与完整日志导出已在桌面页面接入，见 [记录功能接入清单](rtt-recording.md#界面侧接入)。测试使用模拟内存和进程，不连接实机。

## 快速运行

在仓库根目录运行，无需启动桌面窗口：

```powershell
# 模拟双上行通道、下行回显，记录 5 秒后退出
.\.venv\Scripts\python.exe -m daplink_tools.rtt.cli --demo --duration 5 --send hello --record-dir logs\rtt-demo

# 输出结构化事件；通道 0 是终端，通道 1 每秒生成心跳
.\.venv\Scripts\python.exe -m daplink_tools.rtt.cli --demo --duration 3 --json

# 只枚举真实 CMSIS-DAP 探针，不连接目标
.\.venv\Scripts\python.exe -m daplink_tools.rtt.cli --list
```

重新安装项目后也可使用 `.\.venv\Scripts\daplink-rtt.exe`。以下命令会连接真实目标，须将序列号和 ELF 替换为实际值；本阶段未执行：

```powershell
.\.venv\Scripts\python.exe -m daplink_tools.rtt.cli --probe "完整探针序列号" --target nrf54l --frequency 10000000 --elf path\to\firmware.elf --record-dir logs\rtt

# 已知控制块地址时优先使用确切地址；不知道时可限定 RAM 搜索范围
.\.venv\Scripts\python.exe -m daplink_tools.rtt.cli --probe "完整探针序列号" --address 0x20010000
.\.venv\Scripts\python.exe -m daplink_tools.rtt.cli --probe "完整探针序列号" --scan-start 0x20000000 --scan-size 0x40000
```

命令行默认持续监视到 Ctrl+C；`--channel` 可重复选择上行通道，`--send` 就绪后发送一次文本并添加 LF，`--send-hex` 发送原始字节且不添加换行。两者互斥；单次最多 64 KiB，空间不足时逐次补发。默认文本输出混合所选通道，分辨通道请用 `--json`。`--duration` 限制总运行时长，退出时未发送完成则返回非零。

桌面和命令行默认日志目录为 `<工具根目录>/rtt`，首次开始记录时自动创建。`paths.py` 统一计算路径：源码检出取仓库根目录，打包/普通安装取 Python 或工具可执行文件所在目录，不使用当前工作目录或打包的临时解压目录。命令行 `--record-dir` 可覆盖目录，`--no-record` 可关闭记录，两者互斥。worker API 的空 `record_dir` 仍不记录；默认目录由调用入口传入。显式设置的自定义目录继续保留，界面会迁移旧的自动默认文档目录。

## 调度和模块

`rtt/config.py` 校验配置并解析 ELF 符号；`rtt/memory.py` 验证控制块和环形缓冲；`rtt/controller.py` 管理状态、增量解码和重连；`rtt/recording.py` 管理双格式分卷与文件保留；`rtt/textlog.py` 提供拼行、ANSI 处理、提示文案和文本格式；`rtt/cli.py` 是独立入口。它们均不依赖 Qt。

桌面 worker 在原有硬件操作线程上交替处理命令和 RTT 轮询，所有探针访问复用一个 Session。输入线程只解析请求和取消，输出线程只写 JSON。单轮最多扫描 16 KiB 或接收 4 个通道、每通道 4096 字节，以便及时处理前台请求。

`prepare`、`execute`、`read`、`verify`、`control` 自动暂停采集，成功后重新定位控制块；失败或取消后保持 `paused / operation_failed`，等待用户明确恢复。用户原先手动暂停的采集不会被这些操作自动恢复。暂停和恢复 RTT 只控制采集，不改变 CPU 运行状态；烧录、擦除和复位仍遵循原有目标操作语义。显式 `connect`、`disconnect` 和进程退出停止 RTT。

## 命令契约

沿用 worker 的 JSON 行协议，每个命令有任务 ID，返回普通 `result` 或 `error`。例如：

```json
{"id":"rtt-1","command":"rtt_start","params":{"address":"0x20010000","up_channels":[0,1],"record_dir":"logs/rtt"}}
```

| 命令 | 参数 | 结果 |
| --- | --- | --- |
| `rtt_start` | 下表配置；要求已连接且当前未启动 | 状态快照；此时通常为 `searching` |
| `rtt_stop` | 无 | 停止采集并关闭记录，保留计数和记录路径供查询；允许重复调用 |
| `rtt_pause` | 无 | 暂停采集，保持会话和记录文件打开 |
| `rtt_resume` | 无 | 重新定位；允许从暂停或错误恢复，要求此前已启动 |
| `rtt_status` | 无 | 当前状态快照，不触发连接或采集 |
| `rtt_record` | `keep`，严格布尔值 | 设置本次日志是否保留；采集中、暂停或停止后均可，不要求目标连接，不改变采集状态 |
| `rtt_send` | `channel`，以及 `text` 或 `data_b64` 二选一 | 非阻塞写入结果；要求 `running` 且连接有效 |

`rtt_start` 不改变现有连接模式。UI 为日志连接应选择 `attach`；CLI 始终使用 attach。再次启动前须先停止。

| 配置 | 默认值 | 约束与含义 |
| --- | --- | --- |
| `address` | `null` | 控制块确切地址，4 字节对齐；优先于 ELF 和扫描 |
| `elf` | `""` | ELF32 小端文件，最大 64 MiB；查找已定义 `_SEGGER_RTT` 符号，缺失时回退扫描；非法文件报错 |
| `scan_start` / `scan_size` | `null` / `null` | 成对指定、完整位于可读写 RAM，最长 16 MiB；未指定时扫描内存图中的可读写 RAM，合计不能超过 16 MiB |
| `up_channels` | `null` | 全部上行通道；也可传非空索引数组，每项 0–15 |
| `poll_interval_ms` | `20` | 5–1000 ms，实际频率受探针速度和前台操作影响 |
| `search_timeout_ms` | `10000` | 0–300000 ms；0 无限等待；重新定位时重新计时 |
| `auto_reconnect` | `true` | 传输故障后每秒尝试原探针的完整序列号，以 attach 重连；不改选其它探针 |
| `encoding` | `"utf-8"` | Python 文本编码；各上行通道独立增量解码，坏字符替换；原始字节始终保留 |
| `record_dir` | `""` | 非空时在启动阶段创建文件，从采集开始记录；空字符串不写盘，`rtt_record` 报错 |
| `record_keep` | `true` | 是否保留本次文件；false 时文件名带 `.part`，采集中和停止后可切换 |
| `record_text` / `record_raw` | `true` / `true` | 写可读 `.log` / 原始 `.jsonl`，两者至少开启一项 |
| `record_max_bytes` | `10485760` | 每种文件独立分卷，1024–1073741824 字节；包含说明行的软上限，不拆事件和文本行，记录通知跟随触发分卷的事件 |
| `record_max_files` | `0` | 0 不限；1–100 时只轮换删除本次采集、同种格式最早的卷，不删除其它采集的已保留文件 |
| `record_min_free_bytes` | `536870912` | 磁盘空间下限，0 禁用；允许 0 至 2^63−1。新建卷和每累计写入 1 MiB 前检查；低于下限停止记录并告警，采集继续 |

数值可以是整数或十进制、`0x` 十六进制字符串。未知配置项、布尔冒充整数和无效地址均拒绝。

`rtt_send` 一次最多提交 65536 字节，每次最多写入 4096 字节且为环形缓冲预留一个字节。不等待目标消费，不代替固件处理满缓冲策略。示例结果：

```json
{"channel":0,"written":3,"requested":5,"complete":false,"remaining_b64":"bG8="}
```

调用方须保留 `remaining_b64` 并在后续请求补发，不能整包重试造成重复。文本不会自动添加换行；需要 CR/LF 时由调用方明确添加。二进制传输使用严格 Base64。32 位小端控制块最多各 16 个上下行通道，单个缓冲最多 1 MiB；描述符、偏移和缓冲边界校验通过后才更新主机负责的读/写指针。

## 事件与状态

持续事件没有任务 ID，经 `WorkerClient.rtt_event: Signal(dict)` 分发；一次 `rtt_start` 结果结束后继续采集，不占用 `WorkerClient.busy`，可继续提交烧录等命令。

| 事件 | 主要字段与用途 |
| --- | --- |
| `rtt_state` | 完整状态快照；状态变化、暂停、错误、停止 |
| `rtt_channels` | 完整状态快照；控制块定位成功或通道配置变化 |
| `rtt_data` | `stream_id`、`generation`、`sequence`、`channel`、`direction:"up"`、`received_at`、`monotonic`、`data_b64`、`text` |
| `rtt_connection` | `connected`；成功时含 `device`，用于同步目标连接信息；故障时为 false |
| `rtt_warning` | `stream_id`、`message`；记录文件失败等非致命错误 |
| `rtt_record` | 完整快照；首卷/新卷、保留切换、记录错误、关闭或清理时发送；写入字节有变化时每 5 秒更新一次 |
| `rtt_gap` | `reason:"consumer_slow"`、`stream_id`、`dropped_events`、`dropped_bytes`；输出消费者跟不上 |

快照包含 `state`、`enabled`、`stream_id`、`generation`、`sequence`、`address`、`reason`、`error`、`connected`、`rx_bytes`、`tx_bytes`、`up_channels`、`down_channels`、`recording`、`record_error`、`record_files`、`config`，并新增以下记录字段：

| 字段 | 含义 |
| --- | --- |
| `record_path` | 本次记录目录的绝对路径，未指定记录目录时为 `""` |
| `record_keep` | 当前保留意愿；改名失败时可能仍有 `.part`，同时有 `record_error` 告警 |
| `record_text` / `record_raw` | 本次采集配置的文件类型 |
| `record_bytes` | 本次累计成功写入的字节数，合计两种格式，包含说明行和记录事件；显式限制卷数时包含已轮换删除卷的历史写入量 |

`record_files` 是按创建顺序排列的当前文件列表，包含两种格式和仍保留的所有分卷；不能把文件数当作单种格式的卷数。`recording` 表示仍在写文件，停止后为 false，但路径、字节数和保留切换能力仍保留到下次开始。`rtt_record` 不改变 `state/reason`，界面不应因此生成采集提示。记录事件自身也占字节，因此事件中的计数是写入该通知前的快照；`rtt_status` 给出查询时的准确总量。

通道包含 `index`、`direction`、`name`、`buffer`、`size`、`flags`、`active`，未启用通道仍可列出，但不能发送。除 `rtt_data` 外，由采集控制器发出的 `rtt_state`、`rtt_channels`、`rtt_connection`、`rtt_warning`、`rtt_record` 统一增加 UTC ISO 8601 毫秒 `time` 字段。

状态为 `stopped`、`searching`、`running`、`paused`、`disconnected`、`error`。`enabled=true` 表示采集会话尚未停止，不能当作正在接收。`running` 仅表示成功绑定控制块，不表示 CPU 正在执行。`stream_id` 每次启动改变；`generation` 每次重新绑定递增；`sequence` 在同次启动中全局递增，可发现显示事件缺口。

快照的 `last_fault` 默认为 null，异常后包含 `time`、`category`、`exception_type`、`message`、`phase`、`memory_access`、`frequency` 和最多 8192 字符的 `traceback`，重连成功后仍保留，到新采集开始时清空。`memory_access` 是实际失败操作的 `operation`（read/write）、`address`、`length`；未发生目标内存访问时为 null。它用于排查控制块读取、通道读取、读指针提交或重连的具体失败位置，不代表已经确定硬件根因。

后端通过 `is_transport_error()` 识别传输异常。pyOCD 的 TransferError、ProbeError 和底层 OSError 才进入断线重连；其它未预期异常作为 `error / internal_error` 报告，保留已有硬件会话。重连代码中的内部异常也停止重试，而不是一直显示等待探针。日志格式化内部异常会停止记录并明确告警，采集继续。真实传输故障仍使用原探针、原 SWD 时钟 attach 重连；没有自动降低时钟或盲目重试读指针写入。读指针写入可能已在芯片上完成但应答丢失，不能保证通过重试补回数据。

`received_at` 是主机 UTC 接收时间（ISO 8601，毫秒），不是固件产生时间；`monotonic` 只用于本进程内排序或间隔。`text` 可能为空，因为一个 UTF-8 字符会跨包；也可能有 `decoder_flush:true`、原始字节为空的尾部解码事件。解码器不能处理某种编码数据时，最后一个原始包仍记录，事件附带 `decode_error`，采集进入错误状态。

记录发生在事件发送前，输出慢导致的显示丢包不会丢失已成功写入的本地记录。输出队列最多暂存 256 个 RTT 数据事件，满时丢弃新增显示包并汇总 `rtt_gap`，命令结果和状态事件不丢弃；gap 是诊断，可能先于队列里较早的数据到达。目录错误会使启动失败；空间不足或采集中的磁盘写入错误停止记录并告警，采集本身继续。

## 文件、保留与文本格式

首卷命名为 `rtt-YYYYMMDD-HHMMSS-<id8>.log` / `.jsonl`，时间取本次采集开始的本地时间，ID 取流 ID 前 8 位；后续卷为 `…-002.log`、`…-003.log` 等。新文件使用独占创建，不覆盖已有文件。指定目录即从开始写盘；只传 `record_dir` 的旧调用默认保留两种文件。

`record_keep=false` 时加 `.part` 后缀。停止时关闭文件并保留它们，允许在断开目标后调用 `rtt_record {"keep":true}` 保存完整采集。切换保留关闭当前卷、在同目录改名，再继续追加；停止后切换只改名，不重新打开文件。改名失败重试 3 次，报告错误并继续原文件，停止时再试。下次开始或 worker/CLI 正常退出清理本次未保留的文件；启动还会清理所选目录的遗留临时记录。

旧临时文件清理失败只发送告警，列出残留路径并继续新采集，不会让 `rtt_start` 因旧文件被占用而失败。新的记录目录本身无效或不可写仍按启动错误处理。改名告警区分采集中、停止时重试失败、停止后手动改名失败；停止后的告警不再承诺“将在停止时重试”，会说明原文件未删除、当前位置及后续操作。告警附 `code`（`record_cleanup_failed` / `record_rename_failed`）和 `files`；改名另附 `stage`（`record` / `stop`），快照仍提供 `record_error` 和实际文件名。

每次记录持有内部 `.lock` 文件，保护当前实例及其它实例的采集，包括停止后待保存的记录；它不属于 `record_files`，正常释放时删除。崩溃释放锁后才允许清理遗留文件。保留意愿也保存在锁文件中：已要求保留但暂时改名失败的文件，后续启动会尝试完成改名，不会按普通临时记录删除。无法删除/改名的遗留文件跳过，不覆盖已有目标。

`.log` 为 UTF-8 无 BOM、LF 行尾，每卷有 `#` 说明行（采集 ID、卷号、开始时间及时区、连接和定位配置）。数据行为 `日期 时间`、两空格、五字符通道列、内容：接收 ` 0   `、发送 ` 0 › `、提示 ` ·   `。各通道和方向分别拼行，首字节的主机时间作为行时间；移除 CR、ANSI 和除 Tab/换行外的控制字符，长行按 4000 字符拆分。未结束的行在空闲 1 秒、状态变化、停止、分卷时写出，每行 flush；不强制 fsync。

ANSI 序列允许跨包，但未闭合的 OSC/DCS/CSI 等序列在换行、累计 1024 个字符、空闲写出或停止时恢复为普通文本处理，去掉未完成的 ESC 引导符并保留其中的文本，防止一段损坏的控制序列吞掉后续日志。长度上限同样适用于合法但过长的控制字符串，日志完整性优先于保留此类终端控制效果。JSONL 的原始字节不受影响；从 JSONL 重建文本时复用同一规则。

发送记录只含实际写入的字节，短写时剩余部分要等成功补写后才记录。可解码的可打印文本按行写；含不可打印字节或不能按配置编码解码的片段写为 `HEX 01 02 …`，最多 64 字节。提示文案与现有终端保持一致；共享格式和文案位于无 Qt 的 `rtt/textlog.py`；界面的完整日志导出已使用它，终端显示的导入迁移尚待接入。

文件头也提供无 Qt、无文件读写的公共函数，供界面导出替换重复实现：

```python
from daplink_tools.rtt.textlog import format_text_header

# header_event 是 JSONL 分卷首行的 rtt_record_header 字典。
live_header = format_text_header(header_event)  # str，包含卷号
export_header = format_text_header(header_event, from_raw=True)  # str，标注由原始记录生成，省略卷号
```

后端实际写入的 `.log` 文件头和界面导出的 `raw_header()` 均已使用该函数。缺失或损坏的时间、配置和连接元数据使用可读占位值；无需另行拼装定位信息、通道或时间。

## 原始 JSONL v2

每卷第一行是 `rtt_record_header`：`version:2`、`stream_id`、`volume`（从 1 开始）、`started_at`（UTC）、`tool_version`、`config` 和 `connection`。之后依次记录上行数据、实际写入的下行数据，以及写文件期间发出的状态/通道/连接/警告/记录事件。

下行也使用 `rtt_data`，`direction:"down"`，带 `received_at`、`monotonic`、`channel`、`generation`、`stream_id`、`data_b64`、`text`，二进制片段附 `binary:true`。下行不分配 `sequence`，只写文件，不发送给 UI，避免和界面的发送回显重复。`rtt_gap` 不写文件。停止后的保留切换只改名并发送事件，不再向已关闭日志追加；记录错误发生后无法继续将警告写入故障文件。

记录不是掉电事务日志。文本未结束行可能尚在拼行缓冲里；需要尽可能保留跨包原始内容时应开启 JSONL。默认不删旧卷，长时间记录仍应留意记录状态和磁盘空间下限。

## 当前边界与后续验证

- 固件须自行启用并初始化 RTT；本工具不向固件注入 RTT、不主动运行或暂停 CPU。
- 只支持 32 位小端 RTT 结构及内存图声明的 RAM，不含多核选择、Secure 地址别名适配、串口和 OpenOCD。
- 已知复位命令会强制重新定位。外部复位若在两次采样间恢复完全相同的描述符，无法保证识别；固件端溢出也不一定可检测。多台主机同时消费同一 RTT 通道不受支持。
- 暂停采集或烧录期间固件仍可能写满环形缓冲，丢失行为由固件模式决定。UI 的“暂停显示”应继续消费和记录数据，不能调用 `rtt_pause`。
- 自动化覆盖环形回绕、短写、UTF-8 跨包、ELF 符号、非法指针、复位后重定位、原探针重连、记录轮换/失败、背压、前台任务与 Qt 事件分发。实机性能、固件缓存一致性、长时间稳定性、不同探针/时钟、nRF54L 安全域和断电恢复留待后续实机验证。
