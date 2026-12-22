# 变量观察接口约定

状态：F3 接口 v1。批次 A（本文、样例、示例固件）、B（后端与界面实现）和 C（模拟模式端到端接通）均于 2026-12-21 完成，实机待验证（见 [实机待验证](#实机待验证)）。字段含义有变化时，先改本文和样例。功能范围和完成标准见 [开发计划](development-plan.md) 的 F3 行。故障与寄存器（F4）见 [故障与寄存器接口](fault-api.md)，两者共用本文的 [ELF](#elf) 部分。

样例：[examples/watch-api.json](../examples/watch-api.json)。示例固件在 [examples/sample-firmware](../examples/sample-firmware/)：`sample.c`、链接脚本、`build.py` 和编译好的 `sample.elf`（Arm GNU Toolchain 14.3，DWARF 5，按 nRF54L15 的内存图链接，不在芯片上运行）。样例中的地址、类型、大小和初值都取自 sample.elf，可直接作测试夹具；采样值是构造的，探针是虚构的。worker 的 JSON 行协议仍是 `protocol=1`，本期只新增命令和事件。

## 分工

worker 只做必须访问目标的事：按周期读字节。ELF 解析、表达式、类型和解码放在 core，不依赖 Qt、USB 或 pyOCD，界面在后台线程调用。理由与 F2 相同：worker 是单线程，大型 Zephyr ELF 的调试信息要解析好几秒，放进 worker 会让 RTT 轮询停顿、前台任务排队。

| 功能 | 位置 | 需要连接 |
| --- | --- | --- |
| 加载 ELF、符号索引、搜索 | `core/elf.py`（新增，F4 共用），界面后台线程 | 否 |
| 表达式解析为观察项、解码 | `core/watch.py`（新增） | 否 |
| 周期采样 | worker 命令 `watch_start`、`watch_pause`、`watch_resume`、`watch_stop`、`watch_status`，事件 `watch_data`、`watch_state`；状态机在 `core/sampler.py`（新增） | 是 |
| 显示历史、曲线 | 界面 | 否 |
| 采样记录 | `core/watchrecord.py`（新增），界面后台线程写 CSV 和描述文件 | 否 |

连接后的 `info.capabilities` 新增 `watch`。没有这一项的 worker 视为不支持采样；加载 ELF、搜索和查看类型不经过 worker，始终可用。

## ELF

`core/elf.py` 只读取文件，不执行，也不写到目标。要求 ELF32、ARM（EM_ARM），不超过 64 MiB（与 RTT 的 ELF 相同）；大小端按 ELF 头。

加载分两步，都在后台线程：

1. 快速索引：符号表中的函数和数据对象，以及 DWARF 中各编译单元顶层的全局变量和文件内静态变量。完成后即可搜索和观察。在一个 5.5 MB 的 Zephyr 蓝牙应用上（3.2 MB 调试信息、163 个编译单元）约 2 秒。
2. 完整扫描：遍历全部调试信息条目，补上函数内的静态变量（`函数::变量`）。同一文件约 7 秒。扫描完成前这些变量暂不可用，按地址或符号表添加不受影响。

类型在用到时才展开，结果在内存中按 ELF 的 SHA256 缓存。

摘要（样例 `elf_summary`）：

```json
{
  "name": "sample.elf", "size": 14132, "sha256": "d9e9…69c8",
  "machine": "ARM", "class": 32, "endian": "little", "entry": 231,
  "dwarf": {"version": 5, "units": 1}, "lines": true, "cfi": true,
  "symbols": {"functions": 13, "objects": 12}, "variables": 12, "stage": "full"
}
```

`stage` 为 `quick` 或 `full`。没有调试信息时 `dwarf` 为 null，`lines`、`cfi` 为 false：只能按符号表添加，类型要手选。

以下几点已用 pyelftools 0.33（随 pyOCD 安装）和示例固件核对，实现时照此处理：

- `.debug_aranges` 只覆盖代码，不能按地址找到变量所在的编译单元，所以变量按名字建索引。
- 行号表的版本可能与调试信息不同：GCC 14 生成 DWARF 5 的调试信息、第 3 版的行号表，文件编号从 1 开始。文件下标按行号表自己的版本解释。
- arm-none-eabi 默认使用短枚举（示例中 `run_mode_t` 只占 1 字节），大小一律取 `DW_AT_byte_size`。
- 位域使用 `DW_AT_data_bit_offset`（DWARF 4、5）；旧式的 `DW_AT_bit_offset` 也要支持。
- 同一地址有多行时，按 GDB 的做法取最后一个语句起点（`is_stmt`）。示例中 0x40 的 `sdiv` 为第 73 行；addr2line 不区分 `is_stmt`，给出第 74 行（右花括号）。行号由 F4 使用。
- RTT 现有的 `_SEGGER_RTT` 符号查找（`rtt/config.py`）以后可以改用本模块，本期不动。

## 搜索

`search(query, limit=200)`：名字包含 query 的变量，不区分大小写，完全相同的排在前面。样例 `search`：

```json
{"name": "app_step::calls", "kind": "variable", "address": 536871028, "size": 4, "type": "uint32_t",
 "scope": "function", "file": "sample.c", "line": 94}
```

`scope` 为 `global`（外部链接）、`file`（文件内 static）或 `function`（函数内 static）。没有调试信息的数据对象和函数也能搜到，`kind` 分别为 `object`、`function`，没有 `type`。

- `name` 是能唯一解析到这个变量的最短写法：没有重名时就是变量名，重名时加上 `函数::` 或 `文件::`。
- 与某个变量地址相同的数据对象不再重复列出（GCC 把函数内静态变量命名为 `calls.0`、`calls.1`）。
- 大小为 0 的数据对象不列出：没有可读的内容（Zephyr 把 Kconfig 选项生成为这样的符号）。
- 界面的搜索框不显示函数。

## 表达式

```
表达式 := 名字 ( "." 成员 | "[" 下标 "]" )*
名字   := 标识符 | 函数名 "::" 标识符 | 文件名 "::" 标识符 | 文件名 "::" 函数名 "::" 标识符
下标   := 十进制整数 | 0x 开头的十六进制整数
```

- 名字必须是有固定地址的变量（DWARF 位置为 `DW_OP_addr`）。局部变量和寄存器变量不能观察。
- 同名的文件内或函数内静态变量要写明 `文件::` 或 `函数::`（两个文件里有同名函数时写 `文件::函数::变量`），不写时返回 `SYMBOL_AMBIGUOUS` 并列出候选。
- 不加限定时，唯一的全局变量优先于同名的静态变量，与 C 在它们所在文件或函数之外的含义一致。
- 只有符号表、没有调试信息的数据对象按 `bytes` 添加；大小为 0 的符号不能添加，请按地址添加。
- 函数内的静态变量在完整扫描后才能解析；扫描完成前返回 `SYMBOL_NOT_FOUND`，提示里注明“还在扫描”。界面把这时的行标为“解析中”，扫描完成后自动解析。
- 不支持指针解引用（`->`、`*`）、取地址、类型转换和运算。指针本身可以观察。
- 下标按 DWARF 记录的数组上界检查，越界被拒绝。
- 样例 `resolve_errors` 列出各类错误及其 code。

## 观察项

表达式解析为观察项（样例 `resolve`）：

```json
{
  "expression": "g_state.sensors[0].valid",
  "address": 536870928,
  "size": 1,
  "type": {"kind": "u8", "name": "uint8_t", "size": 1},
  "bits": {"offset": 3, "size": 1},
  "endian": "little",
  "source": {"kind": "dwarf", "variable": "g_state", "file": "sample.c", "line": 54, "elf_sha256": "d9e9…69c8"}
}
```

| type.kind | 其它字段 | 显示 |
| --- | --- | --- |
| `u8` `u16` `u32` `u64` `i8` `i16` `i32` `i64` | | 十进制，可切换十六进制 |
| `f32` `f64` | | 浮点；NaN、Inf 原样显示 |
| `bool` | | true / false；值不是 0 或 1 时附原值 |
| `char` | | 字符 |
| `enum` | `values`（值 → 名字）、`signed` | 名字；未定义的值显示数字并注明 |
| `pointer` | | 十六进制；落在已知变量内时附“变量+偏移” |
| `array` | `count`、`element`，可多层 | 元素列表；`char` 数组按以 NUL 结尾的字符串显示 |
| `struct` `union` | | 只出现在类型树中，观察时展开为叶子 |
| `bytes` | | 没有类型信息（只有符号表或手动地址）：十六进制字节 |

- `name` 是最近的类型名，typedef 优先（`uint8_t`、`run_mode_t`）。`volatile`、`const` 不影响读取。
- `bits` 表示位域：观察项覆盖包含该位域的最少字节，`offset` 从这些字节按 `endian` 组成的整数的最低位算起。有符号位域按位宽做符号扩展。
- `source.kind`：`dwarf`（带 `variable`、`file`、`line` 和 `elf_sha256`）、`symtab`（`symbol` 和 `elf_sha256`；只有大小，类型为 `bytes`，可以手选）、`manual`（手动地址）。界面始终显示来源，满足“地址来源明确”。
- 观察结构体或联合体时展开为全部叶子（数组整体算一个叶子）。超过 64 个时只加前 64 个并提示。
- 字节序：来自 DWARF 和符号表的项取 ELF 头的大小端；手动项默认小端，可改。

手动添加（样例 `manual_item`）：地址、类型（kind，可选 count）和字节序，`source` 为 `{"kind": "manual"}`。地址必须在内存图的 RAM 或 Flash 内。

一次观察最多 64 项，每项不超过 1024 字节，合计不超过 4096 字节。

## 采样 watch_start

请求（样例 `watch_start.request`）：

```json
{
  "interval_ms": 100,
  "ranges": [
    {"address": "0x20000078", "length": 4},
    {"address": "0x2000006C", "length": 4},
    {"address": "0x20000004", "length": 1},
    {"address": "0x20000010", "length": 1},
    {"address": "0x2000007C", "length": 32}
  ]
}
```

- worker 只收地址和长度，不需要类型。`ranges` 1–64 段，每段 1–1024 字节，合计不超过 4096 字节；地址和长度接受整数或字符串（同 `read`）。每段必须在内存图的一个 RAM 或 Flash 区域内，检查与 `read` 相同；外设寄存器的读取可能有副作用，不在这里采样（见 F4）。各段可以重叠。
- `interval_ms` 为 10–60000，缺省 100。
- 需要已连接。已有观察时会被替换，旧的以 `stopped`/`replaced` 结束。
- 返回之前先完整读一次。失败时返回 `WATCH_READ_FAILED`（details 为 `index`、`address`），不启动；成功时这一次就是第 0 个采样，随后按周期进行。
- worker 把相邻或间隔不超过 32 字节的段合并为一次读取，并在所在区域内按 4 字节对齐扩展；结果的 `reads` 列出实际的读取，只供诊断。pyOCD 后端把读 DHCSR 和读数据放在同一批传输里，尽量减少 USB 往返。

结果（样例 `watch_start.result`）是新观察的状态（字段同 `watch_status`，`samples` 为 1，即第 0 个采样），另加 `reads`：

```json
{"stream_id": "watch-1", "state": "running", "reason": "started", "interval_ms": 100, "ranges": 5, "bytes": 42,
 "samples": 1, "missed": 0, "started": "2026-12-21T10:30:00.000+08:00", "last_t": 0.0,
 "reads": [{"address": 536870916, "length": 16}, {"address": 536871020, "length": 48}]}
```

`started` 是第 0 个采样的本地时间；记录文件的 `wall_time` 由它加上各采样的 `t` 得出。

`watch_pause`、`watch_resume`、`watch_stop`、`watch_status` 没有参数，都返回当前状态（样例 `watch_status`）：

```json
{"stream_id": "watch-1", "state": "running", "reason": "", "interval_ms": 100, "ranges": 5, "bytes": 42,
 "samples": 3, "missed": 0, "started": "2026-12-21T10:30:00.000+08:00", "last_t": 0.2001}
```

## 采样事件

```json
{"event": "watch_data", "stream_id": "watch-1", "missed": 0, "samples": [
  {"seq": 1, "t": 0.1003, "span_ms": 1.3, "cpu": "RUNNING", "data": "TAQAANnOrEEBOY//tP/Z//7/IwBIAG0AkgCL/7D/1f/6/x8ARABpAI4A"}
]}
```

- `data` 为 Base64：按请求中 `ranges` 的顺序拼接，重叠的部分各自重复。
- `t`：从第 0 个采样开始的秒数（单调时钟，取读取开始的时刻）。`span_ms`：这次读取用的时间。
- `cpu`：采样开始时读 DHCSR 得到的状态，写法与 `info.state` 相同：RUNNING、HALTED、SLEEPING、LOCKUP、RESET。
- 非原子快照：`cpu` 不是 HALTED 时，各项是在 `span_ms` 内依次读出的，不是同一时刻的值。不超过 4 字节且对齐的单个变量由一次总线访问读出，不会一半新一半旧；8 字节的变量和数组可能跨多次访问。CPU 暂停时各项一致（DMA 仍可能改内存）。界面在运行中的采样上注明“非同一时刻”。
- 合并发送：每个事件最多攒 100 ms 的采样（周期不小于 100 ms 时一个采样一个事件），减少界面的处理次数。状态变化前先发出攒着的采样，所以 `watch_data` 总在使它过时的 `watch_state` 之前到达。
- 来不及：一次采样超过周期时，下一次在读完后立即开始，跳过的周期计入 `missed`，不补采。`seq` 连续，`t` 是实际时刻。事件的 `missed` 是这次观察到此为止跳过的总数。

状态事件（样例 `watch_state`）带完整状态（字段同 `watch_status`），另加 `connected`：worker 的会话是否还连着。传输错误后 worker 放弃会话，此时为 false，界面据此把连接栏改为未连接。

开始新观察时的顺序：旧观察的 `stopped`/`replaced`，新观察的 `running`/`started`，`watch_start` 的结果，然后是 `watch_data`。界面只接受自己请求的那次观察的事件，晚到的旧事件按 `stream_id` 丢弃。

| state | reason | 含义 |
| --- | --- | --- |
| `running` | `started`、`user`、`operation_complete`、`reconnected` | 正在采样 |
| `paused` | `user` | 用户暂停 |
| `paused` | `operation` | 前台任务执行中，结束后自动继续 |
| `paused` | `target_written` | `execute`（烧录、写入、擦除、恢复）成功后暂停：固件或数据可能已经变了，由界面决定 `watch_resume`，或按新的 ELF 重新 `watch_start` |
| `paused` | `operation_failed` | 前台任务失败或被取消，保持暂停 |
| `waiting` | `transport_lost` | 通信中断，带 `error`；会话恢复后自动继续 |
| `error` | `read_failed` | 读取失败（如地址变得不可访问），带 `error` 和 `details`；可以 `watch_resume` 重试 |
| `stopped` | `user`、`replaced`、`connect`、`disconnect`、`shutdown` | 已结束 |

## 与其它任务

- 采样与 RTT 一样由 worker 的硬件线程在空闲时执行：队列里有任务时先执行任务；队列为空时，采样和 RTT 轮询按到期先后进行。
- 暂停采样的命令与暂停 RTT 的相同，再加上 F4 的两个：`execute`、`control`、`read`、`read_ranges`、`verify`、`prepare`、`core_snapshot`、`read_mmio`。成功后，`execute` 转为 `paused`/`target_written`，其余自动继续；失败或取消转为 `paused`/`operation_failed`。
- `connect`、`disconnect` 结束观察，与 RTT 相同。
- 传输错误时进入 `waiting`，每秒检查一次连接。观察本身不重连；RTT 开着自动重连时，重连成功后采样随之继续，原因 `reconnected`。

## 解码

`core/watch.py` 的 `decode(item, raw)` 按观察项把字节变为值：整数、浮点、布尔、枚举（`{"value": 1, "name": "MODE_MEASURE"}`，未定义的值 name 为 null）、字符串、列表。样例 `decoded` 是样例中三个采样的期望值。

## 界面

布局见 [桌面界面设计](ui-design.md#变量页)，要点如下。

- 导航中的“变量”页（Ctrl+8）。ELF 在右侧面板选择，或拖到本页；烧录页的固件或 RTT 页的 ELF 是 ELF 时，面板给出一键使用的按钮。ELF 在后台线程加载：快速索引完成即可搜索，完整扫描在后台继续，进度写在面板中。
- 添加：在搜索框按名字搜索，回车或选中结果后添加；也可以直接输入表达式；“按地址添加…”填写地址、类型、数量和字节序。结构体展开为成员，已在列表中的跳过，超过 64 项时只加前面的并提示。右键菜单：复制值、表达式或地址；数组可“查看波形”“添加单个元素…”；符号表项和手动项可“选择读取类型…”；删除（也可按 Delete）。
- 每行显示曲线勾选、表达式、当前值、类型、地址和来源，值可切换十六进制。解析失败的行标红并提示原因，不参与采样。
- 采样：开始（未连接时以附加方式连接，不复位、不暂停目标）、暂停/继续、停止。状态、周期、采样数和跳过数显示在标题行，读取用时和 CPU 状态在面板中。采样期间观察项有变化时，“开始采样”变为“按新列表重新开始”。离开本页时状态栏显示采样状态，点击回到本页。
- 曲线：勾选数值项（整数、浮点、枚举、布尔、位域）画随时间的曲线，最多 8 条。颜色跟随行，取消一条不改变其它行的颜色。只有一个纵轴；时间窗为 10 秒、30 秒、1 分钟、5 分钟或全部。不超过 4 条、且线尾互不重叠时，在线尾标出最新值。鼠标悬停显示十字线和各曲线在该时刻的值。数组在“数组波形”中显示最新一次采样（值–下标），也可以添加单个元素画曲线。
- 运行中采样注明“运行中采样，各项不是同一时刻读取（本次 x ms）”；CPU 暂停时注明“CPU 暂停时采样：各项是同一时刻的值”。
- 显示历史：默认 100,000 个采样，可选或输入 10,000–1,000,000。超出时丢弃最早的并提示“显示缓存已满，只保留最近 N 个采样”，开着记录时指向记录文件，否则建议开启记录。
- 读取失败（`error`）和前台任务失败（`operation_failed`）在页内提示，并提供“重试”或“继续采样”。
- 烧录后（`target_written`）：在本页按 F5 烧录时留在本页。界面在后台重新读取 ELF 并比较 SHA256。ELF 没变，或只有手动项时，提示“继续采样”；ELF 变了时提示“重新解析并开始”：按新的 ELF 重新解析全部行，解析不到的标红跳过，然后以新地址重新开始（曲线从头开始）。
- 已连接的 worker 没有 `watch` 时，“开始采样”不可用并注明原因，其余功能照常。
- 项目配置保存 ELF 路径、周期和观察项（表达式或手动项，带曲线勾选）。界面设置保存显示历史、时间窗、视图、十六进制、面板、记录开关、记录目录和上下分栏的高度；记录目录是默认目录时保存为空，工具移动后跟随新位置。

## 记录

- 由界面进程的后台线程写，不经过 worker；显示历史的上限不影响记录。默认目录为 `<工具目录>\watch`（与 `rtt`、`backups` 并列），可以改。
- 每次记录两个文件，名字为 `watch-YYYYMMDD-HHMMSS`，同名时加序号：
  - `.csv`：UTF-8 带 BOM（Excel 可直接打开），逗号分隔，CRLF 换行。前五列为 `seq`、`time_s`、`wall_time`（本地时间，ISO 8601）、`cpu`、`span_ms`，之后每个观察项一列，列名为表达式；数组按元素展开为 `表达式[i]`，多维为 `表达式[i][j]`，`char` 数组例外，作为一列文本。浮点写能还原同一值的最短十进制，NaN、Inf 写 `nan`、`inf`；枚举写数值；布尔写 0 或 1（不是 0 或 1 的原值照写）；单个 `char` 写字符码；指针写 `0x` 加 8 位十六进制；`bytes` 写大写十六进制。
  - `.watch.json`：描述，包括 ELF 的名字和 SHA256、目标、探针、周期，各项的地址、类型、来源及对应的列；停止时补上采样数、跳过数、时长和结束原因（样例 `record.metadata`）。
- 记录开关打开时，每次开始采样都新建一份记录；采样进行中也可以随时打开或关闭，只记录打开期间的采样。面板显示正在写的文件和行数；停止后，全部采样写入、文件关闭后才显示“已保存”。
- 写入失败（如磁盘已满）时停止记录、关闭开关并提示，采样继续。

## 错误码

沿用 [多探针接口](probe-api.md#错误和信号) 中 error 事件的 `code` 和 `details`。core 中抛出的 ToolError 使用同一组 code。F3 新增：

| code | 来源 | 含义 | details |
| --- | --- | --- | --- |
| `ELF_INVALID` | 加载 ELF | 不是 ELF、不是 32 位 ARM、文件损坏或超过 64 MiB | `path` |
| `SYMBOL_NOT_FOUND` | 解析表达式 | 找不到变量 | `name` |
| `SYMBOL_AMBIGUOUS` | 解析表达式 | 同名的静态变量有多个 | `candidates` |
| `EXPRESSION_INVALID` | 解析表达式 | 语法错误、没有该成员、下标越界、局部变量、指针解引用 | 能定位时带 `position` |
| `WATCH_READ_FAILED` | watch_start | 第一次读取失败 | `index`、`address` |

范围越界、超出数量或长度限制等参数错误与现有命令一样，不带 code。

## 默认选择

| 项目 | 默认 | 理由 |
| --- | --- | --- |
| 采样周期 | 100 ms | CMSIS-DAP 读几十字节约 1–2 ms，100 ms 时占用探针不到 2%，曲线也足够平滑；需要时可设到 10 ms |
| 采样时暂停 CPU | 不提供 | 本功能观察运行中的变量。需要一致的快照时在设备页暂停，期间的采样自动标为一致 |
| 显示历史 | 100,000 个采样 | 100 ms 周期约 2.8 小时，10 ms 约 17 分钟，内存占用几十 MB |
| 记录格式 | CSV 加描述 JSON | Excel 和 Python 直接打开；类型、地址和来源写在描述里，CSV 只放数据 |
| 合并读取的间隔 | 32 字节 | 多读几十字节远比多一次 USB 往返便宜 |
| 烧录后 | 暂停并提示 | 固件变了，变量地址就可能变；ELF 没变时一键继续 |

## 本期不做

- 修改变量的值：观察只读，写内存仍用内存页。
- 指针解引用、局部变量、表达式运算；C++ 的命名空间和类静态成员不专门处理。
- 按条件触发采样、数据断点（DWT）。
- 快于 100 Hz 的采样：需要 SWO 数据跟踪或探针厂商的专用通道。
- 观察外设寄存器：读取可能有副作用，用 F4 的寄存器查看。

## 测试与验收

core（不需要硬件）：

- 加载 sample.elf，摘要与样例 `elf_summary` 一致；快速索引与完整扫描两步；非 ELF、64 位、非 ARM 和超过大小的文件返回 `ELF_INVALID`。
- 搜索：样例 `search`。
- 表达式：样例 `resolve` 的每一项（地址、大小、类型、位域、来源），按 ELF 中的初始内容解码后等于 `initial`；`resolve_errors` 的每一项得到对应的 code。
- 解码：样例 `watch_data` 中的采样解出 `decoded`；另测有符号位域、大端、NaN。
- 记录：写出的 CSV 去掉 BOM 后与样例 `record.csv` 逐字节相同，描述可以重新读取。
- 大文件（本机有 Zephyr ELF 时运行，否则跳过）：快速索引的时间。

worker（模拟后端）：范围与数量、长度限制；第一次读取失败；采样节拍（可控时钟）、合并发送、`missed`；前台任务前后的暂停与继续，包括 `target_written` 和 `operation_failed`；传输错误后的 `waiting` 与恢复；`connect`、`disconnect` 结束观察；与 RTT 同时进行时两者都按时。模拟后端提供示例固件的变量：RAM 中放入 sample.elf 的初值，运行时让 `g_tick`、`g_temperature`、`g_samples` 随时间变化。

界面（模拟 worker，离屏渲染）：加载 ELF、搜索并添加变量、手动地址、开始/暂停/停止、数值刷新、曲线、历史上限提示、记录开关与文件、烧录后的提示、缺少 `watch` 能力时禁用采样；深浅主题截图。

## 批次

| 批次 | 内容 | 状态 |
| --- | --- | --- |
| A 契约（本文） | 接口、样例、示例固件 | 完成（2026-12-21） |
| B 实现 | 后端：`core/elf.py`、`core/watch.py`、`core/sampler.py`、`core/watchrecord.py`，service 与 worker 的命令和调度，模拟后端的变量。界面：`ui/watch_page.py`、`ui/watch_chart.py` | 完成（2026-12-21） |
| C 接通 | 模拟模式端到端：加载 sample.elf → 添加变量 → 采样与曲线 → 烧录后暂停与继续 → 记录 | 完成（2026-12-21，`tests/test_watch_ui.py`） |
| D 验证 | 完整回归；更新 README、architecture、ui-design、development-plan；截图；记录实机待验证项 | 模拟模式完成（2026-12-21）；实机见下节 |

提交仍按后端、界面、文档分开。

## 实机待验证

模拟后端覆盖了命令、事件、调度和界面；以下几项只能在硬件上确认：

- pyOCD 后端的 `sample()`：DHCSR 与数据在同一批传输中读取；nRF54L15 上 10 ms 和 100 ms 周期的 `span_ms`、`missed`，以及占用探针的比例。
- 读取运行中的目标不影响固件；目标进入低功耗（睡眠、System OFF）时读取失败的表现（`error` 或 `waiting`），以及“重试”。
- 拔出探针后进入 `waiting`、连接栏变为未连接；RTT 开着自动重连时，重连后采样以 `reconnected` 继续。
- 与 RTT 采集同时进行时，两者都按时。
- 烧录、擦除、写内存之后的 `target_written`：ELF 未变时继续，重新编译后“重新解析并开始”。
- 大型 Zephyr ELF：快速索引和完整扫描的时间，函数内静态变量在扫描完成后的自动解析。
- J-Link 探针（同样经 pyOCD 后端）上的采样节拍和读取用时。
