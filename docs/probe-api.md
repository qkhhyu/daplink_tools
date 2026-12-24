# 多探针接口约定

状态：F1 开发契约 v1，已接入生产后端和桌面界面（批次 B，2026-12-18）。PyOcdBackend 通过驱动注册表同时枚举 CMSIS-DAP 与 J-Link，界面、RTT 命令行和 RTT 重连都按本约定的完整身份连接。目前只有模拟和适配测试通过（“软件接通”），J-Link 尚未实机验证；完整功能顺序和完成清单见 [开发计划](development-plan.md)。

可运行夹具：[examples/probe-api-v2.json](../examples/probe-api-v2.json)、[scripts/mock_probe_worker.py](../scripts/mock_probe_worker.py)。其中 `probe_schema=2` 表示多探针发现结果版本；worker 的 JSON 行协议仍是 `protocol=1`，不能修改为 2，否则当前 WorkerClient 会拒绝启动。

## 身份及兼容规则

三个概念独立：backend 是功能执行后端（本期仅 `pyocd`）；probe_type 是该后端使用的探针驱动（本期 `cmsisdap` / `jlink`）；probe_id 是驱动报告的原始完整序列号。

F6 起增加 `openocd` 后端：探针描述新增 `backends`（可以连接它的后端）和 `held_by`，`drivers` 增加 OpenOCD 的状态，连接时 backend 从 `backends` 中选择，probe_type、probe_id 仍来自描述。字段见下文[发现](#发现)和 [调试服务接口](debug-api.md#身份与发现)。

连接身份为 `(backend, probe_type, probe_id)`。发现描述中的 `id` 是供 UI 使用的 opaque key，例如 `jlink:123456789`，不能截断、大小写折叠、按前缀模糊匹配，也不能从显示文字反向解析配置。UI 从选中描述的独立字段组装连接参数。即使原始序列号本身含冒号，也只把它作为完整字符串处理。

原配置的 `probe_id` 继续表示原始完整序列号，不改变含义。ConnectionConfig 在现有字段后追加 `backend="pyocd"`、`probe_type="cmsisdap"`；缺省只表示旧 CMSIS-DAP 配置。发现多个同类型相同完整序列号时拒绝连接，报告 `PROBE_ID_AMBIGUOUS`，不能取第一个。不同驱动相同序列号是两台独立设备。

RTT 重连保存完整 ConnectionConfig，继续固定同一身份并强制 attach；原探针未找到时不改选另一个类型或设备。已有 `auto_unlock=False` 和禁止断开后自动运行的设置保持。

## 发现

请求仍是 `discover {}`。结果保留 `probes`、`targets`，新增以下字段：

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `probe_schema` | integer | 本契约固定 2；缺少表示旧发现格式 |
| `backend` | string | 本期 `pyocd` |
| `drivers` | array | 驱动可用状态，即使没有探针也返回 |
| `probes` | array | 已发现探针；一个不可用驱动不应令整个结果失败 |
| `targets` | string array | 保留现有目标标识，如 `nrf54l`，不是 J-Link SDK 的设备名 |

探针描述：

```json
{
  "id": "jlink:123456789",
  "backend": "pyocd",
  "probe_type": "jlink",
  "serial_number": "123456789",
  "description": "J-Link 示例探针",
  "vendor": "SEGGER",
  "connectable": true,
  "unavailable_code": null,
  "message": "",
  "transport_capabilities": ["swd"],
  "simulated": false
}
```

`connectable=true` 仅表示允许发起连接，不保证目标供电、接线或芯片状态正确。无法在枚举阶段查明传输能力时 `transport_capabilities=null`，不能用空数组伪装已查明不支持。传输能力只用于描述；实际业务按钮以连接后 `info.capabilities` 为准。

驱动状态对象包含 `backend`、`probe_type`、`state`、`code`、`message`。state 为 `available`、`missing_dependency`、`load_failed` 或 `unsupported`；SDK 正常但无探针时仍为 available，probes 中没有该类型。SDK 缺失不是“没有接探针”。占用如果在枚举时可确认，可返回不可连接的描述；否则由 connect 返回错误。

同驱动重复序列号可在发现时合并为一个 `connectable=false`、`unavailable_code="PROBE_ID_AMBIGUOUS"` 的描述，并在 message 说明重复；connect 必须再次验证唯一性，不能仅依赖枚举结果。

F6 起（见 [调试服务接口](debug-api.md#身份与发现)），worker 的发现结果另有：

- `drivers` 末尾多一项 OpenOCD 驱动：`backend` 为 `openocd`、`probe_type` 为 `cmsisdap`，另带 `version`（检测到的版本文字，没有时为 null）和 `executable`（实际使用的程序路径）；模拟时另有 `simulated: true`。`discover` 可带 `{"openocd": {"executable": …}}` 指定程序位置，留空时自动查找。
- 每个探针描述带 `backends`：可以用来连接它的后端，如 `["pyocd", "openocd"]`；OpenOCD 可用时 CMSIS-DAP 探针才有 `openocd`。
- 工具自己的 OpenOCD 正持有的探针带 `held_by: "openocd"`，并且不因被占用而标为不可连接；pyOCD 此时枚举不到它（Windows 上 CMSIS-DAP v2 的独占）时，仍按上次的描述列出。

旧界面忽略这些字段即可；连接请求的 `backend` 为 `openocd` 时才使用 OpenOCD。

## 连接请求

```json
{
  "backend": "pyocd",
  "probe_type": "jlink",
  "probe_id": "123456789",
  "target": "nrf54l",
  "frequency": 1000000,
  "connect_mode": "attach",
  "reset_type": "default",
  "pack": ""
}
```

`probe_id` 必须来自选定描述的 serial_number，不能传 opaque id；backend/probe_type 必须来自该描述。本期仍使用 SWD；后端显式配置 `dap_protocol="swd"`，探针声明 JTAG 不会自动开放 JTAG 操作。显式不支持的 backend/probe_type 返回错误，不忽略后回退默认驱动。

旧配置/旧调用没有新增字段时规范化为 pyocd + cmsisdap。RTT 命令行已增加 `--probe-type cmsisdap|jlink`，默认 cmsisdap，`--probe` 仍为原始完整序列号；旧调用不变。首个 F1 不对外增加未实现的 OpenOCD 选择项。

旧 worker 会忽略未认识的 ConnectionConfig 字段，因此新 UI **只有发现结果 probe_schema=2 才能提交非 CMSIS-DAP 连接**。缺少该字段时，UI 将旧 `{id, description}` 描述按 CMSIS-DAP 解释，并继续发送旧格式请求。这条门槛防止把 J-Link 请求错误连接到同序列号的 CMSIS-DAP。

UI 的选择保留和配置存储分别处理：界面内部可保存 opaque key；持久化的 connection 保存独立 backend、probe_type、原始 probe_id。加载旧配置先规范化身份，再寻找描述；找不到保留“指定探针缺失”，不自动替换。

## 连接结果和能力

保留现有 info 字段及含义，包括 backend（显示文字）、probe、probe_id（原始序列号）、target、state、frequency、regions、capabilities。新增：

| 字段 | 含义 |
| --- | --- |
| `backend_id` | `pyocd`，与现有显示字符串 backend 区分 |
| `probe_type` | 实际使用的驱动 |
| `probe_key` | 对应发现描述的 opaque id |
| `actual_frequency` | 可确认的实际 Hz；不知道时为 null。现有 frequency 继续表示请求值 |
| `transport_capabilities` | 已知的探针传输能力；仍不能用来代替业务 capabilities |

业务 capabilities 继续使用已有字符串：program、verify、read、write、erase_range、erase_all、control、rtt；recover 只在 pyOCD + CMSIS-DAP 连接内置 nRF54L15 / nRF54LM20A 时出现（见 [nRF54L Recover](architecture.md#nrf54l-recover)）。只返回已实现且当前目标可使用的能力，不因 J-Link 型号或 SDK 的能力而承诺本工具具备额外功能。

`--demo` 仍是显式模拟运行环境，不是 ConnectionConfig 的新 backend 类型。模拟描述沿用 backend=pyocd 并带 simulated=true，禁止因此打开实际驱动；真实驱动失败不能回退到模拟器。

## 错误和信号

普通 error 事件继续保留 event、id、command、message、type、cancelled、connected；新增 code 和 details。旧消费者仍可只显示 message。

| code | 含义 |
| --- | --- |
| `PROBE_DRIVER_UNAVAILABLE` | SDK/驱动缺失或不可加载，details 带 probe_type 和 driver_state |
| `PROBE_NOT_FOUND` | 指定类型的完整序列号当前不存在 |
| `PROBE_ID_AMBIGUOUS` | 同驱动存在多个完整序列号相同的设备 |
| `PROBE_BUSY` | 驱动明确报告占用；无法确认的连接失败不能伪装为占用 |
| `PROBE_TYPE_UNSUPPORTED` | 本期未实现该类型 |
| `BACKEND_UNSUPPORTED` | 本期未实现该后端 |
| `TARGET_CONNECT_FAILED` | 探针存在，但目标连接失败；保留底层原因 |

details 至少可带 backend、probe_type、probe_id；不把错误文案当程序分支条件。UI 侧 WorkerClient 增加 `error_detail = Signal(str, dict)`，参数是 command 与完整 error 事件，在原 failed 信号之前发出；原 failed(str, str, bool) 保留，不中断原流程和 busy 清理。后端侧只负责生成事件，不修改 ui/client.py。

## 后端实现约束

- PyOcdBackend 通过驱动注册表枚举和精确解析身份，复用现有 Session 与 Flash 算法，不另写一套 J-Link 烧录/RTT。
- J-Link 使用本项目锁定的 pyOCD 驱动，显式设置 `jlink.power=False`、`jlink.non_interactive=True`；本期不自动控制目标供电。目标名称仍用 pyOCD 标识，不把 `nrf54l` 直接当成 SEGGER 原生设备名。
- 驱动加载和探针枚举不连接目标，不隐式 Recover，不通过 reset 来检查是否有设备。
- 同一 worker 同时只拥有一个目标 Session。用户切换驱动/探针需要显式断开；后台重连不能改变选择。
- SDK 依赖信息与错误分层返回；界面不调用 pylink、USB 或 pyOCD 来补查结果。

## 离线开发入口

```powershell
# 只列出可用模拟场景，不接触硬件
.\.venv\Scripts\python.exe scripts\mock_probe_worker.py --list-scenarios

# 启动 JSON 行模拟 worker；由测试或 WorkerClient 向 stdin 发命令
.\.venv\Scripts\python.exe scripts\mock_probe_worker.py --scenario mixed
```

UI 测试可临时替换 ui.client.worker_command 的返回值为当前 Python、脚本绝对路径和 `--scenario` 参数，以 `MainWindow(demo=True)` 运行（见 `tests/test_probe_ui.py`）。不修改生产 app.py 或 worker.py 来加载此夹具，避免把假设备放入正常发现。

生产 worker 的显式模拟模式另有一组场景，走真实的 service、错误事件和界面流程，只用内存中的模拟探针：

```powershell
# 窗口：mixed（默认）、missing_sdk、jlink_busy、duplicate_serial、no_probes
.\.venv\Scripts\python.exe -m daplink_tools --demo --demo-scenario missing_sdk

# worker 本身；不带 --demo 时 --demo-scenario 被拒绝
.\.venv\Scripts\python.exe -m daplink_tools --worker --demo --demo-scenario jlink_busy
```

模拟 worker 支持 discover/connect/info/disconnect/shutdown；其它业务命令明确返回 MOCK_UNSUPPORTED_COMMAND，不代表烧录、擦除或 RTT 已在新探针上接通。夹具中的 capabilities 是用于业务可用状态展示的计划结果，模拟 worker 不执行这些操作。每个进程只有一个场景，切换场景请重启模拟进程。

可用场景及样例均在 JSON 文件中；同步修改协议时同时修改样例和 mock 的校验，避免两侧各自猜字段。物理断开、长时间 RTT 和烧录后重连由真实适配/集成测试负责，不能用静态夹具宣称实机通过。
