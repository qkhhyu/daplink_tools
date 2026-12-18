# RTT UI 接入说明

本文件记录 RTT 页面的产品需求和后端接口。桌面 RTT 页面已按本文接入（`ui/rtt_page.py`、`ui/rtt_transcript.py`，由 `ui/main_window.py` 编排），页面布局和交互见 [桌面界面设计](ui-design.md#rtt-终端页)；下文“桌面实现”一节说明各项需求的落点。

## 目标和范围

在现有 PySide6 桌面工具中接入 RTT 终端，接近 RTT Viewer 的日常工作流：连接现有 CMSIS-DAP，找到固件 RTT 控制块，查看多通道日志，发送文本或字节，记录日志，并在烧录后继续接收。不新增第二个探针会话，不在 UI 主线程轮询目标。

第一版需要：

- 开始/停止采集，明确区分寻找控制块、已绑定、暂停采集、断线、错误；显示连接目标、控制块地址和接收/发送计数。
- 自动 RAM 扫描、指定地址、ELF `_SEGGER_RTT` 三种定位入口；可限定扫描范围，设置轮询、搜索超时、编码和原探针重连。
- 从后端事件生成通道列表，区分上行/下行和未启用通道，支持选择接收通道。改变采集配置需要停止后重新开始。
- 多通道文本查看，接收时间戳、自动滚动、搜索/过滤、清空显示、复制/导出。过滤和清空不能影响后端原始记录。
- 暂停显示和暂停采集语义明确：暂停显示仍消费事件和写记录；暂停采集调用后端，可能导致目标缓冲溢出。
- 文本发送和 HEX 发送，明确选择下行通道；换行符可选，无通道时不能发送。短写保留剩余字节，避免重复或静默丢弃；发送过程中可取消尚未写入的部分。
- 日志文件：开始采集即写可读文本日志和原始 JSONL，分卷、目录、大小 / 保留卷数可设；展示记录状态、错误和路径，采集中或停止后决定是否保留，能导出完整日志。不能只依赖桌面文本控件保存完整日志。
- 消费过慢丢显示包时给出提示；限制 UI 历史量并批量刷新，避免每个字节或每行都触发重排。沿用现有浅色/深色/系统主题和连接栏。

搜索过滤、显示历史、复制和导出当前视图已在桌面页面实现，均只作用于显示，不影响后端原始事件和日志文件；完整日志从日志文件导出。项目配置增加了可选的 `rtt` 字段保存采集设置；没有该字段的旧配置照常加载，类型不对的值被忽略。

## 接入方法

完整参数、事件字段和限制见 [RTT 后端协议](rtt-backend.md)。继续用同一个 `WorkerClient.submit()`，以普通 `result/failed` 跟踪命令；持续数据单独接收：

```python
client.rtt_event.connect(on_rtt_event)
client.submit("rtt_start", {"address": "0x20010000", "up_channels": [0]})
# 无确切地址/ELF 时，params={} 自动扫描内存图中的 RAM
client.submit("rtt_send", {"channel": 0, "text": "help\n"})
client.submit("rtt_stop")
```

以上提交要按前一条命令的结果串行执行，并等待 `rtt_state=running` 后发送。`rtt_start` 结果结束意味着启动请求完成，持续事件仍会到达，不能让全局 busy 始终为 true。开始前需要沿用现有流程连接目标，日志连接建议 attach；不要默默复位用户正在运行的固件。

`WorkerClient` 将所有 `rtt_*` 事件交给 `rtt_event`，本身不把 `rtt_connection` 转成窗口目标状态；这由主窗口完成：断线清除过期状态，重连使用事件中的 `device`，worker 退出时结束采集并丢弃过期 stream 的事件。后台重连始终复用原探针完整 ID，不能替换成列表第一项。

前台烧录、擦写、读回和目标控制由 service 自动协调暂停/恢复，无需 UI 额外 stop/start。任务失败或取消后显示“采集保持暂停”，由用户明确恢复；不能因为日志暂停就自动发 `control/resume`。`rtt_resume` 仅恢复采集，不运行 CPU。手动暂停应保持，切换页面不应停止后台记录。

以 `stream_id` 划分采集，以 `generation` 标记重新定位；`sequence` 用于识别缺口。`text` 可能是半行或空字符串，拼接后再做行处理；不要假定一条事件就是一行日志。时间戳为主机接收时间；同包多行的时间不能冒充固件时间。`data_b64` 保留原始字节，二进制查看无需从文本反推。

## 桌面实现

- 命令：开始采集按普通流程执行，未连接时先连接，连接参数的 `connect_mode` 临时改为 `attach`（连接栏保存的选择不变）；暂停、恢复、停止也走普通流程，结果和 `rtt_state` 事件都会刷新页面。
- 事件：`rtt_state` / `rtt_channels` 带完整快照，直接更新页面；其余事件的 `stream_id` 与当前快照不同则丢弃。`rtt_data` 先进入队列，每 50 ms 按通道拼行后批量渲染；`rtt_gap` 在终端提示跳过的包数和字节数，并计入接收计数。
- 发送：页面把文本按快照中的编码转成字节（或解析 HEX），主窗口按顺序排队，每次只把剩余字节作为 `data_b64` 提交 `rtt_send`。短写按 `remaining_b64` 续写，写入 0 字节时退避 150 ms；重新定位后丢弃已部分写入的命令，避免半条命令被新固件收到；取消只丢弃尚未写入的部分。发送不占用操作流程，不写入日志面板。
- 与前台操作并行：发送在流程空闲时进行；发送中途发起的烧录、读写等操作，其命令在这次写入返回后立即提交（通常几毫秒）。关闭窗口时等待正在进行的写入（最多 2 s），丢弃未写入的部分。
- 日志文件：选了任一格式时，`rtt_start` 带 `record_dir`、`record_keep`（标题行“保存日志”）、`record_text`、`record_raw`、`record_max_bytes`、`record_max_files`、`record_min_free_bytes`。快照有 `record_path` 和 `record_files` 时，“保存日志”切换走普通流程提交 `rtt_record`，结果返回前开关不可用，失败时恢复为快照中的 `record_keep`。`rtt_record` 事件按 `stream_id` 过滤后更新日志标记；worker 退出时，未保留的文件按已删除处理。完整日志导出在后台线程合并 `record_files` 中的文本分卷（`ui/rtt_export.py`），不经过 worker。
- 失败：`rtt_send` 在“接收中”被拒绝时放弃这条并提示；采集暂停或断线期间的发送保留，恢复后继续。前台操作失败使采集保持暂停时，失败原因同时写入终端。

## 无硬件验收

使用 `run_gui.bat --demo` 接入现有模拟后端。控制块在 `0x20010000`；上行 0 为启动与回显，1 为每秒心跳，下行 0 接收并回显。模拟模式和真实模式不可自动切换。

验收至少包括：开始/停止/重启采集、多通道、中文跨包、文本/HEX 发送、日志文件的写入、保留、丢弃与完整导出、显示暂停/恢复、长日志限量、前台烧录后出现新 boot、烧录失败后采集保持暂停、worker 退出、深浅主题。以上都已在模拟模式下验证：后端测试在 `tests/test_rtt.py`、`tests/test_rtt_memory.py`、`tests/test_rtt_recording.py`、`tests/test_rtt_worker.py`，显示模型、导出和界面测试在 `tests/test_rtt_transcript.py`、`tests/test_rtt_export.py`、`tests/test_rtt_ui.py`；`scripts/preview_ui.py --only rtt --theme both` 生成深浅主题截图。运行：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m pytest -q
```

当前没有执行实机验证；UI 验收通过后，再安排真实启用 RTT 的固件、探针断开重连、复位和长时间记录验证。
