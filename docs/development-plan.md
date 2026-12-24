# 功能扩展开发计划

## 当前基线与优先级

基础功能已完成：烧录、擦除、内存读写、复位控制、项目配置，以及 RTT 收发、日志记录、保留和导出。F1 开始前的基线为 285 项自动化测试通过；这不代表全部硬件组合已验收。近期 RTT 的 No ACK 根因尚未确定，继续利用诊断数据观察，现阶段不自动降低用户时钟或重试不确定的写操作。

后续以功能扩展为主线，稳定性修复随阶段交付，不作为所有新功能的前置阻塞。F1 已完成批次 A（接口约定、离线样例及模拟 worker）和批次 B（后端与界面同步实现，2026-12-18，软件接通），进展见下文“F1 完成清单”。F2 已完成批次 A（[存储与固件接口](storage-api.md) 与样例）、B（后端与界面实现）和 C（模拟模式端到端接通，2026-12-21），进展见“F2 完成清单”。F3、F4 已完成批次 A（[变量观察接口](watch-api.md)、[故障与寄存器接口](fault-api.md)、样例、示例固件和示例 SVD，2026-12-21）。F3 另已完成 B（后端与界面实现）、C（模拟模式端到端接通）和 D 的模拟部分（2026-12-21），进展见“F3 完成清单”。F4 另已完成 B（后端与界面实现）、C（模拟模式端到端接通）和 D 的模拟部分（2026-12-22），进展见“F4 完成清单”。F5、F6 已完成批次 A（[串口接口](serial-api.md)、[自动验证接口](flow-api.md)、[调试服务接口](debug-api.md) 与样例）、B（后端与界面实现）、C（模拟模式端到端接通）和 D 的模拟部分（2026-12-22），进展见“F5 完成清单”“F6 完成清单”。

| 阶段 | 交付范围 | 完成标准 | 前后端如何并行 |
| --- | --- | --- | --- |
| F1 多探针 | CMSIS-DAP 与 J-Link 共用现有操作；探针类型、完整身份、驱动可用状态；旧配置兼容 | 不同驱动的同序列号不会混选；缺少 SDK 有明确原因；旧 CMSIS-DAP 工作流不退化；烧录、内存、RTT 经适配测试 | 本期接口固定在 [多探针接口](probe-api.md)，UI 立即用模拟 worker 开发 |
| F2 存储与固件 | 指定区域备份/恢复、芯片与文件比对、离线文件比对、多镜像地址重叠检查与烧录 | 范围、格式、差异和源文件哈希可追溯；恢复使用现有准备/执行和校验流程；配置区继续按既有边界处理 | 接口固定在 [存储与固件接口](storage-api.md)（已实现，软件接通） |
| F3 变量观察 | 指定地址和 ELF 符号读取；整数/浮点/数组；可配置周期和采样记录 | 类型、字节序、地址来源明确；前台任务优先；显示缓存有上限；运行中采样标明非原子快照 | 后端提供结构化采样流，UI 独立设计观察、历史和曲线呈现；接口见 [变量观察接口](watch-api.md)（已实现，软件接通） |
| F4 故障与寄存器 | PC/LR/SP、Cortex-M 故障寄存器、受支持的堆栈帧解析、ELF 地址符号化、SVD 只读查看 | 报告保留原始值和解析依据；读不到的安全域/寄存器明确说明；不凭不完整信息伪造调用栈 | 先给离线故障快照和 SVD 样例，UI 可先完成报告与查看交互；接口见 [故障与寄存器接口](fault-api.md)（已实现，软件接通） |
| F5 串口与自动验证 | COM 文本/HEX 收发和记录；声明式烧录→复位→等待 RTT/串口条件→报告 | 串口不占用 SWD 会话；条件、超时、取消可追溯；自动流程没有任意代码执行入口 | 串口事件与流程状态先定接口，日志格式复用，界面独立实现；接口见 [串口接口](serial-api.md)、[自动验证接口](flow-api.md)（模拟模式接通，实机待验证） |
| F6 调试后端 | OpenOCD 后端、GDB 服务启停、端口与探针所有权 | 外部进程和资源能回收；不与现有 pyOCD 会话争用同一探针；能力按实现和目标开放 | 先固定后端生命周期和 GDB 状态接口，再开发后端与界面；接口见 [调试服务接口](debug-api.md)（模拟模式接通；pyOCD GDB 服务已实机验证，OpenOCD 待验证） |

