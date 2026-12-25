# 桌面工具实现架构

当前版本以 PySide6 Widgets 为界面、独立 Python 工作进程为硬件宿主、pyOCD 为唯一真实后端。界面不持有 pyOCD Session，领域层不依赖 Qt，全部硬件任务在工作进程的同一操作线程串行执行。模拟后端用于无硬件开发与自动化验收，不会作为真实后端故障时的自动回退。

## 模块职责

| 路径 | 职责 |
| --- | --- |
| `app.py` | 唯一入口：默认启动窗口；`--worker` 启动硬件工作进程，该路径不导入 Qt；`--demo --demo-scenario` 选择模拟探针场景；隐藏的 `--openocd-sim` 运行模拟 OpenOCD 进程；`--self-check` 进入自检 |
| `ui/main_window.py` | 窗口、操作流程编排（自动查找 / 连接 → 操作）、确认、状态、设置与项目配置；RTT 命令、事件分发和发送队列 |
| `ui/pages.py` | 连接栏、烧录（单文件卡与多镜像列表）、内存、擦除、设备页面与确认对话框；只产生操作请求 |
| `ui/backup_page.py` | 备份页：新建备份的区域与范围、备份列表与完整性、所选备份的分段勾选；只产生请求，文件工作由窗口交给后台线程 |
| `ui/compare_page.py` | 比对页：A/B 两侧来源、结果摘要、按需分页的差异区表、左右十六进制对照与跳转 |
| `ui/tasks.py` | 单线程后台任务队列：备份写出、列表、完整性检查、比对和报告；回调在界面线程按提交顺序执行 |
| `ui/probe_model.py` | 无 Qt 的探针发现模型：新旧发现格式转换、驱动状态文案、身份与选择保留、按 worker 能力组装连接请求 |
| `ui/rtt_page.py` | RTT 终端页：会话状态、通道标签、终端视图、发送栏、采集设置、日志文件状态与保存开关；只产生请求，不直接访问 worker |
| `ui/rtt_transcript.py` | 无 Qt 的 RTT 显示模型：按通道拼行、ANSI 颜色与日志级别、显示历史上限、过滤和当前视图导出格式 |
| `ui/watch_page.py` | 变量页：ELF 选择与搜索、观察项表格（表达式、符号表项、手动地址）、采样状态与烧录后的提示、显示历史、记录开关与目录；ELF 解析和记录写出在后台线程进行，只向窗口产生请求 |
| `ui/diagnostics_page.py` | 诊断页：故障部分读取或打开快照、后台分析、分卡片的报告（结论、故障寄存器、异常栈帧、可展开依据的回溯、ELF 核对）、保存与导出；外设部分按 SVD 列出外设和寄存器、字段解码、按需读取与副作用确认；只向窗口产生请求 |
| `ui/serial_page.py` | 串口终端页：在 RTT 终端页的基础上换成端口、波特率、打开 / 关闭和串口设置（线路、文本、日志文件）；与 RTT 页由“RTT / 串口”切换，各自在后台接收 |
| `ui/flow_panel.py` | 烧录页的自动验证部分：流程草稿（项目配置的 `flows`）、步骤与来源的表单、逐步状态、结果与报告、导入导出；提交前把“使用烧录页的镜像”换成具体文件 |
| `ui/debug_panel.py` | 设备页的调试服务卡片（GDB 端口、状态、客户端、GDB 命令与 Cortex-Debug 片段）和 OpenOCD 控制台 |
| `ui/watch_chart.py` | 变量曲线：有上限的显示历史（按采样数丢弃最早的）、随时间和数组波形两种视图、按行固定的线条颜色、线尾标注、十字线；坐标轴改范围前先放大刻度间隔 |
| `ui/rtt_export.py` | 无 Qt 的完整日志导出：按顺序合并一次采集的文本日志分卷，没有文本日志时经 `rtt/textlog.py` 由 JSONL 生成；页面在后台线程调用 |
| `ui/widgets.py` | 横幅、标记、分段切换、弹窗、居中列布局、内存位置条、虚拟 HEX 表格、日志面板 |
| `ui/inspector.py` | 在后台线程解析固件文件（单个或多镜像，多镜像报告重叠），供烧录页预览；不访问探针 |
| `ui/icons.py` / `ui/theme.py` | 按主题着色的矢量图标；浅色 / 深色主题、QSS 与调色板 |
| `ui/client.py` | 以 `--worker` 启动工作进程、QProcess 生命周期、UTF-8 JSON 行收发、单任务约束、取消；`error_detail` 在 `failed` 之前转发完整错误事件（code、details） |
| `worker.py` | 协议入口、串行任务与 RTT 轮询、变量采样的调度、日志事件（过滤已知无害的 pyOCD 警告）、异常分类与清理；错误事件带 `code` 和 `details`；串口命令在单独的线程执行，不排在目标任务之后；后端为 `BackendRouter` |
| `core/events.py` | 异步协议输出、RTT 数据队列上限与显示丢包提示；不访问硬件 |
| `core/models.py` | 配置（连接身份 backend / probe_type / probe_id）、区域、数据段、擦除单元、参数校验、取消上下文 |
| `core/errors.py` | `ToolError`（可带错误码和 details）与 `Cancelled` |
| `core/probes.py` | 无 Qt、无 USB 的探针身份：类型与后端常量、发现描述和驱动状态、精确匹配与错误码、旧配置规范化 |
| `core/images.py` | HEX / BIN / ELF 解析、不可变镜像、SHA256、地址重叠检查；多镜像集合与镜像间重叠（`IMAGE_OVERLAP`） |
| `core/partitions.py` | 无 Qt 的分区表：在镜像目录及往上三层找 nRF Connect SDK 的 `partitions.yml`（连同 `partitions_<域>.yml`），取 CPU 地址空间内的叶子分区，按名称归入引导程序、应用、安全固件、升级槽、数据存储、其他；镜像里的 MCUboot 镜像不在表中的一个槽内时，判定这个表属于别的固件。没有可用的表时，按 MCUboot 镜像头（校验其后的 TLV 区）推断应用和它前面的引导程序；只用于烧录页预览，不影响烧录 |
| `core/hexfile.py` | 逐行 Intel HEX 解析（检查每行校验和）与备份格式的 HEX 写出，不为每个字节建字典项 |
| `core/backup.py` | 备份格式 v1（数据为 HEX，或每段一个 BIN）：范围规划、写出与自检、目录列表、完整性检查（`BACKUP_INVALID` / `BACKUP_MODIFIED`） |
| `core/compare.py` | 文件、备份、芯片快照三种来源；分块比对、差异区合并与分页、对照窗口、文本报告 |
| `core/service.py` | 操作准备、一次性令牌、按内存图校验、读写与查空流程；`read_ranges` 与 restore 计划；前台任务前后暂停与恢复 RTT 和变量采样 |
| `core/elf.py` | 无 Qt 的 ELF 读取（pyelftools）：符号表、DWARF 变量与类型、快速索引与完整扫描、名字搜索、地址符号化 |
| `core/watch.py` | 无 Qt 的观察项：表达式解析（成员、下标、文件和函数限定）、结构体展开、手动地址与读取类型、数量和长度限制、按类型解码 |
| `core/sampler.py` | worker 中的周期采样：把范围规划成较少的读取、节拍与跳过计数、100 ms 合并发送、暂停 / 继续 / 等待重连、前台任务后的 `target_written` 与 `operation_failed` |
| `core/watchrecord.py` | 无 Qt 的采样记录：CSV（UTF-8 带 BOM）与描述文件、文件命名、重新加载 |
| `core/diagnostics.py` | worker 中的 `core_snapshot` 与 `read_mmio`：参数检查、暂停与只恢复自己暂停的 CPU、系统寄存器与非安全别名、栈和代码的读取范围、读不到的原因 |
| `core/fault.py` | 无 Qt 的故障分析：种类与异常、故障寄存器逐位、异常栈帧、位置与反汇编（capstone，随 pyOCD 安装，缺少时只没有指令）、ELF 核对、文本报告；快照文件的写出与读取（`SNAPSHOT_INVALID`） |
| `core/unwind.py` | 无 Qt 的回溯：按 `.debug_frame` 的 CFI 逐帧展开，经过 EXC_RETURN 进入异常栈帧，栈内容不够、CFA 不增大或返回地址无效时停止并说明原因，不猜测 |
| `core/ownership.py` | 目标所有权：GDB 服务运行期间放行的命令，其余返回 `TARGET_OWNED_BY_GDB` |
| `core/svd.py` | 无 Qt 的 SVD 解析（标准库 XML）：派生、数组、簇、继承的 size/access/reset、三种位写法、枚举；外设按需展开为扁平的寄存器表；读取 pyOCD 自带的 SVD 包（`SVD_INVALID`） |
| `rtt/config.py` / `rtt/memory.py` | RTT 参数和 ELF 符号、控制块校验、增量扫描、环形缓冲读写 |
| `rtt/controller.py` / `rtt/recording.py` | 长期采集状态机、通道解码、原探针重连、文本/JSONL 分卷与保留生命周期 |
| `rtt/textlog.py` | 无 Qt 的日志拼行、ANSI 处理、提示文案和文件行格式；完整日志导出已复用，终端显示仍用 `ui/rtt_transcript.py`，尚未迁移 |
| `rtt/cli.py` | 无 Qt 的 RTT 命令行入口，复用相同 service；`--probe-type` 选择驱动 |
| `serialport/` | 无 Qt 的串口：端口列表与探针匹配（`ports.py`）、设置（`config.py`）、会话的读线程、解码、发送和断开后重新打开（`session.py`）、多个端口与命令分发（`manager.py`）、日志文件头与状态行（`textlog.py`，记录复用 `rtt/recording.py`）；pyserial 只在列出或打开真实端口时导入 |
| `flow/` | 无 Qt 的自动验证：流程校验（`schema.py`，封闭的步骤和字段）、按行匹配与失败条件（`matcher.py`）、逐步执行、超时、取消和快照（`runner.py`）、在 worker 中接 RTT、串口和烧录（`host.py`）、报告文件（`report.py`）、命令行 `daplink-flow`（`cli.py`） |
| `debug/gdb.py` / `debug/pyocd_server.py` | GDB 服务的状态、端口检查、客户端跟踪和 `gdb_state` 事件；pyOCD 的 GDBServer 在当前 Session 上运行 |
| `backends/base.py` | 后端结构化 Protocol；`sample(reads)` 一次读取 CPU 状态和多个内存范围，供变量采样使用；`core_info`、`read_core_registers`、`read_mmio`、`security_state` 供故障快照和外设读取使用 |
| `backends/probe_registry.py` | pyOCD 探针驱动注册表（CMSIS-DAP、J-Link）：各驱动独立报告状态和枚举，按完整身份精确解析；一个驱动失败不影响另一个 |
| `backends/pyocd_backend.py` | 经注册表发现和选择探针、Session（J-Link 不供电、不弹窗）、Flash 算法与目标控制；占用与目标连接失败分别给出错误码 |
| `backends/router.py` | 后端路由：按连接设置把请求交给 pyOCD（或模拟）后端或 OpenOCD 后端，切换时先让另一个释放探针；发现结果加上 OpenOCD 驱动、每个探针可用的后端和被 OpenOCD 占用的探针 |
| `backends/openocd_process.py` / `backends/openocd_backend.py` | OpenOCD 进程（启动参数、Tcl 端口、输出归类、Windows 作业对象、关闭与强制结束）和实现后端契约的适配器（命令探测、flash bank 决定能力、内存与寄存器、RTT、GDB 端口、控制台） |
| `backends/openocd_sim.py` | 模拟 OpenOCD 进程：同样的命令行和 Tcl 协议，九种场景，不访问硬件 |
| `backends/demo_gdb.py` / `backends/demo_uart.py` | 模拟后端的 GDB 远程协议服务和模拟串口 `SIM-UART0`（输出跟随模拟目标） |
| `backends/demo.py` | 内存模拟探针，支持相同工作流；场景模拟混合类型、缺少 J-Link 软件库、占用、重复序列号和无探针；`fault` 场景的目标停在 UsageFault（数据在 `backends/demo_fault.py`） |
| `settings.py` | JSON 项目预设读写；列出项目配置、流程和本机设置中要换算的文件路径（`profile_paths`、`flow_paths`、`local_paths`） |
| `selfcheck.py` | 不连接探针的自检：Qt 与插件、pyOCD 目标与驱动、USB、SVD、反汇编、真实后端启动到就绪、模拟模式的主窗口、OpenOCD 与 J-Link 软件库；逐项写出 JSON 报告（见[便携版打包](packaging.md#自检)） |
| `paths.py` | 工具根目录与默认 RTT 日志、串口日志、备份、变量记录、故障快照、自动验证报告位置，源码和打包运行均不依赖启动工作目录；保存路径时的相对 / 绝对换算（见[路径的保存方式](ui-design.md#路径的保存方式)） |
| `scripts/preview_ui.py` | 使用模拟后端生成实际桌面界面截图 |
| `scripts/build_exe.py` | 生成便携版：图标与版本信息、带上 OpenOCD、PyInstaller spec（不带界面用不到的 Qt 部分），生成后自检（见[便携版打包](packaging.md)） |

## 通信和任务生命周期

```text
UI 表单 → WorkerClient → QProcess stdin JSON行
                            ↓
                      OperationService
                            ↓
                     BackendRouter（Backend Protocol）
                     ↙                 ↘
      PyOcdBackend / DemoBackend    OpenOcdBackend → OpenOCD 进程（Tcl）
                            ↓
             stdout JSON行 → 进度 / 日志 / 结果 / 错误
```

每个请求具有唯一任务 ID。工作进程启动先返回 `ready`，请求结果为 `result` 或 `error`；stdout 只传协议，库的其它输出进入 stderr。Qt 使用事件驱动读取两个管道，并以增量方式处理 UTF-8，硬件等待不会阻塞 UI 主线程。

目前命令为 `discover`、`inspect`、`connect`、`disconnect`、`info`、`read`、`read_ranges`、`verify`、`prepare`、`execute`、`discard`、`recover`（见 [nRF54L Recover](#nrf54l-recover)）、`control`，以及 `rtt_start`、`rtt_stop`、`rtt_pause`、`rtt_resume`、`rtt_status`、`rtt_send`、`rtt_record` 和 `watch_start`、`watch_pause`、`watch_resume`、`watch_stop`、`watch_status`，以及 `core_snapshot`、`read_mmio`，以及 `serial_ports`、`serial_open`、`serial_close`、`serial_set`、`serial_send`、`serial_status`、`serial_record`、`flow_run`、`gdb_start`、`gdb_stop`、`gdb_status`、`openocd_command`。`cancel` 由输入线程处理，不排在正在执行的长任务之后；`shutdown` 在空闲时停止采集、关闭 Session 后退出。

客户端任一时刻只允许一个有限任务。RTT 启动请求返回后持续在 worker 空闲时轮询，不占用客户端 busy；无任务 ID 的 `rtt_*` 事件通过 `WorkerClient.rtt_event` 分发。stdout 由独立输出线程写入，最多暂存 256 个 RTT 数据事件，消费者过慢时汇总显示缺口，不丢命令结果；本地记录先于事件交付。启动只枚举探针，加载设置或项目配置都不会连接目标。工作进程保有连接，修改探针、芯片、时钟、Pack 或复位设置需要断开后重新连接。

界面把一次用户操作组织成一个流程（`Flow`）：烧录、校验、读写或擦除时，若还没有探针列表就先 `discover`，未连接就先 `connect`，再提交操作命令。流程期间输入锁定；取消会标记流程并向工作进程发送 `cancel`，后续步骤不再提交。结果显示在发起操作的页面上。

探针按身份 `(backend, probe_type, probe_id)` 选择和保留，`probe_id` 是驱动报告的完整序列号；不同类型的相同序列号是两台设备。已记住或手动选择的探针缺失时，列表保持未选中并中止自动连接，不能回退到第一台其它探针或另一种类型。加载项目配置也遵循这一规则；更换设备须由用户在列表中明确选择。没有类型字段的旧设置、旧项目配置按 CMSIS-DAP 处理。

`discover` 的结果带 `probe_schema=2`、各驱动状态和带类型的探针描述（字段见 [多探针接口](probe-api.md)）。界面只有在收到这种结果时才发送 backend / probe_type；旧格式的发现结果按 CMSIS-DAP 解释，旧 worker 不会收到 J-Link 请求。连接失败的错误码决定提示标题；驱动不可用、探针未找到或无法区分时，界面在失败后静默重新查找一次，让列表反映当前设备，但不改变选择。

## 操作准备与执行

`prepare` 读取固件一次，生成不可变数据段、源文件哈希、加载范围及实际擦除块范围。领域层基于当前目标内存图完成范围校验，保存准备好的操作，并向 UI 返回一次性令牌。

固件预览在界面进程的后台线程（`ui/inspector.py`）中解析文件，不经过工作进程，也不占用探针；过期的解析结果按令牌丢弃。界面监视所选文件及其目录，文件被构建系统替换后防抖 400 ms 重新解析。烧录在 `prepare` 检查成功后直接调用 `execute(token)`，无需再次确认；执行时使用本次准备产生的数据快照。预览结果不作为烧录的输入，烧录总是重新读取当前选定文件。

按地址写入和擦除仍使用独立确认对话框，展示目标、探针、实际地址与擦写策略；确认后消费一次性令牌执行。取消确认、重新准备、断开或控制目标会清除旧令牌；令牌不能重复执行。取消普通烧录会通过任务取消机制在安全边界生效。

Flash 编程只使用 sector 策略，不允许 `auto` 隐式选择全擦。`keep_unwritten=True` 为默认值，显式传入 MemoryLoader；随后对实际写入段逐字节读回校验。RAM 写入按块进行并校验。所有修改前暂停目标；固件下载可选写入前复位、写入后复位运行。复位失败不会被“烧录校验通过”掩盖。

界面区分校验结果与运行状态：仅在返回 `RUNNING` 时显示“已复位运行”，`SLEEPING` 单独说明处于睡眠；要求运行却返回暂停、复位中、锁死或未知状态时显示警告。复位通信失败时保留后端诊断，顶部目标状态标为待确认。

按范围擦除先根据目标算法计算完整擦除单元，跨未映射区、非 Flash 区或不可擦除区时拒绝操作。执行时每个 Flash 区域只加载并初始化一次算法。镜像或写入地址落在不可擦除的配置区（如 nRF54L15 的 UICR）时，错误信息直接说明“本工具不写入配置区”。默认整片擦除调用可擦除 Flash 区的算法，芯片算法仍可能影响额外配置区。擦除后对列出的范围读回查空，若有残留则返回 `ERASE_VERIFY_MISMATCH`，包含首个异常字节的地址、期望值和实际值。

pyOCD 0.45.1 内置的 nRF54L15 和 nRF54LM20A 将主 RRAM 映射为 4 KiB 擦除块，但算法的 `EraseSector` 只写一个 32 位字，`EraseChip` 又会触发影响配置区的 RRAMC ERASEALL。后端利用 [RRAM 可直接改写各位](https://docs.nordicsemi.com/r/bundle/ps_nrf54l15/page/rramc.html-rram_write)的特性，统一按页执行范围擦除和整片擦除。先校验所有页都在主 RRAM 内，再按连接配置复位并确认暂停，逐页读取，仅对非空页调用 `ProgramPage` 写满 `0xFF`。全部为空时跳过算法初始化。最终查空仍覆盖全部预览页，失败时不会转入 Recover。

### nRF54L Recover

锁定的 CPU 可能无法完成常规连接，因此擦除页直接提交 `prepare {kind: "recover", connection: {...}}`。预览要求明确选择 pyOCD、CMSIS-DAP、完整探针序列号和内置目标，不加载 Pack。它不连接探针，只保存本次选择和一次性令牌。已有连接须与所选参数一致。GDB、RTT 和变量观察须先停止。

用户输入 `RECOVER` 并确认后，界面提交独立的 `recover {token, confirmation: "RECOVER"}`。普通 `execute` 拒绝 Recover 令牌。后端精确匹配探针，以 `auto_unlock=False` 创建专用会话。`backends/nrf54_recovery.py` 在 pyOCD 已发现 CTRL-AP、尚未访问 CPU 时核对内置目标类、TARGETID 的厂商和系列字段及 CTRL-AP IDR。这些检查不能分辨同一探针上的同系列芯片，确认期间请勿更换接线。

后端仅调用一次 `mass_erase()`。刷新复位请求、等待复位稳定并通知 pyOCD 后，继续初始化并暂停 CPU，读回主 RRAM 查空。查空不包含 UICR 和 SICR。擦除指令发出后不再接受取消，超时、断线或查空失败均不重试。专用会话结束时释放探针。

## 备份、比对与多镜像

字段和格式见 [存储与固件接口](storage-api.md)。worker 只做必须访问目标的事：`read_ranges` 按段读取（可选读取时暂停、读完恢复），恢复是 `prepare {kind: "restore"}` → 确认 → `execute`，与按地址写入共用擦写和逐字节读回。备份文件的写出与检查、目录列表和全部比对都在界面进程的后台线程（`ui/tasks.py`）完成，worker 不保存比对状态。这样文件之间的比对在后端忙碌或重启时也能进行，也不会让 RTT 轮询停顿。

备份流程：界面按内存图把勾选的区域和范围拆成各属一个 Flash 区域的段（`plan_ranges`），提交 `read_ranges`；结果交给后台线程写出 HEX 或 BIN 和描述文件，写出后重新加载核对，失败时删除写出的文件。恢复时 worker 在 prepare 阶段完整检查备份，计划带上所选段、跳过的配置区和目标不一致的 `warnings`，执行只使用这一次读到的字节。芯片比对先在后台加载另一侧，再按其地址段读取芯片，最后在后台比对；只有读取芯片这一步占用 worker，可以取消。

多镜像：界面预览用 `inspect_images` 报告镜像间的重叠，不拒绝，便于标红；prepare 和 verify 用严格模式，有重叠就以 `IMAGE_OVERLAP` 拒绝。各镜像的数据段按地址合并成一次烧录，共用的擦除块只擦一次。校验失败统一带 `VERIFY_MISMATCH` 和第一个不同字节的地址，界面据此找出对应的镜像或备份，提供“查看差异”。

## 变量观察

字段、事件和格式见 [变量观察接口](watch-api.md)，界面见 [桌面界面设计](ui-design.md#变量页)。分工与备份相同：worker 只做必须访问目标的周期读取，ELF 解析、表达式解析、解码、显示历史和记录都在界面进程完成，worker 不读 ELF。

界面在后台线程加载 ELF（`core/elf.py`）：先建快速索引（全局变量、符号表、文件内 static），即可搜索和解析表达式；完整扫描（函数内 static）在后台继续。观察项解析成地址、长度和类型后，`watch_start` 只携带地址范围和周期。worker 的 `WatchSampler` 把相近的范围合并成较少的读取，由后端 `sample()` 每次读取这些范围并带回 CPU 状态。采样与 RTT 轮询在 worker 空闲时按到期先后进行，前台任务排在它们之前；周期小于 100 ms 时，每 100 ms 合并发送一次 `watch_data`。

前台任务与 RTT 使用同一组暂停命令。`execute` 成功后停在 `paused`/`target_written`，界面重新读取 ELF 并比较 SHA256：没变就继续，变了就重新解析并开始新的采样。其余任务成功后自动继续，失败或取消停在 `operation_failed`。传输错误进入 `waiting`，采样本身不重连；`connect`、`disconnect` 结束采样。记录由界面进程的后台线程写出，与显示历史的上限无关。

## 故障与寄存器

字段、样例和格式见 [故障与寄存器接口](fault-api.md)，界面见 [桌面界面设计](ui-design.md#诊断页)。分工与变量观察相同：worker 只做必须访问目标的读取，分析、回溯、反汇编、SVD 解析和文件都在界面进程的后台线程完成，worker 不读 ELF，也不读 SVD。

`core_snapshot` 在 worker 中读取内核寄存器、系统控制块（有安全扩展时另读非安全别名）、每个栈指针向上的一段栈、PC 附近的代码和向量表；需要时暂停 CPU，读完只恢复自己暂停的。读不到的寄存器记下原因（CPU 未暂停、没有安全权限、出错），不算失败。界面把快照交给 `core/fault.py` 分析：先按 CFSR、HFSR、ICSR 和 EXC_RETURN 判断种类和异常，再由 `core/unwind.py` 按 ELF 的 CFI 逐帧回溯。每一帧带依据（当前 PC、异常栈帧、哪个函数的 CFI、返回地址在哪里），回溯停止时写明原因；没有 CFI 或栈内容不够时就停，不凭栈中像返回地址的值猜测。ELF 核对比较快照中的向量表和代码与 ELF 的加载内容。

`read_mmio` 用指定宽度逐个读取寄存器，不暂停 CPU，单个失败写在结果里。读哪些由界面按 SVD 决定：只写的不读，有读取副作用的经用户确认后才读。两个命令都排在前台任务中，执行前后与 `read` 一样暂停和恢复 RTT、变量采样。窗口以附加方式连接，不复位、不暂停目标，以免破坏故障现场。

## 串口、自动验证与调试服务

字段和格式见 [串口接口](serial-api.md)、[自动验证接口](flow-api.md) 和 [调试服务接口](debug-api.md)，界面见 [桌面界面设计](ui-design.md#串口终端)。

串口由 worker 持有但与目标会话无关：串口命令在单独的线程执行，不进入目标任务队列，烧录等长任务进行时照常收发。每个端口一个读线程，数据经同一个输出队列发出，过多时汇总为 `serial_gap`，不影响 RTT 和命令结果。

`flow_run` 是普通前台任务。`flow/runner.py` 只认流程约定中的步骤，经 `flow/host.py` 调用已有的烧录（`prepare` / `execute` 的同一套检查和读回校验）、复位、RTT 采集和串口会话，在同一条时间线上匹配各来源的行；结束时停止自己启动的 RTT、关闭自己打开的端口。命令行 `daplink-flow` 在本进程中使用同一个 OperationService。

`core/ownership.py` 决定 GDB 服务运行期间哪些命令可以执行。pyOCD 后端在当前 Session 上运行 pyOCD 的 GDBServer，模拟后端有自己的 GDB 远程协议服务；OpenOCD 后端以附加方式重启 OpenOCD 进程来打开或关闭 GDB 端口。断开连接和 worker 退出时服务随之结束。

## pyOCD 适配与取消边界

pyOCD 当前固定为 0.45.1。Session 显式设置 `auto_unlock=False`、`resume_on_disconnect=False`、`dap_protocol="swd"`，关闭寄存器与内存缓存、禁止从 ELF 替代真实读回，并禁用项目配置自动加载。会话的项目目录为空的临时目录，避免隐式执行工作目录下的 `pyocd_user.py`。

探针不经 pyOCD 的按 ID 查找（它找不到完全相同的 ID 时会按子串匹配），而是由注册表调用各驱动类自己的枚举，再按完整 `unique_id` 精确比较。J-Link 经 pyOCD 自带的驱动和 pylink 使用，SEGGER 软件库须单独安装；软件库在后端启动后才装上的，需要重启后端。J-Link 会话设置 `jlink.power=False`（不给目标供电）和 `jlink.non_interactive=True`（不弹 SEGGER 对话框），不设置 `jlink.device`，目标仍用 pyOCD 的目标名。驱动明确报告占用（EBUSY、libusb busy 或驱动的占用文本）时返回 `PROBE_BUSY`，其它打开失败一律为 `TARGET_CONNECT_FAILED` 并保留原因。pyOCD 的探针接口不提供实际生效的 SWD 时钟，所以 `info.actual_frequency` 目前为 null，`frequency` 是请求值；以后能确认实际值的驱动再填写。

pyOCD 0.45–0.47 自带的 nRF54L15 算法把两个页缓冲区放在 `0x20001000` 和 `0x20001004`：间距按算法的 4 字节页计算，而 pyOCD 按 4 KiB 页烧写。双缓冲时，CPU 在算法写当前页的同时装入下一页，正好覆盖仍在写入的数据；nRF54LM20A 的缓冲区则落在算法栈内。适配器在每次烧录前检查所有 Flash 区域的缓冲区：若相互重叠、与算法代码或栈重叠，或不在 RAM 内，就移到算法工作区之后、按页对齐的位置（nRF54L15 为 `0x20001000`、`0x20002000`），能放下两个时保留双缓冲，否则用单缓冲；都放不下则拒绝烧录。pyOCD 在 `Flash` 初始化时缓存了 `double_buffer_supported`，适配器同步更新该标志。合法的布局不做修改。这与原 BAT 重新分配双缓冲的做法一致。测试用 pyOCD 真实的 Flash 与烧录器代码加上模拟的目标 RAM 和算法时序，复现了原布局的数据损坏，并验证新布局逐字节正确；仍需真实硬件回归。

Flash 算法运行中不会从进度回调抛出取消异常。取消会等待当前 MemoryLoader 提交或当前擦除单元完成，再在安全边界检查。读取、查空及 RAM 写入按块检查。取消不能撤销已发生的数据修改；异常时尝试暂停目标，通信失效时设备最终状态可能无法确认。

普通 TransferError / ProbeError 会使连接失效。校验失败和算法错误保留会话，便于检查和重试。工作进程意外退出时 UI 清除连接状态、恢复操作按钮状态并支持重新启动后端；任务运行中不允许关闭窗口强杀探针进程。

## 扩展方式

新增页面仅提交领域命令；新操作应先增加领域校验与服务方法，再增加后端能力及 UI。硬件适配器不调用 QMessageBox，也不直接更新控件。`info.capabilities` 用于界面按钮启用，避免后续后端暴露未实现的操作。

OpenOCD 实现相同的后端契约，由适配器管理其进程与 Tcl 通道，不另起一个争抢相同 USB 探针的独立“工具页”；`BackendRouter` 保证同一时刻只有一个后端持有探针。RTT 已作为同一 worker 管理的长期采集任务接入，复用 backend 的 RAM 读写和内存图，不直接依赖 pyOCD。前台 prepare、execute、read、verify、control 自动暂停采集，成功后重新定位；失败或取消保持暂停，用户手动暂停也不会被自动恢复。RTT 不主动 halt/reset/resume CPU；重连只以 attach 打开原探针，显式连接/断开则停止采集。完整协议和边界见 [RTT 后端](rtt-backend.md)。

后端契约中的 `is_transport_error()` 区分通信异常和内部程序错误，RTT 不再将所有异常都归为探针断线。内存层记录最后一次目标读写的方向、地址、长度，控制器在 `last_fault` 保存失败阶段、异常类型、时钟和堆栈，便于重连后排查。记录清理失败不会阻塞新采集；ANSI 解析遇到损坏序列在换行、长度或写出边界恢复，公共 `format_text_header()` 供实时日志和原始记录导出复用。

指定记录目录后，采集开始即创建文本和/或 JSONL 文件。采集运行状态与文件保留状态分别管理：停止只关闭文件，保留文件列表、字节数和记录器对象，允许断开目标后通过 `rtt_record` 改名保留；下次开始和正常退出清理未保留文件。内部锁保护其它实例及停止后待保存的临时记录，改名失败的保留意愿可跨进程退出恢复。默认不删旧卷，空间不足只停止记录，不影响探针采集。桌面页面已接入这些记录事件和设置，见 [桌面界面设计](ui-design.md#rtt-终端页)。

当前不提供外设寄存器写入、多核选择，以及 GDB 与 RTT、变量采样同时使用。RTT 已有后端、命令行和桌面终端页，见 [UI 接入说明](rtt-ui-integration.md) 和 [桌面界面设计](ui-design.md#rtt-终端页)。当前目标列表提供 pyOCD 内置目标，额外 Pack 可显式载入，复杂多核和 Secure 地址别名仍需专门适配。

## 验证与发行边界

自动化测试覆盖真实 Session 选项与精确探针匹配、探针驱动注册表（驱动隔离、缺少 J-Link 软件库、重复序列号、占用与目标连接失败的错误码）、新旧发现格式与旧 worker 兼容、非法地址与配置区、稀疏 HEX、ELF 物理加载段、固件快照、擦除预览、未覆盖数据保留、查空、读写校验、取消边界、页缓冲布局、进程协议与 `--worker` 入口、Qt 操作流程、拖放、文件更新检测、设置与布局，以及 RTT 环形回绕、短写、跨包解码、重定位、重连、记录和背压，RTT 终端的拼行、过滤、导出、发送队列、日志文件设置与保存开关、完整日志导出和整窗流程；以及 HEX 解析与写出、备份写出与完整性检查、`read_ranges`、恢复计划与读回校验、比对算法与报告、多镜像重叠与烧录，备份、比对和多镜像的整窗流程；以及 ELF 索引与搜索、表达式解析与解码、采样节拍与合并发送、前台任务前后的暂停与继续、记录格式，变量页与整窗流程；以及故障分析的六个样例场景与构造的栈帧、CFI 回溯与停止原因、快照文件、SVD 解析（含 nrf54l15.svd）、快照的暂停与恢复规则、外设读取的检查与单项失败，诊断页与整窗流程；以及串口（`loop://`、替身端口和模拟端口）、流程校验、匹配、运行、报告与命令行、GDB 服务（含本机装有 arm-none-eabi-gdb 时的连接）、OpenOCD 进程与后端（模拟进程的九种场景，本机装有 OpenOCD 时以 `noinit` 核对命令）、后端路由，串口页、自动验证和调试服务的整窗流程。测试不连接真实硬件。

当前仍需用真实探针验证 nRF54L15 的双缓冲烧录（调整后的缓冲区）、全擦及配置区影响、读写一致性、不同 SWD 时钟、复位线、USB 断开、受保护目标连接失败行为；J-Link 的发现、连接、烧录、RTT、占用报错文本和未装软件库的提示也都还没有实机验证。备份、恢复、芯片比对和多镜像烧录同样只在模拟后端上验证，见 [开发计划](development-plan.md#f2-完成清单)；串口、自动验证、GDB 服务和 OpenOCD 后端的实机待验证项见 [开发计划](development-plan.md#f5-完成清单) 的 F5、F6 清单。发行前记录探针型号、DAPLink 固件、芯片修订与依赖版本；版本锁文件是开发环境快照，不代表已经完成硬件认证。
