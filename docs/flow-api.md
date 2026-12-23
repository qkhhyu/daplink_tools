# 自动验证接口约定

状态：F5 接口 v1（2026-12-22）：批次 A–D 完成，在模拟模式下验证（模拟后端、模拟串口）；实机验证见[实机待验证](#实机待验证)。字段含义有变化时，先改本文和样例。功能范围和完成标准见 [开发计划](development-plan.md) 的 F5 行；串口部分见 [串口接口](serial-api.md)。

样例：[examples/flow-api.json](../examples/flow-api.json)，其中的输出文字与模拟后端一致，可以直接作为模拟模式的验收用例。worker 的 JSON 行协议仍是 `protocol=1`，本期只新增命令和事件。

自动验证按一份声明式的流程执行：烧录 → 复位 → 等待 RTT 或串口中出现（或不出现）某段文字 → 生成报告。流程是 JSON 数据，只能使用下文固定的几种步骤，没有脚本、表达式求值、外部命令或插件（见[安全边界](#安全边界)）。

## 分工

| 功能 | worker 命令 / 事件 | 模块 | 需要连接目标 |
| --- | --- | --- | --- |
| 流程校验 | 无（界面和命令行直接调用） | `flow/schema.py`（新增，无 Qt） | 否 |
| 运行 | `flow_run`（前台任务，可取消）；事件 `flow_step` | `flow/runner.py`、`flow/matcher.py`（新增） | 是 |
| 报告 | `flow_run` 的结果，同时写成文件 | `flow/report.py`（新增） | 否 |
| 命令行 | `daplink-flow`（新增入口） | `flow/cli.py`（新增） | 是 |

运行时 worker 复用现有模块：烧录走 `prepare` / `execute` 的同一套检查和读回校验，复位走 `control`，RTT 用 RTT 采集，串口用串口会话，失败快照用 `core_snapshot`。流程不另写一套硬件访问。

## 流程文件 v1

```json
{
  "format": "daplink-tools/flow",
  "version": 1,
  "name": "启动自检",
  "sources": {
    "rtt": {"kind": "rtt", "elf": "build/zephyr/zephyr.elf"},
    "uart": {"kind": "serial", "port": "probe", "baudrate": 115200}
  },
  "fail": [{"regex": "HardFault|ASSERTION FAIL"}],
  "steps": [
    {"type": "program", "files": [{"path": "build/zephyr/zephyr.hex"}]},
    {"type": "wait", "source": "rtt", "channel": 0, "match": {"contains": "RTT ready"}, "timeout_ms": 10000},
    {"type": "send", "source": "uart", "text": "selftest\r\n"},
    {"type": "wait", "source": "uart", "match": {"regex": "^selftest: (\\d+) passed, 0 failed"}, "timeout_ms": 5000},
    {"type": "observe", "source": "rtt", "duration_ms": 3000, "fail": [{"contains": "[ERR]"}]}
  ],
  "on_failure": {"snapshot": true},
  "timeout_ms": 600000
}
```

顶层字段：

| 字段 | 默认值 | 约束与含义 |
| --- | --- | --- |
| `format` / `version` | 必填 | `daplink-tools/flow` / `1`；不认识的版本拒绝 |
| `name` | 必填 | 1–64 字符，用于显示和报告 |
| `description` | `""` | 最多 1000 字符 |
| `sources` | `{}` | 数据来源，键为来源名（`[a-z][a-z0-9_]{0,15}`），见下 |
| `fail` | `[]` | 流程级失败条件，0–16 个，在每个 `wait`、`observe` 步骤中检查全部来源 |
| `steps` | 必填 | 1–64 个步骤 |
| `on_failure` | `{"snapshot": true}` | 失败后的处理，见[失败与取消](#失败与取消) |
| `timeout_ms` | `600000` | 整个流程的上限，1000–86400000 |
| `record` | `true` | 由流程打开的 RTT 采集和串口把文本日志（`.log`，不写 `.jsonl`）写到报告目录并保留；沿用的采集和端口按它们自己的记录设置 |

任何层级出现未知字段、类型不对（包括布尔冒充整数）、超出范围或引用不存在的来源，都按 `FLOW_INVALID` 拒绝，`details.path` 指出位置（如 `steps[3].match.regex`）。数值可以是整数或十进制、`0x` 十六进制字符串，与 RTT 配置相同。

### 来源

| `kind` | 字段 | 说明 |
| --- | --- | --- |
| `rtt` | `address`、`elf`、`scan_start`、`scan_size`、`up_channels`、`search_timeout_ms`、`poll_interval_ms`、`encoding` | 与 `rtt_start` 的同名配置含义、默认值相同；最多一个 RTT 来源 |
| `serial` | `port`，以及 `baudrate`、`bytesize`、`parity`、`stopbits`、`flow_control`、`dtr`、`rts`、`encoding`、`newline` | 与 `serial_open` 的同名配置相同；最多 4 个串口来源 |

串口来源的 `port` 可以写端口名（`COM25`），也可以写 `probe`：当前连接的探针的虚拟串口（USB 序列号与探针完整序列号相同的端口，见 [端口列表](serial-api.md#端口列表-serial_ports)）。项目里的流程写 `probe` 可以在别的电脑上直接使用；找不到或有多个匹配时该来源不可用。`flow_run` 的 `ports` 参数和命令行的 `--port 来源名=COM7` 可以在运行时替换端口名。

开始运行时：

- RTT：worker 已在采集时沿用当前采集，来源中的配置不使用，报告记下实际配置；没有采集时按来源配置启动，流程结束时停止。
- 串口：端口已由本 worker 打开时沿用（设置不变，报告记下实际设置）；否则按来源配置打开，流程结束时关闭。
- 多个来源解析到同一端口时共用会话，最后一个来源释放后才关闭流程打开的端口。若探针枚举结果显示序列号冲突，即使只找到一个同号串口，`probe` 也会返回 `FLOW_SOURCE_UNAVAILABLE`，可显式指定端口。
- 流程打开的采集和端口照常发送 `rtt_*`、`serial_*` 事件，界面的终端页可以看到同样的输出。

### 步骤

每个步骤可带 `label`（最多 64 字符），用于显示；没有时界面按类型和参数生成。

| `type` | 字段 | 含义 |
| --- | --- | --- |
| `program` | `files`（必填，1–16 项，同 `prepare` 的 `images` 项：`path`，BIN 文件另加 `base_address`）；`preserve` 默认 true；`reset_before` 默认 true；`run_after` 默认 **true** | 与烧录页相同的计划检查、擦除、写入和逐字节读回校验；配置区照样拒绝；`run_after` 为 true 时复位运行 |
| `reset` | `halt` 默认 false | 按连接设置的复位方式复位；`halt` 为 true 时停在复位处 |
| `wait` | `source`（必填）；RTT 来源可带 `channel`（上行通道，默认 null 表示任一通道）；`match`（必填，一个条件）；`fail`（0–16 个条件）；`timeout_ms` 默认 10000，1–3600000 | 等到 `match` 满足则通过；先满足 `fail` 或超时则失败 |
| `observe` | `source`、`channel` 同上；`duration_ms`（必填，1–3600000）；`fail`（0–16 个，与流程级 `fail` 合计至少一个） | 观察一段时间，期间满足任一失败条件则失败，否则通过 |
| `send` | `source`（必填）；RTT 来源可带 `channel`（下行通道，默认 0）；`text` 或 `hex` 二选一 | 发送文字或字节，不自动加换行；`text` 按来源的编码，`hex` 为空格分隔的两位十六进制，最多 4096 字节 |
| `delay` | `ms`（必填，0–600000） | 等待 |

步骤按顺序执行，前一步失败时其余步骤记为跳过。

### 条件

```json
{"contains": "RTT ready"}
{"regex": "^selftest: (\\d+) passed, 0 failed", "ignore_case": false}
```

- `contains` 或 `regex` 二选一，1–256 字符；`ignore_case` 默认 false。
- `regex` 用 Python `re` 的 `search`，在校验流程时编译，编译失败为 `FLOW_INVALID`。分组最多 9 个，匹配到的分组写进报告，工具不对分组做任何计算。
- 匹配的单位是行：RTT 按通道、串口按来源分行，规则与日志文件相同（去掉 ANSI 和控制字符，单行最多 4000 字符，串口按来源的 `newline`）。还没结束的行也参与匹配，文字增加时重新检查，这样不带换行的提示符也能等到；以未结束的行通过时报告标 `partial:true`。

### 读取位置

一个来源可能在步骤之间继续输出，所以每个来源（RTT 的每个上行通道、每个串口来源）有一个读取位置，决定 `wait`、`observe` 从哪里开始看：

- `program`、`reset` 开始时，所有来源的读取位置移到末尾：之前的输出属于旧固件或复位前，不参与之后的判断。
- `wait` 检查读取位置之后已有的行和等待期间新到的行；通过时读取位置移到匹配行之后，所以连续两个等待同一文字的步骤需要出现两次。
- `observe` 检查读取位置之后的行，结束时读取位置移到末尾。
- `send`、`delay` 不移动读取位置：在它们执行期间到达的输出由下一个 `wait` 或 `observe` 检查。
- 失败条件：步骤自己的 `fail` 只看该步骤的来源；流程级 `fail` 看全部来源。每一行最多被失败条件检查一次，同一行同时满足 `match` 和失败条件时按失败处理。

## 运行 flow_run

请求：

```json
{"flow": {…}, "base_dir": "E:/work/app", "report_dir": "E:/tools/daplink/reports", "ports": {"uart": "COM7"}}
```

- `flow` 为流程对象；`base_dir` 是流程中相对路径的基准（流程文件或项目配置所在目录），必须是已存在的绝对路径；`report_dir` 为报告目录，不存在时创建；`ports` 可选。
- 要求已连接目标。worker 先校验流程（`FLOW_INVALID`），再检查报告目录可写（`FLOW_REPORT_FAILED`），然后才访问目标。GDB 服务占用目标时返回 `TARGET_OWNED_BY_GDB`（见 [调试服务接口](debug-api.md#目标所有权)）。
- `flow_run` 是普通前台任务：运行期间客户端 `busy`，其它目标命令要等它结束。串口命令不受影响，但关闭流程正在用的端口会被拒绝（`SERIAL_IN_USE`）。
- 运行期间 worker 照常推进 RTT 采集和变量采样；`program`、`reset` 步骤前后与单独的 `execute`、`control` 一样暂停和恢复它们。
- 流程运行的结果（通过、失败、取消）都以 `result` 返回报告，**不**作为 `error` 事件。只有流程无法开始（校验失败、未连接、报告目录不可写）或 worker 内部错误才是 `error` 事件。

### 事件 flow_step

运行中每个步骤开始和结束时各发一次，带本次任务的 `id`。`WorkerClient` 新增 `flow_event: Signal(dict)` 分发。烧录步骤另外照常发送 `progress` 事件。

```json
{"event":"flow_step","id":"6a1f…","run_id":"c2b7…","index":1,"type":"wait","label":"等待 RTT 0：RTT ready","status":"running","started_ms":4120}
{"event":"flow_step","id":"6a1f…","run_id":"c2b7…","index":1,"type":"wait","label":"等待 RTT 0：RTT ready","status":"passed","started_ms":4120,"duration_ms":412,"detail":{…}}
```

`status` 为 `running`、`passed`、`failed`、`skipped`、`cancelled`。`started_ms`、`duration_ms` 从流程开始计时（单调时钟）。`detail` 与报告中该步骤的内容相同。

`index` 和报告中的 `index`、`reason.step` 都从 0 开始；界面和命令行显示时加 1（`#1`、“第 1 步”）。

## 失败与取消

- `wait` 超时：`FLOW_MATCH_TIMEOUT`；失败条件满足：`FLOW_FAIL_MATCHED`；超出流程的 `timeout_ms`：当前步骤 `FLOW_TOTAL_TIMEOUT`。
- RTT 控制块在 `search_timeout_ms` 内找不到、串口打不开或找不到 `probe` 对应的端口：`FLOW_SOURCE_UNAVAILABLE`。
- 步骤调用的现有命令失败（文件不存在、镜像重叠、校验不一致、复位失败等）：`FLOW_STEP_ERROR`，`detail.error` 带原来的 `code`、`message` 和 `details`。
- 自动验证要求烧录读回校验通过，且请求的复位必须成功。发送不完整时保留已确认的字节数，终止后续步骤，避免自动重发。最后一个阻塞步骤返回时也检查取消和总超时。
- 读取目标信息或后台 RTT、变量采样期间丢失连接，同样按 `FLOW_TRANSPORT_ERROR` 结束本次验证。重连后需要重新运行流程。
- 探针断线：`FLOW_TRANSPORT_ERROR`，worker 与单独执行命令时一样断开会话。
- 失败后，`on_failure.snapshot` 为 true 且目标仍连接时，读取一次故障快照（`core_snapshot` 的默认参数，读完恢复运行；`on_failure.keep_halted` 为 true 时保持暂停），保存到报告目录，格式与诊断页的快照文件相同，可直接在诊断页打开。快照文件与报告同名，扩展名为 `.snapshot.json`（与诊断页保存的快照相同，诊断页的列表能列出它）。快照本身失败只记在报告里，不改变结果；探针断线（`FLOW_TRANSPORT_ERROR`）时不读快照。
- 取消：等待中每 50 ms 内检查一次；烧录在现有的安全点停止。当前步骤记为 `cancelled`，其余为 `skipped`，结果为 `cancelled`，不读快照。取消和失败都不自动复位目标。
- 结束时（任何结果）停止流程启动的 RTT 采集、关闭流程打开的串口；已写的日志保留。

结果分四种：`passed`；`failed`（被测设备没有满足条件：`FLOW_MATCH_TIMEOUT`、`FLOW_FAIL_MATCHED`、`FLOW_TOTAL_TIMEOUT`）；`error`（流程没能正常执行：其余错误码）；`cancelled`。

## 报告

`flow_run` 的结果就是报告，同时写入 `report_dir/flow-YYYYMMDD-HHMMSS-<id8>.json`（独占创建，不覆盖；时间为开始的本地时间，ID 为 `run_id` 前 8 位；报告或同名快照已存在时依次改用 `-2`、`-3` 后缀）。报告写不成时结果照常返回，`files.report` 为 null。

| 字段 | 含义 |
| --- | --- |
| `format` / `version` | `daplink-tools/flow-report` / `1` |
| `run_id` | 本次运行的 ID |
| `result` | `passed`、`failed`、`error`、`cancelled` |
| `reason` | 未通过时：`code`、`step`（序号）、`message` |
| `started_at` / `finished_at` / `duration_ms` | 时间 |
| `flow` | 名称、步骤数、流程对象的 SHA256、完整流程对象；SHA256 的输入是键排序、无空白、不转义非 ASCII 字符的 UTF-8 JSON |
| `environment` | 工具版本、后端、探针身份、目标、时钟、连接方式、复位方式；不记录计算机名和用户名 |
| `sources` | 每个来源实际使用的配置（`config`）和流程写下的日志（`record_files`）。RTT：`started_by_flow`（采集已在进行时沿用，为 false）、控制块地址 `address`；串口：`opened_by_flow`、端口 `port` 及其出处 `port_from`（`flow` 流程文件、`ports` 运行参数、`probe` 按探针序列号找到的虚拟串口）、设备信息 `device` |
| `steps` | 每步：`index`、`type`、`label`、`status`、`started_ms`、`duration_ms`、`detail` |
| `transcript` | 运行期间各来源的行：`t_ms`、`source`、`channel`、`text`，以及 `partial`；最多 5000 行，超出时保留最后 5000 行并在 `transcript_dropped` 记下丢掉的行数 |
| `snapshot` | 失败快照：`path`、`error`、`kept_halted`；没有读取时为 null |
| `files` | `report`（报告文件）、`logs`（流程写下的日志文件） |

各步骤的 `detail`：

- `program`：每个镜像的路径（原样与解析后的绝对路径）、大小、SHA256，写入字节数，`verified`，复位后的状态。
- `reset`：复位方式、复位后的状态。
- `wait`：来源、通道、条件、超时；通过时 `matched`：`t_ms`、`offset_ms`（距步骤开始；行在步骤开始前已经到达时为负）、`channel`、`line`、`groups`（正则的分组，最多前 9 个；`contains` 为空列表）、`partial`；失败条件满足时 `failed_by`：`condition`、`from`（`step` 或 `flow`）、`index`（在该列表中的位置）、`source`、`t_ms`、`channel`、`line`、`partial`；超时（包括流程总超时）时 `last_lines`：按来源名分组，各自读取位置之后的最后 20 行，每行 `t_ms`、`channel`、`text`、`partial`。
- `observe`：时长、检查的行数；失败时同 `wait`。
- `send`：来源、通道、发送的字节数和内容（文字或十六进制，最多 256 字符）、是否完整写出。
- `delay`：时长。

报告和样例中的路径都是本机路径，报告不另外复制镜像或 ELF。

## 安全边界

开发计划要求“自动流程没有任意代码执行入口”：

- 流程只有上表的步骤和字段；模式封闭，未知字段拒绝，不按名称动态查找处理函数。
- 没有脚本、表达式求值、外部命令、环境变量展开、插件或模板；条件只做文字包含和正则匹配，匹配结果只用于判断和写进报告。
- 文件只读取镜像（与烧录页相同的格式）；只在报告目录写文件，文件名由工具生成并独占创建。流程不能改变连接、探针、目标或后端设置，也不能使用 GDB、OpenOCD 命令或内存写入。
- 正则用 Python `re`，没有回溯时间限制。模式最多 256 字符、行最多 4000 字符，仍应避免嵌套的重复量词；流程由本机用户自己编写。
- 打开项目配置或流程文件不会运行流程；运行需要在界面点击或执行命令行。

## 命令行 daplink-flow

```text
daplink-flow check FLOW.json
daplink-flow run FLOW.json --probe 序列号 [--probe-type cmsisdap|jlink] [--target nrf54l] [--frequency 10000000]
             [--port 来源名=COM7] [--report-dir DIR] [--no-record] [--demo] [--json]
```

- 与 `daplink-rtt` 一样在本进程中使用 OperationService，不启动界面和 worker；以附加方式连接，结束后断开。
- `check` 只校验流程并列出步骤；`run` 逐步打印状态，`--json` 时只在最后输出报告。
- 退出码：0 通过，1 失败（`failed`），2 流程或参数无效、连接失败、执行出错（`error`），130 按 Ctrl+C 取消。
- 报告目录默认 `<工具目录>\reports`（`paths.default_report_dir()`，新增），界面也用这个默认值。

## 错误码

命令级（`error` 事件），沿用 [多探针接口](probe-api.md#错误和信号) 的 `code` 和 `details`：

| code | 场景 | details |
| --- | --- | --- |
| `FLOW_INVALID` | 流程不符合本约定 | `path`、`message` |
| `FLOW_REPORT_FAILED` | 报告目录无法创建或不可写 | `path` |

`TARGET_OWNED_BY_GDB` 见 [调试服务接口](debug-api.md#错误码)。报告中的步骤错误码（`FLOW_MATCH_TIMEOUT`、`FLOW_FAIL_MATCHED`、`FLOW_TOTAL_TIMEOUT`、`FLOW_SOURCE_UNAVAILABLE`、`FLOW_STEP_ERROR`、`FLOW_TRANSPORT_ERROR`、`FLOW_CANCELLED`）不是 `error` 事件。

## 界面

- 放在烧录页：标题行增加分段切换“烧录 / 自动验证”。流程总是从烧录开始，与烧录页共用镜像；导航栏不再增加项。
- 自动验证部分：流程列表、步骤编辑（只能选上表的步骤类型，参数用表单填写）、运行与取消、逐步状态、结果和报告（匹配到的行、失败原因、各来源最后的输出、快照可在诊断页打开）。
- `program` 步骤可以选“使用烧录页的镜像”，提交给 worker 和导出文件时换成具体路径。
- 流程保存在项目配置的 `flows` 字段（列表）；可以导出为单独的流程文件供命令行使用，也可以导入。导出时文件路径（`program` 步骤的 `files[].path`、RTT 来源的 `elf`）写成相对流程文件所在目录的路径，与流程文件在同一上级目录下时用 `../`，在另一个盘上时保留绝对路径；导入时按流程文件所在目录换成绝对路径。项目配置中的流程按相对项目配置文件所在目录保存，见[路径的保存方式](ui-design.md#路径的保存方式)。
- 实际布局见 [桌面界面设计](ui-design.md#自动验证)。项目配置里，选了“使用烧录页的镜像”的 `program` 步骤保存为 `"use_program_images": true`，不写 `files`；运行和导出时换成烧录页当前的镜像并重新校验，烧录页没有镜像时报 `FLOW_INVALID`（`path` 为 `steps[i].files`）。界面的报告目录和当前选中的流程保存在本机设置的 `ui.flows`。
- 自动验证模式下 F5 运行当前流程；GDB 服务占用目标时不能运行，按钮提示原因。

## 默认选择

| 项目 | 默认 | 理由 |
| --- | --- | --- |
| 流程形式 | 封闭的 JSON 步骤列表 | 满足“没有任意代码执行入口”；能校验、能比较、能放进项目配置和版本库 |
| 运行位置 | worker 中的一个前台任务 | 烧录、复位、RTT、串口在同一时间线上；取消和超时由同一处计时 |
| 烧录后 | 复位运行 | 自动验证通常要看启动输出 |
| 匹配单位 | 行，含未结束的行 | 与日志一致，可追溯；未结束的行使提示符也能匹配 |
| 读取位置 | 烧录和复位时清空，匹配后前移 | 不把旧固件的输出当成结果；同一文字出现两次才能通过两个等待 |
| 失败时 | 读取故障快照，恢复运行 | 卡死、HardFault 时最有用的现场；读完不改变运行状态 |
| 取消和失败后 | 不复位目标 | 保留现场，由用户决定 |
| 串口端口 | 可写 `probe` | 同一项目在不同电脑上的端口号不同 |
| 日志 | 流程打开的采集写到报告目录 | 报告与完整日志放在一起，便于归档 |
| 报告目录 | `<工具目录>\reports` | 与 RTT 日志、备份、快照并列 |

## 本期不做

- 循环、条件分支、变量、重试次数和多次运行统计（重复执行可以多次运行命令行）。
- 读写内存或变量作为判断条件、写外设寄存器、GPIO 和电源控制。
- 整片擦除、恢复保护等步骤。
- 并行运行多个流程、多块板子同时验证。
- 生成 JUnit 等测试报告格式（报告是 JSON，可以另行转换）。

## 测试与验收

core（不需要硬件）：

- 校验：样例中的有效流程通过；每类无效流程（未知字段、错误类型、范围、来源引用、条件为空、正则错误、`observe` 没有失败条件）返回 `FLOW_INVALID` 和正确的 `path`。
- 匹配：分行、跨块拼行、未结束的行、ANSI 和控制字符、读取位置的移动、同一行同时满足 `match` 和失败条件、流程级与步骤级失败条件、每行只检查一次。
- 报告：字段齐全，SHA256 稳定，记录 5000 行上限，文件独占创建。

worker（模拟后端与模拟串口）：

- 样例中的流程：通过、等待超时、失败条件、总超时、RTT 找不到、串口来源 `probe` 找不到、烧录失败（`FLOW_STEP_ERROR`）、取消（等待中、烧录中）。
- 运行中沿用已有的 RTT 采集和已打开的端口；流程启动的在结束后停止和关闭；关闭流程正在用的端口被拒绝。
- 失败快照保存后能被诊断页的快照读取函数打开。
- 运行中 RTT 采集、变量采样的暂停与恢复与单独烧录相同。

命令行：退出码、`--port` 替换、`--json` 输出、Ctrl+C 取消（用模拟后端）。

界面（模拟 worker，离屏渲染）：编辑并保存流程、使用烧录页的镜像、运行时的逐步状态、通过和失败的结果、打开快照、取消、项目配置往返；深浅主题截图。

## 批次

| 批次 | 内容 | 状态 |
| --- | --- | --- |
| A 契约（本文） | 接口和样例 | 完成（2026-12-22） |
| B 实现 | 后端：`flow/`、`flow_run`、命令行入口；模拟串口与模拟目标联动。界面：烧录页的自动验证部分、`WorkerClient.flow_event` | 完成（2026-12-22） |
| C 接通 | 模拟模式端到端：样例流程在窗口和命令行中运行、报告与快照 | 完成（2026-12-22） |
| D 验证 | 完整回归；更新 README、architecture、ui-design、development-plan；截图；记录实机待验证项 | 完成（2026-12-22，实机部分见下） |

## 实机待验证

- nRF54L15 + DAPLink：烧录后复位运行，Zephyr 固件的 RTT 启动输出能否在默认 `search_timeout_ms` 内定位并匹配；控制块地址随固件变化时的重新定位。
- 通过 DAPLink 虚拟串口等待启动输出：串口在烧录期间保持打开，复位后的第一行不丢。
- 失败快照：固件卡在 HardFault 循环、看门狗复位、锁死时的快照内容。
- 长流程（数十分钟）的总超时、取消和报告大小。
- 以上在 J-Link 上的表现。