ST-Link 可在 F1 的身份和驱动注册机制完成后作为独立增量加入；F1 首个交付只要求 CMSIS-DAP + J-Link。SWO、多核、安全域和生产批量流程独立排期，不与首个多探针交付捆绑。芯片专属 Recover 已为 pyOCD 内置的 nRF54L15 / nRF54LM20A 实现（见[nRF54L Recover](architecture.md#nrf54l-recover)），经过模拟测试和实机标识读取，尚未在锁定芯片上验收。便携打包已完成：`scripts/build_exe.py` 生成单个 exe 或文件夹版，带 pyOCD 和 OpenOCD，生成后自检，见[便携版打包](packaging.md)。

## 通用设计框架

```mermaid
flowchart TD
    UI[桌面页面与交互] --> Client[WorkerClient 命令与事件]
    CLI[命令行] --> Service[OperationService]
    Client --> Worker[worker 单硬件线程]
    Worker --> Service
    Service --> Modules[固件 / 存储 / RTT / 后续采样和流程]
    Modules --> Backend[后端接口与探针所有权]
    Backend --> PyOCD[PyOcdBackend]
    PyOCD --> Registry[探针身份与驱动注册]
    Registry --> CMSIS[CMSIS-DAP 驱动]
    Registry --> JLink[J-Link 驱动]
    Registry -.后续.-> STLink[ST-Link 驱动]
    Backend -.后续.-> OpenOCD[OpenOCD 适配器]
    Backend -.模拟环境.-> Demo[模拟适配器]
```

探针类型、执行后端、目标芯片和业务功能分别建模。J-Link 是 pyOCD 的一个探针驱动，本期不额外创建一套 J-Link 烧录或 RTT 实现；原生 J-Link SDK 后端在确有性能或专有功能需求时再评估。

能力分为三层：探针硬件声明的传输能力、后端已经实现的功能、当前目标会话可执行的操作。界面根据最终 `info.capabilities` 开放业务功能，不根据探针品牌推断支持范围。探针支持 SWO/JTAG 不等于本工具已经实现对应功能。

全部目标硬件访问继续由 worker 串行执行。RTT、后续变量采样、烧录和 GDB 都必须经过统一所有权和调度；页面不创建 Session，也不再启动另一个程序争用同一探针。串口可以使用独立传输通道，但其生命周期及关闭行为同样由应用管理。

## F1 模块划分

以下模块已按此划分创建（批次 B）。接口字段及行为以 [probe-api.md](probe-api.md) 为准。批次 B 期间后端与 UI 暂由同一人负责，仍按下表分文件，便于按侧分别提交。

| 模块 | 责任 | 本期负责侧 |
| --- | --- | --- |
| `core/probes.py`（新增） | 探针描述、驱动状态、身份校验与旧配置规范化，无 Qt/USB 访问 | 后端 |
| `core/errors.py`（新增） | 带 code/details 的 ToolError，供各层抛出结构化错误 | 后端 |
| `core/models.py` | ConnectionConfig 尾部追加 backend/probe_type，保留原有字段及构造兼容 | 后端 |
| `backends/probe_registry.py`（新增） | 按驱动枚举、SDK 状态检查、完整身份唯一匹配；隔离单驱动失败 | 后端 |
| `backends/pyocd_backend.py` | 复用 Session、Flash 算法与内存操作；通过注册表选择探针 | 后端 |
| `backends/demo.py` | 在显式模拟模式下提供混合类型与故障场景，不自动替代真实后端 | 后端 |
| `core/service.py`、`worker.py` | additive 协议字段、错误 code/details、原任务生命周期 | 后端 |
| `rtt/controller.py`、`rtt/cli.py` | RTT 重连保留完整连接身份；命令行增加类型选项 | 后端 |
| `ui/probe_model.py`（新增） | 新旧描述转换、opaque key 到连接配置映射、选择保留 | UI |
| `ui/pages.py`、`ui/main_window.py` | 探针选择、驱动状态、连接/断线和能力绑定；布局与交互自主设计 | UI |
| `ui/client.py`、`app.py` | 保留原信号，增加结构化错误转发；窗口模拟模式可选场景；不改变硬件逻辑 | UI |
| `docs/probe-api.md`、`examples/probe-api-v2.json` | 双方共享的字段和场景基线 | 接口整合 |

## 并行开发批次

| 批次 | 后端任务 | UI 任务 | 接口/验收交点 |
| --- | --- | --- | --- |
| A 契约就绪（完成） | 给出接口、兼容规则、样例和纯离线模拟 worker | 读取契约，自主评估设计；用样例验证状态和配置模型 | 样例可运行，能列出混合探针、缺少 SDK、占用和旧协议场景 |
| B 同步实现（完成，软件接通） | 注册表、配置模型、精确选择、错误码、J-Link Session 选项、适配测试 | 连接 UI、选择保留、驱动状态、新旧配置适配、UI 测试 | 双方按相同字段开发；UI 此时不依赖真实 J-Link |
| C 操作接通 | 验证原有下载/擦除/内存/控制/RTT 共用新探针身份，补重连和同序列号测试 | 用真实 worker 替换模拟 worker；业务流程与能力联调 | 请求、结果、错误、配置往返与原操作语义一致 |
| D 合并与验证 | 完整回归、CLI、缺少 SDK、异常退出和资源释放 | 完整窗口、旧配置、切换目标、跨页与 RTT 状态回归 | 两侧检查通过；后续按实际可用设备记录实机验证结果 |

实机测试不阻塞 A/B 的并行开发。模拟通过时只标为“软件接通”，只有验证过的探针/固件/目标/SDK 组合才标为“实机通过”。

## 协作规则

- 建议在不同分支或 worktree 开发，例如 `feature/probe-backend` 与 `feature/probe-ui`，从同一契约基线开始。若共用目录，遵守上表的文件归属，避免同改一个文件。
- 后端不改 UI 布局、视觉和交互；UI 不修改 Session、Flash、目标读写或核心配置解析。需要跨边界的改动先更新契约，由对应负责侧实现。
- 共享契约变更先更新文档和样例，再改变生产者/消费者；未知字段允许忽略，已约定字段不悄悄换含义。变更说明注明版本、影响和迁移方式。
- UI 可用模拟 worker 立即推进；真实后端必须跑相同场景。模拟 worker 是开发夹具，不是实际产品功能，也不自动作为硬件失败时的回退。
- 每个批次以可审阅改动、契约样例和测试结果交接。Git 提交使用 Conventional Commits 和中文描述，按后端/UI/必要的整合改动分别提交；文件和提交说明使用中性技术命名。

## F1 完成清单

勾选表示软件接通：在模拟 worker、离线夹具和 pyOCD 适配替身上通过自动化测试。实机验证另行记录，见本节末尾。

- [x] CMSIS-DAP 与 J-Link 可同时发现；一个驱动不可用不影响另一个。（`test_probe_registry.py`、`test_probe_service.py`）
- [x] 驱动 SDK 缺失、驱动加载失败、探针未找到、探针占用可区分。（错误码与驱动状态；界面横幅标题按错误码区分）
- [x] 按 backend + probe_type + 完整 probe_id 唯一连接；同类型重复序列号拒绝连接。（不经 pyOCD 的子串匹配；`test_pyocd_adapter.py`、`test_probe_ui.py`）
- [x] 旧配置缺少新增字段时仍只指向 CMSIS-DAP；不存在时不改选其它设备。
- [x] 新 UI 可识别旧 worker，只开放旧 worker 已支持的类型，不向其提交 J-Link 请求。（离线夹具 legacy 场景）
- [x] J-Link SDK 本期不自动控制目标供电、不弹交互式选择窗口、不隐式解锁擦除。（Session 选项 `jlink.power=False`、`jlink.non_interactive=True`、`auto_unlock=False`，由适配测试检查）
- [ ] 所有已有操作及 RTT 重连使用同一选定身份，无第二 Session 抢占。软件接通部分：模拟模式下选 J-Link 后，烧录和 RTT 采集的自动连接都带该身份，RTT 以附加方式连接；RTT 重连固定原身份、原探针不在时等待而不改选。待批次 C：在真实 worker 上逐项核对擦除、内存读写、控制。
- [x] 请求时钟与实际可知时钟区分；无法查询实际值时不伪造。（`actual_frequency` 为 null；设备页标“请求值”）
- [ ] 后端场景测试、UI 离线测试、旧功能回归和打包入口检查完成。已完成：后端场景、UI 离线（含旧 worker）、完整回归；`--worker` 与 frozen 入口的命令行参数有测试。打包产物的自检在本机加载了 pylink 和 SEGGER 软件库，打包后的 `--worker` 启动到就绪（[便携版打包](packaging.md#自检)）；未完成：没有装 SEGGER 软件的电脑上的提示，以及打包产物连接真实 J-Link。
- [ ] 记录实机覆盖及未验证项；发布能力描述与验证范围一致。README 已注明 J-Link 尚未实机验证。

实机待验证：真实 J-Link 的枚举、连接、烧录、擦除、内存读写、RTT 与重连；pylink 报告“被占用”的实际文本能否识别为 `PROBE_BUSY`；未装或后装 SEGGER 软件包时的提示；同一台电脑上 CMSIS-DAP 与 J-Link 同时连接。

## F2 完成清单

勾选表示软件接通：在模拟后端、离线夹具和离屏界面上通过自动化测试。接口和格式见 [存储与固件接口](storage-api.md)。批次 B 期间后端与界面仍由同一人负责，按后端（core、backends、service、worker）、界面（ui）和文档分文件，便于分别提交。

- [x] 备份：按区域或地址范围读取（`read_ranges`，可选读取时暂停、读完恢复），写出 Intel HEX 或 BIN（每段一个文件）和描述文件，写出后重新加载核对；同名时换名，不覆盖已有文件。（`test_backup.py`、`test_storage_service.py`、`test_storage_ui.py`）
- [x] 完整性：数据文件、覆盖的地址或某段 SHA256 不符时分别给出 `BACKUP_INVALID`、`BACKUP_MODIFIED`；列表标出已修改、缺少数据和无法识别的备份，它们不能恢复，也不能参与比对。
- [x] 恢复：按段选择，经 prepare、确认、execute 和逐字节读回，完成后默认复位运行（可改为保持暂停）；配置区不写；没有对齐擦除块时保留块内其它字节；备份来自其它目标时计划带 `TARGET_MISMATCH`，确认框醒目显示。
- [x] 默认值：备份格式、读取时暂停、恢复后复位、目标不同只警告、镜像重叠一律拒绝、差异合并间隔 16 字节，理由见 [存储与固件接口](storage-api.md#默认选择)。
- [x] 比对：文件、备份、芯片任选两侧（最多一侧是芯片）；差异区合并、分页、对照、跳转和文本报告；文件之间的比对不经过 worker，后端忙碌时也能进行。（`test_compare.py`、`test_storage_ui.py`）
- [x] 多镜像：1–16 个镜像，每个 BIN 单独填写地址；预览标出重叠并禁止烧录，后端以 `IMAGE_OVERLAP` 拒绝；共用的擦除块只擦一次；烧录后逐镜像校验；项目配置保存全部镜像。
- [x] 校验失败带 `VERIFY_MISMATCH` 和第一个不同字节；界面的“查看差异”直接打开对应镜像或备份与芯片的比对。
- [x] 能力：后端没有 `backup`、`restore`、`compare`、`multi_image` 时对应入口不可用；文件比对和多镜像预览不受影响。
- [x] 兼容：当前页改为按名称保存，旧版本按序号保存的页面换算到原来的页；没有备份和多镜像字段的旧项目配置照常加载。
- [ ] 实机验证（见下）。

另外：HEX 解析改为 `core/hexfile.py` 的逐行解析（固件预览和烧录也使用），worker 的 stderr 固定为 UTF-8，窗口日志中来自后端 stderr 的中文（参数错误、异常堆栈）不再因控制台代码页而乱码。

实机待验证：nRF54L15 运行中读取 RRAM 和 UICR、读取时暂停与恢复；整片 RRAM 备份与恢复的耗时；恢复未对齐擦除块时保留块内其它字节；受保护目标上读取 UICR 的报错；多镜像（如 MCUboot 与签名应用）烧录、逐镜像校验及共用擦除块；校验失败后“查看差异”读到的芯片内容；以上流程在 J-Link 上的表现。

## F3 完成清单

勾选表示软件接通：在模拟后端、离线夹具和离屏界面上通过自动化测试。接口和格式见 [变量观察接口](watch-api.md)，界面见 [桌面界面设计](ui-design.md#变量页)。后端与界面仍由同一人负责，按后端（core、backends、service、worker）、界面（ui）和文档分文件，便于分别提交。

- [x] ELF：后台加载，快速索引后即可搜索，完整扫描（含函数内静态变量）在后台继续；非 ELF、64 位、非 ARM 和过大的文件返回 `ELF_INVALID`。（`core/elf.py`，`test_watch_core.py`）
- [x] 地址来源：表达式（成员、下标、`文件名::标识符`、`文件名::函数名::标识符`）、只在符号表中的符号和按地址添加三种，每项写明地址、类型、字节序和来源；解析失败的项标红并写明原因，不参与采样。（`core/watch.py`）
- [x] 类型：整数、浮点、枚举、布尔、位域、`char`、指针、数组（含多维）和结构体（展开为成员），以及按字节读取；大端与有符号位域另有测试。
- [x] 采样：1–64 项、合计 4,096 字节，周期 10–60,000 ms；相近的范围合并为较少的读取，后端 `sample()` 每次读取这些范围并带回 CPU 状态；周期小于 100 ms 时每 100 ms 合并发送一次；一次采样超过周期时跳过的周期计入 `missed`，不补采。（`core/sampler.py`，`test_watch_sampler.py`、`test_watch_worker.py`）
- [x] 前台任务优先：与 RTT 相同，`execute`、`control`、`read`、`read_ranges`、`verify`、`prepare` 之前暂停采样。`execute`（烧录、擦除、写内存、恢复）成功后停在 `target_written`，由界面比对 ELF 决定“继续采样”或“重新解析并开始”；其余成功后自动继续；失败或取消时停在 `operation_failed`。
- [x] 运行中采样标明非原子快照：每个采样带读取用时 `span_ms` 和 CPU 状态，界面写明“各项不是同一时刻读取”或“CPU 暂停时采样”。
- [x] 显示缓存有上限：默认 100,000 个采样，可选 10,000–1,000,000，超出时丢弃最早的并提示；数值和曲线最多每 200 ms 刷新一次。
- [x] 记录：界面进程的后台线程写 CSV（UTF-8 带 BOM）和描述文件，默认目录 `<工具目录>\watch`；采样中可以随时打开或关闭；写入失败时停止记录，采样继续。（`core/watchrecord.py`）
- [x] 连接与断线：未连接时以附加方式连接，不复位、不暂停目标；断开或重新连接时停止；探针断线时进入 `waiting`，可与 RTT 同时进行。
- [x] 能力：后端没有 `watch` 时“开始采样”不可用并注明原因；没有变量页字段的旧项目配置照常加载。
- [ ] 实机验证（见下）。

实机待验证：见 [变量观察接口](watch-api.md#实机待验证)，主要是 pyOCD 后端 `sample()` 在 nRF54L15 上 10 ms 和 100 ms 周期的读取用时和 `missed`、读取运行中的目标对固件的影响、低功耗时的读取失败、拔出探针后的等待与重连、与 RTT 同时进行、烧录后的提示，以及大型 Zephyr ELF 的加载时间和 J-Link 上的表现。

## F4 完成清单

勾选表示软件接通：在模拟后端、离线夹具和离屏界面上通过自动化测试。接口和格式见 [故障与寄存器接口](fault-api.md)，界面见 [桌面界面设计](ui-design.md#诊断页)。后端与界面仍由同一人负责，按后端（core、backends、service、worker）、界面（ui）和文档分文件，便于分别提交。

- [x] 快照：`core_snapshot` 读取内核寄存器、系统控制块（有安全扩展时另读非安全别名）、各栈指针向上的栈和 PC 附近的代码；只恢复本命令暂停的 CPU（运行中、睡眠、已暂停、锁死、复位中各有测试）；`halt` 为 false 时不读内核寄存器；读不到的寄存器写明原因，不算失败。（`core/diagnostics.py`，`test_fault_worker.py`）
- [x] 分析：种类（故障、锁死、无法判断、没有故障）、异常与升级、故障寄存器逐位、故障地址是否有效、异常栈帧（基本、扩展、附加状态、对齐填充、另一安全状态）、位置与指令、ELF 核对；样例的六个场景逐项一致。（`core/fault.py`，`test_fault_core.py`）
- [x] 回溯只用 CFI：每一帧带依据，经过 EXC_RETURN 进入异常栈帧；没有 CFI、栈内容不够、CFA 不增大、返回地址无效、FNC_RETURN 时停止并写明原因，不猜调用链。（`core/unwind.py`）
- [x] 快照文件：`.snapshot.json` 另记 ELF 的名称和 SHA-256，读回一致，同名时加序号；格式或版本不对时返回 `SNAPSHOT_INVALID`；离线打开后与 ELF 一起重新分析，ELF 与记录的不同时提示。
- [x] SVD：派生、数组、簇、继承、三种位写法和枚举；示例 SVD 展开后与样例一致；pyOCD 自带的 nrf54l15.svd 有 183 个外设，列出外设约 1 ms，最慢的外设展开约 66 ms；XML 错误返回 `SVD_INVALID` 并带行号。（`core/svd.py`，`test_svd.py`）
- [x] 外设读取：`read_mmio` 一次 1–1024 个寄存器，宽度 8/16/32 且对齐，不暂停 CPU，单个失败写在结果里；界面跳过只写和有读取副作用的寄存器，后者确认后才读，超过 1024 个时分多次读取。
- [x] 前台任务：两个命令执行前后与 `read` 一样暂停和恢复 RTT、变量采样；未连接时以附加方式连接，不复位、不暂停目标。
- [x] 界面：诊断页（导航第 9 项）分故障和外设两部分；报告、回溯依据、保存与导出、离线打开；目标自带的 SVD 在连接后自动加载。（`ui/diagnostics_page.py`，`test_fault_ui.py`）
- [x] 能力：后端没有 `core_snapshot`、`read_mmio` 时对应读取不可用并注明原因，快照文件和 SVD 照常打开；没有诊断页字段的旧项目配置照常加载。
- [ ] 实机验证（见下）。

实机待验证：见 [故障与寄存器接口](fault-api.md#实机待验证)，主要是 nRF54L15 上快照的用时和寄存器名、没有安全调试权限时的读取、真实故障固件的回溯与 IDE 对照、暂停与恢复对运行中固件的影响、外设读取的总线错误和访问宽度、目标自带 SVD 的来源，以及与 RTT、变量采样同时进行和在 J-Link 上的表现。

## F5 完成清单

勾选表示软件接通：在模拟后端、模拟串口（`SIM-UART0`、pyserial 的 `loop://` 和替身端口）、离线夹具和离屏界面上通过自动化测试。接口见 [串口接口](serial-api.md)、[自动验证接口](flow-api.md)，界面见 [桌面界面设计](ui-design.md#串口终端) 和 [自动验证](ui-design.md#自动验证)。

- [x] 串口不占用 SWD 会话：串口命令在 worker 的独立通道执行，不打开探针；烧录、备份等前台任务进行时照常收发。（`serialport/`，`test_serial.py`）
- [x] 端口列表：按名称中的数字排序；与探针的完整 USB 序列号匹配，当前探针的虚拟串口标为“当前探针”；列出端口不打开端口。
- [x] 收发：文本与 HEX、UTF-8 / GBK 跨块解码、两种分行方式；分块发送，流控停住时报告部分写入；修改波特率和编码后继续收发。
- [x] 断开与重新打开：端口消失时进入 `disconnected`，重新出现后自动打开（`generation` 加 1），记录文件不变。
- [x] 记录：复用 RTT 的记录与文本日志（前缀、说明行、`.part`、关闭后保留切换、分卷）；数据事件过多时汇总为 `serial_gap`，RTT 和命令结果不受影响。
- [x] 流程：步骤（烧录、复位、等待、观察、发送、延时）和条件（包含、正则）封闭，未知字段拒绝；没有脚本、表达式、外部命令和环境变量展开。（`flow/schema.py`、`flow/matcher.py`，`test_flow_core.py`）
- [x] 运行：`flow_run` 逐步发送 `flow_step`；等待超时、失败条件、总超时、取消、步骤出错、探针断线各有结果和错误码；失败后读取故障快照，可在诊断页打开；结束时停止流程启动的 RTT、关闭流程打开的串口。（`flow/runner.py`、`flow/host.py`，`test_flow_runner.py`、`test_flow_worker.py`）
- [x] 报告：独占创建、不覆盖；记下流程的 SHA-256、环境（不含计算机名和用户名）、来源、逐步详情和各来源的行（最多 5000 行）。（`flow/report.py`）
- [x] 命令行 `daplink-flow check|run`：退出码 0 / 1 / 2 / 130、`--port` 替换、`--json`、Ctrl+C 取消。（`flow/cli.py`，`test_flow_cli.py`）
- [x] 界面：导航“终端”分 RTT 和串口两页，各自在后台接收；烧录页切换“烧录 / 自动验证”：编辑流程、使用烧录页的镜像、F5 运行、逐步状态、结果与报告、导入导出、项目配置往返。（`ui/serial_page.py`、`ui/flow_panel.py`，`test_serial_ui.py`、`test_flow_ui.py`）
- [ ] 实机验证（见下）。

实机待验证：见 [串口接口](serial-api.md#实机待验证) 和 [自动验证接口](flow-api.md#实机待验证)，主要是 DAPLink 虚拟串口与 USB 转串口在高波特率下的完整性、与烧录和 RTT 同时进行时不丢数据、拔插后的自动重新打开、nRF54L15 上烧录后等待 RTT 和串口的启动输出、真实故障固件的失败快照，以及在 J-Link 上的表现。

## F6 完成清单

勾选表示软件接通：在模拟后端、模拟 GDB 服务、模拟 OpenOCD 进程（`backends/openocd_sim.py`，九种场景）和离屏界面上通过自动化测试；另用 OpenOCD 0.12.0 以 `-c noinit` 核对了命令行为，没有连接探针。接口见 [调试服务接口](debug-api.md)，界面见 [桌面界面设计](ui-design.md#调试服务与-openocd)。

- [x] 目标所有权：GDB 服务运行期间只放行 GDB、断开、查找、RTT 与变量采样的状态和停止、串口和 OpenOCD 控制台命令，其余返回 `TARGET_OWNED_BY_GDB`。（`core/ownership.py`）
- [x] GDB 服务：pyOCD 后端和模拟后端的启停、只监听本机、端口占用、客户端连接与断开；断开连接时随之停止；停止后同一端口可以立即重新启动。（`debug/gdb.py`、`debug/pyocd_server.py`、`backends/demo_gdb.py`，`test_gdb.py`、`test_demo_gdb.py`）
- [x] OpenOCD 后端：查找程序与版本、经 Tcl 端口执行命令、Windows 作业对象保证进程随 worker 结束、连接与断开、读写内存、RTT、复位、GDB 端口、控制台；能力按目标配置开放（没有 flash bank 时不能烧录和擦除，界面写明原因）。（`backends/openocd_process.py`、`backends/openocd_backend.py`，`test_openocd_backend.py`）
- [x] 后端路由：按连接设置使用 pyOCD 或 OpenOCD，切换时先让另一个释放探针；查找结果标出每个探针可用的后端和被 OpenOCD 占用的探针。（`backends/router.py`，`test_backend_router.py`）
- [x] 界面：连接设置选择后端，本机设置保存 OpenOCD 程序、接口与目标配置；设备页的调试服务（端口、状态、客户端、复制 GDB 命令和 Cortex-Debug 配置）和 OpenOCD 控制台。（`ui/debug_panel.py`，`test_debug_ui.py`）
- [ ] 实机验证（见下）。pyOCD GDB 服务已于 2026-12-24 在 nRF54L15 上验证：arm-none-eabi-gdb 连接、断点、单步、断开，有客户端时停止；验证中修复了启动失败、停止后遗留客户端线程、停止后仍开着 HardFault 向量捕获三个问题（见[实机验证](debug-api.md#实机验证)）。

实机待验证：见 [调试服务接口](debug-api.md#实机待验证)，主要是 arm-none-eabi-gdb 与 VS Code Cortex-Debug 经两种后端的连接、断点和单步，真实 OpenOCD 连接 DAPLink 和 nRF54L15 时的错误文字、能力和重启用时，以及拔出探针时 OpenOCD 的表现。
